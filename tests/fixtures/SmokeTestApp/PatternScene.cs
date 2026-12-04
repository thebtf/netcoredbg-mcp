using System.Text.Json.Nodes;
using System.Windows.Forms;
using NativeDiscoveryFixture;

namespace SmokeTestApp;

internal sealed class PatternScene
{
    private readonly PatternCounters _events = new();
    private readonly CheckBox _toggle = new() { Name = "PatternToggle", Text = "Pattern option", AccessibleName = "Pattern option" };
    private readonly ComboBox _branch = new() { Name = "PatternBranch", AccessibleName = "Pattern branch", DropDownStyle = ComboBoxStyle.DropDownList };
    private readonly HScrollBar _range = new() { Name = "PatternRange", AccessibleName = "Pattern range", Minimum = 0, Maximum = 10, SmallChange = 1, LargeChange = 1, Width = 140 };
    private readonly TrackBar _unsupported = new() { Name = "PatternUnsupportedRange", Minimum = 0, Maximum = 10, AutoSize = false, Height = 24 };
    private int _unsupportedChanges;
    private readonly ListBox _list = new() { Name = "PatternList", AccessibleName = "Pattern list", SelectionMode = SelectionMode.MultiSimple, Height = 64 };
    internal GroupBox Root { get; } = new() { Name = "PatternGroup", AccessibleName = "PatternGroup", Location = new(10, 52), Size = new(245, 250) };

    private readonly Button _button = new() { Name = "PatternInvoke", Text = "Pattern action", AccessibleName = "Pattern action" };

    internal PatternScene()
    {
        var button = _button;
        _branch.Items.Add("Pattern leaf");
        for (var i = 0; i < 3; ++i) _list.Items.Add($"Pattern item {i}");
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERN_PRESELECT") == "1") _list.SetSelected(2, true);
        var panel = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false };
        panel.Controls.AddRange([button, _toggle, _branch, _range, _list, _unsupported]);
        Root.Controls.Add(panel);
        button.Click += (_, _) => _events.Invoked();
        button.MouseDown += (_, _) => _events.PointerPressed();
        _toggle.CheckedChanged += (_, _) => _events.ToggleChanged(_toggle.Checked);
        _branch.DropDown += (_, _) => _events.ExpansionChanged(true);
        _branch.DropDownClosed += (_, _) => _events.ExpansionChanged(false);
        _range.ValueChanged += (_, _) => _events.ValueChanged();
        _unsupported.ValueChanged += (_, _) => ++_unsupportedChanges;
        _list.SelectedIndexChanged += (_, _) => _events.SelectionChanged();
    }

    internal bool OpenDropdown()
    {
        if (_branch.DroppedDown) return false;
        _branch.DroppedDown = true;
        return _branch.DroppedDown;
    }

    internal bool ReplaceButton()
    {
        if (_button.Name != "PatternInvoke" || _button.Parent is not { } panel) return false;
        _button.Name = "RetiredPatternInvoke";
        _button.Text = _button.AccessibleName = "Retired pattern action";
        var replacement = new Button { Name = "PatternInvoke", Text = "Pattern action", AccessibleName = "Pattern action" };
        replacement.Click += (_, _) => _events.ReplacementInvoked();
        replacement.MouseDown += (_, _) => _events.PointerPressed();
        panel.Controls.Add(replacement);
        return true;
    }

    internal JsonObject Observe()
    {
        var state = _events.Observe(_toggle.Checked, _branch.DroppedDown, _range.Value, _list.SelectedIndices.Cast<int>());
        state["unsupportedValue"] = _unsupported.Value;
        state["unsupportedChangedCount"] = _unsupportedChanges;
        return state;
    }
}
