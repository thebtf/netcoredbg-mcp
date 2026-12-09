using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;

namespace ProviderAttachFixture;

internal sealed class HeldModifierSelection
{
    internal ListBox List { get; } = new() { SelectionMode = SelectionMode.Extended };
    private readonly ListBoxItem[] _rows = new ListBoxItem[3];

    internal HeldModifierSelection()
    {
        AutomationProperties.SetAutomationId(List, "HeldModifierList");
        var prompt = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PROMPT_MODIFIERS") == "1";
        for (var index = 0; index < _rows.Length; index++)
        {
            var row = new ListBoxItem { Content = $"Held modifier row {index}", MinHeight = 28 };
            _rows[index] = row;
            AutomationProperties.SetAutomationId(row, prompt ? $"Row_{3 + index * 2}" : $"HeldModifierRow{index}");
            List.Items.Add(row);
        }
    }

    internal JsonObject Snapshot()
    {
        var rows = new JsonArray();
        var selected = new JsonArray();
        for (var index = 0; index < _rows.Length; index++)
        {
            var row = _rows[index];
            if (List.SelectedItems.Contains(row)) selected.Add(index);
            if (!row.IsVisible || !ReferenceEquals(List.ItemContainerGenerator.ContainerFromIndex(index), row) ||
                row.ActualWidth <= 0 || row.ActualHeight <= 0 || PresentationSource.FromVisual(row) is null)
                continue;
            var center = new Point(row.ActualWidth / 2, row.ActualHeight / 2);
            var screen = row.PointToScreen(center);
            var inList = List.PointFromScreen(screen);
            if (List.InputHitTest(inList) is not DependencyObject hit || (hit != row && !row.IsAncestorOf(hit)))
                continue;
            rows.Add(new JsonObject
            {
                ["id"] = AutomationProperties.GetAutomationId(row),
                ["point"] = new JsonObject { ["x"] = (int)Math.Round(screen.X), ["y"] = (int)Math.Round(screen.Y) },
            });
        }
        return new JsonObject
        {
            ["id"] = AutomationProperties.GetAutomationId(List),
            ["focusWithin"] = List.IsKeyboardFocusWithin,
            ["rows"] = rows,
            ["selected"] = selected,
        };
    }
}
