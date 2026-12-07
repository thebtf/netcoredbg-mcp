using System.Diagnostics;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class NativeOwnedPointer
{
    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct PhysicalClick(int X, int Y);

    [StructLayout(LayoutKind.Sequential)]
    internal readonly record struct WindowRect(int Left, int Top, int Right, int Bottom)
    {
        internal bool Contains(PhysicalClick p) => p.X >= Left && p.X < Right && p.Y >= Top && p.Y < Bottom;
    }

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
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(nint hwnd);
    [DllImport("user32.dll")] private static extern bool IsIconic(nint hwnd);

    [DllImport("kernel32.dll")] private static extern bool PeekNamedPipe(Microsoft.Win32.SafeHandles.SafePipeHandle pipe, nint buffer, uint size,
        nint bytesRead, nint available, nint left);

    internal static bool Connected(Microsoft.Win32.SafeHandles.SafePipeHandle pipe) => PeekNamedPipe(pipe, 0, 0, 0, 0, 0);

    internal static bool IsOwnedRoot(nint hwnd, int pid) => hwnd != 0 && GetAncestor(hwnd, 2) == hwnd &&
        GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid;
    internal static bool IsWithin(nint child, nint root) => GetAncestor(child, 2) == root;

    internal sealed class PhysicalDpi : IDisposable
    {
        private nint _previous = SetThreadDpiAwarenessContext(new nint(-4));
        internal bool Established => _previous != 0;
        internal static PhysicalDpi Enter() => new();
        public void Dispose()
        {
            if (_previous == 0) return;
            _ = SetThreadDpiAwarenessContext(_previous);
            _previous = 0;
        }
    }

    internal sealed record Pin(nint Window, int Pid, PhysicalClick Point, Rectangle ElementBounds, int[] HitId,
        WindowRect WindowBounds, uint Dpi, nint Receiver)
    {
        internal static Pin? TryCreate(nint window, int pid, Point coordinates, Rectangle element, int[] hit)
        {
            var point = new PhysicalClick(coordinates.X, coordinates.Y);
            var dpi = GetDpiForWindow(window);
            var receiver = OwnedHit(window, pid, point);
            return dpi != 0 && receiver != 0 && IsWindowVisible(window) && !IsIconic(window) && MonitorFromPoint(point, 0) != 0 &&
                GetWindowRect(window, out var bounds) && bounds.Contains(point) && Uncovered(window, point)
                ? new(window, pid, point, element, hit, bounds, dpi, receiver) : null;
        }

        internal bool Matches(Pin fresh) => Window == fresh.Window && Pid == fresh.Pid && Point == fresh.Point &&
            ElementBounds == fresh.ElementBounds && WindowBounds == fresh.WindowBounds && Dpi == fresh.Dpi &&
            Receiver == fresh.Receiver && HitId.AsSpan().SequenceEqual(fresh.HitId);

        internal JsonObject ToWire() => new() { ["x"] = Point.X, ["y"] = Point.Y, ["dpi"] = Dpi, ["receiver"] = (long)Receiver };

        internal JsonObject Dispatch(bool stealth, bool mayActivate, Func<bool> stillResolves, Func<bool> holds, Func<bool> connected, Action dispatchStarting)
        {
            bool NativeReceiverCurrent() => connected() && holds() && !IsIconic(Window) && GetDpiForWindow(Window) == Dpi &&
                GetWindowRect(Window, out var bounds) && bounds == WindowBounds && Uncovered(Window, Point) &&
                OwnedHit(Window, Pid, Point) == Receiver && GetAsyncKeyState(1) >= 0;
            bool InFront() => GetForegroundWindow() == Window && IsOwnedRoot(Window, Pid);
            if (!stillResolves() || !NativeReceiverCurrent()) return Failed();
            var foreground = GetForegroundWindow();
            using var prior = stealth && foreground != Window ? ForegroundPin.TryCapture(foreground) : null;
            var activated = false;
            try
            {
                if (foreground != Window)
                {
                    if (!(stealth ? prior is not null : mayActivate)) return Failed();
                    activated = Activate(Window, foreground, attach: !stealth, () => NativeReceiverCurrent() &&
                        GetForegroundWindow() == foreground && prior?.Current() != false);
                    if (!activated) return Failed();
                    var settle = Stopwatch.StartNew();
                    while (GetForegroundWindow() == foreground && NativeReceiverCurrent() && settle.ElapsedMilliseconds < 750)
                        Thread.Sleep(10);
                }
                if (!InFront() || !stillResolves() || !NativeReceiverCurrent() || !SetPhysicalCursorPos(Point.X, Point.Y)) return Failed();
                var gui = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
                var size = Marshal.SizeOf<MouseInput>();
                var result = DispatchBatch(2, () => stillResolves() && NativeReceiverCurrent() && InFront() &&
                    GetGUIThreadInfo(0, ref gui) && gui.Capture == 0 && (gui.Flags & 0x1e) == 0 &&
                    GetPhysicalCursorPos(out var cursor) && cursor == Point && OwnedHit(Window, Pid, Point) == Receiver && InFront() && holds() && connected(),
                    () => { dispatchStarting(); return SendInput(2, [Packet(0x0002), Packet(0x0004)], size); },
                    () => SendInput(1, [Packet(0x0004)], size) == 1, () => new JsonObject());
                if (prior is not null && (string?)result["status"] is "complete" or "unknown") Thread.Sleep(30);
                return result;
            }
            finally
            {
                if (activated && prior is not null)
                    _ = Activate(foreground, Window, attach: true, () => holds() && InFront() && prior.Current());
            }
        }
    }

    private sealed class ForegroundPin(Process process, nint window, uint thread) : IDisposable
    {
        internal static ForegroundPin? TryCapture(nint window)
        {
            var thread = GetWindowThreadProcessId(window, out var pid);
            if (window == 0 || thread == 0 || pid is 0 or > int.MaxValue) return null;
            var process = Process.GetProcessById((int)pid);
            var pin = new ForegroundPin(process, window, thread);
            try
            {
                _ = process.SafeHandle;
                if (pin.Current() && GetForegroundWindow() == window) return pin;
            }
            catch { pin.Dispose(); throw; }
            pin.Dispose();
            return null;
        }

        internal bool Current() => !process.HasExited && IsWindowVisible(window) && GetAncestor(window, 2) == window &&
            GetWindowThreadProcessId(window, out var pid) == thread && pid == (uint)process.Id;
        public void Dispose() => process.Dispose();
    }

    private static JsonObject Failed(string reason = "The physical click was not dispatched.") => new() { ["status"] = "failed", ["message"] = reason };

    internal static JsonObject DispatchBatch(uint count, Func<bool> admit, Func<uint> batch, Func<bool> release, Func<JsonObject> complete)
    {
        if (!admit()) return Failed();
        var accepted = batch();
        if (accepted == 0) return Failed("Windows did not accept any physical click packets.");
        if (accepted == count) return new JsonObject { ["status"] = "complete", ["data"] = complete() };
        var result = new JsonObject { ["status"] = "unknown" };
        if (accepted < count && (accepted & 1) != 0) result["releaseAccepted"] = release();
        return result;
    }

    internal static nint OwnedHit(nint hwnd, int pid, PhysicalClick point)
    {
        var hit = WindowFromPoint(point);
        return hit != 0 && GetAncestor(hit, 2) == hwnd && GetWindowThreadProcessId(hit, out var owner) != 0 && owner == (uint)pid
            ? hit : 0;
    }

    internal static bool Uncovered(nint hwnd, PhysicalClick point)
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
}
