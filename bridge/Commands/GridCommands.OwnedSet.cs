using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal static JsonObject? PrepareOwnedSet(AutomationElement grid, GridReadScope scope, JsonObject request,
        out OwnedRange? range)
    {
        range = null;
        try
        {
            var identities = (request["row_identities"] as JsonArray)?.Select(node => node!.GetValue<string>()).ToArray();
            var requested = request["indices"] is JsonArray indices ? indices.Select(node => node!.GetValue<int>()).ToArray() : [];
            var historical = identities is null && !IsContiguousSet(requested);
            var hasAutomationId = !string.IsNullOrWhiteSpace(NativeUiGridContract.Text(request, "automation_id"));
            if (historical && !hasAutomationId)
                return OwnedRangeRefusal("BLOCKED", "grid selection requires an automation_id selector");
            if (ReadOwnedRangeView(grid, scope, historical, out var observedView) is { } refusal)
                return refusal;
            var view = observedView!;

            List<string>? identityColumns = null;
            JsonArray? resolvedRows = null;
            RowMatch?[]? snapshot = null;
            List<string> columns;
            if (identities is not null)
            {
                (columns, identityColumns) = OwnedVisibilityColumns(request);
                var snapshotScope = scope.Fresh();
                snapshotScope.Admit(grid);
                var headers = ColumnHeaders(grid, snapshotScope);
                snapshot = new RowMatch?[view.Rows.Length];
                for (var index = 0; index < view.Rows.Length; index++)
                {
                    var row = view.Rows[index];
                    snapshotScope.Admit(row);
                    if (OwnedVisibilityIntersects(grid, row))
                        snapshot[index] = ReadOwnedSetRow(row, index, columns, headers, snapshotScope);
                }
                if (MatchOwnedSetIdentities(identities, snapshot.Select(match => match?.Row).ToArray(), identityColumns,
                    out requested, out resolvedRows) is { } missing)
                    return missing;
                historical = !IsContiguousSet(requested);
                if (historical && !hasAutomationId)
                    return OwnedRangeRefusal("BLOCKED", "non-contiguous grid identity selection requires multi-select backend");
                if (historical && !SameHistoricalRows(view, scope.Fresh(), requested))
                    return OwnedRangeRefusal("BLOCKED", "visible and multi-select grid rows do not identify the same provider rows");
            }
            else
            {
                columns = ReadColumns(request);
            }

            if (requested.Any(index => index >= view.Rows.Length))
                return OwnedRangeRefusal("AMBIGUOUS", "requested index is outside visible rows");
            var ordinals = historical ? requested : requested.Order().ToArray();
            var set = new OwnedSet(requested, historical, columns, identityColumns, resolvedRows);
            if (BindOwnedRange(view, scope, ordinals, set, out var bound) is { } blocked)
                return blocked;
            if (snapshot is not null && !HoldsOwnedSetSnapshot(grid, scope.Fresh(), bound!, snapshot))
                return OwnedRangeRefusal("BLOCKED", "grid or requested rows changed during selection binding");
            range = bound;
            return null;
        }
        catch (OwnedGridEvidenceLimitException)
        {
            return OwnedRangeRefusal("BLOCKED", "requested grid row evidence exceeds the action limit");
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return OwnedRangeRefusal("BLOCKED", "current grid row evidence is unavailable");
        }
    }

    private static bool IsContiguousSet(int[] indices) => (long)indices.Max() - indices.Min() + 1 == indices.Length;

    private static List<AutomationElement> HistoricalSelectionRows(AutomationElement grid, GridReadScope scope)
    {
        var children = scope.Children(grid);
        // The released multi_select uses SelectionTargets, not the Grid snapshot's row order.
        return NativeSelectionTargets.Choose(children.ToList(), IsRowLike,
            row => row.Patterns.SelectionItem.TryGetPattern(out _),
            () => scope.PreorderDescendants(children).Where(IsRowLike).ToList());
    }

    private static bool SameHistoricalRows(OwnedRangeView view, GridReadScope scope, int[] ordinals)
    {
        // Both selection orders prefer the same direct row children.
        if (view.DirectRows) return true;
        scope.Admit(view.Grid);
        var historical = HistoricalSelectionRows(view.Grid, scope);
        return ordinals.All(index => index < historical.Count &&
            NativeUiInvokeCommand.ReadRuntimeId(view.Rows[index]).AsSpan().SequenceEqual(
                NativeUiInvokeCommand.ReadRuntimeId(historical[index])));
    }

    private static RowMatch ReadOwnedSetRow(AutomationElement row, int ordinal, List<string> columns,
        List<string> headers, GridReadScope scope)
    {
        var id = NativeUiInvokeCommand.ReadRuntimeId(row);
        var projected = BuildRow(row, ordinal, columns, headers, scope);
        if (!id.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(row)))
            throw new InvalidOperationException("Grid row identity changed during projection.");
        return new RowMatch(row, projected, id);
    }

    private static bool HoldsOwnedSetSnapshot(AutomationElement grid, GridReadScope scope, OwnedRange range, RowMatch?[] snapshot)
    {
        scope.Admit(grid);
        var columns = range.Set!.Columns;
        var headers = ColumnHeaders(grid, scope);
        foreach (var ordinal in range.Ordinals)
        {
            var original = snapshot[ordinal]!;
            var bound = range.Rows[ordinal];
            if (!SameOwnedSingle(ordinal, bound, original.ObservedId!, original.Row))
                return false;
            scope.Admit(original.Element);
            var current = ReadOwnedSetRow(original.Element, ordinal, columns, headers, scope);
            if (!SameOwnedSingle(ordinal, bound, current.ObservedId!, current.Row) ||
                !SameOwnedVisibilityRow(original.Row, current.Row) || !JsonNode.DeepEquals(original.Row["row_index"], current.Row["row_index"]))
                return false;
        }
        return true;
    }

    private static JsonObject? MatchOwnedSetIdentities(string[] requested, JsonObject?[] rows, List<string> columns,
        out int[] ordinals, out JsonArray resolvedRows)
    {
        var matches = requested.ToDictionary(identity => identity, _ => new List<JsonObject>(), StringComparer.Ordinal);
        for (var index = 0; index < rows.Length; index++)
        {
            if (rows[index] is { } row && OwnedVisibilityIdentity(row, columns, releasedFallback: true) is { } identity &&
                matches.TryGetValue(identity, out var hits))
                hits.Add(SetRowReference(row, identity));
        }
        ordinals = new int[requested.Length];
        resolvedRows = new JsonArray();
        for (var offset = 0; offset < requested.Length; offset++)
        {
            var identity = requested[offset];
            var hits = matches[identity];
            if (hits.Count != 1)
            {
                var refusal = hits.Count == 0
                    ? OwnedRangeRefusal("BLOCKED", "grid row identity is not visible")
                    : OwnedRangeRefusal("AMBIGUOUS", "grid row identity is ambiguous");
                refusal["requested"] = new JsonObject { ["row_identity"] = identity, ["row_identities"] = SetStrings(requested) };
                if (hits.Count > 1)
                    refusal["matches"] = new JsonArray(hits.ToArray());
                return refusal;
            }
            ordinals[offset] = hits[0]["index"]!.GetValue<int>();
            resolvedRows.Add(hits[0]);
        }
        return null;
    }

    private static JsonObject SetRowReference(JsonObject row, string identity)
    {
        var result = new JsonObject { ["index"] = row["index"]!.DeepClone(), ["identity"] = identity };
        if (row["row_index"] is { } logical) result["row_index"] = logical.DeepClone();
        return result;
    }

    private static JsonArray SetStrings(IEnumerable<string> values) =>
        new(values.Select(static value => (JsonNode?)JsonValue.Create(value)).ToArray());

    private static JsonObject OwnedSetResult(OwnedSet set, JsonArray indices, JsonArray rows)
    {
        var exact = set.Requested.Length == indices.Count && set.Requested.ToHashSet().SetEquals(
            indices.Select(index => index!.GetValue<int>()));
        var result = new JsonObject
        {
            ["selected_indices"] = new JsonArray(set.Requested.Select(static value => (JsonNode?)JsonValue.Create(value)).ToArray()),
            ["observed_selected_indices"] = indices,
            ["selected_rows"] = rows,
        };
        if (!set.HistoricalOrdinals)
            result["selected_range"] = new JsonObject { ["start"] = set.Requested.Min(), ["end"] = set.Requested.Max() };
        if (set.ResolvedRows is { } resolved)
        {
            var requested = resolved.Select(row => row!["identity"]!.GetValue<string>()).ToArray();
            var observed = rows.Select(row => OwnedVisibilityIdentity(row!.AsObject(), set.IdentityColumns!, releasedFallback: true)).ToArray();
            var identities = resolved.ToDictionary(row => row!["index"]!.GetValue<int>(), row => row!["identity"]!.GetValue<string>());
            exact = exact && identities.Count == observed.Length;
            for (var i = 0; exact && i < observed.Length; i++)
                exact = identities.TryGetValue(rows[i]!["index"]!.GetValue<int>(), out var expected) && expected == observed[i];
            result["selected_identities"] = SetStrings(requested);
            result["observed_selected_identities"] = new JsonArray(observed.Select(static value => (JsonNode?)JsonValue.Create(value)).ToArray());
            result["resolved_rows"] = resolved.DeepClone();
        }
        result["status"] = exact ? "PASS" : "FAIL";
        result["confirmed_selection"] = exact;
        result["selected_count"] = rows.Count;
        if (!exact)
            result["reason"] = set.ResolvedRows is null ? "selected row confirmation failed" : "selected identity confirmation failed";
        return result;
    }
}
