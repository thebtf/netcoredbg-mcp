using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class NativePhysicalClick
{
    internal const string Tool = "ui_click_at";
    internal const string Schema = """{"properties":{"x":{"title":"X","type":"integer"},"y":{"title":"Y","type":"integer"}},"required":["x","y"],"title":"ui_click_atArguments","type":"object"}""";
    internal const string AnnotatedTool = "ui_click_annotated";
    internal const string AnnotatedSchema = """{"properties":{"element_id":{"title":"Element Id","type":"integer"},"generation":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Generation"}},"required":["element_id"],"title":"ui_click_annotatedArguments","type":"object"}""";
    internal const string Uncertain = "The physical click outcome is unknown; do not automatically retry.";
    internal const string Refused = "The physical click was not dispatched.";
    private const uint LeftDown = 0x0002, LeftUp = 0x0004;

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
    internal readonly record struct WindowRect(int Left, int Top, int Right, int Bottom)
    {
        internal PhysicalClick Center => new((int)(Left + ((long)Right - Left) / 2), (int)(Top + ((long)Bottom - Top) / 2));
        internal bool Contains(PhysicalClick p) => p.X >= Left && p.X < Right && p.Y >= Top && p.Y < Bottom;
    }

    internal sealed record AnnotationClickPermit(long Generation, int ProcessId, long Hwnd, int[] RuntimeId,
        WindowRect Bounds, WindowRect WindowBounds, int Dpi)
    {
        internal static AnnotationClickPermit? Create(WindowAnnotation frame, long generation, WindowAnnotationMark mark) =>
            TryConvert(mark.PhysicalBounds, out var bounds) && TryConvert(frame.WindowBounds, out var window)
                ? new(generation, frame.Target.ProcessId, frame.Hwnd, mark.RuntimeId, bounds, window, frame.Dpi) : null;

        internal JsonObject ToWire(bool stealth)
        {
            var permit = Permit(Bounds.Center, stealth);
            permit["annotation"] = JsonSerializer.SerializeToNode(this);
            return permit;
        }

        private static bool TryConvert(PhysicalAnnotationBounds source, out WindowRect bounds)
        {
            bounds = default;
            static bool ExactInt(double value) => value is >= int.MinValue and <= int.MaxValue && value == Math.Truncate(value);
            if (!ExactInt(source.Left) || !ExactInt(source.Top) || !ExactInt(source.Right) || !ExactInt(source.Bottom) ||
                source.Left >= source.Right || source.Top >= source.Bottom) return false;
            bounds = new((int)source.Left, (int)source.Top, (int)source.Right, (int)source.Bottom);
            return true;
        }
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

    internal static bool TryReadAnnotatedArguments(Dictionary<string, JsonElement> args, out long id, out long? generation)
    {
        id = 0;
        generation = null;
        if (args.Keys.Any(key => key is not ("element_id" or "generation")) ||
            !args.TryGetValue("element_id", out var rawId) || !JsonIntegerInput.TryRead(rawId, out id)) return false;
        if (!args.TryGetValue("generation", out var rawGeneration) || rawGeneration.ValueKind == JsonValueKind.Null) return true;
        if (!JsonIntegerInput.TryRead(rawGeneration, out var value)) return false;
        generation = value;
        return true;
    }

    internal static JsonObject Permit(PhysicalClick click, bool stealth) => new() { ["x"] = click.X, ["y"] = click.Y, ["stealth"] = stealth };

    internal static bool TryReadPermit(JsonNode? node, out PhysicalClick point, out bool stealth, out AnnotationClickPermit? annotation)
    {
        point = default;
        stealth = false;
        annotation = null;
        if (node is not JsonObject { Count: 3 or 4 } value || value["x"] is not JsonValue x || value["y"] is not JsonValue y ||
            value["stealth"] is not JsonValue mode || !x.TryGetValue<int>(out var sx) || !y.TryGetValue<int>(out var sy) ||
            !mode.TryGetValue(out stealth)) return false;
        point = new(sx, sy);
        if (value.Count == 3) return true;
        if (value["annotation"] is not JsonObject { Count: 7 } payload) return false;
        try { annotation = payload.Deserialize<AnnotationClickPermit>(); }
        catch (JsonException) { return false; }
        return annotation is { Generation: > 0, ProcessId: > 0, Hwnd: > 0, Dpi: > 0, RuntimeId.Length: > 0 and <= 64 } &&
            annotation.Bounds.Center == point && annotation.Bounds.Contains(point) && annotation.WindowBounds.Contains(point);
    }

    private static JsonObject Position(PhysicalClick point) => new() { ["x"] = point.X, ["y"] = point.Y };
    internal static JsonObject Completed(PhysicalClick point) => new() { ["clicked"] = true, ["position"] = Position(point) };
    internal static bool IsReport(JsonObject request, JsonObject data) => TryReadPermit(request["physicalClick"], out var point, out _, out _) &&
        JsonNode.DeepEquals(Completed(point), data);

    internal static JsonObject Dispatch(PhysicalClick point, Func<bool> admit, Func<uint> batch, Func<bool> release)
    {
        if (!admit()) return Failed(Refused);
        return batch() switch
        {
            0 => Failed("Windows did not accept any physical click packets."),
            2 => new JsonObject { ["status"] = "complete", ["data"] = Completed(point) },
            1 => new JsonObject { ["status"] = "unknown", ["releaseAccepted"] = release() },
            _ => new JsonObject { ["status"] = "unknown" },
        };
    }

    private static JsonObject Failed(string reason) => new() { ["status"] = "failed", ["message"] = reason };

    internal readonly record struct AnnotationDispatch(JsonObject Permit, WindowRect WindowBounds, Func<bool> Matches);

    internal static int Exchange(PhysicalClick point, bool stealth, nint hwnd, int pid, JsonObject window,
        Func<bool> holds, Func<bool> prepareActivation, Action<JsonObject> send, Func<JsonObject?> readCommit, Func<bool> connected,
        AnnotationDispatch? annotation = null)
    {
        int Fail(string reason) { send(Failed(reason)); return 0; }
        var oldDpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (oldDpi == 0) return Fail("Physical screen coordinates could not be established; no click was dispatched.");
        try
        {
            nint Hit()
            {
                var hit = WindowFromPoint(point);
                return hit != 0 && GetAncestor(hit, 2) == hwnd && GetWindowThreadProcessId(hit, out var owner) != 0 && owner == (uint)pid
                    ? hit : 0;
            }
            if (MonitorFromPoint(point, 0) == 0 || !holds() || !GetWindowRect(hwnd, out var bounds))
                return Fail("The physical point does not identify a visible receiver in the original window.");
            bool Uncovered()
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
            var receiver = Hit();
            if (receiver == 0 || !bounds.Contains(point) || !Uncovered())
                return Fail("The physical point does not identify a visible receiver in the original window.");
            if (annotation is { } guard && (guard.WindowBounds != bounds || !guard.Matches()))
                return Fail("The annotated mark or its receiver changed; no click was dispatched.");
            var permit = annotation?.Permit ?? Permit(point, stealth);
            send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["physicalClick"] = permit.DeepClone() });
            if (readCommit() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["physicalClick"], permit)) return 1;

            bool BeforeInput() => connected() && holds() && GetWindowRect(hwnd, out var live) && live == bounds &&
                Uncovered() && Hit() == receiver && GetAsyncKeyState(1) >= 0;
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
                if (annotation?.Matches() == false || !BeforeInput() || !InFront() || !SetPhysicalCursorPos(point.X, point.Y)) return Failed(Refused);
                var input = new[] { Packet(LeftDown), Packet(LeftUp) };
                var release = new[] { Packet(LeftUp) };
                var size = Marshal.SizeOf<MouseInput>();
                return Dispatch(point, () =>
                {
                    if (annotation?.Matches() == false || !BeforeInput()) return false;
                    var gui = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
                    // Foreground alone does not rule out mouse capture or a system menu.
                    return GetGUIThreadInfo(0, ref gui) && gui.Capture == 0 && (gui.Flags & 0x1e) == 0 &&
                        GetPhysicalCursorPos(out var current) && current == point && Hit() == receiver && InFront() &&
                        GetAsyncKeyState(1) >= 0 && connected();
                }, () => SendInput(2, input, size), () => SendInput(1, release, size) == 1);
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
