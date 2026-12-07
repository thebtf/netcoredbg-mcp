using System.ComponentModel;
using System.Numerics;
using System.Runtime.InteropServices;
using System.Runtime.Versioning;
using Windows.System;
using Windows.UI;
using Windows.UI.Composition;
using Windows.UI.Composition.Core;
using Windows.UI.Composition.Desktop;
using WinRT;

namespace WpfSmokeApp;

internal sealed class NativeCalibrationWindow : IDisposable
{
    private const int WmEraseBackground = 0x0014;
    private const int WmPaint = 0x000F;
    private const int WmPrint = 0x0317;
    private const int WmPrintClient = 0x0318;
    private const int SwShow = 5;
    private const int Blackness = 0x00000042;
    private const int WhiteBrush = 0;
    private const int DispatcherQueueCurrentThread = 2;
    private const uint WsOverlappedWindow = 0x00CF0000;
    private const uint WsPopup = 0x80000000;
    private const uint WsVisible = 0x10000000;
    private const uint WsExNoRedirectionBitmap = 0x00200000;
    private const uint CalibrationMarkerColorRef = 0x00DEC012;
    private const uint SecondMarkerColorRef = 0x00C012DE;
    private const int WmSetMarkerState = 0x802A;
    private const int WmCloseCalibration = 0x802B;

    private static readonly WindowProcedure Procedure = Dispatch;
    private static NativeCalibrationWindow? _active;

    private readonly bool _drawMarker;
    private readonly bool _compositorMarker;
    private readonly bool _protectCapture;
    private readonly bool _darkCompositorMarker;
    private DispatcherQueueController? _compositionQueue;
    private CompositorController? _composition;
    private DesktopWindowTarget? _compositionTarget;
    private SpriteVisual? _markerVisual;
    private SpriteVisual? _backgroundVisual;
    private CompositionColorBrush? _backgroundBrush;
    private CompositionColorBrush? _markerBrush;
    private readonly string _className = $"WpfSmokeApp.Calibration.{Environment.ProcessId}";
    private readonly IntPtr _instance = GetModuleHandle(null);
    private bool _classRegistered;
    private bool _disposed;
    private IntPtr _hwnd;

    public NativeCalibrationWindow(bool drawMarker, bool compositorMarker, bool protectCapture,
        bool darkCompositorMarker)
    {
        _drawMarker = drawMarker;
        _compositorMarker = compositorMarker;
        _protectCapture = protectCapture;
        _darkCompositorMarker = darkCompositorMarker;
        var windowClass = new WindowClass
        {
            cbSize = checked((uint)Marshal.SizeOf<WindowClass>()),
            lpfnWndProc = Marshal.GetFunctionPointerForDelegate(Procedure),
            hInstance = _instance,
            lpszClassName = _className,
        };
        if (RegisterClassEx(ref windowClass) == 0)
            throw new Win32Exception(Marshal.GetLastWin32Error());

        _classRegistered = true;
        var style = _drawMarker && !_darkCompositorMarker ? WsOverlappedWindow : WsPopup;
        _hwnd = CreateWindowEx(
            _compositorMarker ? WsExNoRedirectionBitmap : 0,
            _className,
            "WPF Smoke Capture Calibration",
            style | (_compositorMarker ? 0 : WsVisible),
            180,
            180,
            800,
            600,
            IntPtr.Zero,
            IntPtr.Zero,
            _instance,
            IntPtr.Zero);
        if (_hwnd == IntPtr.Zero)
        {
            var error = Marshal.GetLastWin32Error();
            Dispose();
            throw new Win32Exception(error);
        }

        _active = this;
    }

    public void Show()
    {
        if (_protectCapture && !SetWindowDisplayAffinity(_hwnd, 0x11))
            throw new Win32Exception(Marshal.GetLastWin32Error());
        if (_compositorMarker)
        {
            try
            {
                if (!SupportsComposition)
                    throw new PlatformNotSupportedException("The composition fixture requires Windows 10 build 17134 or newer.");
                InitializeComposition();
            }
            catch
            {
                Dispose();
                throw;
            }
        }
        ShowWindow(_hwnd, SwShow);
    }

    [SupportedOSPlatformGuard("windows10.0.17134")]
    private static bool SupportsComposition => OperatingSystem.IsWindowsVersionAtLeast(10, 0, 17134);

    [SupportedOSPlatform("windows10.0.17134")]
    private void InitializeComposition()
    {
        if (DispatcherQueue.GetForCurrentThread() is null)
        {
            var options = new DispatcherQueueOptions
            {
                Size = Marshal.SizeOf<DispatcherQueueOptions>(),
                ThreadType = DispatcherQueueCurrentThread,
                ApartmentType = 0, // WPF already initialized COM on its UI thread.
            };
            Marshal.ThrowExceptionForHR(CreateDispatcherQueueController(options, out var queue));
            try
            {
                _compositionQueue = DispatcherQueueController.FromAbi(queue);
            }
            finally
            {
                Marshal.Release(queue);
            }
        }

        _composition = new CompositorController();
        var compositor = _composition.Compositor;
        var target = compositor.As<ICompositorDesktopInterop>().CreateDesktopWindowTarget(_hwnd, true);
        try
        {
            _compositionTarget = DesktopWindowTarget.FromAbi(target);
        }
        finally
        {
            Marshal.Release(target);
        }

        _markerBrush = compositor.CreateColorBrush(MarkerColor(CalibrationMarkerColorRef));
        _markerVisual = compositor.CreateSpriteVisual();
        _markerVisual.Offset = new Vector3(20, 20, 0);
        _markerVisual.Size = new Vector2(40, 40);
        _markerVisual.Brush = _markerBrush;
        if (_darkCompositorMarker)
        {
            // Remove the bright non-client area so the real primary classifies the dark scene as probable black.
            if (!GetClientRect(_hwnd, out var client))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            _backgroundVisual = compositor.CreateSpriteVisual();
            _backgroundVisual.Size = new Vector2(client.Right - client.Left, client.Bottom - client.Top);
            _backgroundBrush = compositor.CreateColorBrush(MarkerColor(0));
            _backgroundVisual.Brush = _backgroundBrush;
            _backgroundVisual.Children.InsertAtTop(_markerVisual);
        }
        _compositionTarget.Root = _backgroundVisual ?? _markerVisual;
        _composition.Commit();
    }

    [SupportedOSPlatform("windows10.0.17134")]
    private static Color MarkerColor(uint colorRef) =>
        Color.FromArgb(255, (byte)colorRef, (byte)(colorRef >> 8), (byte)(colorRef >> 16));

    private void CloseComposition()
    {
        if (!SupportsComposition) return;
        if (_compositionTarget is not null)
            _compositionTarget.Root = null;
        _backgroundVisual?.Dispose();
        _backgroundBrush?.Dispose();
        _markerVisual?.Dispose();
        _markerBrush?.Dispose();
        _compositionTarget?.Dispose();
        _composition?.Dispose();
        _compositionQueue?.ShutdownQueueAsync();
        _markerVisual = null;
        _markerBrush = null;
        _compositionTarget = null;
        _composition = null;
        _compositionQueue = null;
    }

    public void Dispose()
    {
        if (_disposed)
            return;

        _disposed = true;
        try
        {
            try
            {
                CloseComposition();
            }
            finally
            {
                if (_hwnd != IntPtr.Zero && IsWindow(_hwnd) && !DestroyWindow(_hwnd))
                    throw new Win32Exception(Marshal.GetLastWin32Error());
            }
        }
        finally
        {
            if (ReferenceEquals(_active, this))
                _active = null;
            if (_classRegistered && !UnregisterClass(_className, _instance))
                throw new Win32Exception(Marshal.GetLastWin32Error());
            _classRegistered = false;
        }
    }

    private static IntPtr Dispatch(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam) =>
        _active?.HandleMessage(hwnd, message, wParam, lParam) ??
        DefWindowProc(hwnd, message, wParam, lParam);

    private IntPtr HandleMessage(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam)
    {
        if ((_compositorMarker || _protectCapture) && hwnd == _hwnd && message == WmCloseCalibration)
        {
            CloseComposition();
            return DestroyWindow(hwnd) ? new IntPtr(1) : IntPtr.Zero;
        }
        if (_compositorMarker && hwnd == _hwnd && message == WmSetMarkerState)
        {
            if (!SupportsComposition || _markerBrush is null || _composition is null ||
                (wParam != IntPtr.Zero && wParam != new IntPtr(1)))
                return IntPtr.Zero;
            _markerBrush.Color = MarkerColor(wParam == IntPtr.Zero ? CalibrationMarkerColorRef : SecondMarkerColorRef);
            _composition.Commit();
            return new IntPtr(1);
        }
        if (_compositorMarker && message is WmPrint or WmPrintClient)
            return IntPtr.Zero;
        if (_compositorMarker && message == WmPaint)
        {
            ValidateRect(hwnd, IntPtr.Zero);
            return IntPtr.Zero;
        }
        if (message == WmEraseBackground)
            return new IntPtr(1);
        if (message == WmPaint)
        {
            Paint(hwnd);
            return IntPtr.Zero;
        }

        return DefWindowProc(hwnd, message, wParam, lParam);
    }

    private void Paint(IntPtr hwnd)
    {
        var hdc = BeginPaint(hwnd, out var paint);
        if (hdc == IntPtr.Zero)
            throw new Win32Exception(Marshal.GetLastWin32Error());

        try
        {
            if (!GetClientRect(hwnd, out var clientRect))
                throw new Win32Exception(Marshal.GetLastWin32Error());

            if (!_drawMarker)
            {
                if (!PatBlt(hdc, 0, 0, clientRect.Right - clientRect.Left,
                        clientRect.Bottom - clientRect.Top, Blackness))
                {
                    throw new Win32Exception(Marshal.GetLastWin32Error());
                }
                return;
            }

            FillRect(hdc, ref clientRect, GetStockObject(WhiteBrush));
            var marker = new NativeRect { Left = 20, Top = 20, Right = 60, Bottom = 60 };
            var markerBrush = CreateSolidBrush(CalibrationMarkerColorRef);
            try
            {
                FillRect(hdc, ref marker, markerBrush);
            }
            finally
            {
                DeleteObject(markerBrush);
            }
        }
        finally
        {
            EndPaint(hwnd, ref paint);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct WindowClass
    {
        public uint cbSize;
        public uint style;
        public IntPtr lpfnWndProc;
        public int cbClsExtra;
        public int cbWndExtra;
        public IntPtr hInstance;
        public IntPtr hIcon;
        public IntPtr hCursor;
        public IntPtr hbrBackground;
        public string? lpszMenuName;
        public string lpszClassName;
        public IntPtr hIconSm;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PaintStruct
    {
        public IntPtr hdc;
        [MarshalAs(UnmanagedType.Bool)] public bool fErase;
        public NativeRect rcPaint;
        [MarshalAs(UnmanagedType.Bool)] public bool fRestore;
        [MarshalAs(UnmanagedType.Bool)] public bool fIncUpdate;
        [MarshalAs(UnmanagedType.ByValArray, SizeConst = 32)] public byte[] rgbReserved;
    }

    private delegate IntPtr WindowProcedure(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern ushort RegisterClassEx(ref WindowClass windowClass);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateWindowEx(
        uint exStyle, string className, string windowName, uint style, int x, int y, int width,
        int height, IntPtr parent, IntPtr menu, IntPtr instance, IntPtr param);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr hwnd, int command);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr DefWindowProc(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool GetClientRect(IntPtr hwnd, out NativeRect rect);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool SetWindowDisplayAffinity(IntPtr hwnd, uint affinity);

    [StructLayout(LayoutKind.Sequential)]
    private struct DispatcherQueueOptions
    {
        public int Size;
        public int ThreadType;
        public int ApartmentType;
    }

    [ComImport]
    [Guid("29E691FA-4567-4DCA-B319-D0F207EB6807")]
    [InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface ICompositorDesktopInterop
    {
        IntPtr CreateDesktopWindowTarget(IntPtr hwnd, [MarshalAs(UnmanagedType.Bool)] bool isTopmost);
    }

    [DllImport("coremessaging.dll", ExactSpelling = true)]
    private static extern int CreateDispatcherQueueController(DispatcherQueueOptions options, out IntPtr controller);

    [DllImport("user32.dll")]
    private static extern bool ValidateRect(IntPtr hwnd, IntPtr rect);

    [DllImport("user32.dll")]
    private static extern int FillRect(IntPtr hdc, ref NativeRect rect, IntPtr brush);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern IntPtr BeginPaint(IntPtr hwnd, out PaintStruct paint);

    [DllImport("user32.dll")]
    private static extern bool EndPaint(IntPtr hwnd, ref PaintStruct paint);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool IsWindow(IntPtr hwnd);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool DestroyWindow(IntPtr hwnd);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern bool UnregisterClass(string className, IntPtr instance);

    [DllImport("gdi32.dll")]
    private static extern IntPtr GetStockObject(int objectType);

    [DllImport("gdi32.dll")]
    private static extern IntPtr CreateSolidBrush(uint colorRef);

    [DllImport("gdi32.dll")]
    private static extern bool DeleteObject(IntPtr objectHandle);

    [DllImport("gdi32.dll", SetLastError = true)]
    private static extern bool PatBlt(IntPtr hdc, int x, int y, int width, int height, int rop);

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr GetModuleHandle(string? moduleName);
}
