using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.Core.Patterns;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal sealed record OwnedRange(int[] Ordinals, int[] GridId, int RowCount, Dictionary<int, OwnedRangeRow> Rows,
        bool FirstSelected, OwnedRangeExtras? OriginalExtras, OwnedSet? Set);

    internal sealed record OwnedSet(int[] Requested, bool HistoricalOrdinals, List<string> Columns,
        List<string>? IdentityColumns, JsonArray? ResolvedRows);

    internal sealed record OwnedRangeExtras(Dictionary<int, OwnedRangeRow> Realized,
        Dictionary<string, OwnedDetachedSelection> Detached);

    internal sealed record OwnedDetachedSelection(AutomationElement Peer, string Name);

    internal sealed record OwnedRangeRow(int[] RuntimeId, int? LogicalIndex, ControlType ControlType,
        string? AutomationId, string? Name, OwnedRangeCell[] Cells)
    {
        internal bool Matches(OwnedRangeRow current) => RuntimeId.AsSpan().SequenceEqual(current.RuntimeId) &&
            LogicalIndex == current.LogicalIndex && ControlType == current.ControlType &&
            AutomationId == current.AutomationId && Name == current.Name && Cells.AsSpan().SequenceEqual(current.Cells);
    }

    internal readonly record struct OwnedRangeCell(int? Column, string Text);

    private sealed record OwnedRangeView(AutomationElement Grid, int[] GridId, int RowCount, ISelectionPattern Selection, AutomationElement[] Rows, bool DirectRows);

    internal static JsonObject? PrepareOwnedRange(AutomationElement grid, GridReadScope scope,
        int start, int end, out OwnedRange? range)
    {
        range = null;
        try
        {
            if (ReadOwnedRangeView(grid, scope, historicalOrdinals: false, out var view, (start, end)) is { } refusal)
                return refusal;
            return BindOwnedRange(view!, scope, Enumerable.Range(start, end - start + 1).ToArray(), null, out range);
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return OwnedRangeRefusal("BLOCKED", "current grid row evidence is unavailable");
        }
    }

    private static JsonObject? BindOwnedRange(OwnedRangeView view, GridReadScope scope, int[] ordinals, OwnedSet? set,
        out OwnedRange? range)
    {
        range = null;
        if (set is not null && !SupportsOwnedRangeCount(view.Selection, ordinals.Length))
            return OwnedRangeUnsupported("multiple selection");
        var bindings = new Dictionary<int, OwnedRangeRow>(ordinals.Length);
        var runtimeIds = new HashSet<string>(StringComparer.Ordinal);
        var logicalIndices = new HashSet<int>();
        var firstSelected = false;
        foreach (var ordinal in ordinals)
        {
            if (ReadOwnedRangeRow(view, scope, ordinal, out var row, out var item) is { } missing)
                return missing;
            if (!runtimeIds.Add(string.Join(',', row!.RuntimeId)) ||
                row.LogicalIndex is int logicalIndex && !logicalIndices.Add(logicalIndex))
                return OwnedRangeRefusal("AMBIGUOUS", set is null ? "row range does not identify distinct grid rows" :
                    "row selection does not identify distinct grid rows");
            bindings.Add(ordinal, row);
            if (ordinal == ordinals[0])
            {
                if (!item!.IsSelected.TryGetValue(out firstSelected) && set is not null)
                    return UnboundRangeSelection();
            }
        }
        var extras = firstSelected ? CaptureOriginalRangeExtras(view, scope, ordinals[0], bindings) : null;
        if (firstSelected && extras is null)
            return UnboundRangeSelection();
        range = new OwnedRange(ordinals, view.GridId, view.RowCount, bindings, firstSelected, extras, set);
        return null;
    }

    private static bool SupportsOwnedRangeCount(ISelectionPattern selection, int count) => count == 1 ||
        selection.CanSelectMultiple.TryGetValue(out var multiple) && multiple;

    internal static JsonObject? ApplyOwnedRange(AutomationElement grid, Func<GridReadScope> newScope,
        OwnedRange range, Func<bool> gridCurrent, JsonObject request)
    {
        try
        {
            var columns = range.Set?.Columns ?? ReadColumns(request);
            if (!gridCurrent() || !CurrentOwnedRangeView(grid, newScope(), range, out var preparedView))
                return Changed();
            var evidenceScope = newScope();
            evidenceScope.Admit(grid);
            var headers = ColumnHeaders(grid, evidenceScope);
            foreach (var index in range.Ordinals)
            {
                evidenceScope.Admit(preparedView!.Rows[index]);
                BuildRow(preparedView.Rows[index], index, columns, headers, evidenceScope);
            }
            JsonObject? refused = null;
            Func<int, ISelectionItemPattern?>? BeginWrite(int offset)
            {
                if (!gridCurrent()) return null;
                var scope = newScope();
                if (!CurrentOwnedRangeView(grid, scope, range, out var view)) return null;
                if (offset == 0 && range.OriginalExtras is not null && !OriginalRangeExtrasCurrent(view!, scope, range))
                {
                    refused = UnboundRangeSelection();
                    return null;
                }
                ISelectionItemPattern? BindMember(int member)
                {
                    if (!MatchesOwnedRangeRow(view!, scope, range, member, out var bound)) return null;
                    if (offset != 0 || member != 0) return bound;
                    if (bound!.IsSelected.TryGetValue(out var selected) && selected == range.FirstSelected) return bound;
                    refused = UnboundRangeSelection();
                    return null;
                }
                return BindMember;
            }

            void Write(int offset, ISelectionItemPattern item)
            {
                if (offset == 0)
                    item.Select();
                else
                    item.AddToSelection();
            }

            return ApplyOwnedRangeWrites<ISelectionItemPattern>(range.Ordinals.Length, BeginWrite, gridCurrent, Write,
                () => RemoveOwnedRangeExtras(grid, newScope, range, gridCurrent)
                    ? ConfirmOwnedRange(grid, newScope, range, gridCurrent, columns) : null,
                () => refused ?? Changed());
        }
        catch (OwnedGridEvidenceLimitException)
        {
            return OwnedRangeRefusal("BLOCKED", "requested grid row evidence exceeds the action limit");
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return Changed();
        }

        static JsonObject Changed() => OwnedRangeRefusal("BLOCKED", "grid or requested rows changed before selection");
    }

    private static JsonObject? ApplyOwnedRangeWrites<T>(int count, Func<int, Func<int, T?>?> begin,
        Func<bool> gridCurrent, Action<int, T> write, Func<JsonObject?> confirm, Func<JsonObject> refuse) where T : class
    {
        var attempted = false;
        try
        {
            for (var target = 0; target < count; target++)
            {
                if (begin(target) is not { } bind) return Interrupted();
                for (var member = 0; member < count; member++)
                    if (member != target && bind(member) is null) return Interrupted();
                if (bind(target) is not { } item || !gridCurrent()) return Interrupted();
                attempted = true;
                write(target, item);
            }
            return confirm();
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return Interrupted();
        }

        JsonObject? Interrupted() => attempted ? null : refuse();
    }

    private static JsonObject? ReadOwnedRangeView(AutomationElement grid, GridReadScope scope, bool historicalOrdinals,
        out OwnedRangeView? view, (int Start, int End)? publicRange = null)
    {
        view = null;
        scope.Admit(grid);
        if (!grid.Patterns.Grid.TryGetPattern(out var gridPattern))
            return OwnedRangeUnsupported("GridPattern");
        if (!grid.Patterns.Selection.TryGetPattern(out var selection))
            return OwnedRangeUnsupported("SelectionPattern");

        var direct = false;
        var rows = historicalOrdinals ? HistoricalSelectionRows(grid, scope).ToArray() : ScopedGridRows(grid, scope, out direct);
        if (publicRange is { } bounds)
        {
            if (bounds.Start < 0 || bounds.End < bounds.Start || bounds.End >= rows.Length)
                return OwnedRangeRefusal("AMBIGUOUS", "row range is outside visible rows");
            if (!SupportsOwnedRangeCount(selection, bounds.End - bounds.Start + 1))
                return OwnedRangeUnsupported("multiple selection");
        }
        if (!gridPattern.RowCount.TryGetValue(out var rowCount) || rowCount < 0)
            return OwnedRangeRefusal("BLOCKED", "grid row count is unavailable");

        view = new OwnedRangeView(grid, NativeUiInvokeCommand.ReadRuntimeId(grid), rowCount, selection, rows, direct);
        return null;
    }

    private static JsonObject? ReadOwnedRangeRow(OwnedRangeView view, GridReadScope scope, int ordinal,
        out OwnedRangeRow? binding, out ISelectionItemPattern? item)
    {
        var row = view.Rows[ordinal];
        binding = null;
        if (!row.Patterns.SelectionItem.TryGetPattern(out item))
            return OwnedRangeUnsupported("SelectionItemPattern");
        if (!item.SelectionContainer.TryGetValue(out var container) || !MatchesOwnedGrid(container, view.GridId, scope))
            return OwnedRangeRefusal("BLOCKED", "row selection container is unavailable or outside the grid");
        var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(row);
        int? logicalIndex = null;
        if (row.Patterns.GridItem.TryGetPattern(out var rowItem) && !ReadOwnedLogicalIndex(rowItem, view, scope, ref logicalIndex))
            return OwnedRangeRefusal("BLOCKED", "row GridItem evidence does not match the grid");

        var cells = new List<OwnedRangeCell>();
        foreach (var cell in scope.Children(row))
        {
            if (cell.ControlType == ControlType.HeaderItem)
                continue;
            int? column = null;
            if (cell.Patterns.GridItem.TryGetPattern(out var cellItem))
            {
                if (!ReadOwnedLogicalIndex(cellItem, view, scope, ref logicalIndex) ||
                    !cellItem.Column.TryGetValue(out var index) || index < 0)
                    return OwnedRangeRefusal("BLOCKED", "cell GridItem evidence does not match the row");
                column = index;
            }
            var text = ReadCellText(cell, scope);
            cells.Add(new OwnedRangeCell(column, IsLikelyCellPlaceholder(text) || IsLikelyClrTypeName(text) ? "" : text));
        }

        var automationId = row.Properties.AutomationId.ValueOrDefault;
        var name = row.Properties.Name.ValueOrDefault;
        // Virtualized providers may recycle the same peer or ordinal for different data.
        // Capture visible identity separately from both the runtime ID and GridItem.Row.
        if (string.IsNullOrWhiteSpace(automationId) &&
            (string.IsNullOrWhiteSpace(name) || IsLikelyClrTypeName(name) || IsLikelyCellPlaceholder(name)) &&
            cells.All(cell => string.IsNullOrWhiteSpace(cell.Text)))
            return OwnedRangeRefusal("BLOCKED", "stable visible row identity is unavailable");

        var controlType = row.ControlType;
        if (!runtimeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(row)))
            return OwnedRangeRefusal("BLOCKED", "row identity changed during selection binding");
        binding = new OwnedRangeRow(runtimeId, logicalIndex, controlType, automationId, name, cells.ToArray());
        return OwnedVisibilityIntersects(view.Grid, row) ? null :
            OwnedRangeRefusal("BLOCKED", "current grid row is outside the viewport or its bounds are unavailable");
    }

    private static bool ReadOwnedLogicalIndex(IGridItemPattern item, OwnedRangeView view, GridReadScope scope, ref int? index)
    {
        if (!item.ContainingGrid.TryGetValue(out var container) || !MatchesOwnedGrid(container, view.GridId, scope) ||
            !item.Row.TryGetValue(out var current) || current < 0 || current >= view.RowCount ||
            index is int captured && captured != current)
            return false;
        index = current;
        return true;
    }

    private static bool MatchesOwnedGrid(AutomationElement? element, int[] gridId, GridReadScope scope)
    {
        if (element is null)
            return false;
        scope.Admit(element);
        return NativeUiInvokeCommand.ReadRuntimeId(element).AsSpan().SequenceEqual(gridId);
    }

    private static bool CurrentOwnedRangeView(AutomationElement grid, GridReadScope scope, OwnedRange range,
        out OwnedRangeView? view)
    {
        if (ReadOwnedRangeView(grid, scope, range.Set is { HistoricalOrdinals: true, ResolvedRows: null }, out view) is not null ||
            view!.RowCount != range.RowCount || !view.GridId.AsSpan().SequenceEqual(range.GridId) ||
            !SupportsOwnedRangeCount(view.Selection, range.Ordinals.Length))
            return false;
        var visibleCount = view.Rows.Length;
        return !range.Ordinals.Any(index => index >= visibleCount) &&
            (range.Set is not { HistoricalOrdinals: true, ResolvedRows: not null } ||
            SameHistoricalRows(view, scope.Fresh(), range.Ordinals));
    }

    private static bool CurrentOwnedRange(AutomationElement grid, GridReadScope scope, OwnedRange range, out OwnedRangeView? view)
    {
        if (!CurrentOwnedRangeView(grid, scope, range, out view)) return false;
        for (var offset = 0; offset < range.Ordinals.Length; offset++)
            if (!MatchesOwnedRangeRow(view!, scope, range, offset, out _)) return false;
        return true;
    }

    private static bool MatchesOwnedRangeRow(OwnedRangeView view, GridReadScope scope, OwnedRange range,
        int offset, out ISelectionItemPattern? item)
    {
        var ordinal = range.Ordinals[offset];
        return ReadOwnedRangeRow(view, scope, ordinal, out var row, out item) is null && range.Rows[ordinal].Matches(row!);
    }

    private static OwnedRangeExtras? CaptureOriginalRangeExtras(OwnedRangeView view, GridReadScope scope,
        int first, Dictionary<int, OwnedRangeRow> members)
    {
        var detached = new Dictionary<string, OwnedDetachedSelection>(StringComparer.Ordinal);
        if (!ObserveOwnedSelectedRows(view, scope, out var selected, detached) || !selected.Any(row => row.Index == first))
            return null;
        var realized = new Dictionary<int, OwnedRangeRow>();
        foreach (var (index, id) in selected)
        {
            if (members.ContainsKey(index)) continue;
            if (ReadOwnedRangeRow(view, scope, index, out var row, out _) is not null ||
                !id.AsSpan().SequenceEqual(row!.RuntimeId))
                return null;
            realized.Add(index, row);
        }
        return new OwnedRangeExtras(realized, detached);
    }

    private static bool OriginalRangeExtrasCurrent(OwnedRangeView view, GridReadScope scope, OwnedRange range)
    {
        var original = range.OriginalExtras!;
        var current = CaptureOriginalRangeExtras(view, scope, range.Ordinals[0], range.Rows);
        return current is not null && current.Realized.Count == original.Realized.Count &&
            current.Detached.Count == original.Detached.Count &&
            current.Realized.All(row => original.Realized.TryGetValue(row.Key, out var previous) && previous.Matches(row.Value)) &&
            current.Detached.All(row => original.Detached.TryGetValue(row.Key, out var previous) && previous.Name == row.Value.Name);
    }

    private static bool RemoveOwnedRangeExtras(AutomationElement grid, Func<GridReadScope> newScope,
        OwnedRange range, Func<bool> gridCurrent)
    {
        if (range.OriginalExtras is not { } originals || (originals.Realized.Count == 0 && originals.Detached.Count == 0))
            return true;

        // WPF Select can leave the extended set intact when SelectedItem was already primary.
        var removed = new HashSet<string>(StringComparer.Ordinal);
        while (true)
        {
            var scope = newScope();
            var detached = new Dictionary<string, OwnedDetachedSelection>(StringComparer.Ordinal);
            if (!gridCurrent() || !CurrentOwnedRangeView(grid, scope, range, out var view) ||
                !ObserveOwnedSelectedRows(view!, scope, out var selected, detached))
                return false;

            var extra = -1;
            var countInRange = 0;
            foreach (var (index, id) in selected)
            {
                if (range.Rows.TryGetValue(index, out var member))
                {
                    if (!id.AsSpan().SequenceEqual(member.RuntimeId))
                        return false;
                    countInRange++;
                }
                else
                {
                    if (!originals.Realized.TryGetValue(index, out var original) || !id.AsSpan().SequenceEqual(original.RuntimeId))
                        return true;
                    if (ReadOwnedRangeRow(view!, scope, index, out var row, out _) is not null || !original.Matches(row!))
                        return false;
                    if (extra < 0) extra = index;
                }
            }
            if (countInRange != range.Rows.Count || (extra < 0 && detached.Count == 0))
                return true;
            if (detached.Any(row => !originals.Detached.TryGetValue(row.Key, out var original) ||
                original.Name != row.Value.Name))
                return false;

            scope = newScope();
            if (!CurrentOwnedRange(grid, scope, range, out view))
                return false;
            ISelectionItemPattern? item;
            if (extra >= 0)
            {
                if (ReadOwnedRangeRow(view!, scope, extra, out var row, out item) is not null ||
                    !originals.Realized[extra].Matches(row!) || !removed.Add(string.Join(',', row!.RuntimeId)))
                    return false;
            }
            else
            {
                var (id, row) = detached.First();
                var original = originals.Detached[id];
                if (!TryReadOwnedDetachedSelection(view!.Grid, original.Peer, scope, view.GridId, id, out var name, out item) ||
                    name != row.Name || !removed.Add(id))
                    return false;
            }
            if (!item!.IsSelected.TryGetValue(out var wasSelected) || !wasSelected || !gridCurrent())
                return false;
            item.RemoveFromSelection();
            if (!item.IsSelected.TryGetValue(out var stillSelected))
                return false;
            if (stillSelected)
                return true;
        }
    }

    private static JsonObject? ConfirmOwnedRange(AutomationElement grid, Func<GridReadScope> newScope,
        OwnedRange range, Func<bool> gridCurrent, List<string> columns)
    {
        var scope = newScope();
        if (!gridCurrent() || !CurrentOwnedRangeView(grid, scope, range, out var view) ||
            !ObserveOwnedSelectedRows(view!, scope, out var observed))
            return null;

        var headers = ColumnHeaders(grid, scope);
        var rows = new JsonArray();
        var indices = new JsonArray();
        foreach (var (index, runtimeId) in observed)
        {
            var row = BuildRow(view!.Rows[index], index, columns, headers, scope);
            if (row["selected"]?.GetValue<bool>() != true ||
                range.Rows.TryGetValue(index, out var expected) && !SameOwnedSingle(index, expected, runtimeId, row))
                return null;
            rows.Add(row);
            indices.Add(index);
        }

        var finalScope = newScope();
        if (!CurrentOwnedRange(grid, finalScope, range, out var finalView) ||
            !ObserveOwnedSelectedRows(finalView!, finalScope, out var final) ||
            observed.Count != final.Count || !gridCurrent())
            return null;
        for (var i = 0; i < observed.Count; i++)
            if (observed[i].Index != final[i].Index || !observed[i].RuntimeId.AsSpan().SequenceEqual(final[i].RuntimeId))
                return null;


        if (range.Set is { } set)
            return OwnedSetResult(set, indices, rows);

        var exact = observed.Count == range.Rows.Count && observed.All(row => range.Rows.ContainsKey(row.Index));

        var requested = new JsonObject { ["start"] = range.Ordinals[0], ["end"] = range.Ordinals[^1] };
        if (!exact)
        {
            return new JsonObject
            {
                ["status"] = "FAIL",
                ["reason"] = "selected row confirmation failed",
                ["confirmed_selection"] = false,
                ["requested_range"] = requested,
                ["observed_selected_indices"] = indices,
                ["selected_rows"] = rows,
                ["selection_result"] = new JsonObject
                {
                    ["status"] = "PASS",
                    ["selected_range"] = requested.DeepClone(),
                    ["selected_rows"] = rows.DeepClone()
                },
                ["confirmation_result"] = new JsonObject { ["status"] = "PASS", ["selected_rows"] = rows.DeepClone() }
            };
        }
        return new JsonObject
        {
            ["status"] = "PASS",
            ["confirmed_selection"] = true,
            ["selected_range"] = requested,
            ["observed_selected_indices"] = indices,
            ["selected_rows"] = rows
        };
    }

    private static bool ObserveOwnedSelectedRows(OwnedRangeView view, GridReadScope scope,
        out List<(int Index, int[] RuntimeId)> observed, Dictionary<string, OwnedDetachedSelection>? detached = null)
    {
        observed = [];
        var runtimeIds = new HashSet<string>(StringComparer.Ordinal);
        for (var index = 0; index < view.Rows.Length; index++)
        {
            var row = view.Rows[index];
            if (!row.Patterns.SelectionItem.TryGetPattern(out var item))
                continue;
            if (!item.IsSelected.TryGetValue(out var selected))
                return false;
            if (!selected)
                continue;
            if (!item.SelectionContainer.TryGetValue(out var owner) || !MatchesOwnedGrid(owner, view.GridId, scope))
                return false;
            var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(row);
            if (!runtimeIds.Add(string.Join(',', runtimeId)))
                return false;
            observed.Add((index, runtimeId));
        }

        // A visible row scan alone does not see extra selected virtualized items.
        if (!view.Selection.Selection.TryGetValue(out var aggregate) || aggregate is null)
            return false;
        var aggregateIds = new HashSet<string>(StringComparer.Ordinal);
        foreach (var row in aggregate)
        {
            scope.Admit(row);
            var id = string.Join(',', NativeUiInvokeCommand.ReadRuntimeId(row));
            if (!aggregateIds.Add(id))
                return false;
            if (runtimeIds.Remove(id))
                continue;
            if (detached is null || !TryReadOwnedDetachedSelection(view.Grid, row, scope, view.GridId, id, out var name, out _) ||
                !detached.TryAdd(id, new OwnedDetachedSelection(row, name!)))
                return false;
        }
        return runtimeIds.Count == 0;
    }

    private static bool TryReadOwnedDetachedSelection(AutomationElement grid, AutomationElement row, GridReadScope scope,
        int[] gridId, string id, out string? name, out ISelectionItemPattern? item)
    {
        name = null;
        item = null;
        // Stock WPF binds a virtualized SelectionItem to the data item, not a recyclable visual row.
        if (grid.Properties.FrameworkId.ValueOrDefault != "WPF")
            return false;
        scope.Admit(row);
        return row.Patterns.VirtualizedItem.TryGetPattern(out _) && row.Patterns.SelectionItem.TryGetPattern(out item) &&
            item.IsSelected.TryGetValue(out var selected) && selected &&
            item.SelectionContainer.TryGetValue(out var owner) && MatchesOwnedGrid(owner, gridId, scope) &&
            row.Properties.Name.TryGetValue(out name) && !string.IsNullOrWhiteSpace(name) &&
            !IsLikelyCellPlaceholder(name) && !IsLikelyClrTypeName(name) &&
            id == string.Join(',', NativeUiInvokeCommand.ReadRuntimeId(row));
    }

    private static JsonObject UnboundRangeSelection() =>
        OwnedRangeRefusal("BLOCKED", "current grid selection cannot be bound before replacement");

    private static JsonObject OwnedRangeRefusal(string status, string reason) => new()
    {
        ["status"] = status,
        ["reason"] = reason,
        ["selection_mutated"] = false
    };

    private static JsonObject OwnedRangeUnsupported(string pattern)
    {
        var result = Unsupported(pattern);
        result["selection_mutated"] = false;
        return result;
    }
}
