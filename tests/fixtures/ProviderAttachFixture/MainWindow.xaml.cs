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

    public MainWindow()
    {
        InitializeComponent();
        _root = Environment.GetEnvironmentVariable("PROVIDER_ATTACH_ORACLE_DIR")
            ?? throw new InvalidOperationException("Missing fixture oracle directory.");
        TargetBox.Text = "initial target";
        SiblingBox.Text = "initial sibling";
        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        _timer.Tick += Observe;
        Loaded += (_, _) => _timer.Start();
        Closed += (_, _) => _timer.Stop();
    }

    private void Observe(object? sender, EventArgs e)
    {
        var exit = File.Exists(Path.Combine(_root, "exit.request"));
        var lifecycle = File.Exists(Path.Combine(_root, "post-close.marker")) ? "post-close" :
            File.Exists(Path.Combine(_root, "post-disconnect.marker")) ? "post-disconnect" : "active";
        var receipt = JsonSerializer.Serialize(new
        {
            pid = Environment.ProcessId,
            sequence = ++_sequence,
            target = TargetBox.Text,
            sibling = SiblingBox.Text,
            exiting = exit,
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
