using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

internal sealed partial class NativeUiActionCommand
{
    private sealed record GridMutation(int[] GridId, int[] SearchRootId, GridCommands.OwnedRange? Range, GridCommands.OwnedSingle? Row);

    private static JsonObject? PrepareGridMutation(UiActionKind kind, JsonObject args, AutomationElement root,
        IntPtr hwnd, int[] rootId, int pid, List<AutomationElement> windows, out GridMutation? mutation, out Func<bool>? current)
    {
        mutation = null;
        var grid = ResolveGridForMutation(root, hwnd, rootId, pid, windows, args, out current, out var scope, out var searchRootId, out var denial);
        if (grid is null) return denial!;
        if (!current!()) return Refused(NativeUiActionContract.RefusedTargetChanged);
        GridCommands.OwnedRange? range = null;
        GridCommands.OwnedSingle? row = null;
        var blocked = kind switch
        {
            UiActionKind.GridRange => GridCommands.PrepareOwnedRange(grid, scope!, args["start_index"]!.GetValue<int>(),
                args["end_index"]!.GetValue<int>(), out range),
            UiActionKind.GridSingle => GridCommands.PrepareOwnedSingle(grid, scope!, args, out row),
            UiActionKind.GridSelectSet => GridCommands.PrepareOwnedSet(grid, scope!, args, out range),
            _ => null,
        };
        if (blocked is not null) return new JsonObject { ["status"] = "blocked", ["result"] = blocked };
        mutation = new GridMutation(NativeUiInvokeCommand.ReadRuntimeId(grid), searchRootId!, range, row);
        return null;
    }

    private static AutomationElement? ResolveGridForMutation(AutomationElement root, IntPtr hwnd, int[] rootId,
        int pid, List<AutomationElement> windows, JsonObject args, out Func<bool>? current,
        out GridCommands.GridReadScope? scope, out int[]? searchRootId, out JsonObject? denial)
    {
        var window = new NativeUiLegacyDiscoveryCommand.WindowScope(root, hwnd.ToInt64(),
            hwnd.ToInt64().ToString(CultureInfo.InvariantCulture), rootId);
        var grid = NativeUiLegacyDiscoveryCommand.ResolveOwnedGrid(pid, windows, window, args,
            out current, out scope, out searchRootId, out var refusal, out var error, forMutation: true);
        denial = refusal == NativeUiActionContract.RefusedAmbiguous ? Refused(refusal) :
            refusal is not null ? Refused(NativeUiActionContract.RefusedTargetChanged) :
            error is not null ? Failed(error) : null;
        return grid;
    }

    private JsonObject ApplyGridMutation(GridMutation mutation, AutomationElement root, List<AutomationElement> windows)
    {
        var args = _request.GridRequest!;
        var pid = _process.Id;
        var grid = ResolveGridForMutation(root, _hwnd, _rootRuntimeId, pid, windows, args, out var selected, out _, out var searchRootId, out _);
        if (grid is null || !searchRootId!.AsSpan().SequenceEqual(mutation.SearchRootId) ||
            !NativeUiInvokeCommand.ReadRuntimeId(grid).AsSpan().SequenceEqual(_elementRuntimeId))
            return Refused(NativeUiActionContract.RefusedTargetChanged);
        var boundary = new NativeRootBoundary(windows, root);
        bool Current() => NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd) &&
            NativeUiInvokeCommand.ReadRuntimeId(root).AsSpan().SequenceEqual(_rootRuntimeId) && selected!();
        GridCommands.GridReadScope NewScope() => new(pid, boundary, windows.Count, boundActionEvidence: true);
        if (!Current()) return Refused(NativeUiActionContract.RefusedTargetChanged);
        var result = _kind switch
        {
            UiActionKind.GridRange or UiActionKind.GridSelectSet => GridCommands.ApplyOwnedRange(grid, NewScope, mutation.Range!, Current, args),
            UiActionKind.GridSingle => GridCommands.ApplyOwnedSingle(grid, NewScope, mutation.Row!, Current, args),
            _ => GridCommands.EnsureOwnedVisible(grid, NewScope, Current, args),
        };
        return result is null ? Unknown() : Succeeded(result);
    }
}
