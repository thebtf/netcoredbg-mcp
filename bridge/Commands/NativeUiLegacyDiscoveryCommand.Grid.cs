using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal static partial class NativeUiLegacyDiscoveryCommand
{
    private static ToolOutcome ObserveGrid(int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        var rootId = GridSelectorText(arguments, "root_id");
        var failure = ResolveSearchRoot(scope, rootId, pid, windows, out var root, out var error, releasedFocusError: true);
        if (failure is not null) return ToolOutcome.Refused(failure);
        if (error is not null) return ToolOutcome.Failed(error);

        var type = NativeUiGridContract.Text(arguments, "control_type") ?? "DataGrid";
        if (!Enum.TryParse<ControlType>(type, ignoreCase: true, out var controlType))
            return ToolOutcome.Failed($"FlaUI bridge error: Internal error: Unknown DataGrid controlType: {type}");

        var automationId = GridSelectorText(arguments, "automation_id");
        var name = GridSelectorText(arguments, "name");
        var boundary = new NativeRootBoundary(windows, scope.Root);
        var grid = FirstBoundMatch(root, automationId, name, controlType, pid, boundary, DiscoveryWalk.For(windows.Count));
        if (grid is null) return ToolOutcome.Failed(GridTargetNotFound);

        var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(grid);
        bool OtherRoot(AutomationElement element) => !boundary.IsContentOfRoot(element);
        bool Current() => ScopedDiscoveryXPath.WithinRoot(root, scope.Root, pid, OtherRoot) &&
            ScopedDiscoveryXPath.WithinRoot(grid, root, pid, OtherRoot) &&
            NativeUiInvokeCommand.ReadRuntimeId(grid).AsSpan().SequenceEqual(runtimeId) &&
            MatchesBoundSelector(grid, automationId, name, controlType);
        if (!Current()) return ToolOutcome.Refused(RefusedTargetChanged);

        var readScope = new GridCommands.GridReadScope(pid, boundary, windows.Count);
        var action = NativeUiGridContract.Text(arguments, "action")!;
        var data = action == "viewport"
            ? GridCommands.ReadOwnedViewport(grid, readScope, arguments)
            : GridCommands.ReadOwnedGrid(grid, readScope, action, arguments);
        return Current() ? ToolOutcome.Success(data, null, null) : ToolOutcome.Refused(RefusedTargetChanged);
    }

    private static string? GridSelectorText(JsonObject arguments, string key) =>
        NativeUiGridContract.Text(arguments, key) is { } text && !string.IsNullOrWhiteSpace(text) ? text : null;
}
