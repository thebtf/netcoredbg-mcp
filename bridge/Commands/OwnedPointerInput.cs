using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class OwnedPointerInput
{
    internal const string Refused = "The physical click was not dispatched.";
    internal enum Gesture { Left, Right, Double }
    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct Point(int X, int Y);
    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct Rect(int Left, int Top, int Right, int Bottom)
    {
        internal bool Contains(Point p) => p.X >= Left && p.X < Right && p.Y >= Top && p.Y < Bottom;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct MouseInput { internal uint Type; internal MousePacket Packet; }
    [StructLayout(LayoutKind.Sequential)]
    internal struct MousePacket
    {
        internal int Dx, Dy;
        internal uint Data, Flags, Time;
        internal UIntPtr ExtraInfo;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct GuiThreadInfo
    {
        internal uint Size, Flags;
        internal nint Active, Focus, Capture, MenuOwner, MoveSize, Caret;
        internal int Left, Top, Right, Bottom;
    }

    [DllImport("user32.dll")] internal static extern nint SetThreadDpiAwarenessContext(nint context);
    [DllImport("user32.dll")] private static extern nint MonitorFromPoint(Point point, uint flags);
    [DllImport("user32.dll")] private static extern nint WindowFromPoint(Point point);
    [DllImport("user32.dll")] private static extern nint GetTopWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern nint GetWindow(nint hwnd, uint command);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(nint hwnd);
    [DllImport("user32.dll")] private static extern bool IsIconic(nint hwnd);
    [DllImport("user32.dll")] private static extern bool GetWindowRect(nint hwnd, out Rect rect);
    [DllImport("dwmapi.dll")] private static extern int DwmGetWindowAttribute(nint hwnd, uint attr, out uint value, uint size);
    [DllImport("user32.dll")] private static extern nint GetAncestor(nint hwnd, uint flags);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(nint hwnd, out uint pid);
    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);
    [DllImport("user32.dll")] private static extern bool SetPhysicalCursorPos(int x, int y);
    [DllImport("user32.dll")] private static extern bool GetPhysicalCursorPos(out Point point);
    [DllImport("user32.dll")] private static extern uint SendInput(uint count, [In] MouseInput[] inputs, int size);
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern bool AttachThreadInput(uint source, uint target, bool attach);
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] internal static extern uint GetDpiForWindow(nint hwnd);

    internal readonly record struct Receiver(nint Hwnd, Rect Bounds);

    internal sealed class Effects
    {
        internal bool ForegroundRequested { get; set; }
        internal bool ForegroundChanged { get; set; }
        internal bool? CursorMoved { get; set; } = false;
        internal bool ButtonsSubmitted { get; set; }
    }

    internal static Receiver? Pin(nint hwnd, int pid, Point point)
    {
        if (MonitorFromPoint(point, 0) == 0 || !IsWindowVisible(hwnd) || IsIconic(hwnd) ||
            !GetWindowRect(hwnd, out var bounds) || !bounds.Contains(point)) return null;
        var hit = OwnedHit(hwnd, pid, point);
        return hit == 0 || !Uncovered(hwnd, point) ? null : new(hit, bounds);
    }

    internal static JsonObject Apply(Gesture gesture, nint hwnd, int pid, Point point, Receiver receiver,
        Func<bool> stillReceives, Func<bool> prepareActivation, Func<bool> connected, Func<JsonObject> complete,
        nint? pinnedForeground = null, Func<nint, bool>? priorCurrent = null, Action? activationRequested = null,
        bool requireBothButtons = true, Effects? effects = null, Func<bool>? restoredStealthCurrent = null)
    {
        bool ButtonsFree() => GetAsyncKeyState(1) >= 0 && (!requireBothButtons || GetAsyncKeyState(2) >= 0);
        bool BeforeInput() => connected() && stillReceives() && Pin(hwnd, pid, point) == receiver && ButtonsFree();
        if (!PrepareForeground(hwnd, pinnedForeground, BeforeInput, GetForegroundWindow, ActivateFrom, restoredStealthCurrent))
            return Failed(Refused);
        if (!BeforeInput() || !InputUncaptured() || !InFront() || !ButtonsFree()) return Failed(Refused);
        Point priorCursor = default;
        if (effects is not null && !GetPhysicalCursorPos(out priorCursor)) return Failed(Refused);
        if (!connected() || !SetPhysicalCursorPos(point.X, point.Y)) return Failed(Refused);
        if (effects is not null)
            effects.CursorMoved = GetPhysicalCursorPos(out var actual) ? priorCursor != actual : null;
        uint down = gesture == Gesture.Right ? 0x0008u : 0x0002u;
        uint up = gesture == Gesture.Right ? 0x0010u : 0x0004u;
        MouseInput[] input = gesture == Gesture.Double
            ? [Packet(down), Packet(up), Packet(down), Packet(up)] : [Packet(down), Packet(up)];
        var count = (uint)input.Length;
        var size = Marshal.SizeOf<MouseInput>();
        return Dispatch(count, () =>
        {
            return BeforeInput() && InputUncaptured() && GetPhysicalCursorPos(out var current) && current == point &&
                OwnedHit(hwnd, pid, point) == receiver.Hwnd && InFront() && ButtonsFree() && connected();
        }, Submit, () => SendInput(1, [Packet(up)], size) == 1, complete);

        bool ActivateFrom(nint foreground)
        {
            if (!prepareActivation() || !BeforeInput() || GetForegroundWindow() != foreground ||
                priorCurrent?.Invoke(foreground) == false) return false;
            if (!Activate(hwnd, foreground, attach: pinnedForeground is null && restoredStealthCurrent is null,
                () => GetForegroundWindow() == foreground &&
                GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid && connected() &&
                priorCurrent?.Invoke(foreground) != false)) return false;
            if (effects is not null) effects.ForegroundRequested = true;
            activationRequested?.Invoke();
            var settle = Stopwatch.StartNew();
            while (!InFront() && BeforeInput() && settle.ElapsedMilliseconds < 750)
                Thread.Sleep(10);
            return true;
        }

        bool InFront()
        {
            if (GetForegroundWindow() != hwnd || GetWindowThreadProcessId(hwnd, out var owner) == 0 || owner != (uint)pid) return false;
            if (effects is { ForegroundRequested: true }) effects.ForegroundChanged = true;
            return true;
        }

        uint Submit()
        {
            if (effects is not null) effects.ButtonsSubmitted = true;
            var accepted = SendInput(count, input, size);
            if (effects is not null) effects.ButtonsSubmitted = accepted != 0;
            return accepted;
        }
    }

    private static bool PrepareForeground(nint hwnd, nint? pinnedForeground, Func<bool> admit,
        Func<nint> readForeground, Func<nint, bool> activate, Func<bool>? restoredStealthCurrent)
    {
        if (!admit()) return false;
        var foreground = readForeground();
        if (pinnedForeground is nint original && foreground != original) return false;
        if (restoredStealthCurrent is not null && (!restoredStealthCurrent() || readForeground() != foreground)) return false;
        return foreground == hwnd || activate(foreground);
    }

    private static bool InputUncaptured()
    {
        var gui = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
        return GetGUIThreadInfo(0, ref gui) && gui.Capture == 0 && (gui.Flags & 0x1e) == 0;
    }

    internal static bool Activate(nint hwnd, nint foreground, bool attach, Func<bool> current)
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

    internal static nint OwnedHit(nint hwnd, int pid, Point point)
    {
        var hit = WindowFromPoint(point);
        return hit != 0 && GetAncestor(hit, 2) == hwnd && GetWindowThreadProcessId(hit, out var owner) != 0 && owner == (uint)pid
            ? hit : 0;
    }

    internal static bool Uncovered(nint hwnd, Point point)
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
}
