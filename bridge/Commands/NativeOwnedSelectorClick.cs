using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;
using Interop.UIAutomationClient;
using static FlaUIBridge.Commands.NativeOwnedPointer.InvokeCapability;

namespace FlaUIBridge.Commands;

internal static class NativeOwnedSelectorClick
{
    internal static async Task ExchangeAsync(JsonObject request, int pid, UIA3Automation automation,
        Func<JsonObject, Task> send, Func<Task<JsonObject?>> read, Func<bool> connected)
    {
        var mayHaveDispatched = false;
        JsonObject result;
        try { result = await RunAsync(); }
        catch (System.Reflection.AmbiguousMatchException)
        {
            result = mayHaveDispatched ? Unknown() : Failed("The click selector is ambiguous.");
        }
        catch (Exception) { result = mayHaveDispatched ? Unknown() : Failed("The owned click target could not be verified."); }
        await send(result);

        async Task<JsonObject> RunAsync()
        {
            if (request.Count != 8 || (int?)request["processId"] != pid || (string?)request["processIdentity"] is not { } identity ||
                (long?)request["hwnd"] is not { } launch || request["selector"] is not JsonObject selector ||
                !NativeSelectorClickWire.ValidSelector(selector) || (bool?)request["stealth"] is not { } stealth ||
                request["selectedWindow"] is not JsonObject { Count: 2 } window || (string?)window["hwnd"] is not { } hwndText ||
                !long.TryParse(hwndText, NumberStyles.None, CultureInfo.InvariantCulture, out var handle) || handle == 0 ||
                !NativeSelectorClickWire.IsRuntimeId(window["runtimeId"])) return Failed("Invalid owned click request.");
            using var retained = Process.GetProcessById(pid);
            _ = retained.SafeHandle;
            nint anchor = new(launch), hwnd = new(handle);
            bool IsOwned(nint candidate) => NativeOwnedPointer.IsOwnedRoot(candidate, pid);
            bool Holds()
            {
                if (!IsOwned(anchor) || !IsOwned(hwnd) || !NativeUiInvokeCommand.IsProcessWindowCurrent(retained, identity, anchor))
                    return false;
                var current = NativeApplicationWindow.Resolve(retained);
                return current == anchor || current == hwnd;
            }
            var exact = NativeSelectorClickWire.ExactId(selector);
            (AutomationElement Root, AutomationElement Scope, AutomationElement Target)? Resolve(AutomationElement? pinnedScope = null)
            {
                if (!connected() || !Holds()) return null;
                var root = automation.FromHandle(hwnd);
                if (!NativeUiInvokeCommand.IsRootBound(root, pid, hwnd) || !SameId(root, window["runtimeId"])) return null;
                if (pinnedScope is not null && selector.Count == 2 && (string?)selector["root_id"] is { } scopeKey &&
                    (string?)selector["xpath"] is { } xpath && !pinnedScope.Equals(root))
                {
                    if (root.Properties.AutomationId.ValueOrDefault == scopeKey || root.Name == scopeKey || !InRoot(pinnedScope, root)) return null;
                    var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
                    var boundary = new NativeRootBoundary(windows, root);
                    if (!boundary.IsContentOfRoot(pinnedScope)) return null;
                    // The committed scope lets the XPath walk run alongside the fresh window-wide uniqueness check.
                    var lookup = Task.Run(() => NativeUiLegacyDiscoveryCommand.UniqueActionIdDescendant(root, scopeKey, pid, boundary, windows.Count));
                    IReadOnlyList<AutomationElement> matches;
                    AutomationElement? scope;
                    try { matches = ScopedDiscoveryXPath.Select(pinnedScope, pid, xpath, node => !boundary.IsContentOfRoot(node)); }
                    finally { scope = lookup.GetAwaiter().GetResult(); }
                    if (matches.Count > 1) throw new System.Reflection.AmbiguousMatchException("The click selector is ambiguous.");
                    if (scope is null || !scope.Equals(pinnedScope) || matches.Count != 1 ||
                        !InRoot(matches[0], scope) || !InRoot(matches[0], root)) return null;
                    return (root, scope, matches[0]);
                }
                var selected = NativeUiLegacyDiscoveryCommand.ResolveClick(automation, root, pid, selector, exact is not null);
                return selected is { } match && InRoot(match.Target, root) ? (root, match.Scope, match.Target) : null;
            }
            bool InRoot(AutomationElement element, AutomationElement root) => ScopedDiscoveryXPath.WithinRoot(element, root, pid,
                node => node.Properties.NativeWindowHandle.TryGetValue(out var native) && native != 0 && !NativeOwnedPointer.IsWithin(native, hwnd));
            using var dpi = NativeOwnedPointer.PhysicalDpi.Enter();
            if (Resolve() is not { } prepared) return Failed("No unique click target in the original window.");
            var targetId = NativeUiInvokeCommand.ReadRuntimeId(prepared.Target);
            var scopeId = NativeUiInvokeCommand.ReadRuntimeId(prepared.Scope);
            var capability = exact is null ? Absent : ReadInvoke(prepared.Target, out _);
            if (capability == Disallowed) return Failed("The InvokePattern capability could not be verified.");
            var invoke = capability == Present;
            SelectorPoint? physical = null;
            if (invoke)
            {
                NativeProviderAutomation.DisableAutomaticFocus(automation);
            }
            else
            {
                if (!dpi.Established) return Failed("The physical click could not establish a per-monitor DPI context.");
                var admission = PinPhysical(prepared.Target, prepared.Root);
                if (admission.Pin is null) return Failed(admission.Reason!);
                physical = admission.Pin;
            }
            var permit = new JsonObject
            {
                ["selector"] = selector.DeepClone(), ["elementRuntimeId"] = JsonSerializer.SerializeToNode(targetId),
                ["scopeRuntimeId"] = JsonSerializer.SerializeToNode(scopeId), ["route"] = invoke ? "invoke" : "physical",
                ["point"] = physical?.Native.ToWire(),
            };
            // A thread DPI context cannot survive an asynchronous pipe read.
            dpi.Dispose();
            await send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["ownedClick"] = permit.DeepClone() });
            if (await read() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["ownedClick"], permit))
                return Failed("The click was not authorized.");

            using var commitDpi = NativeOwnedPointer.PhysicalDpi.Enter();
            if (!invoke && !commitDpi.Established) return Failed("The click target changed before dispatch.");
            if (invoke)
            {
                if (Recheck() is not { } current) return Failed("The click target changed before dispatch.");
                using var prior = stealth ? NativeOwnedPointer.ForegroundPin.TryCapture() : null;
                if (stealth && prior is null) return Failed("The previous foreground window could not be pinned; no click was dispatched.");
                if (ReadInvoke(current.Target, out var pattern) != Present || pattern is null)
                    return Failed("InvokePattern is no longer available or could not be verified.");
                if (!SameId(current.Root, window["runtimeId"]) || !InRoot(current.Target, current.Root) ||
                    !targetId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(current.Target)) ||
                    !StringComparer.Ordinal.Equals(current.Target.AutomationId, exact) || !Holds() || !connected() ||
                    prior?.IsCurrentForeground() == false)
                    return Failed("The click target changed before InvokePattern dispatch.");
                var restored = true;
                var trace = prior is not null;
                var dispatch = trace ? NativeOwnedPointer.SampleForeground() : default;
                (uint Tick, long Hwnd) returned = default;
                try
                {
                    mayHaveDispatched = true;
                    pattern.Invoke();
                    if (trace) returned = NativeOwnedPointer.SampleForeground();
                }
                finally
                {
                    if (prior is not null) restored = prior.RestoreFrom(hwnd, pid, Holds, observeInvoke: true);
                }
                var outcome = restored ? Complete(NativeSelectorClickWire.InvokeResult(exact!, stealth)) : Unknown();
                if (trace && prior is not null)
                {
                    var checkedForeground = NativeOwnedPointer.SampleForeground();
                    outcome[NativeSelectorClickWire.ForegroundTrace] = JsonSerializer.SerializeToNode(new
                    {
                        targetHwnd = hwnd.ToInt64(),
                        targetPid = pid,
                        pinnedHwnd = prior.Hwnd.ToInt64(),
                        dispatch = new { tick = dispatch.Tick, hwnd = dispatch.Hwnd },
                        returned = new { tick = returned.Tick, hwnd = returned.Hwnd },
                        restored = new { tick = checkedForeground.Tick, hwnd = checkedForeground.Hwnd },
                        restorationConfirmed = restored,
                    });
                }
                return outcome;
            }

            bool RevalidatePoint() => Recheck() is { } live &&
                (exact is null || ReadInvoke(live.Target, out _) == Absent) &&
                PinPhysical(live.Target, live.Root, physical).Pin is { } fresh && physical!.Matches(fresh);
            var clock = Stopwatch.StartNew();
            var native = physical!.Native;
            var dispatched = native.Dispatch(stealth, exact is null, RevalidatePoint, Holds, connected, () => mayHaveDispatched = true);
            if ((string?)dispatched["status"] != "complete") return dispatched;
            return Complete(NativeSelectorClickWire.PhysicalResult(exact, stealth, native.Point.X, native.Point.Y, (int)clock.ElapsedMilliseconds));

            (AutomationElement Root, AutomationElement Scope, AutomationElement Target)? Recheck() => Resolve(prepared.Scope) is { } live &&
                prepared.Target.Equals(live.Target) && prepared.Scope.Equals(live.Scope) &&
                targetId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(live.Target)) &&
                scopeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(live.Scope)) ? live : null;

            (SelectorPoint? Pin, string? Reason) PinPhysical(AutomationElement element, AutomationElement root,
                SelectorPoint? preparedPin = null)
            {
                if (!element.Properties.IsEnabled.TryGetValue(out var enabled) || !enabled ||
                    !element.Properties.IsOffscreen.TryGetValue(out var offscreen) || offscreen)
                    return (null, "The physical click target is disabled, offscreen, or its visibility could not be verified.");
                var rect = element.BoundingRectangle;
                if (rect.Width <= 0 || rect.Height <= 0) return (null, "The physical click target has no usable UI Automation bounds.");
                Point clickable = default;
                var providerPoint = exact is not null && element.TryGetClickablePoint(out clickable);
                var point = exact is null && preparedPin is not null ? new Point(preparedPin.Native.Point.X, preparedPin.Native.Point.Y) :
                    providerPoint ? clickable : new Point(rect.X + rect.Width / 2, rect.Y + rect.Height / 2);
                var allowInterior = preparedPin is null && exact is null;
                string? reason = null;
                var pin = NativeOwnedPointer.PinSelectorPoint<SelectorPoint>(rect, point, allowInterior, CheckPoint);
                return (pin, pin is null ? reason : null);

                (SelectorPoint? Pin, bool DifferentHit) CheckPoint(Point candidate)
                {
                    if (!rect.Contains(candidate)) return Refuse("The physical point is outside the selected element's bounds.");
                    if (automation.FromPoint(candidate) is not { } hit)
                        return Refuse("UI Automation found no element at the physical point.");
                    RowCell? cell = null;
                    if (!hit.Equals(element))
                    {
                        if (exact is not null)
                            cell = TryPinWpfRowCell(element, hit, candidate, providerPoint, node => InRoot(node, root));
                        if (cell is null)
                        {
                            var tryInterior = allowInterior && candidate == point &&
                                element.Properties.ControlType.TryGetValue(out var control) && control == ControlType.Button &&
                                InRoot(hit, root) && NativeOwnedPointer.Pin.TryCreate(hwnd, pid, candidate, rect, targetId) is not null;
                            return Refuse("UI Automation hit a different element at the physical point.", tryInterior);
                        }
                    }
                    if (!InRoot(hit, root)) return Refuse("The UI Automation hit is outside the original window scope.");
                    var hitId = NativeUiInvokeCommand.ReadRuntimeId(hit);
                    if (!(cell is { } rowCell ? rowCell.Identity.MatchesHit(hitId) : targetId.AsSpan().SequenceEqual(hitId)))
                        return Refuse("The UI Automation hit has a different runtime ID.");
                    var fresh = NativeOwnedPointer.Pin.TryCreate(hwnd, pid, candidate, rect, hitId);
                    return fresh is null ? Refuse("The physical point failed native receiver validation in the original window.") :
                        (new SelectorPoint(fresh, cell), false);
                }

                (SelectorPoint?, bool) Refuse(string message, bool tryInterior = false)
                {
                    reason ??= message;
                    return (null, tryInterior);
                }
            }
        }
    }

    private sealed record SelectorPoint(NativeOwnedPointer.Pin Native, RowCell? Cell)
    {
        internal bool Matches(SelectorPoint fresh) => Native.Matches(fresh.Native) &&
            (Cell is null ? fresh.Cell is null : fresh.Cell is { } cell && Cell.Matches(cell));
    }

    private sealed record CellText(AutomationElement Element, Rectangle Bounds)
    {
        internal bool Matches(CellText fresh) => Element.Equals(fresh.Element) && Bounds == fresh.Bounds;
    }

    private sealed record RowCell(AutomationElement Grid, Rectangle GridBounds, AutomationElement Cell, Rectangle CellBounds,
        WpfRowHitPolicy.RowHitIdentity Identity, int Row, int Column, bool ProviderPoint, CellText? Text)
    {
        internal bool Matches(RowCell fresh) => Grid.Equals(fresh.Grid) && Cell.Equals(fresh.Cell) && Identity.Matches(fresh.Identity) &&
            GridBounds == fresh.GridBounds && CellBounds == fresh.CellBounds &&
            Row == fresh.Row && Column == fresh.Column && ProviderPoint == fresh.ProviderPoint &&
            (Text is null ? fresh.Text is null : fresh.Text is { } text && Text.Matches(text));
    }

    private static RowCell? TryPinWpfRowCell(AutomationElement row, AutomationElement hit, Point point, bool providerPoint,
        Func<AutomationElement, bool> inRoot)
    {
        if (!IsWpf(row, ControlType.DataItem, "DataGridRow")) return null;
        var walker = row.Automation.TreeWalkerFactory.GetRawViewWalker();
        var cell = hit;
        CellText? text = null;
        ReadOnlyMemory<int>? textId = null;
        if (IsWpf(hit, ControlType.Text, "TextBlock"))
        {
            var textBounds = hit.BoundingRectangle;
            if (!providerPoint || !inRoot(hit) || !Visible(hit) || !textBounds.Contains(point) ||
                walker.GetParent(hit) is not { } parent || !inRoot(parent) ||
                !IsWpf(parent, ControlType.Custom, "DataGridCell") || !row.Equals(walker.GetParent(parent))) return null;
            bool? focusable = hit.Properties.IsKeyboardFocusable.TryGetValue(out var focus) ? focus : null;
            var hasRawChild = walker.GetFirstChild(hit) is not null;
            bool? readOnly = parent.Patterns.Value.TryGetPattern(out var value) && value.IsReadOnly.TryGetValue(out var read) ? read : null;
            if (!WpfRowHitPolicy.IsPassiveText(focusable, hasRawChild, readOnly) || !HasOnlyPassiveTextPatterns(hit)) return null;
            cell = parent;
            text = new CellText(hit, textBounds);
            textId = NativeUiInvokeCommand.ReadRuntimeId(hit);
        }
        if (!IsWpf(cell, ControlType.Custom, "DataGridCell") ||
            !inRoot(cell) || !Visible(cell) || !row.Equals(cell.Parent) ||
            !row.Patterns.SelectionItem.TryGetPattern(out var selection) ||
            !selection.SelectionContainer.TryGetValue(out var grid) || grid is null || !inRoot(grid) ||
            !IsWpf(grid, ControlType.DataGrid, "DataGrid") || !Visible(grid) || !grid.Equals(row.Parent) ||
            !grid.Patterns.Grid.TryGetPattern(out var gridPattern) ||
            !gridPattern.RowCount.TryGetValue(out var rows) || !gridPattern.ColumnCount.TryGetValue(out var columns) ||
            cell.FrameworkAutomationElement is not UIA3FrameworkAutomationElement uia)
            return null;
        var invoke = ReadInvoke(cell, out _);
        var hasSelectionItem = invoke == Absent && uia.NativeElement.GetCurrentPattern(UIA_PatternIds.UIA_SelectionItemPatternId) is not null;
        if (!WpfRowHitPolicy.IsPassiveCell(invoke, hasSelectionItem)) return null;

        // Do not call Grid.GetItem: stock WPF scrolls and updates layout even on a lookup.
        var gridId = NativeUiInvokeCommand.ReadRuntimeId(grid);
        var identity = new WpfRowHitPolicy.RowHitIdentity(gridId, NativeUiInvokeCommand.ReadRuntimeId(cell), textId);
        if (!identity.HasDistinctLeaf) return null;
        if (!cell.Patterns.GridItem.TryGetPattern(out var cellItem) || !Coordinates(cellItem, out var index, out var column) ||
            (row.Patterns.GridItem.TryGetPattern(out var rowItem) &&
             (!Coordinates(rowItem, out var rowIndex, out _) || rowIndex != index)))
            return null;
        var gridBounds = grid.BoundingRectangle;
        var cellBounds = cell.BoundingRectangle;
        if (!gridBounds.Contains(point) || !cellBounds.Contains(point)) return null;

        int remaining = 256;
        bool found = false;
        for (var peer = walker.GetFirstChild(row); peer is not null; peer = walker.GetNextSibling(peer))
        {
            if (--remaining < 0 || !inRoot(peer)) return null;
            if (!IsWpf(peer, ControlType.Custom, "DataGridCell")) continue;
            if (!peer.Patterns.GridItem.TryGetPattern(out var peerItem) ||
                !Coordinates(peerItem, out var peerRow, out var peerColumn) || peerRow != index) return null;
            if (peerColumn != column) continue;
            if (found || !cell.Equals(peer) || !identity.MatchesCell(NativeUiInvokeCommand.ReadRuntimeId(peer))) return null;
            found = true;
        }
        return found ? new RowCell(grid, gridBounds, cell, cellBounds, identity, index, column, providerPoint, text) : null;

        bool Coordinates(FlaUI.Core.Patterns.IGridItemPattern item, out int itemRow, out int itemColumn)
        {
            itemColumn = itemRow = -1;
            return item.ContainingGrid.TryGetValue(out var container) && container is not null && grid.Equals(container) &&
                gridId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(container)) &&
                item.Row.TryGetValue(out itemRow) && itemRow >= 0 && itemRow < rows &&
                item.Column.TryGetValue(out itemColumn) && itemColumn >= 0 && itemColumn < columns;
        }
    }

    private static bool HasOnlyPassiveTextPatterns(AutomationElement text)
    {
        if (!WpfRowHitPolicy.TryGetPassiveTextPatterns(text.GetSupportedPatterns().Select(pattern => pattern.Id), out var advertisedLegacy) ||
            text.FrameworkAutomationElement is not UIA3FrameworkAutomationElement uia) return false;
        var nativePattern = uia.NativeElement.GetCurrentPattern(UIA_PatternIds.UIA_LegacyIAccessiblePatternId);
        WpfRowHitPolicy.LegacyText? details = advertisedLegacy && nativePattern is IUIAutomationLegacyIAccessiblePattern legacy
            ? new(legacy.CurrentRole, !string.IsNullOrEmpty(legacy.CurrentDefaultAction), legacy.CurrentState) : null;
        return WpfRowHitPolicy.IsPassiveLegacyText(advertisedLegacy, nativePattern is null, details);
    }

    private static bool IsWpf(AutomationElement element, ControlType control, string className) =>
        element.Properties.ControlType.TryGetValue(out var type) && type == control &&
        element.Properties.FrameworkId.TryGetValue(out var framework) && framework == "WPF" &&
        element.Properties.ClassName.TryGetValue(out var actualClass) && actualClass == className;

    private static bool Visible(AutomationElement element) =>
        element.Properties.IsEnabled.TryGetValue(out var enabled) && enabled &&
        element.Properties.IsOffscreen.TryGetValue(out var offscreen) && !offscreen;

    private static NativeOwnedPointer.InvokeCapability ReadInvoke(AutomationElement element, out IUIAutomationInvokePattern? pattern)
    {
        pattern = null;
        return element.FrameworkAutomationElement is UIA3FrameworkAutomationElement uia
            ? NativeOwnedPointer.ReadInvokeCapability(() => uia.NativeElement.GetCurrentPattern(UIA_PatternIds.UIA_InvokePatternId), out pattern)
            : Disallowed;
    }

    private static bool SameId(AutomationElement element, JsonNode? expected) =>
        WpfRowHitPolicy.MatchesRoot(NativeUiInvokeCommand.ReadRuntimeId(element), expected);

    private static JsonObject Failed(string message) => new() { ["status"] = "failed", ["message"] = message };
    private static JsonObject Unknown() => new() { ["status"] = "unknown" };
    private static JsonObject Complete(JsonObject data) => new() { ["status"] = "complete", ["data"] = data };
}
