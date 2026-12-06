using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeSelectionFailureTests
{
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;
    private const string Prefix = "NetCoreDbg.Mcp.Stateless.DebugAdapter.";

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    [InlineData(true, true)]
    public async Task SelectionErrorAndPendingEffectHaveDifferentRecovery(bool durable, bool unknown)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var effectType = assembly.GetType(Prefix + "LegacyRuntimeSmokeEffect", true)!;
        var effect = Activator.CreateInstance(effectType, nonPublic: true)!;
        var type = assembly.GetType(Prefix + "LegacyRuntimeSmokeRuns", true)!;
        var registry = Activator.CreateInstance(type, nonPublic: true)!;
        var direct = type.GetMethod("RunDirectAsync", Instance)!;
        var mark = effectType.GetMethod("MarkEvaluationDispatched", Instance)!;
        var path = Path.Combine(OperatingSystem.IsWindows() ? Path.GetTempPath() : "/dev/shm", $"smoke-selection-{Guid.NewGuid():N}.json");
        using (var stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            stream.Write("{\"items\":[4]}"u8);
        try
        {
            JsonObject FileProbe(string selector) => new() { ["kind"] = "file.json", ["phase"] = "after", ["path"] = path, ["jsonpath"] = selector };
            static JsonObject Plan(params JsonNode[] probes) => new()
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject
                {
                    ["transitions"] = new JsonArray(new JsonObject
                    {
                        ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                        ["probes"] = new JsonArray(probes)
                    })
                })
            };
            var plan = Plan(new JsonObject { ["kind"] = "debug.evaluate", ["phase"] = "after", ["expression"] = "6 * 7" }, FileProbe("$.items[::0]"));
            int observations = 0;
            Func<JsonObject, CancellationToken, Task<JsonObject>> observe = (_, _) =>
            {
                observations++;
                mark.Invoke(effect, null);
                return Task.FromResult(unknown
                    ? new JsonObject { ["kind"] = "debug.evaluate", ["status"] = "IMPASSE", ["outcome_unknown"] = true, ["reason"] = "Do not retry automatically." }
                    : new JsonObject { ["kind"] = "debug.evaluate", ["status"] = "PASS", ["value"] = "42" });
            };
            if (durable)
            {
                var method = assembly.GetType(Prefix + "LegacyRuntimeSmokeFileRunner", true)!.GetMethods(BindingFlags.Static | BindingFlags.NonPublic)
                    .Single(m => m.Name == "RunAsync" && m.GetParameters().Length == 4);
                Func<JsonObject, CancellationToken, Task<JsonObject>> run = (p, t) => (Task<JsonObject>)method.Invoke(null, [p, t, observe, effect])!;
                var started = (JsonObject)type.GetMethod("StartWithRunner", Instance)!.Invoke(registry, [plan, "test", run, effect])!;
                var id = started["run_id"]!.GetValue<string>();
                await (Task<JsonObject>)type.GetMethod("WaitForResultAsync", Instance)!.Invoke(registry, [id, "test", 5000, 100, 0, 8, CancellationToken.None])!;
                var result = (JsonObject)type.GetMethod("GetResult", Instance)!.Invoke(registry, [id, "test"])!;
                Assert.True((bool?)result["final"]);
                Assert.Equal(unknown ? "IMPASSE" : "FAIL", (string?)result["status"]);
                if (!unknown)
                {
                    Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
                    Assert.Equal("ValueError", (string?)result["exception"]?["type"]);
                    Assert.Equal("slice step cannot be zero", (string?)result["exception"]?["message"]);
                    Assert.True(JsonNode.DeepEquals(result["exception"], result["compact"]?["exception"]));
                }
            }
            else
            {
                var active = (Task<JsonObject>)direct.Invoke(registry, [plan, observe, "test", effect, CancellationToken.None])!;
                if (unknown) Assert.Equal("IMPASSE", (string?)(await active)["status"]);
                else
                {
                    var error = await Record.ExceptionAsync(async () => { await active; });
                    Assert.Equal("slice step cannot be zero", error?.Message);
                }
            }
            Assert.Equal(1, observations);
            var cleanup = (JsonObject)type.GetMethod("CleanupContract", Instance)!.Invoke(registry, ["test", null])!;
            Assert.Equal(unknown, (bool?)cleanup["contaminated"]);
            var next = await (Task<JsonObject>)direct.Invoke(registry, [Plan(FileProbe("$.items[0]")), null, "test", null, CancellationToken.None])!;
            Assert.Equal(unknown ? "BLOCKED" : "PASS", (string?)next["status"]);
            if (!unknown) Assert.Equal(4L, (long?)next["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0]?["value"]);
        }
        finally { File.Delete(path); }
    }
}
