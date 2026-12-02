using System.Globalization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Threading;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

/// <summary>
/// Opt-in self-driving scene for NCD-028. Active only when
/// <c>NATIVE_DISCOVERY_ORACLE_DIR</c> is set; the ordinary attach fixture keeps its
/// existing behaviour otherwise. With <c>NATIVE_DISCOVERY_ROLE=decoy</c> the same
/// binary runs a foreign single-window decoy instead.
/// </summary>
internal sealed class DiscoveryScene
{
    private readonly string _directory;
    private readonly DiscoveryObservationWriter _writer;
    private readonly DispatcherTimer _timer;
    private readonly List<string> _appliedActions = new();
    private readonly List<DiscoveryWindowFact> _closedWindows = new();
    private readonly List<DiscoveryRejection> _rejections = new();
    private readonly DiscoveryInputTracker _input = new();
    private readonly DecoySceneState? _decoy;

    private string _rejectionReason = string.Empty;

    private DiscoveryPostResult? _post;

    private long _sequence;
    private bool _exitRequested;
    private Window? _main;
    private Window? _modal;
    private Window? _popup;
    private string? _mainHandle;
    private string? _modalHandle;
    private string? _popupHandle;

    private DiscoveryScene(string directory, bool decoy)
    {
        _directory = directory;
        if (decoy)
            _decoy = new DecoySceneState();
        _writer = new DiscoveryObservationWriter(
            directory,
            decoy ? DiscoveryContract.DecoyObservationFileName : null);
        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(DiscoveryContract.PollIntervalMilliseconds) };
        _timer.Tick += OnTick;
    }

    public static void Run(string directory, bool decoy)
        => new DiscoveryScene(directory, decoy).Start(decoy);

    private void Start(bool decoy)
    {
        if (Application.Current is { } application)
            application.ShutdownMode = ShutdownMode.OnExplicitShutdown;

        if (decoy)
        {
            _main = CreateDecoyWindow();
            _main.Show();
        }
        else
        {
            _main = CreateWindow("main", DiscoveryContract.MainTitle, 520, 320);
            _main.Show();
        }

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

        var root = new GroupBox
        {
            Header = role,
            Content = marker,
            Padding = new Thickness(12),
            Margin = new Thickness(8),
        };
        AutomationProperties.SetAutomationId(root, DiscoveryContract.RootAutomationId);
        AutomationProperties.SetName(root, DiscoveryContract.RootAutomationId);

        var window = new Window
        {
            Title = title,
            Width = width,
            Height = height,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = 220,
            Top = 220,
            Content = root,
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.WindowAutomationId(role));
        AutomationProperties.SetName(window, title);
        window.SourceInitialized += (_, _) => CaptureHandle(role, window);
        return window;
    }

    private void CaptureHandle(string role, Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        if (handle == IntPtr.Zero)
            return;
        var text = handle.ToInt64().ToString(CultureInfo.InvariantCulture);
        switch (role)
        {
            case "main": _mainHandle = text; break;
            case "modal": _modalHandle = text; break;
            case "popup": _popupHandle = text; break;
        }
    }

    private Window CreateDecoyWindow()
    {
        var state = _decoy!;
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
            Height = 28,
            Margin = new Thickness(0, 12, 0, 0),
        };
        AutomationProperties.SetAutomationId(action, DiscoveryContract.DecoyActionAutomationId);
        action.Click += (_, _) => Interlocked.Increment(ref state.InvokeCount);

        var stack = new StackPanel();
        stack.Children.Add(marker);
        stack.Children.Add(action);

        var root = new GroupBox
        {
            Header = "decoy",
            Content = stack,
            Padding = new Thickness(12),
            Margin = new Thickness(8),
        };
        AutomationProperties.SetAutomationId(root, DiscoveryContract.RootAutomationId);
        AutomationProperties.SetName(root, DiscoveryContract.RootAutomationId);

        var window = new Window
        {
            Title = DiscoveryContract.DecoyTitle,
            Width = 320,
            Height = 200,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = 700,
            Top = 220,
            Content = root,
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.DecoyWindowAutomationId);
        AutomationProperties.SetName(window, DiscoveryContract.DecoyTitle);
        window.SourceInitialized += (_, _) => CaptureHandle("main", window);
        window.Activated += (_, _) => Interlocked.Increment(ref state.ActivatedCount);
        window.PreviewKeyDown += (_, _) => Interlocked.Increment(ref state.KeyCount);
        window.PreviewMouseDown += (_, _) => Interlocked.Increment(ref state.MouseCount);
        window.IsKeyboardFocusWithinChanged += (_, e) =>
        {
            if (e.NewValue is true)
                Interlocked.Increment(ref state.FocusCount);
        };
        return window;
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
    /// Applies one command. Returns false when the fixture refuses it, leaving the
    /// windows exactly as they were; the reason is in <see cref="_rejectionReason"/>.
    /// </summary>
    private bool Apply(DiscoveryCommand command)
    {
        _rejectionReason = string.Empty;
        if (_decoy is not null)
        {
            Interlocked.Exchange(ref _decoy.Sequence, command.Sequence);
            if (command.Action != DiscoveryContract.Exit)
                return Refuse("the decoy host only honours exit");
            Exit();
            return true;
        }

        switch (command.Action)
        {
            case DiscoveryContract.OpenModal:
                if (_modal is not null)
                    return Refuse("a modal dialog is already open");
                _main!.Dispatcher.BeginInvoke(new Action(OpenModal));
                return true;
            case DiscoveryContract.OpenPopup:
                if (_popup is not null)
                    return Refuse("an owned popup is already open");
                if (!_input.EverOpenedPopup)
                    return Refuse("open-popup only reopens: a scoped Enter must open the popup first");
                OpenPopup();
                return true;
            case DiscoveryContract.PostEnter:
                if (_modal is null)
                    return Refuse("no live modal to receive the scoped Enter");
                _post = DiscoveryScopedInput.PostEnter(_modalHandle, _input.Snapshot().ExpectedHandle);
                if (!_post.Posted)
                    return Refuse(_post.Reason ?? "the scoped Enter was not posted");
                return true;
            case DiscoveryContract.CloseChild:
                CloseChild();
                return true;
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

    private void AttachInputHook(string role, Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        if (handle == IntPtr.Zero)
            return;
        var source = HwndSource.FromHwnd(handle);
        if (source is null)
            return;

        // The scoped expectation is the modal's own HWND: only a message that really
        // arrives at this window proc can satisfy AC-028-2.
        if (role == "modal")
            _input.Arm(DiscoveryContract.HandleText(handle));

        source.AddHook((IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam, ref bool handled)
            => OnWindowMessage(hwnd, message, wParam));
    }

    /// <summary>
    /// Message-level capture for the modal window. A key message posted to this exact HWND
    /// reaches this hook whether or not the window holds keyboard focus, so a scoped Enter is
    /// a message this fixture really received rather than a global keystroke. WPF's routed
    /// KeyDown may not follow a posted message, so the popup is opened from here and the
    /// observation reports <c>capture = wpf-hwndsource-hook</c>.
    /// </summary>
    private IntPtr OnWindowMessage(IntPtr hwnd, int message, IntPtr wParam)
    {
        if (message is not (DiscoveryInputFact.MessageKeyDownId
            or DiscoveryInputFact.MessageKeyUpId or DiscoveryInputFact.MessageCharId))
            return IntPtr.Zero;

        var recipient = DiscoveryContract.HandleText(hwnd);
        if (!_input.ReportKey(DiscoveryInputFact.CaptureWpfHook, message, wParam.ToInt32(),
                recipient, _sequence, out _))
            return IntPtr.Zero;

        _main?.Dispatcher.InvokeAsync(() =>
        {
            OpenPopup();
            Publish(force: true);
        }, DispatcherPriority.Input);
        return IntPtr.Zero;
    }

    private void OpenModal()
    {
        if (_modal is not null || _main is null)
            return;

        var modal = CreateWindow("modal", DiscoveryContract.ModalTitle, 380, 220);
        modal.Owner = _main;
        modal.WindowStartupLocation = WindowStartupLocation.CenterOwner;
        modal.SourceInitialized += (_, _) => AttachInputHook("modal", modal);
        modal.ContentRendered += (_, _) => Publish(force: true);
        _modal = modal;
        try
        {
            // Same-process modal: ShowDialog blocks this dispatcher frame until the
            // dialog closes, which keeps the command loop honest about phase.
            modal.ShowDialog();
        }
        finally
        {
            _input.Disarm();
            if (ReferenceEquals(_modal, modal))
            {
                _closedWindows.Add(Fact("modal", DiscoveryContract.ModalTitle, _modalHandle));
                _modal = null;
            }
        }
    }

    private void OpenPopup()
    {
        if (_popup is not null || _main is null)
            return;

        var popup = CreateWindow("popup", DiscoveryContract.PopupTitle, 320, 200);
        popup.Owner = _main;
        popup.Left += 40;
        popup.Top += 40;
        popup.ContentRendered += (_, _) => Publish(force: true);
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
        _popup = popup;
        popup.Show();
    }

    private void CloseChild()
    {
        if (_popup is not null)
        {
            _popup.Close();
            return;
        }
        if (_modal is not null)
        {
            _modal.Close();
            return;
        }
        _main?.Close();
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

        if (Application.Current is { } application)
            application.Shutdown();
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
            live.Add(new DiscoveryWindowFact("main", _main.Title, _mainHandle, _main.IsVisible, null,
                null, DiscoveryContract.MarkerName("main")));
        if (_modal is not null)
            live.Add(new DiscoveryWindowFact("modal", _modal.Title, _modalHandle, _modal.IsVisible,
                _mainHandle, null, DiscoveryContract.MarkerName("modal")));
        if (_popup is not null)
            live.Add(new DiscoveryWindowFact("popup", _popup.Title, _popupHandle, _popup.IsVisible,
                _mainHandle, null, DiscoveryContract.MarkerName("popup")));

        var observation = DiscoveryObservation.Create(
            _sequence, live, _closedWindows, _appliedActions, _exitRequested, _rejections, _input.Snapshot(), _post);
        _writer.Write(observation, force);
    }
}
