using System.IO;
using System.Text.Json;
using System.Windows;
using System.Windows.Threading;

namespace ProviderAttachFixture;

public partial class MainWindow : Window
{
    private readonly string _root;
    private readonly DispatcherTimer _timer;
    private long _sequence;
    private readonly string _processStartTicks;
    private int _invokeCount;
    private readonly int? _exitedHelperPid;

    public MainWindow()
    {
        InitializeComponent();
        using var process = System.Diagnostics.Process.GetCurrentProcess();
        _processStartTicks = process.StartTime.ToUniversalTime().Ticks.ToString(System.Globalization.CultureInfo.InvariantCulture);
        _root = Environment.GetEnvironmentVariable("PROVIDER_ATTACH_ORACLE_DIR")
            ?? throw new InvalidOperationException("Missing fixture oracle directory.");
        if (File.Exists(Path.Combine(_root, "helper.request")))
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
        TargetBox.Text = "initial target";
        SiblingBox.Text = "initial sibling";
        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        _timer.Tick += Observe;
        Loaded += (_, _) => _timer.Start();
        Closed += (_, _) => _timer.Stop();
    }

    private void RecordAction(object sender, RoutedEventArgs e) => _invokeCount++;

    private void Observe(object? sender, EventArgs e)
    {
        var exit = File.Exists(Path.Combine(_root, "exit.request"));
        var lifecycle = File.Exists(Path.Combine(_root, "post-close.marker")) ? "post-close" :
            File.Exists(Path.Combine(_root, "post-disconnect.marker")) ? "post-disconnect" : "active";
        var receipt = JsonSerializer.Serialize(new
        {
            pid = Environment.ProcessId,
            processStartTicks = _processStartTicks,
            hwnd = new System.Windows.Interop.WindowInteropHelper(this).Handle.ToInt64().ToString(System.Globalization.CultureInfo.InvariantCulture),
            invokeCount = _invokeCount,
            sequence = ++_sequence,
            target = TargetBox.Text,
            sibling = SiblingBox.Text,
            exiting = exit,
            exitedHelperPid = _exitedHelperPid,
            lifecycle,
        });
        var temporary = Path.Combine(_root, "app.tmp");
        File.WriteAllText(temporary, receipt);
        try
        {
            File.Move(temporary, Path.Combine(_root, "app.json"), overwrite: true);
        }
        catch (IOException)
        {
            // The consumer may still hold the old snapshot open on Windows.
            return;
        }
        if (exit)
            Close();
    }
}
