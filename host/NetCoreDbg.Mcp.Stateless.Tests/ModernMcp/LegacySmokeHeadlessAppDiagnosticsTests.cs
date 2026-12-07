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
    [InlineData(true)]
    [InlineData(false)]
    public async Task PatternedWait_UsesNewestNamedCandidateAndEvaluatesItsCondition(bool ready)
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
            var result = await RunAsync(driver, probe);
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

    private static Task<ModernMcpProcessDriver> StartAsync(string root) => ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
        ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"],
        AdditionalEnvironment: new Dictionary<string, string?> { ["NETCOREDBG_PROJECT_ROOT"] = root, ["MCP_PROJECT_ROOT"] = null }));

    private static JsonObject Diagnostic() => JsonNode.Parse("""
        {"kind":"app_diagnostics","schema":"netcoredbg.runtime_smoke.diagnostics.v1","phase":"after",
         "app":{"name":"headless"},"status":"PASS","observations":[],"redaction":{"omit_fields":[]},
         "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768}}
        """)!.AsObject();

    private static async Task<JsonObject> RunAsync(ModernMcpProcessDriver driver, JsonObject probe)
    {
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2","name":"headless-diagnostics","cases":[{"id":"report","transitions":[
             {"id":"observe","action":{"kind":"ui.noop"},"settle":{"idle_ms":0}}]}]}
            """)!.AsObject();
        plan["cases"]![0]!["transitions"]![0]!["probes"] = new JsonArray(probe);
        var response = ModernMcpProcessDriver.RequireResult(await driver.CallToolRawAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = plan }, new JsonObject { ["muxSessionId"] = "headless-diagnostics" }, new RequestId("observe")));
        var body = Assert.IsType<JsonObject>(ModernMcpProcessDriver.LegacyPayload(response));
        var result = body["data"]?["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.True(result is JsonObject, body.ToJsonString());
        return result!.AsObject();
    }
}
