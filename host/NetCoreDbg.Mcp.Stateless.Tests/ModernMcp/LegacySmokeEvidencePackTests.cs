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

    private static Task<ModernMcpProcessDriver> StartAsync(string root) => ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
        ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"], StartupDirectory: root,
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
