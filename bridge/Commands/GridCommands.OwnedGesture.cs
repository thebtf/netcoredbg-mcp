using Rectangle = System.Drawing.Rectangle;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using static FlaUIBridge.Commands.OwnedPointerInput;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal sealed record GestureCell(AutomationElement Element, string Name, int Index, int[] Id, string Text);
    internal sealed record GestureTarget(OwnedRowBinding Row, GestureCell? Cell, AutomationElement Hit, int[] HitId,
        Point Screen, Rect Bounds, Receiver Receiver, int Dpi);
    internal sealed record GestureEdgeHit(AutomationElement Element, int[] Id)
    {
        internal bool Matches(GestureEdgeHit other) => Element.Equals(other.Element) && Id.AsSpan().SequenceEqual(other.Id);
    }
    internal sealed record GestureClip(GestureTarget Interior, Rectangle GridBounds, Rectangle RowBounds,
        GestureEdgeHit MiddleLane, GestureEdgeHit QuarterLane);

    internal static JsonObject? ResolveGestureRow(AutomationElement grid, GridReadScope scope, JsonObject request,
        out OwnedRowBinding? binding)
    {
        var refusal = ResolveOwnedVisibleRow(grid, scope, request, out var match);
        binding = match is null ? null : PinOwnedRow(match, NativeUiInvokeCommand.ReadRuntimeId(grid), scope,
            ReadOptionalInt(request, "row_index"));
        return refusal;
    }

    internal static bool CanRevealGesture(JsonObject? refusal) =>
        refusal is not null && NativeUiGridContract.Text(refusal, "reason") == "grid row is not visible";

    internal static JsonObject? RevealGestureRow(AutomationElement grid, Func<GridReadScope> newScope, Func<bool> current,
        Func<bool> connected, JsonObject request, OwnedRowBinding? original, GestureClip? clip, nint hwnd, int pid,
        out bool dispatched, out OwnedRowBinding? visible) =>
        EnsureOwnedVisible(grid, newScope, current, request, original, out dispatched, out visible, connected: connected,
            alignRevealedRow: NativeUiGridContract.Text(request, "action") == "double_click_row",
            confirmInitialClip: clip is null ? null : row =>
                InspectGestureTarget(grid, newScope(), row, request, hwnd, pid, inspectClip: true,
                    expected: clip.Interior).Clip is { } live && live.GridBounds == clip.GridBounds &&
                    live.RowBounds == clip.RowBounds && live.MiddleLane.Matches(clip.MiddleLane) &&
                    live.QuarterLane.Matches(clip.QuarterLane));

    internal static JsonObject? ConfirmVisibleGestureRow(AutomationElement grid, Func<GridReadScope> newScope, Func<bool> current,
        JsonObject request, OwnedRowBinding original, out OwnedRowBinding? visibleRow) =>
        EnsureOwnedVisible(grid, newScope, current, request, original, out _, out visibleRow, allowMovement: false);

    internal static bool MatchesRevealedGestureRow(OwnedRowBinding row, OwnedRowBinding revealed) =>
        row.Id.AsSpan().SequenceEqual(revealed.Id) && row.LogicalIndex == revealed.LogicalIndex &&
        SameOwnedVisibilityRow(row.Match.Row, revealed.Match.Row);

    internal static (GestureTarget? Target, GestureClip? Clip) InspectGestureTarget(AutomationElement grid,
        GridReadScope scope, OwnedRowBinding row, JsonObject request, nint hwnd, int pid, bool inspectClip = false,
        GestureTarget? expected = null, GestureCell? requiredCell = null)
    {
        var gridId = NativeUiInvokeCommand.ReadRuntimeId(grid);
        var element = row.Match.Element;
        if (!OwnsGestureAncestry(element, grid, scope, passive: false)) return default;
        var doubleClick = NativeUiGridContract.Text(request, "action") == "double_click_row";
        var column = NativeUiGridContract.Text(request, "column");
        if (!doubleClick && column is null) return PinTarget(null);

        GestureCell? cell = null;
        GestureClip? clipped = null;
        var headers = ColumnHeaders(grid, scope);
        var columns = ReadColumns(request);
        foreach (var candidate in new GridRow(element.FrameworkAutomationElement).Cells)
        {
            scope.Admit(candidate);
            if (!candidate.Patterns.GridItem.TryGetPattern(out var item))
            {
                if (candidate.Properties.FrameworkId.ValueOrDefault == "WPF" &&
                    candidate.Properties.ClassName.ValueOrDefault == "DataGridDetailsPresenter") continue;
                return default;
            }
            if (!item.Column.TryGetValue(out var col) || col < 0 ||
                !item.Row.TryGetValue(out var index) || index < 0 || index != row.LogicalIndex ||
                !item.ContainingGrid.TryGetValue(out var container) || container is null ||
                !MatchesOwnedGrid(container, gridId, scope) || !OwnsGestureAncestry(candidate, element, scope, passive: false))
                return default;
            var actual = CellKey(candidate, col, columns, headers);
            if (column is not null && actual != column) continue;
            if (cell is not null) return default;
            if (column is null && (expected?.Cell ?? requiredCell) is { } originalCell && !originalCell.Element.Equals(candidate)) continue;
            var bound = new GestureCell(candidate, actual, col, NativeUiInvokeCommand.ReadRuntimeId(candidate),
                ReadCellText(candidate, scope));
            if (column is null)
            {
                var inspected = PinTarget(bound);
                if (inspected.Target is not null) return inspected;
                clipped ??= inspected.Clip;
                continue;
            }
            cell = bound;
        }
        return cell is null ? (null, clipped) : PinTarget(cell);

        (GestureTarget? Target, GestureClip? Clip) PinTarget(GestureCell? targetCell)
        {
            if (requiredCell is not null && !SameCell(requiredCell, targetCell)) return default;
            var target = targetCell?.Element ?? element;
            if (!target.Properties.IsEnabled.TryGetValue(out var enabled) || !enabled || ProviderReportsOffscreen(target) ||
                !target.Properties.BoundingRectangle.TryGetValue(out var rect) || rect.Width <= 0 || rect.Height <= 0 ||
                !grid.Properties.BoundingRectangle.TryGetValue(out var gridBounds)) return default;
            var intersection = Rectangle.Intersect(rect, gridBounds);
            if (intersection.Width <= 0 || intersection.Height <= 0) return default;
            var bounds = new Rect(rect.Left, rect.Top, rect.Right, rect.Bottom);
            var dpi = checked((int)GetDpiForWindow(hwnd));
            if (dpi <= 0) return default;
            if (expected is not null &&
                (!expected.Row.Match.Element.Equals(element) || !expected.Row.Id.AsSpan().SequenceEqual(row.Id) ||
                 expected.Row.LogicalIndex != row.LogicalIndex || !SameOwnedVisibilityRow(expected.Row.Match.Row, row.Match.Row) ||
                 IntValue(expected.Row.Match.Row["index"]) != IntValue(row.Match.Row["index"]) ||
                 !SameCell(expected.Cell, targetCell) || expected.Bounds != bounds || expected.Dpi != dpi)) return default;

            if (doubleClick)
            {
                if (rect.Width < 4 || rect.Height < 4) return default;
                var center = new Point(rect.Left + rect.Width / 2, rect.Top + rect.Height / 2);
                if (TryPoint(center) is not { } pinned || !ReceivesInset(new Point(rect.Left + 1, center.Y)) ||
                    !ReceivesInset(new Point(rect.Right - 2, center.Y)) || !ReceivesInset(new Point(center.X, rect.Top + 1)))
                    return default;
                var lower = new Point(center.X, rect.Bottom - 2);
                var insideGrid = intersection.Contains(lower.X, lower.Y);
                if ((!inspectClip && !insideGrid) || Pin(hwnd, pid, lower) != pinned.Receiver) return default;
                AutomationElement? middleHit = null;
                if (insideGrid)
                {
                    if (RawHit(lower) is not { } hit) return default;
                    if (OwnsCell(hit)) return (pinned, null);
                    middleHit = hit;
                }
                if (!inspectClip || !IsWpf(grid, "DataGrid") || !IsWpf(element, "DataGridRow") ||
                    !IsWpf(target, "DataGridCell") || !element.Patterns.ScrollItem.TryGetPattern(out _) ||
                    !element.Properties.BoundingRectangle.TryGetValue(out var rowBounds) ||
                    !grid.Patterns.Scroll.TryGetPattern(out var scroll) ||
                    !scroll.VerticallyScrollable.TryGetValue(out var vertical) || !vertical)
                    return default;

                // Only the native receiver is checked outside the Grid. UIA must prove both lanes inside it.
                var edge = insideGrid ? lower.Y : gridBounds.Bottom - 1;
                var otherX = rect.Left + rect.Width / 4;
                if (edge <= center.Y || otherX == center.X || (!insideGrid && rowBounds.Bottom <= gridBounds.Bottom) ||
                    !ReceivesInset(new Point(otherX, center.Y)) || Pin(hwnd, pid, new Point(otherX, lower.Y)) != pinned.Receiver ||
                    ReadEdge(new Point(center.X, edge), middleHit) is not { } middleEdge ||
                    ReadEdge(new Point(otherX, edge)) is not { } quarterEdge)
                    return default;
                return (null, new GestureClip(pinned, gridBounds, rowBounds, middleEdge, quarterEdge));

                bool ReceivesInset(Point p) => intersection.Contains(p.X, p.Y) &&
                    Pin(hwnd, pid, p) == pinned.Receiver && OwnedCellHit(p) is not null;

                GestureEdgeHit? ReadEdge(Point p, AutomationElement? hit = null)
                {
                    if (!intersection.Contains(p.X, p.Y) || !rowBounds.Contains(p.X, p.Y) ||
                        (!insideGrid && Pin(hwnd, pid, p) != pinned.Receiver)) return null;
                    hit ??= RawHit(p);
                    if (hit is null) return null;
                    scope.Admit(hit);
                    var hitId = NativeUiInvokeCommand.ReadRuntimeId(hit);
                    if (grid.Equals(hit)) return gridId.AsSpan().SequenceEqual(hitId) ? new(hit, hitId) : null;
                    if (!insideGrid) return null;

                    var walker = hit.Automation.TreeWalkerFactory.GetRawViewWalker();
                    var chrome = hit;
                    if (hit.Properties.FrameworkId.ValueOrDefault == "WPF" &&
                        hit.Properties.ControlType.ValueOrDefault is ControlType.Thumb or ControlType.Button)
                    {
                        if (walker.GetParent(hit) is not { } parent) return null;
                        scope.Admit(parent);
                        chrome = parent;
                    }
                    if (!IsWpf(chrome, "ScrollBar") || chrome.Properties.ControlType.ValueOrDefault != ControlType.ScrollBar ||
                        chrome.Properties.AutomationId.ValueOrDefault != "PART_HorizontalScrollBar" ||
                        !chrome.Properties.BoundingRectangle.TryGetValue(out var bar) || bar.Top <= center.Y ||
                        !bar.Contains(p.X, p.Y) || walker.GetParent(chrome) is not { } owner) return null;
                    scope.Admit(owner);
                    if (IsWpf(owner, "ScrollViewer") && owner.Properties.AutomationId.ValueOrDefault == "DG_ScrollViewer")
                    {
                        if (walker.GetParent(owner) is not { } gridParent) return null;
                        scope.Admit(gridParent);
                        owner = gridParent;
                    }
                    return grid.Equals(owner) && gridId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(owner))
                        ? new(hit, hitId) : null;
                }
            }
            if (expected is not null) return (TryPoint(expected.Screen), null);
            if (target.TryGetClickablePoint(out var clickable) && TryPoint(new Point(clickable.X, clickable.Y)) is { } provider)
                return (provider, null);
            return (TryPoint(new Point(intersection.Left + intersection.Width / 2, intersection.Top + intersection.Height / 2)), null);

            AutomationElement? RawHit(Point screen) => target.Automation.FromPoint(new System.Drawing.Point(screen.X, screen.Y));

            AutomationElement? OwnedCellHit(Point screen)
            {
                var hit = RawHit(screen);
                return hit is not null && OwnsCell(hit) ? hit : null;
            }

            bool OwnsCell(AutomationElement hit) => OwnsGestureAncestry(hit, target, scope, passive: true,
                allowCell: targetCell is null ? IsRowCell : null);

            GestureTarget? TryPoint(Point screen)
            {
                if (!intersection.Contains(screen.X, screen.Y) || Pin(hwnd, pid, screen) is not { } receiver ||
                    expected is not null && (expected.Receiver != receiver || expected.Screen != screen) ||
                    OwnedCellHit(screen) is not { } hit) return null;
                var hitId = NativeUiInvokeCommand.ReadRuntimeId(hit);
                if (expected is not null && (!expected.Hit.Equals(hit) || !expected.HitId.AsSpan().SequenceEqual(hitId))) return null;
                return new(row, targetCell, hit, hitId, screen, bounds, receiver, dpi);
            }
        }

        bool IsRowCell(AutomationElement candidate) =>
            candidate.Patterns.GridItem.TryGetPattern(out var item) &&
            item.Row.TryGetValue(out var index) && index >= 0 && index == row.LogicalIndex &&
            item.Column.TryGetValue(out var col) && col >= 0 &&
            item.ContainingGrid.TryGetValue(out var container) && container is not null && MatchesOwnedGrid(container, gridId, scope) &&
            new GridRow(element.FrameworkAutomationElement).Cells.Any(member => member.Equals(candidate));

        static bool IsWpf(AutomationElement candidate, string className) =>
            candidate.Properties.FrameworkId.ValueOrDefault == "WPF" && candidate.Properties.ClassName.ValueOrDefault == className;

        static bool SameCell(GestureCell? a, GestureCell? b) => a is null ? b is null :
            b is not null && a.Index == b.Index && a.Name == b.Name && a.Text == b.Text &&
            a.Element.Equals(b.Element) && a.Id.AsSpan().SequenceEqual(b.Id);
    }

    private static bool OwnsGestureAncestry(AutomationElement start, AutomationElement target, GridReadScope scope, bool passive, Func<AutomationElement, bool>? allowCell = null)
    {
        var walker = start.Automation.TreeWalkerFactory.GetRawViewWalker();
        AutomationElement? element = start;
        for (var depth = 0; element is not null && depth < 128; depth++, element = walker.GetParent(element))
        {
            scope.Admit(element);
            if (target.Equals(element)) return true;
            if (!passive || allowCell?.Invoke(element) == true) continue;
            if (!element.Properties.ControlType.TryGetValue(out var type) || type is not
                (ControlType.Text or ControlType.Custom or ControlType.Pane or ControlType.Group) ||
                element.Patterns.Invoke.TryGetPattern(out _) || element.Patterns.Toggle.TryGetPattern(out _) ||
                element.Patterns.ExpandCollapse.TryGetPattern(out _) || element.Patterns.SelectionItem.TryGetPattern(out _) ||
                element.Patterns.RangeValue.TryGetPattern(out _) || element.Patterns.Value.TryGetPattern(out _)) return false;
        }
        return false;
    }

    internal static JsonObject ProjectGesture(GestureTarget target, string action, JsonObject request)
    {
        var row = target.Row.Match.Row;
        var (_, identity) = OwnedVisibilityColumns(request);
        var resolved = CompactOwnedVisibilityRow(row, identity);
        var payload = new JsonObject
        {
            ["status"] = "PASS", ["clicked"] = true, ["row_index"] = IntValue(row["index"]),
            ["row"] = row.DeepClone(), ["resolved_row"] = resolved,
            ["x"] = target.Screen.X, ["y"] = target.Screen.Y,
        };
        var result = new JsonObject { ["x"] = target.Screen.X, ["y"] = target.Screen.Y };
        // A full SendInput count establishes that the packets were submitted. It cannot
        // establish which row handled either down: a scroll or layout change after the last
        // provider read can put another row under the same point without changing the HWND,
        // the cursor or the foreground. The row and column fields below are that last
        // confirmed pre-dispatch observation, not a receiver's receipt.
        payload["pointer_submitted"] = true;
        payload["application_delivery_confirmed"] = false;
        payload["target_evidence"] = "pre_dispatch";
        switch (action)
        {
            case "right_click_row":
                payload["click_kind"] = "right";
                payload["right_clicked"] = true;
                result["rightClicked"] = true;
                break;
            case "double_click_row":
                payload["click_kind"] = "double";
                payload["double_clicked"] = true;
                result["doubleClicked"] = true;
                break;
            default: result["clicked"] = true; break;
        }
        payload["click_result"] = result;
        if (target.Cell is { } cell && request["column"] is { } requestedColumn)
        {
            payload["column"] = requestedColumn.DeepClone();
            payload["actual_column"] = cell.Name;
        }
        return payload;
    }
}
