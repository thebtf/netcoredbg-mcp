using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class NativePhysicalClick
{
    internal const string Tool = "ui_click_at";
    internal const string Schema = """{"properties":{"x":{"title":"X","type":"integer"},"y":{"title":"Y","type":"integer"}},"required":["x","y"],"title":"ui_click_atArguments","type":"object"}""";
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
    internal static bool IsReport(JsonObject request, JsonObject data) => TryReadPermit(request["physicalClick"], out var point, out _) &&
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

    internal static int Exchange(PhysicalClick point, bool stealth, nint hwnd, int pid, JsonObject window,
        Func<bool> holds, Func<bool> prepareActivation, Action<JsonObject> send, Func<JsonObject?> readCommit, Func<bool> connected)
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
            var permit = Permit(point, stealth);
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
                if (!BeforeInput() || !InFront() || !SetPhysicalCursorPos(point.X, point.Y)) return Failed(Refused);
                var input = new[] { Packet(LeftDown), Packet(LeftUp) };
                var release = new[] { Packet(LeftUp) };
                var size = Marshal.SizeOf<MouseInput>();
                return Dispatch(point, () =>
                {
                    if (!BeforeInput()) return false;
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
