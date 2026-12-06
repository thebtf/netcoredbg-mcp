using System.Diagnostics;
using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Windows.Automation;
using System.Windows.Automation.Peers;
using System.Windows.Automation.Provider;
using System.Windows.Controls;

namespace ProviderAttachFixture;

internal sealed class PatternScene
{
    private readonly CheckBox _toggle = new() { Content = "Pattern option" };
    private readonly TreeViewItem _branch = new() { Header = "Pattern branch" };
    private readonly Slider _range = new()
    {
        Minimum = 0,
        Maximum = 10,
        Value = 0,
        Width = 180,
        HorizontalAlignment = System.Windows.HorizontalAlignment.Left,
        Margin = new System.Windows.Thickness(0, 4, 0, 0),
    };
    private readonly ListBox _list = new()
    {
        SelectionMode = SelectionMode.Multiple,
        Width = 200,
        Height = 64,
        HorizontalAlignment = System.Windows.HorizontalAlignment.Left,
        Margin = new System.Windows.Thickness(0, 4, 0, 0),
    };
    private readonly NativeDiscoveryFixture.PatternCounters _events = new();

    private readonly Func<JsonObject>? _edges;
    private readonly CheckBox? _triState;
    internal GroupBox Root { get; } = new() { Header = "Patterns" };

    internal void PointerPressed() => _events.PointerPressed();

    internal PatternScene(string? oracle = null, Guid? heldInvoke = null, bool promptInvoke = false)
    {
        AutomationProperties.SetAutomationId(Root, "PatternGroup");
        AutomationProperties.SetAutomationId(_toggle, "PatternToggle");
        AutomationProperties.SetName(_toggle, "Pattern option");
        AutomationProperties.SetAutomationId(_branch, "PatternBranch");
        AutomationProperties.SetName(_branch, "Pattern branch");
        _branch.Items.Add(new TreeViewItem { Header = "Pattern leaf" });
        var tree = new TreeView();
        tree.Items.Add(_branch);

        AutomationProperties.SetAutomationId(_range, "PatternRange");
        AutomationProperties.SetName(_range, "Pattern range");

        // A short, non-virtualized list: three rows are realized at once, so the
        // selection evidence is about the items themselves rather than recycled
        // containers. Multiple mode lets SelectionItemPattern add rows without
        // synthesizing a modifier key.
        AutomationProperties.SetAutomationId(_list, "PatternList");
        VirtualizingStackPanel.SetIsVirtualizing(_list, false);
        for (var index = 0; index < 3; index++)
        {
            var item = new ListBoxItem { Content = $"Pattern item {index}" };
            AutomationProperties.SetAutomationId(item, $"PatternItem{index}");
            AutomationProperties.SetName(item, $"Pattern item {index}");
            _list.Items.Add(item);
        }

        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERN_PRESELECT") == "1")
            _list.SelectedIndex = 2;

        var panel = new StackPanel();
        var button = new Button { Content = promptInvoke ? "Save" : "Run the original receiver" };
        AutomationProperties.SetAutomationId(button, promptInvoke ? "btnSave" : "PatternInvoke");
        AutomationProperties.SetName(button, promptInvoke ? "Save" : "Pattern action");
        button.Click += (_, _) => _events.Invoked();
        if (!promptInvoke)
            button.PreviewMouseDown += (_, _) => PointerPressed();
        panel.Children.Add(button);
        if (oracle is not null && heldInvoke is Guid token)
        {
            var held = new HeldInvokeButton(oracle, token) { Content = "Held pattern action", Focusable = false, IsHitTestVisible = false };
            AutomationProperties.SetAutomationId(held, HeldInvokeButton.Id);
            AutomationProperties.SetName(held, "Held pattern action");
            held.Click += (_, _) => _events.Invoked();
            held.PreviewMouseDown += (_, _) => _events.PointerPressed();
            panel.Children.Add(held);
        }
        panel.Children.Add(_toggle);
        panel.Children.Add(tree);
        panel.Children.Add(_range);
        panel.Children.Add(_list);
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_EMPTY_SELECTION_WITNESS") == "1")
        {
            var empty = new EmptySelectionList { Height = 24 };
            AutomationProperties.SetAutomationId(empty, "PatternEmptyList");
            panel.Children.Add(empty);
        }
        if (NativeDiscoveryFixture.PatternCounters.EdgeSceneEnabled)
        {
            var tri = new CheckBox { Content = "Three states", IsThreeState = true, IsChecked = true };
            _triState = tri;
            AutomationProperties.SetAutomationId(tri, "PatternTriState");
            var progress = new ProgressBar { Minimum = 0, Maximum = 10, Value = 4, Height = 10 };
            AutomationProperties.SetAutomationId(progress, "PatternReadOnlyRange");
            int changes = 0, pointerDown = 0, keyDown = 0;
            Root.AddHandler(System.Windows.UIElement.PreviewMouseDownEvent,
                new System.Windows.Input.MouseButtonEventHandler((_, _) => ++pointerDown), true);
            Root.AddHandler(System.Windows.UIElement.PreviewKeyDownEvent,
                new System.Windows.Input.KeyEventHandler((_, _) => ++keyDown), true);
            tri.Checked += (_, _) => ++changes;
            tri.Unchecked += (_, _) => ++changes;
            tri.Indeterminate += (_, _) => ++changes;
            panel.Children.Add(tri);
            panel.Children.Add(progress);
            _edges = () => NativeDiscoveryFixture.PatternCounters.EdgeState(tri.IsChecked, changes, progress.Value, pointerDown, keyDown);
        }
        Root.Content = panel;

        _toggle.Checked += (_, _) => _events.ToggleChanged(true);
        _toggle.Unchecked += (_, _) => _events.ToggleChanged(false);
        _branch.Expanded += (_, e) => { if (ReferenceEquals(e.OriginalSource, _branch)) _events.ExpansionChanged(true); };
        _branch.Collapsed += (_, e) => { if (ReferenceEquals(e.OriginalSource, _branch)) _events.ExpansionChanged(false); };
        _range.ValueChanged += (_, _) => _events.ValueChanged();
        _list.SelectionChanged += (_, _) => _events.SelectionChanged();
    }

    internal void ExpandBranch() => _branch.IsExpanded = true;

    internal bool SetSharedToggleName(bool shared)
    {
        if (_triState is not { } tri) return false;
        AutomationProperties.SetName(tri, shared ? AutomationProperties.GetName(_toggle) : string.Empty);
        return true;
    }

    private sealed class EmptySelectionList : ListBox
    {
        protected override AutomationPeer OnCreateAutomationPeer() => new EmptySelectionPeer(this);

        private sealed class EmptySelectionPeer(ListBox owner) : ListBoxAutomationPeer(owner)
        {
            protected override List<AutomationPeer> GetChildrenCore() => [];
        }
    }

    private sealed class HeldInvokeButton(string oracle, Guid token) : Button
    {
        internal const string Id = "PatternHeldInvoke";
        private int _ordinal;

        protected override AutomationPeer OnCreateAutomationPeer() => new HeldInvokePeer(this);

        private void InvokeAndWithhold()
        {
            if (!IsEnabled) throw new ElementNotEnabledException();
            var ordinal = ++_ordinal;
            OnClick();
            Publish($"invoke-effect-{ordinal}", new
            {
                token = token.ToString("N"),
                pid = Environment.ProcessId,
                ordinal,
                automationId = Id,
                runtime = Environment.Version.ToString(),
                wpf = FileVersionInfo.GetVersionInfo(typeof(Button).Assembly.Location).ProductVersion,
            });
            var hold = Stopwatch.StartNew();
            var release = Path.Combine(oracle, "invoke-release");
            while (hold.Elapsed < TimeSpan.FromSeconds(20) && !File.Exists(release)) Thread.Sleep(20);
            Publish($"invoke-return-{ordinal}", new { released = File.Exists(release) });
        }

        private void Publish(string name, object value)
        {
            var path = Path.Combine(oracle, name + ".json");
            File.WriteAllText(path + ".tmp", JsonSerializer.Serialize(value));
            File.Move(path + ".tmp", path);
        }

        private sealed class HeldInvokePeer(HeldInvokeButton owner) : ButtonAutomationPeer(owner), IInvokeProvider
        {
            public override object GetPattern(PatternInterface patternInterface) =>
                patternInterface == PatternInterface.Invoke ? this : base.GetPattern(patternInterface);

            void IInvokeProvider.Invoke() => owner.InvokeAndWithhold();
        }
    }

    internal JsonObject Observe()
    {
        var state = _events.Observe(_toggle.IsChecked == true, _branch.IsExpanded, _range.Value,
            Enumerable.Range(0, _list.Items.Count).Where(i => _list.Items[i] is ListBoxItem { IsSelected: true }));
        if (_edges is not null) state["edges"] = _edges();
        return state;
    }
}
