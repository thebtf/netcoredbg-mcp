using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class FileJsonResponseBudgetTests
{
    [Theory]
    [InlineData("1", true, 1L)]
    [InlineData("1e0", true, 1L)]
    [InlineData("1.00", true, 1L)]
    [InlineData("1.5", false, 0L)]
    public void OutputProbeAndOutputAssertionUseTheSameIntegralCount(string number, bool accepted, long limit)
    {
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var reader = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.JsonIntegerInput", true)!;
        using var document = JsonDocument.Parse(number);
        foreach (var (type, input) in new (Type, object)[] { (typeof(JsonElement), document.RootElement), (typeof(JsonNode), JsonNode.Parse(number)!) })
        {
            var method = reader.GetMethod("TryRead", BindingFlags.NonPublic | BindingFlags.Static, null,
                [type, typeof(long).MakeByRefType()], null)!;
            object?[] parameters = [input, 0L];
            Assert.Equal(accepted, (bool)method.Invoke(null, parameters)!);
            if (accepted) Assert.Equal(limit, (long)parameters[1]!);
        }
    }

    [Theory]
    [InlineData(30_000, 1, 0)] // The selected strings fit individually, but five projections do not.
    [InlineData(20_000, 2, 1)] // One full result still fits and must be preserved.
    [InlineData(10_000, 2, 2)]
    public async Task KeepsWholeSelectionsOrExplainsWhichDidNotFit(int length, int count, int expectedPasses)
    {
        var path = Path.GetTempFileName();
        try
        {
            var items = new[] { new string('a', length), new string('b', length) };
            await File.WriteAllTextAsync(path, JsonSerializer.Serialize(new { items }));
            var probes = new JsonArray();
            for (int i = 0; i < count; i++) probes.Add(new JsonObject
            {
                ["kind"] = "file.json",
                ["name"] = $"sample{i}",
                ["phase"] = "after",
                ["path"] = path,
                ["jsonpath"] = "$.items[*]"
            });
            var plan = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject
                { ["id"] = "bounded", ["transitions"] = new JsonArray(new JsonObject { ["probes"] = probes, ["settle"] = new JsonObject { ["idle_ms"] = 0 } }) })
            };
            var type = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
                Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
                .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", throwOnError: true)!;
            var run = type.GetMethod("RunAsync", BindingFlags.Static | BindingFlags.NonPublic, null, [typeof(JsonNode), typeof(CancellationToken)], null)!;
            var result = await (Task<JsonObject>)run.Invoke(null, [plan, CancellationToken.None])!;
            var item = result["cases"]![0]!;
            var transition = item["transitions"]![0]!;
            var rows = transition["probes"]!["after"]!.AsArray();
            Assert.Equal(count, rows.Count);
            Assert.Equal(expectedPasses, rows.Count(row => (string?)row!["status"] == "PASS"));
            Assert.Equal(expectedPasses == count ? "PASS" : "BLOCKED", (string?)result["status"]);
            Assert.Equal("PASS", (string?)result["cleanup"]!["status"]);
            Assert.InRange(Encoding.UTF8.GetByteCount(result.ToJsonString()), 1, 256 * 1024);
            foreach (var row in rows.OfType<JsonObject>())
            {
                var key = row["path"]!.GetValue<string>();
                if ((string?)row["status"] == "BLOCKED")
                {
                    Assert.Contains("response budget", (string?)row["reason"]);
                    Assert.Null(row["value"]);
                    Assert.Null(transition["after"]![key]);
                    Assert.Null(item["diff"]![key]);
                }
                else
                {
                    Assert.Equal(items, row["value"]!.Deserialize<string[]>());
                    Assert.True(JsonNode.DeepEquals(row["value"], transition["after"]![key]));
                    Assert.True(JsonNode.DeepEquals(row["value"], item["diff"]![key]!["to"]));
                }
            }
        }
        finally { File.Delete(path); }
    }
}
