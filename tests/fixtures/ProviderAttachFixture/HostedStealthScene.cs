using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;

namespace ProviderAttachFixture;

internal sealed class HostedStealthScene(string directory, string role)
{
    private readonly DispatcherTimer _timer = new() { Interval = TimeSpan.FromMilliseconds(15) };
    private readonly long _deadline = Stopwatch.GetTimestamp();
    private readonly long _birth = GetBirth();
    private Window? _window, _replacement;
    private HostedForegroundGuard? _guard;
    private long _sequence;
    private int _keys, _pointerButtons, _pointerMoves;
    private bool _released, _retiring;

    internal static void StartIfHosted()
    {
        var role = Environment.GetEnvironmentVariable("NATIVE_STEALTH_FIXTURE_ROLE");
        var directory = Environment.GetEnvironmentVariable("NATIVE_STEALTH_FIXTURE_DIR");
        if (role is not ("original" or "foreign" or "target") || directory is null || !Directory.Exists(directory) ||
            Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true" ||
            Environment.GetEnvironmentVariable("RUNNER_ENVIRONMENT") != "github-hosted" ||
            Environment.GetEnvironmentVariable("GITHUB_REPOSITORY") != "thebtf/netcoredbg-mcp")
        {
            Application.Current.Shutdown(2);
            return;
        }
        new HostedStealthScene(directory, role).Start();
    }

    private void Start()
    {
        if (role == "original")
        {
            _window = CreateWindow("Original", Color.FromRgb(184, 50, 108));
            _guard = new HostedForegroundGuard(_window, directory);
            Show(_window);
        }
        _timer.Tick += Tick;
        _timer.Start();
        Record("ready");
    }

    private Window CreateWindow(string name, Color color)
    {
        var marker = new Border { Width = 220, Height = 130, Background = new SolidColorBrush(color) };
        var root = new Grid { Background = Brushes.Beige };
        root.Children.Add(marker);
        var focus = new Button { Content = "Owned witness", Width = 120, Height = 22, VerticalAlignment = VerticalAlignment.Bottom };
        AutomationProperties.SetAutomationId(focus, "HostedStealthWitness");
        root.Children.Add(focus);
        var window = new Window
        {
            Content = root,
            Title = "Hosted Stealth " + name,
            Width = 390,
            Height = 250,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = 32,
            Top = 44,
            ResizeMode = ResizeMode.NoResize,
            ShowActivated = false,
        };
        AutomationProperties.SetAutomationId(window, "HostedStealth" + name);
        System.Windows.Input.FocusManager.SetFocusedElement(window, focus);
        window.PreviewKeyDown += (_, _) => _keys++;
        window.PreviewKeyUp += (_, _) => _keys++;
        window.PreviewMouseDown += (_, _) => _pointerButtons++;
        window.PreviewMouseUp += (_, _) => _pointerButtons++;
        window.PreviewMouseWheel += (_, _) => _pointerButtons++;
        window.PreviewMouseMove += (_, _) => _pointerMoves++;
        window.Activated += (_, _) => Record("activated", window);
        window.Deactivated += (_, _) => Record("deactivated", window);
        return window;
    }

    private static void Show(Window window)
    {
        window.ShowActivated = true;
        window.Show();
        window.Activate();
    }

    private void Tick(object? sender, EventArgs e)
    {
        if (File.Exists(Path.Combine(directory, "decoy.command.json")) ||
            File.Exists(Path.Combine(directory, "stealth.exit")))
        {
            _timer.Stop();
            _guard?.End("exit");
            Record("exit");
            Application.Current.Shutdown();
            return;
        }
        if (Stopwatch.GetElapsedTime(_deadline) > TimeSpan.FromMinutes(2))
        {
            _timer.Stop();
            _guard?.End("expired");
            Record("expired");
            Application.Current.Shutdown(3);
            return;
        }
        if (role != "original" && !_released && File.Exists(Path.Combine(directory, "stealth.release")))
        {
            _released = true;
            _window = role == "target"
                ? CreateWindow("Target", Color.FromRgb(36, 59, 225))
                : CreateWindow("Foreign", Color.FromRgb(26, 196, 86));
            Show(_window);
            Record("released");
        }
        if (role == "original" && !_retiring && File.Exists(Path.Combine(directory, "stealth.retire")))
        {
            if (_replacement is null)
            {
                _replacement = CreateWindow("Replacement", Color.FromRgb(221, 40, 156));
                _replacement.Show();
                Record("replacement-staged", _replacement);
            }
            var expected = File.ReadAllText(Path.Combine(directory, "stealth.retire"));
            var foreground = GetForegroundWindow();
            if (uint.TryParse(expected, NumberStyles.None, CultureInfo.InvariantCulture, out var pid) &&
                GetWindowThreadProcessId(foreground, out var actual) != 0 && actual == pid && _window is { } original)
            {
                _retiring = true;
                var retired = Handle(original);
                _guard?.End("retirement");
                _guard = null;
                original.Close();
                _window = _replacement;
                Record("retired", retiredHwnd: retired);
            }
        }
        if (File.Exists(Path.Combine(directory, "stealth.sample")))
        {
            File.Delete(Path.Combine(directory, "stealth.sample"));
            Record("sample");
        }
    }

    private void Record(string stage, Window? window = null, long? retiredHwnd = null)
    {
        var guard = _guard?.Observation();
        var foreground = GetForegroundWindow();
        var thread = GetWindowThreadProcessId(foreground, out var owner);
        var hwnd = Handle(window ?? _window);
        var facts = new
        {
            sequence = ++_sequence,
            stage,
            role,
            pid = Environment.ProcessId,
            birthUtcTicks = _birth,
            utcTicks = DateTime.UtcNow.Ticks,
            qpc = Stopwatch.GetTimestamp(),
            hwnd,
            retiredHwnd,
            visible = (window ?? _window)?.IsVisible == true,
            foregroundHwnd = foreground.ToInt64(),
            foregroundPid = owner,
            foregroundThreadId = thread,
            keys = _keys,
            pointerButtons = _pointerButtons,
            pointerMoves = _pointerMoves,
            guard,
        };
        File.AppendAllText(Path.Combine(directory, "stealth-observations.jsonl"), JsonSerializer.Serialize(facts) + "\n");
    }

    private static long Handle(Window? window) => window is null ? 0 : new WindowInteropHelper(window).Handle.ToInt64();

    private static long GetBirth()
    {
        using var process = Process.GetCurrentProcess();
        return process.StartTime.ToUniversalTime().Ticks;
    }

    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
}
