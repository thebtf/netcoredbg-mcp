using System.Text.Json.Nodes;
using System.Windows.Automation;
using System.Windows.Controls;

namespace ProviderAttachFixture;

internal sealed class PatternScene
{
    private readonly CheckBox _toggle = new() { Content = "Pattern option" };
    private readonly TreeViewItem _branch = new() { Header = "Pattern branch" };
    private int _checked, _unchecked, _expanded, _collapsed;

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
        var panel = new StackPanel();
        panel.Children.Add(_toggle);
        panel.Children.Add(tree);
        Root.Content = panel;

        _toggle.Checked += (_, _) => ++_checked;
        _toggle.Unchecked += (_, _) => ++_unchecked;
        _branch.Expanded += (_, e) => { if (ReferenceEquals(e.OriginalSource, _branch)) ++_expanded; };
        _branch.Collapsed += (_, e) => { if (ReferenceEquals(e.OriginalSource, _branch)) ++_collapsed; };
    }

    internal JsonObject Observe() => new()
    {
        ["checked"] = _toggle.IsChecked == true,
        ["expanded"] = _branch.IsExpanded,
        ["checkedCount"] = _checked,
        ["uncheckedCount"] = _unchecked,
        ["expandedCount"] = _expanded,
        ["collapsedCount"] = _collapsed,
    };
}
