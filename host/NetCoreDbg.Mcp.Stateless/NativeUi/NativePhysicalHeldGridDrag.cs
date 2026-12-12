using System.Collections.Immutable;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativePhysicalClick
{
    internal const string HeldGridObserve = "observe_held_grid";

    private sealed record HeldGridGesture(ShapedDragEndpoint From, ShapedDragElement Grid, JsonObject Observation,
        bool Down, bool ScanBothWays, int MaxScrolls, int HoldMs, int FinalHoldMs, int RemainingMs)
    {
        internal int MinimumMs => GridDragGeometry.PointerDownSettleMs + GridDragGeometry.ThresholdMoveSettleMs + FinalHoldMs;
        internal PhysicalClick Threshold => ToPhysical(GridDragGeometry.Threshold(new(From.Point.X, From.Point.Y),
            From.Element!.Bounds.Top, From.Element.Bounds.Bottom));
        internal PhysicalClick Neutral => ToPhysical(GridDragGeometry.Neutral(new(Grid.Bounds.Left, Grid.Bounds.Top),
            Grid.Bounds.Right - Grid.Bounds.Left, Grid.Bounds.Bottom - Grid.Bounds.Top));
        internal PhysicalClick Edge(bool down) => ToPhysical(GridDragGeometry.Edge(new(Grid.Bounds.Left, Grid.Bounds.Top),
            Grid.Bounds.Right - Grid.Bounds.Left, Grid.Bounds.Bottom - Grid.Bounds.Top, down));
        internal PhysicalClick[] AdmissionPoints() => MaxScrolls == 0 ? [From.Point, Threshold] : ScanBothWays
            ? [From.Point, Threshold, Edge(Down), Neutral, Edge(!Down)] : [From.Point, Threshold, Edge(Down), Neutral];
        private static PhysicalClick ToPhysical(System.Drawing.Point point) => new(point.X, point.Y);
    }

    internal static JsonObject? PrepareHeldGridDragArguments(ShapedDragEndpoint from, ShapedDragElement grid, JsonObject gridSelector,
        JsonObject targetRowRequest, int? sourceLogicalIndex, IReadOnlyList<string> modifiers, int durationMs, int remainingMs)
    {
        var input = new JsonObject
        {
            ["shape"] = new JsonObject
            {
                ["from"] = WriteShapedEndpoint(from), ["grid"] = WriteShapedElement(grid),
                ["selector"] = gridSelector.DeepClone(), ["target"] = targetRowRequest.DeepClone(),
                ["source_logical_index"] = sourceLogicalIndex, ["modifiers"] = JsonSerializer.SerializeToNode(modifiers),
                ["duration_ms"] = durationMs, ["remaining_ms"] = remainingMs,
            },
        };
        return ReadHeldGridDrag(input) is null ? null : input;
    }

    internal static JsonObject? HeldGridObservationRequest(JsonObject request) => ReadHeldGridDrag(request)?.HeldGrid?.Observation;

    internal static TimeSpan HeldGridTimeout(JsonObject request) =>
        TimeSpan.FromMilliseconds(ReadHeldGridDrag(request)?.HeldGrid?.RemainingMs ?? 0);

    private static JsonObject WriteShapedElement(ShapedDragElement element) => new()
    {
        ["left"] = element.Bounds.Left, ["top"] = element.Bounds.Top, ["right"] = element.Bounds.Right,
        ["bottom"] = element.Bounds.Bottom, ["runtimeId"] = JsonSerializer.SerializeToNode(element.RuntimeId),
    };

    private static ShapedDragElement? ReadShapedElement(JsonNode? raw) =>
        NativeGestureObservation.TryRead(raw, out var bounds, out var id)
            ? new(new(bounds.Left, bounds.Top, bounds.Right, bounds.Bottom), ImmutableArray.CreateRange(id)) : null;

    private static Drag? ReadHeldGridDrag(JsonObject input)
    {
        if (input.Count != 1 || input["shape"] is not JsonObject { Count: 8 } shape ||
            ReadShapedEndpoint(shape["from"]) is not { Element: { } source, Grid: null } from ||
            ReadShapedElement(shape["grid"]) is not { } grid || grid.RuntimeId.AsSpan().SequenceEqual(source.RuntimeId.AsSpan()) ||
            !grid.Bounds.Contains(from.Point) || (long)grid.Bounds.Right - grid.Bounds.Left is < 3 or > 65_536 ||
            (long)grid.Bounds.Bottom - grid.Bounds.Top is < 3 or > 65_536 ||
            shape["selector"] is not JsonObject { Count: > 0 } selector || selector.Any(pair =>
                pair.Key is not ("automation_id" or "name" or "control_type" or "root_id") ||
                NativeUiGridContract.Text(selector, pair.Key) is not { Length: > 0 }) ||
            shape["target"] is not JsonObject target || target.Any(pair => pair.Key is not
                ("action" or "row_index" or "row_key" or "identity" or "columns" or "max_scrolls" or "scroll_settle_ms")) ||
            target.ContainsKey("row_index") == target.ContainsKey("row_key") || !shape.ContainsKey("source_logical_index") ||
            shape["source_logical_index"] is not null && (!ReadInt(shape, "source_logical_index", out var logical) || logical < 0) ||
            shape["modifiers"] is not JsonArray keys || ReadModifiers(keys) is not { } modifiers ||
            !ReadInt(shape, "duration_ms", out var duration) || duration is < MinimumDragMs or > ReleasedShapedDragTransportMaxMs ||
            !ReadInt(shape, "remaining_ms", out var remaining) || remaining is <= 0 or > ReleasedShapedDragTransportMaxMs)
            return null;
        var request = selector.DeepClone().AsObject();
        if (string.Equals(NativeUiGridContract.Text(request, "control_type"), "data_grid", StringComparison.OrdinalIgnoreCase))
            request["control_type"] = "DataGrid";
        foreach (var option in target) request[option.Key] = option.Value?.DeepClone();
        if (!NativeUiGridContract.TryGetWriteKind(request, out var kind) || kind != UiActionKind.GridVisibility) return null;
        int? sourceIndex = (int?)shape["source_logical_index"];
        int? targetIndex = (int?)target["row_index"];
        if (targetIndex is not null && sourceIndex == targetIndex) return null;
        var observation = new JsonObject { ["kind"] = "held_grid_row", ["grid"] = WriteShapedElement(grid), ["request"] = request };
        var held = new HeldGridGesture(from, grid, observation, sourceIndex is null || targetIndex is null || sourceIndex < targetIndex,
            targetIndex is null, (int?)target["max_scrolls"] ?? NativeUiGridContract.DefaultMaxScrolls,
            Math.Max((int?)target["scroll_settle_ms"] ?? NativeUiGridContract.DefaultScrollSettleMs, GridDragGeometry.MinimumEdgeHoldMs),
            Math.Max(duration / 10, GridDragGeometry.FinalDropSettleMs), remaining);
        return held.MinimumMs < remaining && held.Grid.Bounds.Contains(held.Threshold) && held.Threshold != from.Point
            ? new(new(from.Point), new(held.Threshold), held.MinimumMs, modifiers, input, HeldGrid: held) : null;
    }

    private sealed record HeldGridTarget(ShapedDragEndpoint Endpoint, JsonObject Witness, bool Down);

    private static HeldGridTarget? TraverseHeldGrid(HeldGridGesture grid, JsonObject? initialTarget,
        Func<int, int, bool> move, Func<int, bool> dwell, Func<JsonObject?> observe, Func<HeldGridTarget, bool> pin,
        JsonArray scans)
    {
        bool Move(PhysicalClick point) => move(point.X, point.Y);
        if (!dwell(GridDragGeometry.PointerDownSettleMs) || !Move(grid.Threshold) ||
            !dwell(GridDragGeometry.ThresholdMoveSettleMs)) return null;

        var down = grid.Down;
        var target = initialTarget;
        if (target is null)
        {
            if (!ScanEdge(down, out target)) return null;
            if (target is null && grid.ScanBothWays)
            {
                down = !down;
                if (!ScanEdge(down, out target)) return null;
            }
            if (target is null || !Move(grid.Neutral) || !dwell(grid.HoldMs) ||
                observe()?["target"] is not JsonObject stable || !SameRow(target, stable)) return null;
            target = stable;
        }
        if (ReadHeldGridTarget(grid, target, initialTarget is not null, down) is not { } resolved ||
            !pin(resolved) || !Move(resolved.Endpoint.Point) || !dwell(grid.FinalHoldMs) ||
            observe()?["target"] is not JsonObject confirmed || !JsonNode.DeepEquals(resolved.Witness, confirmed)) return null;
        return resolved;

        bool ScanEdge(bool descending, out JsonObject? discovered)
        {
            discovered = null;
            var edge = grid.Edge(descending);
            if (!Move(edge) || !dwell(GridDragGeometry.ThresholdMoveSettleMs)) return false;
            for (var step = 0; ; step++)
            {
                if (observe() is not { } scan) return false;
                var observed = scan["target"] as JsonObject;
                scans.Add(new JsonObject
                {
                    ["phase"] = descending ? "held_drag_edge_down" : "held_drag_edge_up", ["step"] = step,
                    ["scroll_percent"] = scan["scroll_percent"]?.DeepClone(),
                    ["resolved_row"] = observed?["resolved_row"]?.DeepClone(),
                });
                if (ReadHeldGridTarget(grid, observed, fallback: false, descending) is not null)
                {
                    discovered = observed;
                    return true;
                }
                if (step == grid.MaxScrolls) return true;
                var remaining = grid.HoldMs;
                var offset = 1;
                while (remaining > GridDragGeometry.EdgeHoldPulseMs)
                {
                    if (!dwell(GridDragGeometry.EdgeHoldPulseMs) || !move(edge.X + offset, edge.Y)) return false;
                    remaining -= GridDragGeometry.EdgeHoldPulseMs;
                    offset = -offset;
                }
                if (!dwell(remaining) || !Move(edge)) return false;
            }
        }

        static bool SameRow(JsonObject observed, JsonObject current) =>
            JsonNode.DeepEquals(observed["element"]?["runtimeId"], current["element"]?["runtimeId"]) &&
            JsonNode.DeepEquals(observed["resolved_row"]?["row_index"], current["resolved_row"]?["row_index"]) &&
            JsonNode.DeepEquals(observed["resolved_row"]?["identity"], current["resolved_row"]?["identity"]);
    }

    private static HeldGridTarget? ReadHeldGridTarget(HeldGridGesture grid, JsonObject? witness, bool fallback, bool down)
    {
        if (witness is null || ReadShapedElement(witness["element"]) is not { } element ||
            grid.From.Element!.RuntimeId.AsSpan().SequenceEqual(element.RuntimeId.AsSpan()) ||
            grid.Grid.RuntimeId.AsSpan().SequenceEqual(element.RuntimeId.AsSpan()) ||
            witness["row"] is not JsonObject { } row || row["bounds"] is not JsonObject ||
            witness["resolved_row"] is not JsonObject ||
            witness[$"{(fallback ? "visible" : "neutral")}_{(down ? "down" : "up")}"] is not JsonObject point ||
            ReadPosition(point) is not { } position || !grid.Grid.Bounds.Contains(position) || !element.Bounds.Contains(position))
            return null;
        return new(new(position, element), witness, down);
    }

    private static JsonObject CompleteHeldGridDrag(Drag drag, JsonArray route, JsonObject target, bool alreadyVisible,
        bool down, JsonArray scans, long duration)
    {
        var end = route[^1]!.DeepClone();
        return new JsonObject
        {
            ["dragged"] = true, ["path_points"] = route.DeepClone(), ["hold_points"] = new JsonArray(),
            ["final_pointer"] = end, ["steps"] = route.Count - 1, ["duration_ms"] = duration,
            ["modifier_cleanup"] = DragModifierCleanup(drag),
            ["pointer_cleanup"] = new JsonObject { ["left_button_released"] = true },
            ["execution"] = new JsonObject
            {
                ["intent"] = drag.Request["shape"]!.DeepClone(), ["outcome"] = "dropped", ["target"] = target.DeepClone(),
                ["already_visible"] = alreadyVisible, ["down"] = down, ["scans"] = scans.DeepClone(),
            },
            ["drop_ensure_visible_result"] = new JsonObject
            {
                ["status"] = "PASS", ["already_visible"] = alreadyVisible,
                ["resolved_row"] = target["resolved_row"]!.DeepClone(), ["row"] = target["row"]!.DeepClone(),
                ["attempts"] = scans.DeepClone(),
            },
            ["route_evidence"] = new JsonObject
            {
                ["source_bounds"] = RowBounds(drag.HeldGrid!.From.Element!.Bounds),
                ["target_bounds"] = target["row"]!["bounds"]!.DeepClone(), ["target_element"] = target["element"]!.DeepClone(),
                ["target_identity"] = target["resolved_row"]!["identity"]?.DeepClone(), ["actual_drop_point"] = end.DeepClone(),
                ["pre_release_target_bounds"] = target["row"]!["bounds"]!.DeepClone(),
                ["resolved_direction"] = down ? "down" : "up", ["edge_scan_attempts"] = scans.DeepClone(),
                ["source_anchor_preserved"] = true,
                ["drop_point_strategy"] = alreadyVisible ? "visible-edge-fallback" : "stabilized-neutral-band",
            },
        };
    }

    private static JsonObject RowBounds(WindowRect bounds) => new()
    {
        ["x"] = bounds.Left, ["y"] = bounds.Top, ["width"] = (long)bounds.Right - bounds.Left,
        ["height"] = (long)bounds.Bottom - bounds.Top,
    };

    private static bool IsHeldGridReport(Drag drag, HeldGridGesture grid, JsonObject data, long duration)
    {
        if (duration > grid.RemainingMs || data["execution"] is not JsonObject execution ||
            execution["already_visible"] is not JsonValue visibility || !visibility.TryGetValue<bool>(out var alreadyVisible) ||
            execution["down"] is not JsonValue direction || !direction.TryGetValue<bool>(out var down) ||
            down != grid.Down && !grid.ScanBothWays || execution["scans"] is not JsonArray scans ||
            scans.Count > 2 * grid.MaxScrolls + 6 || alreadyVisible && scans.Count != 0 || !alreadyVisible && scans.Count == 0 ||
            execution["target"] is not JsonObject witness || ReadHeldGridTarget(grid, witness, alreadyVisible, down) is not { } target ||
            data["path_points"] is not JsonArray { Count: >= 3 } path || path.Count > 1_024 ||
            !JsonNode.DeepEquals(path[0], Position(grid.From.Point)) || !JsonNode.DeepEquals(path[1], Position(grid.Threshold)) ||
            !JsonNode.DeepEquals(path[^1], Position(target.Endpoint.Point))) return false;
        if (alreadyVisible ? path.Count != 3 : !MatchesHeldEdgePath(grid, path, down)) return false;
        return path.All(node => node is JsonObject { Count: 2 } p && ReadPosition(p) is { } point && grid.Grid.Bounds.Contains(point)) &&
            JsonNode.DeepEquals(data, CompleteHeldGridDrag(drag, path, witness, alreadyVisible, down, scans, duration));
    }

    private static bool MatchesHeldEdgePath(HeldGridGesture grid, JsonArray path, bool down)
    {
        if (path.Count < 5 || !JsonNode.DeepEquals(path[^2], Position(grid.Neutral))) return false;
        var finalEdge = grid.Edge(down);
        var initialEdge = grid.Edge(grid.Down);
        bool finishing = false;
        for (var index = 2; index < path.Count - 2; index++)
        {
            if (path[index] is not JsonObject node || ReadPosition(node) is not { } point) return false;
            if (point.Y == finalEdge.Y && Math.Abs((long)point.X - finalEdge.X) <= 1) finishing = true;
            else if (finishing || point.Y != initialEdge.Y || Math.Abs((long)point.X - initialEdge.X) > 1) return false;
        }
        return finishing;
    }
}
