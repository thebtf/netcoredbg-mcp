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
    public void RepeatedLongNumbersAreChargedEachTheirOwnLength()
    {
        // One selected number repeated four times must cost four spellings, not four units.
        var number = JsonNode.Parse(new string('7', 40))!;
        var array = new JsonArray();
        for (int i = 0; i < 4; i++) array.Add(number.DeepClone());
        Assert.Equal(4 * 40 + 5, Wire(array));
    }

    [Theory]
    [InlineData("1", 1)]
    [InlineData("1e0", 1)]
    [InlineData("1.00", 1)]
    public void TheSelectorChargesALongNumberItsOwnSpellingForEachRepeat(string json, int repeats)
    {
        // The selector bound shrinks in proportion to spelling length: the same few repeats that
        // pass for a one-character number must refuse when each number is a long token.
        var document = JsonNode.Parse("""{"items":[{"n":""" + json + "}]}")!;
        var values = Select("$.items[*].n", document);
        Assert.Equal(repeats, values.Count);
    }

    [Fact]
    public void ANumberTokenLongerThanTheOutputBudgetRefusesTheSelectionBeforeItIsCloned()
    {
        // The number spelling is the whole document here, so charging one unit per match would
        // let the selection through. Charging the token length refuses it within the bound.
        var longNumber = JsonNode.Parse(new string('7', 1024 * 1024 + 1))!;
        var document = new JsonObject { ["n"] = longNumber };
        var failure = Assert.Throws<TargetInvocationException>(() => Select("$.n", document));
        var inner = failure.InnerException!;
        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyJsonPathBoundException", inner.GetType().FullName);
        Assert.Contains("output size", inner.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void AShortNumberSelectionStillPasses()
    {
        var document = new JsonObject { ["n"] = JsonNode.Parse(new string('7', 32))! };
        Assert.Single(Select("$.n", document));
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
            var run = Runner.GetMethod("RunAsync", BindingFlags.Static | BindingFlags.NonPublic, null,
                [typeof(JsonNode), typeof(CancellationToken)], null)!;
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

    private static JsonArray Select(string expression, JsonNode document)
    {
        var values = (System.Collections.IEnumerable)Selector.GetMethod("Select", Static)!
            .Invoke(null, [expression, document, CancellationToken.None])!;
        var array = new JsonArray();
        foreach (JsonNode? value in values) array.Add(value);
        return array;
    }
}
