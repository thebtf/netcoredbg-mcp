using System.Text.Json.Nodes;
using System.Threading;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.Core.Patterns;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    private sealed record OwnedVisibilityView(int RowCount, RowMatch[] Rows, JsonObject Bounds);

    internal sealed record OwnedRowBinding(RowMatch Match, int[] Id, int LogicalIndex);

    private sealed record OwnedVisibilitySelection(AutomationElement Peer, string? Name, int LogicalIndex, JsonObject? RealizedRow);

    private sealed class OwnedVisibilityEvidenceException(string check, bool retryable = false) : Exception(check)
    {
        internal bool Retryable { get; } = retryable;
    }

    internal static JsonObject? EnsureOwnedVisible(AutomationElement grid, Func<GridReadScope> newScope,
        Func<bool> gridCurrent, JsonObject request) => EnsureOwnedVisible(grid, newScope, gridCurrent, request, null, out _, out _);

    private static JsonObject? EnsureOwnedVisible(AutomationElement grid, Func<GridReadScope> newScope,
        Func<bool> gridCurrent, JsonObject request, OwnedRowBinding? prepared, out bool dispatched, out OwnedRowBinding? visibleRow,
        bool allowMovement = true, Func<bool>? connected = null, bool alignRevealedRow = false,
        Func<OwnedRowBinding, bool>? confirmInitialClip = null)
    {
        dispatched = false;
        visibleRow = null;
        var attempted = false;
        var lastEffect = "none";
        var phase = "initial_view";
        var confirmationRead = 0;
        var scanEvidenceBytes = 0;
        var rowIndex = ReadOptionalInt(request, "row_index");
        var rowKey = StringValue(request["row_key"]);
        if (rowIndex is null && string.IsNullOrEmpty(rowKey))
            return MissingVisibilityRequest(rowIndex, rowKey);
        if (rowIndex is < 0)
            return OwnedRowNotVisible(rowIndex, rowKey);

        try
        {
            var (columns, identity) = OwnedVisibilityColumns(request);
            var maxScrolls = ReadBoundedInt(request, "max_scrolls", DefaultMaxEnsureVisibleScrolls, 0, NativeUiGridContract.MaximumScrolls);
            var settleMs = ReadBoundedInt(request, "scroll_settle_ms", DefaultEnsureVisibleSettleMs, 0, NativeUiGridContract.MaximumScrollSettleMs);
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
            if (prepared is not null)
            {
                if (matches.Count != 1)
                    throw new OwnedVisibilityEvidenceException("target_missing");
                RequireOwnedRowBinding(prepared, matches[0], gridId, newScope());
                RequireCurrent();
            }
            if (confirmInitialClip is null && matches.Count == 1 && OwnedVisibilityIntersects(grid, matches[0].Element))
            {
                var binding = prepared ?? PinOwnedRow(matches[0], gridId, newScope(), rowIndex);
                var current = RefreshTarget(binding);
                if (!OwnedVisibilityIntersects(grid, current.Element))
                    throw new OwnedVisibilityEvidenceException("target_not_in_viewport");
                var resolved = CompactOwnedVisibilityRow(current.Row, identity);
                var after = CompactOwnedVisibility(view, identity, current);
                RequireCurrent();
                // The refreshed candidate, not the pre-read one: its realized ordinal may differ
                // while the requested row, runtime ID and data stay the same.
                visibleRow = new OwnedRowBinding(current, binding.Id, binding.LogicalIndex);
                return AttachOwnedVisibilityDelta(new JsonObject
                {
                    ["status"] = "PASS",
                    ["already_visible"] = true,
                    ["resolved_row"] = resolved
                }, before, after);
            }

            Dictionary<string, OwnedVisibilitySelection>? selection = null;
            if (!allowMovement) return OwnedRowNotVisible(rowIndex, rowKey);
            var scan = confirmInitialClip is not null
                ? new RowSearchResult(matches[0], null, new JsonArray())
                : Search("current", 0);
            if (scan.Match is null && scan.Blocked is null)
                scan = ScanForRowWithBoundedScroll(grid, rowIndex, rowKey, maxScrolls, Search, MoveViewport);
            RequireCurrent();
            if (scan.Match is not { } found)
            {
                var refusal = scan.Blocked ?? EnsureVisibleScanMiss(rowIndex, rowKey, maxScrolls, scan.Attempts);
                return attempted && NativeUiGridContract.IsGesture(NativeUiGridContract.Text(request, "action"))
                    ? AttachOwnedVisibilityDelta(refusal, before, CompactOwnedVisibility(view, identity)) : refusal;
            }

            // The released bridge scans by index or key, but the public resolver confirms by index when supplied.
            // A key-only hit cannot authorize scrolling the matched row into view or selecting it.
            if (rowIndex is int requestedIndex && IntValue(found.Row["row_index"]) != requestedIndex)
            {
                var refusal = OwnedRowNotVisible(rowIndex, rowKey);
                refusal["reason"] = "grid row is not visible after ensure_visible";
                return AttachOwnedVisibilityDelta(refusal, before, CompactOwnedVisibility(view, identity));
            }

            phase = "pin_target";
            var targetBinding = prepared ?? PinOwnedRow(found, gridId, newScope(), rowIndex);
            RowMatch ConfirmTarget() => RefreshTarget(targetBinding);
            var target = attempted ? ConfirmAfterEffect(ConfirmTarget) : ConfirmTarget();
            phase = "scroll_item_pattern";
            // Focus on a clipped WPF cell can scroll the row between the two mouse downs.
            var usedScrollItem = confirmInitialClip is not null ||
                (alignRevealedRow || !OwnedVisibilityIntersects(grid, target.Element)) &&
                target.Element.Patterns.ScrollItem.TryGetPattern(out _);
            if (usedScrollItem)
            {
                ObserveSelection();
                // Rebind the original item after selection observation before dispatching its pattern.
                target = attempted ? ConfirmAfterEffect(ConfirmTarget) : ConfirmTarget();
                phase = "scroll_item_pattern";
                if (!target.Element.Patterns.ScrollItem.TryGetPattern(out var item))
                    throw new OwnedVisibilityEvidenceException("scroll_item_pattern_unavailable");
                if (confirmInitialClip is not null &&
                    !confirmInitialClip(new OwnedRowBinding(target, targetBinding.Id, targetBinding.LogicalIndex)))
                    throw new OwnedVisibilityEvidenceException("original_viewport_clip_changed");
                Dispatch("scroll_item", item.ScrollIntoView);
            }

            JsonObject afterViewport;
            if (attempted)
            {
                (target, afterViewport) = ConfirmAfterEffect(() =>
                {
                    if (usedScrollItem)
                        ConfirmTarget();
                    ObserveSelection();
                    var confirmed = ConfirmTarget();
                    phase = "target_bounds";
                    if (!OwnedVisibilityIntersects(grid, confirmed.Element))
                        throw new OwnedVisibilityEvidenceException("target_not_in_viewport", retryable: true);
                    var after = CompactOwnedVisibility(view, identity, confirmed);
                    RequireCurrent();
                    return (confirmed, after);
                });
            }
            else if (!OwnedVisibilityIntersects(grid, target.Element))
            {
                RequireCurrent();
                return Blocked(
                    "grid row does not support ScrollItemPattern and is not visibly bounded",
                    RequestedRow(IntValue(found.Row["row_index"]), RowIdentityCandidates(found.Row).FirstOrDefault()),
                    new JsonObject { ["pattern"] = "ScrollItemPattern", ["bounds"] = "row bounds intersect DataGrid bounds" },
                    "Use a DataGrid row that supports UIA ScrollItemPattern or a provider that exposes visible row bounds.");
            }
            else
            {
                afterViewport = CompactOwnedVisibility(view, identity, target);
            }

            RequireCurrent();
            visibleRow = new OwnedRowBinding(target, targetBinding.Id, targetBinding.LogicalIndex);
            var result = EnsureVisibleSuccess(target, alreadyVisible: false, usedScrollItem, scan.Attempts);
            result["resolved_row"] = CompactOwnedVisibilityRow(target.Row, identity);
            return AttachOwnedVisibilityDelta(result, before, afterViewport);

            void RequireCurrent()
            {
                if (!gridCurrent())
                    throw new OwnedVisibilityEvidenceException("grid_not_current");
            }

            void Refresh()
            {
                phase = "refresh_view";
                RequireCurrent();
                var next = newScope();
                next.Admit(grid);
                if (!grid.Patterns.Grid.TryGetPattern(out var currentGrid) || !currentGrid.RowCount.TryGetValue(out var rowCount))
                    throw new OwnedVisibilityEvidenceException("row_count_unavailable", retryable: true);
                if (rowCount != view.RowCount)
                    throw new OwnedVisibilityEvidenceException("row_count_changed");
                view = ReadOwnedVisibilityView(grid, next, rowCount, columns);
                RequireLogicalVisibility(view, next, rowIndex);
                RequireCurrent();
            }

            RowSearchResult Search(string scanPhase, int step)
            {
                phase = "scan_matches";
                RequireCurrent();
                var candidates = MatchOwnedVisibilityRows(view, rowIndex, rowKey, identity,
                    includeKey: !NativeUiGridContract.IsGesture(NativeUiGridContract.Text(request, "action")));
                var attempt = ScanAttempt(grid, scanPhase, step, view.Rows.Length,
                    view.Rows.Length == 0 ? null : view.Rows[0].Row,
                    view.Rows.Length == 0 ? null : view.Rows[^1].Row, candidates);
                var attemptBytes = GridEvidenceBytes(attempt);
                if (attemptBytes > NativeUiGridContract.MaximumScanEvidenceBytes - scanEvidenceBytes)
                    throw new OwnedVisibilityEvidenceException("grid_evidence_limit_exceeded");
                scanEvidenceBytes += attemptBytes;
                var attempts = new JsonArray(attempt);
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
                phase = "selection";
                RequireCurrent();
                var observation = ReadOwnedVisibilitySelection(grid, newScope(), gridId, view.Rows, columns, selection);
                RequireCurrent();
                if (attempted && (selection is null) != (observation is null))
                    throw new OwnedVisibilityEvidenceException("selection_pattern_changed");
                selection = observation;
            }

            void Dispatch(string effect, Action invoke)
            {
                phase = "dispatch";
                if (!TryDispatchOwnedViewport(gridCurrent, connected, () =>
                {
                    attempted = true;
                    lastEffect = effect;
                    confirmationRead = 0;
                    invoke();
                })) throw new OwnedVisibilityEvidenceException("grid_not_current");
                if (settleMs > 0)
                    Thread.Sleep(settleMs);
            }

            T ConfirmAfterEffect<T>(Func<T> read)
            {
                confirmationRead = 1;
                try
                {
                    return read();
                }
                catch (OwnedVisibilityEvidenceException error) when (error.Retryable)
                {
                    // An unsettled provider can be reread once. This never repeats the viewport action.
                    if (settleMs > 0)
                        Thread.Sleep(settleMs);
                    confirmationRead++;
                    return read();
                }
            }

            bool MoveViewport(IScrollPattern pattern, ScrollAmount? amount)
            {
                ObserveSelection();
                phase = "scroll_percent_before";
                var from = ReadOwnedScrollPercent(pattern);
                if (amount == ScrollAmount.LargeIncrement && from >= 100 - ScrollPercentEpsilon)
                    return false;
                if (amount != ScrollAmount.LargeIncrement && from <= ScrollPercentEpsilon)
                    return amount is null;

                Dispatch(amount == ScrollAmount.LargeIncrement ? "scroll_down" : amount is null ? "rewind" : "scroll_up", () =>
                {
                    if (amount is { } scroll)
                        pattern.Scroll(ScrollAmount.NoAmount, scroll);
                    else
                        pattern.SetScrollPercent(ScrollPatternConstants.NoScroll, 0);
                });
                return ConfirmAfterEffect(() =>
                {
                    Refresh();
                    ObserveSelection();
                    phase = "scroll_percent_after";
                    var to = ReadOwnedScrollPercent(pattern);
                    RequireCurrent();
                    var progress = amount == ScrollAmount.LargeIncrement ? to - from : from - to;
                    if (amount is null && confirmationRead > 1 && progress == 0 && selection is not null)
                        return false;
                    if (progress <= ScrollPercentEpsilon)
                        throw new OwnedVisibilityEvidenceException("scroll_progress_unconfirmed", retryable: progress >= 0);
                    return amount is not null || to <= ScrollPercentEpsilon;
                });
            }

            RowMatch RefreshTarget(OwnedRowBinding binding)
            {
                Refresh();
                phase = "target_membership";
                var candidates = MatchOwnedVisibilityRows(view, rowIndex, rowKey, identity);
                if (candidates.Count == 0)
                    throw new OwnedVisibilityEvidenceException("target_missing", retryable: true);
                if (candidates.Count != 1)
                    throw new OwnedVisibilityEvidenceException("target_ambiguous");
                var candidate = candidates[0];
                RequireOwnedRowBinding(binding, candidate, gridId, newScope());
                return candidate;
            }
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return attempted ? new JsonObject
            {
                ["status"] = "FAIL",
                ["reason"] = "grid viewport effect could not be confirmed",
                ["requested"] = RequestedRow(rowIndex, rowKey),
                ["viewport_effect_unconfirmed"] = true,
                ["confirmation_failure"] = new JsonObject
                {
                    ["effect"] = lastEffect,
                    ["phase"] = phase,
                    ["read"] = confirmationRead,
                    ["check"] = error is OwnedVisibilityEvidenceException evidence ? evidence.Message :
                        error is NativeWindowReadException boundary ? boundary.Stage.ToString() :
                        error is OwnedGridEvidenceLimitException ? "grid_evidence_limit_exceeded" : "provider_read_or_action_failed",
                },
                ["next_step"] = "Inspect the original grid before retrying. Do not automatically replay this action."
            } : OwnedVisibilityUnavailable(rowIndex, rowKey);
        }
        finally
        {
            dispatched = attempted;
        }
    }

    private static bool TryDispatchOwnedViewport(Func<bool> gridCurrent, Func<bool>? connected, Action invoke)
    {
        if (!gridCurrent() || connected?.Invoke() == false) return false;
        invoke();
        return true;
    }

    private static JsonObject? ResolveOwnedVisibleRow(AutomationElement grid, GridReadScope scope, JsonObject request,
        out RowMatch? resolved)
    {
        resolved = null;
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
            if (matches.Count == 0)
                return OwnedRowNotVisible(rowIndex, rowKey);
            var match = matches[0];
            var visible = OwnedVisibilityIntersects(grid, match.Element);
            resolved = match;
            return visible ? null : OwnedRowNotVisible(rowIndex, rowKey);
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
            projected[index] = ReadOwnedVisibilityRow(rows[index], index, columns, headers, scope);
        return new OwnedVisibilityView(rowCount, projected, SafeRect(grid));
    }

    private static RowMatch ReadOwnedVisibilityRow(AutomationElement row, int ordinal, List<string> columns,
        List<string> headers, GridReadScope scope)
    {
        var id = ReadOwnedVisibilityRuntimeId(row, "row_runtime_id_unavailable");
        var projected = BuildRow(row, ordinal, columns, headers, scope, requireLogicalIndex: true);
        if (!id.AsSpan().SequenceEqual(ReadOwnedVisibilityRuntimeId(row, "row_runtime_id_unavailable")))
            throw new OwnedVisibilityEvidenceException("row_runtime_id_changed_during_read", retryable: true);
        return new RowMatch(row, projected, id);
    }

    private static List<RowMatch> MatchOwnedVisibilityRows(OwnedVisibilityView view, int? rowIndex, string? rowKey,
        List<string> identity, bool includeKey = false) => view.Rows
        .Where(match => MatchesOwnedVisibilityRow(match.Row, rowIndex, rowKey, identity, includeKey)).ToList();

    private static bool MatchesOwnedVisibilityRow(JsonObject row, int? rowIndex, string? rowKey,
        List<string> identity, bool includeKey) =>
        (rowIndex is int index && IntValue(row["row_index"]) == index) ||
        ((rowIndex is null || includeKey) && !string.IsNullOrEmpty(rowKey) &&
         (RowMatchesKey(row, rowKey) || (!includeKey && OwnedVisibilityIdentity(row, identity) == rowKey)));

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
            var logicalIndex = RowIndex(row.Element, null, scope);
            if (logicalIndex is null)
                throw new OwnedVisibilityEvidenceException("logical_index_unavailable", retryable: true);
            if (logicalIndex != IntValue(row.Row["row_index"]))
                throw new OwnedVisibilityEvidenceException("logical_index_changed_during_read");
        }
    }

    private static bool OwnedVisibilityIntersects(AutomationElement grid, AutomationElement row)
    {
        if (!grid.Properties.BoundingRectangle.TryGetValue(out var viewport) || viewport.Width <= 0 || viewport.Height <= 0)
            throw new OwnedVisibilityEvidenceException("grid_bounds_unavailable", retryable: true);
        if (!row.Properties.BoundingRectangle.TryGetValue(out var bounds))
            throw new OwnedVisibilityEvidenceException("target_bounds_unavailable", retryable: true);
        return bounds.Width > 0 && bounds.Height > 0 && viewport.IntersectsWith(bounds) && !ProviderReportsOffscreen(row);
    }

    private static bool ProviderReportsOffscreen(AutomationElement row) =>
        row.Properties.IsOffscreen.TryGetValue(out var offscreen) && offscreen;

    private static int ReadOwnedVisibilityTargetIndex(int[] gridId, AutomationElement row, GridReadScope scope)
    {
        scope.Admit(row);
        if (row.Patterns.GridItem.TryGetPattern(out var item))
        {
            if (!item.ContainingGrid.TryGetValue(out var container) || container is null)
                throw new OwnedVisibilityEvidenceException("target_containing_grid_unavailable", retryable: true);
            if (!MatchesOwnedGrid(container, gridId, scope))
                throw new OwnedVisibilityEvidenceException("target_containing_grid_changed");
        }
        if (row.Patterns.SelectionItem.TryGetPattern(out var selection))
        {
            if (!selection.SelectionContainer.TryGetValue(out var owner) || owner is null)
                throw new OwnedVisibilityEvidenceException("target_selection_owner_unavailable", retryable: true);
            if (!MatchesOwnedGrid(owner, gridId, scope))
                throw new OwnedVisibilityEvidenceException("target_selection_owner_changed");
        }
        return RowIndex(row, null, scope) ?? -1;
    }

    private static int[] ReadOwnedVisibilityRuntimeId(AutomationElement element, string unavailable)
    {
        try { return NativeUiInvokeCommand.ReadRuntimeId(element); }
        catch (InvalidOperationException) { throw new OwnedVisibilityEvidenceException(unavailable, retryable: true); }
    }

    private static OwnedRowBinding PinOwnedRow(RowMatch match, int[] gridId, GridReadScope scope, int? requestedIndex)
    {
        var id = ReadOwnedVisibilityRuntimeId(match.Element, "target_runtime_id_unavailable");
        if (!id.AsSpan().SequenceEqual(match.ObservedId))
            throw new OwnedVisibilityEvidenceException("target_runtime_id_changed");
        var index = ReadOwnedVisibilityTargetIndex(gridId, match.Element, scope);
        if (requestedIndex is not null && index < 0)
            throw new OwnedVisibilityEvidenceException("target_logical_index_unavailable", retryable: true);
        if ((requestedIndex is int expected && index != expected) || (index >= 0 && index != IntValue(match.Row["row_index"])))
            throw new OwnedVisibilityEvidenceException("target_logical_index_changed");
        if (!HasOwnedVisibilityIdentity(match.Row))
            throw new OwnedVisibilityEvidenceException("target_data_unavailable");
        return new OwnedRowBinding(match, id, index);
    }

    private static void RequireOwnedRowBinding(OwnedRowBinding binding, RowMatch candidate, int[] gridId, GridReadScope scope)
    {
        if (!binding.Id.AsSpan().SequenceEqual(candidate.ObservedId) ||
            !binding.Id.AsSpan().SequenceEqual(ReadOwnedVisibilityRuntimeId(candidate.Element, "target_runtime_id_unavailable")))
            throw new OwnedVisibilityEvidenceException("target_runtime_id_changed");
        if (!SameOwnedVisibilityRow(binding.Match.Row, candidate.Row))
            throw new OwnedVisibilityEvidenceException("target_data_changed");
        var index = ReadOwnedVisibilityTargetIndex(gridId, candidate.Element, scope);
        if (binding.LogicalIndex >= 0 && index < 0)
            throw new OwnedVisibilityEvidenceException("target_logical_index_unavailable", retryable: true);
        if (binding.LogicalIndex != index || (index >= 0 && index != IntValue(candidate.Row["row_index"])))
            throw new OwnedVisibilityEvidenceException("target_logical_index_changed");
    }

    private static bool HasOwnedVisibilityIdentity(JsonObject projection) => RowIdentityCandidates(projection)
        .Any(value => !IsLikelyCellPlaceholder(value) && !IsLikelyClrTypeName(value));

    private static double ReadOwnedScrollPercent(IScrollPattern pattern) =>
        SafeVerticalScrollPercent(pattern) is double percent && percent >= 0 && percent <= 100
            ? percent : throw new OwnedVisibilityEvidenceException("scroll_percent_unavailable", retryable: true);

    private static Dictionary<string, OwnedVisibilitySelection>? ReadOwnedVisibilitySelection(AutomationElement grid,
        GridReadScope scope, int[] gridId, RowMatch[] projected, List<string> columns,
        Dictionary<string, OwnedVisibilitySelection>? retained)
    {
        scope.Admit(grid);
        var visible = new Dictionary<string, RowMatch>(StringComparer.Ordinal);
        foreach (var candidate in projected)
        {
            if (!ViewportTrue(candidate.Row["selected"]))
                continue;
            scope.Admit(candidate.Element);
            var rowId = string.Join(',', candidate.ObservedId!);
            if (!visible.TryAdd(rowId, candidate))
                throw new OwnedVisibilityEvidenceException("selection_visible_runtime_id_duplicate");
        }
        if (!grid.Patterns.Selection.TryGetPattern(out var selection))
            return visible.Count == 0 ? null : throw new OwnedVisibilityEvidenceException("selection_pattern_unavailable");
        if (!selection.Selection.TryGetValue(out var selected) || selected is null)
            throw new OwnedVisibilityEvidenceException("selection_aggregate_unavailable", retryable: true);
        if (retained is not null && retained.Count != selected.Length)
            throw new OwnedVisibilityEvidenceException("selection_count_changed");

        var observed = new Dictionary<string, OwnedVisibilitySelection>(selected.Length, StringComparer.Ordinal);
        List<string>? headers = null;
        foreach (var row in selected)
        {
            scope.Admit(row);
            if (!row.Patterns.SelectionItem.TryGetPattern(out var item) || !item.IsSelected.TryGetValue(out var isSelected))
                throw new OwnedVisibilityEvidenceException("selection_item_state_unavailable", retryable: true);
            if (!isSelected)
                throw new OwnedVisibilityEvidenceException("selection_item_not_selected");
            if (!item.SelectionContainer.TryGetValue(out var container) || container is null)
                throw new OwnedVisibilityEvidenceException("selection_owner_unavailable", retryable: true);
            if (!MatchesOwnedGrid(container, gridId, scope))
                throw new OwnedVisibilityEvidenceException("selection_owner_changed");

            var rowId = string.Join(',', ReadOwnedVisibilityRuntimeId(row, "selection_aggregate_runtime_id_unavailable"));
            OwnedVisibilitySelection? prior = null;
            if (retained is not null && !retained.TryGetValue(rowId, out prior))
                throw new OwnedVisibilityEvidenceException("selection_runtime_id_changed");
            var logicalIndex = -1;
            JsonObject? realizedRow = null;
            string? name;
            if (visible.Remove(rowId, out var candidate))
            {
                realizedRow = candidate.Row;
                if (!HasOwnedVisibilityIdentity(realizedRow))
                    throw new OwnedVisibilityEvidenceException("selection_realized_data_unavailable", retryable: true);
                headers ??= ColumnHeaders(grid, scope);
                var current = ReadOwnedVisibilityRow(candidate.Element, realizedRow["index"]!.GetValue<int>(), columns, headers, scope);
                if (!candidate.ObservedId.AsSpan().SequenceEqual(current.ObservedId) ||
                    !SameOwnedVisibilityRow(realizedRow, current.Row) || !ViewportTrue(current.Row["selected"]) ||
                    !JsonNode.DeepEquals(realizedRow["row_index"], current.Row["row_index"]))
                    throw new OwnedVisibilityEvidenceException("selection_realized_data_changed", retryable: true);
                name = StringValue(realizedRow["name"]);
                logicalIndex = RowIndex(candidate.Element, null, scope) ?? -1;
                if (logicalIndex >= 0 && logicalIndex != IntValue(realizedRow["row_index"]))
                    throw new OwnedVisibilityEvidenceException("selection_realized_index_changed", retryable: true);
            }
            else
            {
                // A virtualized selected data peer has no row container, cells or GridItem row index.
                // Its grid-owned SelectionItem and exact runtime identity still refer to the data item.
                if (!row.Patterns.VirtualizedItem.TryGetPattern(out _))
                    throw new OwnedVisibilityEvidenceException("selection_virtualized_pattern_unavailable", retryable: true);
                if (!row.Properties.Name.TryGetValue(out name) || string.IsNullOrWhiteSpace(name) ||
                    IsLikelyCellPlaceholder(name) || IsLikelyClrTypeName(name))
                    throw new OwnedVisibilityEvidenceException("selection_virtualized_name_unavailable", retryable: true);
            }

            var peer = row;
            if (prior is not null)
            {
                if (prior.Name != name)
                    throw new OwnedVisibilityEvidenceException("selection_name_changed");
                if (prior.RealizedRow is not null && realizedRow is not null &&
                    (prior.LogicalIndex != logicalIndex || !SameOwnedVisibilityRow(prior.RealizedRow, realizedRow)))
                    throw new OwnedVisibilityEvidenceException("selection_realized_data_changed");
                peer = prior.Peer;
                if (realizedRow is null)
                {
                    realizedRow = prior.RealizedRow;
                    logicalIndex = prior.LogicalIndex;
                }
            }
            // Keep the provider peer referenced while the virtualizing grid releases its visual row.
            if (!observed.TryAdd(rowId, new OwnedVisibilitySelection(peer, name, logicalIndex, realizedRow)))
                throw new OwnedVisibilityEvidenceException("selection_runtime_id_duplicate");
        }
        if (visible.Count != 0)
            throw new OwnedVisibilityEvidenceException("selection_aggregate_missing_realized_row");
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

    private static string? OwnedVisibilityIdentity(JsonObject row, List<string> identity, bool releasedFallback = false)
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
        var explicitIdentity = releasedFallback
            ? ViewportText(row["automation_id"]) ?? ViewportText(row["name"])
            : RowIdentityCandidates(row).FirstOrDefault();
        return explicitIdentity ?? (IntValue(row["row_index"]) is int index ? $"row:{index}" : null);
    }

    private static JsonObject CompactOwnedVisibilityRow(JsonObject row, List<string> identity)
    {
        var compact = CompactRow(row);
        if (row["row_index"] is null)
            compact["index"] = null;
        compact["identity"] = OwnedVisibilityIdentity(row, identity);
        return compact;
    }

    private static JsonObject CompactOwnedVisibility(OwnedVisibilityView view, List<string> identity, RowMatch? required = null)
    {
        var included = required is null;
        var visible = new JsonArray();
        int? first = null;
        int? last = null;
        if (ViewportBounds(view.Bounds) is { } viewport)
        {
            foreach (var match in view.Rows)
            {
                if (!IntersectsViewport(match.Row, viewport) || ProviderReportsOffscreen(match.Element))
                    continue;
                var row = CompactOwnedVisibilityRow(match.Row, identity);
                visible.Add(row);
                included |= ReferenceEquals(match, required);
                if (IntValue(match.Row["row_index"]) is int index)
                {
                    first ??= index;
                    last = index;
                }
            }
        }
        if (!included)
            throw new OwnedVisibilityEvidenceException("target_not_in_viewport_snapshot", retryable: true);
        return new JsonObject
        {
            ["first_visible_index"] = first,
            ["last_visible_index"] = last,
            ["visible_rows"] = visible,
            ["identity_strategy"] = IdentityStrategy(identity),
            ["row_count"] = view.RowCount
        };
    }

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
