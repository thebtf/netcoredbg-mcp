using System.Globalization;
using Avalonia;
using Avalonia.Automation;
using Avalonia.Automation.Peers;
using Avalonia.Controls;
using Avalonia.Controls.ApplicationLifetimes;
using Avalonia.Input;
using Avalonia.Platform;
using Avalonia.Threading;
using NativeDiscoveryFixture;

namespace AvaloniaSmokeApp;

/// <summary>
/// Opt-in self-driving scene for NCD-028. Active only when
/// <c>NATIVE_DISCOVERY_ORACLE_DIR</c> is set; the plain smoke fixture is unchanged otherwise.
/// With <c>NATIVE_DISCOVERY_ROLE=decoy</c> the same binary runs a foreign single-window decoy.
/// </summary>
internal sealed class DiscoveryScene
{
    private readonly IClassicDesktopStyleApplicationLifetime _lifetime;
    private readonly string _directory;
    private readonly DiscoveryObservationWriter _writer;
    private readonly DispatcherTimer _timer;
    private readonly List<string> _appliedActions = new();
    private readonly List<DiscoveryWindowFact> _closedWindows = new();
    private readonly List<DiscoveryRejection> _rejections = new();
    private readonly DiscoveryInputTracker _input = new();
    private readonly DecoySceneState? _decoy;
    private ComposedCapture? _capture;
    private Border? _captureMarker;
    private TextBox? _captureEditor;
    private PatternScene? _patterns;

    private string _rejectionReason = string.Empty;

    private DiscoveryPostResult? _post;

    private long _sequence;
    private bool _exitRequested;
    private Window? _main;
    private TextBlock? _emptyReadMarker;
    private Window? _modal;
    private Window? _popup;
    private string? _mainHandle;
    private string? _modalHandle;
    private string? _popupHandle;

    private DiscoveryScene(IClassicDesktopStyleApplicationLifetime lifetime, string directory, bool decoy)
    {
        _lifetime = lifetime;
        _directory = directory;
        if (decoy)
            _decoy = new DecoySceneState();
        _writer = new DiscoveryObservationWriter(
            directory,
            decoy ? DiscoveryContract.DecoyObservationFileName : null);
        _timer = new DispatcherTimer
        {
            Interval = TimeSpan.FromMilliseconds(DiscoveryContract.PollIntervalMilliseconds),
        };
        _timer.Tick += OnTick;
    }

    public static void Run(IClassicDesktopStyleApplicationLifetime lifetime, string directory, bool decoy)
        => new DiscoveryScene(lifetime, directory, decoy).Start();

    private void Start()
    {
        _lifetime.ShutdownMode = ShutdownMode.OnExplicitShutdown;
        _main = _decoy is null
            ? CreateWindow("main", DiscoveryContract.MainTitle, 520, 320)
            : CreateDecoyWindow(_decoy);
        _lifetime.MainWindow = _main;
        _main.Show();
        _timer.Start();
        Publish(force: true);
    }

    private Window CreateWindow(string role, string title, int width, int height)
    {
        var marker = new TextBlock
        {
            Text = DiscoveryContract.MarkerName(role),
            FontSize = 14,
        };
        AutomationProperties.SetAutomationId(marker, DiscoveryContract.MarkerAutomationId);
        AutomationProperties.SetName(marker, DiscoveryContract.MarkerName(role));

        Control content;
        if (role == "main" && ComposedCapture.Enabled)
        {
            _capture = new ComposedCapture();
            _captureEditor = new TextBox { IsTabStop = false, Width = 180 };
            AutomationProperties.SetAutomationId(_captureEditor, ComposedCapture.Editor);
            AutomationProperties.SetName(_captureEditor, ComposedCapture.EditorName);
            _captureMarker = new Border
            {
                Width = 112, Height = 44, Margin = new Thickness(0, 36, 0, 0),
                Background = new Avalonia.Media.SolidColorBrush(Avalonia.Media.Color.FromRgb(
                    ComposedCapture.Red, ComposedCapture.Green, ComposedCapture.Blue)),
            };
            content = new DiscoveryRoot(role, new StackPanel { Children = { marker, _captureEditor, _captureMarker } });
        }
        else if (role == "main" && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERNS") == "1")
        {
            _patterns = new PatternScene();
            var markers = new StackPanel();
            markers.Children.Add(marker);
            if (Environment.GetEnvironmentVariable(DiscoveryContract.EmptyReadMarkerVariable) == "1")
            {
                _emptyReadMarker = new TextBlock { Text = "", MinWidth = 120, MinHeight = 18 };
                AutomationProperties.SetAutomationId(_emptyReadMarker, DiscoveryContract.EmptyReadMarkerAutomationId);
                AutomationProperties.SetName(_emptyReadMarker, "");
                markers.Children.Add(_emptyReadMarker);
            }
            // The released bridge-less reader resolves this subtree again for individual properties.
            // Its scoped marker reads must not re-enumerate unrelated pattern controls.
            var groups = new StackPanel { Children = { new DiscoveryRoot(role, markers), _patterns.Root } };
            content = new DiscoveryRoot(role, groups, "ProviderSelectorRoot");
            height = 420;
        }
        else
        {
            content = new DiscoveryRoot(role, marker);
        }
        var window = new Window
        {
            Title = title,
            Width = width,
            Height = height,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Content = content,
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.WindowAutomationId(role));
        window.Opened += (_, _) =>
        {
            window.Position = new PixelPoint(240, 240);
            CaptureHandle(role, window);
            if (role == "main" && _capture is not null)
                Win32Properties.AddWndProcHookCallback(window, ObserveComposedKey);
        };
        return window;
    }

    private IntPtr ObserveComposedKey(IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        _capture?.ObserveKey(hwnd, hwnd, message, wParam, lParam, _captureEditor?.IsFocused is true);
        return IntPtr.Zero;
    }

    private Window CreateDecoyWindow(DecoySceneState state)
    {
        var marker = new TextBlock
        {
            Text = state.MarkerText,
            FontSize = 14,
        };
        AutomationProperties.SetAutomationId(marker, DiscoveryContract.MarkerAutomationId);
        AutomationProperties.SetName(marker, DiscoveryContract.DecoyMarkerName);

        var action = new Button
        {
            Content = "Decoy action",
            Width = 120,
            HorizontalAlignment = Avalonia.Layout.HorizontalAlignment.Left,
        };
        AutomationProperties.SetAutomationId(action, DiscoveryContract.DecoyActionAutomationId);
        AutomationProperties.SetName(action, "Decoy action");
        action.Click += (_, _) => Interlocked.Increment(ref state.InvokeCount);

        var stack = new StackPanel { Spacing = 12 };
        stack.Children.Add(marker);
        stack.Children.Add(action);

        var window = new Window
        {
            Title = DiscoveryContract.DecoyTitle,
            Width = 320,
            Height = 200,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Content = new DiscoveryRoot(DiscoveryContract.RoleDecoy, stack),
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.DecoyWindowAutomationId);
        window.Opened += (_, _) =>
        {
            window.Position = new PixelPoint(720, 240);
            CaptureHandle("main", window);
        };
        window.Activated += (_, _) => Interlocked.Increment(ref state.ActivatedCount);
        window.AddHandler(InputElement.KeyDownEvent, (_, _) =>
            Interlocked.Increment(ref state.KeyCount), handledEventsToo: true);
        window.AddHandler(
            InputElement.PointerPressedEvent,
            (_, _) => Interlocked.Increment(ref state.MouseCount),
            Avalonia.Interactivity.RoutingStrategies.Tunnel,
            handledEventsToo: true);
        window.PropertyChanged += (_, change) =>
        {
            if (change.Property == Window.IsActiveProperty && change.NewValue is true)
                Interlocked.Increment(ref state.FocusCount);
        };

        // Avalonia reports window activation, never a control's own focus: a caller that
        // focuses or presses the decoy's child must move a child counter, otherwise a
        // child-scoped action would be invisible here and could pass as untouched.
        foreach (var child in new Control[] { marker, action })
        {
            child.GotFocus += (_, _) => Interlocked.Increment(ref state.ChildFocusCount);
            child.AddHandler(
                InputElement.PointerPressedEvent,
                (_, _) => Interlocked.Increment(ref state.ChildMouseCount),
                Avalonia.Interactivity.RoutingStrategies.Tunnel,
                handledEventsToo: true);
        }
        return window;
    }

    private void CaptureHandle(string role, Window window)
    {
        var handle = window.TryGetPlatformHandle();
        if (handle is null || handle.Handle == IntPtr.Zero)
            return;
        var text = handle.Handle.ToInt64().ToString(CultureInfo.InvariantCulture);
        switch (role)
        {
            case "main": _mainHandle = text; break;
            case "modal": _modalHandle = text; break;
            case "popup": _popupHandle = text; break;
        }
    }

    private void OnTick(object? sender, EventArgs e)
    {
        if (_exitRequested)
            return;

        var decoy = _decoy is not null;
        var command = DiscoveryCommands.TryRead(_directory, _sequence, decoy);
        if (command is null)
        {
            Publish();
            return;
        }

        _sequence = command.Sequence;
        if (!Apply(command))
        {
            _rejections.Add(new DiscoveryRejection(command.Sequence, command.Action, _rejectionReason));
            Publish(force: true);
            return;
        }
        _appliedActions.Add(command.Action);
        Publish(force: true);
    }

    /// <summary>
    /// Applies one command. Returns false when the fixture refuses it, leaving every
    /// window exactly as it was; the reason is in <see cref="_rejectionReason"/>.
    /// </summary>
    private bool Apply(DiscoveryCommand command)
    {
        _rejectionReason = string.Empty;
        if (_decoy is not null)
        {
            // The decoy answers the private freshness probe and exit, and refuses every UI
            // action: a sample republishes its own state at the asked sequence without
            // touching a window, a marker or a counter.
            if (command.Action == DiscoveryContract.Sample)
            {
                _decoy.AcknowledgeSample(command.Sequence);
                Publish(force: true);
                return true;
            }

            Interlocked.Exchange(ref _decoy.Sequence, command.Sequence);
            if (command.Action != DiscoveryContract.Exit)
                return Refuse("the decoy host only honours exit");
            Exit();
            return true;
        }

        switch (command.Action)
        {
            case DiscoveryContract.SnapshotSample when _capture is not null:
                return true;
            case ComposedCapture.Protect:
                return _capture is not null && _main?.TryGetPlatformHandle() is { } captureWindow &&
                    ComposedCapture.ProtectWindow(captureWindow.Handle) || Refuse("capture protection failed");
            case DiscoveryContract.OpenModal:
                if (_modal is not null)
                    return Refuse("a modal dialog is already open");
                OpenModal();
                return true;
            case DiscoveryContract.OpenPopup:
                if (_popup is not null)
                    return Refuse("an owned popup is already open");
                if (!_input.EverOpenedPopup)
                    return Refuse("open-popup only reopens: a scoped Enter must open the popup first");
                OpenPopup();
                return true;
            case DiscoveryContract.PostEnter:
                // A refusal never republishes an earlier post's evidence: the answer to
                // this sequence is a fresh refusal naming why no Enter was posted.
                _post = null;
                if (_popup is not null) return Refuse("an owned popup is already open");
                if (_modal is null)
                    return Refuse("no live modal to receive the scoped Enter");
                var posted = DiscoveryScopedInput.PostEnter(_input, _modalHandle, command.Sequence);
                _post = posted;
                if (!posted.Dispatched)
                    return Refuse(posted.Reason ?? "the scoped Enter was not posted");
                return true;
            case DiscoveryContract.ReplacePatternButton:
                return _patterns?.ReplaceButton() == true || Refuse("no original button to replace");
            case DiscoveryContract.PatternSample:
                return _patterns is not null || Refuse("pattern controls are not enabled");
            case DiscoveryContract.CloseChild:
                return CloseChild();
            case DiscoveryContract.Exit:
                Exit();
                return true;
            default:
                return Refuse("unknown action");
        }
    }

    private bool Refuse(string reason)
    {
        _rejectionReason = reason;
        return false;
    }

    private void OpenModal()
    {
        if (_modal is not null || _main is null)
            return;

        var modal = CreateWindow("modal", DiscoveryContract.ModalTitle, 380, 220);
        modal.Opened += (_, _) => AttachInputHook(modal);
        _modal = modal;
        modal.Closed += (_, _) =>
        {
            _input.Disarm();
            if (ReferenceEquals(_modal, modal))
            {
                _closedWindows.Add(Fact("modal", DiscoveryContract.ModalTitle, _modalHandle));
                _modal = null;
                Publish(force: true);
            }
        };
        // Same-process modal: ShowDialog returns only when the dialog closes.
        modal.ShowDialog(_main);
        Publish(force: true);
    }

    /// <summary>
    /// Arms the scoped expectation with the modal's own HWND and hooks that window's WndProc, so
    /// the synchronously dispatched key is observed without relying on Avalonia's input
    /// pipeline or keyboard focus. The popup is therefore opened from the message
    /// capture itself; the observation reports <c>capture = avalonia-win32-wndproc-hook</c>.
    /// </summary>
    private void AttachInputHook(Window window)
    {
        var handle = window.TryGetPlatformHandle();
        if (handle is null || handle.Handle == IntPtr.Zero)
            return;

        _input.Arm(DiscoveryContract.HandleText(handle.Handle), Environment.ProcessId);
        Win32Properties.AddWndProcHookCallback(window, OnWindowMessage);
    }

    private IntPtr OnWindowMessage(IntPtr hwnd, uint message, IntPtr wParam, IntPtr lParam, ref bool handled)
    {
        if (message is not (DiscoveryInputFact.MessageKeyDownId
            or DiscoveryInputFact.MessageKeyUpId or DiscoveryInputFact.MessageCharId))
            return IntPtr.Zero;

        var recipient = DiscoveryContract.HandleText(hwnd);
        if (!_input.ReportKey(DiscoveryInputFact.CaptureAvaloniaHook, (int)message, wParam.ToInt32(),
                recipient, _sequence, out _))
            return IntPtr.Zero;

        Dispatcher.UIThread.Post(() =>
        {
            OpenPopup();
            Publish(force: true);
        });
        return IntPtr.Zero;
    }

    private void OpenPopup()
    {
        if (_popup is not null || _main is null)
            return;

        var popup = CreateWindow("popup", DiscoveryContract.PopupTitle, 320, 200);
        popup.Closed += (_, _) =>
        {
            if (ReferenceEquals(_popup, popup))
            {
                _closedWindows.Add(Fact("popup", DiscoveryContract.PopupTitle, _popupHandle));
                _popup = null;
                _input.Rearm();
                Publish(force: true);
            }
        };
        _input.PopupShown();
        _popup = popup;
        popup.Show(_main);
    }

    /// <summary>
    /// Closes one owned child window. With no popup and no modal there is nothing this
    /// command owns to close, so it refuses: the main window is never a child, and a
    /// command that names a child must not close the window that owns the scene.
    /// </summary>
    private bool CloseChild()
    {
        if (_popup is not null)
        {
            _popup.Close();
            return true;
        }
        if (_modal is not null)
        {
            _modal.Close();
            return true;
        }
        return Refuse("no owned child window to close");
    }

    private void Exit()
    {
        _exitRequested = true;
        _timer.Stop();

        _popup?.Close();
        _modal?.Close();
        _main?.Close();
        _popup = null;
        _modal = null;
        _main = null;
        Publish(force: true);

        _lifetime.Shutdown();
    }

    private static DiscoveryWindowFact Fact(string role, string title, string? handle)
        => new(role, title, handle, Visible: false, OwnerHandle: null,
            PlatformHandleDescriptor: null, DiscoveryContract.MarkerName(role));

    private void Publish(bool force = false)
    {
        if (_decoy is not null)
        {
            _writer.Write(_decoy.Snapshot(_mainHandle, _main?.IsVisible ?? false, _exitRequested), force);
            return;
        }

        var live = new List<DiscoveryWindowFact>();
        if (_main is not null)
            live.Add(new DiscoveryWindowFact("main", _main.Title ?? string.Empty, _mainHandle,
                _main.IsVisible, null, null, DiscoveryContract.MarkerName("main")));
        if (_modal is not null)
            live.Add(new DiscoveryWindowFact("modal", _modal.Title ?? string.Empty, _modalHandle,
                _modal.IsVisible, _mainHandle, null, DiscoveryContract.MarkerName("modal")));
        if (_popup is not null)
            live.Add(new DiscoveryWindowFact("popup", _popup.Title ?? string.Empty, _popupHandle,
                _popup.IsVisible, _mainHandle, null, DiscoveryContract.MarkerName("popup")));

        var observation = DiscoveryObservation.Create(
            _sequence, live, _closedWindows, _appliedActions, _exitRequested, _rejections, _input.Snapshot(), _post);
        if (_capture is not null && _captureMarker is not null && _main?.TryGetPlatformHandle() is { } captureWindow)
        {
            var bounds = _captureMarker.Bounds;
            var center = _captureMarker.PointToScreen(new Point(bounds.Width / 2, bounds.Height / 2));
            observation["composedCapture"] = _capture.Snapshot(captureWindow.Handle, center.X, center.Y,
                _captureEditor!.IsFocused, _captureEditor.Text ?? string.Empty);
        }
        if (_patterns is not null) observation["patternControls"] = _patterns.Observe();
        if (_main is not null && _emptyReadMarker is not null)
            observation["emptyReadMarker"] = new System.Text.Json.Nodes.JsonObject
            {
                ["automationId"] = AutomationProperties.GetAutomationId(_emptyReadMarker),
                ["text"] = _emptyReadMarker.Text,
            };
        _writer.Write(observation, force);
    }
}

/// <summary>
/// Root container carrying <c>ScopedRoot</c>. Avalonia's <see cref="ContentControl"/> and
/// <see cref="Border"/> expose no control peer, so the root supplies its own to keep the
/// marker inside a selectable, named subtree.
/// </summary>
internal sealed class DiscoveryRoot : ContentControl
{
    public DiscoveryRoot(string role, Control content, string automationId = DiscoveryContract.RootAutomationId)
    {
        HorizontalContentAlignment = Avalonia.Layout.HorizontalAlignment.Left;
        VerticalContentAlignment = Avalonia.Layout.VerticalAlignment.Top;
        Content = content;
        AutomationProperties.SetAutomationId(this, automationId);
        AutomationProperties.SetName(this, automationId);
    }

    protected override AutomationPeer OnCreateAutomationPeer() => new DiscoveryRootPeer(this);

    private sealed class DiscoveryRootPeer : ContentControlAutomationPeer
    {
        public DiscoveryRootPeer(DiscoveryRoot owner) : base(owner)
        {
        }

        protected override AutomationControlType GetAutomationControlTypeCore()
            => AutomationControlType.Group;

        // ContentControlAutomationPeer hides the element by default; the discovery root
        // must stay addressable through the control view, as the WPF GroupBox is.
        protected override bool IsControlElementCore() => true;
        protected override bool IsContentElementCore() => true;
    }
}
