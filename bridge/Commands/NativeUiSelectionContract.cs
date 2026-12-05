using System.Globalization;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>
/// <c>ui_get_selected_item</c> as the installed release publishes it: the frozen schema and
/// docstring, the argument surface, and the released payload rows of both profiles. Every
/// member is pure — no UI Automation call, no window, no process — so this file is compiled
/// into the bridge, the standalone host and its contract checks.
///
/// The tool is strictly read-only: <c>readOnlyHint</c> and <c>idempotentHint</c> are both
/// true in the release, and nothing here can select, focus or click an item.
/// </summary>
internal static class NativeUiSelectionContract
{
    internal const string ToolSelectedItem = "ui_get_selected_item";

    /// <summary>The frozen <c>ui_get_selected_itemArguments</c> schema, byte for byte.</summary>
    internal const string SchemaSelectedItem =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["automation_id"],"title":"ui_get_selected_itemArguments","type":"object"}""";

    /// <summary>The released docstring of <c>ui_get_selected_item</c>, line for line.</summary>
    internal const string DescriptionSelectedItem = """
        Get the currently selected item in a list/grid control.

                Returns the selected item's name, index, and properties.
                Useful for verifying selection state after clicks or keyboard navigation.

                Note: FlaUI backend returns selection for the first item only.
                Use ui_find_element to inspect individual items for full multi-selection state.

                Args:
                    automation_id: AutomationId of the list/grid/combobox control
                    root_id: Optional AutomationId to scope search to a subtree
                    xpath: Optional XPath expression (FlaUI backend only)
                
        """;

    /// <summary>
    /// The released arguments. <c>ui_get_selected_item</c> publishes no
    /// <c>name</c> and no <c>control_type</c>: the container is named by its AutomationId.
    /// </summary>
    internal static readonly string[] SelectedItemArguments = ["automation_id", "root_id", "xpath"];

    internal static bool Publishes(string argument) =>
        SelectedItemArguments.Contains(argument, StringComparer.Ordinal);

    /// <summary>The two released selection-read methods.</summary>
    internal const string MethodSelectionPattern = "SelectionPattern";
    internal const string MethodSelectionItemScan = "SelectionItemPatternScan";

    /// <summary>
    /// The released empty answer. A container with nothing selected is not an error: it
    /// answers index <c>-1</c> and no identity, and <paramref name="method"/> records how
    /// the release looked.
    /// </summary>
    internal static JsonObject EmptyPayload(string method) => new()
    {
        ["index"] = -1,
        ["name"] = string.Empty,
        ["automationId"] = string.Empty,
        ["controlType"] = string.Empty,
        ["selected"] = false,
        ["selected_count"] = 0,
        ["method"] = method,
    };

    /// <summary>
    /// The released selected-item row of the FlaUI bridge profile: the published element
    /// row of the first selected item plus its index, the selection flag, the number
    /// selected, and the method. The row is cloned so the caller's data is not aliased.
    /// </summary>
    internal static JsonObject SelectedPayload(JsonObject elementRow, int index, int selectedCount, string method)
    {
        var payload = (JsonObject)elementRow.DeepClone();
        payload["index"] = index;
        payload["selected"] = true;
        payload["selected_count"] = selectedCount;
        payload["method"] = method;
        return payload;
    }

    /// <summary>
    /// The released pywinauto selected-item row: four keys, because that backend's reader
    /// carries no class name, rectangle or control-type flags. A fractional or negative
    /// index is the released <c>-1</c> miss.
    /// </summary>
    internal static JsonObject FallbackSelectedPayload(int index, string name, string automationId,
        string controlType) => new()
        {
            ["index"] = index,
            ["name"] = name,
            ["automationId"] = automationId,
            ["controlType"] = controlType,
        };

    /// <summary>
    /// The released <c>-1</c> answer of the pywinauto profile when no child reports itself
    /// selected: the same four keys with empty identity.
    /// </summary>
    internal static JsonObject FallbackEmptyPayload() =>
        FallbackSelectedPayload(-1, string.Empty, string.Empty, string.Empty);

    internal static string Invariant(int value) => value.ToString(CultureInfo.InvariantCulture);
}
