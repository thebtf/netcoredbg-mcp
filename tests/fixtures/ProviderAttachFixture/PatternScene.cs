using System.Text.Json.Nodes;
using System.Windows.Automation;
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
    internal GroupBox Root { get; } = new() { Header = "Patterns" };

    internal PatternScene()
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
        var button = new Button { Content = "Pattern action" };
        AutomationProperties.SetAutomationId(button, "PatternInvoke");
        AutomationProperties.SetName(button, "Pattern action");
        button.Click += (_, _) => _events.Invoked();
        button.PreviewMouseDown += (_, _) => _events.PointerPressed();
        panel.Children.Add(button);
        panel.Children.Add(_toggle);
        panel.Children.Add(tree);
        panel.Children.Add(_range);
        panel.Children.Add(_list);
        if (NativeDiscoveryFixture.PatternCounters.EdgeSceneEnabled)
        {
            var tri = new CheckBox { Content = "Three states", IsThreeState = true, IsChecked = true };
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

    internal JsonObject Observe()
    {
        var state = _events.Observe(_toggle.IsChecked == true, _branch.IsExpanded, _range.Value,
            Enumerable.Range(0, _list.Items.Count).Where(i => _list.Items[i] is ListBoxItem { IsSelected: true }));
        if (_edges is not null) state["edges"] = _edges();
        return state;
    }
}
