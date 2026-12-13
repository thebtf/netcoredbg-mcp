using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Interop;
using System.Windows.Threading;

namespace CleanWindowsReceiver;

internal static class Program
{
    private const string OracleVariable = "NCD051_RECEIVER_ORACLE_DIR";

    [STAThread]
    private static int Main(string[] args)
    {
        using var process = Process.GetCurrentProcess();
        if (args.Length != 0 || !Environment.UserInteractive || process.SessionId == 0)
        {
            Console.Error.WriteLine("The receiver requires an interactive Windows session and no arguments.");
            return 2;
        }

        var oracle = Environment.GetEnvironmentVariable(OracleVariable);
        if (oracle is null || !Path.IsPathFullyQualified(oracle))
        {
            Console.Error.WriteLine($"Set {OracleVariable} to a fresh absolute directory.");
            return 2;
        }

        FileStream claim;
        try
        {
            oracle = Path.GetFullPath(oracle);
            var attributes = File.GetAttributes(oracle);
            if ((attributes & (FileAttributes.Directory | FileAttributes.ReparsePoint)) != FileAttributes.Directory ||
                Directory.EnumerateFileSystemEntries(oracle).Any())
                throw new IOException("The receiver directory must exist, be empty, and not be a reparse point.");
            claim = new FileStream(Path.Combine(oracle, ".receiver-lock"), FileMode.CreateNew, FileAccess.Write,
                FileShare.None, 1, FileOptions.DeleteOnClose);
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException)
        {
            Console.Error.WriteLine($"Receiver opt-in refused: {error.Message}");
            return 2;
        }

        using (claim)
            return Run(oracle, process.Id, process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture));
    }

    private static int Run(string oracle, int pid, string processStartTicks)
    {
        var application = new Application();
        var invokeCount = 0;
        var buttonPointerCount = 0;
        var button = new Button { Content = "Pattern action", Padding = new Thickness(12) };
        AutomationProperties.SetAutomationId(button, "PatternInvoke");
        AutomationProperties.SetName(button, "Pattern action");
        button.Click += (_, _) => ++invokeCount;
        button.PreviewMouseDown += (_, _) => ++buttonPointerCount;

        var effects = new StackPanel();
        effects.Children.Add(button);
        var smokeButton = new Button { Content = "Smoke action", Padding = new Thickness(4) };
        AutomationProperties.SetAutomationId(smokeButton, "SmokeInvoke");
        var smokeInvokes = 0;
        var smokePointerDown = 0;
        var smokeEffect = Path.Combine(oracle, "smoke-effect.json");
        string? arm = null;
        var publication = "unarmed";
        string? writeError = null;
        string? callbackUtcTicks = null;
        string? publicationUtcTicks = null;
        smokeButton.PreviewMouseDown += (_, _) => ++smokePointerDown;
        effects.Children.Add(smokeButton);
        var root = new GroupBox { Header = "main", Content = effects, Margin = new Thickness(12) };
        AutomationProperties.SetAutomationId(root, "ScopedRoot");
        var window = new Window { Title = "Discovery Main", Width = 320, Height = 180, Content = root };

        var commandPath = Path.Combine(oracle, "command.json");
        var observationPath = Path.Combine(oracle, "observation.json");
        var stagingPath = observationPath + ".tmp";
        var sequence = 0;
        int? exitSequence = null;
        smokeButton.Click += (_, _) =>
        {
            if (++smokeInvokes == 1 && arm is not null)
            {
                callbackUtcTicks = DateTime.UtcNow.Ticks.ToString(CultureInfo.InvariantCulture);
                try
                {
                    var body = JsonSerializer.Serialize(new { pid, processStartTicks, arm,
                        invokeCount = smokeInvokes, pointerCount = smokePointerDown });
                    File.WriteAllText(smokeEffect + ".tmp", body);
                    File.Move(smokeEffect + ".tmp", smokeEffect);
                    publicationUtcTicks = DateTime.UtcNow.Ticks.ToString(CultureInfo.InvariantCulture);
                    publication = "published";
                }
                catch (Exception error) when (error is IOException or UnauthorizedAccessException)
                {
                    publication = "write-failed";
                    writeError = error.Message;
                }
            }
            Publish(sequence, window);
        };
        var timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(100) };
        timer.Tick += (_, _) =>
        {
            var action = ReadCommand(commandPath, sequence + 1);
            switch (action)
            {
                case "smoke-arm":
                    if (arm is null && smokeInvokes == 0 && smokePointerDown == 0 && !File.Exists(smokeEffect))
                    {
                        arm = Guid.NewGuid().ToString("N");
                        publication = "armed";
                    }
                    Publish(++sequence, window);
                    break;
                case "pattern-sample":
                    Publish(++sequence, window);
                    break;
                case "exit":
                    window.Close();
                    exitSequence = sequence + 1;
                    break;
            }
        };
        window.ContentRendered += (_, _) =>
        {
            Publish(0, window);
            timer.Start();
        };
        window.Closed += (_, _) => timer.Stop();

        var result = application.Run(window);
        if (result != 0)
            return result;
        if (exitSequence is not int finalSequence)
            return 1;
        Publish(finalSequence, null);
        return 0;

        void Publish(int seq, Window? liveWindow)
        {
            var windows = new JsonArray();
            if (liveWindow is not null)
            {
                var handle = new WindowInteropHelper(liveWindow).Handle.ToInt64();
                if (handle <= 0 || !liveWindow.IsVisible)
                    throw new InvalidOperationException("The receiver main window has no visible HWND.");
                windows.Add(new JsonObject
                {
                    ["role"] = "main",
                    ["title"] = liveWindow.Title,
                    ["identityKind"] = "hwnd",
                    ["handle"] = handle.ToString(CultureInfo.InvariantCulture),
                    ["visible"] = liveWindow.IsVisible,
                    ["root"] = new JsonObject { ["automationId"] = AutomationProperties.GetAutomationId(root) },
                });
            }

            var observation = new JsonObject
            {
                ["schemaVersion"] = 1,
                ["seq"] = seq,
                ["pid"] = pid,
                ["processStartTicks"] = processStartTicks,
                ["observedUtcTicks"] = DateTime.UtcNow.Ticks.ToString(CultureInfo.InvariantCulture),
                ["debuggerAttached"] = Debugger.IsAttached,
                ["phase"] = liveWindow is null ? "exited" : "main",
                ["exitRequested"] = liveWindow is null,
                ["windows"] = windows,
                ["rejections"] = new JsonArray(),
                ["patternControls"] = new JsonObject
                {
                    ["invokeCount"] = invokeCount,
                    ["buttonPointerCount"] = buttonPointerCount,
                    ["replacementInvokeCount"] = 0,
                },
            };
            observation["smokeControls"] = new JsonObject
            {
                ["path"] = smokeEffect,
                ["automationId"] = AutomationProperties.GetAutomationId(smokeButton),
                ["arm"] = arm,
                ["invokeCount"] = smokeInvokes,
                ["pointerCount"] = smokePointerDown,
                ["publication"] = publication,
                ["writeError"] = writeError,
                ["callbackUtcTicks"] = callbackUtcTicks,
                ["publicationUtcTicks"] = publicationUtcTicks,
            };
            if (liveWindow is null)
                observation["cleanup"] = "closed-all";
            File.WriteAllText(stagingPath, observation.ToJsonString());
            File.Move(stagingPath, observationPath, overwrite: true);
        }
    }

    private static string? ReadCommand(string path, int expectedSequence)
    {
        if (!File.Exists(path))
            return null;
        try
        {
            using var input = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
            using var document = JsonDocument.Parse(input);
            var command = document.RootElement;
            return command.ValueKind == JsonValueKind.Object &&
                command.TryGetProperty("seq", out var sequence) && sequence.ValueKind == JsonValueKind.Number &&
                sequence.TryGetInt32(out var value) && value == expectedSequence &&
                command.TryGetProperty("action", out var action) && action.ValueKind == JsonValueKind.String
                ? action.GetString()
                : null;
        }
        catch (Exception error) when (error is FileNotFoundException or JsonException)
        {
            return null;
        }
    }
}
