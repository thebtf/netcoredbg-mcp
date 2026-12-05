using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

internal sealed partial class NativeUiActionCommand
{
    private static AutomationElement? ResolveRangeGrid(AutomationElement root, IntPtr hwnd, int[] rootId,
        int pid, List<AutomationElement> windows, JsonObject args, out Func<bool>? current,
        out GridCommands.GridReadScope? scope, out JsonObject? denial)
    {
        var window = new NativeUiLegacyDiscoveryCommand.WindowScope(root, hwnd.ToInt64(),
            hwnd.ToInt64().ToString(CultureInfo.InvariantCulture), rootId);
        var grid = NativeUiLegacyDiscoveryCommand.ResolveOwnedGrid(pid, windows, window, args,
            out current, out scope, out var refusal, out var error);
        denial = refusal is not null ? Refused(NativeUiActionContract.RefusedTargetChanged) :
            error is not null ? Failed(error) : null;
        return grid;
    }

    private JsonObject SelectGridRange(GridCommands.OwnedRange range, AutomationElement root, List<AutomationElement> windows)
    {
        var args = _request.GridRange!;
        var pid = _process.Id;
        var grid = ResolveRangeGrid(root, _hwnd, _rootRuntimeId, pid, windows, args, out var selected, out _, out _);
        if (grid is null || !NativeUiInvokeCommand.ReadRuntimeId(grid).AsSpan().SequenceEqual(_elementRuntimeId))
            return Refused(NativeUiActionContract.RefusedTargetChanged);
        var boundary = new NativeRootBoundary(windows, root);
        bool Current() => NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd) &&
            NativeUiInvokeCommand.ReadRuntimeId(root).AsSpan().SequenceEqual(_rootRuntimeId) && selected!();
        var result = GridCommands.ApplyOwnedRange(grid,
            () => new GridCommands.GridReadScope(pid, boundary, windows.Count), range, Current, args);
        return result is null ? Unknown() : Succeeded(result);
    }
}
