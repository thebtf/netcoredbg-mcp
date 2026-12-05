using System.Text.Json.Nodes;
using System.Threading;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.Core.Patterns;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    private sealed record OwnedVisibilityView(int RowCount, RowMatch[] Rows);

    private sealed record OwnedVisibilitySelection(AutomationElement Peer, string? Name, int LogicalIndex, JsonObject? RealizedRow);

    internal static JsonObject? EnsureOwnedVisible(AutomationElement grid, Func<GridReadScope> newScope,
        Func<bool> gridCurrent, JsonObject request) => EnsureOwnedVisible(grid, newScope, gridCurrent, request, out _, out _);

    private static JsonObject? EnsureOwnedVisible(AutomationElement grid, Func<GridReadScope> newScope,
        Func<bool> gridCurrent, JsonObject request, out bool dispatched, out int[]? resolvedId)
    {
        dispatched = false;
        resolvedId = null;
        var attempted = false;
        var rowIndex = ReadOptionalInt(request, "row_index");
        var rowKey = StringValue(request["row_key"]);
        if (rowIndex is null && string.IsNullOrEmpty(rowKey))
            return MissingVisibilityRequest(rowIndex, rowKey);
        if (rowIndex is < 0)
            return OwnedRowNotVisible(rowIndex, rowKey);

        try
        {
            var (columns, identity) = OwnedVisibilityColumns(request);
            var maxScrolls = ReadBoundedInt(request, "max_scrolls", DefaultMaxEnsureVisibleScrolls, 0, 250);
            var settleMs = ReadBoundedInt(request, "scroll_settle_ms", DefaultEnsureVisibleSettleMs, 0, 2_000);
            RequireCurrent();
            var scope = newScope();
            scope.Admit(grid);
            if (!grid.Patterns.Grid.TryGetPattern(out var gridPattern))
            {
                RequireCurrent();
                var unsupported = Unsupported("GridPattern");
                unsupported["requested"] = RequestedRow(rowIndex, rowKey);
                return unsupported;
            }

            var gridId = NativeUiInvokeCommand.ReadRuntimeId(grid);
            var view = ReadOwnedVisibilityView(grid, scope, gridPattern.RowCount.Value, columns);
            RequireLogicalVisibility(view, scope, rowIndex);
            RequireCurrent();
            var before = CompactOwnedVisibility(view, identity);
            var matches = MatchOwnedVisibilityRows(view, rowIndex, rowKey, identity);
            if (matches.Count > 1)
                return AmbiguousOwnedVisibility(rowIndex, rowKey, matches, identity);
            if (matches.Count == 1 && OwnedVisibilityIntersects(grid, matches[0].Element))
            {
                var currentId = NativeUiInvokeCommand.ReadRuntimeId(matches[0].Element);
                RequireCurrent();
                resolvedId = currentId;
                return AttachOwnedVisibilityDelta(new JsonObject
                {
                    ["status"] = "PASS",
                    ["already_visible"] = true,
                    ["resolved_row"] = CompactOwnedVisibilityRow(matches[0].Row, identity)
                }, before, (JsonObject)before.DeepClone());
            }

            Dictionary<string, OwnedVisibilitySelection>? selection = null;
            var scan = Search("current", 0);
            if (scan.Match is null && scan.Blocked is null)
                scan = ScanForRowWithBoundedScroll(grid, rowIndex, rowKey, maxScrolls, Search, MoveViewport);
            RequireCurrent();
            if (scan.Blocked is not null)
                return scan.Blocked;
            if (scan.Match is not { } found)
                return EnsureVisibleScanMiss(rowIndex, rowKey, maxScrolls, scan.Attempts);

            // The released bridge scans by index or key, but the public resolver confirms by index when supplied.
            // A key-only hit cannot authorize scrolling the matched row into view or selecting it.
            if (rowIndex is int requestedIndex && IntValue(found.Row["row_index"]) != requestedIndex)
            {
                var refusal = OwnedRowNotVisible(rowIndex, rowKey);
                refusal["reason"] = "grid row is not visible after ensure_visible";
                return AttachOwnedVisibilityDelta(refusal, before, CompactOwnedVisibility(view, identity));
            }

            var targetId = NativeUiInvokeCommand.ReadRuntimeId(found.Element);
            var logicalIndex = ReadOwnedVisibilityTargetIndex(gridId, found.Element, newScope());
            Refresh();
            var target = RequireSameTarget();
            var usedScrollItem = target.Element.Patterns.ScrollItem.TryGetPattern(out _);
            if (usedScrollItem)
            {
                if (!HasOwnedVisibilityIdentity(found.Row))
                    throw new InvalidOperationException();
                ObserveSelection();
                // Acquire the pattern from the same row and data after checking selection, never from a bare ordinal.
                Refresh();
                target = RequireSameTarget();
                if (!target.Element.Patterns.ScrollItem.TryGetPattern(out var item))
                    throw new InvalidOperationException();
                Dispatch(item.ScrollIntoView);
                target = RequireSameTarget();
            }

            var visible = OwnedVisibilityIntersects(grid, target.Element);
            RequireCurrent();
            if (!visible)
                return attempted ? null : Blocked(
                    "grid row does not support ScrollItemPattern and is not visibly bounded",
                    RequestedRow(IntValue(found.Row["row_index"]) ?? IntValue(found.Row["index"]), RowIdentity(found.Row)),
                    new JsonObject { ["pattern"] = "ScrollItemPattern", ["bounds"] = "row bounds intersect DataGrid bounds" },
                    "Use a DataGrid row that supports UIA ScrollItemPattern or a provider that exposes visible row bounds.");

            resolvedId = targetId;
            var result = EnsureVisibleSuccess(found, alreadyVisible: false, usedScrollItem, scan.Attempts);
            result["resolved_row"] = CompactOwnedVisibilityRow(target.Row, identity);
            return AttachOwnedVisibilityDelta(result, before, CompactOwnedVisibility(view, identity));

            void RequireCurrent()
            {
                if (!gridCurrent())
                    throw new InvalidOperationException();
            }

            void Refresh()
            {
                RequireCurrent();
                var next = newScope();
                next.Admit(grid);
                var rowCount = gridPattern.RowCount.Value;
                if (rowCount != view.RowCount)
                    throw new InvalidOperationException();
                view = ReadOwnedVisibilityView(grid, next, rowCount, columns);
                RequireLogicalVisibility(view, next, rowIndex);
                RequireCurrent();
            }

            RowSearchResult Search(string phase, int step)
            {
                RequireCurrent();
                var candidates = MatchOwnedVisibilityRows(view, rowIndex, rowKey, identity, includeKey: true);
                var attempts = new JsonArray(ScanAttempt(grid, phase, step, view.Rows.Length,
                    view.Rows.Length == 0 ? null : view.Rows[0].Row,
                    view.Rows.Length == 0 ? null : view.Rows[^1].Row, candidates));
                if (candidates.Count <= 1)
                    return new RowSearchResult(candidates.FirstOrDefault(), null, attempts);
                var ambiguous = AmbiguousOwnedVisibility(rowIndex, rowKey, candidates, identity);
                ambiguous["matches"] = CompactRows(candidates);
                ambiguous["attempts"] = attempts;
                ambiguous["next_step"] = "Disambiguate the DataGrid row identity before ensure_visible.";
                return new RowSearchResult(null, ambiguous, attempts);
            }

            void ObserveSelection()
            {
                RequireCurrent();
                var observation = ReadOwnedVisibilitySelection(grid, newScope(), gridId, view, selection);
                RequireCurrent();
                if (attempted && (selection is null) != (observation is null))
                    throw new InvalidOperationException();
                selection = observation;
            }

            void Dispatch(Action invoke)
            {
                RequireCurrent();
                attempted = true;
                invoke();
                if (settleMs > 0)
                    Thread.Sleep(settleMs);
                Refresh();
                ObserveSelection();
            }

            bool MoveViewport(IScrollPattern pattern, ScrollAmount? amount)
            {
                ObserveSelection();
                var from = ReadOwnedScrollPercent(pattern);
                if (amount == ScrollAmount.LargeIncrement && from >= 100 - ScrollPercentEpsilon)
                    return false;
                if (amount != ScrollAmount.LargeIncrement && from <= ScrollPercentEpsilon)
                    return amount is null;

                Dispatch(() =>
                {
                    if (amount is { } scroll)
                        pattern.Scroll(ScrollAmount.NoAmount, scroll);
                    else
                        pattern.SetScrollPercent(ScrollPatternConstants.NoScroll, 0);
                });
                var to = ReadOwnedScrollPercent(pattern);
                RequireCurrent();
                if (amount == ScrollAmount.LargeIncrement ? to - from <= ScrollPercentEpsilon : from - to <= ScrollPercentEpsilon)
                    throw new InvalidOperationException();
                return amount is not null || to <= ScrollPercentEpsilon;
            }

            RowMatch RequireSameTarget()
            {
                var candidates = MatchOwnedVisibilityRows(view, rowIndex, rowKey, identity);
                if (candidates.Count == 1 &&
                    targetId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(candidates[0].Element)) &&
                    SameOwnedVisibilityRow(found.Row, candidates[0].Row) &&
                    logicalIndex == ReadOwnedVisibilityTargetIndex(gridId, candidates[0].Element, newScope()))
                    return candidates[0];
                throw new InvalidOperationException();
            }
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return attempted ? null : OwnedVisibilityUnavailable(rowIndex, rowKey);
        }
        finally
        {
            dispatched = attempted;
        }
    }

    internal static JsonObject? ResolveOwnedVisibleRow(AutomationElement grid, GridReadScope scope, JsonObject request,
        out AutomationElement? element, out JsonObject? resolvedRow)
    {
        element = null;
        resolvedRow = null;
        var rowIndex = ReadOptionalInt(request, "row_index");
        var rowKey = StringValue(request["row_key"]);
        if (rowIndex is null && string.IsNullOrEmpty(rowKey))
            return MissingVisibilityRequest(rowIndex, rowKey);
        if (rowIndex is < 0)
            return OwnedRowNotVisible(rowIndex, rowKey);

        try
        {
            scope.Admit(grid);
            if (!grid.Patterns.Grid.TryGetPattern(out var pattern))
            {
                var unsupported = Unsupported("GridPattern");
                unsupported["requested"] = RequestedRow(rowIndex, rowKey);
                return unsupported;
            }
            var (columns, identity) = OwnedVisibilityColumns(request);
            var view = ReadOwnedVisibilityView(grid, scope, pattern.RowCount.Value, columns);
            RequireLogicalVisibility(view, scope, rowIndex);
            var matches = MatchOwnedVisibilityRows(view, rowIndex, rowKey, identity);
            if (matches.Count > 1)
                return AmbiguousOwnedVisibility(rowIndex, rowKey, matches, identity);
            if (matches.Count == 0 || !OwnedVisibilityIntersects(grid, matches[0].Element))
                return OwnedRowNotVisible(rowIndex, rowKey);
            element = matches[0].Element;
            resolvedRow = CompactOwnedVisibilityRow(matches[0].Row, identity);
            return null;
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return OwnedVisibilityUnavailable(rowIndex, rowKey);
        }
    }

    private static (List<string> Columns, List<string> Identity) OwnedVisibilityColumns(JsonObject request)
    {
        var columns = ReadColumns(request).Distinct(StringComparer.Ordinal).ToList();
        var configured = request["identity"] as JsonObject;
        var identity = configured is null || configured.Count == 0 ? columns : OwnedIdentityColumns(configured);
        foreach (var column in identity)
            if (!columns.Contains(column, StringComparer.Ordinal))
                columns.Add(column);
        return (columns, identity);
    }

    private static OwnedVisibilityView ReadOwnedVisibilityView(AutomationElement grid, GridReadScope scope,
        int rowCount, List<string> columns)
    {
        var rows = ScopedGridRows(grid, scope);
        var headers = ColumnHeaders(grid, scope);
        var projected = new RowMatch[rows.Length];
        for (var index = 0; index < rows.Length; index++)
            projected[index] = new RowMatch(rows[index], BuildRow(rows[index], index, columns, headers, scope));
        return new OwnedVisibilityView(rowCount, projected);
    }

    private static List<RowMatch> MatchOwnedVisibilityRows(OwnedVisibilityView view, int? rowIndex, string? rowKey,
        List<string> identity, bool includeKey = false) => view.Rows.Where(match =>
            (rowIndex is int index && IntValue(match.Row["row_index"]) == index) ||
            ((rowIndex is null || includeKey) && !string.IsNullOrEmpty(rowKey) &&
             (RowMatchesKey(match.Row, rowKey) || OwnedVisibilityIdentity(match.Row, identity) == rowKey)))
        .ToList();

    private static bool SameOwnedVisibilityRow(JsonObject before, JsonObject after) =>
        JsonNode.DeepEquals(before["automation_id"], after["automation_id"]) &&
        JsonNode.DeepEquals(before["name"], after["name"]) &&
        JsonNode.DeepEquals(before["control_type"], after["control_type"]) &&
        JsonNode.DeepEquals(before["cells"], after["cells"]) &&
        JsonNode.DeepEquals(before["cell_values"], after["cell_values"]);

    private static void RequireLogicalVisibility(OwnedVisibilityView view, GridReadScope scope, int? requestedIndex)
    {
        if (requestedIndex is null)
            return;
        foreach (var row in view.Rows)
        {
            var logicalIndex = RowIndex(row.Element, -1, scope);
            if (logicalIndex < 0 || logicalIndex != IntValue(row.Row["row_index"]))
                throw new InvalidOperationException();
        }
    }

    private static bool OwnedVisibilityIntersects(AutomationElement grid, AutomationElement row)
    {
        if (!grid.Properties.BoundingRectangle.TryGetValue(out var viewport) ||
            viewport.Width <= 0 || viewport.Height <= 0 ||
            !row.Properties.BoundingRectangle.TryGetValue(out var bounds))
            throw new InvalidOperationException();
        return viewport.IntersectsWith(bounds);
    }

    private static int ReadOwnedVisibilityTargetIndex(int[] gridId, AutomationElement row, GridReadScope scope)
    {
        scope.Admit(row);
        if (row.Patterns.GridItem.TryGetPattern(out var item) &&
            (!item.ContainingGrid.TryGetValue(out var container) || !MatchesOwnedGrid(container, gridId, scope)))
            throw new InvalidOperationException();
        if (row.Patterns.SelectionItem.TryGetPattern(out var selection) &&
            (!selection.SelectionContainer.TryGetValue(out var owner) || !MatchesOwnedGrid(owner, gridId, scope)))
            throw new InvalidOperationException();
        return RowIndex(row, -1, scope);
    }

    private static bool HasOwnedVisibilityIdentity(JsonObject projection) => RowIdentityCandidates(projection)
        .Any(value => !IsLikelyCellPlaceholder(value) && !IsLikelyClrTypeName(value));

    private static double ReadOwnedScrollPercent(IScrollPattern pattern) =>
        SafeVerticalScrollPercent(pattern) is double percent && percent >= 0 && percent <= 100
            ? percent : throw new InvalidOperationException();

    private static Dictionary<string, OwnedVisibilitySelection>? ReadOwnedVisibilitySelection(AutomationElement grid,
        GridReadScope scope, int[] gridId, OwnedVisibilityView view, Dictionary<string, OwnedVisibilitySelection>? retained)
    {
        scope.Admit(grid);
        var visible = new Dictionary<string, RowMatch>(StringComparer.Ordinal);
        foreach (var candidate in view.Rows)
        {
            if (!ViewportTrue(candidate.Row["selected"]))
                continue;
            scope.Admit(candidate.Element);
            if (!visible.TryAdd(string.Join(',', NativeUiInvokeCommand.ReadRuntimeId(candidate.Element)), candidate))
                throw new InvalidOperationException();
        }
        if (!grid.Patterns.Selection.TryGetPattern(out var selection))
            return visible.Count == 0 ? null : throw new InvalidOperationException();
        if (!selection.Selection.TryGetValue(out var selected) || selected is null ||
            (retained is not null && retained.Count != selected.Length))
            throw new InvalidOperationException();

        var observed = new Dictionary<string, OwnedVisibilitySelection>(selected.Length, StringComparer.Ordinal);
        foreach (var row in selected)
        {
            scope.Admit(row);
            if (!row.Patterns.SelectionItem.TryGetPattern(out var item) ||
                !item.IsSelected.TryGetValue(out var isSelected) || !isSelected ||
                !item.SelectionContainer.TryGetValue(out var container) || !MatchesOwnedGrid(container, gridId, scope))
                throw new InvalidOperationException();

            var rowId = string.Join(',', NativeUiInvokeCommand.ReadRuntimeId(row));
            var logicalIndex = -1;
            JsonObject? realizedRow = null;
            string? name;
            if (visible.Remove(rowId, out var candidate))
            {
                realizedRow = candidate.Row;
                if (!HasOwnedVisibilityIdentity(realizedRow))
                    throw new InvalidOperationException();
                name = StringValue(realizedRow["name"]);
                logicalIndex = RowIndex(candidate.Element, -1, scope);
            }
            else
            {
                // A virtualized selected data peer has no row container, cells or GridItem row index.
                // Its grid-owned SelectionItem and exact runtime identity still refer to the data item.
                if (!row.Patterns.VirtualizedItem.TryGetPattern(out _) ||
                    !row.Properties.Name.TryGetValue(out name) || string.IsNullOrWhiteSpace(name) ||
                    IsLikelyCellPlaceholder(name) || IsLikelyClrTypeName(name))
                    throw new InvalidOperationException();
            }

            var peer = row;
            if (retained is not null)
            {
                if (!retained.TryGetValue(rowId, out var prior) || prior.Name != name ||
                    (prior.RealizedRow is not null && realizedRow is not null &&
                     (prior.LogicalIndex != logicalIndex || !SameOwnedVisibilityRow(prior.RealizedRow, realizedRow))))
                    throw new InvalidOperationException();
                peer = prior.Peer;
                if (realizedRow is null)
                {
                    realizedRow = prior.RealizedRow;
                    logicalIndex = prior.LogicalIndex;
                }
            }
            // Keep the provider peer referenced while the virtualizing grid releases its visual row.
            if (!observed.TryAdd(rowId, new OwnedVisibilitySelection(peer, name, logicalIndex, realizedRow)))
                throw new InvalidOperationException();
        }
        if (visible.Count != 0)
            throw new InvalidOperationException();
        return observed;
    }

    private static JsonObject OwnedVisibilityUnavailable(int? rowIndex, string? rowKey) =>
        Blocked("current grid visibility evidence is unavailable", RequestedRow(rowIndex, rowKey),
            new JsonObject { ["row"] = "current owned DataGrid row evidence" },
            "Read the grid again before requesting another action.");

    private static JsonObject MissingVisibilityRequest(int? rowIndex, string? rowKey) =>
        Blocked("grid row request missing", RequestedRow(rowIndex, rowKey),
            new JsonObject { ["row"] = "visible row_index or row_key" },
            "Provide row_index for a visible logical row or row_key for a unique visible row identity.");

    private static JsonObject OwnedRowNotVisible(int? rowIndex, string? rowKey) =>
        Blocked("grid row is not visible", RequestedRow(rowIndex, rowKey),
            new JsonObject { ["row"] = "currently visible row index or unique row key" },
            "Scroll the grid or choose a currently visible row before acting.");

    private static JsonObject AmbiguousOwnedVisibility(int? rowIndex, string? rowKey, IEnumerable<RowMatch> matches,
        List<string> identity) => new()
        {
            ["status"] = "AMBIGUOUS",
            ["reason"] = "grid row identity is ambiguous",
            ["requested"] = RequestedRow(rowIndex, rowKey),
            ["matches"] = new JsonArray(matches.Select(match => CompactOwnedVisibilityRow(match.Row, identity)).ToArray()),
            ["next_step"] = "Disambiguate the row with row_index or a unique row_key."
        };

    private static string OwnedVisibilityIdentity(JsonObject row, List<string> identity)
    {
        if (row["cells"] is JsonObject cells)
        {
            foreach (var column in identity)
                if (ViewportText(cells[column]) is { } configured)
                    return configured;
            foreach (var (_, value) in cells)
                if (ViewportText(value) is { } text)
                    return text;
        }
        if (row["cell_values"] is JsonArray values)
            foreach (var cell in values.OfType<JsonObject>())
                if ((ViewportText(cell["text"]) ?? ViewportText(cell["value"])) is { } text)
                    return text;
        return RowIdentity(row);
    }

    private static JsonObject CompactOwnedVisibilityRow(JsonObject row, List<string> identity)
    {
        var compact = CompactRow(row);
        compact["identity"] = OwnedVisibilityIdentity(row, identity);
        return compact;
    }

    private static JsonObject CompactOwnedVisibility(OwnedVisibilityView view, List<string> identity) => new()
    {
        ["first_visible_index"] = view.Rows.Length == 0 ? null : view.Rows[0].Row["row_index"]?.DeepClone(),
        ["last_visible_index"] = view.Rows.Length == 0 ? null : view.Rows[^1].Row["row_index"]?.DeepClone(),
        ["visible_rows"] = new JsonArray(view.Rows.Select(match => CompactOwnedVisibilityRow(match.Row, identity)).ToArray()),
        ["identity_strategy"] = IdentityStrategy(identity),
        ["row_count"] = view.RowCount
    };

    private static JsonObject AttachOwnedVisibilityDelta(JsonObject result, JsonObject before, JsonObject after)
    {
        var firstBefore = IntValue(before["first_visible_index"]);
        var firstAfter = IntValue(after["first_visible_index"]);
        var lastBefore = IntValue(before["last_visible_index"]);
        var lastAfter = IntValue(after["last_visible_index"]);
        var order = firstBefore is int first && firstAfter is int newFirst ? newFirst.CompareTo(first) : 0;
        if (order == 0 && lastBefore is int last && lastAfter is int newLast)
            order = newLast.CompareTo(last);

        result["viewport_delta"] = new JsonObject
        {
            ["before"] = before,
            ["after"] = after,
            ["comparison"] = new JsonObject
            {
                ["first_visible_index_changed"] = firstBefore != firstAfter,
                ["last_visible_index_changed"] = lastBefore != lastAfter,
                ["viewport_moved"] = firstBefore != firstAfter || lastBefore != lastAfter,
                ["direction"] = order > 0 ? "down" : order < 0 ? "up" : "unchanged"
            }
        };
        return result;
    }
}
