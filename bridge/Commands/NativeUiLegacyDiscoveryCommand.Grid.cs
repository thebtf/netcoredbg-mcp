using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal static partial class NativeUiLegacyDiscoveryCommand
{
    private static ToolOutcome ObserveGrid(int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        var grid = ResolveOwnedGrid(pid, windows, scope, arguments, out var current, out var readScope,
            out var refusal, out var error);
        if (refusal is not null) return ToolOutcome.Refused(refusal);
        if (grid is null) return ToolOutcome.Failed(error!);
        if (!current!()) return ToolOutcome.Refused(RefusedTargetChanged);
        var action = NativeUiGridContract.Text(arguments, "action")!;
        var data = action == "viewport"
            ? GridCommands.ReadOwnedViewport(grid, readScope!, arguments)
            : GridCommands.ReadOwnedGrid(grid, readScope!, action, arguments);
        return current() ? ToolOutcome.Success(data, null, null) : ToolOutcome.Refused(RefusedTargetChanged);
    }

    internal static AutomationElement? ResolveOwnedGrid(int pid, List<AutomationElement> windows, WindowScope scope,
        JsonObject arguments, out Func<bool>? current, out GridCommands.GridReadScope? readScope,
        out string? refusal, out string? error)
    {
        current = null;
        readScope = null;
        refusal = ResolveSearchRoot(scope, GridSelectorText(arguments, "root_id"), pid, windows, out var root, out error,
            releasedFocusError: true);
        if (refusal is not null || error is not null) return null;
        var type = NativeUiGridContract.Text(arguments, "control_type") ?? "DataGrid";
        if (!Enum.TryParse<ControlType>(type, ignoreCase: true, out var controlType))
        {
            error = $"FlaUI bridge error: Internal error: Unknown DataGrid controlType: {type}";
            return null;
        }

        var automationId = GridSelectorText(arguments, "automation_id");
        var name = GridSelectorText(arguments, "name");
        var boundary = new NativeRootBoundary(windows, scope.Root);
        var grid = FirstBoundMatch(root, automationId, name, controlType, pid, boundary, DiscoveryWalk.For(windows.Count));
        if (grid is null)
        {
            error = GridTargetNotFound;
            return null;
        }
        readScope = new GridCommands.GridReadScope(pid, boundary, windows.Count);
        var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(grid);
        bool OtherRoot(AutomationElement element) => !boundary.IsContentOfRoot(element);
        current = () => ScopedDiscoveryXPath.WithinRoot(root, scope.Root, pid, OtherRoot) &&
            ScopedDiscoveryXPath.WithinRoot(grid, root, pid, OtherRoot) &&
            NativeUiInvokeCommand.ReadRuntimeId(grid).AsSpan().SequenceEqual(runtimeId) &&
            MatchesBoundSelector(grid, automationId, name, controlType);
        return grid;
    }

    private static string? GridSelectorText(JsonObject arguments, string key) =>
        NativeUiGridContract.Text(arguments, key) is { } text && !string.IsNullOrWhiteSpace(text) ? text : null;
}
