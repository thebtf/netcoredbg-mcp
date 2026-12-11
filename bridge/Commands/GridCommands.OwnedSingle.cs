using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal sealed record OwnedSingle(OwnedRange? Range, JsonObject? ProjectedRow, OwnedRowBinding? Offscreen);

    internal static JsonObject? PrepareOwnedSingle(AutomationElement grid, GridReadScope scope,
        JsonObject request, out OwnedSingle? state)
    {
        state = null;
        try
        {
            var requestedIndex = ReadOptionalInt(request, "row_index");
            if (request["row_index"] is not null && requestedIndex is not >= 0)
                return SingleRefusal(OwnedRangeRefusal("BLOCKED", "row_index is outside the logical row range"), request);
            var lookup = ResolveOwnedVisibleRow(grid, scope, request, out var match);
            if (lookup is not null)
            {
                if (!ViewportTrue(request["ensure_visible"]) ||
                    ViewportText(lookup["reason"]) != "grid row is not visible")
                    return SingleRefusal(lookup, request);
                if (!grid.Patterns.Selection.TryGetPattern(out _))
                    return SingleRefusal(OwnedRangeUnsupported("SelectionPattern"), request);
                var offscreen = match is null ? null :
                    PinOwnedRow(match, NativeUiInvokeCommand.ReadRuntimeId(grid), scope, requestedIndex);
                state = new OwnedSingle(null, null, offscreen);
                return null;
            }

            var resolved = CompactOwnedVisibilityRow(match!.Row, OwnedVisibilityColumns(request).Identity);
            if (BindOwnedSingle(grid, scope, request, match, out var range) is { } refusal)
                return SingleRefusal(refusal, request, resolved);
            state = new OwnedSingle(range, match.Row, null);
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
        OwnedRowBinding? visibleRow = null;
        var effectPossible = false;
        try
        {
            if (!gridCurrent())
                return Changed();

            var range = state.Range;
            // A prepared visible row must stay visible. An offscreen binding may scroll but cannot be replaced.
            if (range is null)
            {
                visibility = EnsureOwnedVisible(grid, newScope, gridCurrent, request, state.Offscreen, out effectPossible, out visibleRow);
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
            var lookup = ResolveOwnedVisibleRow(grid, scope, request, out var match);
            var resolved = lookup is null ? CompactOwnedVisibilityRow(match!.Row, OwnedVisibilityColumns(request).Identity) : null;
            if (!gridCurrent())
                return Changed();
            if (range is not null)
            {
                if (lookup is not null)
                    return ViewportText(lookup["status"]) is "AMBIGUOUS" or "UNSUPPORTED"
                        ? SingleRefusal(lookup, request) : Changed();
                if (!SameOwnedVisibilityRow(state.ProjectedRow!, match!.Row) ||
                    !SameOwnedSingle(range, match.ObservedId!, match.Row))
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
                if (visibleRow is not { } shown ||
                    !shown.Id.AsSpan().SequenceEqual(match!.ObservedId) ||
                    !SameOwnedVisibilityRow(shown.Match.Row, match.Row) ||
                    !JsonNode.DeepEquals(visibility!["resolved_row"], resolved))
                    return Changed();
                if (BindOwnedSingle(grid, scope, request, match, out range) is { } refusal)
                    return WithVisibility(SingleRefusal(refusal, request, resolved), skipped: true);
                var rebound = ResolveOwnedVisibleRow(grid, newScope(), request, out var current);
                if (rebound is not null || !SameOwnedVisibilityRow(match.Row, current!.Row) ||
                    !SameOwnedSingle(range!, current.ObservedId!, current.Row))
                    return Changed();
                match = current;
            }

            var selectionRequest = SingleSelectionRequest(request);
            bool Current() => gridCurrent() && OwnedVisibilityIntersects(grid, match!.Element);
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
        RowMatch match, out OwnedRange? range)
    {
        range = null;
        var ordinal = match.Row["index"]!.GetValue<int>();
        var id = match.ObservedId!;
        if (PrepareOwnedRange(grid, scope, ordinal, ordinal, out var binding) is { } refusal)
            return refusal;
        var (columns, _) = OwnedVisibilityColumns(request);
        var current = ReadOwnedVisibilityRow(match.Element, ordinal, columns, ColumnHeaders(grid, scope), scope);
        if (!SameOwnedSingle(binding!, id, match.Row) || !id.AsSpan().SequenceEqual(current.ObservedId) ||
            !SameOwnedVisibilityRow(match.Row, current.Row) || !JsonNode.DeepEquals(match.Row["row_index"], current.Row["row_index"]))
            return OwnedRangeRefusal("BLOCKED", "grid or requested row changed before selection");
        range = binding;
        return null;
    }

    private static bool SameOwnedSingle(OwnedRange range, int[] id, JsonObject resolved) =>
        SameOwnedSingle(range.Ordinals[0], range.Rows[range.Ordinals[0]], id, resolved);

    private static bool SameOwnedSingle(int ordinal, OwnedRangeRow row, int[] id, JsonObject resolved) =>
        ordinal == IntValue(resolved["index"]) &&
        row.RuntimeId.AsSpan().SequenceEqual(id) &&
        (row.LogicalIndex is not int logical || logical == IntValue(resolved["row_index"])) &&
        (row.AutomationId ?? "") == StringValue(resolved["automation_id"]) &&
        (row.Name ?? "") == StringValue(resolved["name"]) &&
        row.ControlType.ToString() == StringValue(resolved["control_type"]);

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
