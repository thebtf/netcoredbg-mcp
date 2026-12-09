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

    private sealed record DragArguments(DragEndpointArgument From, DragEndpointArgument To, int Duration, Modifier[] Modifiers);
    private sealed record ObservedDragEndpoint(string Id, CachePin Cache);
    private sealed record DragEndpoint(PhysicalClick Point, ObservedDragEndpoint? Observation = null);
    private sealed record Drag(DragEndpoint From, DragEndpoint To, int Duration, Modifier[] Modifiers, JsonObject Request) : Intent;

    internal static int DragDuration(JsonObject args) => (int?)args["speed_ms"] ?? DefaultDragMs;

    internal static bool ValidDragArguments(Dictionary<string, JsonElement> args) =>
        ReadDragArguments(JsonSerializer.SerializeToNode(args)!.AsObject()) is not null;

    private static DragArguments? ReadDragArguments(JsonObject args)
    {
        int duration = DefaultDragMs;
        Modifier[] modifiers = [];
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
                    if (value is not JsonArray keys) return null;
                    var normalized = new List<Modifier>(4);
                    foreach (var candidate in keys)
                    {
                        if (candidate is not JsonValue raw || !raw.TryGetValue<string>(out var name)) return null;
                        Modifier? keyCode = name.Trim().ToLowerInvariant() switch
                        {
                            "ctrl" => Modifier.Ctrl, "shift" => Modifier.Shift, "alt" => Modifier.Alt, "win" => Modifier.Win, _ => null,
                        };
                        if (keyCode is not { } modifier) return null;
                        if (!normalized.Contains(modifier)) normalized.Add(modifier);
                    }
                    modifiers = normalized.ToArray();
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

    private static Drag? ReadDrag(JsonObject input) =>
        input.Count == 3 && input.ContainsKey("fromCache") && input.ContainsKey("toCache") &&
        input["arguments"] is JsonObject args && ReadDragArguments(args) is { } drag ? ResolveDrag(drag, input) : null;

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
        ready["physicalDrag"] is JsonObject { Count: 3 } permit &&
        permit["receiver"] is JsonValue receiver && receiver.TryGetValue<long>(out var native) && native != 0 &&
        JsonNode.DeepEquals(permit["request"], input) && JsonNode.DeepEquals(permit["route"], RouteJson(DragRoute(drag)));

    private static JsonObject DragCompleted(PhysicalClick[] route, long duration) => new()
    {
        ["dragged"] = true, ["x1"] = route[0].X, ["y1"] = route[0].Y, ["x2"] = route[^1].X, ["y2"] = route[^1].Y,
        ["path_points"] = RouteJson(route), ["final_pointer"] = Position(route[^1]), ["steps"] = route.Length - 1, ["duration_ms"] = duration,
    };

    private static bool IsDragReport(JsonObject request, JsonObject data) =>
        request["dragRequest"] is JsonObject input && ReadDrag(input) is { } drag &&
        data["duration_ms"] is JsonValue value && value.TryGetValue<long>(out var ms) && ms >= drag.Duration &&
        JsonNode.DeepEquals(data, DragCompleted(DragRoute(drag), ms));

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

    [DllImport("user32.dll")] private static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll")] private static extern bool GetClipCursor(out WindowRect rect);
    [DllImport("user32.dll")] private static extern bool GetClientRect(nint hwnd, out WindowRect rect);
    [DllImport("user32.dll")] private static extern bool ScreenToClient(nint hwnd, ref PhysicalClick point);
    [DllImport("user32.dll", EntryPoint = "SendInput")] private static extern uint SendDragInput(uint count, in DragInput input, int size);

    private static DragInput Mouse(uint flags, int x = 0, int y = 0) => new()
    {
        Packet = new() { Mouse = new() { Dx = x, Dy = y, Flags = flags, ExtraInfo = InputSignature.RunnerInputSignature } },
    };

    private static DragInput Key(Modifier key, bool up) => new()
    {
        Type = 1,
        Packet = new() { Key = new() { VirtualKey = (ushort)key, Flags = (key == Modifier.Win ? 1u : 0u) | (up ? 2u : 0u),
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

    private static int ExchangeDrag(Drag drag, Func<string?, CachePin?, PinnedElement?> pinElement, nint hwnd, int pid,
        JsonObject window, Func<bool> holds, Func<bool> prepareActivation, Action<JsonObject> send, Func<JsonObject?> readCommit, Func<bool> connected)
    {
        int Fail(string reason = DragRefused) { send(Failed(reason)); return 0; }
        var route = DragRoute(drag);
        if (Distance(route[0], route[^1]) < 5) return Fail("Drag distance is below the WPF drag threshold; use ui_click for a short action.");
        PinnedElement? Pin(DragEndpoint endpoint) => endpoint.Observation is { } observed
            ? pinElement(observed.Id, observed.Cache) : null;
        var from = Pin(drag.From);
        if (drag.From.Observation is not null && from is null) return 0;
        var to = Pin(drag.To);
        if (drag.To.Observation is not null && to is null) return 0;
        if (!holds() || !GetWindowRect(hwnd, out var bounds) || !bounds.Contains(route[0]) || !bounds.Contains(route[^1])) return Fail();
        var desktop = Desktop.Read();
        var receiver = OwnedHit(hwnd, pid, route[0]);
        if (receiver == 0 || !GetClientRect(receiver, out var client) || !GetClipCursor(out var clip)) return Fail();
        bool Receives(PhysicalClick point)
        {
            var local = point;
            return MonitorFromPoint(point, 0) != 0 && OwnedHit(hwnd, pid, point) == receiver && Uncovered(hwnd, point) &&
                ScreenToClient(receiver, ref local) && client.Contains(local);
        }
        bool Segment(PhysicalClick a, PhysicalClick b)
        {
            var pixels = Distance(a, b);
            if (pixels == 0) return Receives(a);
            for (long i = 0; i <= pixels; i++)
                if (!connected() || !Receives(Interpolate(a, b, i, pixels))) return false;
            return true;
        }
        bool AdmittedRoute()
        {
            for (int i = 1; i < route.Length; i++)
                if (!Segment(route[i - 1], route[i])) return false;
            return true;
        }
        bool SameWindow() => holds() && GetWindowRect(hwnd, out var live) && live == bounds && Desktop.Read() == desktop &&
            GetClientRect(receiver, out var area) && area == client && GetClipCursor(out var restriction) && restriction == clip;
        bool EndpointsHold() => from?.StillReceives() != false && to?.StillReceives() != false;
        if (route.Any(p => !clip.Contains(p) || desktop.Move(p) is null) || !AdmittedRoute() || !SameWindow() || !EndpointsHold()) return Fail();
        var permit = new JsonObject { ["receiver"] = (long)receiver, ["request"] = drag.Request.DeepClone(), ["route"] = RouteJson(route) };
        send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["physicalDrag"] = permit.DeepClone() });
        if (readCommit() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
            !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["physicalDrag"], permit)) return 1;

        bool OtherButtonsFree() => GetAsyncKeyState(2) >= 0 && GetAsyncKeyState(4) >= 0 &&
            GetAsyncKeyState(5) >= 0 && GetAsyncKeyState(6) >= 0;
        var modifiersOwed = 0;
        bool ModifiersMatch(Modifier? arriving = null)
        {
            foreach (var modifier in PhysicalModifiers)
            {
                if (modifier == arriving) continue;
                var expectedDown = Array.IndexOf(drag.Modifiers, modifier, 0, modifiersOwed) >= 0;
                if ((GetAsyncKeyState((ushort)modifier) < 0) != expectedDown) return false;
            }
            return true;
        }
        bool ReadyToPress(Modifier? arriving = null) => GetAsyncKeyState(1) >= 0 && OtherButtonsFree() && ModifiersMatch(arriving);
        bool InFront() => GetForegroundWindow() == hwnd && GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid;
        bool Live() => connected() && SameWindow();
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
            return InFront() && GetGUIThreadInfo(0, ref gui) && (gui.Flags & 0x1e) == 0;
        }
        bool KeysOwned(GuiThreadInfo gui) => gui.Focus != 0 && GetAncestor(gui.Focus, 2) == hwnd &&
            GetWindowThreadProcessId(gui.Focus, out var owner) != 0 && owner == (uint)pid;
        var buttonOwed = false;
        var sent = false;
        var complete = false;
        var released = true;
        var expected = route[0];
        var size = Marshal.SizeOf<DragInput>();
        var clock = Stopwatch.StartNew();
        bool Emit(DragInput input)
        {
            if (SendDragInput(1, in input, size) != 1) return false;
            sent = true;
            return true;
        }
        bool CursorAt(PhysicalClick point) => GetPhysicalCursorPos(out var current) && current == point;
        bool MouseOwned(GuiThreadInfo gui) => (gui.Capture == 0 || buttonOwed && gui.Capture == receiver) &&
            CursorAt(expected) && Receives(expected);
        bool PauseUntil(long due)
        {
            while (clock.ElapsedMilliseconds < due)
            {
                if (!connected()) return false;
                Thread.Sleep((int)Math.Clamp(due - clock.ElapsedMilliseconds, 1, 10));
            }
            return connected();
        }
        bool Arrived()
        {
            var settle = Stopwatch.StartNew();
            while (!CursorAt(expected) && connected() && settle.ElapsedMilliseconds < 50) Thread.Sleep(1);
            return CursorAt(expected);
        }
        bool HeldInputsMatch() => GetAsyncKeyState(1) < 0 && OtherButtonsFree() && ModifiersMatch();
        bool DispatchDrag()
        {
            if (!Live() || !EndpointsHold() || !AdmittedRoute() || !Gui(out var gui) || gui.Capture != 0 || !ReadyToPress() ||
                drag.Modifiers.Length != 0 && !KeysOwned(gui) || !Emit(desktop.Move(expected)!.Value) || !Arrived()) return false;
            foreach (var modifier in drag.Modifiers)
            {
                if (!Live() || !Gui(out gui) || !MouseOwned(gui) || !KeysOwned(gui) || !ReadyToPress() ||
                    !Emit(Key(modifier, up: false))) return false;
                modifiersOwed++;
                // SendInput acceptance precedes the asynchronous key state update.
                var settle = Stopwatch.StartNew();
                while (GetAsyncKeyState((ushort)modifier) >= 0)
                {
                    if (settle.ElapsedMilliseconds >= 50 || !connected() || !ReadyToPress(modifier)) return false;
                    Thread.Sleep(1);
                }
            }
            if (!Live() || from?.StillReceives() == false || !Gui(out gui) || !MouseOwned(gui) || !ReadyToPress() ||
                !Emit(Mouse(LeftDown))) return false;
            buttonOwed = true;
            var pressed = clock.ElapsedMilliseconds;
            for (int i = 1; i < route.Length; i++)
            {
                var due = pressed + Math.Max(i * 8L, (long)drag.Duration * i / (route.Length - 1));
                var next = route[i];
                if (!PauseUntil(due) || !Segment(expected, next) || i == route.Length - 1 && to?.StillReceives() == false ||
                    !Live() || !Gui(out gui) || !MouseOwned(gui) || !HeldInputsMatch() ||
                    !Emit(desktop.Move(next)!.Value)) return false;
                expected = next;
                if (!Arrived()) return false;
            }
            return PauseUntil(clock.ElapsedMilliseconds + 20) && Live() && to?.StillReceives() != false &&
                Gui(out gui) && MouseOwned(gui);
        }
        try { complete = DispatchDrag(); }
        catch (Exception error) when (error is COMException or InvalidOperationException or Win32Exception) { complete = false; }
        finally
        {
            // Cancellation stops movement. Releases use a fresh recipient check even if the pipe closed.
            // If foreground/capture was taken over, SendInput cannot release to the original window alone.
            bool ReleaseOwned(bool mouse)
            {
                try
                {
                    return holds() && Gui(out var info) && (mouse
                        ? info.Capture == receiver || info.Capture == 0 && GetPhysicalCursorPos(out var point) && Receives(point)
                        : KeysOwned(info));
                }
                catch (Exception error) when (error is COMException or InvalidOperationException or Win32Exception) { return false; }
            }
            if (buttonOwed)
            {
                released = ReleaseOwned(mouse: true);
                if (released)
                {
                    complete = complete && HeldInputsMatch();
                    released = Emit(Mouse(LeftUp));
                }
            }
            for (int i = modifiersOwed - 1; i >= 0; i--)
                if (!ReleaseOwned(mouse: false) || !Emit(Key(drag.Modifiers[i], up: true))) released = false;
        }
        if (!connected()) return 0;
        if (complete && released)
            send(new JsonObject { ["status"] = "complete", ["data"] = DragCompleted(route, clock.ElapsedMilliseconds) });
        else if (sent)
            send(new JsonObject { ["status"] = "unknown", ["releaseAccepted"] = released });
        else return Fail();
        return 0;
    }
}
