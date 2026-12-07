using System.Drawing;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;
using Interop.UIAutomationClient;

namespace ProviderAttachFixture;

internal static class PromptGridPointObservation
{
    [DllImport("user32.dll")] private static extern nint SetThreadDpiAwarenessContext(nint context);
    [DllImport("user32.dll")] private static extern nint WindowFromPoint(Point point);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(nint hwnd, out uint pid);

    internal static JsonObject Read(nint hwnd, string gridId, string rowId)
    {
        var previous = SetThreadDpiAwarenessContext((nint)(-4));
        if (previous == 0) return new() { ["status"] = "dpi-unavailable" };
        var result = new JsonObject { ["status"] = "unavailable" };
        try
        {
            using var automation = new UIA3Automation();
            var root = automation.FromHandle(hwnd);
            var grid = root.FindFirstDescendant(cf => cf.ByAutomationId(gridId));
            var row = grid?.FindFirstDescendant(cf => cf.ByAutomationId(rowId));
            if (grid is null || row is null || !Owned(root) || !Owned(grid) || !Owned(row)) return result;
            var bounds = row.BoundingRectangle;
            var provider = row.TryGetClickablePoint(out var point);
            if (!provider) point = new Point(bounds.X + bounds.Width / 2, bounds.Y + bounds.Height / 2);
            result["point"] = new JsonObject { ["x"] = point.X, ["y"] = point.Y };
            result["source"] = provider ? "provider" : "bounds-center";
            var receiver = WindowFromPoint(point);
            _ = GetWindowThreadProcessId(receiver, out uint pid);
            result["nativeReceiver"] = new JsonObject { ["hwnd"] = (long)receiver, ["pid"] = pid };
            result["root"] = Node(root);
            result["grid"] = Node(grid);
            result["row"] = Node(row);
            result["rowParent"] = Identity(row.Parent);
            if (row.Patterns.SelectionItem.TryGetPattern(out var selection) && selection.SelectionContainer.TryGetValue(out var container))
                result["selectionContainer"] = Identity(container);
            if (grid.Patterns.Grid.TryGetPattern(out var pattern))
            {
                if (pattern.RowCount.TryGetValue(out var rows)) result["gridRows"] = rows;
                if (pattern.ColumnCount.TryGetValue(out var columns)) result["gridColumns"] = columns;
            }
            var hit = automation.FromPoint(point);
            if (hit is null) { result["status"] = "no-hit"; return result; }
            if (!Owned(hit)) { result["status"] = "foreign-hit"; return result; }
            var walker = automation.TreeWalkerFactory.GetRawViewWalker();
            var textHit = hit.ClassName == "TextBlock";
            var cell = textHit ? walker.GetParent(hit) : hit;
            if (cell is not null && Owned(cell) && cell.ClassName == "DataGridCell")
            {
                if (cell.Patterns.GridItem.TryGetPattern(out var item))
                {
                    if (item.ContainingGrid.TryGetValue(out var itemGrid)) result["containingGrid"] = Identity(itemGrid);
                    if (item.Row.TryGetValue(out var index)) result["providerRow"] = index;
                    if (item.Column.TryGetValue(out var column)) result["providerColumn"] = column;
                }
                var sample = Node(cell);
                if (cell.Patterns.Value.TryGetPattern(out var value) && value.IsReadOnly.TryGetValue(out var readOnly))
                    sample["readOnly"] = readOnly;
                sample["invoke"] = cell.Patterns.Invoke.IsSupported;
                sample["selectionItem"] = cell.Patterns.SelectionItem.IsSupported;
                result["cell"] = sample;
            }
            var ancestry = new JsonArray();
            result["rawHitAncestry"] = ancestry;
            for (var node = hit; node is not null && ancestry.Count < 16 && Owned(node); node = walker.GetParent(node))
            {
                var sample = Node(node);
                if (textHit && ancestry.Count == 0)
                {
                    if (node.Properties.IsKeyboardFocusable.TryGetValue(out var focusable)) sample["keyboardFocusable"] = focusable;
                    sample["patterns"] = JsonSerializer.SerializeToNode(node.GetSupportedPatterns().Select(pattern => pattern.Id));
                    sample["hasRawChild"] = walker.GetFirstChild(node) is not null;
                    if (node.FrameworkAutomationElement is UIA3FrameworkAutomationElement uia &&
                        uia.NativeElement.GetCurrentPattern(UIA_PatternIds.UIA_LegacyIAccessiblePatternId)
                            is IUIAutomationLegacyIAccessiblePattern legacy)
                    {
                        sample["legacyIAccessible"] = new JsonObject
                        {
                            ["role"] = legacy.CurrentRole,
                            ["hasDefaultAction"] = !string.IsNullOrEmpty(legacy.CurrentDefaultAction),
                            ["state"] = legacy.CurrentState,
                        };
                    }
                }
                ancestry.Add(sample);
                if (node.Equals(root)) { result["status"] = "observed"; return result; }
            }
            result["status"] = "root-not-reached";
        }
        catch (Exception)
        {
            result["status"] = "uia-read-failed";
        }
        finally { _ = SetThreadDpiAwarenessContext(previous); }
        return result;
    }

    private static bool Owned(AutomationElement element) => element.Properties.ProcessId.TryGetValue(out var pid) && pid == Environment.ProcessId;

    private static JsonNode? Identity(AutomationElement? element) => element is not null && Owned(element) &&
        element.Properties.RuntimeId.TryGetValue(out var id) && id is { Length: >= 1 and <= 64 } ? JsonSerializer.SerializeToNode(id) : null;

    private static JsonObject Node(AutomationElement element)
    {
        var rect = element.BoundingRectangle;
        return new()
        {
            ["runtimeId"] = Identity(element), ["kind"] = element.ControlType.ToString(),
            ["class"] = element.ClassName, ["framework"] = element.Properties.FrameworkId.ValueOrDefault,
            ["bounds"] = new JsonObject { ["x"] = rect.X, ["y"] = rect.Y, ["width"] = rect.Width, ["height"] = rect.Height },
        };
    }
}
