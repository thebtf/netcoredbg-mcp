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
    private int _checked, _unchecked, _expanded, _collapsed;
    private int _valueChanged, _selectionChanged;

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
        panel.Children.Add(_toggle);
        panel.Children.Add(tree);
        panel.Children.Add(_range);
        panel.Children.Add(_list);
        Root.Content = panel;

        _toggle.Checked += (_, _) => ++_checked;
        _toggle.Unchecked += (_, _) => ++_unchecked;
        _branch.Expanded += (_, e) => { if (ReferenceEquals(e.OriginalSource, _branch)) ++_expanded; };
        _branch.Collapsed += (_, e) => { if (ReferenceEquals(e.OriginalSource, _branch)) ++_collapsed; };
        _range.ValueChanged += (_, _) => ++_valueChanged;
        _list.SelectionChanged += (_, _) => ++_selectionChanged;
    }

    internal JsonObject Observe()
    {
        var selected = new JsonArray();
        for (var index = 0; index < _list.Items.Count; index++)
        {
            if (_list.Items[index] is ListBoxItem item && item.IsSelected)
                selected.Add(index);
        }

        return new JsonObject
        {
            ["checked"] = _toggle.IsChecked == true,
            ["expanded"] = _branch.IsExpanded,
            ["checkedCount"] = _checked,
            ["uncheckedCount"] = _unchecked,
            ["expandedCount"] = _expanded,
            ["collapsedCount"] = _collapsed,
            ["value"] = _range.Value,
            ["valueChangedCount"] = _valueChanged,
            ["selected"] = selected,
            ["selectionChangedCount"] = _selectionChanged,
        };
    }
}
