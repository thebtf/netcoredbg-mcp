using System.Reflection;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal static partial class NativeUiLegacyDiscoveryCommand
{
    private static ToolOutcome ObserveSmokeDrag(int pid, List<AutomationElement> windows, WindowScope scope, JsonObject args)
    {
        var boundary = new NativeRootBoundary(windows, scope.Root);
        try
        {
            return Text(args, "kind") switch
            {
                "cached" => ObserveSmokeDragCache(pid, windows, scope, boundary, args),
                "guarded" => ObserveSmokeDragChild(pid, windows, scope, boundary, args),
                "element" or "viewport" or "row" => ObserveSmokeDragScoped(pid, windows, scope, boundary, args),
                "held_grid_row" => ObserveHeldGridRow(pid, windows, scope, args),
                _ => ToolOutcome.Refused(RefusedUnreadable),
            };
        }
        catch (AmbiguousMatchException)
        {
            return ToolOutcome.Failed("The drag selector is ambiguous in the original window.");
        }
    }

    private static ToolOutcome ObserveHeldGridRow(int pid, List<AutomationElement> windows, WindowScope scope, JsonObject args)
    {
        if (args.Count != 3 || args["request"] is not JsonObject request ||
            !NativeUiGridContract.TryGetWriteKind(request, out var kind) || kind != UiActionKind.GridVisibility ||
            !NativeGestureObservation.TryRead(args["grid"], out _, out _)) return ToolOutcome.Refused(RefusedUnreadable);
        var grid = ResolveOwnedGrid(pid, windows, scope, request, out var current, out var readScope,
            out _, out var refusal, out var error, forMutation: true);
        if (refusal is not null) return ToolOutcome.Refused(refusal);
        if (grid is null) return ToolOutcome.Failed(error!);
        bool Current() => current!() && JsonNode.DeepEquals(args["grid"], SmokeDragElement(grid));
        if (!Current()) return ToolOutcome.Refused(RefusedTargetChanged);
        var scan = GridCommands.ReadHeldDragTarget(grid, readScope!, request);
        if (scan is null || !Current()) return ToolOutcome.Refused(RefusedUnreadable);
        scan["grid"] = args["grid"]!.DeepClone();
        return ToolOutcome.Success(scan, null, null);
    }

    private static ToolOutcome ObserveSmokeDragScoped(int pid, List<AutomationElement> windows, WindowScope scope,
        NativeRootBoundary boundary, JsonObject args)
    {
        var kind = Text(args, "kind");
        if (args.Count != (kind == "row" ? 3 : 2) || args["selector"] is not JsonObject selectorArgs ||
            !TryReadElementArguments(selectorArgs, out var selector, out var rootId, out var xpath, out var fields, out _) ||
            fields is not null || selectorArgs.ContainsKey("max_results") || selector.Count == 0 && xpath is null)
            return ToolOutcome.Refused(RefusedUnreadable);

        if (kind != "row")
        {
            var refusal = ResolveSearchRoot(scope, rootId, pid, windows, out var searchRoot, out var rootError);
            if (refusal is not null) return ToolOutcome.Refused(refusal);
            if (rootError is not null) return ToolOutcome.Failed(rootError);
            var rootRuntimeId = NativeUiInvokeCommand.ReadRuntimeId(searchRoot);
            if (rootRuntimeId is not { Length: > 0 and <= MaximumRuntimeIdLength }) return ToolOutcome.Refused(RefusedUnreadable);
            var element = selector.Count != 0
                ? FirstBoundMatch(searchRoot, AutomationIdOf(selector), NameOf(selector), ControlTypeOf(selector), pid, boundary,
                    DiscoveryWalk.For(windows.Count), requireUnique: true, requireReadable: true)
                : UniquePath(searchRoot, pid, xpath!, boundary);
            if (element is not null && SmokeDragElement(element) is { } first)
            {
                if (!JsonNode.DeepEquals(first, SmokeDragElement(element)) ||
                    !rootRuntimeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(searchRoot)) ||
                    !ScopedDiscoveryXPath.WithinRoot(searchRoot, scope.Root, pid, node => !boundary.IsContentOfRoot(node)) ||
                    !ScopedDiscoveryXPath.WithinRoot(element, searchRoot, pid, node => !boundary.IsContentOfRoot(node)))
                    return ToolOutcome.Refused(RefusedTargetChanged);
                return ToolOutcome.Success(new JsonObject { ["element"] = first }, null, null);
            }
            if (kind != "viewport" || xpath is not null || !AllowsGridViewport(Text(selectorArgs, "control_type")))
                return ToolOutcome.Failed("The exact drag selector was not found or its bounds are unavailable.");
        }

        if (xpath is not null || kind == "row" && (args["columns"] is not JsonArray columns ||
            columns.Any(column => column is not JsonValue value || !value.TryGetValue<string>(out _))))
            return ToolOutcome.Refused(RefusedUnreadable);
        var gridSelector = selectorArgs.DeepClone().AsObject();
        if (string.Equals(Text(gridSelector, "control_type"), "data_grid", StringComparison.OrdinalIgnoreCase))
            gridSelector["control_type"] = "DataGrid";
        var grid = ResolveOwnedGrid(pid, windows, scope, gridSelector, out var current, out var gridScope,
            out _, out var gridRefusal, out var gridError, requireUnique: true);
        if (gridRefusal is not null) return ToolOutcome.Refused(gridRefusal);
        if (grid is null) return ToolOutcome.Failed(gridError!);
        if (!current!() || SmokeDragElement(grid) is not { } gridObservation) return ToolOutcome.Refused(RefusedTargetChanged);
        var data = kind == "row" ? GridCommands.ObserveSmokeDragRows(grid, gridScope!, args) : new JsonObject();
        if (!current() || !JsonNode.DeepEquals(gridObservation, SmokeDragElement(grid))) return ToolOutcome.Refused(RefusedTargetChanged);
        data["element"] = gridObservation;
        return ToolOutcome.Success(data, null, null);

        static bool AllowsGridViewport(string? type) => type?.ToLowerInvariant() is null or "datagrid" or "data_grid" or "table" or "custom" or "list";
    }

    private static ToolOutcome ObserveSmokeDragCache(int pid, List<AutomationElement> windows, WindowScope scope,
        NativeRootBoundary boundary, JsonObject args)
    {
        if (args.Count != 3 || !args.ContainsKey("automation_id") ||
            args["automation_id"] is not null && Text(args, "automation_id") is not { Length: > 0 } ||
            args["bounds"] is not JsonObject { Count: 4 } bounds || !Integer(bounds["left"], out var left) ||
            !Integer(bounds["top"], out var top) || !Integer(bounds["right"], out var right) ||
            !Integer(bounds["bottom"], out var bottom) || right <= left || bottom <= top)
            return ToolOutcome.Refused(RefusedUnreadable);
        var id = Text(args, "automation_id");
        var pending = new Stack<AutomationElement>();
        var walk = DiscoveryWalk.For(windows.Count);
        if (!walk.TryAdmit()) return ToolOutcome.Refused(RefusedUnreadable);
        PushBoundChildren(scope.Root, pending, pid, boundary, walk);
        AutomationElement? found = null;
        while (pending.TryPop(out var item))
        {
            if ((id is null || MatchesActionSelector(item, id, null, null)) &&
                item.Properties.BoundingRectangle.TryGetValue(out var box) &&
                (box.Left, box.Top, box.Right, box.Bottom) == (left, top, right, bottom))
            {
                if (found is not null) throw new AmbiguousMatchException();
                found = item;
            }
            PushBoundChildren(item, pending, pid, boundary, walk);
        }
        if (found is null || SmokeDragElement(found) is not { } observation)
            return ToolOutcome.Failed("Cached element bounds do not establish one usable target in the original window.");
        if (!ScopedDiscoveryXPath.WithinRoot(found, scope.Root, pid, node => !boundary.IsContentOfRoot(node)) ||
            id is not null && !MatchesActionSelector(found, id, null, null) ||
            !JsonNode.DeepEquals(observation, SmokeDragElement(found)) ||
            bounds.Any(edge => !JsonNode.DeepEquals(edge.Value, observation[edge.Key])))
            return ToolOutcome.Refused(RefusedTargetChanged);
        return ToolOutcome.Success(new JsonObject { ["element"] = observation }, null, null);
    }

    private static AutomationElement? UniquePath(AutomationElement root, int pid, string xpath, NativeRootBoundary boundary)
    {
        var matches = ScopedDiscoveryXPath.Select(root, pid, xpath, node => !boundary.IsContentOfRoot(node));
        if (matches.Count > 1) throw new AmbiguousMatchException();
        return matches.Count == 1 ? matches[0] : null;
    }

    private static ToolOutcome ObserveSmokeDragChild(int pid, List<AutomationElement> windows, WindowScope scope,
        NativeRootBoundary boundary, JsonObject args)
    {
        if (args.Count != 4 || !GuardSelector(args["parent"], out var parentSelector) ||
            !GuardSelector(args["predicate"], out var predicate) ||
            !Integer(args["maximum_nodes"], out var maximumNodes) || maximumNodes is < 1 or > MaximumNodes)
            return ToolOutcome.Refused(RefusedUnreadable);

        var id = AutomationIdOf(parentSelector);
        var name = NameOf(parentSelector);
        var type = ControlTypeOf(parentSelector);
        AutomationElement? parent;
        AutomationElement? child;
        try
        {
            parent = FirstBoundMatch(scope.Root, id, name, type, pid, boundary, DiscoveryWalk.For(windows.Count),
                requireUnique: true, requireReadable: true);
            if (MatchesActionSelector(scope.Root, id, name, type))
            {
                if (parent is not null) return ToolOutcome.Failed("PARENT_NOT_UNIQUE");
                parent = scope.Root;
            }
        }
        catch (AmbiguousMatchException) { return ToolOutcome.Failed("PARENT_NOT_UNIQUE"); }
        catch (InvalidOperationException) { return ToolOutcome.Failed("IDENTITY_UNAVAILABLE"); }
        if (parent is null) return ToolOutcome.Failed("PARENT_NOT_UNIQUE");
        var parentId = NativeUiInvokeCommand.ReadRuntimeId(parent);
        if (parentId is not { Length: > 0 and <= MaximumRuntimeIdLength }) return ToolOutcome.Failed("IDENTITY_UNAVAILABLE");
        var childId = AutomationIdOf(predicate);
        var childName = NameOf(predicate);
        var childType = ControlTypeOf(predicate);
        try
        {
            // The shared walk charges its root. The guarded child contract counts descendants only.
            child = FirstBoundMatch(parent, childId, childName, childType, pid, boundary, DiscoveryWalk.For(windows.Count, maximumNodes + 1),
                requireUnique: true, requireReadable: true);
        }
        catch (AmbiguousMatchException) { return ToolOutcome.Failed("CHILD_AMBIGUOUS"); }
        catch (InvalidOperationException) { return ToolOutcome.Failed("IDENTITY_UNAVAILABLE"); }
        if (child is null) return ToolOutcome.Failed("CHILD_NOT_FOUND");

        var handles = windows.Select(ElementCommands.SafeHandle).ToHashSet();
        var before = ElementCommands.ObserveGuardedChildAtOwnedWindow(child, handles, pid, scope.Hwnd, out var refusal);
        if (before is null) return ToolOutcome.Failed(refusal ?? "IDENTITY_UNAVAILABLE");
        var element = SmokeDragElement(child);
        var after = ElementCommands.ObserveGuardedChildAtOwnedWindow(child, handles, pid, scope.Hwnd, out refusal);
        if (after is null) return ToolOutcome.Failed(refusal ?? "IDENTITY_UNAVAILABLE");
        if (element is null || !JsonNode.DeepEquals(element, SmokeDragElement(child)) ||
            !JsonNode.DeepEquals(before, after) || !parentId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(parent)) ||
            !MatchesActionSelector(parent, id, name, type) || !MatchesActionSelector(child, childId, childName, childType) ||
            !ScopedDiscoveryXPath.WithinRoot(parent, scope.Root, pid, node => !boundary.IsContentOfRoot(node)) ||
            !ScopedDiscoveryXPath.WithinRoot(child, parent, pid, node => !boundary.IsContentOfRoot(node)))
            return ToolOutcome.Failed("IDENTITY_DRIFT");
        var rectangle = (JsonObject)after["target"]!["rectangle"]!;
        foreach (var edge in new[] { "left", "top", "right", "bottom" })
            if (!JsonNode.DeepEquals(rectangle[edge], element[edge])) return ToolOutcome.Failed("IDENTITY_DRIFT");
        return ToolOutcome.Success(new JsonObject { ["element"] = element, ["admission"] = after }, null, null);
    }

    private static bool GuardSelector(JsonNode? input, out JsonObject selector)
    {
        selector = new JsonObject();
        return input is JsonObject args && Whitelist(args, "automation_id", "name", "control_type") &&
            TryReadElementArguments(args, out selector, out _, out _, out _, out _) && selector.Count > 0;
    }

    internal static JsonObject? SmokeDragElement(AutomationElement element, int[]? expected = null)
    {
        var id = NativeUiInvokeCommand.ReadRuntimeId(element);
        if (id is not { Length: > 0 and <= MaximumRuntimeIdLength } || expected is not null && !id.AsSpan().SequenceEqual(expected) ||
            !element.Properties.IsEnabled.TryGetValue(out var enabled) || !enabled ||
            !element.Properties.IsOffscreen.TryGetValue(out var offscreen) || offscreen ||
            !element.Properties.BoundingRectangle.TryGetValue(out var bounds) || bounds.Width <= 0 || bounds.Height <= 0)
            return null;
        return new JsonObject
        {
            ["runtimeId"] = RuntimeId(id), ["left"] = bounds.Left, ["top"] = bounds.Top,
            ["right"] = bounds.Right, ["bottom"] = bounds.Bottom,
        };
    }
}

public static partial class GridCommands
{
    internal static JsonObject ObserveSmokeDragRows(AutomationElement grid, GridReadScope scope, JsonObject request)
    {
        scope.Admit(grid);
        if (!grid.Patterns.Grid.TryGetPattern(out var gridPattern)) return Unsupported("GridPattern");
        var snapshot = ReadOwnedVisibilityView(grid, scope, gridPattern.RowCount.Value, ReadColumns(request));
        if (ViewportBounds(snapshot.Bounds) is not { } viewport)
            return new JsonObject { ["status"] = "BLOCKED", ["reason"] = "current grid viewport bounds are unavailable" };
        var rows = new JsonArray();
        foreach (var row in VisibleViewportRows(snapshot, viewport))
        {
            var element = NativeUiLegacyDiscoveryCommand.SmokeDragElement(row.Element, row.ObservedId);
            if (element is not null && row.Row["bounds"] is JsonObject bounds && ViewportBounds(bounds) is { } before &&
                (before.Left != (int)element["left"]! || before.Top != (int)element["top"]! ||
                 before.Right != (int)element["right"]! || before.Bottom != (int)element["bottom"]!)) element = null;
            row.Row["element"] = element;
            rows.Add(row.Row);
        }
        return new JsonObject { ["status"] = "PASS", ["visible_rows"] = rows };
    }
}
