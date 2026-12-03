using FlaUIBridge.Commands;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeSelectionTargetsTests
{
    [Fact]
    public void DirectRowsWinWithoutReadingDescendantsOrSelectionPatterns()
    {
        List<int> children = [1, 2, 3];
        var targets = NativeSelectionTargets.Choose(children, n => n != 2,
            _ => throw new InvalidOperationException(), () => throw new InvalidOperationException());
        Assert.Equal(new[] { 1, 3 }, targets);
    }

    [Fact]
    public void SelectableChildComesBeforeNestedRows()
    {
        var targets = NativeSelectionTargets.Choose<int>([4, 5], _ => false, n => n == 5,
            () => throw new InvalidOperationException());
        Assert.Equal(new[] { 5 }, targets);
    }

    [Fact]
    public void NestedRowIsIndexedAmongTargetsRatherThanAllDescendants()
    {
        List<string> children = ["wrapper"];
        var targets = NativeSelectionTargets.Choose(children, _ => false, _ => false, () => ["alpha", "beta"]);
        Assert.Equal(1, targets.IndexOf("beta"));
        Assert.DoesNotContain("wrapper", targets);
        Assert.Same(children, NativeSelectionTargets.Choose(children, _ => false, _ => false, () => []));
    }
}
