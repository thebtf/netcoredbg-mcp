using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;

namespace ProviderAttachFixture;

internal sealed class SnapshotScene
{
    private const string LargeAutomationId = "SnapshotLargeText";
    private const int LargeCharacterCount = 270_000;

    private readonly StackPanel _panel = new();
    private readonly Button _changed = Item("SnapshotChanged");
    private readonly Button _kept = Item("SnapshotKept");
    private string? _lastLargeText;
    private string? _lastLargeDigest;
    internal GroupBox Root { get; } = new();

    internal TextBox? Large { get; }

    internal SnapshotScene(string? largeCase)
    {
        AutomationProperties.SetAutomationId(Root, "SnapshotGroup");
        Root.Content = _panel;
        _panel.Children.Add(_changed);
        _panel.Children.Add(_kept);

        if (largeCase is not ("1" or "selection")) return;
        var selection = largeCase == "selection";
        Large = new TextBox
        {
            Text = new string('L', selection ? 1_048_600 : LargeCharacterCount),
            IsReadOnly = true,
            AcceptsReturn = false,
            TextWrapping = TextWrapping.NoWrap,
            Width = 420,
            Height = 96,
            Margin = new Thickness(0, 8, 0, 0),
            HorizontalScrollBarVisibility = ScrollBarVisibility.Auto,
            VerticalScrollBarVisibility = ScrollBarVisibility.Disabled,
        };
        AutomationProperties.SetAutomationId(Large, LargeAutomationId);
        AutomationProperties.SetName(Large, LargeAutomationId);
        if (selection) Large.Select(Large.Text.Length - 1, 1);
    }

    private static Button Item(string id)
    {
        var item = new Button { Content = id };
        AutomationProperties.SetAutomationId(item, id);
        // Named explicitly so a `name` selector resolves the same control as `automation_id`,
        // instead of depending on how WPF derives a button's accessible name from its content.
        AutomationProperties.SetName(item, id);
        return item;
    }

    internal string? FocusedId => _changed.IsKeyboardFocused ? AutomationProperties.GetAutomationId(_changed)
        : _kept.IsKeyboardFocused ? AutomationProperties.GetAutomationId(_kept) : null;

    internal bool FocusButton(bool kept)
    {
        var target = kept ? _kept : _changed;
        return target.Focus() && target.IsKeyboardFocused;
    }

    internal bool Change()
    {
        if (!_changed.IsEnabled) return false;
        _changed.IsEnabled = false;
        _panel.Children.Add(Item("SnapshotAdded"));
        Root.UpdateLayout();
        return true;
    }

    /// <summary>
    /// The reverse of <see cref="Change"/>: re-enable the kept control and remove the added
    /// node, so a monitor in the same process can see the opposite transition.
    /// </summary>
    internal bool Restore()
    {
        var added = _panel.Children.OfType<Button>()
            .FirstOrDefault(item => AutomationProperties.GetAutomationId(item) == "SnapshotAdded");
        if (added is null || _changed.IsEnabled) return false;
        _panel.Children.Remove(added);
        _changed.IsEnabled = true;
        Root.UpdateLayout();
        return true;
    }

    internal JsonObject Observe()
    {
        var rows = new JsonObject { [AutomationProperties.GetAutomationId(Root)] = Root.IsEnabled };
        foreach (UIElement element in _panel.Children)
            rows.Add(AutomationProperties.GetAutomationId(element), element.IsEnabled);
        return rows;
    }

    internal JsonObject? ObserveLarge()
    {
        if (Large is null) return null;
        var text = Large.Text ?? string.Empty;
        if (!ReferenceEquals(text, _lastLargeText))
        {
            _lastLargeDigest = Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(text))).ToLowerInvariant();
            _lastLargeText = text;
        }
        return new JsonObject
        {
            ["length"] = text.Length,
            ["sha256"] = _lastLargeDigest,
            ["selectionStart"] = Large.SelectionStart,
            ["selectionLength"] = Large.SelectionLength,
        };
    }
}
