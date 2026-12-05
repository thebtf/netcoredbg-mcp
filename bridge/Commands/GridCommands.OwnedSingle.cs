using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal sealed record OwnedSingle(OwnedRange? Range, JsonObject? ResolvedRow);

    internal static JsonObject? PrepareOwnedSingle(AutomationElement grid, GridReadScope scope,
        JsonObject request, out OwnedSingle? state)
    {
        state = null;
        try
        {
            if (request["row_index"] is not null && ReadOptionalInt(request, "row_index") is not >= 0)
                return SingleRefusal(OwnedRangeRefusal("BLOCKED", "row_index is outside the logical row range"), request);
            var lookup = ResolveOwnedVisibleRow(grid, scope, request, out var element, out var resolved);
            if (lookup is not null)
            {
                if (!ViewportTrue(request["ensure_visible"]) ||
                    ViewportText(lookup["reason"]) != "grid row is not visible")
                    return SingleRefusal(lookup, request);
                if (!grid.Patterns.Selection.TryGetPattern(out _))
                    return SingleRefusal(OwnedRangeUnsupported("SelectionPattern"), request);
                state = new OwnedSingle(null, null);
                return null;
            }

            if (BindOwnedSingle(grid, scope, request, element!, resolved!, out var range) is { } refusal)
                return SingleRefusal(refusal, request, resolved);
            state = new OwnedSingle(range, resolved);
            return null;
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return SingleRefusal(OwnedRangeRefusal("BLOCKED", "current grid row evidence is unavailable"), request);
        }
    }

    internal static JsonObject? ApplyOwnedSingle(AutomationElement grid, Func<GridReadScope> newScope,
        OwnedSingle state, Func<bool> gridCurrent, JsonObject request)
    {
        JsonObject? visibility = null;
        int[]? visibleId = null;
        var effectPossible = false;
        try
        {
            if (!gridCurrent())
                return Changed();

            var range = state.Range;
            // Only a prepare-time miss may scroll. A prepared row cannot be replaced by a new match.
            if (range is null)
            {
                visibility = EnsureOwnedVisible(grid, newScope, gridCurrent, request, out effectPossible, out visibleId);
                if (visibility is null)
                    return null;
                if (ViewportTrue(visibility["viewport_effect_unconfirmed"]))
                    return WithVisibility((JsonObject)visibility.DeepClone(), skipped: true);
                if (ViewportText(visibility["status"]) != "PASS")
                    return WithVisibility(SingleRefusal((JsonObject)visibility.DeepClone(), request), skipped: true);
                if (!gridCurrent())
                    return Changed();
            }

            var scope = newScope();
            var lookup = ResolveOwnedVisibleRow(grid, scope, request, out var element, out var resolved);
            if (!gridCurrent())
                return Changed();
            if (range is not null)
            {
                if (lookup is not null)
                    return ViewportText(lookup["status"]) is "AMBIGUOUS" or "UNSUPPORTED"
                        ? SingleRefusal(lookup, request) : Changed();
                if (!JsonNode.DeepEquals(state.ResolvedRow, resolved) ||
                    !SameOwnedSingle(range, request, element!, resolved!))
                    return Changed();
                if (ViewportTrue(request["ensure_visible"]))
                {
                    visibility = new JsonObject
                    {
                        ["status"] = "PASS",
                        ["already_visible"] = true,
                        ["resolved_row"] = resolved!.DeepClone(),
                    };
                }
            }
            else
            {
                if (lookup is not null)
                    return WithVisibility(SingleRefusal(lookup, request), skipped: true);
                if (visibleId is null || !visibleId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(element!)) ||
                    !JsonNode.DeepEquals(visibility!["resolved_row"], resolved))
                    return Changed();
                if (BindOwnedSingle(grid, scope, request, element!, resolved!, out range) is { } refusal)
                    return WithVisibility(SingleRefusal(refusal, request, resolved), skipped: true);
                var rebound = ResolveOwnedVisibleRow(grid, newScope(), request, out element, out var current);
                if (rebound is not null || !JsonNode.DeepEquals(resolved, current) ||
                    !SameOwnedSingle(range!, request, element!, current!))
                    return Changed();
            }

            var selectionRequest = SingleSelectionRequest(request);
            bool Current() => gridCurrent() && RowIntersectsGridBounds(grid, element!);
            if (!Current())
                return Changed();
            var selected = ApplyOwnedRange(grid, newScope, range!, Current, selectionRequest);
            if (selected is null)
                return null;
            if (selected["selection_mutated"] is not null)
                return gridCurrent() ? WithVisibility(SingleRefusal(selected, request, resolved), skipped: true) : Changed();
            effectPossible = true;
            selected["resolved_row"] = resolved!.DeepClone();
            return WithVisibility(selected);
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return Changed();
        }

        JsonObject? Changed() => effectPossible ? null :
            SingleRefusal(OwnedRangeRefusal("BLOCKED", "grid or requested row changed before selection"), request);

        JsonObject WithVisibility(JsonObject result, bool skipped = false)
        {
            if (visibility is not null)
                result["ensure_visible_result"] = visibility;
            if (skipped)
                result["action_skipped"] = true;
            return result;
        }
    }

    private static JsonObject? BindOwnedSingle(AutomationElement grid, GridReadScope scope, JsonObject request,
        AutomationElement element, JsonObject resolved, out OwnedRange? range)
    {
        range = null;
        var ordinal = resolved["index"]!.GetValue<int>();
        if (PrepareOwnedRange(grid, scope, ordinal, ordinal, out var binding) is { } refusal)
            return refusal;
        if (!SameOwnedSingle(binding!, request, element, resolved))
            return OwnedRangeRefusal("BLOCKED", "grid or requested row changed before selection");
        range = binding;
        return null;
    }

    private static bool SameOwnedSingle(OwnedRange range, JsonObject request, AutomationElement element, JsonObject resolved) =>
        range.Start == resolved["index"]!.GetValue<int>() &&
        range.Rows[0].RuntimeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(element)) &&
        (ReadOptionalInt(request, "row_index") is not int rowIndex || range.Rows[0].LogicalIndex == rowIndex);

    private static JsonObject SingleRefusal(JsonObject refusal, JsonObject request, JsonObject? resolved = null)
    {
        refusal["requested"] = new JsonObject
        {
            ["row_index"] = request["row_index"]?.DeepClone(),
            ["row_key"] = request["row_key"]?.DeepClone(),
        };
        refusal["selection_mutated"] = false;
        if (resolved is not null)
            refusal["resolved_row"] = resolved.DeepClone();
        return refusal;
    }

    private static JsonObject SingleSelectionRequest(JsonObject request)
    {
        if (request["identity"] is not JsonObject { Count: > 0 })
            return request;
        var (columns, _) = OwnedVisibilityColumns(request);
        var values = new JsonArray();
        foreach (var column in columns)
            values.Add(column);
        return new JsonObject { ["columns"] = values };
    }
}
