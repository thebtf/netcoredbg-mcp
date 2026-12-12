using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal static partial class NativeUiLegacyDiscoveryCommand
{
    private static ToolOutcome ObserveGrid(int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        var smokeViewport = (bool?)arguments["smoke_viewport"] == true;
        var grid = ResolveOwnedGrid(pid, windows, scope, arguments, out var current, out var readScope,
            out _, out var refusal, out var error, requireUnique: smokeViewport);
        if (refusal is not null) return ToolOutcome.Refused(refusal);
        if (grid is null) return ToolOutcome.Failed(error!);
        if (!current!()) return ToolOutcome.Refused(RefusedTargetChanged);
        var gridIdentity = smokeViewport ? NativeUiInvokeCommand.ReadRuntimeId(grid) : null;
        if (smokeViewport && gridIdentity is not { Length: > 0 and <= 64 }) return ToolOutcome.Refused(RefusedUnreadable);
        var action = NativeUiGridContract.Text(arguments, "action")!;
        var data = action switch
        {
            "viewport" => GridCommands.ReadOwnedViewport(grid, readScope!, arguments),
            "visible_rows" or "snapshot" or "get_state" or "selected_rows" =>
                GridCommands.ReadAttachedSnapshot(
                    () => GridCommands.ReadOwnedGrid(grid, readScope!.Fresh(), action, arguments), current!),
            _ => GridCommands.ReadOwnedGrid(grid, readScope!, action, arguments),
        };
        if (data is null) return ToolOutcome.Refused(current() ? RefusedUnreadable : RefusedTargetChanged);
        if (gridIdentity is not null) data["gridRuntimeId"] = System.Text.Json.JsonSerializer.SerializeToNode(gridIdentity);
        return current() ? ToolOutcome.Success(data, null, null) : ToolOutcome.Refused(RefusedTargetChanged);
    }

    internal static AutomationElement? ResolveOwnedGrid(int pid, List<AutomationElement> windows, WindowScope scope,
        JsonObject arguments, out Func<bool>? current, out GridCommands.GridReadScope? readScope,
        out int[]? searchRootId, out string? refusal, out string? error, bool forMutation = false, bool requireUnique = false)
    {
        current = null;
        readScope = null;
        searchRootId = null;
        var rootId = GridSelectorText(arguments, "root_id");
        refusal = ResolveSearchRoot(scope, rootId, pid, windows, out var root, out error,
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
        AutomationElement? grid;
        try
        {
            grid = FirstBoundMatch(root, automationId, name, controlType, pid, boundary, DiscoveryWalk.For(windows.Count),
                requireUnique: forMutation || requireUnique, requireReadable: forMutation || requireUnique);
        }
        catch (System.Reflection.AmbiguousMatchException)
        {
            refusal = NativeUiActionContract.RefusedAmbiguous;
            return null;
        }
        if (grid is null)
        {
            error = GridTargetNotFound;
            return null;
        }
        readScope = new GridCommands.GridReadScope(pid, boundary, windows.Count, boundActionEvidence: forMutation);
        var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(grid);
        var originalScope = NativeUiInvokeCommand.ReadRuntimeId(root);
        searchRootId = originalScope;
        bool OtherRoot(AutomationElement element) => !boundary.IsContentOfRoot(element);
        var windowIsSearchRoot = ReferenceEquals(root, scope.Root);
        current = () => NativeUiInvokeCommand.ReadRuntimeId(root).AsSpan().SequenceEqual(originalScope) &&
            (!forMutation || rootId is null || (windowIsSearchRoot ? MatchesSelectedRootIdentity(root, rootId) :
                root.Properties.AutomationId.TryGetValue(out var liveRootId) && liveRootId == rootId)) &&
            ScopedDiscoveryXPath.WithinRoot(root, scope.Root, pid, OtherRoot) &&
            ScopedDiscoveryXPath.WithinRoot(grid, root, pid, OtherRoot) &&
            NativeUiInvokeCommand.ReadRuntimeId(grid).AsSpan().SequenceEqual(runtimeId) &&
            MatchesBoundSelector(grid, automationId, name, controlType);
        return grid;
    }

    private static string? GridSelectorText(JsonObject arguments, string key) =>
        NativeUiGridContract.Text(arguments, key) is { } text && !string.IsNullOrWhiteSpace(text) ? text : null;
}
