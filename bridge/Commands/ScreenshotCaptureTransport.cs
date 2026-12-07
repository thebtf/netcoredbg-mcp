using System.Diagnostics;
using System.Drawing;
using System.Runtime.InteropServices;

namespace FlaUIBridge.Commands;

internal readonly record struct CaptureSnapshot(
    int WindowLeft,
    int WindowTop,
    int WindowRight,
    int WindowBottom,
    int ClientLeft,
    int ClientTop,
    int ClientRight,
    int ClientBottom,
    uint Dpi,
    uint ProcessId)
{
    internal int RasterWidth => WindowRight - WindowLeft;
    internal int RasterHeight => WindowBottom - WindowTop;
}

internal enum ForegroundActivationPolicy
{
    GuardedNative,
    LegacyBridge,
}

internal readonly record struct ForegroundTransition(bool Attempted, bool SetForegroundReturned, bool Verified);

internal sealed record CompositorCapture(
    Bitmap Bitmap,
    long FrameTimeTicks,
    int ItemWidth,
    int ItemHeight,
    int FrameWidth,
    int FrameHeight,
    bool WindowClosed) : IDisposable
{
    public void Dispose() => Bitmap.Dispose();
}

internal interface IScreenshotCaptureTransport
{
    CaptureSnapshot ReadSnapshot(IntPtr hwnd);
    Bitmap? CapturePrintWindow(IntPtr hwnd, int width, int height);
    Bitmap CaptureBitBlt(IntPtr hwnd, int width, int height);
    IntPtr GetForegroundWindow();
    bool RestoreWindow(IntPtr hwnd);
    ForegroundTransition ActivateForegroundVerified(
        IntPtr hwnd,
        uint expectedProcessId,
        IntPtr requiredForeground,
        uint requiredForegroundProcessId,
        ForegroundActivationPolicy policy);
    bool SetForegroundWindow(IntPtr hwnd);

    // Test transports without a policy observation fail closed for guarded capture.
    uint ReadCaptureAffinity(IntPtr hwnd) => throw new InvalidOperationException(
        "This capture transport cannot report window capture affinity.");

    CompositorCapture CaptureCompositorWindow(
        IntPtr hwnd,
        CaptureSnapshot expected,
        CancellationToken cancellationToken) => throw new InvalidOperationException(
        "This capture transport cannot capture a window compositor frame.");
}

internal sealed class NativeScreenshotCaptureTransport : IScreenshotCaptureTransport
{
    private const uint PwRenderFullContent = 0x00000002;
    private const int SwRestore = 9;
    private const int SrcCopy = 0x00CC0020;
    private const uint GaRoot = 2;

    [StructLayout(LayoutKind.Sequential)]
    private struct Rect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool PrintWindow(IntPtr hwnd, IntPtr hdc, uint flags);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetWindowRect(IntPtr hwnd, out Rect rect);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetClientRect(IntPtr hwnd, out Rect rect);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetDpiForWindow(IntPtr hwnd);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);

    [DllImport("user32.dll", EntryPoint = "GetForegroundWindow")]
    private static extern IntPtr NativeGetForegroundWindow();

    [DllImport("user32.dll", EntryPoint = "SetForegroundWindow", SetLastError = true)]
    private static extern bool NativeSetForegroundWindow(IntPtr hwnd);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool ShowWindow(IntPtr hwnd, int command);

    [DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool AttachThreadInput(uint idAttach, uint idAttachTo, bool attach);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool BringWindowToTop(IntPtr hwnd);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr GetThreadDesktop(uint threadId);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr GetWindowDC(IntPtr hwnd);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern int ReleaseDC(IntPtr hwnd, IntPtr hdc);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetWindowDisplayAffinity(IntPtr hwnd, out uint affinity);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hwnd);

    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr hwnd);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);

    [DllImport("dwmapi.dll")]
    private static extern int DwmGetWindowAttribute(IntPtr hwnd, uint attribute, out uint value, uint size);

    [DllImport("gdi32.dll", SetLastError = true)]
    private static extern bool BitBlt(
        IntPtr destination,
        int xDestination,
        int yDestination,
        int width,
        int height,
        IntPtr source,
        int xSource,
        int ySource,
        int rasterOperation);

    public CaptureSnapshot ReadSnapshot(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero)
            throw new ArgumentException("Target HWND must be non-zero.", nameof(hwnd));
        if (!GetWindowRect(hwnd, out var windowRect))
            throw new InvalidOperationException(
                $"GetWindowRect failed for HWND {hwnd.ToInt64()}: {Marshal.GetLastWin32Error()}");
        if (windowRect.Right <= windowRect.Left || windowRect.Bottom <= windowRect.Top)
            throw new InvalidOperationException(
                $"Window has invalid dimensions: {windowRect.Right - windowRect.Left}x{windowRect.Bottom - windowRect.Top}");
        if (!GetClientRect(hwnd, out var clientRect))
            throw new InvalidOperationException(
                $"GetClientRect failed for HWND {hwnd.ToInt64()}: {Marshal.GetLastWin32Error()}");
        if (clientRect.Right <= clientRect.Left || clientRect.Bottom <= clientRect.Top)
            throw new InvalidOperationException($"Client rectangle has invalid dimensions for HWND {hwnd.ToInt64()}");
        var dpi = GetDpiForWindow(hwnd);
        if (dpi == 0)
            throw new InvalidOperationException(
                $"GetDpiForWindow failed for HWND {hwnd.ToInt64()}: {Marshal.GetLastWin32Error()}");
        if (GetWindowThreadProcessId(hwnd, out var processId) == 0 || processId == 0)
            throw new InvalidOperationException(
                $"GetWindowThreadProcessId failed for HWND {hwnd.ToInt64()}: {Marshal.GetLastWin32Error()}");

        return new CaptureSnapshot(
            windowRect.Left, windowRect.Top, windowRect.Right, windowRect.Bottom,
            clientRect.Left, clientRect.Top, clientRect.Right, clientRect.Bottom, dpi, processId);
    }

    public uint ReadCaptureAffinity(IntPtr hwnd)
    {
        if (hwnd == IntPtr.Zero)
            throw new ArgumentException("Target HWND must be non-zero.", nameof(hwnd));
        var targetThread = GetWindowThreadProcessId(hwnd, out var processId);
        var currentThread = GetCurrentThreadId();
        if (targetThread == 0 || processId == 0 || currentThread == 0)
            throw new InvalidOperationException("Capture policy is UNKNOWN: window identity is unavailable.");
        var currentDesktop = GetThreadDesktop(currentThread);
        if (currentDesktop == IntPtr.Zero || GetThreadDesktop(targetThread) != currentDesktop)
            throw new InvalidOperationException("Capture policy is UNKNOWN: the window is not on the bridge desktop.");
        if (GetAncestor(hwnd, GaRoot) != hwnd || !IsWindowVisible(hwnd) || IsIconic(hwnd))
            throw new InvalidOperationException(
                "Capture requires a visible, non-minimized top-level window.");
        using (var target = Process.GetProcessById(checked((int)processId)))
        using (var current = Process.GetCurrentProcess())
        {
            if (target.HasExited || target.SessionId != current.SessionId)
                throw new InvalidOperationException("Capture target is not in the bridge session.");
        }
        Marshal.ThrowExceptionForHR(DwmGetWindowAttribute(hwnd, 14, out var cloaked, sizeof(uint)));
        if (cloaked != 0)
            throw new InvalidOperationException("Capture target is cloaked.");
        if (!GetWindowDisplayAffinity(hwnd, out var affinity))
            throw new InvalidOperationException(
                $"Capture policy is UNKNOWN: GetWindowDisplayAffinity failed ({Marshal.GetLastWin32Error()}).");
        return affinity;
    }

    public Bitmap? CapturePrintWindow(IntPtr hwnd, int width, int height)
    {
        ScreenshotCommands.ValidateCaptureDimensions(width, height);
        var bitmap = new Bitmap(width, height);
        try
        {
            bool printed;
            using (var graphics = Graphics.FromImage(bitmap))
            {
                var hdc = graphics.GetHdc();
                try
                {
                    printed = PrintWindow(hwnd, hdc, PwRenderFullContent);
                }
                finally
                {
                    graphics.ReleaseHdc(hdc);
                }
            }

            if (printed)
                return bitmap;
            bitmap.Dispose();
            return null;
        }
        catch
        {
            bitmap.Dispose();
            throw;
        }
    }

    public Bitmap CaptureBitBlt(IntPtr hwnd, int width, int height)
    {
        ScreenshotCommands.ValidateCaptureDimensions(width, height);
        var sourceDc = GetWindowDC(hwnd);
        if (sourceDc == IntPtr.Zero)
            throw new InvalidOperationException(
                $"GetWindowDC failed for HWND {hwnd.ToInt64()}: {Marshal.GetLastWin32Error()}");

        using var bitmap = new Bitmap(width, height);
        try
        {
            using (var graphics = Graphics.FromImage(bitmap))
            {
                var hdc = graphics.GetHdc();
                try
                {
                    if (!BitBlt(hdc, 0, 0, width, height, sourceDc, 0, 0, SrcCopy))
                        throw new InvalidOperationException(
                            $"BitBlt failed for HWND {hwnd.ToInt64()}: {Marshal.GetLastWin32Error()}");
                }
                finally
                {
                    graphics.ReleaseHdc(hdc);
                }
            }

            return (Bitmap)bitmap.Clone();
        }
        finally
        {
            ReleaseDC(hwnd, sourceDc);
        }
    }

    public CompositorCapture CaptureCompositorWindow(
        IntPtr hwnd,
        CaptureSnapshot expected,
        CancellationToken cancellationToken) =>
        CompositorWindowCapture.Capture(hwnd, expected, this, cancellationToken);

    public IntPtr GetForegroundWindow() => NativeGetForegroundWindow();

    public bool RestoreWindow(IntPtr hwnd) => ShowWindow(hwnd, SwRestore);

    public ForegroundTransition ActivateForegroundVerified(
        IntPtr hwnd,
        uint expectedProcessId,
        IntPtr requiredForeground,
        uint requiredForegroundProcessId,
        ForegroundActivationPolicy policy)
    {
        if (expectedProcessId == 0 ||
            !TryGetWindowIdentity(hwnd, out var targetThread, out var targetProcessId) ||
            targetProcessId != expectedProcessId)
        {
            return default;
        }

        var currentThread = GetCurrentThreadId();
        if (currentThread == 0 || !SharesDesktop(currentThread, targetThread))
            return default;

        var foreground = NativeGetForegroundWindow();
        if (requiredForeground != IntPtr.Zero &&
            (foreground != requiredForeground || requiredForegroundProcessId == 0))
        {
            return default;
        }

        uint foregroundThread = 0;
        if (foreground != IntPtr.Zero &&
            (!TryGetWindowIdentity(foreground, out foregroundThread, out var foregroundProcessId) ||
             (requiredForeground != IntPtr.Zero && foregroundProcessId != requiredForegroundProcessId) ||
             !SharesDesktop(currentThread, foregroundThread)))
        {
            return default;
        }

        var foregroundAttached = false;
        var targetAttached = false;
        try
        {
            if (foregroundThread != 0 && foregroundThread != currentThread)
            {
                if (!AttachThreadInput(currentThread, foregroundThread, true))
                    return default;
                foregroundAttached = true;
            }

            if (targetThread != currentThread && targetThread != foregroundThread)
            {
                if (!AttachThreadInput(currentThread, targetThread, true))
                    return default;
                targetAttached = true;
            }

            if (policy == ForegroundActivationPolicy.LegacyBridge)
            {
                RestoreWindow(hwnd);
                BringWindowToTop(hwnd);
                var firstSetForegroundReturned = NativeSetForegroundWindow(hwnd);
                if (!WaitForForeground(hwnd))
                {
                    RestoreWindow(hwnd);
                    BringWindowToTop(hwnd);
                    NativeSetForegroundWindow(hwnd);
                }
                return new ForegroundTransition(true, firstSetForegroundReturned, WaitForForeground(hwnd));
            }

            if (NativeGetForegroundWindow() != foreground ||
                !TryGetWindowIdentity(hwnd, out var liveThread, out var liveProcessId) ||
                liveThread != targetThread || liveProcessId != expectedProcessId ||
                (foreground != IntPtr.Zero &&
                    (!TryGetWindowIdentity(foreground, out var liveForegroundThread, out var liveForegroundProcessId) ||
                     liveForegroundThread != foregroundThread ||
                     (requiredForeground != IntPtr.Zero && liveForegroundProcessId != requiredForegroundProcessId))))
                return default;

            if (!IsWindowVisible(hwnd) || IsIconic(hwnd))
                return default;
            BringWindowToTop(hwnd);
            var foregroundAfterRaise = NativeGetForegroundWindow();
            if (foregroundAfterRaise != foreground && foregroundAfterRaise != hwnd)
                return new ForegroundTransition(Attempted: true, SetForegroundReturned: false, Verified: false);
            var setForegroundReturned = NativeSetForegroundWindow(hwnd);
            return new ForegroundTransition(true, setForegroundReturned, WaitForForeground(hwnd) &&
                TryGetWindowIdentity(hwnd, out var acquiredThread, out var acquiredProcessId) &&
                acquiredThread == targetThread && acquiredProcessId == expectedProcessId);
        }
        finally
        {
            if (targetAttached)
                AttachThreadInput(currentThread, targetThread, false);
            if (foregroundAttached)
                AttachThreadInput(currentThread, foregroundThread, false);
        }
    }

    public bool SetForegroundWindow(IntPtr hwnd) => NativeSetForegroundWindow(hwnd);

    private static bool TryGetWindowIdentity(IntPtr hwnd, out uint threadId, out uint processId)
    {
        processId = 0;
        threadId = hwnd == IntPtr.Zero ? 0 : GetWindowThreadProcessId(hwnd, out processId);
        return threadId != 0 && processId != 0;
    }

    private static bool SharesDesktop(uint firstThread, uint secondThread)
    {
        var firstDesktop = GetThreadDesktop(firstThread);
        return firstDesktop != IntPtr.Zero && firstDesktop == GetThreadDesktop(secondThread);
    }

    private static bool WaitForForeground(IntPtr hwnd)
    {
        const int foregroundActivationTimeoutMs = 750;
        const int foregroundActivationPollMs = 25;
        var stopwatch = Stopwatch.StartNew();
        while (stopwatch.ElapsedMilliseconds < foregroundActivationTimeoutMs)
        {
            if (NativeGetForegroundWindow() == hwnd)
                return true;

            Thread.Sleep(foregroundActivationPollMs);
        }

        return NativeGetForegroundWindow() == hwnd;
    }
}
