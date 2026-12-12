using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class DarwinFilePlanContractTests
{
    [Theory]
    [InlineData("direct")]
    [InlineData("inline-durable")]
    [InlineData("json")]
    [InlineData("yaml")]
    [InlineData("relative-json")]
    public async Task SupportedPlanReadsThePublishedMarker(string route)
    {
        if (!OperatingSystem.IsMacOSVersionAtLeast(15, 5)) return;
        using var files = new FilePlanFixture();
        var marker = Path.Combine(route == "direct" ? files.Root : files.Project, "state.json");
        var witness = Guid.NewGuid().ToString("N");
        var plan = Plan(marker, witness);
        var planPath = Path.Combine(files.Project, route == "yaml" ? "plan.yaml" : "plan.json");
        var input = route is "direct" or "inline-durable" ? new JsonObject { ["plan"] = plan } :
            new JsonObject { ["plan_path"] = route == "relative-json" ? Path.GetRelativePath(files.Root, planPath) : planPath };
        if (input.ContainsKey("plan_path"))
        {
            await File.WriteAllTextAsync(planPath, route != "yaml" ? plan.ToJsonString() : $$"""
                schema: netcoredbg.runtime_smoke.v2
                cases:
                - id: file-state
                  transitions:
                  - action: { kind: noop }
                    settle: { idle_ms: 0 }
                    probes:
                    - kind: file.json
                      phase: after
                      path: {{JsonSerializer.Serialize(marker)}}
                      jsonpath: $.run_id
                      expected: {{JsonSerializer.Serialize(witness)}}
                """);
        }

        await using var driver = await files.StartAsync();
        var validation = ReadData(await driver.CallToolAsync("runtime_smoke_validate_plan", input));
        Assert.Equal("PASS", (string?)validation["status"]);
        Assert.True((bool?)validation["can_run"]);
        Assert.Equal(1, (int?)validation["case_count"]);
        Assert.Null(validation["run_id"]);
        Assert.Empty(Assert.IsType<JsonArray>(validation["validation_errors"]));
        if (input.ContainsKey("plan_path"))
        {
            var source = Assert.IsType<JsonObject>(validation["plan_source"]);
            Assert.Equal("file", (string?)source["kind"]);
            Assert.Equal(planPath, (string?)source["path"]);
            Assert.Equal(route == "yaml" ? "yaml" : "json", (string?)source["format"]);
        }
        else Assert.Null(validation["plan_source"]);
        Assert.False(File.Exists(marker));
        await File.WriteAllTextAsync(marker, new JsonObject { ["run_id"] = witness }.ToJsonString());

        JsonObject result;
        if (route == "direct") result = ReadData(await driver.CallToolAsync("run_runtime_smoke", input));
        else
        {
            var admission = ReadData(await driver.CallToolAsync("runtime_smoke_run_plan", input));
            var runId = Assert.IsType<string>((string?)admission["run_id"]);
            Assert.False(string.IsNullOrWhiteSpace(runId));
            var waited = ReadData(await driver.CallToolAsync("runtime_smoke_wait_for_result",
                new JsonObject { ["run_id"] = runId, ["timeout_ms"] = 1000 }));
            Assert.True((bool?)waited["final"]);
            result = ReadData(await driver.CallToolAsync("runtime_smoke_get_result", new JsonObject { ["run_id"] = runId }));
            Assert.Equal(runId, (string?)result["run_id"]);
            Assert.True((bool?)result["final"]);
        }

        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal(1, (int?)result["action_count"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        var probeResult = AfterProbe(result);
        Assert.Equal("PASS", (string?)probeResult["status"]);
        Assert.Equal("file.json", (string?)probeResult["kind"]);
        Assert.Equal("$.run_id", (string?)probeResult["jsonpath"]);
        Assert.Equal(marker, (string?)probeResult["resolved_path"]);
        Assert.Equal(witness, (string?)probeResult["value"]);
    }

    [Theory]
    [InlineData("directory")]
    [InlineData("fifo")]
    [InlineData("oversize")]
    public async Task FileProbeRefusesUnsafeInputAndCanStillObserveAnOrdinaryFile(string kind)
    {
        if (!OperatingSystem.IsMacOSVersionAtLeast(15, 5)) return;
        using var files = new FilePlanFixture();
        var path = Path.Combine(files.Project, "invalid.json");
        if (kind == "directory") Directory.CreateDirectory(path);
        else if (kind == "fifo") Assert.Equal(0, MakeFifo(path, 0x180));
        else
        {
            using var oversized = File.Create(path);
            oversized.SetLength(16 * 1024 * 1024 + 1);
        }

        await using var driver = await files.StartAsync();
        var refused = ReadData(await driver.CallToolAsync("run_runtime_smoke", new JsonObject { ["plan"] = Plan(path, "wrong") }));
        Assert.Equal("FAIL", (string?)refused["status"]);
        Assert.Equal("PASS", (string?)refused["cleanup"]?["status"]);
        var probe = AfterProbe(refused);
        Assert.Equal("FAIL", (string?)probe["status"]);
        Assert.Null(probe["value"]);
        Assert.Null(probe["evidence_ref"]);
        if (kind is "directory" or "fifo") Assert.Equal("file", (string?)probe["missing_side"]);

        var regular = Path.Combine(files.Project, "regular.json");
        await File.WriteAllTextAsync(regular, """{"run_id":"after-refusal"}""");
        var next = ReadData(await driver.CallToolAsync("run_runtime_smoke",
            new JsonObject { ["plan"] = Plan(regular, "after-refusal") }));
        Assert.Equal("PASS", (string?)next["status"]);
        Assert.Equal("after-refusal", (string?)AfterProbe(next)["value"]);
    }

    [Theory]
    [InlineData("outside", "plan_path validation failed")]
    [InlineData("malformed-json", "plan_path JSON parse failed")]
    [InlineData("malformed-yaml", "plan_path YAML parse failed")]
    public async Task PlanInputRefusalDoesNotAllocateADurableRun(string kind, string reason)
    {
        if (!OperatingSystem.IsMacOSVersionAtLeast(15, 5)) return;
        using var files = new FilePlanFixture();
        var path = kind == "outside" ? Path.Combine(files.Root, "outside.json") :
            Path.Combine(files.Project, kind == "malformed-json" ? "bad.json" : "bad.yaml");
        var text = kind switch
        {
            "outside" => Plan(Path.Combine(files.Project, "would-read.json"), "not-observed").ToJsonString(),
            "malformed-json" => "{",
            _ => "cases: [",
        };
        await File.WriteAllTextAsync(path, text);
        var input = new JsonObject { ["plan_path"] = Path.GetRelativePath(files.Root, path) };

        await using var driver = await files.StartAsync();
        foreach (var tool in new[] { "runtime_smoke_validate_plan", "runtime_smoke_run_plan" })
        {
            var refusal = ReadData(await driver.CallToolAsync(tool, input));
            Assert.Equal("INVALID_SETUP", (string?)refusal["status"]);
            Assert.False((bool?)refusal["can_run"]);
            Assert.Null(refusal["run_id"]);
            var error = Assert.IsAssignableFrom<JsonValue>(Assert.Single(Assert.IsType<JsonArray>(refusal["validation_errors"])));
            Assert.StartsWith(reason, error.GetValue<string>());
        }
    }

    private static JsonObject Plan(string path, string expected) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.v2",
        ["cases"] = new JsonArray(new JsonObject
        {
            ["id"] = "file-state",
            ["transitions"] = new JsonArray(new JsonObject
            {
                ["action"] = new JsonObject { ["kind"] = "noop" },
                ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                ["probes"] = new JsonArray(new JsonObject
                {
                    ["kind"] = "file.json",
                    ["phase"] = "after",
                    ["path"] = path,
                    ["jsonpath"] = "$.run_id",
                    ["expected"] = expected,
                }),
            }),
        }),
    };

    private static JsonObject ReadData(CallToolResult result)
    {
        Assert.False(result.IsError);
        var payload = JsonNode.Parse(Assert.IsType<TextContentBlock>(Assert.Single(result.Content)).Text);
        return Assert.IsType<JsonObject>(payload?["data"]);
    }

    private static JsonObject AfterProbe(JsonObject result)
    {
        var item = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        var transition = Assert.Single(Assert.IsType<JsonArray>(item?["transitions"]));
        return Assert.IsType<JsonObject>(Assert.Single(Assert.IsType<JsonArray>(transition?["probes"]?["after"])));
    }

    private sealed class FilePlanFixture : IDisposable
    {
        internal string Root { get; } = Path.Combine("/private/tmp", $"native-darwin-file-plan-{Guid.NewGuid():N}");
        internal string Project => Path.Combine(Root, "project");

        internal FilePlanFixture() => Directory.CreateDirectory(Project);

        internal Task<ModernMcpProcessDriver> StartAsync() => ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
            HostArguments: ["--legacy-compat", "--project", Project], StartupDirectory: Root, ClientProtocolVersion: "2025-11-25"));

        public void Dispose() => Directory.Delete(Root, recursive: true);
    }

    [DllImport("libc", EntryPoint = "mkfifo", SetLastError = true)]
    private static extern int MakeFifo([MarshalAs(UnmanagedType.LPUTF8Str)] string path, ushort mode);
}
