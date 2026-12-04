using System.Text.Json.Nodes;
using System.Windows.Forms;
using NativeDiscoveryFixture;

namespace SmokeTestApp;

internal sealed class PatternScene
{
    private readonly PatternCounters _events = new();
    private readonly CheckBox _toggle = new() { Name = "PatternToggle", Text = "Pattern option", AccessibleName = "Pattern option" };
    private readonly ComboBox _branch = new() { Name = "PatternBranch", AccessibleName = "Pattern branch", DropDownStyle = ComboBoxStyle.DropDownList };
    private readonly TrackBar _range = new() { Name = "PatternRange", AccessibleName = "Pattern range", Minimum = 0, Maximum = 10, AutoSize = false, Height = 28 };
    private readonly ListBox _list = new() { Name = "PatternList", AccessibleName = "Pattern list", SelectionMode = SelectionMode.MultiSimple, Height = 64 };
    internal GroupBox Root { get; } = new() { Name = "PatternGroup", AccessibleName = "PatternGroup", Location = new(10, 52), Size = new(245, 250) };

    internal PatternScene()
    {
        var button = new Button { Name = "PatternInvoke", Text = "Pattern action", AccessibleName = "Pattern action" };
        _branch.Items.Add("Pattern leaf");
        for (var i = 0; i < 3; ++i) _list.Items.Add($"Pattern item {i}");
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERN_PRESELECT") == "1") _list.SetSelected(2, true);
        var panel = new FlowLayoutPanel { Dock = DockStyle.Fill, FlowDirection = FlowDirection.TopDown, WrapContents = false };
        panel.Controls.AddRange([button, _toggle, _branch, _range, _list]);
        Root.Controls.Add(panel);
        button.Click += (_, _) => _events.Invoked();
        button.MouseDown += (_, _) => _events.PointerPressed();
        _toggle.CheckedChanged += (_, _) => _events.ToggleChanged(_toggle.Checked);
        _branch.DropDown += (_, _) => _events.ExpansionChanged(true);
        _branch.DropDownClosed += (_, _) => _events.ExpansionChanged(false);
        _range.ValueChanged += (_, _) => _events.ValueChanged();
        _list.SelectedIndexChanged += (_, _) => _events.SelectionChanged();
    }

    internal JsonObject Observe() => _events.Observe(_toggle.Checked, _branch.DroppedDown, _range.Value, _list.SelectedIndices.Cast<int>());
}
