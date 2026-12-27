using System.Text.Json.Nodes;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

[Collection(NetCoreDbgSessionProcessCollection.Name)]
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
    [InlineData(false)]
    [InlineData(true)]
    public async Task DiagnosticCursorReadsOriginalPublicationWhileTheNextCaseIsHeld(bool inOraclePack)
    {
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            await using var driver = await StartAsync(scratch);
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(12));
            var probe = Diagnostic();
            probe["wait_json"] = new JsonObject { ["path"] = "first.json", ["timeout_ms"] = 8000, ["poll_interval_ms"] = 25 };
            var plan = Plan(probe);
            var cases = plan["cases"]!.AsArray();
            var held = cases[0]!.DeepClone();
            held["id"] = "held";
            held["transitions"]![0]!["probes"]![0]!["wait_json"]!["path"] = "second.json";
            cases.Add(held);
            if (inOraclePack)
            {
                cases[0]!["transitions"]![0]!["probes"] = new JsonArray(new JsonObject
                {
                    ["kind"] = "oracle_pack", ["phase"] = "after", ["id"] = "report-pack",
                    ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1", ["status"] = "PASS",
                    ["checks"] = new JsonArray(), ["limits"] = probe["limits"]!.DeepClone(),
                    ["sources"] = new JsonArray(new JsonObject { ["id"] = "report", ["probe"] = probe.DeepClone() }),
                });
            }
            var started = await CallPlanAsync(driver, "runtime_smoke_start", plan, "cursor-start");
            var runId = Assert.IsType<string>((string?)started["run_id"]);
            var sequence = 0;
            async Task<JsonObject> Call(string tool, JsonObject args)
            {
                var response = ModernMcpProcessDriver.RequireResult(await driver.CallToolRawAsync(tool, args,
                    new JsonObject { ["muxSessionId"] = "headless-diagnostics" }, new RequestId($"cursor-{++sequence}")).WaitAsync(deadline.Token));
                return Assert.IsType<JsonObject>(ModernMcpProcessDriver.LegacyPayload(response)?["data"]);
            }
            async Task Publish(string name, string marker)
            {
                var path = Path.Combine(scratch, name);
                await WriteReportAsync(path + ".pending", marker);
                File.Move(path + ".pending", path);
            }
            Task<JsonObject> Mark() => Call("runtime_smoke_mark_event_cursor", new JsonObject
            {
                ["run_id"] = runId, ["include_app_diagnostics"] = true,
            });
            Task<JsonObject> Delta(JsonNode cursor) => Call("runtime_smoke_get_event_delta", new JsonObject
            {
                ["cursor"] = cursor.DeepClone(), ["event_limit"] = 1,
            });
            while (true)
            {
                var waiting = await Call("runtime_smoke_evidence_bundle", new JsonObject { ["run_id"] = runId });
                Assert.False((bool?)waiting["final"]);
                if ((int?)waiting["event_cursor"]?["sources"]?["app_diagnostics"]?["entry_count"] == 1) break;
                await Task.Delay(25, deadline.Token);
            }
            var marked = await Mark();
            Assert.False((bool?)marked["final"]);
            var original = Assert.IsType<JsonObject>(marked["cursor"]);
            Assert.Equal(1, (int?)original["sources"]?["app_diagnostics"]?["after_index"]);
            await Publish("first.json", "original report");

            JsonObject delta;
            while (true)
            {
                delta = await Delta(original);
                Assert.Equal(runId, (string?)delta["run_id"]);
                Assert.False((bool?)delta["final"]);
                if (Assert.IsType<JsonArray>(delta["source_deltas"]?["app_diagnostics"]?["entries"]).Count != 0) break;
                await Task.Delay(25, deadline.Token);
            }
            var entry = Assert.Single(Assert.IsType<JsonArray>(delta["source_deltas"]?["app_diagnostics"]?["entries"]));
            Assert.Equal("report", (string?)entry?["case_id"]);
            Assert.Equal("original report", (string?)entry?["value"]?["observations"]?[0]?["value"]?["marker"]);
            var continuation = Assert.IsType<JsonObject>(delta["cursor"]);
            Assert.Equal(2, (int?)continuation["sources"]?["app_diagnostics"]?["after_index"]);
            JsonObject heldProgress;
            while (true)
            {
                heldProgress = await Delta(continuation);
                Assert.False((bool?)heldProgress["final"]);
                if (Assert.IsType<JsonArray>(heldProgress["source_deltas"]?["app_diagnostics"]?["entries"]).Count != 0) break;
                await Task.Delay(25, deadline.Token);
            }
            var waitingRecord = Assert.Single(Assert.IsType<JsonArray>(heldProgress["source_deltas"]?["app_diagnostics"]?["entries"]));
            Assert.Equal("RUNNING", (string?)waitingRecord?["status"]);
            Assert.Equal("held", (string?)waitingRecord?["case_id"]);
            Assert.False((bool?)waitingRecord?["progress"]?["metadata"]?["observed"]);
            Assert.Null(waitingRecord?["value"]);
            continuation = Assert.IsType<JsonObject>(heldProgress["cursor"]);
            var quiet = await Delta(continuation);
            Assert.False((bool?)quiet["final"]);
            Assert.Empty(Assert.IsType<JsonArray>(quiet["source_deltas"]?["app_diagnostics"]?["entries"]));
            await Publish("second.json", "second report");
            var final = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 });
            Assert.Equal("PASS", (string?)final["status"]);
            Assert.True((bool?)final["final"]);
            var last = await Delta(continuation);
            var next = Assert.Single(Assert.IsType<JsonArray>(last["source_deltas"]?["app_diagnostics"]?["entries"]));
            Assert.Equal("held", (string?)next?["case_id"]);
            Assert.Equal("second report", (string?)next?["value"]?["observations"]?[0]?["value"]?["marker"]);
            Assert.Equal(4, (int?)last["cursor"]?["sources"]?["app_diagnostics"]?["after_index"]);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DirectoryPoll_DoesNotTreatThePublishedEvidencePackAsANewReport()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string report = Path.Combine(scratch, "report.json");
            await File.WriteAllTextAsync(report, """{"observations":[{"status":"PASS","value":{"marker":"actual"}}]}""");
            File.SetLastWriteTimeUtc(report, DateTime.UtcNow.AddMinutes(-1));
            await File.WriteAllTextAsync(Path.Combine(scratch, "pack-manifest.json"), """{"schema":"netcoredbg.runtime_smoke.evidence_pack"}""");
            await using var driver = await StartAsync(scratch);
            var probe = Diagnostic();
            var poll = new JsonObject { ["path"] = scratch, ["timeout_ms"] = 0 };
            probe["poll"] = poll;
            var found = await RunAsync(driver, probe);
            Assert.Equal("actual", (string?)found["value"]?["observations"]?[0]?["value"]?["marker"]);
            poll["since"] = found["value"]!["poll"]!["cursor"]!.DeepClone();
            var stale = await RunAsync(driver, probe.DeepClone().AsObject());
            Assert.Equal("BLOCKED", (string?)stale["status"]);
            Assert.Equal("diagnostic JSON not observed after since cursor", (string?)stale["reason"]);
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

    [Fact]
    public async Task LinuxWaitJson_ChecksArtifactsInTheOriginalProjectAfterReplacement()
    {
        if (!OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string project = Directory.CreateDirectory(Path.Combine(scratch, "project")).FullName;
            string retained = Path.Combine(scratch, "retained");
            string originalOnly = Path.Combine(project, "original.json");
            string replacementOnly = Path.Combine(project, "replacement.json");
            string report = Path.Combine(project, "diagnostic.json");
            await File.WriteAllTextAsync(originalOnly, "{}");
            await WriteReportAsync(report, "pending");
            var probe = Diagnostic();
            probe["artifacts"] = new JsonObject { ["expected"] = new JsonArray(originalOnly, replacementOnly) };
            probe["wait_json"] = new JsonObject
            {
                ["path"] = report, ["timeout_ms"] = 8000, ["poll_interval_ms"] = 25,
                ["condition"] = new JsonObject { ["jsonpath"] = "$.observations[0].value.marker", ["expected"] = "ready" },
            };

            await using var driver = await StartAsync(project, scratch);
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(12));
            var started = await CallPlanAsync(driver, "runtime_smoke_start", Plan(probe), "artifact-start").WaitAsync(deadline.Token);
            string runId = Assert.IsType<string>((string?)started["run_id"]);
            int sequence = 0;
            async Task<JsonObject> Call(string tool, JsonObject args)
            {
                var response = ModernMcpProcessDriver.RequireResult(await driver.CallToolRawAsync(tool, args,
                    new JsonObject { ["muxSessionId"] = "headless-diagnostics" }, new RequestId($"artifact-{++sequence}")).WaitAsync(deadline.Token));
                return Assert.IsType<JsonObject>(ModernMcpProcessDriver.LegacyPayload(response)?["data"]);
            }
            Task<JsonObject> Result() => Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId });
            while (true)
            {
                var active = await Result();
                var history = Assert.IsType<JsonArray>(active["app_diagnostics_history"]);
                if (history.Count == 0) continue;
                var progress = Assert.Single(history)?["progress"];
                Assert.Equal("wait_json", (string?)progress?["field"]);
                Assert.False((bool?)progress?["metadata"]?["condition"]?["matched"]);
                break;
            }

            Directory.Move(project, retained);
            Directory.CreateDirectory(project);
            await File.WriteAllTextAsync(replacementOnly, "{}");
            string publication = Path.Combine(retained, "diagnostic.json");
            await WriteReportAsync(publication + ".pending", "ready");
            File.Move(publication + ".pending", publication, overwrite: true);

            var waited = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 });
            Assert.True((bool?)waited["final"]);
            var result = Observation(await Result());
            var value = Assert.IsType<JsonObject>(result["value"]);
            Assert.True((bool?)value["wait_json"]?["observed"]);
            Assert.Equal("ready", (string?)value["observations"]?[0]?["value"]?["marker"]);
            var artifacts = Assert.IsType<JsonObject>(value["freshness"]?["artifacts"]);
            Assert.Equal(originalOnly, (string?)Assert.Single(Assert.IsType<JsonArray>(artifacts["existing"])));
            Assert.Equal(replacementOnly, (string?)Assert.Single(Assert.IsType<JsonArray>(artifacts["missing"])));
            Assert.Equal("FAIL", (string?)result["status"]);
            Assert.Equal("app diagnostics freshness mismatch", (string?)result["reason"]);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task LiveFreshness_ReportsModuleSnapshotsWithoutExpectedModules(bool artifactOnly)
    {
        if (artifactOnly && !OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string artifact = Path.Combine(scratch, "build.json");
            string modulePath = Path.Combine(scratch, "FixtureApp.dll");
            await File.WriteAllTextAsync(artifact, "{}");
            var script = JsonNode.Parse("""
                {"launch":[
                  {"event":"process","body":{"name":"FixtureApp","isLocalProcess":false}},
                  {"event":"module","body":{"reason":"new","module":{"id":7,"name":"FixtureApp.dll",
                    "version":"1.2.3.0","isOptimized":true,"symbolStatus":"Symbols loaded."}}},
                  {"event":"module","body":{"reason":"new","module":{"id":8,"name":"Plugin.dll"}}}],
                 "threads":[{"entries":[{"event":"module","body":{"reason":"removed","module":{"id":8}}}]}]}
                """)!;
            script["launch"]![0]!["body"]!["systemProcessId"] = Environment.ProcessId;
            script["launch"]![1]!["body"]!["module"]!["path"] = modulePath;
            await using var driver = await ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
                ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"], StartupDirectory: scratch,
                FixtureConfiguration: new FixtureConfiguration(LifecycleMode: "all-stop"),
                AdditionalEnvironment: new Dictionary<string, string?>
                {
                    ["NETCOREDBG_PROJECT_ROOT"] = scratch, ["MCP_PROJECT_ROOT"] = null,
                    ["CONTROLLED_DAP_OUTPUT_SCRIPT"] = script.ToJsonString(),
                }));
            int sequence = 0;
            async Task<JsonNode> Call(string tool, JsonObject args)
            {
                var response = ModernMcpProcessDriver.RequireResult(await driver.CallToolRawAsync(tool, args,
                    new JsonObject { ["muxSessionId"] = "headless-diagnostics" }, new RequestId($"freshness-{++sequence}")));
                return Assert.IsAssignableFrom<JsonNode>(ModernMcpProcessDriver.LegacyPayload(response)?["data"]);
            }

            static JsonObject Modules(JsonObject observation)
            {
                Assert.Equal("PASS", (string?)observation["status"]);
                var value = Assert.IsType<JsonObject>(observation["value"]);
                var manifest = Assert.IsType<JsonObject>(value["manifest"]?["sources"]?[0]);
                var freshness = Assert.IsType<JsonObject>(value["freshness"]);
                Assert.True(JsonNode.DeepEquals(freshness, manifest["freshness"]));
                Assert.True(JsonNode.DeepEquals(value["limits"], manifest["limits"]));
                return Assert.IsType<JsonObject>(freshness["modules"]);
            }

            var probe = Diagnostic();
            var expected = new JsonObject();
            if (artifactOnly)
            {
                probe["artifacts"] = new JsonArray(artifact);
                expected["expected_artifacts"] = new JsonArray(artifact);
            }
            else
            {
                probe["app"]!["expected_process_id"] = Environment.ProcessId;
                expected["expected_process_id"] = Environment.ProcessId;
            }
            var started = await Call("start_debug", new JsonObject { ["program"] = driver.InertProgramPath, ["pre_build"] = false });
            Assert.True((bool?)started["success"]);
            try
            {
                var direct = await Call("verify_debug_freshness", expected);
                var run = await CallPlanAsync(driver, "runtime_smoke_start", Plan(probe.DeepClone().AsObject()), "snapshot");
                string runId = Assert.IsType<string>((string?)run["run_id"]);
                var final = await Call("runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 });
                Assert.True((bool?)final["final"]);
                async Task<JsonObject> OriginalModulesAsync()
                {
                    var result = await Call("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId });
                    return Modules(Observation(result.AsObject()));
                }
                var original = await OriginalModulesAsync();
                Assert.Equal(2, (int?)original["count"]);
                Assert.True(JsonNode.DeepEquals(direct["modules"], original));
                var records = Assert.IsType<JsonArray>(original["records"]);
                var app = Assert.Single(records, item => (int?)item?["id"] == 7);
                Assert.Equal("FixtureApp.dll", (string?)app?["name"]);
                Assert.Equal(modulePath, (string?)app?["path"]);
                Assert.Equal("1.2.3.0", (string?)app?["version"]);
                Assert.True((bool?)app?["isOptimized"]);
                Assert.Equal("Symbols loaded.", (string?)app?["symbolStatus"]);
                Assert.Equal("Plugin.dll", (string?)Assert.Single(records, item => (int?)item?["id"] == 8)?["name"]);

                var limited = probe.DeepClone().AsObject();
                limited["limits"]!["max_list_items"] = 1;
                var limitedResult = await RunAsync(driver, limited);
                Assert.Equal(1, (int?)limitedResult["value"]?["limits"]?["max_list_items"]);
                var bounded = Modules(limitedResult);
                Assert.Equal(2, (int?)bounded["count"]);
                Assert.True(JsonNode.DeepEquals(app, bounded["records"]?[0]));
                Assert.Equal(1, (int?)bounded["records"]?[1]?["omitted_count"]);

                await Call("get_threads", new JsonObject());
                var later = Modules(await RunAsync(driver, probe));
                Assert.Equal(1, (int?)later["count"]);
                Assert.True(JsonNode.DeepEquals(app, Assert.Single(Assert.IsType<JsonArray>(later["records"]))));
                Assert.True(JsonNode.DeepEquals((await Call("verify_debug_freshness", expected))["modules"], later));
                Assert.True(JsonNode.DeepEquals(original, await OriginalModulesAsync()));
            }
            finally { await Call("stop_debug", new JsonObject()); }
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

    [Theory]
    [InlineData("app-diagnostics.json", null, 0, null)]
    [InlineData("app-diagnostics.json", "app-diagnostics.json", 0, null)]
    [InlineData("app-diagnostics.json", "app-diagnostics.json", 1, "wait_json")]
    [InlineData("app-diagnostics.json", "z-fallback.json", 0, "poll")]
    [InlineData("app-diagnostics.json", "a-fallback.json", 0, null)]
    [InlineData("diagnostic", null, 0, null)]
    [InlineData("diagnostic", "a-fallback.json", 0, "poll")]
    [InlineData(null, null, 0, null)]
    [InlineData(null, "app-diagnostics.json", 0, "wait_json")]
    public async Task DeclaredOwnedLaunch_UsesOnlyFreshDiagnosticEvidence(
        string? prelaunchFile, string? publishedFile, int minutesLater, string? observedSource)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            const string directory = "launch-reports";
            string advertised = prelaunchFile ?? "app-diagnostics.json";
            string reports = Directory.CreateDirectory(Path.Combine(scratch, directory)).FullName;
            var before = DateTime.UnixEpoch.AddDays(20_000);
            if (prelaunchFile is not null)
            {
                string stale = Path.Combine(reports, prelaunchFile);
                await WriteReportAsync(stale, "prelaunch-marker");
                File.SetLastWriteTimeUtc(stale, before);
            }

            await using var driver = await ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
                ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"], StartupDirectory: scratch,
                FixtureConfiguration: new FixtureConfiguration(LifecycleMode: "all-stop"),
                AdditionalEnvironment: new Dictionary<string, string?>
                {
                    ["NETCOREDBG_PROJECT_ROOT"] = scratch, ["MCP_PROJECT_ROOT"] = null,
                    ["CONTROLLED_DAP_HOLD_LAUNCH_RESPONSE"] = "1",
                }));
            string program = Path.Combine(scratch, Path.GetFileName(driver.InertProgramPath));
            File.Copy(driver.InertProgramPath, program);
            var plan = Plan(Diagnostic());
            plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject
            {
                ["kind"] = "isolated_profile.launch",
                ["app_diagnostics"] = new JsonObject { ["evidence_dir"] = directory, ["file_name"] = advertised },
                ["launch"] = new JsonObject { ["program"] = program, ["cwd"] = scratch, ["pre_build"] = false },
            }) };
            plan["cleanup"] = new JsonObject { ["steps"] = new JsonArray(new JsonObject { ["kind"] = "debug.stop" },
                new JsonObject { ["kind"] = "process.registry.assert_empty" }) };

            string marker = Guid.NewGuid().ToString("N");
            string? published = publishedFile is null ? null : Path.Combine(reports, publishedFile);
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(15));
            var execution = CallPlanAsync(driver, "run_runtime_smoke", plan, "observe-owned-launch");
            try
            {
                var reached = driver.WaitForFixtureRecordAsync("launch-response-gated", deadline.Token);
                if (await Task.WhenAny(execution, reached) == execution)
                    Assert.Fail((await execution).ToJsonString());
                await reached;
                var launch = Assert.Single(await driver.ReadNativeActionsAsync(), entry => entry.Command == "launch");
                var env = JsonNode.Parse(Assert.IsType<string>(launch.Detail))?["arguments"]?["env"];
                Assert.Equal($"{directory}/{advertised}", (string?)env?["NETCOREDBG_MCP_APP_DIAGNOSTICS_PATH"]);
                if (published is not null)
                {
                    await WriteReportAsync(published, marker);
                    File.SetLastWriteTimeUtc(published, before.AddMinutes(minutesLater));
                }
            }
            finally { driver.ReleaseThreadsResponse(); }

            var body = await execution.WaitAsync(deadline.Token);
            Assert.Equal("PASS", (string?)body["baseline"]?["status"]);
            Assert.Equal("PASS", (string?)body["cleanup"]?["status"]);
            Assert.Equal(0, (int?)body["cleanup"]?["process_registry_after"]);
            var result = Observation(body);
            bool observed = observedSource is not null;
            string field = observedSource ?? "poll";
            string status = observed ? "PASS" : "BLOCKED";
            Assert.Equal(status, (string?)body["status"]);
            Assert.Equal(status, (string?)result["status"]);
            var value = Assert.IsType<JsonObject>(result["value"]);
            var acquisition = Assert.IsType<JsonObject>(value[field]);
            Assert.Null(value[field == "poll" ? "wait_json" : "poll"]);
            Assert.Equal(field == "poll" ? directory : $"{directory}/{advertised}", (string?)acquisition["path"]);
            Assert.Equal(observed, (bool?)acquisition["observed"]);
            Assert.Equal(1, (int?)acquisition["polls"]);
            Assert.Equal(0, (int?)acquisition["timeout_ms"]);
            Assert.Equal(observed ? published : null, (string?)acquisition["matched_path"]);
            var manifest = Assert.IsType<JsonObject>(value["manifest"]?["sources"]?[0]);
            Assert.Equal($"app_diagnostics.{field}", (string?)manifest["id"]);
            bool hasDirectoryCursor = field == "poll" && prelaunchFile == "app-diagnostics.json";
            long UnixNanoseconds(DateTime time) => (time - DateTime.UnixEpoch).Ticks * 100;
            if (hasDirectoryCursor)
            {
                Assert.Equal(prelaunchFile, (string?)acquisition["since"]?["name"]);
                Assert.Equal(UnixNanoseconds(before), (long?)acquisition["since"]?["mtime_ns"]);
            }
            else Assert.Null(acquisition["since"]);
            var observations = Assert.IsType<JsonArray>(value["observations"]);
            if (observed)
            {
                Assert.Equal("APP_DIAGNOSTICS_OBSERVED", (string?)manifest["classification"]);
                Assert.Equal(publishedFile, (string?)manifest["artifact_path"]);
                Assert.Equal(publishedFile, (string?)acquisition["cursor"]?["name"]);
                Assert.Equal(UnixNanoseconds(before.AddMinutes(minutesLater)), (long?)acquisition["cursor"]?["mtime_ns"]);
                Assert.Equal(marker, (string?)Assert.Single(observations)?["value"]?["marker"]);
            }
            else
            {
                string reason = hasDirectoryCursor ? "diagnostic JSON not observed after since cursor" : "diagnostic JSON not observed";
                Assert.Equal(reason, (string?)result["reason"]);
                Assert.Equal(reason, (string?)acquisition["reason"]);
                Assert.Equal(hasDirectoryCursor ? "APP_DIAGNOSTICS_STALE" : "APP_DIAGNOSTICS_MISSING", (string?)manifest["classification"]);
                Assert.Null(manifest["artifact_path"]);
                Assert.Null(acquisition["cursor"]);
                Assert.Empty(observations);
            }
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
