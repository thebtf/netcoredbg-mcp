using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using static FlaUIBridge.Commands.NativeUiGridContract;
using static FlaUIBridge.Commands.OwnedPointerInput;

namespace FlaUIBridge.Commands;

internal sealed partial class NativeUiActionCommand
{
    private sealed record GridGesture(AutomationElement Grid, ActivationWindowPair Windows, GridCommands.OwnedRowBinding? InitialRow)
    {
        internal GridCommands.GestureTarget? Target { get; set; }
        internal GridCommands.GestureClip? InitialClip { get; set; }
        internal JsonObject? Visibility { get; set; }
        internal bool RevealAttempted { get; set; }
    }

    private GridGesture? _gridGesture;

    private JsonObject PrepareGridGesture(JsonObject expected, AutomationElement grid, GridCommands.GridReadScope scope)
    {
        var anchor = new IntPtr(long.Parse(ReadString(expected, "anchorHwnd")!, CultureInfo.InvariantCulture));
        var anchorId = NativeUiActionContract.ReadPreparedRuntimeId(expected["anchorRuntimeId"]);
        var pair = ActivationWindowPair.Capture(anchor, _hwnd, h =>
        {
            var id = h == anchor ? anchorId : _rootRuntimeId;
            var original = _automation.FromHandle(h);
            bool Holds(AutomationElement root) => NativeUiInvokeCommand.IsRootBound(root, _process.Id, h) &&
                id.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(root));
            return Holds(original) ? () =>
            {
                var live = _automation.FromHandle(h);
                return NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, h) && original.Equals(live) && Holds(live);
            } : null;
        });
        if (pair is null || (anchor == _hwnd && !anchorId.AsSpan().SequenceEqual(_rootRuntimeId)))
            return Refused(NativeUiActionContract.RefusedTargetChanged);
        var args = _request.GridRequest!;
        var dpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (dpi == 0) return GestureSkipped("physical screen coordinates are unavailable");
        try
        {
            var blocked = GridCommands.ResolveGestureRow(grid, scope, args, out var row);
            _gridGesture = new(grid, pair, row);
            if (!TryLiveGrid(out _)) return GestureSkipped("the original grid scope changed");
            var reveal = args["ensure_visible"]?.GetValue<bool>() == true;
            if (blocked is not null)
            {
                if (!reveal || !GridCommands.CanRevealGesture(blocked)) return GestureBlocked(blocked);
                return PrepareReveal(args);
            }
            return PreparePointer(grid, row!, reveal);
        }
        finally { _ = SetThreadDpiAwarenessContext(dpi); }
    }

    internal JsonObject RevealGridGesture(Func<bool> connected)
    {
        if (_gridGesture is not { RevealAttempted: false, Target: null } prepared || !connected())
            return GestureSkipped("the reveal permit is no longer current");
        prepared.RevealAttempted = true;
        var dispatched = false;
        var dpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (dpi == 0) return GestureSkipped("physical screen coordinates are unavailable");
        try
        {
            if (!TryResolveLiveGrid(out var grid, out var scope, out var selected))
                return GestureSkipped("the original grid scope changed before reveal");
            // Reveal checks the pinned ancestry at each effect. Pointer preparation resolves the unique selector again.
            bool Current()
            {
                if (!connected()) return false;
                _process.Refresh();
                return !_process.HasExited && prepared.Windows.Matches(NativeApplicationWindow.Resolve(_process)) && selected!();
            }
            GridCommands.GridReadScope NewRead() => scope!.Fresh();
            var result = GridCommands.RevealGestureRow(grid!, NewRead, Current, connected, _request.GridRequest!,
                prepared.InitialRow, prepared.InitialClip, _hwnd, _process.Id, out dispatched, out var visible);
            prepared.Visibility = result;
            if (dispatched && (result is null || result["viewport_effect_unconfirmed"]?.GetValue<bool>() == true))
                return GestureUnconfirmed(viewport: true);
            if (result is null || visible is not { } confirmed || NativeUiActionContract.ReadStatus(result) != "PASS")
                return GestureSkipped("the requested row could not be revealed");
            if (!Current() || GridCommands.ResolveGestureRow(grid!, NewRead(), _request.GridRequest!, out var row) is not null ||
                row is null || !GridCommands.MatchesRevealedGestureRow(row, confirmed) ||
                prepared.InitialClip is { } clip && !clip.Interior.Row.Match.Element.Equals(row.Match.Element) || !Current())
                return GestureSkipped("the revealed row changed before pointer preparation");
            return PreparePointer(grid!, row, readVisible: false);
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return dispatched && prepared.Visibility is null ? GestureUnconfirmed(viewport: true) :
                GestureSkipped("the revealed row could not be bound");
        }
        finally { _ = SetThreadDpiAwarenessContext(dpi); }

    }

    internal JsonObject CommitGridGesture(Func<bool> connected)
    {
        if (Interlocked.Exchange(ref _commitStarted, 1) != 0 || _gridGesture?.Target is not { } target)
            return GestureSkipped("the pointer permit is no longer current");
        var effects = new Effects();
        var dpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (dpi == 0) return GestureSkipped("physical screen coordinates are unavailable");
        try
        {
            var args = _request.GridRequest!;
            var payload = GridCommands.ProjectGesture(target, Text(args, "action")!, args);
            AttachVisibility(payload);
            var gesture = _kind switch
            {
                UiActionKind.GridRightClick => Gesture.Right,
                UiActionKind.GridDoubleClick => Gesture.Double,
                _ => Gesture.Left,
            };
            var response = Apply(gesture, _hwnd, _process.Id, target.Screen, target.Receiver,
                StillReceives, () => TryLiveGrid(out _), connected, () => payload, effects: effects);
            switch (NativeUiActionContract.ReadStatus(response))
            {
                case "complete":
                    response.Remove("data");
                    return Succeeded(payload);
                case "unknown":
                    var unknown = PointerOutcome(GestureUnconfirmed(viewport: false));
                    if (response["releaseAccepted"] is { } released)
                        unknown["result"]!["release_accepted"] = released.DeepClone();
                    return unknown;
                default:
                    return PointerOutcome(GestureSkipped(NativeUiActionContract.ReadMessage(response) ?? "the pointer target was not admitted"));
            }

            bool StillReceives()
            {
                if (!TryLiveGrid(out var stillScope) ||
                    GridCommands.ResolveGestureRow(_gridGesture!.Grid, stillScope!, args, out var row) is not null || row is null) return false;
                if (GridCommands.InspectGestureTarget(_gridGesture.Grid, NewScope(), row, args, _hwnd, _process.Id,
                        expected: target).Target is null) return false;
                // Ancestry, cell, bounds and hit reads above are UIA work; the anchor can close
                // or be replaced while they run. Recheck the original pair, with its sticky
                // failure, after the last provider read and before the native admission checks.
                _process.Refresh();
                return _gridGesture.Windows.Matches(_process.HasExited ? IntPtr.Zero : NativeApplicationWindow.Resolve(_process));
            }
        }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return PointerOutcome(effects.ButtonsSubmitted ? GestureUnconfirmed(viewport: false) :
                GestureSkipped("the row gesture could not be prepared for button dispatch"));
        }
        finally { _ = SetThreadDpiAwarenessContext(dpi); }

        JsonObject PointerOutcome(JsonObject reply)
        {
            var report = (JsonObject)reply["result"]!;
            if (effects.ForegroundRequested) report["foreground_activation_requested"] = true;
            if (effects.ForegroundChanged) report["foreground_changed"] = true;
            if (effects.CursorMoved is true) report["cursor_moved"] = true;
            if (effects.CursorMoved is null) report["cursor_effect_unconfirmed"] = true;
            return reply;
        }
    }

    private JsonObject PreparePointer(AutomationElement grid, GridCommands.OwnedRowBinding row, bool readVisible)
    {
        var prepared = _gridGesture!;
        var args = _request.GridRequest!;
        if (readVisible)
        {
            var visibility = GridCommands.ConfirmVisibleGestureRow(grid, NewScope, () => TryLiveGrid(out _), args, row, out var observed);
            prepared.Visibility = visibility;
            if (observed is not { } confirmed || !GridCommands.MatchesRevealedGestureRow(row, confirmed))
                return GestureSkipped("the visible row could not be confirmed without scrolling");
            // The visibility read is authoritative: a row's realized ordinal can move without
            // the requested row or cell changing, so the permit and its witness use the
            // binding that read confirmed rather than the pre-inspection one.
            row = confirmed;
        }
        if (!TryLiveGrid(out var scope)) return GestureSkipped("the original grid scope changed");
        var inspected = GridCommands.InspectGestureTarget(grid, scope!, row, args, _hwnd, _process.Id,
            inspectClip: readVisible, requiredCell: prepared.InitialClip?.Interior.Cell);
        if (inspected.Clip is { } clip)
        {
            prepared.InitialClip = clip;
            prepared.Visibility = null;
            return PrepareReveal(args);
        }
        if (inspected.Target is not { } target)
            return GestureSkipped("the requested row or column has no admitted physical receiver");
        prepared.Target = target;
        var witness = GestureScope();
        witness["rowRuntimeId"] = JsonSerializer.SerializeToNode(row.Id);
        if (row.LogicalIndex >= 0) witness["logicalIndex"] = row.LogicalIndex;
        witness["visibleOrdinal"] = row.Match.Row["index"]!.DeepClone();
        witness["rowIdentityDigest"] = GestureIdentityDigest(row.Match.Row);
        witness["column"] = target.Cell is { } cell ? new JsonObject
        {
            ["requested"] = args["column"]?.DeepClone(), ["actual"] = cell.Name,
            ["gridColumn"] = cell.Index, ["cellRuntimeId"] = JsonSerializer.SerializeToNode(cell.Id),
        } : null;
        witness["point"] = new JsonObject { ["x"] = target.Screen.X, ["y"] = target.Screen.Y };
        witness["targetBounds"] = WireBounds(target.Bounds);
        witness["windowBounds"] = WireBounds(target.Receiver.Bounds);
        witness["dpi"] = target.Dpi;
        witness["hitRuntimeId"] = JsonSerializer.SerializeToNode(target.HitId);
        witness["receiverHwnd"] = target.Receiver.Hwnd.ToInt64();
        var ready = new JsonObject { ["status"] = "ready", [RowWitness] = witness };
        AttachVisibility(ready);
        return ready;
    }

    private JsonObject PrepareReveal(JsonObject args)
    {
        var permit = GestureScope();
        permit["lookupDigest"] = Digest(args);
        return new JsonObject { ["status"] = RevealReady, [RevealWitness] = permit };
    }

    private GridCommands.GridReadScope NewScope() => TryLiveGrid(out var scope) ? scope! :
        throw new InvalidOperationException("The original grid scope is no longer current.");

    private bool TryLiveGrid(out GridCommands.GridReadScope? scope) =>
        TryResolveLiveGrid(out _, out scope, out var selected) && selected!();

    private bool TryResolveLiveGrid(out AutomationElement? grid, out GridCommands.GridReadScope? scope, out Func<bool>? selected)
    {
        grid = null;
        scope = null;
        selected = null;
        var state = _gridGesture!;
        var pid = _process.Id;
        var windows = ElementCommands.GetProcessTopLevelWindows(_automation, pid);
        var root = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == _hwnd);
        _process.Refresh();
        if (_process.HasExited || root is null || !state.Windows.Matches(NativeApplicationWindow.Resolve(_process)) ||
            !NativeUiInvokeCommand.IsRootBound(root, pid, _hwnd) ||
            !_rootRuntimeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(root))) return false;
        grid = ResolveGridForMutation(root, _hwnd, _rootRuntimeId, pid, windows, _request.GridRequest!,
            out selected, out scope, out var search, out _);
        return grid is not null && state.Grid.Equals(grid) && _gridMutation!.SearchRootId.AsSpan().SequenceEqual(search) &&
            _elementRuntimeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(grid));
    }

    private JsonObject GestureScope() => new()
    {
        ["gesture"] = Text(_request.GridRequest!, "action"), ["selectedHwnd"] = _hwnd.ToInt64(),
        ["rootRuntimeId"] = JsonSerializer.SerializeToNode(_rootRuntimeId),
        ["searchRootRuntimeId"] = JsonSerializer.SerializeToNode(_gridMutation!.SearchRootId),
        ["gridRuntimeId"] = JsonSerializer.SerializeToNode(_elementRuntimeId),
    };

    private static JsonObject WireBounds(Rect bounds) => new()
    {
        ["left"] = bounds.Left, ["top"] = bounds.Top, ["right"] = bounds.Right, ["bottom"] = bounds.Bottom,
    };

    private void AttachVisibility(JsonObject payload)
    {
        if (_gridGesture?.Visibility is { } visibility) payload["ensure_visible_result"] = visibility.DeepClone();
    }

    private JsonObject GestureBlocked(JsonObject payload)
    {
        payload["action_skipped"] = true;
        payload["viewport_effect_unconfirmed"] = false;
        AttachVisibility(payload);
        return new JsonObject { ["status"] = "blocked", ["result"] = payload };
    }

    private JsonObject GestureSkipped(string reason) => GestureBlocked(new JsonObject { ["status"] = "BLOCKED", ["reason"] = reason });

    private JsonObject GestureUnconfirmed(bool viewport)
    {
        var report = new JsonObject
        {
            ["status"] = "FAIL", ["action_skipped"] = viewport,
            ["viewport_effect_unconfirmed"] = viewport, ["pointer_effect_unconfirmed"] = !viewport,
        };
        AttachVisibility(report);
        return new JsonObject { ["status"] = "unknown", ["result"] = report };
    }
}
