using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class DapOutputCursorTests
{
    [Fact]
    public void BoundedPagesPreserveOutputOrderAndAdapterReferences()
    {
        var buffer = new Output();
        buffer.Append("before", "console", 1);
        object mark = buffer.Mark();
        buffer.Append("stdout\n", "stdout", 73);
        buffer.Append("stderr\n", "stderr", 0);

        object count = buffer.Page(mark, 0);
        Assert.Empty(Output.Entries(count));
        Assert.Equal(2, Output.Field<int>(count, "Available"));
        Assert.Equal(mark, Output.Field<object>(count, "Next"));

        object first = buffer.Page(mark, 1);
        object one = Assert.Single(Output.Entries(first));
        Assert.Equal(("stdout\n", "stdout", 2L, 73), Output.Content(one));
        Assert.Equal(2, Output.Field<int>(first, "Available"));
        var second = buffer.Page(Output.Field<object>(first, "Next"), 1);
        Assert.Equal(("stderr\n", "stderr", 3L, 0), Output.Content(Assert.Single(Output.Entries(second))));
        Assert.Empty(Output.Entries(buffer.Page(Output.Field<object>(second, "Next"), 1)));
    }

    [Fact]
    public void DestructiveClearMakesAnOldCursorStaleWithoutReusingPositions()
    {
        var buffer = new Output();
        object mark = buffer.Mark();
        buffer.Append("lost", "stdout", 0);
        buffer.Append("also lost", "stderr", 0);
        buffer.Clear();
        buffer.Append("new", "stdout", 51);

        object page = buffer.Page(mark, 1);
        Assert.True(Output.Field<bool>(page, "Stale"));
        Assert.Equal(2L, Output.Field<long>(page, "Dropped"));
        Assert.Equal(("new", "stdout", 3L, 51), Output.Content(Assert.Single(Output.Entries(page))));
        var drained = buffer.Page(Output.Field<object>(page, "Next"), 1);
        Assert.False(Output.Field<bool>(drained, "Stale"));
        Assert.Empty(Output.Entries(drained));
    }

    [Fact]
    public async Task DurableCursorReturnsOriginalEntriesButNeverReadsAReplacementOrForeignRun()
    {
        const string prefix = "NetCoreDbg.Mcp.Stateless.DebugAdapter.";
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
        var original = new Output();
        original.Append("existing", "stdout", 0);
        var replacement = new Output();
        replacement.Append("replacement start", "stdout", 0);
        replacement.Append("must not leak", "stderr", 27);
        Type originType = Output.ProductAssembly.GetType(prefix + "LegacySmokeDebuggerOrigin", throwOnError: true)!;
        Type bindingType = Output.ProductAssembly.GetType(prefix + "LegacySmokeOutputSource", throwOnError: true)!;
        object Origin(long serial, string name) => Activator.CreateInstance(originType, [serial, name])!;
        object Source(object origin, Output buffer) => Activator.CreateInstance(bindingType, [origin, buffer.Buffer])!;
        var firstOrigin = Origin(6, "original");
        var firstSource = Source(firstOrigin, original);
        var newSource = Source(Origin(7, "replacement"), replacement);
        var facadeType = Output.ProductAssembly.GetType(prefix + "LegacyRuntimeSmokeFacade", throwOnError: true)!;
        var effectType = Output.ProductAssembly.GetType(prefix + "LegacyRuntimeSmokeEffect", throwOnError: true)!;
        var facade = Activator.CreateInstance(facadeType, nonPublic: true)!;
        var effect = Activator.CreateInstance(effectType, nonPublic: true)!;
        effectType.GetProperty("CursorOrigin", instance)!.SetValue(effect, firstOrigin);
        var runs = facadeType.GetField("_runs", instance)!.GetValue(facade)!;
        Func<JsonObject, CancellationToken, Task<JsonObject>> runner = (_, _) =>
            Task.FromResult(new JsonObject { ["status"] = "PASS", ["cleanup"] = new JsonObject { ["status"] = "PASS" } });
        var started = (JsonObject)runs.GetType().GetMethod("StartWithRunner", instance)!
            .Invoke(runs, [new JsonObject(), "owner", runner, effect])!;
        string runId = started["run_id"]!.GetValue<string>();
        var observe = facadeType.GetMethod("Observe", instance)!;
        JsonObject Request(string tool, object arguments, object source, string owner = "owner") =>
            (JsonObject)observe.Invoke(facade, [tool,
                JsonSerializer.SerializeToElement(arguments).EnumerateObject().ToDictionary(p => p.Name, p => p.Value), owner, source, null])!;

        var mark = Request("runtime_smoke_mark_event_cursor", new { run_id = runId, include_debug_output = true }, firstSource);
        var cursor = mark["cursor"];
        Assert.Equal(1L, (long?)cursor?["sources"]?["debug_output"]?["after_sequence"]);
        original.Append("actual delta", "stdout", 45);
        var read = new { cursor, event_limit = 1 };
        var actual = Request("runtime_smoke_get_event_delta", read, firstSource)["source_deltas"]?["debug_output"];
        var entry = Assert.Single(Assert.IsType<JsonArray>(actual?["entries"]));
        Assert.Equal("actual delta", (string?)entry?["text"]);
        Assert.Equal(45, (int?)entry?["variables_reference"]);
        var refused = Request("runtime_smoke_get_event_delta", read, firstSource, "foreign");
        Assert.Equal("runtime smoke run not found", (string?)refused["reason"]);
        Assert.Null(refused["source_deltas"]);
        var stale = Request("runtime_smoke_get_event_delta", read, newSource)["source_deltas"]?["debug_output"];
        Assert.True((bool?)stale?["stale_cursor"]);
        Assert.Empty(Assert.IsType<JsonArray>(stale?["entries"]));
        var next = Request("runtime_smoke_mark_event_cursor", new { run_id = runId, include_debug_output = true }, firstSource)["cursor"];
        for (int i = 0; i < 430; i++) original.Append("message", "stdout", i);
        var first = Request("runtime_smoke_get_event_delta", new { cursor = next, event_limit = 129 }, firstSource);
        var page = first["source_deltas"]!["debug_output"]!;
        Assert.True((bool?)page["limited"]);
        Assert.Equal(129, page["entries"]!.AsArray().Count);
        var more = Request("runtime_smoke_get_event_delta", new { cursor = first["cursor"], event_limit = int.MaxValue }, firstSource);
        var rest = more["source_deltas"]!["debug_output"]!;
        Assert.False((bool?)rest["limited"]);
        Assert.Equal(int.MaxValue, (int?)rest["limit"]);
        Assert.Equal(Enumerable.Range(0, 430), page["entries"]!.AsArray().Concat(rest["entries"]!.AsArray())
            .Select(e => e!["variables_reference"]!.GetValue<int>()));
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        _ = await (Task<JsonObject>)runs.GetType().GetMethod("WaitForResultAsync", instance)!
            .Invoke(runs, [runId, "owner", 5000, 100, 0, 1, deadline.Token])!;
    }

    private sealed class Output
    {
        private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;
        private static readonly Type BufferType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.DapOutputBuffer", throwOnError: true)!;
        private readonly object _buffer = Activator.CreateInstance(BufferType, nonPublic: true)!;

        internal static Assembly ProductAssembly => BufferType.Assembly;
        internal object Buffer => _buffer;

        internal void Append(string text, string category, int variablesReference) => Call("Append", text, category, variablesReference);
        internal object Mark() => Call("MarkDelta");
        internal object Page(object position, int limit) => Call("ReadDelta", position, limit);
        internal void Clear() => Call("Snapshot", true, null);
        private object Call(string operation, params object?[] arguments) => BufferType.GetMethod(operation, Instance)!.Invoke(_buffer, arguments)!;
        internal static T Field<T>(object value, string property) => Assert.IsAssignableFrom<T>(value.GetType().GetProperty(property)!.GetValue(value));
        internal static IEnumerable<object> Entries(object delta) => Field<Array>(delta, "Entries").Cast<object>();
        internal static (string, string, long, int) Content(object entry) =>
            (Field<string>(entry, "Text"), Field<string>(entry, "Category"), Field<long>(entry, "Sequence"), Field<int>(entry, "VariablesReference"));
    }
}
