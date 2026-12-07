using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Media;
using System.Windows.Threading;

namespace ProviderAttachFixture;

public partial class MainWindow : Window
{
    private static readonly Color InitialMarkerColor = Color.FromRgb(0x24, 0x3B, 0xE1);
    private static readonly Color InvokedMarkerColor = Color.FromRgb(0x1A, 0xC4, 0x56);
    private static readonly Color CoverColor = Color.FromRgb(0xDD, 0x28, 0x9C);

    private readonly string _root;
    private readonly DispatcherTimer _timer;
    private readonly ClipboardWitness? _clipboard;
    private long _sequence;
    private readonly string _processStartTicks;
    private int _invokeCount;
    private long _keyEvents, _textInputEvents, _siblingChanges;
    private readonly int? _exitedHelperPid;
    private readonly string? _role;
    private readonly bool _replacementHandled;
    private Border? _marker;
    private Button? _annotationButton;
    private TextBlock? _annotationText;
    private Button? _annotationOverlay;
    private PointerScene? _annotationPointer;
    private int _annotationOverlayClicks;
    private TextBox? _readOnlyWitness;
    private bool _replacing;

    public MainWindow() : this(false)
    {
    }

    private MainWindow(bool replacementHandled)
    {
        InitializeComponent();
        _replacementHandled = replacementHandled;
        using var process = System.Diagnostics.Process.GetCurrentProcess();
        _processStartTicks = process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture);
        _root = Environment.GetEnvironmentVariable("PROVIDER_ATTACH_ORACLE_DIR")
            ?? throw new InvalidOperationException("Missing fixture oracle directory.");
        _clipboard = ClipboardWitness.Start(_root);
        if (!replacementHandled && File.Exists(Path.Combine(_root, "helper.request")))
        {
            var start = new System.Diagnostics.ProcessStartInfo(
                Path.Combine(AppContext.BaseDirectory, "ProviderAttachFixture.exe"), "--provider-proof-child")
            {
                UseShellExecute = false,
                CreateNoWindow = true,
            };
            using var child = System.Diagnostics.Process.Start(start) ?? throw new InvalidOperationException();
            if (!child.WaitForExit(10_000) || child.ExitCode != 0)
                throw new InvalidOperationException("Owned proof child did not exit successfully.");
            _exitedHelperPid = child.Id;
        }
        _role = Environment.GetEnvironmentVariable("NATIVE_WPF_JOURNEY_ROLE");
        if (_role is "target" or "cover")
            PrepareJourneySurface();
        if (Environment.GetEnvironmentVariable("PROVIDER_TEXT_FIELD_PROOF") == "1")
        {
            _readOnlyWitness = new TextBox { IsReadOnly = true, Text = "read-only witness" };
            AutomationProperties.SetAutomationId(_readOnlyWitness, "providerReadOnlyTarget");
            ((Panel)SiblingBox.Parent).Children.Add(_readOnlyWitness);
        }
        TargetBox.Text = "initial target";
        SiblingBox.Text = "initial sibling";
        PreviewKeyDown += (_, _) => _keyEvents++;
        PreviewKeyUp += (_, _) => _keyEvents++;
        PreviewTextInput += (_, _) => _textInputEvents++;
        SiblingBox.TextChanged += (_, _) => _siblingChanges++;
        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        _timer.Tick += Observe;
        Loaded += (_, _) =>
        {
            if (Environment.GetEnvironmentVariable("PROVIDER_TEXT_FIELD_PROOF") == "read")
                TargetBox.Select(1, 4);
            if (Environment.GetEnvironmentVariable("NATIVE_WPF_JOURNEY_ANNOTATION_CLICK") == "1")
            {
                _annotationPointer = new PointerScene();
                _annotationPointer.Bind(this, _annotationButton);
            }
            _timer.Start();
        };
        Closed += (_, _) => { _timer.Stop(); _clipboard?.Dispose(); };
    }

    private void PrepareJourneySurface()
    {
        if (Application.Current is { } application)
            application.ShutdownMode = ShutdownMode.OnExplicitShutdown;
        WindowStyle = WindowStyle.None;
        ResizeMode = ResizeMode.NoResize;
        WindowStartupLocation = WindowStartupLocation.Manual;
        Left = 200;
        Top = 200;
        Width = 640;
        Height = 420;
        if (_role == "target" && Environment.GetEnvironmentVariable("NATIVE_WPF_JOURNEY_WIDE") == "1")
        {
            MinWidth = 1680;
            Width = MinWidth;
            Left = -320;
        }
        if (_role == "cover")
        {
            Title = "Provider attach cover";
            Topmost = true;
            ShowActivated = false;
            Background = new SolidColorBrush(CoverColor);
            Content = new TextBlock
            {
                Text = "cover",
                FontSize = 12,
                Foreground = Brushes.White,
                HorizontalAlignment = HorizontalAlignment.Right,
                VerticalAlignment = VerticalAlignment.Top,
                Margin = new Thickness(8),
            };
            return;
        }
        Background = new SolidColorBrush(Color.FromRgb(0xF3, 0xE2, 0xC1));
        _marker = new Border
        {
            Width = 520,
            Height = 300,
            HorizontalAlignment = HorizontalAlignment.Center,
            VerticalAlignment = VerticalAlignment.Center,
            Background = new SolidColorBrush(InitialMarkerColor),
        };
        var action = new Button
        {
            Content = "Record fixture action",
            Width = 220,
            Height = 34,
            Margin = new Thickness(0, 0, 0, 16),
            HorizontalAlignment = HorizontalAlignment.Center,
            VerticalAlignment = VerticalAlignment.Bottom,
        };
        AutomationProperties.SetAutomationId(action, "nativeBindingAction");
        action.Click += RecordAction;
        if (Environment.GetEnvironmentVariable("NATIVE_WPF_JOURNEY_ANNOTATIONS") == "1")
        {
            Left = -96;
            _annotationButton = action;
            _annotationText = new TextBlock
            {
                Text = "Annotation text witness", Width = 150, Height = 26, Background = Brushes.LightYellow,
                HorizontalAlignment = HorizontalAlignment.Right, VerticalAlignment = VerticalAlignment.Top,
                Margin = new Thickness(0, 55, 35, 0),
            };
            if (_replacementHandled)
            {
                _annotationText.Width = action.Width;
                _annotationText.Height = action.Height;
                _annotationText.HorizontalAlignment = action.HorizontalAlignment;
                _annotationText.VerticalAlignment = action.VerticalAlignment;
                _annotationText.Margin = action.Margin;
            }
            AutomationProperties.SetAutomationId(_annotationText, "nativeAnnotationText");
            _marker.Child = new Grid { Children = { action, _annotationText } };
        }
        else
        {
            _marker.Child = action;
        }
        Content = _marker;
    }

    private void RecordAction(object sender, RoutedEventArgs e)
    {
        _invokeCount++;
        if (_marker is not null)
            _marker.Background = new SolidColorBrush(InvokedMarkerColor);
    }

    private void Replace()
    {
        _replacing = true;
        _timer.Stop();
        try
        {
            var next = new MainWindow(replacementHandled: true)
            {
                Left = Left,
                Top = Top,
                Width = Width,
                Height = Height,
            };
            if (Application.Current is { } application)
                application.MainWindow = next;
            next.Show();
            Close();
        }
        finally
        {
            _replacing = false;
        }
    }

    private static object ScreenBounds(FrameworkElement element)
    {
        var topLeft = element.PointToScreen(new Point(0, 0));
        var bottomRight = element.PointToScreen(new Point(element.ActualWidth, element.ActualHeight));
        return new { left = topLeft.X, top = topLeft.Y, right = bottomRight.X, bottom = bottomRight.Y };
    }

    private bool OverlayReceivesCenter(Button overlay)
    {
        var center = overlay.TranslatePoint(new Point(overlay.ActualWidth / 2, overlay.ActualHeight / 2), this);
        for (var hit = InputHitTest(center) as DependencyObject; hit is Visual; hit = VisualTreeHelper.GetParent(hit))
            if (ReferenceEquals(hit, overlay)) return true;
        return false;
    }

    private void Observe(object? sender, EventArgs e)
    {
        if (_role == "target" && !_replacementHandled && !_replacing &&
            File.Exists(Path.Combine(_root, "replace.request")))
        {
            Replace();
            return;
        }
        if (_annotationPointer is not null && _annotationButton is { Parent: Grid layout } action)
        {
            var showOverlay = File.Exists(Path.Combine(_root, "overlay.request"));
            if (showOverlay && _annotationOverlay is null)
            {
                _annotationOverlay = new Button
                {
                    Content = "Same bounds decoy", Width = action.Width, Height = action.Height,
                    HorizontalAlignment = action.HorizontalAlignment, VerticalAlignment = action.VerticalAlignment, Margin = action.Margin,
                };
                AutomationProperties.SetAutomationId(_annotationOverlay, "nativeAnnotationOverlay");
                _annotationOverlay.Click += (_, _) => ++_annotationOverlayClicks;
                layout.Children.Add(_annotationOverlay);
                layout.UpdateLayout();
            }
            else if (!showOverlay && _annotationOverlay is { } overlay)
            {
                layout.Children.Remove(overlay);
                _annotationOverlay = null;
            }
            if (File.Exists(Path.Combine(_root, "move-annotation.request")) && action.Margin.Bottom == 16)
            {
                action.Margin = new Thickness(0, 0, 0, 86);
                layout.UpdateLayout();
            }
        }
        var exit = File.Exists(Path.Combine(_root, "exit.request"));
        var sequence = ++_sequence;
        var pointer = _annotationPointer?.Snapshot();
        if (pointer is not null) pointer["seq"] = sequence;
        var receipt = JsonSerializer.Serialize(new
        {
            pid = Environment.ProcessId,
            processStartTicks = _processStartTicks,
            hwnd = new System.Windows.Interop.WindowInteropHelper(this).Handle.ToInt64().ToString(CultureInfo.InvariantCulture),
            invokeCount = _invokeCount,
            annotationGeometry = _annotationButton is { } button && _annotationText is { } text
                ? new { button = ScreenBounds(button), text = ScreenBounds(text) } : null,
            sequence,
            pointer,
            annotationOverlay = _annotationOverlay is { } shown ? ScreenBounds(shown) : null,
            annotationOverlayReceivesCenter = _annotationOverlay is { } decoy && OverlayReceivesCenter(decoy),
            annotationOverlayClicks = _annotationOverlayClicks,
            target = _clipboard is null || TargetBox.Text == "initial target" ? TargetBox.Text : "[unexpected field]",
            selectionStart = TargetBox.SelectionStart,
            selectionLength = TargetBox.SelectionLength,
            selectedText = _clipboard is null ? TargetBox.SelectedText : TargetBox.SelectionLength == 0 ? "" : "[unexpected selection]",
            clipboard = _clipboard?.Sample(new System.Windows.Interop.WindowInteropHelper(this).Handle),
            fieldFocused = TargetBox.IsKeyboardFocused,
            sibling = _clipboard is null || SiblingBox.Text == "initial sibling" ? SiblingBox.Text : "[unexpected field]",
            keyEvents = _keyEvents,
            textInputEvents = _textInputEvents,
            siblingChanges = _siblingChanges,
            readOnlyWitness = _readOnlyWitness?.Text,
            headingWitness = _readOnlyWitness is null ? null : ((Panel)SiblingBox.Parent).Children.OfType<TextBlock>()
                .Where(element => AutomationProperties.GetAutomationId(element) == "providerAttachHeading")
                .Select(element => element.Text).ToArray(),
            exiting = exit,
            exitedHelperPid = _exitedHelperPid,
            lifecycle = File.Exists(Path.Combine(_root, "post-close.marker")) ? "post-close" :
                File.Exists(Path.Combine(_root, "post-disconnect.marker")) ? "post-disconnect" : "active",
        });
        var temporary = Path.Combine(_root, "app.tmp");
        var published = Path.Combine(_root, "app.json");
        File.WriteAllText(temporary, receipt);
        try
        {
            File.Move(temporary, published, overwrite: true);
        }
        catch (Exception error) when (error is IOException ||
            (error is UnauthorizedAccessException && File.Exists(published)))
        {
            // Windows may report access denied while the reader holds the previous snapshot.
            return;
        }
        if (exit)
        {
            Close();
            if (_role is "target" or "cover")
                Application.Current?.Shutdown();
        }
    }
}
