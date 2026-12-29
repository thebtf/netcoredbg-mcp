using System.Text.Json.Nodes;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

[Collection(NetCoreDbgSessionProcessCollection.Name)]
public sealed class LegacySmokeEvidencePackTests
{
    [Fact]
    public async Task NamedDiagnostics_OnlyOwnerReadsMaterializeThePackBesideTheMatchedReport()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string reports = Directory.CreateDirectory(Path.Combine(scratch, "reports.v1")).FullName;
            string report = Path.Combine(reports, "snapshot-ready.json");
            string manifestPath = Path.Combine(reports, "pack-manifest.json");
            await File.WriteAllTextAsync(report, """
                {"observations":[{"kind":"app.snapshot","status":"PASS","value":{"marker":"private-observation"}}]}
                """);
            var plan = JsonNode.Parse("""
                {"schema":"netcoredbg.runtime_smoke.v2","name":"report-plan","cases":[{"id":"report","transitions":[
                  {"id":"observe","action":{"kind":"ui.noop"},"settle":{"idle_ms":0},"probes":[
                    {"kind":"app_diagnostics","name":"published","phase":"after","schema":"netcoredbg.runtime_smoke.diagnostics.v1",
                     "app":{"name":"Headless"},"status":"PASS","observations":[],"redaction":{"omit_fields":["raw_tree"]},
                     "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768},
                     "wait_json":{"pattern":"snapshot-*.json","timeout_ms":0}}]}]}]}
                """)!.AsObject();
            plan["cases"]![0]!["transitions"]![0]!["probes"]![0]!["wait_json"]!["path"] = reports;
            await using var driver = await StartAsync(scratch);
            var started = await CallAsync(driver, "runtime_smoke_run_plan", new JsonObject { ["plan"] = plan, ["agent_mode"] = false });
            Assert.Equal("RUNNING", (string?)started["status"]);
            string runId = Assert.IsType<string>((string?)started["run_id"]);
            AssertDescriptor(started, "published", "PASS", false);
            Assert.False(File.Exists(manifestPath));

            var waited = await CallAsync(driver, "runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 });
            AssertBundle(waited, runId, "published", "PASS", true);
            var manifest = JsonNode.Parse(await File.ReadAllTextAsync(manifestPath))!.AsObject();
            Assert.Equal("netcoredbg.runtime_smoke.evidence_pack", (string?)manifest["schema"]);
            Assert.Equal("1.0", (string?)manifest["schema_version"]);
            Assert.Equal(runId, (string?)manifest["run_id"]);
            Assert.Equal("published", (string?)manifest["pack_id"]);
            Assert.Equal(".", (string?)manifest["evidence_dir"]);
            var source = Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(manifest["sources"])));
            Assert.Equal("app_diagnostics.wait_json", (string?)source["id"]);
            Assert.Equal("app_diagnostics", (string?)source["kind"]);
            Assert.Equal("APP_DIAGNOSTICS_OBSERVED", (string?)source["classification"]);
            Assert.Equal("PASS", (string?)source["status"]);
            Assert.Equal("snapshot-ready.json", (string?)source["artifact_path"]);
            Assert.Equal(1, (int?)source["redaction"]?["omitted_count"]);
            Assert.Equal(32768, (int?)source["limits"]?["max_json_bytes"]);
            Assert.False(source.ContainsKey("value"));
            Assert.DoesNotContain("private-observation", manifest.ToJsonString(), StringComparison.Ordinal);
            foreach (string field in new[] { "cleanup", "freshness", "redaction", "limits" })
            {
                var rollup = Assert.IsType<JsonObject>(manifest["rollups"]?[field]);
                Assert.Equal("PASS", (string?)rollup["status"]);
                Assert.Equal("app_diagnostics.wait_json", (string?)Assert.Single(Assert.IsType<JsonArray>(rollup["source_ids"])));
            }

            var run = new JsonObject { ["run_id"] = runId };
            var retained = await CallAsync(driver, "runtime_smoke_get_result", run);
            var value = retained["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"];
            Assert.Equal(report, (string?)value?["wait_json"]?["matched_path"]);
            Assert.Equal("private-observation", (string?)value?["observations"]?[0]?["value"]?["marker"]);

            File.Delete(manifestPath);
            var denied = await CallAsync(driver, "runtime_smoke_evidence_bundle", run, "other-reader");
            Assert.Equal("FAIL", (string?)denied["status"]);
            Assert.False(denied.ContainsKey("pack_manifest"));
            Assert.Null(denied["result"]);
            Assert.False(File.Exists(manifestPath));
            var bundle = await CallAsync(driver, "runtime_smoke_evidence_bundle", run);
            AssertBundle(bundle, runId, "published", "PASS", true);
            Assert.True(JsonNode.DeepEquals(manifest, JsonNode.Parse(await File.ReadAllTextAsync(manifestPath))));

            File.Delete(manifestPath);
            var delta = await CallAsync(driver, "runtime_smoke_get_event_delta", DeltaArguments(runId));
            Assert.True((bool?)delta["final"]);
            Assert.Equal(runId, (string?)delta["run_id"]);
            AssertDescriptor(delta, "published", "PASS", true);
            Assert.True(JsonNode.DeepEquals(manifest, JsonNode.Parse(await File.ReadAllTextAsync(manifestPath))));
            Assert.False(File.Exists(Path.Combine(scratch, "pack-manifest.json")));

            await File.WriteAllTextAsync(manifestPath, "unrelated user file");
            var occupied = await CallAsync(driver, "runtime_smoke_evidence_bundle", run);
            AssertBundle(occupied, runId, "published", "PASS", false);
            Assert.Equal("unrelated user file", await File.ReadAllTextAsync(manifestPath));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DisagreeingOracle_ReportsBlockedPackWithoutUsingSourceFilesAsAnEvidenceDirectory()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            string left = Path.Combine(scratch, "left.json");
            string right = Path.Combine(scratch, "right.json");
            await File.WriteAllTextAsync(left, """{"status":"Ready"}""");
            await File.WriteAllTextAsync(right, """{"status":"Busy"}""");
            static JsonObject Source(string id, string path) => new()
            {
                ["id"] = id,
                ["probe"] = new JsonObject { ["kind"] = "file.json", ["path"] = path, ["jsonpath"] = "$.status" },
            };
            var probe = JsonNode.Parse("""
                {"kind":"oracle_pack","schema":"netcoredbg.runtime_smoke.diagnostics.v1","id":"status-pack","status":"PASS",
                 "checks":[],"limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768}}
                """)!.AsObject();
            probe["sources"] = new JsonArray(Source("left", left), Source("right", right));
            await using var driver = await StartAsync(scratch);
            var started = await CallAsync(driver, "runtime_smoke_run_probe", new JsonObject { ["name"] = "compare-status", ["probe"] = probe });
            Assert.Equal("RUNNING", (string?)started["status"]);
            string runId = Assert.IsType<string>((string?)started["run_id"]);
            AssertDescriptor(started, "status-pack", "PASS", false);
            var waited = await CallAsync(driver, "runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 5000 });
            AssertBundle(waited, runId, "status-pack", "BLOCKED", false);
            var bundle = await CallAsync(driver, "runtime_smoke_evidence_bundle", new JsonObject { ["run_id"] = runId });
            AssertBundle(bundle, runId, "status-pack", "BLOCKED", false);
            var delta = await CallAsync(driver, "runtime_smoke_get_event_delta", DeltaArguments(runId));
            Assert.True((bool?)delta["final"]);
            Assert.Equal("PASS", (string?)delta["status"]);
            AssertDescriptor(delta, "status-pack", "BLOCKED", false);
            Assert.False(File.Exists(Path.Combine(scratch, "pack-manifest.json")));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task GeneratedProbe_PreservesLaunchContractAndNeverReplacesANewerRunsManifest()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var args = JsonNode.Parse("""
                {"name":"app-diagnostics-probe","probe":{"kind":"app_diagnostics","schema":"netcoredbg.runtime_smoke.diagnostics.v1",
                 "app":{"name":"Headless"},"status":"BLOCKED","observations":[],"redaction":{"omit_fields":[]},
                 "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768}}}
                """)!.AsObject();
            string directory = Path.Combine(scratch, ".agent", "runtime-smoke", "app-diagnostics", "app-diagnostics-probe");
            string path = Path.Combine(directory, "pack-manifest.json");
            Assert.False(Directory.Exists(directory));
            await using var driver = await StartAsync(scratch);
            async Task<string> Publish(string owner)
            {
                var started = await CallAsync(driver, "runtime_smoke_run_probe", args, owner);
                string id = Assert.IsType<string>((string?)started["run_id"]);
                var expected = Assert.IsType<JsonObject>(started["generated_plan"]?["diagnostic_launch"]);
                var result = await CallAsync(driver, "runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = id, ["timeout_ms"] = 5000 }, owner);
                AssertBundle(result, id, "app-diagnostics-probe", "BLOCKED", true);
                Assert.True(JsonNode.DeepEquals(expected, result["diagnostic_launch"]));
                Assert.True(JsonNode.DeepEquals(expected, result["result"]?["diagnostic_launch"]));
                Assert.Equal(id, (string?)JsonNode.Parse(await File.ReadAllTextAsync(path))?["run_id"]);
                return id;
            }
            var first = await Publish("first");
            var second = await Publish("second");
            var reread = await CallAsync(driver, "runtime_smoke_evidence_bundle", new JsonObject { ["run_id"] = first }, "first");
            AssertBundle(reread, first, "app-diagnostics-probe", "BLOCKED", false);
            Assert.Equal(second, (string?)JsonNode.Parse(await File.ReadAllTextAsync(path))?["run_id"]);
            const string other = """{"schema":"netcoredbg.runtime_smoke.evidence_pack","run_id":"unrelated"}""";
            await File.WriteAllTextAsync(path, other);
            var occupied = await CallAsync(driver, "runtime_smoke_evidence_bundle", new JsonObject { ["run_id"] = second }, "second");
            AssertDescriptor(occupied, "app-diagnostics-probe", "BLOCKED", false);
            Assert.Equal(other, await File.ReadAllTextAsync(path));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task MissingRelativeReport_UsesConsumerDirectoryAndRefusesAnOutsideParent()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var project = Directory.CreateDirectory(Path.Combine(scratch, "project")).FullName;
            var cwd = Directory.CreateDirectory(Path.Combine(project, "consumer")).FullName;
            await using var driver = await StartAsync(project, cwd);
            var args = JsonNode.Parse("""
                {"name":"missing","probe":{"kind":"app_diagnostics","schema":"netcoredbg.runtime_smoke.diagnostics.v1",
                 "app":{"name":"Headless"},"status":"PASS","observations":[],"redaction":{"omit_fields":[]},
                 "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768},"wait_json":{"timeout_ms":0}}}
                """)!.AsObject();
            foreach (var target in new[] { "reports", "../../outside" })
            {
                args["probe"]!["wait_json"]!["path"] = target + "/missing.json";
                var start = await CallAsync(driver, "runtime_smoke_run_probe", args);
                AssertDescriptor(start, "missing", "PASS", false);
                var id = Assert.IsType<string>((string?)start["run_id"]);
                var result = await CallAsync(driver, "runtime_smoke_wait_for_result", new JsonObject { ["run_id"] = id, ["timeout_ms"] = 5000 });
                AssertDescriptor(result, "Headless", "BLOCKED", target == "reports");
                if (target == "reports")
                {
                    var manifest = JsonNode.Parse(await File.ReadAllTextAsync(Path.Combine(cwd, "reports", "pack-manifest.json")));
                    Assert.Equal(id, (string?)manifest?["run_id"]);
                    Assert.Equal("Headless", (string?)manifest?["pack_id"]);
                    Assert.Equal("APP_DIAGNOSTICS_MISSING", (string?)manifest?["sources"]?[0]?["classification"]);
                }
            }
            Assert.False(Directory.Exists(Path.Combine(project, "reports")));
            Assert.False(Directory.Exists(Path.Combine(scratch, "outside")));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    private static Task<ModernMcpProcessDriver> StartAsync(string root, string? startup = null) => ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
        ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"], StartupDirectory: startup ?? root,
        AdditionalEnvironment: new Dictionary<string, string?> { ["NETCOREDBG_PROJECT_ROOT"] = root, ["MCP_PROJECT_ROOT"] = null }));

    private static async Task<JsonObject> CallAsync(ModernMcpProcessDriver driver, string tool, JsonObject arguments, string owner = "pack-reader")
    {
        var response = ModernMcpProcessDriver.RequireResult(await driver.CallToolRawAsync(tool, arguments,
            new JsonObject { ["muxSessionId"] = owner }, new RequestId(Guid.NewGuid().ToString("N")), timeout: TimeSpan.FromSeconds(10)));
        var body = Assert.IsType<JsonObject>(ModernMcpProcessDriver.LegacyPayload(response));
        return Assert.IsType<JsonObject>(body["data"]);
    }

    private static JsonObject DeltaArguments(string runId) => new()
    {
        ["cursor"] = new JsonObject { ["run_id"] = runId, ["after_cursor"] = 0 },
    };

    private static void AssertBundle(JsonObject bundle, string runId, string packId, string status, bool materialized)
    {
        Assert.True((bool?)bundle["final"]);
        Assert.Equal(runId, (string?)bundle["run_id"]);
        Assert.Equal(status, (string?)bundle["status"]);
        Assert.Equal(status, (string?)bundle["result"]?["status"]);
        AssertDescriptor(bundle, packId, status, materialized);
        Assert.True(JsonNode.DeepEquals(bundle["pack_manifest"], bundle["result"]?["pack_manifest"]));
    }

    private static void AssertDescriptor(JsonObject data, string packId, string status, bool materialized)
    {
        var descriptor = Assert.IsType<JsonObject>(data["pack_manifest"]);
        Assert.Equal(packId, (string?)descriptor["pack_id"]);
        Assert.Equal(status, (string?)descriptor["status"]);
        Assert.Equal("pack-manifest.json", (string?)descriptor["manifest_ref"]);
        Assert.Equal(materialized, (bool?)descriptor["materialized"]);
    }
}
