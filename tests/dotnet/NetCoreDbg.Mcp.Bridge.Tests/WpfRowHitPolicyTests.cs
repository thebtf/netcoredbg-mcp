using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;
using Xunit;
using static FlaUIBridge.Commands.NativeOwnedPointer.InvokeCapability;
using static FlaUIBridge.Commands.WpfRowHitPolicy;

namespace NetCoreDbg.Mcp.Bridge.Tests;

public sealed class WpfRowHitPolicyTests
{
    private const int Legacy = UIA_PatternIds.UIA_LegacyIAccessiblePatternId;
    private const int SynchronizedInput = UIA_PatternIds.UIA_SynchronizedInputPatternId;

    // The installed role-41 receipt (16103937161), before-click at provider point (471, 416).
    private static readonly int[] Root = [42, 131448];
    private static readonly int[] Grid = [7, 5644, 25935173];
    private static readonly int[] Cell = [7, 5644, 50147992];
    private static readonly int[] Leaf = [7, 5644, 57767782];

    [Fact]
    public void ObservedReadOnlyWpfTextAndItsOriginalIdentitiesAreAdmitted()
    {
        var prepared = new RowHitIdentity(Grid, Cell, Leaf);
        var live = new RowHitIdentity(Grid.ToArray(), Cell.ToArray(), Leaf.ToArray());

        Assert.True(IsPassiveText(focusable: false, hasRawChild: false, readOnly: true));
        Assert.True(TryGetPassiveTextPatterns([Legacy, SynchronizedInput], out bool advertisedLegacy));
        Assert.True(IsPassiveLegacyText(advertisedLegacy, nativeMissing: false, new(41, false, 0)));
        Assert.True(IsPassiveCell(Absent, hasSelectionItem: false));
        Assert.True(prepared.HasDistinctLeaf);
        Assert.True(prepared.MatchesHit(Leaf));
        Assert.True(prepared.MatchesCell(Cell));
        Assert.True(prepared.Matches(live));
        Assert.True(MatchesRoot(Root, new JsonArray(42, 131448)));
    }

    [Theory]
    [InlineData(true, false, true)]
    [InlineData(null, false, true)]
    [InlineData(false, true, true)]
    [InlineData(false, false, false)]
    [InlineData(false, false, null)]
    public void FocusableNonLeafOrNonReadOnlyTextIsRefused(bool? focusable, bool hasRawChild, bool? readOnly) =>
        Assert.False(IsPassiveText(focusable, hasRawChild, readOnly));

    [Theory]
    [InlineData(UIA_PatternIds.UIA_InvokePatternId)]
    [InlineData(UIA_PatternIds.UIA_SelectionItemPatternId)]
    [InlineData(int.MaxValue)]
    public void ActiveOrUnknownAdvertisedTextPatternIsRefused(int pattern) =>
        Assert.False(TryGetPassiveTextPatterns([Legacy, SynchronizedInput, pattern], out _));

    [Theory]
    [InlineData(42, false, 0)]
    [InlineData(41, true, 0)]
    [InlineData(41, false, 0x04)]
    [InlineData(41, false, 0x44)]
    public void NonstaticActionableOrActiveLegacyTextIsRefused(int role, bool hasDefaultAction, int state) =>
        Assert.False(IsPassiveLegacyText(advertisedLegacy: true, nativeMissing: false, new((uint)role, hasDefaultAction, (uint)state)));

    [Fact]
    public void LegacyTextMustBeMissingOnBothSurfacesOrReadableAndPassive()
    {
        Assert.True(TryGetPassiveTextPatterns([SynchronizedInput], out bool advertisedLegacy));
        Assert.True(IsPassiveLegacyText(advertisedLegacy, nativeMissing: true, null));
        Assert.True(IsPassiveLegacyText(advertisedLegacy: true, nativeMissing: false, new(41, false, 0x40)));
        Assert.False(IsPassiveLegacyText(advertisedLegacy: true, nativeMissing: true, null));
        Assert.False(IsPassiveLegacyText(advertisedLegacy: true, nativeMissing: false, null));
        Assert.False(IsPassiveLegacyText(advertisedLegacy, nativeMissing: false, new(41, false, 0)));
    }

    [Fact]
    public void InteractiveOrUnverifiableCellIsRefused()
    {
        Assert.False(IsPassiveCell(Present, hasSelectionItem: false));
        Assert.False(IsPassiveCell(Disallowed, hasSelectionItem: false));
        Assert.False(IsPassiveCell(Absent, hasSelectionItem: true));
    }

    [Fact]
    public void WrongPeerWrongPointHitAndCellAliasingTheLeafAreRefused()
    {
        var textHit = new RowHitIdentity(Grid, Cell, Leaf);
        var cellHit = new RowHitIdentity(Grid, Cell, null);
        Assert.False(textHit.MatchesCell(Leaf));
        Assert.False(textHit.MatchesHit(Cell));
        Assert.False(cellHit.MatchesHit(Leaf));
        Assert.False(new RowHitIdentity(Grid, Cell, Cell.ToArray()).HasDistinctLeaf);
        Assert.True(cellHit.HasDistinctLeaf);
        Assert.True(cellHit.MatchesHit(Cell));
    }

    [Fact]
    public void RevalidationRefusesEachIndependentGridCellOrPointHitIdentityChange()
    {
        var original = new RowHitIdentity(Grid, Cell, Leaf);
        Assert.False(original.Matches(original with { Grid = new[] { 7, 5644, 25935174 } }));
        Assert.False(original.Matches(original with { Cell = new[] { 7, 5644, 50147993 } }));
        Assert.False(original.Matches(original with { Leaf = new[] { 7, 5644, 57767783 } }));
        Assert.False(original.Matches(original with { Leaf = null }));
        Assert.False((original with { Leaf = null }).Matches(original));
    }

    [Fact]
    public void RevalidationRefusesTheWrongOrRecreatedRootIdentity()
    {
        Assert.False(MatchesRoot(Root, new JsonArray(42, 131449)));
        Assert.False(MatchesRoot([42, 131449], new JsonArray(42, 131448)));
    }
}
