using System.Runtime.InteropServices;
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
    private readonly Func<JsonObject>? _edges;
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
        if (PatternCounters.EdgeSceneEnabled)
        {
            var tri = new CheckBox { Name = "PatternTriState", Text = "Three states", ThreeState = true, CheckState = CheckState.Checked };
            var progress = new ProgressBar { Name = "PatternReadOnlyRange", Minimum = 0, Maximum = 10, Value = 4 };
            int changes = 0;
            var input = new PatternInputWitness(Root);
            Application.AddMessageFilter(input);
            Root.Disposed += (_, _) => Application.RemoveMessageFilter(input);
            tri.CheckStateChanged += (_, _) => ++changes;
            panel.Controls.AddRange([tri, progress]);
            _edges = () => PatternCounters.EdgeState(tri.CheckState switch
            { CheckState.Indeterminate => null, CheckState.Checked => true, _ => false }, changes, progress.Value, input.PointerDown, input.KeyDown);
        }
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

    private sealed class PatternInputWitness(Control root) : IMessageFilter
    {
        internal int PointerDown { get; private set; }
        internal int KeyDown { get; private set; }
        public bool PreFilterMessage(ref Message m)
        {
            if (m.Msg is not (0x0201 or 0x0204 or 0x0207 or 0x020B or 0x0100 or 0x0104)) return false;
            var target = Control.FromChildHandle(m.HWnd);
            if (target != root && (target is null || !root.Contains(target))) return false;
            if (m.Msg is 0x0100 or 0x0104) ++KeyDown; else ++PointerDown;
            return false;
        }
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

    private const uint LbGetSel = 0x0187;

    [DllImport("user32.dll", EntryPoint = "SendMessageW")]
    private static extern nint SendMessage(nint handle, uint message, nuint wParam, nint lParam);

    internal JsonArray ReadNativeSelection()
    {
        if (!_list.IsHandleCreated) throw new InvalidOperationException("The hosted list does not own its native window.");
        var selected = new JsonArray();
        for (int i = 0; i < _list.Items.Count; ++i)
        {
            var state = SendMessage(_list.Handle, LbGetSel, (nuint)i, 0);
            if (state < 0) throw new InvalidOperationException("The hosted list did not publish its native selection.");
            if (state > 0) selected.Add(i);
        }
        return selected;
    }

    internal JsonObject Observe()
    {
        var state = _events.Observe(_toggle.Checked, _branch.DroppedDown, _range.Value, _list.SelectedIndices.Cast<int>());
        if (_edges is not null) state["edges"] = _edges();
        state["unsupportedValue"] = _unsupported.Value;
        state["unsupportedChangedCount"] = _unsupportedChanges;
        return state;
    }
}
