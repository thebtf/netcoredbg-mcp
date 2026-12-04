using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

/// <summary>
/// Opt-in focus scene for NCD-029. The fixture activates one of its own two windows and
/// puts keyboard focus on one named control, then publishes what its own window, control
/// and input system report. No other process's window is ever activated, and nothing here
/// reads a control the fixture does not own.
/// </summary>
internal sealed class FocusSceneState
{
    private const int ControlHeight = 26;
    private const int ControlWidth = 240;

    private Window? _main;
    private Window? _second;
    private TextBox? _controlA;
    private TextBox? _controlA2;
    private TextBox? _controlB;
    private Panel? _deferredParent;
    private ScrollViewer? _clip;
    private int _mainStateChanges, _secondStateChanges, _secondClosed;
    private string? _mainHandle;
    private string? _secondHandle;


    /// <summary>Adds the two main-window controls, so a mismatch inside one root is observable.</summary>
    internal void AddMainControls(StackPanel panel)
    {
        _controlA = CreateControl(
            DiscoveryContract.FocusControlAAutomationId,
            DiscoveryContract.FocusControlNameA,
            DiscoveryContract.FocusControlValueA);
        _controlA2 = CreateControl(
            DiscoveryContract.FocusControlA2AutomationId,
            DiscoveryContract.FocusControlNameA2,
            DiscoveryContract.FocusControlValueA2);
        panel.Children.Add(_controlA);
        panel.Children.Add(_controlA2);
    }

    internal void Start(Window main)
    {
        _main = main;
        _mainHandle = Handle(main);
        _second = CreateSecondWindow();
        _second.SourceInitialized += (_, _) => _secondHandle = Handle(_second);
        main.StateChanged += (_, _) => _mainStateChanges++;
        main.Activated += (_, _) =>
        {
            if (_deferredParent is not { } parent) return;
            _deferredParent = null;
            parent.Children.Add(_controlA2!);
            parent.UpdateLayout();
        };
        _second.StateChanged += (_, _) => _secondStateChanges++;
        _second.Closed += (_, _) => _secondClosed++;
        _second.Show();
        _second.UpdateLayout();
        _secondHandle ??= Handle(_second);
    }



    internal bool DeferControlUntilActivated()
    {
        if (_main is null || _main.IsActive || _second?.IsActive != true || _controlA2?.Parent is not Panel parent || _deferredParent is not null) return false;
        _deferredParent = parent;
        parent.Children.Remove(_controlA2);
        return true;
    }

    internal bool ClipRealizedControl()
    {
        if (_main?.IsActive != true || _controlA2?.Parent is not Panel panel || _controlA2.IsKeyboardFocused || _clip is not null) return false;
        var index = panel.Children.IndexOf(_controlA2);
        panel.Children.RemoveAt(index);
        var content = new StackPanel();
        content.Children.Add(new Border { Height = 200 });
        AutomationProperties.SetIsOffscreenBehavior(_controlA2, IsOffscreenBehavior.FromClip);
        content.Children.Add(_controlA2);
        _clip = new ScrollViewer { Height = 44, Content = content, CanContentScroll = false, VerticalScrollBarVisibility = ScrollBarVisibility.Hidden };
        panel.Children.Insert(index, _clip);
        _main.UpdateLayout();
        return _controlA2.IsLoaded;
    }

    private JsonObject? ClipObservation()
    {
        if (_clip is null || _controlA2 is null) return null;
        var peer = System.Windows.Automation.Peers.UIElementAutomationPeer.CreatePeerForElement(_controlA2);
        return new JsonObject
        {
            ["loaded"] = _controlA2.IsLoaded,
            ["top"] = _controlA2.TranslatePoint(new Point(), _clip).Y,
            ["viewport"] = _clip.ViewportHeight,
            ["providerOffscreen"] = peer?.IsOffscreen()
        };
    }

    internal void CloseRemainingWindow()
    {
        if (_second is not null && _secondClosed == 0) _second.Close();
    }

    private static TextBox CreateControl(string automationId, string name, string text)
    {
        var control = new TextBox
        {
            Text = text,
            Width = ControlWidth,
            Height = ControlHeight,
            Margin = new Thickness(0, 8, 0, 0),
        };
        AutomationProperties.SetAutomationId(control, automationId);
        AutomationProperties.SetName(control, name);
        return control;
    }

    private Window CreateSecondWindow()
    {
        _controlB = CreateControl(
            DiscoveryContract.FocusControlBAutomationId,
            DiscoveryContract.FocusControlNameB,
            DiscoveryContract.FocusControlValueB);

        var root = new GroupBox
        {
            Header = "focus",
            Content = _controlB,
            Padding = new Thickness(12),
            Margin = new Thickness(8),
        };
        AutomationProperties.SetAutomationId(root, DiscoveryContract.FocusRootAutomationIdB);
        AutomationProperties.SetName(root, DiscoveryContract.FocusRootAutomationIdB);

        var window = new Window
        {
            Title = DiscoveryContract.FocusWindowTitleB,
            Width = 360,
            Height = 200,
            MinWidth = 240,
            MinHeight = 130,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = 760,
            Top = 220,
            Content = root,
            // The scene's second window must not take activation when it appears: the peer
            // binds to the window it finds focused, and only an explicit command may move
            // this fixture's own focus.
            ShowActivated = false,
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.FocusWindowAutomationIdB);
        AutomationProperties.SetName(window, DiscoveryContract.FocusWindowTitleB);
        return window;
    }

    /// <summary>
    /// Activates one owned window and moves keyboard focus onto one of its controls. The
    /// action is refused when the keyboard focus did not land on that control, so a
    /// window the desktop did not let us bring forward can never be published as focused.
    /// </summary>
    internal bool TryFocus(string key, out string reason)
    {
        reason = string.Empty;
        Window? window;
        TextBox? control;
        switch (key)
        {
            case "A":
                (window, control) = (_main, _controlA);
                break;
            case "A2":
                (window, control) = (_main, _controlA2);
                break;
            case "B":
                (window, control) = (_second, _controlB);
                break;
            default:
                (window, control) = (null, null);
                break;
        }

        if (window is null || control is null)
        {
            reason = $"no owned focus control {key}";
            return false;
        }

        window.Activate();
        window.Focus();
        window.UpdateLayout();
        control.Focus();
        Keyboard.Focus(control);
        window.Dispatcher.Invoke(() => { }, DispatcherPriority.Input);
        if (!ReferenceEquals(Keyboard.FocusedElement, control))
        {
            reason = $"the owned window holding focus control {key} did not take keyboard focus";
            return false;
        }

        return true;
    }

    /// <summary>
    /// What the fixture itself observes now: which named control the keyboard is on, and
    /// for each owned window the handle, rectangle, DPI and every control's own identity,
    /// value, keyboard focus and physical rectangle.
    /// </summary>
    internal JsonObject Snapshot()
    {
        var keyboard = Keyboard.FocusedElement;
        var keyboardWindow = keyboard is DependencyObject d ? Window.GetWindow(d) : null;
        var foreground = GetForegroundWindow();
        var foregroundText = foreground.ToInt64().ToString(CultureInfo.InvariantCulture);
        using var process = System.Diagnostics.Process.GetCurrentProcess();
        var ranked = process.MainWindowHandle.ToInt64().ToString(CultureInfo.InvariantCulture);
        return new JsonObject
        {

            ["rankedWindowRole"] = ranked == _mainHandle ? "A" : ranked == _secondHandle ? "B" : null,
            ["focusFieldDeferred"] = _deferredParent is not null,
            ["clipA2"] = ClipObservation(),
            ["observedForegroundHwnd"] = foreground == IntPtr.Zero ? null : foreground.ToInt64(),
            ["observedForegroundPid"] = foreground != IntPtr.Zero && GetWindowThreadProcessId(foreground, out var fgPid) != 0 ? fgPid : null,
            ["foregroundRole"] = foregroundText == _mainHandle ? "A" : foregroundText == _secondHandle ? "B" : null,
            ["keyboardWindowRole"] = keyboardWindow is null ? null : ReferenceEquals(keyboardWindow, _main) ? "A" : ReferenceEquals(keyboardWindow, _second) ? "B" : null,
            ["focused"] = KeyOf(keyboard),
            ["keyboard"] = AutomationIdOf(keyboard),
            ["windows"] = new JsonArray(
                WindowFact("A", _main, _mainHandle, DiscoveryContract.RootAutomationId, _controlA, _controlA2),
                WindowFact("B", _second, _secondHandle, DiscoveryContract.FocusRootAutomationIdB, _controlB)),
        };
    }

    private string? KeyOf(IInputElement? element)
    {
        if (ReferenceEquals(element, _controlA))
            return "A";
        if (ReferenceEquals(element, _controlA2))
            return "A2";
        return ReferenceEquals(element, _controlB) ? "B" : null;
    }

    private string? AutomationIdOf(IInputElement? element)
    {
        if (ReferenceEquals(element, _controlA))
            return DiscoveryContract.FocusControlAAutomationId;
        if (ReferenceEquals(element, _controlA2))
            return DiscoveryContract.FocusControlA2AutomationId;
        return ReferenceEquals(element, _controlB) ? DiscoveryContract.FocusControlBAutomationId : null;
    }

    private static JsonArray Controls(params TextBox?[] controls)
    {
        var array = new JsonArray();
        foreach (var control in controls)
        {
            if (control is null)
                continue;
            array.Add(new JsonObject
            {
                ["automationId"] = AutomationProperties.GetAutomationId(control),
                ["name"] = AutomationProperties.GetName(control),
                ["controlType"] = DiscoveryContract.FocusControlType,
                ["value"] = control.Text,
                ["hasKeyboardFocus"] = control.IsKeyboardFocused,
                ["rect"] = RectOf(control),
            });
        }

        return array;
    }

    private JsonObject WindowFact(string role, Window? window, string? handle, string rootId,
        params TextBox?[] controls)
    {
        var windowAutomationId = role == "A"
            ? DiscoveryContract.MainWindowAutomationId
            : DiscoveryContract.FocusWindowAutomationIdB;
        var closed = role == "B" && _secondClosed != 0;
        return new JsonObject
        {
            ["closedEvents"] = role == "B" ? _secondClosed : 0,
            ["minWidthDip"] = window?.MinWidth,
            ["minHeightDip"] = window?.MinHeight,
            ["role"] = role,
            ["automationId"] = windowAutomationId,
            ["handle"] = handle,
            ["visible"] = window?.IsVisible ?? false,
            ["rootAutomationId"] = rootId,
            ["title"] = window?.Title,
            ["visualState"] = window?.WindowState.ToString(),
            ["stateChanges"] = role == "A" ? _mainStateChanges : _secondStateChanges,
            ["rect"] = window is null || closed ? null : WindowRectOf(window),
            ["dpi"] = window is null || closed ? null : DpiOf(window),
            ["controls"] = closed ? new JsonArray() : Controls(controls),
        };
    }

    private static string? Handle(Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        return handle == IntPtr.Zero ? null : DiscoveryContract.HandleText(handle);
    }

    private static JsonObject? RectOf(FrameworkElement element)
    {
        try
        {
            var origin = element.PointToScreen(new Point(0, 0));
            var end = element.PointToScreen(new Point(element.ActualWidth, element.ActualHeight));
            return new JsonObject
            {
                ["x"] = Math.Round(origin.X, 2, MidpointRounding.AwayFromZero),
                ["y"] = Math.Round(origin.Y, 2, MidpointRounding.AwayFromZero),
                ["width"] = Math.Round(end.X - origin.X, 2, MidpointRounding.AwayFromZero),
                ["height"] = Math.Round(end.Y - origin.Y, 2, MidpointRounding.AwayFromZero),
            };
        }
        catch (InvalidOperationException)
        {
            return null;
        }
    }

    internal static JsonObject? WindowRectOf(Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        if (handle != IntPtr.Zero && GetWindowRect(handle, out var rect))
        {
            return new JsonObject
            {
                ["x"] = rect.Left,
                ["y"] = rect.Top,
                ["width"] = Math.Max(0, rect.Right - rect.Left),
                ["height"] = Math.Max(0, rect.Bottom - rect.Top),
            };
        }

        return null;
    }

    internal static int DpiOf(Window window)
        => (int)Math.Round(VisualTreeHelper.GetDpi(window).PixelsPerInchX);

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }

    [DllImport("user32.dll")]
    private static extern IntPtr GetForegroundWindow();



    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);

    [DllImport("user32.dll")]
    private static extern bool GetWindowRect(IntPtr handle, out NativeRect rect);
}
