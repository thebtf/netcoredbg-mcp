using System.Text.Json.Nodes;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class LegacySmokeHeadlessAppDiagnosticsTests
{
    [Fact]
    public async Task InlineDiagnostics_ReportObservationsWithoutAcquisition()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            await using var driver = await StartAsync(scratch);
            var probe = Diagnostic();
            probe["observations"] = JsonNode.Parse("""[{"status":"PASS","value":{"marker":"inline-snapshot"}}]""");
            var result = await RunAsync(driver, probe);
            Assert.Equal("PASS", (string?)result["status"]);
            var value = Assert.IsType<JsonObject>(result["value"]);
            Assert.False(value.ContainsKey("wait_json"));
            Assert.False(value.ContainsKey("poll"));
            Assert.Equal("inline-snapshot", (string?)value["observations"]?[0]?["value"]?["marker"]);
            var manifest = Assert.IsType<JsonObject>(value["manifest"]?["sources"]?[0]);
            Assert.Equal("app_diagnostics.observations", (string?)manifest["id"]);
            Assert.Equal("APP_DIAGNOSTICS_REPORTED", (string?)manifest["classification"]);
            Assert.False(manifest.ContainsKey("artifact_path"));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, false)]
    [InlineData(true, true)]
    public async Task PatternedWait_UsesNewestNamedCandidateAndEvaluatesItsCondition(bool ready, bool declaredSource)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string reports = Directory.CreateDirectory(Path.Combine(scratch, "reports")).FullName;
            var now = DateTime.UtcNow;
            await WriteReportAsync("report-older.json", "older-report", true, now.AddMinutes(-3));
            string chosen = await WriteReportAsync("report-selected.json", "selected-report", ready, now.AddMinutes(-2));
            await WriteReportAsync("decoy.json", "wrong-name", true, now.AddMinutes(-1));
            await using var driver = await StartAsync(scratch);
            var probe = Diagnostic();
            probe["wait_json"] = new JsonObject
            {
                ["path"] = reports, ["pattern"] = "report-*.json", ["timeout_ms"] = 0,
                ["condition"] = new JsonObject { ["jsonpath"] = "$.observations[0].value.ready", ["expected"] = true },
            };
            var plan = Plan(probe);
            if (declaredSource) DeclareLaunch(plan, "reports", "decoy.json");
            var result = Observation(await CallPlanAsync(driver, "run_runtime_smoke", plan, "observe-pattern"));
            Assert.Equal(ready ? "PASS" : "BLOCKED", (string?)result["status"]);
            var value = Assert.IsType<JsonObject>(result["value"]);
            var acquisition = Assert.IsType<JsonObject>(value["wait_json"]);
            Assert.Equal(chosen, (string?)acquisition["matched_path"]);
            Assert.Equal(ready, (bool?)acquisition["observed"]);
            Assert.Equal(ready, (bool?)acquisition["condition"]?["matched"]);
            Assert.Equal("report-selected.json", (string?)value["manifest"]?["sources"]?[0]?["artifact_path"]);
            if (ready) Assert.Equal("selected-report", (string?)value["observations"]?[0]?["value"]?["marker"]);
            else
            {
                Assert.Equal("diagnostic JSON condition not satisfied", (string?)result["reason"]);
                Assert.Empty(Assert.IsType<JsonArray>(value["observations"]));
            }

            async Task<string> WriteReportAsync(string fileName, string marker, bool isReady, DateTime modified)
            {
                string path = Path.Combine(reports, fileName);
                var report = new JsonObject
                {
                    ["observations"] = new JsonArray(new JsonObject
                    {
                        ["status"] = "PASS", ["value"] = new JsonObject { ["marker"] = marker, ["ready"] = isReady },
                    }),
                };
                await File.WriteAllTextAsync(path, report.ToJsonString());
                File.SetLastWriteTimeUtc(path, modified);
                return path;
            }
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData(true, true)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    public async Task ArtifactFreshness_ReportsPresenceOnlyForScopedFiles(bool exists, bool inScope)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string root = Directory.CreateDirectory(Path.Combine(scratch, "project")).FullName;
            string artifact = Path.Combine(inScope ? root : scratch, "expected-report.json");
            string diagnostic = Path.Combine(root, "diagnostic.json");
            if (exists) await File.WriteAllTextAsync(artifact, "{}");
            await File.WriteAllTextAsync(diagnostic, new JsonObject
            {
                ["artifacts"] = new JsonObject { ["expected"] = new JsonArray(artifact) },
            }.ToJsonString());
            await using var driver = await StartAsync(root);
            var probe = Diagnostic();
            probe["wait_json"] = new JsonObject { ["path"] = diagnostic, ["timeout_ms"] = 0 };
            var result = await RunAsync(driver, probe);
            bool observed = exists && inScope;
            string status = observed ? "PASS" : "FAIL";
            Assert.Equal(status, (string?)result["status"]);
            var value = Assert.IsType<JsonObject>(result["value"]);
            Assert.True((bool?)value["wait_json"]?["observed"]);
            var freshness = Assert.IsType<JsonObject>(value["freshness"]);
            Assert.Equal(status, (string?)freshness["status"]);
            Assert.Equal(artifact, (string?)Assert.Single(Assert.IsType<JsonArray>(freshness["artifacts"]?[observed ? "existing" : "missing"])));
            Assert.Empty(Assert.IsType<JsonArray>(freshness["artifacts"]?[observed ? "missing" : "existing"]));
            Assert.True(JsonNode.DeepEquals(freshness, value["manifest"]?["sources"]?[0]?["freshness"]));
            if (!observed)
            {
                Assert.Equal("app diagnostics freshness mismatch", (string?)result["reason"]);
                var mismatch = Assert.Single(Assert.IsType<JsonArray>(freshness["mismatches"]));
                Assert.Equal("artifact_missing", (string?)mismatch?["kind"]);
                Assert.Equal(artifact, (string?)mismatch?["expected"]);
            }
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task DeclaredLaunchMetadata_ObservesExternalEvidenceWithoutAnOwnedLaunch(bool patterned)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string consumer = Directory.CreateDirectory(Path.Combine(scratch, "consumer")).FullName;
            string reports = Directory.CreateDirectory(Path.Combine(consumer, "external-reports")).FullName;
            string decoys = Directory.CreateDirectory(Path.Combine(consumer, "ignored-dir")).FullName;
            string projectDecoys = Directory.CreateDirectory(Path.Combine(scratch, "external-reports")).FullName;
            string report = Path.Combine(reports, patterned ? "published-report-01.json" : "diagnostic-report.json");
            var plan = Plan(Diagnostic());
            var launch = DeclareLaunch(plan, patterned ? null : @".\external reports\..", patterned
                ? @"external reports\report-.json" : @"ignored-dir\diagnostic report.json");
            launch["kind"] = "third-party-kind";
            launch["schema"] = "foreign-schema";
            launch["env_var_names"] = new JsonObject { ["path"] = "UNTRUSTED_EVIDENCE_VAR" };
            launch["redacted_env_values"] = false;
            launch["_launch_boundary_since"] = new JsonObject { ["mtime_ns"] = long.MaxValue, ["name"] = "forged.json" };

            await using var driver = await StartAsync(scratch, consumer);
            var validation = await CallPlanAsync(driver, "runtime_smoke_validate_plan", plan, "validate-declared");
            Assert.True((bool?)validation["can_run"], validation.ToJsonString());
            Assert.Null(validation["run_id"]);
            Assert.Empty(Directory.EnumerateFileSystemEntries(reports));

            string marker = Guid.NewGuid().ToString("N");
            await WriteReportAsync(Path.Combine(decoys, "diagnostic-report.json"), "wrong directory");
            await WriteReportAsync(Path.Combine(projectDecoys, Path.GetFileName(report)), "wrong root");
            await WriteReportAsync(report, marker);
            var body = await CallPlanAsync(driver, "run_runtime_smoke", plan, "observe-declared");
            Assert.Null(body["baseline"]);
            var metadata = Assert.IsType<JsonObject>(body["diagnostic_launch"]);
            Assert.Equal("netcoredbg.runtime_smoke.diagnostics.v1", (string?)metadata["schema"]);
            Assert.Equal("app_diagnostics", (string?)metadata["kind"]);
            Assert.True((bool?)metadata["redacted_env_values"]);
            Assert.Null(metadata["_launch_boundary_since"]);
            Assert.Equal("NETCOREDBG_MCP_APP_DIAGNOSTICS_DIR", (string?)metadata["env_var_names"]?["directory"]);
            Assert.Equal("NETCOREDBG_MCP_APP_DIAGNOSTICS_PATH", (string?)metadata["env_var_names"]?["path"]);
            Assert.Equal("NETCOREDBG_MCP_APP_DIAGNOSTICS_SCHEMA", (string?)metadata["env_var_names"]?["schema"]);
            Assert.Equal("external-reports", (string?)metadata["evidence"]?["directory"]);
            Assert.Equal(patterned ? "external-reports/report-.json" : "external-reports/diagnostic-report.json",
                (string?)metadata["evidence"]?["path"]);
            var result = Observation(body);
            Assert.Equal("PASS", (string?)result["status"]);
            var value = Assert.IsType<JsonObject>(result["value"]);
            var acquisition = Assert.IsType<JsonObject>(value[patterned ? "poll" : "wait_json"]);
            Assert.Equal(report, (string?)acquisition["matched_path"]);
            Assert.True((bool?)acquisition["observed"]);
            Assert.Null(acquisition["since"]);
            Assert.Equal(marker, (string?)value["observations"]?[0]?["value"]?["marker"]);
            Assert.Equal("APP_DIAGNOSTICS_OBSERVED", (string?)value["manifest"]?["sources"]?[0]?["classification"]);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DeclaredLaunchMetadata_UsesReleasedDefaultsWhenEvidenceIsOmitted()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            const string relative = ".agent/runtime-smoke/app-diagnostics/app-diagnostics.json";
            string report = Path.GetFullPath(relative, scratch);
            Directory.CreateDirectory(Path.GetDirectoryName(report)!);
            await WriteReportAsync(report, "released-default");
            var plan = Plan(Diagnostic());
            plan["diagnostics"] = new JsonObject
            {
                ["app_diagnostics"] = new JsonObject { ["diagnostic_launch"] = new JsonObject() },
            };
            await using var driver = await StartAsync(scratch);
            var body = await CallPlanAsync(driver, "run_runtime_smoke", plan, "observe-default");
            Assert.Equal(relative, (string?)body["diagnostic_launch"]?["evidence"]?["path"]);
            var result = Observation(body);
            Assert.Equal("PASS", (string?)result["status"]);
            Assert.Equal(report, (string?)result["value"]?["wait_json"]?["matched_path"]);
            Assert.Equal("released-default", (string?)result["value"]?["observations"]?[0]?["value"]?["marker"]);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DeclaredLaunchMetadata_RefusesForeignEvidence()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string project = Directory.CreateDirectory(Path.Combine(scratch, "project")).FullName;
            string foreign = Directory.CreateDirectory(Path.Combine(scratch, "foreign-reports")).FullName;
            await WriteReportAsync(Path.Combine(foreign, "foreign.json"), "out-of-scope");
            var plan = Plan(Diagnostic());
            string declared = foreign.Replace('\\', '/');
            if (OperatingSystem.IsWindows()) declared = declared[2..];
            DeclareLaunch(plan, declared, "foreign.json");
            await using var driver = await StartAsync(project);
            var result = Observation(await CallPlanAsync(driver, "run_runtime_smoke", plan, "observe-foreign"));
            Assert.Equal("BLOCKED", (string?)result["status"]);
            Assert.Equal("diagnostic JSON path is invalid", (string?)result["reason"]);
            var value = Assert.IsType<JsonObject>(result["value"]);
            Assert.False((bool?)value["wait_json"]?["observed"]);
            Assert.Null(value["wait_json"]?["matched_path"]);
            Assert.Empty(Assert.IsType<JsonArray>(value["observations"]));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    private static Task WriteReportAsync(string path, string marker) => File.WriteAllTextAsync(path, new JsonObject
    {
        ["observations"] = new JsonArray(new JsonObject
        {
            ["status"] = "PASS", ["value"] = new JsonObject { ["marker"] = marker },
        }),
    }.ToJsonString());

    private static JsonObject DeclareLaunch(JsonObject plan, string? directory, string path)
    {
        var evidence = new JsonObject { ["path"] = path };
        if (directory is not null) evidence["directory"] = directory;
        var launch = new JsonObject { ["evidence"] = evidence };
        plan["diagnostics"] = new JsonObject { ["app_diagnostics"] = new JsonObject { ["diagnostic_launch"] = launch } };
        return launch;
    }

    private static Task<ModernMcpProcessDriver> StartAsync(string root, string? startup = null) => ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
        ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"], StartupDirectory: startup ?? root,
        AdditionalEnvironment: new Dictionary<string, string?> { ["NETCOREDBG_PROJECT_ROOT"] = root, ["MCP_PROJECT_ROOT"] = null }));

    private static JsonObject Diagnostic() => JsonNode.Parse("""
        {"kind":"app_diagnostics","schema":"netcoredbg.runtime_smoke.diagnostics.v1","phase":"after",
         "app":{"name":"headless"},"status":"PASS","observations":[],"redaction":{"omit_fields":[]},
         "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768}}
        """)!.AsObject();

    private static JsonObject Plan(JsonObject probe)
    {
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2","name":"headless-diagnostics","cases":[{"id":"report","transitions":[
             {"id":"observe","action":{"kind":"ui.noop"},"settle":{"idle_ms":0}}]}]}
            """)!.AsObject();
        plan["cases"]![0]!["transitions"]![0]!["probes"] = new JsonArray(probe);
        return plan;
    }

    private static async Task<JsonObject> RunAsync(ModernMcpProcessDriver driver, JsonObject probe) =>
        Observation(await CallPlanAsync(driver, "run_runtime_smoke", Plan(probe), "observe"));

    private static async Task<JsonObject> CallPlanAsync(ModernMcpProcessDriver driver, string tool, JsonObject plan, string requestId)
    {
        var response = ModernMcpProcessDriver.RequireResult(await driver.CallToolRawAsync(tool,
            new JsonObject { ["plan"] = plan.DeepClone() }, new JsonObject { ["muxSessionId"] = "headless-diagnostics" }, new RequestId(requestId)));
        var body = Assert.IsType<JsonObject>(ModernMcpProcessDriver.LegacyPayload(response));
        return Assert.IsType<JsonObject>(body["data"]);
    }

    private static JsonObject Observation(JsonObject run)
    {
        var result = run["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.True(result is JsonObject, run.ToJsonString());
        return result!.AsObject();
    }
}
