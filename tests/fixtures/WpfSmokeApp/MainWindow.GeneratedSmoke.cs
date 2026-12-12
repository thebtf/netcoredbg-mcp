using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Threading;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Data;
using System.Windows.Interop;
using System.Runtime.CompilerServices;

namespace WpfSmokeApp;

internal static class FixtureEntry
{
    [STAThread]
    public static void Main()
    {
        if (Environment.GetEnvironmentVariable("WPF_SMOKE_GENERATED_JOURNAL") is not { Length: > 0 })
        {
            App.Main();
            return;
        }

        MainWindow.RunGeneratedFixture();
    }
}

public partial class MainWindow
{
    public static volatile int GeneratedMode;
    public static volatile int GeneratedToggle;
    public static volatile int GeneratedRow;

    private sealed record GeneratedGridRow(string Identity, string Effect) : System.ComponentModel.INotifyPropertyChanged
    {
        public string Effect { get; private set; } = Effect;
        public event System.ComponentModel.PropertyChangedEventHandler? PropertyChanged;

        public void SetEffect(string value)
        {
            Effect = value;
            PropertyChanged?.Invoke(this, new System.ComponentModel.PropertyChangedEventArgs(nameof(Effect)));
        }
    }

    private void ConfigureGeneratedSmoke()
    {
        if (Environment.GetEnvironmentVariable("WPF_SMOKE_GENERATED_JOURNAL") is not { Length: > 0 } journal)
            return;

        Title = "WPF Generated Smoke";
        WindowStartupLocation = WindowStartupLocation.CenterScreen;
        Width = 480;
        Height = 410;
        var panel = new StackPanel { Margin = new Thickness(20) };
        Content = panel;
        var radios = new[] { "Generic", "Scanning", "Transcribe" }
            .Select(label => new RadioButton { Content = label, GroupName = "GeneratedModes" }).ToArray();
        radios[0].IsChecked = true;
        var toggle = new CheckBox { Content = "Toggle setting" };
        var consumer = new TextBox { IsReadOnly = true, Text = "0" };
        var rowToggle = new CheckBox { Content = "Change row" };
        var rowNotify = new CheckBox { Content = "Notify row change" };
        var grid = new DataGrid
        {
            AutoGenerateColumns = false, IsReadOnly = true, CanUserAddRows = false,
            EnableRowVirtualization = false, Height = 100,
        };
        grid.Columns.Add(new DataGridTextColumn { Header = "Identity", Binding = new Binding(nameof(GeneratedGridRow.Identity)) });
        grid.Columns.Add(new DataGridTextColumn { Header = "Effect", Binding = new Binding(nameof(GeneratedGridRow.Effect)) });
        var apply = new Button { Content = "Apply action" };
        var applyCount = 0;
        var states = new List<object>();
        using var process = Process.GetCurrentProcess();
        var birthTicks = process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture);

        void Add(FrameworkElement element, string id)
        {
            AutomationProperties.SetAutomationId(element, id);
            panel.Children.Add(element);
        }

        void Publish(string cause)
        {
            var rows = (GeneratedGridRow[])grid.ItemsSource;
            states.Add(new
            {
                cause, mode = GeneratedMode, selected = radios.Select(button => button.IsChecked == true).ToArray(),
                toggle = GeneratedToggle, consumer = consumer.Text, row = GeneratedRow, effect = rows[0].Effect, applyCount,
            });
            File.WriteAllText(journal + ".tmp", JsonSerializer.Serialize(new
            {
                pid = Environment.ProcessId, birthTicks,
                hwnd = new WindowInteropHelper(this).Handle.ToInt64().ToString(CultureInfo.InvariantCulture),
                sequence = states.Count - 1, applyCount, states,
            }));
            File.Move(journal + ".tmp", journal, overwrite: true);
        }

        for (var index = 0; index < radios.Length; index++)
        {
            var mode = index;
            Add(radios[mode], $"GeneratedMode{mode}");
            radios[mode].Checked += (_, _) => { GeneratedMode = mode; Publish("radio"); };
        }
        Add(toggle, "GeneratedToggle");
        Add(consumer, "GeneratedConsumer");
        Add(rowToggle, "GeneratedRowToggle");
        Add(grid, "GeneratedGrid");
        Add(apply, "GeneratedApply");
        Add(rowNotify, "GeneratedRowNotify");
        grid.ItemsSource = new[] { new GeneratedGridRow("target", "disabled"), new GeneratedGridRow("decoy", "unchanged") };
        toggle.Checked += ToggleChanged;
        toggle.Unchecked += ToggleChanged;
        rowToggle.Checked += RowChanged;
        rowToggle.Unchecked += RowChanged;
        rowNotify.Checked += RowNotified;
        rowNotify.Unchecked += RowNotified;
        apply.Click += (_, _) => { applyCount++; Publish("apply"); };
        ContentRendered += Ready;

        void ToggleChanged(object sender, RoutedEventArgs args)
        {
            GeneratedToggle = toggle.IsChecked == true ? 1 : 0;
            consumer.Text = GeneratedToggle.ToString(CultureInfo.InvariantCulture);
            Publish("toggle");
        }

        void RowChanged(object sender, RoutedEventArgs args)
        {
            GeneratedRow = rowToggle.IsChecked == true ? 1 : 0;
            grid.ItemsSource = new[] { new GeneratedGridRow("target", GeneratedRow == 1 ? "enabled" : "disabled"), new GeneratedGridRow("decoy", "unchanged") };
            Publish("row");
        }

        void RowNotified(object sender, RoutedEventArgs args)
        {
            GeneratedRow = rowNotify.IsChecked == true ? 1 : 0;
            var rows = (GeneratedGridRow[])grid.ItemsSource;
            rows[0].SetEffect(GeneratedRow == 1 ? "enabled" : "disabled");
            grid.UpdateLayout();
            Publish("notify");
        }

        void Ready(object? sender, EventArgs args)
        {
            ContentRendered -= Ready;
            Publish("ready");
        }
    }

    private static volatile bool _samplingComplete;

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    internal static void RunGeneratedFixture()
    {
        var dispatcher = new Thread(() =>
        {
            try { App.Main(); }
            finally { _samplingComplete = true; }
        }) { Name = "Generated smoke UI" };
        dispatcher.SetApartmentState(ApartmentState.STA);
        dispatcher.Start();

        Thread.CurrentThread.Priority = ThreadPriority.Lowest;
        using var budget = new System.Threading.Timer(_ => _samplingComplete = true, null,
            TimeSpan.FromMinutes(4), Timeout.InfiniteTimeSpan);
        while (!_samplingComplete)
        {
            if (GeneratedMode is < 0 or > 2 || GeneratedToggle is not (0 or 1) || GeneratedRow is not (0 or 1))
                throw new InvalidOperationException("Generated control state outside its domain.");
        }
        dispatcher.Join();
    }
}
