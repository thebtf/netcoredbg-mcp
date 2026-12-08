using System.Reflection;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// The native file.json evidence measurement, driven over small synthetic values. What is pinned
/// here is that a value's charge is its exact wire length, that a number is charged its own
/// spelling rather than one unit, and that measurement stops at the bound instead of building a
/// buffer the size of the value.
/// </summary>
public sealed class FileJsonResponseBudgetTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;

    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    private static readonly Type Runner = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", throwOnError: true)!;

    private static readonly Type Selector = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyJsonPath", throwOnError: true)!;

    [Theory]
    [InlineData("1", 1)]
    [InlineData("1e0", 3)]
    [InlineData("1.00", 4)]
    [InlineData("-0", 2)]
    [InlineData("true", 4)]
    [InlineData("9007199254740993", 16)]
    public void ANumberOrLiteralKeepsItsOwnSpelling(string json, int expected)
    {
        // A bare null is the absent root, so the literal is exercised inside an array.
        Assert.Equal(expected, Wire(JsonNode.Parse(json)));
        Assert.Equal(6, Wire(JsonNode.Parse("[null]")));
        Assert.Equal(4, Bounded(null, 4));
    }

    [Theory]
    [InlineData("hello", 7)]
    [InlineData("he\"llo", 13)]
    [InlineData("a\nb", 6)]
    [InlineData("привет", 38)]
    [InlineData("", 2)]
    public void AStringIsChargedWithTheEncoderTheWriterUses(string text, int expected)
    {
        Assert.Equal(expected, Wire(JsonValue.Create(text)));
        Assert.Equal(expected, Bounded(JsonValue.Create(text), expected));
        Assert.Null(Bounded(JsonValue.Create(text), expected - 1));
    }

    [Fact]
    public void ContainersChargeTheirPunctuationAndTheirChildren()
    {
        Assert.Equal(2, Wire(JsonNode.Parse("{}")));
        Assert.Equal(2, Wire(JsonNode.Parse("[]")));
        Assert.Equal(7, Wire(JsonNode.Parse("""{"a":1}""")));
        Assert.Equal(5, Wire(JsonNode.Parse("[1,2]")));
        Assert.Equal(29, Wire(JsonNode.Parse("""{"a":1,"b":[true,false,null]}""")));
        Assert.Equal(Wire(JsonNode.Parse("""{"a":1,"b":[true,false,null]}""")),
            Bounded(JsonNode.Parse("""{"a":1,"b":[true,false,null]}"""), 29));
    }

    [Fact]
    public void AValueExactlyAtTheLimitIsMeasuredAndOneByteMoreIsNot()
    {
        var exact = new string('a', 98);
        int size = Wire(JsonValue.Create(exact));
        Assert.Equal(size, Bounded(JsonValue.Create(exact), size));
        Assert.Null(Bounded(JsonValue.Create(exact), size - 1));
    }

    [Fact]
    public void MeasurementStopsAtTheBoundWithoutBuildingAnOversizedBuffer()
    {
        // A few thousand digits is an ordinary decimal, not a stress input; what matters is that
        // a bound below its length returns null while its exact length is still available.
        var digits = new string('7', 4000);
        var number = JsonNode.Parse(digits)!;
        Assert.Equal(4000, Wire(number));
        Assert.Equal(4000, Bounded(number, 4000));
        Assert.Null(Bounded(number, 3999));
    }

    [Fact]
    public void RepeatedSelectedNumbersConsumeTheirOriginalSpellingBeforeClone()
    {
        var budgetType = Selector.GetNestedType("Budget", BindingFlags.NonPublic)!;
        var budget = Activator.CreateInstance(budgetType, BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public,
            null, [CancellationToken.None, 14], null)!;
        var reserve = budgetType.GetMethod("ReserveOutput", BindingFlags.Instance | BindingFlags.NonPublic)!;
        var number = JsonNode.Parse("10.000")!;
        reserve.Invoke(budget, [number]);
        reserve.Invoke(budget, [number]); // Two node units and twelve token bytes exactly fit.
        var failure = Assert.Throws<TargetInvocationException>(() => reserve.Invoke(budget, [number]));
        Assert.Contains("output size", failure.InnerException!.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void EscapingAcrossAChunkBoundaryKeepsTheExactWireLength()
    {
        var value = JsonValue.Create(string.Concat(Enumerable.Repeat("q\n\"\U0001F600", 72)));
        int bytes = Wire(value);
        Assert.Equal(bytes, Bounded(value, bytes));
        Assert.Null(Bounded(value, bytes - 1));
    }

    [Theory]
    [InlineData("1", true, 1L)]
    [InlineData("1e0", true, 1L)]
    [InlineData("1.00", true, 1L)]
    [InlineData("1.5", false, 0L)]
    public void OutputProbeAndOutputAssertionUseTheSameIntegralCount(string number, bool accepted, long limit)
    {
        var reader = Production.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.JsonIntegerInput", true)!;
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
    [InlineData(30_000, 1, 0, false)] // The selected strings fit individually, but five projections do not.
    [InlineData(20_000, 2, 1, false)] // One full result still fits and must be preserved.
    [InlineData(10_000, 2, 2, false)]
    [InlineData(20_000, 2, 1, true)]
    public async Task KeepsWholeSelectionsOrExplainsWhichDidNotFit(int length, int count, int expectedPasses, bool separateTransitions)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        // The probe requires a supported filesystem. On Linux the default temp location may be
        // OverlayFS, which the file observation refuses, so the file lives on /dev/shm instead.
        var path = Path.Combine(OperatingSystem.IsWindows() ? Path.GetTempPath() : "/dev/shm", $"smoke-budget-{Guid.NewGuid():N}.json");
        try
        {
            var items = new[] { new string('a', length), new string('b', length) };
            using (var stream = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None))
            {
                var body = JsonSerializer.SerializeToUtf8Bytes(new { items });
                stream.Write(body);
            }
            var probes = new JsonArray();
            for (int i = 0; i < count; i++) probes.Add(new JsonObject
            {
                ["kind"] = "file.json",
                ["name"] = $"sample{i}",
                ["phase"] = "after",
                ["path"] = path,
                ["jsonpath"] = "$.items[*]"
            });
            var transitions = new JsonArray();
            if (separateTransitions)
            {
                foreach (var probe in probes)
                    transitions.Add(new JsonObject { ["probes"] = new JsonArray(probe!.DeepClone()), ["settle"] = new JsonObject { ["idle_ms"] = 0 } });
            }
            else transitions.Add(new JsonObject { ["probes"] = probes, ["settle"] = new JsonObject { ["idle_ms"] = 0 } });
            var plan = new JsonObject
            {
                ["schema"] = "netcoredbg.runtime_smoke.v2",
                ["cases"] = new JsonArray(new JsonObject { ["id"] = "bounded", ["transitions"] = transitions })
            };
            var run = Runner.GetMethod("RunAsync", BindingFlags.Static | BindingFlags.NonPublic, null,
                [typeof(JsonNode), typeof(CancellationToken)], null)!;
            var result = await (Task<JsonObject>)run.Invoke(null, [plan, CancellationToken.None])!;
            var item = result["cases"]![0]!;
            var returned = item["transitions"]!.AsArray();
            Assert.Equal(separateTransitions ? count : 1, returned.Count);
            var rows = returned.SelectMany(transition => transition!["probes"]!["after"]!.AsArray().OfType<JsonObject>()
                .Select(row => (Row: row, Transition: transition))).ToArray();
            Assert.Equal(count, rows.Length);
            if (separateTransitions)
            {
                Assert.Equal("PASS", (string?)rows[0].Row["status"]);
                Assert.Equal("BLOCKED", (string?)rows[1].Row["status"]);
            }
            Assert.Equal(expectedPasses, rows.Count(entry => (string?)entry.Row["status"] == "PASS"));
            Assert.Equal(expectedPasses == count ? "PASS" : "BLOCKED", (string?)result["status"]);
            Assert.Equal("PASS", (string?)result["cleanup"]!["status"]);
            Assert.InRange(Encoding.UTF8.GetByteCount(result.ToJsonString()), 1, 256 * 1024);
            foreach (var (row, transition) in rows)
            {
                var key = row["path"]!.GetValue<string>();
                if ((string?)row["status"] == "BLOCKED")
                {
                    Assert.Contains("response budget", (string?)row["reason"]);
                    Assert.Null(row["value"]);
                    Assert.Null(transition!["after"]![key]);
                    Assert.Null(item["after"]![key]);
                    Assert.Null(item["diff"]![key]);
                }
                else
                {
                    Assert.Equal(items, row["value"]!.Deserialize<string[]>());
                    Assert.True(JsonNode.DeepEquals(row["value"], transition!["after"]![key]));
                    Assert.True(JsonNode.DeepEquals(row["value"], item["after"]![key]));
                    Assert.True(JsonNode.DeepEquals(row["value"], item["diff"]![key]!["to"]));
                }
            }
        }
        finally { File.Delete(path); }
    }

    // The exact wire length of one node, from the same writer the native route commits.
    private static int Wire(JsonNode? node)
    {
        using var writer = new Utf8JsonWriter(Stream.Null);
        node?.WriteTo(writer);
        writer.Flush();
        return (int)writer.BytesCommitted;
    }

    // The bounded measurement: its exact result below the limit, null at or above it.
    private static long? Bounded(JsonNode? node, long limit) =>
        (long?)Runner.GetMethod("BoundedBytes", Static)!.Invoke(null, [node, limit]);


}
