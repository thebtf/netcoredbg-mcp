using System.Text.Json.Nodes;
using Avalonia.Automation;
using Avalonia.Controls;
using NativeDiscoveryFixture;

namespace AvaloniaSmokeApp;

internal sealed class PatternScene
{
    private readonly PatternCounters _events = new();
    private readonly CheckBox _toggle = new() { Content = "Pattern option" };
    private readonly ComboBox _branch = new();
    private readonly Slider _range = new() { Minimum = 0, Maximum = 10, Width = 180 };
    private readonly ListBox _list = new() { SelectionMode = SelectionMode.Multiple, Height = 100 };
    private readonly Func<JsonObject>? _edges;
    internal Control Root { get; }

    private readonly Button _button = new() { Content = "Pattern action" };
    private readonly StackPanel _panel = new();

    internal PatternScene()
    {
        var button = _button;
        Identify(button, "PatternInvoke", "Pattern action");
        Identify(_toggle, "PatternToggle", "Pattern option");
        Identify(_branch, "PatternBranch", "Pattern branch");
        Identify(_range, "PatternRange", "Pattern range");
        Identify(_list, "PatternList", "Pattern list");
        _branch.Items.Add("Pattern leaf");
        for (int i = 0; i < 3; ++i)
        {
            var item = new ListBoxItem { Content = $"Pattern item {i}" };
            Identify(item, $"PatternItem{i}", $"Pattern item {i}");
            _list.Items.Add(item);
        }
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERN_PRESELECT") == "1") _list.SelectedIndex = 2;
        var panel = _panel;
        panel.Children.Add(button);
        panel.Children.Add(new DiscoveryRoot("pattern-toggle", _toggle, "PatternToggleScope"));
        panel.Children.Add(_branch);
        panel.Children.Add(_range);
        if (PatternCounters.EdgeSceneEnabled)
        {
            var tri = new CheckBox { Content = "Three states", IsThreeState = true, IsChecked = true };
            Identify(tri, "PatternTriState", "Three states");
            var progress = new ProgressBar { Minimum = 0, Maximum = 10, Value = 4, Height = 12 };
            Identify(progress, "PatternReadOnlyRange", "Read-only range");
            int changes = 0, pointerDown = 0, keyDown = 0;
            panel.AddHandler(Avalonia.Input.InputElement.PointerPressedEvent, (_, _) => ++pointerDown,
                Avalonia.Interactivity.RoutingStrategies.Tunnel, handledEventsToo: true);
            panel.AddHandler(Avalonia.Input.InputElement.KeyDownEvent, (_, _) => ++keyDown,
                Avalonia.Interactivity.RoutingStrategies.Tunnel, handledEventsToo: true);
            tri.IsCheckedChanged += (_, _) => ++changes;
            panel.Children.Add(tri);
            panel.Children.Add(progress);
            _edges = () => PatternCounters.EdgeState(tri.IsChecked, changes, progress.Value, pointerDown, keyDown);
        }
        panel.Children.Add(_list);
        var group = new DiscoveryRoot("patterns", panel);
        Identify(group, "PatternGroup", "PatternGroup");
        Root = group;
        button.Click += (_, _) => _events.Invoked();
        button.AddHandler(Avalonia.Input.InputElement.PointerPressedEvent, (_, _) => _events.PointerPressed(),
            Avalonia.Interactivity.RoutingStrategies.Tunnel, handledEventsToo: true);
        _toggle.IsCheckedChanged += (_, _) => _events.ToggleChanged(_toggle.IsChecked == true);
        _branch.DropDownOpened += (_, _) => _events.ExpansionChanged(true);
        _branch.DropDownClosed += (_, _) => _events.ExpansionChanged(false);
        _range.ValueChanged += (_, _) => _events.ValueChanged();
        _list.SelectionChanged += (_, _) => _events.SelectionChanged();
    }

    internal bool ReplaceButton()
    {
        if (AutomationProperties.GetAutomationId(_button) != "PatternInvoke") return false;
        Identify(_button, "RetiredPatternInvoke", "Retired pattern action");
        _button.Content = "Retired pattern action";
        var replacement = new Button { Content = "Pattern action" };
        Identify(replacement, "PatternInvoke", "Pattern action");
        replacement.Click += (_, _) => _events.ReplacementInvoked();
        replacement.AddHandler(Avalonia.Input.InputElement.PointerPressedEvent, (_, _) => _events.PointerPressed(),
            Avalonia.Interactivity.RoutingStrategies.Tunnel, handledEventsToo: true);
        _panel.Children.Add(replacement);
        return true;
    }

    private static void Identify(Control control, string id, string name)
    {
        AutomationProperties.SetAutomationId(control, id);
        AutomationProperties.SetName(control, name);
    }

    internal JsonObject Observe()
    {
        var state = _events.Observe(_toggle.IsChecked == true, _branch.IsDropDownOpen, _range.Value,
            Enumerable.Range(0, _list.Items.Count).Where(i => _list.SelectedItems?.Contains(_list.Items[i]) == true));
        if (_edges is not null) state["edges"] = _edges();
        return state;
    }
}
