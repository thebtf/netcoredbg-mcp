using System.Reflection;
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

    private sealed class Output
    {
        private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;
        private static readonly Type BufferType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.DapOutputBuffer", throwOnError: true)!;
        private readonly object _buffer = Activator.CreateInstance(BufferType, nonPublic: true)!;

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
