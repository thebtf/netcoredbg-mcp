using System.Text.Json;
using System.Text.Json.Nodes;
using Interop.UIAutomationClient;
using static FlaUIBridge.Commands.NativeOwnedPointer.InvokeCapability;

namespace FlaUIBridge.Commands;

internal static class WpfRowHitPolicy
{
    internal readonly record struct LegacyText(uint Role, bool HasDefaultAction, uint State);

    internal static bool IsPassiveText(bool? focusable, bool hasRawChild, bool? readOnly) =>
        focusable == false && !hasRawChild && readOnly == true;

    internal static bool TryGetPassiveTextPatterns(IEnumerable<int> patterns, out bool advertisedLegacy)
    {
        advertisedLegacy = false;
        foreach (var pattern in patterns)
        {
            if (pattern == UIA_PatternIds.UIA_LegacyIAccessiblePatternId) advertisedLegacy = true;
            else if (pattern != UIA_PatternIds.UIA_SynchronizedInputPatternId) return false;
        }
        return true;
    }

    internal static bool IsPassiveLegacyText(bool advertisedLegacy, bool nativeMissing, LegacyText? details)
    {
        const int StaticTextRole = 0x29;
        const int NormalState = 0;
        const int ReadOnlyState = 0x40;
        return advertisedLegacy
            ? details is { Role: StaticTextRole, HasDefaultAction: false, State: NormalState or ReadOnlyState }
            : nativeMissing;
    }

    internal static bool IsPassiveCell(NativeOwnedPointer.InvokeCapability invoke, bool hasSelectionItem) =>
        invoke == Absent && !hasSelectionItem;

    internal static bool MatchesRoot(int[] observed, JsonNode? expected) =>
        JsonNode.DeepEquals(JsonSerializer.SerializeToNode(observed), expected);

    internal readonly record struct RowHitIdentity(ReadOnlyMemory<int> Grid, ReadOnlyMemory<int> Cell, ReadOnlyMemory<int>? Leaf)
    {
        internal bool HasDistinctLeaf => Leaf is not { } leaf || !MatchesCell(leaf.Span);

        internal bool MatchesCell(ReadOnlySpan<int> observed) => Cell.Span.SequenceEqual(observed);

        internal bool MatchesHit(ReadOnlySpan<int> observed) => (Leaf ?? Cell).Span.SequenceEqual(observed);

        internal bool Matches(RowHitIdentity fresh) => Grid.Span.SequenceEqual(fresh.Grid.Span) && MatchesCell(fresh.Cell.Span) &&
            (Leaf is { } leaf ? fresh.Leaf is { } currentLeaf && leaf.Span.SequenceEqual(currentLeaf.Span) : fresh.Leaf is null);
    }
}
