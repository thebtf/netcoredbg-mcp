using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativePhysicalClick
{
    internal const string Tool = "ui_click_at";
    internal const string Schema = """{"properties":{"x":{"title":"X","type":"integer"},"y":{"title":"Y","type":"integer"}},"required":["x","y"],"title":"ui_click_atArguments","type":"object"}""";
    internal const string Uncertain = "The physical click outcome is unknown; do not automatically retry.";
    internal const string Refused = "The physical click was not dispatched.";
    internal const string RightTool = "ui_right_click", DoubleTool = "ui_double_click";
    private const uint LeftDown = 0x0002, LeftUp = 0x0004, RightDown = 0x0008, RightUp = 0x0010;

    internal enum Gesture { Right, Double }
    internal abstract record Intent;
    internal sealed record CoordinateLeft(PhysicalClick Point, bool Stealth) : Intent;
    internal sealed record ElementGesture(Gesture Kind, Selector Criteria, CachePin? Cache) : Intent;
    internal sealed record CachePin(NativeGestureObservation.Bounds Bounds, int[] RuntimeId);
    internal sealed record Selector(string? AutomationId, string? Name, string? ControlType, string? RootId, string? XPath);
    internal sealed record PinnedElement(PhysicalClick Point, int[] RuntimeId, Func<bool> StillReceives);

    internal static bool IsTool(string? tool) => tool is Tool or RightTool or DoubleTool or DragTool;
    internal static bool IsGesture(string? tool) => tool is RightTool or DoubleTool;
    internal static string RequestKey(string? tool) => tool switch { Tool => "physicalClick", DragTool => "dragRequest", _ => "gestureSelector" };
    internal static string GestureSchema(string tool) => $$$"""{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"{{{tool}}}Arguments","type":"object"}""";

    internal static Intent? ReadIntent(string? tool, JsonObject args)
    {
        if (tool == Tool) return TryReadPermit(args, out var point, out var stealth) ? new CoordinateLeft(point, stealth) : null;
        if (tool == DragTool) return ReadDrag(args);
        if (!IsGesture(tool) || args.Count != 2 || args["selector"] is not JsonObject selector ||
            !args.ContainsKey("cache") || !NativeControlFocus.Fits(selector)) return null;
        string? Read(string key) => (string?)selector[key] is { Length: > 0 } text ? text : null;
        var criteria = new Selector(Read("automation_id"), Read("name"), Read("control_type"), Read("root_id"), Read("xpath"));
        CachePin? cache = null;
        if (args["cache"] is { } entry)
        {
            if (criteria is not { AutomationId: not null, Name: null, ControlType: null, RootId: null, XPath: null } ||
                !NativeGestureObservation.TryRead(entry, out var bounds, out var ids)) return null;
            cache = new CachePin(bounds, ids);
        }
        return new ElementGesture(tool == RightTool ? Gesture.Right : Gesture.Double, criteria, cache);
    }

    internal static string StealthRefusal(string tool) =>
        $"{tool[3..]} is not available in stealth mode because it requires coordinate mouse input. Use ui_click with automationId or ui_bring_to_front first.";

    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct PhysicalClick(int X, int Y);

    [StructLayout(LayoutKind.Sequential)]
    private struct MouseInput
    {
        internal uint Type;
        internal MousePacket Packet;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MousePacket
    {
        internal int Dx, Dy;
        internal uint Data, Flags, Time;
        internal UIntPtr ExtraInfo;
    }

    [StructLayout(LayoutKind.Sequential)]
    private readonly record struct WindowRect(int Left, int Top, int Right, int Bottom)
    {
        internal bool Contains(PhysicalClick p) => p.X >= Left && p.X < Right && p.Y >= Top && p.Y < Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct GuiThreadInfo
    {
        internal uint Size, Flags;
        internal nint Active, Focus, Capture, MenuOwner, MoveSize, Caret;
        internal int Left, Top, Right, Bottom;
    }

    [DllImport("user32.dll")] private static extern nint SetThreadDpiAwarenessContext(nint context);
    [DllImport("user32.dll")] private static extern nint MonitorFromPoint(PhysicalClick point, uint flags);
    [DllImport("user32.dll")] private static extern nint WindowFromPoint(PhysicalClick point);
    [DllImport("user32.dll")] private static extern nint GetTopWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern nint GetWindow(nint hwnd, uint command);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(nint hwnd);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(nint hwnd, out WindowRect rect);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(nint hwnd, uint attr, out uint value, uint size);
    [DllImport("user32.dll")] private static extern nint GetAncestor(nint hwnd, uint flags);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(nint hwnd, out uint pid);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] private static extern bool SetPhysicalCursorPos(int x, int y);
    [DllImport("user32.dll")] private static extern bool GetPhysicalCursorPos(out PhysicalClick point);
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, [In] MouseInput[] inputs, int size);
    [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint source, uint target, bool attach);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();

    internal static bool TryReadArguments(Dictionary<string, JsonElement> args, out PhysicalClick point)
    {
        point = default;
        if (args.Count != 2 || !args.TryGetValue("x", out var x) || !args.TryGetValue("y", out var y) ||
            x.ValueKind != JsonValueKind.Number || y.ValueKind != JsonValueKind.Number || !x.TryGetInt32(out var sx) || !y.TryGetInt32(out var sy)) return false;
        point = new(sx, sy);
        return true;
    }

    internal static JsonObject Permit(PhysicalClick click, bool stealth) => new() { ["x"] = click.X, ["y"] = click.Y, ["stealth"] = stealth };

    internal static bool TryReadPermit(JsonNode? node, out PhysicalClick point, out bool stealth)
    {
        point = default;
        stealth = false;
        if (node is not JsonObject { Count: 3 } value || value["x"] is not JsonValue x || value["y"] is not JsonValue y ||
            value["stealth"] is not JsonValue mode || !x.TryGetValue<int>(out var sx) || !y.TryGetValue<int>(out var sy) ||
            !mode.TryGetValue(out stealth)) return false;
        point = new(sx, sy);
        return true;
    }

    private static JsonObject Position(PhysicalClick point) => new() { ["x"] = point.X, ["y"] = point.Y };
    internal static JsonObject Completed(PhysicalClick point) => new() { ["clicked"] = true, ["position"] = Position(point) };
    private static JsonObject Completed(ElementGesture gesture, PhysicalClick point)
    {
        var data = new JsonObject
        {
            [gesture.Kind == Gesture.Right ? "right_clicked" : "double_clicked"] = true,
            ["method"] = gesture.Cache is null ? "element_search" : "cache",
        };
        if (gesture.Cache is not null) data["position"] = Position(point);
        return data;
    }

    internal static bool MatchesPrepared(JsonObject request, JsonObject ready)
    {
        var tool = (string?)request["tool"];
        if (tool == Tool) return JsonNode.DeepEquals(request["physicalClick"], ready["physicalClick"]);
        if (tool == DragTool) return MatchesDragPrepared(request, ready);
        if (request["gestureSelector"] is not JsonObject args || ReadIntent(tool, args) is not ElementGesture gesture ||
            ready["physicalGesture"] is not JsonObject { Count: 5 } target || (string?)target["tool"] != tool ||
            target["x"] is not JsonValue x || !x.TryGetValue<int>(out var sx) || target["y"] is not JsonValue y || !y.TryGetValue<int>(out var sy) ||
            target["receiver"] is not JsonValue receiver || !receiver.TryGetValue<long>(out var hwnd) || hwnd == 0 ||
            target["elementRuntimeId"] is not JsonArray { Count: >= 1 and <= 64 } ids ||
            ids.Any(id => id is not JsonValue value || !value.TryGetValue<int>(out _))) return false;
        return gesture.Cache is not { } cache || cache.Bounds.CacheCenter == (sx, sy) &&
            NativeUiActionContract.MatchesPreparedRuntimeId(target["elementRuntimeId"], cache.RuntimeId);
    }

    internal static string PreparedKey(string? tool) => tool switch { Tool => "physicalClick", DragTool => "physicalDrag", _ => "physicalGesture" };

    internal static bool IsReport(JsonObject request, JsonObject data)
    {
        var tool = (string?)request["tool"];
        if (tool == Tool) return TryReadPermit(request["physicalClick"], out var point, out _) && JsonNode.DeepEquals(Completed(point), data);
        if (tool == DragTool) return IsDragReport(request, data);
        if (request["gestureSelector"] is not JsonObject args || ReadIntent(tool, args) is not ElementGesture gesture) return false;
        var (x, y) = gesture.Cache?.Bounds.CacheCenter ?? default;
        return JsonNode.DeepEquals(Completed(gesture, new PhysicalClick(x, y)), data);
    }

    internal static JsonObject Dispatch(uint count, Func<bool> admit, Func<uint> batch, Func<bool> release, Func<JsonObject> complete)
    {
        if (!admit()) return Failed(Refused);
        var accepted = batch();
        if (accepted == 0) return Failed("Windows did not accept any physical click packets.");
        if (accepted == count) return new JsonObject { ["status"] = "complete", ["data"] = complete() };
        var result = new JsonObject { ["status"] = "unknown" };
        if (accepted < count && (accepted & 1) != 0) result["releaseAccepted"] = release();
        return result;
    }

    private static JsonObject Failed(string reason) => new() { ["status"] = "failed", ["message"] = reason };

    internal static int Exchange(Intent intent, Func<Selector, CachePin?, PinnedElement?> pinElement, nint hwnd, int pid, JsonObject window,
        Func<bool> holds, Func<bool> prepareActivation, Action<JsonObject> send, Func<JsonObject?> readCommit, Func<bool> connected)
    {
        int Fail(string reason) { send(Failed(reason)); return 0; }
        var oldDpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (oldDpi == 0) return Fail("Physical screen coordinates could not be established; no pointer input was dispatched.");
        try
        {
            if (intent is Drag drag) return ExchangeDrag(drag, pinElement, hwnd, pid, window, holds, prepareActivation, send, readCommit, connected);
            var gesture = intent as ElementGesture;
            var pinned = gesture is null ? null : pinElement(gesture.Criteria, gesture.Cache);
            if (gesture is not null && pinned is null) return 0;
            var point = intent is CoordinateLeft coordinate ? coordinate.Point : pinned!.Point;
            var stealth = intent is CoordinateLeft { Stealth: true };
            nint Hit() => OwnedHit(hwnd, pid, point);
            if (MonitorFromPoint(point, 0) == 0 || !holds() || !GetWindowRect(hwnd, out var bounds))
                return Fail("The physical point does not identify a visible receiver in the original window.");
            bool PointUncovered() => Uncovered(hwnd, point);
            var receiver = Hit();
            if (receiver == 0 || !bounds.Contains(point) || !PointUncovered() || pinned?.StillReceives() == false)
                return Fail("The physical point does not identify a visible receiver in the original window.");
            var tool = gesture is null ? Tool : gesture.Kind == Gesture.Right ? RightTool : DoubleTool;
            var key = PreparedKey(tool);
            var permit = pinned is null ? Permit(point, stealth) : new JsonObject
            {
                ["tool"] = tool, ["x"] = point.X, ["y"] = point.Y, ["receiver"] = (long)receiver,
                ["elementRuntimeId"] = JsonSerializer.SerializeToNode(pinned.RuntimeId),
            };
            send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), [key] = permit.DeepClone() });
            if (readCommit() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit[key], permit)) return 1;

            bool ButtonsFree() => GetAsyncKeyState(1) >= 0 && (gesture is null || GetAsyncKeyState(2) >= 0);
            bool BeforeInput() => connected() && holds() && pinned?.StillReceives() != false &&
                GetWindowRect(hwnd, out var live) && live == bounds && PointUncovered() && Hit() == receiver && ButtonsFree();
            if (!BeforeInput()) return Fail(Refused);
            var foreground = GetForegroundWindow();
            bool flash = stealth && foreground != hwnd;
            using var prior = flash ? NativeForeground.PinnedForeground.TryCapture() : null;
            if (flash && (prior is null || !prior.IsCurrentForeground(foreground)))
                return Fail("The previous foreground window could not be pinned; no click was dispatched.");
            var requested = false;
            JsonObject Apply()
            {
                if (foreground != hwnd)
                {
                    if (!prepareActivation() || !BeforeInput() || GetForegroundWindow() != foreground ||
                        prior is not null && !prior.IsCurrentForeground(foreground)) return Failed(Refused);
                    requested = Activate(hwnd, foreground, attach: !stealth, () =>
                        GetForegroundWindow() == foreground && GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid && connected());
                    if (!requested) return Failed(Refused);
                    var settle = Stopwatch.StartNew();
                    while (GetForegroundWindow() != hwnd && BeforeInput() && settle.ElapsedMilliseconds < 750)
                        Thread.Sleep(10);
                }
                bool InFront() => GetForegroundWindow() == hwnd && GetWindowThreadProcessId(hwnd, out var owned) != 0 && owned == (uint)pid;
                if (!BeforeInput() || !InFront() || !SetPhysicalCursorPos(point.X, point.Y)) return Failed(Refused);
                var down = gesture?.Kind == Gesture.Right ? RightDown : LeftDown;
                var up = gesture?.Kind == Gesture.Right ? RightUp : LeftUp;
                MouseInput[] input = gesture?.Kind == Gesture.Double
                    ? [Packet(down), Packet(up), Packet(down), Packet(up)] : [Packet(down), Packet(up)];
                var count = (uint)input.Length;
                var size = Marshal.SizeOf<MouseInput>();
                return Dispatch(count, () =>
                {
                    if (!BeforeInput()) return false;
                    var gui = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
                    // Foreground alone does not rule out mouse capture or a system menu.
                    return GetGUIThreadInfo(0, ref gui) && gui.Capture == 0 && (gui.Flags & 0x1e) == 0 &&
                        GetPhysicalCursorPos(out var current) && current == point && Hit() == receiver && InFront() &&
                        ButtonsFree() && connected();
                }, () => SendInput(count, input, size), () => SendInput(1, [Packet(up)], size) == 1,
                    () => gesture is null ? Completed(point) : Completed(gesture, point));
            }
            JsonObject result;
            try
            {
                result = Apply();
                // Let the queued batch settle before voluntarily changing foreground. This is not a delivery receipt.
                if (flash && (string?)result["status"] is "complete" or "unknown") Thread.Sleep(30);
            }
            finally
            {
                if (requested && prior is not null)
                    prior.RestoreFlashFrom(hwnd, pid, holds, (destination, current) => Activate(destination, hwnd, attach: true, current));
            }
            send(result);
            return 0;
        }
        finally { _ = SetThreadDpiAwarenessContext(oldDpi); }
    }

    private static nint OwnedHit(nint hwnd, int pid, PhysicalClick point)
    {
        var hit = WindowFromPoint(point);
        return hit != 0 && GetAncestor(hit, 2) == hwnd && GetWindowThreadProcessId(hit, out var owner) != 0 && owner == (uint)pid
            ? hit : 0;
    }

    private static bool Uncovered(nint hwnd, PhysicalClick point)
    {
        // WindowFromPoint skips disabled windows. A visible cover still invalidates the permit.
        var above = GetTopWindow(0);
        for (int visited = 0; above != 0 && above != hwnd && visited < 1024; visited++, above = GetWindow(above, 2))
        {
            if (IsWindowVisible(above) && GetWindowRect(above, out var rect) && rect.Contains(point) &&
                (DwmGetWindowAttribute(above, 14, out uint cloaked, sizeof(uint)) != 0 || cloaked == 0)) return false;
        }
        return above == hwnd;
    }

    private static MouseInput Packet(uint flags) => new() { Packet = new() { Flags = flags, ExtraInfo = InputSignature.RunnerInputSignature } };

    private static bool Activate(nint hwnd, nint foreground, bool attach, Func<bool> current)
    {
        bool Request()
        {
            if (!current()) return false;
            _ = SetForegroundWindow(hwnd);
            return true;
        }
        if (!attach) return Request();
        var caller = GetCurrentThreadId();
        var from = GetWindowThreadProcessId(foreground, out _);
        var to = GetWindowThreadProcessId(hwnd, out _);
        var attachedFrom = from != 0 && from != caller && AttachThreadInput(caller, from, true);
        var attachedTo = to != 0 && to != caller && to != from && AttachThreadInput(caller, to, true);
        try { return Request(); }
        finally
        {
            if (attachedTo) _ = AttachThreadInput(caller, to, false);
            if (attachedFrom) _ = AttachThreadInput(caller, from, false);
        }
    }
}
