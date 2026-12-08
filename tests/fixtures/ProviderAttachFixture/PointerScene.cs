using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

// Records only messages received by this fixture window. No desktop hook or input synthesis.
internal sealed class PointerScene
{
    private const int Capacity = 256;
    private readonly record struct Packet(long Sequence, string Kind, int ClientX, int ClientY,
        int ScreenX, int ScreenY, bool Mapped, uint Dpi, bool Left, bool Right, int Delta, long Signature, bool Control);
    private readonly Queue<Packet> _packets = new(Capacity);
    private readonly Button _button = new() { Content = "Pointer target", Width = 120, Height = 32 };
    private readonly ScrollViewer _scroll = new()
    {
        Height = 62,
        VerticalScrollBarVisibility = ScrollBarVisibility.Visible,
        HorizontalScrollBarVisibility = ScrollBarVisibility.Visible,
        CanContentScroll = false,
    };
    private readonly DragScene? _drag = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_OWNED_DRAG") == "1" ? new() : null;
    private long _last;
    private (long Sequence, int Timestamp)? _leftDown;
    private int _clicks;
    private int _nonInvokeClicks;
    private TextBox? _nonInvoke;
    private TextBox? _independentChild;
    private GroupBox? _childParent;
    private int _independentChildClicks;
    private string? _providerForegroundHwnd;
    private uint? _providerActivationTick;
    private int _menusOpened;
    private int _doubleClicks;
    private ContextMenu? _menu;
    private IntPtr _hwnd;
    private TextBox? _hoverFocus;
    private int _focusChanges;

    internal void AddControls(Panel panel)
    {
        if (_drag is not null) { _drag.AddControls(panel); return; }
        AutomationProperties.SetAutomationId(_button, "PointerTarget");
        AutomationProperties.SetAutomationId(_scroll, "PointerScroll");
        _scroll.Content = new TextBlock
        {
            MinWidth = 2_400,
            Text = string.Join('\n', Enumerable.Range(1, 24).Select(n => $"Row {n}")),
        };
        _button.Click += (_, _) => ++_clicks;
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_ELEMENT_GESTURES") == "1")
        {
            _menu = new ContextMenu();
            _menu.Items.Add(new MenuItem { Header = "Original pointer menu action" });
            _button.ContextMenu = _menu;
            _menu.Opened += (_, _) => ++_menusOpened;
            _button.MouseDoubleClick += (_, e) => { if (e.ChangedButton == System.Windows.Input.MouseButton.Left) ++_doubleClicks; };
        }
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_OWNED_HOVER") == "1")
        {
            _hoverFocus = new TextBox { Text = "Focus stays here" };
            AutomationProperties.SetAutomationId(_hoverFocus, "PointerHoverFocus");
            panel.Children.Add(_hoverFocus);
        }
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SELECTOR_CLICK") == "1")
        {
            var scope = new GroupBox { Header = "Pointer click scope" };
            AutomationProperties.SetAutomationId(scope, "PointerClickScope");
            _nonInvoke = new TextBox { Text = "Pointer receiver", Width = 132, Height = 24 };
            AutomationProperties.SetAutomationId(_nonInvoke, "PointerNonInvoke");
            AutomationProperties.SetName(_nonInvoke, "Pointer receiver");
            _nonInvoke.AddHandler(System.Windows.Input.Mouse.PreviewMouseUpEvent,
                new System.Windows.Input.MouseButtonEventHandler((_, e) =>
                {
                    if (e.ChangedButton == System.Windows.Input.MouseButton.Left) ++_nonInvokeClicks;
                }), handledEventsToo: true);
            var receivers = new StackPanel();
            receivers.Children.Add(_button);
            receivers.Children.Add(_nonInvoke);
            scope.Content = receivers;
            panel.Children.Add(scope);

            _independentChild = new TextBox { Text = "Independent receiver", Focusable = false, Width = 180, Height = 30 };
            AutomationProperties.SetAutomationId(_independentChild, "PointerIndependentChild");
            _independentChild.AddHandler(System.Windows.Input.Mouse.PreviewMouseUpEvent,
                new System.Windows.Input.MouseButtonEventHandler((_, e) =>
                {
                    if (e.ChangedButton == System.Windows.Input.MouseButton.Left) ++_independentChildClicks;
                }), handledEventsToo: true);
            _childParent = new GroupBox { Content = _independentChild, Width = 200, HorizontalContentAlignment = HorizontalAlignment.Center };
            AutomationProperties.SetAutomationId(_childParent, "PointerChildParent");
            panel.Children.Add(_childParent);
        }
        else panel.Children.Add(_button);
        panel.Children.Add(_scroll);
        for (var index = 0; index < 2; index++)
        {
            var duplicate = new Button { Content = $"Ambiguous pointer target {index + 1}" };
            AutomationProperties.SetAutomationId(duplicate, "PointerAmbiguous");
            duplicate.Click += (_, _) => ++_clicks;
            panel.Children.Add(duplicate);
        }
    }

    internal void Bind(Window window, Button? observedButton = null)
    {
        if (observedButton is not null) observedButton.Click += (_, _) => ++_clicks;
        if (_nonInvoke is not null && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PHYSICAL_CLICK_BACKGROUND") == "1" &&
            Environment.GetEnvironmentVariable("NCD031_DISABLE_PROVIDER_SELF_ACTIVATION") != "1")
            _button.Click += (_, _) =>
            {
                _ = window.Activate();
                _providerForegroundHwnd = DiscoveryContract.HandleText(GetForegroundWindow());
                if (Environment.GetEnvironmentVariable("NCD031_FOREGROUND_ORDER") == "1")
                    _providerActivationTick = unchecked((uint)Environment.TickCount64);
            };
        _hwnd = new WindowInteropHelper(window).Handle;
        var source = HwndSource.FromHwnd(_hwnd) ?? throw new InvalidOperationException("Missing fixture window source.");
        source.AddHook(Receive);
        if (_hoverFocus is { } focus)
        {
            window.PreviewGotKeyboardFocus += (_, _) => ++_focusChanges;
            window.PreviewLostKeyboardFocus += (_, _) => ++_focusChanges;
            window.Loaded += (_, _) => focus.Focus();
        }
        window.Closed += (_, _) => { if (!source.IsDisposed) source.RemoveHook(Receive); };
    }

    private IntPtr Receive(IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        if (hwnd != _hwnd) return IntPtr.Zero;
        string? kind = message switch
        {
            0x0200 => "move",
            0x0201 => "left-down",
            0x0202 => "left-up",
            0x0203 => "left-double",
            0x0204 => "right-down",
            0x0205 => "right-up",
            0x0206 => "right-double",
            0x020A => "wheel",
            0x020E => "horizontal-wheel",
            _ => null,
        };
        if (kind is null)
        {
            if (_drag is not null && message is (0x0100 or 0x0101 or 0x0104 or 0x0105))
                _drag.ReceiveKey(message, wParam.ToInt32(), GetMessageExtraInfo().ToInt64());
            return IntPtr.Zero;
        }
        long coordinates = lParam.ToInt64(), flags = wParam.ToInt64();
        var original = new PixelPoint { X = unchecked((short)coordinates), Y = unchecked((short)(coordinates >> 16)) };
        var other = original;
        bool wheel = message is 0x020A or 0x020E;
        // The wheel messages carry screen pixels; button and move messages carry client pixels.
        bool mapped = wheel ? ScreenToClient(hwnd, ref other) : ClientToScreen(hwnd, ref other);
        var client = wheel ? other : original;
        var screen = wheel ? original : other;
        if (_packets.Count == Capacity) _packets.Dequeue();
        _packets.Enqueue(new Packet(++_last, kind, client.X, client.Y, screen.X, screen.Y, mapped,
            GetDpiForWindow(hwnd), (flags & 1) != 0, (flags & 2) != 0, wheel ? unchecked((short)(flags >> 16)) : 0,
            GetMessageExtraInfo().ToInt64(), (flags & 8) != 0));
        _leftDown = message == 0x0201 ? (_last, GetMessageTime()) : null;
        return IntPtr.Zero;
    }

    internal bool RenameReceiver()
    {
        if (_nonInvoke is null) return false;
        AutomationProperties.SetName(_nonInvoke, "Renamed pointer receiver");
        _nonInvoke.Margin = new Thickness(32, 0, 0, 0);
        _nonInvoke.UpdateLayout();
        return true;
    }

    // The HwndSource hook precedes WPF's input filter, which uses this same message time.
    internal long? LeftDownSequence(int timestamp) =>
        _leftDown is { } down && down.Timestamp == timestamp ? down.Sequence : null;

    internal bool CloseMenu()
    {
        if (_menu is not { IsOpen: true }) return false;
        _menu.IsOpen = false;
        return true;
    }

    internal JsonObject Snapshot(bool includeOrigin = false)
    {
        var rows = new JsonArray();
        foreach (var p in _packets)
            rows.Add(new JsonObject
            {
                ["seq"] = p.Sequence,
                ["kind"] = p.Kind,
                ["mapped"] = p.Mapped,
                ["clientX"] = p.ClientX,
                ["clientY"] = p.ClientY,
                ["screenX"] = p.ScreenX,
                ["screenY"] = p.ScreenY,
                ["dpi"] = p.Dpi,
                ["left"] = p.Left,
                ["right"] = p.Right,
                ["delta"] = p.Delta,
                ["signature"] = p.Signature,
                ["control"] = p.Control
            });
        var snapshot = new JsonObject
        {
            ["pid"] = Environment.ProcessId,
            ["processStartTicks"] = DiscoveryContract.ProcessStartTicks(),
            ["hwnd"] = DiscoveryContract.HandleText(_hwnd),
            ["lastSequence"] = _last,
            ["dropped"] = _last - rows.Count,
            ["packets"] = rows,
            ["buttonClicks"] = _clicks,
            ["nonInvokeClicks"] = _nonInvokeClicks,
            ["independentChildClicks"] = _independentChildClicks,
            ["childParentPoint"] = _childParent is { IsLoaded: true } parentControl ? ControlPoint(parentControl) : null,
            ["independentChildInterceptsParent"] = _childParent is { IsLoaded: true } parent &&
                _independentChild is { Focusable: false } child &&
                parent.InputHitTest(new Point(parent.ActualWidth / 2, parent.ActualHeight / 2)) is DependencyObject hit &&
                (hit == child || child.IsAncestorOf(hit)),
            ["providerForegroundHwnd"] = _providerForegroundHwnd,
            ["providerActivationTick"] = _providerActivationTick,
            ["nonInvokeName"] = _nonInvoke is null ? null : AutomationProperties.GetName(_nonInvoke),
            ["nonInvokePoint"] = _nonInvoke is { IsLoaded: true } receiver ? ControlPoint(receiver) : null,
            ["drag"] = _drag?.Snapshot(),
            ["menuOpens"] = _menusOpened,
            ["menuOpen"] = _menu?.IsOpen == true,
            ["menuOwnsButton"] = _menu?.PlacementTarget == _button,
            ["doubleClicks"] = _doubleClicks,
            ["dpi"] = GetDpiForWindow(_hwnd),
            ["foregroundHwnd"] = DiscoveryContract.HandleText(GetForegroundWindow()),
            ["cursor"] = GetPhysicalCursorPos(out var cursor) ? new JsonObject { ["x"] = cursor.X, ["y"] = cursor.Y } : null,
            ["focus"] = System.Windows.Input.Keyboard.FocusedElement is DependencyObject focused ? AutomationProperties.GetAutomationId(focused) : null,
            ["focusChanges"] = _focusChanges,
            ["mouseOverTarget"] = _button.IsMouseOver,
            ["buttonPoint"] = _button.IsLoaded && PresentationSource.FromVisual(_button) is not null ? ButtonPoint() : null,
            ["buttonBounds"] = _nonInvoke is not null && _button.IsLoaded && PresentationSource.FromVisual(_button) is not null
                ? ButtonBounds() : null,
            ["scrollOffset"] = _scroll.VerticalOffset,
            ["scrollExtent"] = _scroll.ScrollableHeight,
            ["scrollViewport"] = _scroll.ViewportHeight,
            ["horizontalOffset"] = _scroll.HorizontalOffset,
            ["horizontalExtent"] = _scroll.ScrollableWidth,
            ["horizontalViewport"] = _scroll.ViewportWidth
        };
        if (includeOrigin)
        {
            var origin = new PixelPoint();
            snapshot["clientOrigin"] = ClientToScreen(_hwnd, ref origin)
                ? new JsonObject { ["x"] = origin.X, ["y"] = origin.Y } : null;
        }
        return snapshot;
    }

    private JsonObject ButtonPoint() => ControlPoint(_button);

    private JsonObject ButtonBounds()
    {
        var start = _button.PointToScreen(new Point(0, 0));
        var end = _button.PointToScreen(new Point(_button.ActualWidth, _button.ActualHeight));
        return new JsonObject
        {
            ["left"] = (int)Math.Round(start.X), ["top"] = (int)Math.Round(start.Y),
            ["right"] = (int)Math.Round(end.X), ["bottom"] = (int)Math.Round(end.Y),
        };
    }

    private static JsonObject ControlPoint(FrameworkElement control)
    {
        var point = control.PointToScreen(new Point(control.ActualWidth / 2, control.ActualHeight / 2));
        return new JsonObject { ["x"] = (int)Math.Round(point.X), ["y"] = (int)Math.Round(point.Y) };
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PixelPoint { internal int X, Y; }
    [DllImport("user32.dll")] private static extern bool GetPhysicalCursorPos(out PixelPoint point);
    [DllImport("user32.dll")] private static extern bool ClientToScreen(IntPtr hwnd, ref PixelPoint point);
    [DllImport("user32.dll")] private static extern bool ScreenToClient(IntPtr hwnd, ref PixelPoint point);
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern IntPtr GetMessageExtraInfo();
    [DllImport("user32.dll")] private static extern int GetMessageTime();
    [DllImport("user32.dll")] private static extern bool AllowSetForegroundWindow(uint processId);

    internal bool IsMinimized() => IsIconic(_hwnd);

    // The disposable receiver grants the next helper ordinary activation only while it owns foreground.
    internal bool AllowFlashActivation() => GetForegroundWindow() == _hwnd && AllowSetForegroundWindow(uint.MaxValue);
}
