using FlaUIBridge.Commands;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeSelectionTargetsTests
{
    private sealed record Element(NativeSelectionTargets.Ancestor Kind, Element? Parent = null);

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void TheRequestedContainerCannotOwnARowBehindAnotherBoundary(bool interveningContainer)
    {
        var container = new Element(NativeSelectionTargets.Ancestor.RequestedContainer);
        var wrapper = interveningContainer ? NativeSelectionTargets.Ancestor.Refused : NativeSelectionTargets.Ancestor.Intermediate;
        var row = new Element(NativeSelectionTargets.Ancestor.Intermediate, new Element(wrapper, container));
        Assert.Equal(!interveningContainer, NativeSelectionTargets.HasNearestOwner(row, n => n.Parent, n => n.Kind));
    }

    [Fact]
    public void RefusingANestedRowDoesNotYieldAnAdditiveBatchWithItsValidPrefix()
    {
        var container = new Element(NativeSelectionTargets.Ancestor.RequestedContainer);
        var nested = new Element(NativeSelectionTargets.Ancestor.Refused, container);
        Element[] targets = [new(NativeSelectionTargets.Ancestor.Intermediate, container),
            new(NativeSelectionTargets.Ancestor.Intermediate, nested)];
        const string refused = "not owned by the selected list";

        (Element Row, string? Refusal) Prepare(int index)
        {
            var row = targets[index];
            return (row, NativeSelectionTargets.HasNearestOwner(row, item => item.Parent, item => item.Kind)
                ? null : refused);
        }

        Assert.False(NativeSelectionTargets.TryPrepareAdditions<Element, string>([0, 1], Prepare, out var admitted, out var reason));
        Assert.Equal(refused, reason);
        Assert.Null(admitted);
        Assert.True(NativeSelectionTargets.TryPrepareAdditions<Element, string>([0, 0], Prepare, out var owned, out _));
        Assert.Equal(new[] { targets[0], targets[0] }, owned);
    }

    [Theory]
    [InlineData(-1)]
    [InlineData(0)]
    [InlineData(1)]
    public void ReplacementStopsWhenARowLeavesTheList(int lostIndex)
    {
        string[] rows = ["A", "B", "C"];
        bool[] stillOwned = [lostIndex != 0, true, true];
        var writes = new List<string>();

        var applied = NativeSelectionTargets.TryApplyReplacement<string>([0, 1, 2],
            index => stillOwned[index] ? rows[index] : null, (row, first) =>
            {
                writes.Add(first ? $"select:{row}" : $"add:{row}");
                if (first && lostIndex == 1) stillOwned[1] = false;
            });

        Assert.Equal(lostIndex == -1, applied);
        string[] expectedWrites = lostIndex switch { -1 => ["select:A", "add:B", "add:C"], 1 => ["select:A"], _ => [] };
        Assert.Equal(expectedWrites, writes);
    }

    [Theory]
    [InlineData("", "A", "Contradiction")]
    [InlineData("C", "A", "Contradiction")]
    [InlineData("AC", "", "Contradiction")]
    [InlineData("AC", "A", "Enumerated")]
    [InlineData("", "", "Enumerated")]
    [InlineData("", "V", "Unlisted")]
    [InlineData("A", "VAQ", "Contradiction")]
    public void WinFormsSelectedIndexCannotContradictTheEnumeratedRows(string enumerated, string aggregate, string expected)
    {
        var observation = NativeSelectionTargets.ReconcileStockSelection(aggregate.ToCharArray(), enumerated.Length != 0,
            row => row == 'V' ? NativeSelectionTargets.StockSelection.Unlisted :
                enumerated.Contains(row) ? NativeSelectionTargets.StockSelection.Enumerated : NativeSelectionTargets.StockSelection.Contradiction);
        Assert.Equal(expected, observation.ToString());
    }

    [Theory]
    [InlineData("?A")]
    [InlineData("A?")]
    public void SelectionScanNeverReturnsAPartialFirstRowOrCount(string observations)
    {
        Assert.Null(NativeSelectionTargets.CollectCompleteSelection(observations.ToList(),
            row => row == '?' ? null : true));
        Assert.Equal(new[] { 'A', 'C' }, NativeSelectionTargets.CollectCompleteSelection(new List<char> { 'A', 'B', 'C' },
            row => row != 'B'));
    }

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
