using System.Collections.Immutable;
using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using MousePacket = FlaUIBridge.Commands.OwnedPointerInput.MousePacket;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativePhysicalClick
{
    internal const string DragTool = "ui_drag";
    internal const string DragSchema = """{"properties":{"from_automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"From Automation Id"},"from_x":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"From X"},"from_y":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"From Y"},"hold_modifiers":{"anyOf":[{"items":{"type":"string"},"type":"array"},{"type":"null"}],"default":null,"title":"Hold Modifiers"},"speed_ms":{"default":200,"title":"Speed Ms","type":"integer"},"to_automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"To Automation Id"},"to_x":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"To X"},"to_y":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"To Y"}},"title":"ui_dragArguments","type":"object"}""";
    internal const string DragDescription = "Drag inside the selected owned window using signed physical input. " +
        "For each endpoint, provide an absolute screen coordinate pair or an AutomationId from a fresh ui_get_window_tree. " +
        "A complete coordinate pair takes precedence over the AutomationId for that endpoint. " +
        "speed_ms defaults to 200 and must be at least 20. Optional hold_modifiers: ctrl, shift, alt, win. " +
        "Do not automatically retry an unknown outcome.";
    internal const string DragUnknown = "The physical drag outcome is unknown; do not automatically retry.";
    internal const string DragRefused = "The physical drag was not dispatched.";
    private const int DefaultDragMs = 200;
    private const int MinimumDragMs = 20;
    private const int ReleasedShapedDragTransportMaxMs = 60_000;
    private enum Modifier : ushort
    {
        Ctrl = 0xa2, Shift = 0xa0, Alt = 0xa4, Win = 0x5b,
        RightCtrl = 0xa3, RightShift = 0xa1, RightAlt = 0xa5, RightWin = 0x5c,
    }
    private static readonly Modifier[] PhysicalModifiers = Enum.GetValues<Modifier>();

    private abstract record DragEndpointArgument
    {
        private DragEndpointArgument() { }
        internal sealed record Coordinates(PhysicalClick Point) : DragEndpointArgument;
        internal sealed record AutomationId(string Id) : DragEndpointArgument;
    }

    private sealed record DragArguments(DragEndpointArgument From, DragEndpointArgument To, int Duration, ImmutableArray<Modifier> Modifiers);
    private sealed record ObservedDragEndpoint(string Id, CachePin Cache);
    private sealed record DragEndpoint(PhysicalClick Point, ObservedDragEndpoint? Observation = null);
    private sealed record Drag(DragEndpoint From, DragEndpoint To, int Duration, ImmutableArray<Modifier> Modifiers, JsonObject Request,
        ShapedGesture? Shape = null, HeldGridGesture? HeldGrid = null) : Intent;

    internal readonly record struct ShapedDragEndpoint(PhysicalClick Point, ShapedDragElement? Element = null,
        ShapedDragElement? Grid = null);
    internal sealed record ShapedDragElement(WindowRect Bounds, ImmutableArray<int> RuntimeId);
    internal readonly record struct ShapedDragWaypoint(PhysicalClick Point, int ElapsedMs, int HoldMs = 0);
    private sealed record ShapedGesture(ShapedDragEndpoint From, ShapedDragEndpoint To,
        ImmutableArray<ShapedDragWaypoint> Points, bool Escape, int FinalDelayMs)
    {
        internal int SettleMs => Math.Max(180, FinalDelayMs);
        internal long WaitMs => (long)Points[^1].ElapsedMs + Points.Sum(p => (long)p.HoldMs) + FinalDelayMs + SettleMs;
    }

    internal static JsonObject? PrepareShapedDragArguments(ShapedDragEndpoint from, ShapedDragEndpoint to,
        IReadOnlyList<ShapedDragWaypoint> waypoints, IReadOnlyList<string> modifiers, bool escape, int finalDelayMs = 0)
    {
        if (waypoints.Count < 2 ||
            from.Element?.RuntimeId.IsDefault == true || to.Element?.RuntimeId.IsDefault == true) return null;
        var input = new JsonObject
        {
            ["shape"] = new JsonObject
            {
                ["from"] = WriteShapedEndpoint(from), ["to"] = WriteShapedEndpoint(to),
                ["points"] = WriteSchedule(waypoints), ["modifiers"] = JsonSerializer.SerializeToNode(modifiers),
                ["escape"] = escape, ["final_delay_ms"] = finalDelayMs,
            },
        };
        return ReadShapedDrag(input) is null ? null : input;
    }

    internal static TimeSpan ShapedDragWait(JsonObject request) =>
        TimeSpan.FromMilliseconds(ReadDrag(request)?.Duration ?? 0);

    private static JsonObject WriteShapedEndpoint(ShapedDragEndpoint endpoint)
    {
        var result = Position(endpoint.Point);
        result["element"] = endpoint.Element is { } element ? WriteShapedElement(element) : null;
        if (endpoint.Grid is { } grid) result["grid"] = WriteShapedElement(grid);
        return result;
    }

    private static JsonArray WriteSchedule(IEnumerable<ShapedDragWaypoint> points) => new(points.Select(p => (JsonNode)new JsonObject
    {
        ["x"] = p.Point.X, ["y"] = p.Point.Y, ["elapsed_ms"] = p.ElapsedMs, ["hold_ms"] = p.HoldMs,
    }).ToArray());

    private static bool ReadInt(JsonObject node, string key, out int value)
    {
        value = 0;
        return node[key] is JsonValue number && number.TryGetValue(out value);
    }

    private static PhysicalClick? ReadPosition(JsonObject point) =>
        ReadInt(point, "x", out var x) && ReadInt(point, "y", out var y) ? new(x, y) : null;

    private static ShapedDragEndpoint? ReadShapedEndpoint(JsonNode? node)
    {
        if (node is not JsonObject endpoint || !endpoint.ContainsKey("element") || ReadPosition(endpoint) is not { } point)
            return null;
        var hasGrid = endpoint.ContainsKey("grid");
        if (endpoint.Count != (hasGrid ? 4 : 3)) return null;
        if (endpoint["element"] is null) return hasGrid ? null : new(point);
        if (ReadShapedElement(endpoint["element"]) is not { } element || !element.Bounds.Contains(point)) return null;
        if (!hasGrid) return new(point, element);
        if (ReadShapedElement(endpoint["grid"]) is not { } grid || !grid.Bounds.Contains(point) ||
            grid.RuntimeId.AsSpan().SequenceEqual(element.RuntimeId.AsSpan())) return null;
        return new(point, element, grid);
    }

    private static Drag? ReadShapedDrag(JsonObject input)
    {
        if (input.Count != 1 || input["shape"] is not JsonObject { Count: 6 } shape ||
            ReadShapedEndpoint(shape["from"]) is not { } from || ReadShapedEndpoint(shape["to"]) is not { } to ||
            shape["points"] is not JsonArray { Count: >= 2 } waypoints ||
            shape["escape"] is not JsonValue abort || !abort.TryGetValue<bool>(out var escape) ||
            !ReadInt(shape, "final_delay_ms", out var finalDelay) || finalDelay < 0 ||
            shape["modifiers"] is not JsonArray keys || ReadModifiers(keys) is not { } modifiers) return null;
        var points = ImmutableArray.CreateBuilder<ShapedDragWaypoint>(waypoints.Count);
        var prior = -1;
        var moved = false;
        foreach (var node in waypoints)
        {
            if (node is not JsonObject { Count: 4 } waypoint || ReadPosition(waypoint) is not { } point ||
                !ReadInt(waypoint, "elapsed_ms", out var elapsed) || elapsed <= prior ||
                !ReadInt(waypoint, "hold_ms", out var hold) || hold < 0) return null;
            moved |= point != from.Point;
            points.Add(new(point, elapsed, hold));
            prior = elapsed;
        }
        if (!moved || points[0].Point != from.Point || points[0].ElapsedMs != 0 || points[^1].Point != to.Point)
            return null;
        var gesture = new ShapedGesture(from, to, points.MoveToImmutable(), escape, finalDelay);
        return gesture.WaitMs <= ReleasedShapedDragTransportMaxMs
            ? new(new(from.Point), new(to.Point), (int)gesture.WaitMs, modifiers, input, gesture) : null;
    }

    internal static int DragDuration(JsonObject args) => (int?)args["speed_ms"] ?? DefaultDragMs;

    internal static bool ValidDragArguments(Dictionary<string, JsonElement> args) =>
        ReadDragArguments(JsonSerializer.SerializeToNode(args)!.AsObject()) is not null;

    private static DragArguments? ReadDragArguments(JsonObject args)
    {
        int duration = DefaultDragMs;
        ImmutableArray<Modifier> modifiers = [];
        foreach (var (key, value) in args)
        {
            switch (key)
            {
                case "from_x" or "from_y" or "to_x" or "to_y":
                    if (value is not null && (value is not JsonValue number || !number.TryGetValue<int>(out _))) return null;
                    break;
                case "from_automation_id" or "to_automation_id":
                    if (value is not null && (value is not JsonValue text || !text.TryGetValue<string>(out _))) return null;
                    break;
                case "speed_ms":
                    if (value is not JsonValue time || !time.TryGetValue(out duration) || duration < MinimumDragMs) return null;
                    break;
                case "hold_modifiers":
                    if (value is null) break;
                    if (value is not JsonArray keys || ReadModifiers(keys) is not { } held) return null;
                    modifiers = held;
                    break;
                default: return null;
            }
        }
        DragEndpointArgument? Endpoint(string x, string y, string id)
        {
            if ((int?)args[x] is int px && (int?)args[y] is int py)
                return new DragEndpointArgument.Coordinates(new(px, py));
            return (string?)args[id] is { Length: > 0 } automationId
                ? new DragEndpointArgument.AutomationId(automationId) : null;
        }

        var from = Endpoint("from_x", "from_y", "from_automation_id");
        var to = Endpoint("to_x", "to_y", "to_automation_id");
        if (from is null || to is null ||
            from is DragEndpointArgument.Coordinates source && to is DragEndpointArgument.Coordinates target && source.Point == target.Point)
            return null;
        return new(from, to, duration, modifiers);
    }

    internal static JsonObject? PrepareDragArguments(Dictionary<string, JsonElement> arguments, JsonObject? sameWindowCache)
    {
        var args = JsonSerializer.SerializeToNode(arguments)!.AsObject();
        if (ReadDragArguments(args) is not { } drag) return null;
        JsonNode? Observation(DragEndpointArgument endpoint) => endpoint is DragEndpointArgument.AutomationId id
            ? sameWindowCache?[id.Id]?.DeepClone() : null;
        var request = new JsonObject
        {
            ["arguments"] = args,
            ["fromCache"] = Observation(drag.From),
            ["toCache"] = Observation(drag.To),
        };
        return ResolveDrag(drag, request) is null ? null : request;
    }

    private static ImmutableArray<Modifier>? ReadModifiers(JsonArray keys)
    {
        var normalized = new List<Modifier>(4);
        foreach (var candidate in keys)
        {
            if (candidate is not JsonValue raw || !raw.TryGetValue<string>(out var name)) return null;
            Modifier? code = name.Trim().ToLowerInvariant() switch
            {
                "ctrl" => Modifier.Ctrl, "shift" => Modifier.Shift, "alt" => Modifier.Alt, "win" => Modifier.Win, _ => null,
            };
            if (code is not { } modifier) return null;
            if (!normalized.Contains(modifier)) normalized.Add(modifier);
        }
        return [.. normalized];
    }

    private static Drag? ReadDrag(JsonObject input) =>
        input.Count == 3 && input.ContainsKey("fromCache") && input.ContainsKey("toCache") &&
        input["arguments"] is JsonObject args && ReadDragArguments(args) is { } drag ? ResolveDrag(drag, input) : ReadShapedDrag(input) ?? ReadHeldGridDrag(input);

    private static Drag? ResolveDrag(DragArguments drag, JsonObject input)
    {
        var from = Resolve(drag.From, input["fromCache"]);
        var to = Resolve(drag.To, input["toCache"]);
        return from is not null && to is not null && from.Point != to.Point
            ? new(from, to, drag.Duration, drag.Modifiers, input) : null;

        static DragEndpoint? Resolve(DragEndpointArgument endpoint, JsonNode? observation)
        {
            if (endpoint is DragEndpointArgument.Coordinates point)
                return observation is null ? new(point.Point) : null;
            if (endpoint is not DragEndpointArgument.AutomationId id ||
                !NativeGestureObservation.TryRead(observation, out var box, out var runtimeId)) return null;
            var (x, y) = box.CacheCenter;
            return new(new(x, y), new(id.Id, new(box, runtimeId)));
        }
    }

    private static long Distance(PhysicalClick a, PhysicalClick b) => Math.Max(Math.Abs((long)a.X - b.X), Math.Abs((long)a.Y - b.Y));

    private static PhysicalClick Interpolate(PhysicalClick a, PhysicalClick b, long step, long steps) =>
        new((int)(a.X + ((long)b.X - a.X) * step / steps), (int)(a.Y + ((long)b.Y - a.Y) * step / steps));

    private static bool AdmitsDragSegment(PhysicalClick start, PhysicalClick end, Func<PhysicalClick, bool> receives)
    {
        var pixels = Distance(start, end);
        if (pixels == 0) return receives(start);
        for (long step = 0; step <= pixels; step++)
            if (!receives(Interpolate(start, end, step, pixels))) return false;
        return true;
    }

    private static PhysicalClick[] DragRoute(Drag drag)
    {
        var start = drag.From.Point;
        var end = drag.To.Point;
        var steps = (int)Math.Min(Distance(start, end), Math.Clamp(drag.Duration / 20, 10, 32));
        var route = new PhysicalClick[steps + 1];
        for (int step = 0; step <= steps; step++) route[step] = Interpolate(start, end, step, steps);
        return route;
    }

    private static JsonArray RouteJson(PhysicalClick[] route) => new(route.Select(p => (JsonNode)Position(p)).ToArray());

    private static bool MatchesDragPrepared(JsonObject request, JsonObject ready) =>
        request["dragRequest"] is JsonObject input && ReadDrag(input) is { } drag &&
        ready["physicalDrag"] is JsonObject permit && permit.Count == (drag.HeldGrid is null ? 3 : 4) &&
        (drag.HeldGrid is null || permit.ContainsKey("initialTarget")) &&
        permit["receiver"] is JsonValue receiver && receiver.TryGetValue<long>(out var native) && native != 0 &&
        JsonNode.DeepEquals(permit["request"], input) && JsonNode.DeepEquals(permit["route"],
            drag.Shape is { } shape ? WriteSchedule(shape.Points) : RouteJson(drag.HeldGrid?.AdmissionPoints() ?? DragRoute(drag)));

    private static JsonObject DragCompleted(PhysicalClick[] route, long duration) => new()
    {
        ["dragged"] = true, ["x1"] = route[0].X, ["y1"] = route[0].Y, ["x2"] = route[^1].X, ["y2"] = route[^1].Y,
        ["path_points"] = RouteJson(route), ["final_pointer"] = Position(route[^1]), ["steps"] = route.Length - 1, ["duration_ms"] = duration,
    };

    private static bool IsDragReport(JsonObject request, JsonObject data) =>
        request["dragRequest"] is JsonObject input && ReadDrag(input) is { } drag &&
        data["duration_ms"] is JsonValue value && value.TryGetValue<long>(out var ms) && ms >= drag.Duration &&
        (drag.Shape is { } shape ? IsShapedDragReport(drag, shape, data, ms) :
            drag.HeldGrid is { } held ? IsHeldGridReport(drag, held, data, ms) : JsonNode.DeepEquals(data, DragCompleted(DragRoute(drag), ms)));

    private sealed class ShapedTiming(int count)
    {
        internal long[] Travel { get; } = new long[count];
        internal long[] Holds { get; } = new long[count];
        internal long FinalDelay { get; set; }
        internal long Settle { get; set; }
    }

    private static JsonObject ShapedDragCompleted(Drag drag, ShapedGesture shape, JsonObject execution, PhysicalClick pointer, long duration)
    {
        static JsonObject Point(PhysicalClick point, int hold)
        {
            var result = Position(point);
            if (hold > 0) result["hold_ms"] = hold;
            return result;
        }
        var data = new JsonObject
        {
            ["dragged"] = true,
            ["path_points"] = new JsonArray(shape.Points.Select(p => (JsonNode)Point(p.Point, p.HoldMs)).ToArray()),
            ["hold_points"] = new JsonArray(shape.Points.Where(p => p.HoldMs > 0).Select(p => (JsonNode)Point(p.Point, p.HoldMs)).ToArray()),
            ["final_pointer"] = Point(pointer, shape.Points[^1].HoldMs),
            ["steps"] = shape.Points.Length - 1, ["duration_ms"] = duration,
            ["modifier_cleanup"] = DragModifierCleanup(drag),
            ["pointer_cleanup"] = new JsonObject { ["left_button_released"] = true },
            ["execution"] = execution,
        };
        if (shape.Escape)
        {
            data["cancel"] = new JsonObject { ["key"] = "escape", ["sent"] = true };
            data["no_op"] = new JsonObject { ["expected"] = true, ["reason"] = "cancelled", ["route_attempted"] = true };
        }
        return data;
    }

    private static JsonObject DragModifierCleanup(Drag drag) => new()
    {
        ["released"] = JsonSerializer.SerializeToNode(drag.Modifiers.Select(key => key switch
        {
            Modifier.Ctrl => "CONTROL", Modifier.Shift => "SHIFT", Modifier.Alt => "ALT", _ => "LWIN",
        })),
    };

    private static bool IsShapedDragReport(Drag drag, ShapedGesture shape, JsonObject data, long duration)
    {
        if (data["execution"] is not JsonObject { Count: 6 } execution ||
            execution["outcome"] is not JsonValue outcome || !outcome.TryGetValue<string>(out var disposition) ||
            disposition != (shape.Escape ? "aborted" : "dropped") || !JsonNode.DeepEquals(execution["intent"], drag.Request["shape"]) ||
            execution["travel_ms"] is not JsonArray travel || travel.Count != shape.Points.Length ||
            execution["hold_ms"] is not JsonArray holds || holds.Count != shape.Points.Length ||
            !MatchTime(execution["final_delay_ms"], shape.FinalDelayMs, out var final) ||
            !MatchTime(execution["settle_ms"], shape.SettleMs, out var settle)) return false;
        long accounted = final + settle;
        int elapsed = 0;
        for (int i = 0; i < shape.Points.Length; i++)
        {
            var point = shape.Points[i];
            if (!MatchTime(travel[i], point.ElapsedMs - elapsed, out var leg) || !MatchTime(holds[i], point.HoldMs, out var hold)) return false;
            elapsed = point.ElapsedMs;
            accounted += leg + hold;
        }
        return accounted <= duration && JsonNode.DeepEquals(data,
            ShapedDragCompleted(drag, shape, execution.DeepClone().AsObject(), shape.To.Point, duration));

        static bool MatchTime(JsonNode? node, int minimum, out long observed)
        {
            observed = 0;
            return node is JsonValue value && value.TryGetValue(out observed) && observed >= minimum && observed <= int.MaxValue;
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct DragInput
    {
        internal uint Type;
        internal DragPacket Packet;
    }

    [StructLayout(LayoutKind.Explicit)]
    private struct DragPacket
    {
        [FieldOffset(0)] internal MousePacket Mouse;
        [FieldOffset(0)] internal KeyboardPacket Key;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct KeyboardPacket
    {
        internal ushort VirtualKey, ScanCode;
        internal uint Flags, Time;
        internal UIntPtr ExtraInfo;
    }

    private const ushort EscapeKey = 0x1b;

    private sealed class DragEdges(Func<ushort, bool, bool> emitKey, Func<bool, bool> emitButton)
    {
        private readonly ushort[] _keys = new ushort[4];
        private int _modifiers;
        private bool _escapeOwed;
        private bool _escapeReleaseRefused;
        internal bool ButtonOwed { get; private set; }
        internal bool Sent { get; set; }

        internal bool PressKey(ushort key)
        {
            if (_phase != Phase.Active && !(_phase == Phase.Settling && key == EscapeKey) || !emitKey(key, false)) return false;
            Sent = true;
            if (key == EscapeKey) _escapeOwed = true;
            else _keys[_modifiers++] = key;
            return true;
        }

        internal bool KeyOwed(ushort key) => Array.IndexOf(_keys, key, 0, _modifiers) >= 0;

        internal bool PressButton()
        {
            if (_phase != Phase.Active || ButtonOwed || !emitButton(false)) return false;
            return Sent = ButtonOwed = true;
        }

        internal bool ReleaseEscape(Func<bool> ownsKeys)
        {
            if (!_escapeOwed) return true;
            if (_escapeReleaseRefused || !ownsKeys()) return false;
            if (!emitKey(EscapeKey, true))
            {
                _escapeReleaseRefused = true;
                return false;
            }
            _escapeOwed = false;
            return true;
        }

        private enum Phase { Active, Settling, Released, Unconfirmed }
        private Phase _phase;
        private bool _cancelAttempted;

        internal bool Cancel(Func<bool> owns, Func<bool> down, Func<bool> acknowledged)
        {
            if (_cancelAttempted || !ButtonOwed || _phase is Phase.Released or Phase.Unconfirmed) return false;
            _cancelAttempted = true;
            return owns() && !down() && PressKey(EscapeKey) && AwaitState(down, owns) &&
                acknowledged() && ReleaseEscape(owns) && AwaitState(() => !down(), owns);
        }

        internal bool Release(Func<bool> ownsMouse, Func<bool> ownsKeys)
        {
            if (_phase != Phase.Active) return _phase == Phase.Released;
            _phase = Phase.Settling;
            var released = ReleaseEscape(ownsKeys);
            if (ButtonOwed && ownsMouse() && emitButton(true)) ButtonOwed = false;
            for (int i = _modifiers - 1; i >= 0; i--)
                if (!ownsKeys() || !emitKey(_keys[i], true)) released = false;
            _phase = released && !ButtonOwed ? Phase.Released : Phase.Unconfirmed;
            return _phase == Phase.Released;
        }
    }

    private static string FinishDrag(DragEdges edges, Func<bool> dispatch, Func<bool> ownsMouse, Func<bool> ownsKeys,
        Func<bool> readBackRelease, out bool released)
    {
        bool complete;
        try { complete = dispatch(); }
        catch (Exception error) when (error is COMException or InvalidOperationException or Win32Exception) { complete = false; }
        finally { released = edges.Release(ownsMouse, ownsKeys); }
        if (released && edges.Sent)
        {
            try { released = readBackRelease(); }
            catch (Exception error) when (error is COMException or InvalidOperationException or Win32Exception) { released = false; }
        }
        return complete && released ? "complete" : edges.Sent ? "unknown" : "failed";
    }

    private static bool CancelBeforeRelease(DragEdges edges, Func<bool> owns, Func<bool> escapeDown,
        Func<bool> acknowledged)
    {
        try
        {
            return edges.Cancel(owns, escapeDown, acknowledged) && owns() && !escapeDown();
        }
        finally { _ = edges.ReleaseEscape(owns); }
    }

    private static bool PermitHeldButtonRelease(DragEdges edges, Func<bool> canDrop, Func<bool> ownsAbort, Func<bool> escapeDown,
        out bool dropped)
    {
        try { dropped = canDrop(); }
        catch (Exception error) when (error is COMException or InvalidOperationException or Win32Exception) { dropped = false; }
        if (dropped) return true;
        try { return CancelBeforeRelease(edges, ownsAbort, escapeDown, ownsAbort); }
        catch (Exception error) when (error is COMException or InvalidOperationException or Win32Exception) { return false; }

    }

    private static bool AwaitState(Func<bool> observed, Func<bool> safe)
    {
        var settle = Stopwatch.StartNew();
        while (!observed() && safe() && settle.ElapsedMilliseconds < 50) Thread.Sleep(1);
        return observed();
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int GetClassNameW(nint hwnd, [Out] char[] buffer, int capacity);

    private static bool IsOwnedDragLoop(nint bound, nint observed, uint windowThread, uint process,
        uint captureThread, uint captureProcess, bool visible, char[] windowClass, int length) =>
        observed != 0 && (bound == 0 || bound == observed) && windowThread != 0 && windowThread == captureThread &&
        process == captureProcess && !visible && windowClass.AsSpan(0, length).SequenceEqual("CLIPBRDWNDCLASS");

    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll")] private static extern bool GetClipCursor(out WindowRect rect);
    [DllImport("user32.dll")] private static extern bool GetClientRect(nint hwnd, out WindowRect rect);
    [DllImport("user32.dll")] private static extern bool ScreenToClient(nint hwnd, ref PhysicalClick point);
    [DllImport("user32.dll", EntryPoint = "SendInput")] private static extern uint SendDragInput(uint count, in DragInput input, int size);

    private static DragInput Mouse(uint flags, int x = 0, int y = 0) => new()
    {
        Packet = new() { Mouse = new() { Dx = x, Dy = y, Flags = flags, ExtraInfo = InputSignature.RunnerInputSignature } },
    };

    private static DragInput Key(ushort key, bool up) => new()
    {
        Type = 1,
        Packet = new() { Key = new() { VirtualKey = key, Flags = (key == (ushort)Modifier.Win ? 1u : 0u) | (up ? 2u : 0u),
            ExtraInfo = InputSignature.RunnerInputSignature } },
    };

    private readonly record struct Desktop(int X, int Y, int Width, int Height)
    {
        internal static Desktop Read() => new(GetSystemMetrics(76), GetSystemMetrics(77), GetSystemMetrics(78), GetSystemMetrics(79));

        internal DragInput? Move(PhysicalClick point)
        {
            static int Normalize(long offset, int size) => (int)((offset * 65536 + size - 1) / size);
            long x = (long)point.X - X, y = (long)point.Y - Y;
            if (x < 0 || x >= Width || y < 0 || y >= Height || Width > 65536 || Height > 65536) return null;
            return Mouse(0xe001, Normalize(x, Width), Normalize(y, Height));
        }
    }

    internal enum DragVeto { None, Connection, Session, Geometry, Foreground, GuiState, Cursor, Hit, Cover, Client, Focus, Button, Active, WindowOwner, CaptureWindow, CaptureThread, CaptureProcess, Visibility, CaptureClass, Endpoint, Inputs, ButtonUp, KeyUp, Readback }

    internal static string? DragRejection(JsonNode? value)
    {
        if (value is not JsonArray { Count: 2 } pair || pair[0] is not JsonValue first || pair[1] is not JsonValue last ||
            !first.TryGetValue<int>(out var dispatch) || !last.TryGetValue<int>(out var release) ||
            !Enum.IsDefined((DragVeto)dispatch) || !Enum.IsDefined((DragVeto)release)) return null;
        return $" Dispatch: {(DragVeto)dispatch}. Release: {(DragVeto)release}.";
    }

    private static int ExchangeDrag(Drag drag, Func<string?, CachePin?, PinnedElement?> pinElement, nint hwnd, int pid,
        JsonObject window, Func<bool> holds, Func<bool> prepareActivation, Action<JsonObject> send, Func<JsonObject?> readCommit,
        Func<bool> connected, Func<ShapedDragEndpoint, PinnedElement?>? pinShapedEndpoint,
        Func<PhysicalClick, ShapedDragElement, bool>? gridReceives,
        Func<ShapedDragEndpoint, ShapedDragElement, PinnedElement?>? pinGridRow, Func<JsonObject?>? observeGrid)
    {
        var veto = DragVeto.None;
        var releaseVeto = DragVeto.None;
        var releasing = false;
        bool Guard(bool accepted, DragVeto reason)
        {
            if (accepted) return true;
            if (!releasing && veto == DragVeto.None) veto = reason;
            if (releasing && releaseVeto == DragVeto.None) releaseVeto = reason;
            return false;
        }
        JsonObject Uncertain(bool accepted) => new()
        {
            ["status"] = "unknown", ["releaseAccepted"] = accepted,
            ["guard"] = new JsonArray((int)veto, (int)releaseVeto),
        };
        int Fail(string reason = DragRefused) { send(Failed(reason)); return 0; }
        var shape = drag.Shape;
        var grid = drag.HeldGrid;
        var deadline = Stopwatch.StartNew();
        bool InBudget() => grid is null || deadline.ElapsedMilliseconds < grid.RemainingMs;
        var route = grid?.AdmissionPoints() ?? (shape is null ? DragRoute(drag) : shape.Points.Select(p => p.Point).ToArray());
        if (grid is null && shape is null && Distance(route[0], route[^1]) < 5)
            return Fail("Drag distance is below the WPF drag threshold; use ui_click for a short action.");
        PinnedElement? Pin(DragEndpoint endpoint) => endpoint.Observation is { } observed
            ? pinElement(observed.Id, observed.Cache) : null;
        PinnedElement? PinShaped(ShapedDragEndpoint endpoint)
        {
            var pin = endpoint.Grid is { } parent ? pinGridRow?.Invoke(endpoint, parent) : pinShapedEndpoint?.Invoke(endpoint);
            return pin is not null && pin.Point == endpoint.Point &&
                endpoint.Element!.RuntimeId.AsSpan().SequenceEqual(pin.RuntimeId) ? pin : null;
        }
        if (grid is not null && (gridReceives is null || pinGridRow is null || observeGrid is null)) return Fail();
        var from = grid is not null ? pinGridRow!(grid.From, grid.Grid) :
            shape is null ? Pin(drag.From) : shape.From.Element is null ? null : PinShaped(shape.From);
        if (from is null)
        {
            if (drag.From.Observation is not null) return 0;
            if (grid is not null || shape?.From.Element is not null) return Fail();
        }
        var to = shape is null ? Pin(drag.To) : shape.To.Element is null ? null : PinShaped(shape.To);
        if (to is null)
        {
            if (drag.To.Observation is not null) return 0;
            if (shape?.To.Element is not null) return Fail();
        }
        if (!holds() || !GetWindowRect(hwnd, out var bounds) || !bounds.Contains(route[0]) || !bounds.Contains(route[^1])) return Fail();
        var desktop = Desktop.Read();
        var receiver = OwnedHit(hwnd, pid, route[0]);
        if (receiver == 0 || !GetClientRect(receiver, out var client) || !GetClipCursor(out var clip)) return Fail();
        bool Receives(PhysicalClick point)
        {
            var local = point;
            return Guard(MonitorFromPoint(point, 0) != 0 && OwnedHit(hwnd, pid, point) == receiver, DragVeto.Hit) &&
                Guard(Uncovered(hwnd, point), DragVeto.Cover) &&
                Guard(ScreenToClient(receiver, ref local) && client.Contains(local), DragVeto.Client);
        }
        bool GridCurrent(PhysicalClick point) => grid is null || grid.Grid.Bounds.Contains(point) && gridReceives!(point, grid.Grid);
        bool DestinationAllowed(PhysicalClick point) => bounds.Contains(point) && clip.Contains(point) && desktop.Move(point) is not null;
        Func<PhysicalClick, bool> liveReceiver = p => connected() && InBudget() && Receives(p);
        bool Segment(PhysicalClick a, PhysicalClick b) => AdmitsDragSegment(a, b, liveReceiver);
        bool AdmittedRoute()
        {
            if (grid is not null) return Segment(grid.From.Point, grid.Threshold) && GridCurrent(grid.From.Point) &&
                GridCurrent(grid.Threshold);
            for (int i = 1; i < route.Length; i++)
                if (!Segment(route[i - 1], route[i])) return false;
            return true;
        }
        var requireDpi = shape is not null || grid is not null;
        uint windowDpi = requireDpi ? GetDpiForWindow(hwnd) : 0;
        uint receiverDpi = requireDpi ? GetDpiForWindow(receiver) : 0;
        var size = Marshal.SizeOf<DragInput>();
        using var ownerProcess = Process.GetProcessById(pid);
        _ = ownerProcess.SafeHandle;
        var ownerThread = GetWindowThreadProcessId(hwnd, out var ownerPid);
        var receiverThread = GetWindowThreadProcessId(receiver, out var receiverPid);
        if (ownerThread == 0 || receiverThread == 0 || ownerPid != (uint)pid || receiverPid != ownerPid || !holds()) return Fail();
        bool Emit(DragInput input) => SendDragInput(1, in input, size) == 1;
        var edges = new DragEdges((key, up) => Guard(Emit(Key(key, up)), DragVeto.KeyUp),
            up => Guard(Emit(Mouse(up ? LeftUp : LeftDown)), DragVeto.ButtonUp));
        bool PinnedOwner() => !ownerProcess.HasExited && ownerThread != 0 &&
            GetWindowThreadProcessId(hwnd, out var liveOwner) == ownerThread && liveOwner == (uint)pid &&
            GetWindowThreadProcessId(receiver, out var liveReceiver) == receiverThread && liveReceiver == liveOwner &&
            GetAncestor(receiver, 2) == hwnd && IsWindowVisible(hwnd);
        bool ActiveRecipient() => edges.ButtonOwed ? PinnedOwner() : holds();
        bool SameWindow() => ActiveRecipient() && GetWindowRect(hwnd, out var live) && live == bounds && Desktop.Read() == desktop &&
            GetClientRect(receiver, out var area) && area == client && GetClipCursor(out var restriction) && restriction == clip &&
            (!requireDpi || windowDpi != 0 && receiverDpi != 0 && GetDpiForWindow(hwnd) == windowDpi && GetDpiForWindow(receiver) == receiverDpi);
        bool EndpointsHold() => from?.StillReceives() != false && to?.StillReceives() != false;
        bool Live() => Guard(connected() && InBudget(), DragVeto.Connection) && Guard(SameWindow(), DragVeto.Geometry);
        JsonObject? ObserveGrid() => Live() && observeGrid!() is { Count: 3 } scan && scan.ContainsKey("target") &&
            scan.ContainsKey("scroll_percent") && JsonNode.DeepEquals(scan["grid"], grid!.Observation["grid"]) && Live() ? scan : null;
        var initialScan = grid is null ? null : ObserveGrid();
        var initialTarget = initialScan?["target"] as JsonObject;
        if (grid is not null)
        {
            if (initialScan is null) return Fail();
            if (initialScan["target"] is not null)
            {
                if (ReadHeldGridTarget(grid, initialTarget, fallback: true, grid.Down) is not { } target ||
                    !DestinationAllowed(target.Endpoint.Point) || !Segment(grid.Threshold, target.Endpoint.Point) ||
                    (to = pinGridRow!(target.Endpoint, grid.Grid)) is null) return Fail();
            }
            else if (grid.MaxScrolls == 0 || route.Skip(2).Any(p => !DestinationAllowed(p) || !GridCurrent(p)) ||
                !EdgeAdmitted(grid.Edge(grid.Down)) || grid.ScanBothWays && !EdgeAdmitted(grid.Edge(!grid.Down))) return Fail();
        }
        bool EdgeAdmitted(PhysicalClick edge) => GridCurrent(edge) && Receives(edge) &&
            new[] { edge with { X = edge.X - 1 }, edge with { X = edge.X + 1 } }.All(p =>
                DestinationAllowed(p) && Receives(p) && GridCurrent(p));
        if ((grid is null ? route.AsEnumerable() : route.Take(2)).Any(p => !DestinationAllowed(p)) ||
            !AdmittedRoute() || !Live() || !EndpointsHold()) return Fail();
        var permit = new JsonObject
        {
            ["receiver"] = (long)receiver, ["request"] = drag.Request.DeepClone(),
            ["route"] = shape is null ? RouteJson(route) : WriteSchedule(shape.Points),
        };
        if (grid is not null) permit["initialTarget"] = initialTarget?.DeepClone();
        send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["physicalDrag"] = permit.DeepClone() });
        if (readCommit() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
            !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["physicalDrag"], permit)) return 1;

        bool OtherButtonsFree() => GetAsyncKeyState(2) >= 0 && GetAsyncKeyState(4) >= 0 &&
            GetAsyncKeyState(5) >= 0 && GetAsyncKeyState(6) >= 0;

        bool ModifiersMatch(Modifier? arriving = null)
        {
            foreach (var modifier in PhysicalModifiers)
            {
                if (modifier == arriving) continue;
                if ((GetAsyncKeyState((ushort)modifier) < 0) != edges.KeyOwed((ushort)modifier)) return false;
            }
            return true;
        }
        bool ReadyToPress(Modifier? arriving = null) => GetAsyncKeyState(1) >= 0 && OtherButtonsFree() && ModifiersMatch(arriving) &&
            (shape?.Escape != true && grid is null || GetAsyncKeyState(EscapeKey) >= 0);
        bool InFront() => GetForegroundWindow() == hwnd && GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid;
        if (!Live() || !EndpointsHold() || !AdmittedRoute() || !ReadyToPress()) return Fail();
        var foreground = GetForegroundWindow();
        if (foreground != hwnd)
        {
            if (!prepareActivation() || !Live() || !NativeForeground.Activate(hwnd, foreground, attach: true,
                () => GetForegroundWindow() == foreground && Live())) return Fail();
            var settling = Stopwatch.StartNew();
            while (!InFront() && Live() && settling.ElapsedMilliseconds < 750) Thread.Sleep(10);
        }

        bool Gui(out GuiThreadInfo gui)
        {
            gui = new() { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
            return Guard(InFront(), DragVeto.Foreground) && Guard(GetGUIThreadInfo(0, ref gui) && (gui.Flags & 0x1e) == 0, DragVeto.GuiState);
        }
        bool KeysOwned(GuiThreadInfo gui) => gui.Focus != 0 && GetAncestor(gui.Focus, 2) == hwnd &&
            GetWindowThreadProcessId(gui.Focus, out var owner) != 0 && owner == (uint)pid;
        var expected = route[0];
        var clock = Stopwatch.StartNew();
        var timing = shape is null ? null : new ShapedTiming(route.Length);
        bool CursorAt(PhysicalClick point) => GetPhysicalCursorPos(out var current) && current == point;
        nint dragLoop = 0;
        char[]? className = null;
        bool OwnsCapture(GuiThreadInfo gui)
        {
            if (gui.Capture == 0) return true;
            if (!Guard(edges.ButtonOwed, DragVeto.Button)) return false;
            if (gui.Capture == receiver) return true;
            if (!Guard(gui.Active == hwnd, DragVeto.Active) || !Guard(KeysOwned(gui), DragVeto.Focus)) return false;
            var windowThread = GetWindowThreadProcessId(hwnd, out var windowProcess);
            var helperThread = GetWindowThreadProcessId(gui.Capture, out var helperProcess);
            if (!Guard(windowProcess == (uint)pid, DragVeto.WindowOwner)) return false;
            className ??= new char[64];
            int length = GetClassNameW(gui.Capture, className, className.Length);
            if (!IsOwnedDragLoop(dragLoop, gui.Capture, windowThread, windowProcess, helperThread, helperProcess,
                IsWindowVisible(gui.Capture), className, length))
                return Guard(false, dragLoop != 0 && dragLoop != gui.Capture ? DragVeto.CaptureWindow :
                    windowThread != helperThread ? DragVeto.CaptureThread : windowProcess != helperProcess ? DragVeto.CaptureProcess :
                    IsWindowVisible(gui.Capture) ? DragVeto.Visibility : DragVeto.CaptureClass);
            dragLoop = gui.Capture;
            return true;
        }
        bool MouseOwned(GuiThreadInfo gui) => Guard(CursorAt(expected), DragVeto.Cursor) && Receives(expected) && OwnsCapture(gui);
        bool Move(PhysicalClick point)
        {
            if (!connected() || !InBudget() || !Emit(desktop.Move(point)!.Value)) return false;
            edges.Sent = true;
            expected = point;
            return AwaitState(() => CursorAt(point), connected);
        }
        bool PauseUntil(long due, Func<bool> safe)
        {
            while (clock.ElapsedMilliseconds < due)
            {
                if (!safe()) return false;
                Thread.Sleep((int)Math.Clamp(due - clock.ElapsedMilliseconds, 1, 10));
            }
            return safe();
        }
        bool HeldInputsMatch() => Guard(GetAsyncKeyState(1) < 0 && OtherButtonsFree() && ModifiersMatch(), DragVeto.Inputs);
        bool MoveAlongSegment(PhysicalClick next, bool last) => Segment(expected, next) &&
            (!last || to?.StillReceives() != false) && Live() && Gui(out var info) && MouseOwned(info) && HeldInputsMatch() && Move(next);
        bool OwnedHold() => Live() && Gui(out var info) && MouseOwned(info) && HeldInputsMatch() &&
            (drag.Modifiers.Length == 0 && shape?.Escape != true && grid is null || KeysOwned(info));
        bool OwnsCancellation() => PinnedOwner() && Gui(out var info) && MouseOwned(info) && KeysOwned(info) && HeldInputsMatch();
        bool CancelAndRelease()
        {
            releasing = true;
            bool LoopExited() => Gui(out var info) && info.Capture == 0;
            bool ReceiverCancelled() => dragLoop == 0 || AwaitState(LoopExited, OwnsCancellation);
            var start = clock.ElapsedMilliseconds;
            if (!CancelBeforeRelease(edges, OwnsCancellation, EscapeDown, ReceiverCancelled)) return false;
            if (!PauseUntil(start + shape!.SettleMs, OwnsCancellation)) return false;
            timing!.Settle = clock.ElapsedMilliseconds - start;
            return !EscapeDown() && (dragLoop == 0 || LoopExited()) && ReleaseOwned(mouse: true);
        }
        bool WaitHeldPoint(int holdMs)
        {
            var end = clock.ElapsedMilliseconds + holdMs;
            // A held waypoint stays inside its admitted pixel. Drift to an adjacent pixel is not permitted.
            for (long pulse = end - holdMs + 100; pulse < end; pulse += 100)
                if (!PauseUntil(pulse, OwnedHold) || !Move(expected)) return false;
            return PauseUntil(end, OwnedHold);
        }
        var heldRoute = grid is null ? null : new JsonArray(Position(route[0]));
        var edgeReads = grid is null ? null : new JsonArray();
        var resolvedDown = grid?.Down ?? false;
        HeldGridTarget? finalTarget = null;
        PinnedElement? finalPin = null;
        var dropped = false;
        bool CanDropHeldGrid() => finalPin is not null && OwnedHold() && finalPin.StillReceives() &&
            GridCurrent(expected) && OwnedHold() && GetAsyncKeyState(EscapeKey) >= 0;
        bool FollowHeldGrid(HeldGridGesture gesture)
        {
            bool Dwell(int ms) => PauseUntil(clock.ElapsedMilliseconds + ms, OwnedHold);
            bool MoveHeld(PhysicalClick point)
            {
                if (!OwnedHold() || !GridCurrent(expected) || !DestinationAllowed(point) || !GridCurrent(point) ||
                    !MoveAlongSegment(point, last: false) || !OwnedHold() || !GridCurrent(expected)) return false;
                heldRoute!.Add(Position(point));
                return true;
            }
            if (!AwaitState(HeldInputsMatch, () => Live() && Gui(out var info) && MouseOwned(info)) ||
                !Dwell(GridDragGeometry.PointerDownSettleMs) || !MoveHeld(gesture.Threshold) ||
                !Dwell(GridDragGeometry.ThresholdMoveSettleMs)) return false;
            var alreadyVisible = initialTarget is not null;
            var target = initialTarget;
            if (!alreadyVisible)
            {
                if (!ScanEdge(gesture.Down, out target)) return false;
                if (target is null && gesture.ScanBothWays && !ScanEdge(!gesture.Down, out target)) return false;
                if (target is null || !MoveHeld(gesture.Neutral) || !Dwell(gesture.HoldMs) ||
                    ObserveGrid()?["target"] is not JsonObject stabilized || !SameRow(target, stabilized)) return false;
                target = stabilized;
            }
            if (ReadHeldGridTarget(gesture, target, alreadyVisible, resolvedDown) is not { } resolved ||
                (finalPin = alreadyVisible ? to : pinGridRow!(resolved.Endpoint, gesture.Grid)) is null ||
                !MoveHeld(resolved.Endpoint.Point) || !Dwell(gesture.FinalHoldMs) ||
                ObserveGrid()?["target"] is not JsonObject confirmed || !JsonNode.DeepEquals(resolved.Witness, confirmed)) return false;
            if (!CanDropHeldGrid()) return false;
            finalTarget = resolved;
            return true;

            bool ScanEdge(bool down, out JsonObject? discovered)
            {
                discovered = null;
                resolvedDown = down;
                var edge = gesture.Edge(down);
                if (!EdgeAdmitted(edge) || !MoveHeld(edge)) return false;
                for (int step = 0; ; step++)
                {
                    if (!OwnedHold() || !GridCurrent(expected) || ObserveGrid() is not { } scan || !OwnedHold()) return false;
                    var observed = scan["target"] as JsonObject;
                    edgeReads!.Add(new JsonObject
                    {
                        ["phase"] = down ? "held_drag_edge_down" : "held_drag_edge_up", ["step"] = step,
                        ["scroll_percent"] = scan["scroll_percent"]?.DeepClone(),
                        ["resolved_row"] = observed?["resolved_row"]?.DeepClone(),
                    });
                    if (ReadHeldGridTarget(gesture, observed, fallback: false, down) is not null)
                    {
                        discovered = observed;
                        return true;
                    }
                    if (step == gesture.MaxScrolls) return true;
                    var start = clock.ElapsedMilliseconds;
                    int offset = 1;
                    for (var pulse = GridDragGeometry.EdgeHoldPulseMs; pulse < gesture.HoldMs; pulse += GridDragGeometry.EdgeHoldPulseMs)
                    {
                        if (!PauseUntil(start + pulse, OwnedHold) || !MoveHeld(edge with { X = edge.X + offset })) return false;
                        offset = -offset;
                    }
                    if (!PauseUntil(start + gesture.HoldMs, OwnedHold) || !MoveHeld(edge)) return false;
                }
            }

            static bool SameRow(JsonObject observed, JsonObject current) =>
                JsonNode.DeepEquals(observed["element"]?["runtimeId"], current["element"]?["runtimeId"]) &&
                JsonNode.DeepEquals(observed["resolved_row"]?["row_index"], current["resolved_row"]?["row_index"]) &&
                JsonNode.DeepEquals(observed["resolved_row"]?["identity"], current["resolved_row"]?["identity"]);
        }
        bool FollowShape(ShapedGesture gesture, ShapedTiming measured)
        {
            if (!AwaitState(HeldInputsMatch, () => Live() && Gui(out var info) && MouseOwned(info))) return false;
            for (int i = 0; i < gesture.Points.Length; i++)
            {
                var waypoint = gesture.Points[i];
                if (i != 0)
                {
                    var start = clock.ElapsedMilliseconds;
                    var due = start + waypoint.ElapsedMs - gesture.Points[i - 1].ElapsedMs;
                    if (!PauseUntil(due, OwnedHold) || !MoveAlongSegment(waypoint.Point, i == route.Length - 1)) return false;
                    measured.Travel[i] = clock.ElapsedMilliseconds - start;
                }
                var holdStart = clock.ElapsedMilliseconds;
                if (!WaitHeldPoint(waypoint.HoldMs)) return false;
                measured.Holds[i] = clock.ElapsedMilliseconds - holdStart;
            }
            var final = clock.ElapsedMilliseconds;
            if (!PauseUntil(final + gesture.FinalDelayMs, OwnedHold)) return false;
            measured.FinalDelay = clock.ElapsedMilliseconds - final;
            if (gesture.Escape) return true;
            if (!Guard(to?.StillReceives() != false, DragVeto.Endpoint)) return false;
            var settle = clock.ElapsedMilliseconds;
            if (!PauseUntil(settle + gesture.SettleMs, OwnedHold)) return false;
            measured.Settle = clock.ElapsedMilliseconds - settle;
            return true;
        }
        bool DispatchDrag()
        {
            if (!Live() || !EndpointsHold() || !AdmittedRoute() || !Gui(out var gui) || gui.Capture != 0 || !ReadyToPress() ||
                (drag.Modifiers.Length != 0 || shape?.Escape == true || grid is not null) && !KeysOwned(gui) || !Move(expected)) return false;
            foreach (var modifier in drag.Modifiers)
            {
                if (!Live() || !Gui(out gui) || !MouseOwned(gui) || !KeysOwned(gui) || !ReadyToPress() ||
                    !edges.PressKey((ushort)modifier)) return false;
                if (!AwaitState(() => GetAsyncKeyState((ushort)modifier) < 0, () => connected() && ReadyToPress(modifier))) return false;
            }
            if (!Live() || from?.StillReceives() == false || !Gui(out gui) || !MouseOwned(gui) || !ReadyToPress() ||
                !edges.PressButton()) return false;
            if (grid is not null) return FollowHeldGrid(grid);
            if (shape is not null) return FollowShape(shape, timing!);
            var pressed = clock.ElapsedMilliseconds;
            for (int i = 1; i < route.Length; i++)
            {
                var due = pressed + Math.Max(i * 8L, (long)drag.Duration * i / (route.Length - 1));
                if (!PauseUntil(due, connected) || !MoveAlongSegment(route[i], i == route.Length - 1)) return false;
            }
            return PauseUntil(clock.ElapsedMilliseconds + 20, connected) && Live() && to?.StillReceives() != false &&
                Gui(out gui) && MouseOwned(gui) && HeldInputsMatch();
        }
        // A closed pipe stops the gesture. Owed ups can still go to the original, current recipient only.
        bool ReleaseOwned(bool mouse)
        {
            releasing = true;
            if (!Guard(PinnedOwner(), DragVeto.Session) || !Gui(out var info)) return false;
            if (!mouse) return Guard(KeysOwned(info), DragVeto.Focus);
            if (info.Capture == receiver) return true;
            if (info.Capture != 0) return MouseOwned(info);
            return Guard(GetPhysicalCursorPos(out var point), DragVeto.Cursor) && Receives(point);
        }
        bool OwnsHeldAbort() => SameWindow() && Gui(out var info) && MouseOwned(info) && KeysOwned(info) &&
            HeldInputsMatch() && GridCurrent(expected) && SameWindow() && Gui(out info) && MouseOwned(info) && KeysOwned(info) && HeldInputsMatch();
        bool EscapeDown() => GetAsyncKeyState(EscapeKey) < 0;
        bool ReleaseHeldButton()
        {
            releasing = true;
            return PermitHeldButtonRelease(edges, () => finalTarget is not null && CanDropHeldGrid(),
                OwnsHeldAbort, EscapeDown, out dropped);
        }
        bool ReleaseReadback()
        {
            if (!requireDpi) return true;
            releasing = true;
            return Guard(AwaitState(() => GetAsyncKeyState(1) >= 0 && OtherButtonsFree() &&
                PhysicalModifiers.All(key => GetAsyncKeyState((ushort)key) >= 0) &&
                (shape?.Escape != true && grid is null || !EscapeDown()), () => !ownerProcess.HasExited && InFront()),
                DragVeto.Readback);
        }
        bool ReleaseButton() => grid is not null ? ReleaseHeldButton() :
            shape?.Escape == true ? CancelAndRelease() : ReleaseOwned(mouse: true);
        var status = FinishDrag(edges, DispatchDrag, ReleaseButton,
            () => ReleaseOwned(mouse: false), ReleaseReadback, out var released);
        if (!connected()) return 0;
        if (status == "failed") return Fail();
        bool CaptureReleased() => Gui(out var info) && info.Capture == 0;
        if (grid is not null)
        {
            if (status == "complete" && dropped && finalTarget is { } final && AwaitState(CaptureReleased, Live) && Live() &&
                CaptureReleased() && CursorAt(expected) && Receives(expected))
                send(new JsonObject { ["status"] = "complete", ["data"] = CompleteHeldGridDrag(drag, heldRoute!, final.Witness,
                    initialTarget is not null, resolvedDown, edgeReads!, clock.ElapsedMilliseconds) });
            else send(Uncertain(released));
            return 0;
        }
        if (status == "complete" && shape is null)
        {
            send(new JsonObject { ["status"] = "complete", ["data"] = DragCompleted(route, clock.ElapsedMilliseconds) });
            return 0;
        }
        if (status == "complete" && shape is not null && AwaitState(CaptureReleased, Live) && Live() && CaptureReleased() &&
            GetPhysicalCursorPos(out var pointer) && pointer == shape.To.Point && Receives(pointer))
        {
            var execution = new JsonObject
            {
                ["outcome"] = shape.Escape ? "aborted" : "dropped", ["intent"] = drag.Request["shape"]!.DeepClone(),
                ["travel_ms"] = JsonSerializer.SerializeToNode(timing!.Travel), ["hold_ms"] = JsonSerializer.SerializeToNode(timing.Holds),
                ["final_delay_ms"] = timing.FinalDelay, ["settle_ms"] = timing.Settle,
            };
            send(new JsonObject { ["status"] = "complete", ["data"] = ShapedDragCompleted(drag, shape, execution, pointer, clock.ElapsedMilliseconds) });
        }
        else send(Uncertain(released));
        return 0;
    }
}
