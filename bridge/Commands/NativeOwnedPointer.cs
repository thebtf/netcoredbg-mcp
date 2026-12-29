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

    internal static (uint Tick, long Hwnd) SampleForeground() =>
        (unchecked((uint)Environment.TickCount64), GetForegroundWindow().ToInt64());

    internal static bool IsOwnedRoot(nint hwnd, int pid) => hwnd != 0 && GetAncestor(hwnd, 2) == hwnd &&
        GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid;
    internal static bool IsWithin(nint child, nint root) => GetAncestor(child, 2) == root;

    internal static T? PinSelectorPoint<T>(Rectangle bounds, Point initial, bool allowInterior,
        Func<Point, (T? Pin, bool DifferentHit)> check) where T : class
    {
        var (pin, differentHit) = check(initial);
        if (pin is not null || !allowInterior || !differentHit) return pin;

        var insetX = Math.Max(1, bounds.Width / 8);
        var insetY = Math.Max(1, bounds.Height / 8);
        ReadOnlySpan<Point> candidates = stackalloc Point[]
        {
            new(bounds.Left + insetX, initial.Y), new(bounds.Right - 1 - insetX, initial.Y),
            new(initial.X, bounds.Top + insetY), new(initial.X, bounds.Bottom - 1 - insetY),
        };
        foreach (var point in candidates)
        {
            if (point == initial || point.X <= bounds.Left || point.X >= bounds.Right - 1 ||
                point.Y <= bounds.Top || point.Y >= bounds.Bottom - 1) continue;
            if (check(point).Pin is { } candidate) return candidate;
        }
        return null;
    }

    internal enum InvokeCapability { Disallowed, Absent, Present }

    internal static InvokeCapability ReadInvokeCapability<TPattern>(Func<object?> readCurrent, out TPattern? pattern) where TPattern : class
    {
        pattern = null;
        // Unlike FlaUI's TryGetPattern, a failed native query must never authorize physical input.
        try
        {
            var value = readCurrent();
            if (value is null) return InvokeCapability.Absent;
            pattern = value as TPattern;
            return pattern is null ? InvokeCapability.Disallowed : InvokeCapability.Present;
        }
        catch (COMException) { return InvokeCapability.Disallowed; }
        catch (InvalidCastException) { return InvokeCapability.Disallowed; }
    }

    private static bool IsOwnedActivation(nint foreground, nint target, int pid)
    {
        const uint ownerWindow = 4;
        for (var depth = 0; depth < 64 && IsOwnedRoot(foreground, pid); depth++, foreground = GetWindow(foreground, ownerWindow))
            if (foreground == target) return true;
        return false;
    }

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
            var foreground = GetForegroundWindow();
            if (foreground != Window && !stillResolves()) return Failed("The click selector or point changed before foreground preparation.");
            if (!NativeReceiverCurrent() || GetForegroundWindow() != foreground)
                return Failed("The original physical receiver could not be verified before foreground preparation.");
            using var prior = stealth ? ForegroundPin.TryCapture(foreground) : null;
            if (stealth && prior is null) return Failed("The previous foreground window could not be pinned; no click was dispatched.");
            var restoreNeeded = false;
            var restored = true;
            JsonObject result;
            try { result = Apply(); }
            finally
            {
                if (restoreNeeded && prior is not null) restored = prior.RestoreFrom(Window, Pid, holds);
            }
            if (restored) return result;
            return (string?)result["status"] switch
            {
                "complete" => new JsonObject { ["status"] = "unknown" },
                "failed" => Failed($"{(string?)result["message"]} The prior foreground could not be confirmed."),
                _ => result,
            };

            JsonObject Apply()
            {
                var active = foreground;
                if (foreground != Window)
                {
                    if (!stealth && !mayActivate) return Failed("The original physical receiver is not in the foreground.");
                    restoreNeeded = Activate(Window, foreground, attach: !stealth, () => NativeReceiverCurrent() &&
                        GetForegroundWindow() == foreground && prior?.IsCurrentForeground() != false);
                    if (!restoreNeeded) return Failed("The physical click lost foreground or receiver authority before requesting activation.");
                    var settle = Stopwatch.StartNew();
                    active = WaitForForegroundChange(foreground, GetForegroundWindow,
                        () => settle.ElapsedMilliseconds < 750 && NativeReceiverCurrent(), static () => Thread.Sleep(10));
                }
                if (active != Window) return Failed(active == 0
                    ? "Windows reported no foreground window before physical click movement."
                    : active == foreground ? "The previous window was still foreground at the physical click check."
                    : "An unexpected window was foreground at the physical click check.");
                if (!stillResolves() || !NativeReceiverCurrent() || !InFront())
                    return Failed("The selector or original physical receiver changed after foreground preparation.");
                if (!SetPhysicalCursorPos(Point.X, Point.Y)) return Failed("Windows did not move the cursor to the original click point.");
                var gui = new GuiThreadInfo { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
                var size = Marshal.SizeOf<MouseInput>();
                var dispatched = DispatchBatch(2, () => stillResolves() && NativeReceiverCurrent() && InFront() &&
                    GetGUIThreadInfo(0, ref gui) && gui.Capture == 0 && (gui.Flags & 0x1e) == 0 &&
                    GetPhysicalCursorPos(out var cursor) && cursor == Point && OwnedHit(Window, Pid, Point) == Receiver && InFront() && holds() && connected(),
                    () =>
                    {
                        restoreNeeded = true;
                        dispatchStarting();
                        return SendInput(2, [Packet(0x0002), Packet(0x0004)], size);
                    },
                    () => SendInput(1, [Packet(0x0004)], size) == 1, () => new JsonObject());
                if (prior is not null && (string?)dispatched["status"] is "complete" or "unknown") Thread.Sleep(30);
                return dispatched;
            }
        }
    }

    internal sealed class ForegroundPin(Process process, nint window, uint thread) : IDisposable
    {
        internal static ForegroundPin? TryCapture() => TryCapture(GetForegroundWindow());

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

        internal nint Hwnd => window;

        internal bool IsCurrentForeground() => Current() && GetForegroundWindow() == window;

        internal bool RestoreFrom(nint target, int pid, Func<bool> holds, bool observeInvoke = false)
        {
            // WPF can queue the invocation on its dispatcher before the COM call returns.
            if (observeInvoke) WaitWhileForeground(window);
            return RestoreForeground(window, GetForegroundWindow, Current, source => holds() && IsOwnedActivation(source, target, pid),
                (source, current) => Activate(window, source, attach: true, current), WaitWhileForeground);
        }

        private bool Current() => !process.HasExited && IsWindowVisible(window) && GetAncestor(window, 2) == window &&
            GetWindowThreadProcessId(window, out var pid) == thread && pid == (uint)process.Id;
        public void Dispose() => process.Dispose();
    }

    internal static void WaitWhileForeground(nint hwnd)
    {
        var settle = Stopwatch.StartNew();
        _ = WaitForForegroundChange(hwnd, GetForegroundWindow,
            () => settle.ElapsedMilliseconds < 250, static () => Thread.Sleep(10));
    }

    internal static nint WaitForForegroundChange(nint previous, Func<nint> foreground, Func<bool> stillAdmitted, Action pause)
    {
        // Windows can report no foreground while the previous window is losing activation.
        var active = foreground();
        while ((active == previous || active == 0) && stillAdmitted())
        {
            pause();
            active = foreground();
        }
        return active;
    }

    internal static bool RestoreForeground(nint destination, Func<nint> foreground, Func<bool> destinationCurrent,
        Func<nint, bool> sourceOwned, Func<nint, Func<bool>, bool> activate, Action<nint> settle)
    {
        var source = foreground();
        if (!destinationCurrent()) return false;
        if (source != destination)
        {
            bool EndpointsCurrent() => sourceOwned(source) && destinationCurrent() && foreground() == source;
            if (!EndpointsCurrent() || !activate(source, EndpointsCurrent)) return false;
            settle(source);
        }
        return destinationCurrent() && foreground() == destination;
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
