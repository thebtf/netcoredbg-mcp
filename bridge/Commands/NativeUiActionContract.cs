using System.Globalization;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>The released side-effecting pattern and selection actions.</summary>
internal enum UiActionKind
{
    Toggle,
    Expand,
    Collapse,
    SetValue,
    SelectItems,
    Invoke,
    Realize,
    FileDialog,
    GridRange,
    GridVisibility,
    GridSingle,
    GridClick,
    GridRightClick,
    GridDoubleClick,
    GridSelectSet,
    ListInvoke,
    ListToggle,
}

/// <summary>
/// <c>ui_toggle</c>, <c>ui_expand</c> and <c>ui_collapse</c> as the installed release
/// publishes them: the frozen schema and docstring of each tool, the argument surface,
/// the released payloads and the released refusals. Every member is pure — no UI
/// Automation call, no window, no process — so this one file is compiled into the
/// bridge, the standalone host and its contract checks.
///
/// The enum is a closed set of typed provider actions, not a bridge method name.
/// </summary>
internal static class NativeUiActionContract
{
    internal const string ToolInvoke = "ui_invoke";
    internal const string SchemaInvoke = """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_invokeArguments","type":"object"}""";
    internal const string ToolToggle = "ui_toggle";
    internal const string ToolExpand = "ui_expand";
    internal const string ToolCollapse = "ui_collapse";
    internal const string ToolSetValue = "ui_set_value";
    internal const string ToolSelectItems = "ui_select_items";
    internal const string ToolFileDialog = "ui_file_dialog";
    internal const string SchemaFileDialog =
        """{"properties":{"accept_button":{"default":"Open","title":"Accept Button","type":"string"},"path":{"title":"Path","type":"string"}},"required":["path"],"title":"ui_file_dialogArguments","type":"object"}""";
    internal const string DescriptionFileDialog =
        "Enter a full path in the original owned Windows file dialog and invoke its accept button once. " +
        "Use accept_button=Save for a Save dialog (default: Open). " +
        "path echoes the requested spelling. readback_confirmed means the filename field matched the request before invocation. " +
        "completed and submit_invocation_returned mean the provider's accept invocation returned. " +
        "Neither stage confirms which path was submitted or whether the application accepted it; application_outcome remains unconfirmed. " +
        "The complete UTF-8 JSON helper request, including escaping, any selected dialog identity and the transport envelope, " +
        "must fit the 8,192-byte frame; oversized requests are refused before dispatch. " +
        "Do not automatically retry an unconfirmed action. Inspect the original application first.";
    internal const string ToolRealize = "ui_realize_virtualized_item";
    internal const string SchemaRealize =
        """{"properties":{"container_automation_id":{"title":"Container Automation Id","type":"string"},"prop_name":{"title":"Prop Name","type":"string"},"value":{"title":"Value","type":"string"}},"required":["container_automation_id","prop_name","value"],"title":"ui_realize_virtualized_itemArguments","type":"object"}""";
    internal const string DescriptionRealize =
        "Realize a virtualized list or grid item so it enters the visual tree.\n\n" +
        "        Virtualized lists (VirtualizingStackPanel with VirtualizationMode=Recycling)\n" +
        "        only create UI elements for visible rows. Items outside the viewport are\n" +
        "        \"virtualized\" — they exist in the data source but have no AutomationElement.\n" +
        "        This tool forces the item into the visual tree so subsequent ui_click or\n" +
        "        ui_find_element calls can reach it.\n\n" +
        "        Operation is idempotent: re-realizing an already-realized item is safe\n" +
        "        and returns {realized: true} without error.\n\n" +
        "        Returns:\n" +
        "            {realized: true, element_id: \"...\", bounding_rect: {x, y, width, height}} on success.\n" +
        "            {realized: false, reason: \"item not found\"} if the item is not in the data source.\n" +
        "            {realized: false, reason: \"container does not support ItemContainerPattern\"} if\n" +
        "            the container is not a virtualizing list.\n\n" +
        "        Args:\n" +
        "            container_automation_id: AutomationId of the list/grid container.\n" +
        "            prop_name: Property to search by. Supported: \"AutomationId\", \"Name\", \"ClassName\".\n" +
        "            value: Value to match against the chosen property.\n        ";
    internal const string RealizationUnsupportedReason = "FlaUI bridge required for VirtualizedItemPattern";

    /// <summary>The frozen <c>ui_toggleArguments</c> schema, byte for byte.</summary>
    internal const string SchemaToggle =
        """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_toggleArguments","type":"object"}""";

    internal const string SchemaExpand =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"}},"required":["automation_id"],"title":"ui_expandArguments","type":"object"}""";

    internal const string SchemaCollapse =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"}},"required":["automation_id"],"title":"ui_collapseArguments","type":"object"}""";

    internal const string SchemaSetValue =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"},"value":{"title":"Value","type":"number"}},"required":["automation_id","value"],"title":"ui_set_valueArguments","type":"object"}""";

    internal const string SchemaSelectItems =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"},"indices":{"items":{"type":"integer"},"title":"Indices","type":"array"},"mode":{"default":"replace","title":"Mode","type":"string"}},"required":["automation_id","indices"],"title":"ui_select_itemsArguments","type":"object"}""";

    /// <summary>The released docstring of <c>ui_toggle</c>, line for line.</summary>
    internal const string DescriptionToggle = """

                Toggle a CheckBox or ToggleButton using UIA TogglePattern.

                Returns the new toggle state after the operation: "On", "Off", or
                "Indeterminate". Use this instead of ui_click for checkboxes to get
                reliable state feedback.

                Note: If app is STOPPED at breakpoint, resume with continue_execution() first.

                Args:
                    automation_id: AutomationId property
                    name: Element's Name/Title property
                    control_type: Control type (CheckBox, ToggleButton, etc.)
                    root_id: Optional AutomationId to scope search to a subtree
                    xpath: Optional XPath expression (FlaUI backend only)
                
        """;

    internal const string DescriptionExpand = """
        Expand a TreeView node, ComboBox dropdown, or other collapsible element.

                Uses ExpandCollapsePattern. Expanding an already-expanded element is safe
                and returns {expanded: true, was_already: true}.

                Args:
                    automation_id: AutomationId of the element to expand.
                
        """;

    internal const string DescriptionCollapse = """
        Collapse a TreeView node, ComboBox dropdown, or other collapsible element.

                Uses ExpandCollapsePattern. Collapsing an already-collapsed element is safe
                and returns {collapsed: true, was_already: true}.

                Args:
                    automation_id: AutomationId of the element to collapse.
                
        """;

    internal const string DescriptionSetValue = """
        Set a numeric value on a slider, spinner, or progress bar via RangeValuePattern.

                Returns {set: false, reason: "value X out of range [min..max]"} if the
                value is outside the element's Min/Max bounds — does NOT raise an exception.

                Args:
                    automation_id: AutomationId of the RangeValue element (slider, spinner, etc.)
                    value: The numeric value to set. Must be within element's [Minimum, Maximum].
                
        """;

    internal const string DescriptionSelectItems = """
        Select items by index in a list/grid control (DataGrid, ListView, ListBox).

                With FlaUI backend: uses SelectionItemPattern (reliable for virtualized lists).
                With pywinauto backend: two strategies (tries both):
                1. UIA SelectionItemPattern — works for non-virtualized lists
                2. Coordinate click fallback — clicks items using cached rectangles
                   (Ctrl+click for multi-select, plain click for first item)

                For WPF virtualized lists (VirtualizingStackPanel), strategy 1 may fail
                because off-screen items don't have UI containers. Strategy 2 uses visible
                item coordinates from the cache. FlaUI backend handles this natively.

                Args:
                    automation_id: AutomationId of the list/grid control
                    indices: List of 0-based item indices to select
                    mode: "replace" (clear existing, select these) or "add" (add to existing selection)
                
        """;

    /// <summary>The released <c>ui_toggle</c> argument names, in schema order.</summary>
    internal static readonly string[] ToggleArguments =
        ["automation_id", "name", "control_type", "root_id", "xpath"];

    /// <summary>
    /// <c>ui_expand</c> and <c>ui_collapse</c> publish only <c>automation_id</c>; any other
    /// selector argument is refused at admission rather than silently dropped.
    /// </summary>
    internal static readonly string[] AutomationIdArguments = ["automation_id"];

    /// <summary>
    /// <c>ui_set_value</c> publishes the element's <c>automation_id</c> and the numeric
    /// value it asks the provider for. Neither is optional: the released signature takes
    /// both positionally.
    /// </summary>
    internal static readonly string[] SetValueArguments = ["automation_id", "value"];

    /// <summary>
    /// <c>ui_select_items</c> publishes the container's <c>automation_id</c>, the list of
    /// <c>indices</c> it selects, and the selection <c>mode</c> whose published default is
    /// <c>replace</c>.
    /// </summary>
    internal static readonly string[] SelectItemsArguments = ["automation_id", "indices", "mode"];

    /// <summary>
    /// The prepare frame of the two-frame action exchange. The commit frame is
    /// <see cref="OperationCommit"/> and must echo the element identity the prepare
    /// frame resolved, so no frame alone can dispatch.
    /// </summary>
    internal const string OperationPrepare = "prepare_action";
    internal const string OperationCommit = "action";

    /// <summary>
    /// The released pywinauto text for both ExpandCollapse actions. That backend is asked
    /// for <c>ExpandCollapsePattern</c> and answers <c>{unsupported: True, reason}</c>; the
    /// tool wrapper publishes the reason as a tool error.
    /// </summary>
    internal const string ExpandCollapseUnsupportedReason = "FlaUI bridge required for ExpandCollapsePattern";

    /// <summary>
    /// The released pywinauto text for <c>ui_set_value</c>. That backend answers
    /// <c>{unsupported: True, reason}</c> and the tool wrapper publishes the reason as a
    /// tool error, so the bridge-less route keeps the same refusal instead of inventing a
    /// range write the released profile does not have.
    /// </summary>
    internal const string SetValueUnsupportedReason = "FlaUI bridge required for RangeValuePattern";

    /// <summary>The released text for a call that names no criterion at all.</summary>
    internal const string EmptyCriteriaReason = "At least one search criterion must be provided";

    /// <summary>The released pywinauto wording for an XPath toggle on that backend.</summary>
    internal const string FallbackXPathToggleReason =
        "XPath search requires FlaUI backend. Use automationId/name/controlType for toggle on pywinauto.";

    /// <summary>
    /// The released pywinauto wording for an element without TogglePattern: the release
    /// names the control type alone, because its reader has no other row at hand.
    /// </summary>
    internal static string FallbackUnsupportedToggleText(string controlType) =>
        $"Element does not support TogglePattern. Control type: {controlType}";

    /// <summary>
    /// The released bridge text for a cascade that resolved nothing:
    /// <c>Element not found. Search: {criteria}</c>.
    /// </summary>
    internal static string NotFoundText(string? automationId, string? name, string? controlType, string? xpath) =>
        "Element not found. Search: " + DescribeSearch(automationId, name, controlType, xpath);

    /// <summary>The released <c>DescribeSearch</c> order: id, xpath, name, control type.</summary>
    internal static string DescribeSearch(string? automationId, string? name, string? controlType, string? xpath)
    {
        var parts = new List<string>(4);
        if (automationId is not null) parts.Add($"automationId='{automationId}'");
        if (xpath is not null) parts.Add($"xpath='{xpath}'");
        if (name is not null) parts.Add($"name='{name}'");
        if (controlType is not null) parts.Add($"controlType='{controlType}'");
        return parts.Count > 0 ? string.Join(", ", parts) : "(no criteria)";
    }

    /// <summary>The released bridge text for a missing ExpandCollapse target.</summary>
    internal static string MissingAutomationIdText(string automationId) => $"Element not found: {automationId}";

    /// <summary>The released bridge text for an unparsable control type.</summary>
    internal static string UnknownControlTypeText(string controlType) => $"Unknown controlType: {controlType}";

    /// <summary>
    /// Refusal codes of the guarded action transport. Each names a pre-dispatch refusal;
    /// a dispatched but unconfirmed provider call is a distinct <c>unknown</c> status and
    /// never one of these.
    /// </summary>
    internal const string RefusedInvalidArguments = "INVALID_TOOL_ARGUMENTS";
    /// <summary>
    /// A complete request that is well formed but cannot fit the helper frame. It is a
    /// pre-dispatch refusal of a size, not a syntax error: the same arguments would be
    /// valid if the serialized request were shorter.
    /// </summary>
    internal const string RefusedRequestTooLarge = "UI_ACTION_REQUEST_TOO_LARGE";
    internal const string RefusedPatternUnsupported = "UI_ACTION_PATTERN_UNSUPPORTED";
    internal const string RefusedAmbiguous = "UI_ACTION_AMBIGUOUS";
    internal const string RefusedTargetChanged = "UI_ACTION_TARGET_CHANGED";
    internal const string RefusedSelectionUnreadable = "UI_ACTION_SELECTION_UNREADABLE";

    /// <summary>
    /// The refusal of a profile that does not implement the action at all. On the
    /// bridge-less route this is the released answer for both ExpandCollapse actions.
    /// </summary>
    internal const string RefusedUnsupported = "UI_ACTION_UNSUPPORTED";
    internal const string RefusedUnavailable = "UI_ACTION_UNAVAILABLE";
    internal const string RefusedBusy = "UI_ACTION_BUSY";
    internal const string RefusedCleanupUnconfirmed = "UI_ACTION_CLEANUP_UNCONFIRMED";

    internal static string Tool(UiActionKind kind) => kind switch
    {
        UiActionKind.Invoke => ToolInvoke,
        UiActionKind.Toggle => ToolToggle,
        UiActionKind.Expand => ToolExpand,
        UiActionKind.SetValue => ToolSetValue,
        UiActionKind.SelectItems => ToolSelectItems,
        UiActionKind.Realize => ToolRealize,
        UiActionKind.FileDialog => ToolFileDialog,
        _ when IsGridAction(kind) => NativeUiGridContract.ToolGrid,
        _ => ToolCollapse,
    };

    internal static string Name(UiActionKind kind) => kind switch
    {
        UiActionKind.Invoke => "invoke",
        UiActionKind.Toggle => "toggle",
        UiActionKind.Expand => "expand",
        UiActionKind.SetValue => "set_value",
        UiActionKind.SelectItems => "select_items",
        UiActionKind.Realize => "realize_virtualized_item",
        UiActionKind.FileDialog => "file_dialog",
        UiActionKind.GridRange => "grid_select_range",
        UiActionKind.GridSelectSet => "grid_select_set",
        UiActionKind.ListInvoke => "list_invoke_item",
        UiActionKind.ListToggle => "list_toggle_item_child",
        UiActionKind.GridVisibility => "grid_ensure_visible",
        UiActionKind.GridSingle => "grid_select_row",
        UiActionKind.GridClick => "grid_click_row",
        UiActionKind.GridRightClick => "grid_right_click_row",
        UiActionKind.GridDoubleClick => "grid_double_click_row",
        _ => "collapse",
    };

    internal static bool TryParseKind(string? name, out UiActionKind kind)
    {
        switch (name)
        {
            case "invoke": kind = UiActionKind.Invoke; return true;
            case "toggle": kind = UiActionKind.Toggle; return true;
            case "expand": kind = UiActionKind.Expand; return true;
            case "collapse": kind = UiActionKind.Collapse; return true;
            case "set_value": kind = UiActionKind.SetValue; return true;
            case "select_items": kind = UiActionKind.SelectItems; return true;
            case "realize_virtualized_item": kind = UiActionKind.Realize; return true;
            case "file_dialog": kind = UiActionKind.FileDialog; return true;
            case "grid_select_range": kind = UiActionKind.GridRange; return true;
            case "grid_select_set": kind = UiActionKind.GridSelectSet; return true;
            case "list_invoke_item": kind = UiActionKind.ListInvoke; return true;
            case "list_toggle_item_child": kind = UiActionKind.ListToggle; return true;
            case "grid_ensure_visible": kind = UiActionKind.GridVisibility; return true;
            case "grid_select_row": kind = UiActionKind.GridSingle; return true;
            case "grid_click_row": kind = UiActionKind.GridClick; return true;
            case "grid_right_click_row": kind = UiActionKind.GridRightClick; return true;
            case "grid_double_click_row": kind = UiActionKind.GridDoubleClick; return true;
            default: kind = default; return false;
        }
    }

    /// <summary>
    /// Whether the released signature of this action publishes an argument at all. The
    /// automation-id-only actions publish nothing else, <c>ui_set_value</c> publishes the
    /// value beside the id, and <c>ui_select_items</c> publishes the indices and mode. A
    /// key the signature does not carry is refused at admission instead of being ignored.
    /// </summary>
    internal static bool Publishes(UiActionKind kind, string argument) => kind switch
    {
        UiActionKind.Toggle or UiActionKind.Invoke => ToggleArguments.Contains(argument, StringComparer.Ordinal),
        UiActionKind.SetValue => SetValueArguments.Contains(argument, StringComparer.Ordinal),
        UiActionKind.SelectItems => SelectItemsArguments.Contains(argument, StringComparer.Ordinal),
        UiActionKind.Realize => argument is "container_automation_id" or "prop_name" or "value",
        UiActionKind.FileDialog => argument is "path" or "accept_button",
        _ => AutomationIdArguments.Contains(argument, StringComparer.Ordinal),
    };

    /// <summary>
    /// The released argument surface of one action: a string or absent for every
    /// <c>ui_toggle</c> criterion, the element's id plus its required numeric value for
    /// <c>ui_set_value</c>, the container id plus its required index list and published
    /// mode for <c>ui_select_items</c>, and a non-empty string for the automation-id-only
    /// actions.
    /// </summary>
    internal static bool IsListAction(UiActionKind kind) => kind is UiActionKind.ListInvoke or UiActionKind.ListToggle;

    internal static bool IsGridGesture(UiActionKind kind) => kind is UiActionKind.GridClick or UiActionKind.GridRightClick or UiActionKind.GridDoubleClick;

    internal static bool IsGridGestureRequest(JsonObject request) =>
        TryParseKind(ReadText(request, "action"), out var kind) && IsGridGesture(kind);

    internal static bool IsGridAction(UiActionKind kind) =>
        IsGridGesture(kind) || kind is UiActionKind.GridRange or UiActionKind.GridVisibility or UiActionKind.GridSingle or UiActionKind.GridSelectSet;

    internal static bool IsGridActionRequest(JsonObject request) =>
        TryParseKind(ReadText(request, "action"), out var kind) && IsGridAction(kind);

    internal static bool TryReadSelector(UiActionKind kind, JsonObject selector, out UiActionRequest request)
    {
        if (kind == UiActionKind.Realize)
            return TryReadRealization(selector, "property", out request) && RealizationInputError(request) is null;
        if (IsGridAction(kind))
        {
            request = default;
            if (!NativeUiGridContract.TryGetWriteKind(selector, out var expected) || kind != expected) return false;
            request = new UiActionRequest(kind, null, null, null, null, null, GridRequest: selector);
            return true;
        }
        if (IsListAction(kind))
        {
            request = new UiActionRequest(kind, null, null, null, null, null) { ListRequest = selector };
            return selector["selector"] is JsonObject { Count: > 0 } list && ValidListSelector(list) &&
                selector["item"] is JsonObject item && ValidListSelector(item, item: true) &&
                (kind == UiActionKind.ListInvoke
                    ? selector.Count == 4 && ReadText(selector, "invoke") is not null && selector["stealth"] is JsonValue flag && flag.TryGetValue<bool>(out _)
                    : selector.Count == (selector.ContainsKey("target_state") ? 4 : 3) &&
                        selector["child"] is JsonObject { Count: > 0 } child && ValidListSelector(child) &&
                        (!selector.ContainsKey("target_state") || ReadText(selector, "target_state") is not null));
        }
        if (!TryReadPublicSelector(kind, selector, out request)) return false;
        if (kind == UiActionKind.FileDialog) return selector.Count == 2 && FileDialogInputError(request) is null;
        if (kind != UiActionKind.SelectItems) return true;
        if (CanonicalSelectionMode(request.Mode) is not { } canonical) return false;
        request = request with { Mode = canonical };
        return true;
    }

    private static bool ValidListSelector(JsonObject selector, bool item = false) => selector.All(entry =>
        entry.Key == "index" ? item && entry.Value is JsonValue index && index.TryGetValue<int>(out int value) && value >= 0 :
        entry.Key is "automation_id" or "name" or "control_type" or "root_id" or "xpath" &&
        entry.Value is JsonValue text && text.TryGetValue<string>(out string? criterion) && !string.IsNullOrWhiteSpace(criterion));

    internal static string? CanonicalSelectionMode(string? mode) =>
        string.Equals(mode, ReplaceMode, StringComparison.OrdinalIgnoreCase) ? ReplaceMode :
        string.Equals(mode, AddMode, StringComparison.OrdinalIgnoreCase) ? AddMode : null;

    internal static bool TryReadPublicSelector(UiActionKind kind, JsonObject selector, out UiActionRequest request)
    {
        request = default;
        if (selector.Any(argument => !Publishes(kind, argument.Key)))
            return false;

        if (kind == UiActionKind.Realize)
            return TryReadRealization(selector, "prop_name", out request);

        if (kind == UiActionKind.FileDialog)
        {
            if (!TryReadCriterion(selector, "path", out var path) || path is null ||
                !TryReadCriterion(selector, "accept_button", out var button) ||
                button is null && selector.ContainsKey("accept_button")) return false;
            request = new UiActionRequest(kind, null, null, null, null, null,
                DialogPath: path, AcceptButton: button ?? "Open");
            return true;
        }

        if (kind == UiActionKind.SetValue)
        {
            if (!TryReadCriterion(selector, "automation_id", out var valueId) || string.IsNullOrWhiteSpace(valueId) ||
                !TryReadFiniteNumber(selector, "value", out var value))
                return false;
            request = new UiActionRequest(kind, valueId, null, null, null, null, Value: value);
            return true;
        }

        if (kind == UiActionKind.SelectItems)
        {
            if (!TryReadCriterion(selector, "automation_id", out var containerId) ||
                string.IsNullOrWhiteSpace(containerId) ||
                !TryReadIndices(selector, out var indices) ||
                !TryReadCriterion(selector, "mode", out var mode))
                return false;
            if (mode is null && selector.ContainsKey("mode")) return false;
            mode ??= ReplaceMode;
            request = new UiActionRequest(kind, containerId, null, null, null, null, Indices: indices, Mode: mode);
            return true;
        }

        if (kind is not (UiActionKind.Toggle or UiActionKind.Invoke))
        {
            if (!TryReadCriterion(selector, "automation_id", out var only) || string.IsNullOrWhiteSpace(only))
                return false;
            request = new UiActionRequest(kind, only, null, null, null, null);
            return true;
        }

        if (!TryReadCriterion(selector, "automation_id", out var automationId) ||
            !TryReadCriterion(selector, "name", out var name) ||
            !TryReadCriterion(selector, "control_type", out var controlType) ||
            !TryReadCriterion(selector, "root_id", out var rootId) ||
            !TryReadCriterion(selector, "xpath", out var xpath))
        {
            return false;
        }

        request = new UiActionRequest(kind, automationId, name, controlType, rootId, xpath);
        return true;
    }

    private static bool TryReadRealization(JsonObject selector, string propertyKey, out UiActionRequest request)
    {
        request = default;
        if (selector.Count != 3 ||
            !TryReadCriterion(selector, "container_automation_id", out var container) || container is null ||
            !TryReadCriterion(selector, propertyKey, out var property) || property is null ||
            !TryReadCriterion(selector, "value", out var value) || value is null)
            return false;
        request = new UiActionRequest(UiActionKind.Realize, container, null, null, null, null,
            ItemProperty: property, ItemValue: value);
        return true;
    }

    internal static string? FileDialogInputError(UiActionRequest request)
    {
        if (string.IsNullOrWhiteSpace(request.AcceptButton)) return "accept_button is required";
        if (request.DialogPath is not { } path || !IsDialogFilePath(path))
            return "path must be a full Windows file path, not a device or directory";
        return null;
    }

    internal static string FormatDialogFileName(string path) => path.Replace('/', '\\');

    private static bool IsDialogFilePath(string path)
    {
        var extended = path.StartsWith(@"\\?\", StringComparison.Ordinal);
        if (extended && path.Contains('/')) return false;
        const char separatorChar = '\\';
        var normalized = FormatDialogFileName(path);
        ReadOnlySpan<char> name = normalized.AsSpan(extended ? 4 : 0);
        var unc = extended ? name.StartsWith(@"UNC\", StringComparison.OrdinalIgnoreCase) : name.StartsWith(@"\\");
        if (unc)
            name = name[(extended ? 4 : 2)..];
        else if (name.Length >= 4 && name[0] is (>= 'A' and <= 'Z') or (>= 'a' and <= 'z') &&
                 name[1] == ':' && name[2] == separatorChar)
            name = name[3..];
        else
            return false;

        var components = 0;
        while (true)
        {
            var separator = name.IndexOf(separatorChar);
            var part = separator < 0 ? name : name[..separator];
            if (part.IsEmpty) return false;
            var navigation = part.SequenceEqual(".") || part.SequenceEqual("..");
            if (navigation && (extended || separator < 0 || unc && components < 2) ||
                !navigation && !extended && part[^1] is (' ' or '.')) return false;
            foreach (var c in part)
                if (c < ' ' || "\"<>|:*?".Contains(c)) return false;
            if ((!unc || components >= 2) && IsDosDeviceName(part)) return false;
            ++components;
            if (separator < 0) break;
            name = name[(separator + 1)..];
        }
        return components >= (unc ? 3 : 1);
    }

    private static bool IsDosDeviceName(ReadOnlySpan<char> name)
    {
        var extension = name.IndexOf('.');
        var stem = (extension < 0 ? name : name[..extension]).TrimEnd(' ');
        if (stem.Equals("CON", StringComparison.OrdinalIgnoreCase) || stem.Equals("PRN", StringComparison.OrdinalIgnoreCase) ||
            stem.Equals("AUX", StringComparison.OrdinalIgnoreCase) || stem.Equals("NUL", StringComparison.OrdinalIgnoreCase) ||
            stem.Equals("CONIN$", StringComparison.OrdinalIgnoreCase) || stem.Equals("CONOUT$", StringComparison.OrdinalIgnoreCase))
            return true;
        return stem.Length == 4 && (stem[..3].Equals("COM", StringComparison.OrdinalIgnoreCase) ||
            stem[..3].Equals("LPT", StringComparison.OrdinalIgnoreCase)) && stem[3] is (>= '1' and <= '9') or '¹' or '²' or '³';
    }

    internal static string? RealizationInputError(UiActionRequest request) =>
        string.IsNullOrEmpty(request.AutomationId) ? "container_automation_id is required" :
        string.IsNullOrEmpty(request.ItemValue) ? "value is required" :
        request.ItemProperty is "AutomationId" or "Name" or "ClassName" ? null :
        $"prop_name must be one of: AutomationId, ClassName, Name. Got: '{request.ItemProperty}'";

    internal const string ReplaceMode = "replace";
    internal const string AddMode = "add";

    /// <summary>The released <c>indices</c> list is one selection, not a tree walk.</summary>
    internal const int MaximumIndices = 1_024;

    /// <summary>
    /// A published numeric argument. The release parses it as a double and refuses a
    /// value that is not a number; a non-finite or missing value is refused here so the
    /// transport never carries one to a provider.
    /// </summary>
    private static bool TryReadFiniteNumber(JsonObject selector, string key, out double value)
    {
        value = 0;
        if (!selector.TryGetPropertyValue(key, out var node) || node is not JsonValue scalar)
            return false;
        return scalar.TryGetValue<double>(out value) && double.IsFinite(value);
    }

    /// <summary>
    /// The published <c>indices</c> list. An empty list is a legal request that selects
    /// nothing; a negative or non-integer entry is refused before dispatch, because the
    /// released bridge raises for the first one it meets and nothing would be selected.
    /// </summary>
    private static bool TryReadIndices(JsonObject selector, out int[] indices)
    {
        indices = [];
        if (!selector.TryGetPropertyValue("indices", out var node) || node is not JsonArray values ||
            values.Count > MaximumIndices)
            return false;
        var parsed = new int[values.Count];
        for (var index = 0; index < values.Count; index++)
        {
            if (values[index] is not JsonValue item || !item.TryGetValue<int>(out parsed[index]) || parsed[index] < 0)
                return false;
        }

        indices = parsed;
        return true;
    }

    private static bool TryReadCriterion(JsonObject selector, string key, out string? value)
    {
        value = null;
        if (!selector.TryGetPropertyValue(key, out var node) || node is null)
            return true;
        if (node is not JsonValue scalar || !scalar.TryGetValue<string>(out var text))
            return false;
        value = text;
        return true;
    }

    /// <summary>
    /// Whether the released signature would send anything to the provider at all. A
    /// <c>ui_toggle</c> that names nothing is the backend's own refusal.
    /// </summary>
    internal static bool HasCriterion(UiActionRequest request) =>
        !string.IsNullOrEmpty(request.AutomationId) || !string.IsNullOrEmpty(request.Name) ||
        !string.IsNullOrEmpty(request.ControlType) || !string.IsNullOrEmpty(request.RootId) ||
        !string.IsNullOrEmpty(request.XPath);

    /// <summary>
    /// The released <c>ui_expand</c> payload. <paramref name="wasAlready"/> is the state
    /// read before dispatch, never an inference from the call succeeding.
    /// </summary>
    internal static JsonObject ExpandPayload(string automationId, bool wasAlready) => new()
    {
        ["expanded"] = true,
        ["automation_id"] = automationId,
        ["was_already"] = wasAlready,
    };

    /// <summary>The released <c>ui_collapse</c> payload.</summary>
    internal static JsonObject CollapsePayload(string automationId, bool wasAlready) => new()
    {
        ["collapsed"] = true,
        ["automation_id"] = automationId,
        ["was_already"] = wasAlready,
    };

    /// <summary>
    /// The released <c>ui_set_value</c> success payload. <paramref name="value"/> is the
    /// value the provider was asked for and the bounds are the ones the provider reported
    /// before the call, so the payload repeats observed facts and never a guess.
    /// </summary>
    internal static JsonObject SetValuePayload(string automationId, double value, double minimum, double maximum) => new()
    {
        ["set"] = true,
        ["automation_id"] = automationId,
        ["value"] = Number(value),
        ["minimum"] = Number(minimum),
        ["maximum"] = Number(maximum),
    };

    /// <summary>
    /// The released out-of-range answer: data, not an error, and no provider call. The
    /// formatted value and bounds are the release's <c>{value} out of range [{min}..{max}]</c>.
    /// </summary>
    internal static JsonObject OutOfRangePayload(string automationId, double value, double minimum, double maximum) => new()
    {
        ["set"] = false,
        ["reason"] = OutOfRangeReason(value, minimum, maximum),
        ["automation_id"] = automationId,
        ["minimum"] = Number(minimum),
        ["maximum"] = Number(maximum),
    };

    /// <summary>The released <c>value {value} out of range [{min}..{max}]</c> sentence.</summary>
    internal static string OutOfRangeReason(double value, double minimum, double maximum) =>
        $"value {Format(value)} out of range [{Format(minimum)}..{Format(maximum)}]";

    /// <summary>
    /// The released bridge formats the value and the bounds with C# interpolation, so a
    /// whole value prints without a decimal point (<c>50</c>, not <c>50.0</c>) and a
    /// fractional one prints round-trip. Both the reason text and the payload carry it.
    /// </summary>
    internal static string Format(double value) =>
        value == Math.Floor(value) && Math.Abs(value) < 1e15
            ? ((long)value).ToString(CultureInfo.InvariantCulture)
            : value.ToString("R", CultureInfo.InvariantCulture);

    /// <summary>The same number, as the JSON value the released payload carries.</summary>
    private static JsonValue Number(double value) => JsonValue.Create(
        value == Math.Floor(value) && Math.Abs(value) < 1e15 ? (long)value : value);

    /// <summary>
    /// The released <c>ui_select_items</c> data payload: the number of items the call
    /// selected, the indices it applied, the mode, and the method. The released wrapper
    /// publishes <c>selected</c> as that count — not as a flag — and the bridge route also
    /// carries <c>selected_count</c>, so a client reads one integer either way.
    /// </summary>
    internal static JsonObject SelectItemsPayload(
        string automationId, IReadOnlyList<int> appliedIndices, string mode, string method)
    {
        var indices = new JsonArray();
        foreach (var index in appliedIndices)
            indices.Add(index);
        return new JsonObject
        {
            ["selected"] = appliedIndices.Count,
            ["selected_count"] = appliedIndices.Count,
            ["automationId"] = automationId,
            ["indices"] = indices,
            ["mode"] = mode,
            ["method"] = method,
        };
    }

    /// <summary>
    /// The bridge reports the provider used for the selection. It does not fall back to physical input.
    /// </summary>
    internal const string SelectionMethod = "SelectionItemPattern";
    internal const string StockListReplacementUnsupported =
        "This WinForms list cannot replace the existing selection safely. No items were changed.";

    internal static bool IsWinFormsListBoxClass(string? className) =>
        string.Equals(className, "ListBox", StringComparison.OrdinalIgnoreCase) ||
        className?.StartsWith("WindowsForms10.LISTBOX.", StringComparison.OrdinalIgnoreCase) == true;

    // LBS_MULTIPLESEL (MultiSimple) and LBS_EXTENDEDSEL (MultiExtended).
    internal static bool IsMultiSelectListBoxStyle(int style) => (style & (0x0008 | 0x0800)) != 0;

    // 0.23.17 cannot dispatch a nonempty request on this route. Never turn an
    // upgrade into a selection write or emulate its internal Python exception.
    internal static JsonObject UnbridgedSelection(UiActionRequest request) => request.Indices is { Length: 0 }
        ? new JsonObject
        {
            ["status"] = "succeeded",
            ["result"] = new JsonObject
            {
                ["selected"] = 0,
                ["indices"] = new JsonArray(),
                ["mode"] = request.Mode ?? ReplaceMode,
                ["method"] = "pattern"
            },
        }
        : new JsonObject { ["status"] = "failed", ["message"] = "List selection requires the FlaUI bridge. No items were changed." };

    /// <summary>
    /// The released pywinauto toggle payload: five keys, because that backend's reader
    /// carries no class name or rectangle.
    /// </summary>
    internal static JsonObject FallbackTogglePayload(
        string automationId, string name, string controlType, string newState) => new()
        {
            ["toggled"] = true,
            ["newState"] = newState,
            ["automationId"] = automationId,
            ["name"] = name,
            ["controlType"] = controlType,
        };

    /// <summary>
    /// The released <c>_exact_automation_id_mismatch_payload</c> of the bridge route. It
    /// is a <c>BLOCKED</c> data payload, not an error: the action does not run.
    /// </summary>
    internal static JsonObject Mismatch(UiActionKind kind, UiActionRequest request, UiActionIdentity? candidate,
        JsonObject? backendResult = null)
    {
        var payload = new JsonObject
        {
            ["status"] = "BLOCKED",
            ["reason"] = "selector result did not match exact automation_id",
            ["action"] = Tool(kind),
            ["requested"] = new JsonObject
            {
                ["automationId"] = request.AutomationId,
                ["name"] = request.Name,
                ["controlType"] = request.ControlType,
                ["rootAutomationId"] = request.RootId,
                ["xpath"] = request.XPath,
            },
            ["candidate"] = candidate is { } found
                ? new JsonObject
                {
                    ["automationId"] = found.AutomationId,
                    ["name"] = found.Name,
                    ["controlType"] = found.ControlType,
                }
                : null,
            ["accepted"] = new JsonObject { ["selector_policy"] = "exact automation_id match" },
            ["next_step"] =
                "Inspect the scoped tree with ui_get_window_tree or adjust the selector; " +
                "side-effecting UI actions require the returned element to match the " +
                "requested exact automation_id.",
        };
        if (backendResult is not null)
            payload["backend_result"] = backendResult.DeepClone();
        return payload;
    }

    /// <summary>
    /// The released tool-level wrapper of a blocked selector. Both profiles answer the tool
    /// with a backend payload; the released wrapper keeps that payload under
    /// <c>backend_result</c> and reports the requested and resolved identities beside it.
    /// A call that requested no <c>automation_id</c> has no such wrapper — the release
    /// returns the backend answer untouched — so the caller passes it through instead.
    /// </summary>
    internal static JsonObject BlockedEnvelope(UiActionRequest request, JsonObject backend)
    {
        var controlType = ReadText(backend, "controlType");
        var candidate = new UiActionIdentity(ReadText(backend, backend.ContainsKey("automationId") ? "automationId" : "automation_id"),
            ReadText(backend, "name"), string.IsNullOrEmpty(controlType) ? ReadText(backend, "control_type") : controlType);
        return Mismatch(request.Kind, request, candidate, backend);
    }

    /// <summary>
    /// The released pywinauto <c>_blocked_identity_result</c> of the toggle route: the
    /// same decision, plus the action key set to <c>false</c> and the resolved row echoed
    /// at the top level.
    /// </summary>
    internal static JsonObject FallbackMismatch(UiActionRequest request, UiActionIdentity candidate) => new()
    {
        ["status"] = "BLOCKED",
        ["reason"] = "selector result did not match exact automation_id",
        [request.Kind == UiActionKind.Invoke ? "invoked" : "toggled"] = false,
        ["method"] = "ExactAutomationIdMismatch",
        ["requested"] = new JsonObject { ["automationId"] = request.AutomationId },
        ["candidate"] = new JsonObject
        {
            ["automationId"] = candidate.AutomationId,
            ["name"] = candidate.Name,
            ["controlType"] = candidate.ControlType,
        },
        ["accepted"] = new JsonObject { ["selector_policy"] = "exact automation_id match" },
        ["next_step"] =
            "Inspect the scoped tree with ui_get_window_tree or adjust the selector; " +
            "side-effecting UI actions require the returned element to match the " +
            "requested exact automation_id.",
        ["automationId"] = candidate.AutomationId,
        ["name"] = candidate.Name,
        ["controlType"] = candidate.ControlType,
    };

    /// <summary>
    /// The released text for an element that does not offer the action's pattern, in the
    /// shapes the release produces: the bridge names the element and every pattern the
    /// provider reports for a toggle, and each other action names the pattern it needed.
    /// </summary>
    internal static string UnsupportedPatternText(
        UiActionKind kind, string automationId, string controlType, string name, IReadOnlyList<string> supported)
    {
        switch (kind)
        {
            case UiActionKind.Expand:
            case UiActionKind.Collapse:
                return $"Element '{automationId}' does not support ExpandCollapsePattern";
            case UiActionKind.SetValue:
                return $"Element '{automationId}' does not support RangeValuePattern";
            case UiActionKind.SelectItems:
                return $"Container '{automationId}' exposes no selectable items";
            default:
                var patterns = supported.Count > 0 ? string.Join(", ", supported) : "none detected";
                return "Element does not support TogglePattern. " +
                    $"Element: {controlType} '{name}' (id='{automationId}'). Supported patterns: {patterns}";
        }
    }

    /// <summary>The released toggle-state names.</summary>
    internal static string ToggleStateName(int state) => state switch
    {
        0 => "Off",
        1 => "On",
        2 => "Indeterminate",
        _ => state.ToString(CultureInfo.InvariantCulture),
    };

    /// <summary>
    /// Whether the element is already in the state the action asks for. UIA
    /// ExpandCollapseState: 0 Collapsed, 1 Expanded, 2 PartiallyExpanded, 3 LeafNode.
    /// </summary>
    internal static bool AlreadySatisfied(UiActionKind kind, int expandCollapseState) => kind switch
    {
        UiActionKind.Expand => expandCollapseState == 1,
        UiActionKind.Collapse => expandCollapseState == 0,
        _ => false,
    };

    /// <summary>
    /// The frame shapes the private transport accepts. A prepare frame names the action and
    /// its selector; the commit frame names only the operation and the runtime identity the
    /// prepare answer captured, so no single frame can dispatch anything on its own.
    /// </summary>
    internal static bool IsPrepare(JsonObject request) =>
        ReadText(request, "operation") == OperationPrepare &&
        TryParseKind(ReadText(request, "action"), out _) &&
        request["selector"] is JsonObject;

    internal static string? ReadStatus(JsonObject response) => ReadText(response, "status");

    internal static string? ReadCode(JsonObject response) => ReadText(response, "code");

    internal static string? ReadMessage(JsonObject response) => ReadText(response, "message");

    /// <summary>The element runtime identity a prepare answer captured.</summary>
    internal static int[] ReadPreparedRuntimeId(JsonNode? node) =>
        node is JsonArray { Count: >= 1 and <= 64 } values &&
        values.All(value => value is JsonValue number && number.TryGetValue<int>(out _))
            ? values.Select(value => value!.GetValue<int>()).ToArray()
            : [];

    internal static bool MatchesPreparedRuntimeId(JsonNode? node, int[] prepared)
    {
        if (node is not JsonArray { Count: >= 1 and <= 64 } values || values.Count != prepared.Length)
            return false;
        for (var i = 0; i < prepared.Length; i++)
            if (values[i] is not JsonValue item || !item.TryGetValue<int>(out var value) || value != prepared[i])
                return false;
        return true;
    }

    /// <summary>Both native helpers decode this private selector with TryReadSelector.</summary>
    internal static JsonObject BridgeSelector(UiActionRequest request)
    {
        if (request.Kind == UiActionKind.FileDialog)
            return new JsonObject { ["path"] = request.DialogPath, ["accept_button"] = request.AcceptButton };
        if (request.Kind == UiActionKind.Realize)
            return new JsonObject
            {
                ["container_automation_id"] = request.AutomationId,
                ["property"] = request.ItemProperty,
                ["value"] = request.ItemValue,
            };
        if (IsGridAction(request.Kind)) return request.GridRequest!;
        if (IsListAction(request.Kind)) return request.ListRequest!;
        var selector = new JsonObject();
        if (!string.IsNullOrEmpty(request.AutomationId))
            selector["automation_id"] = request.AutomationId;
        if (!string.IsNullOrEmpty(request.Name))
            selector["name"] = request.Name;
        if (!string.IsNullOrEmpty(request.ControlType))
            selector["control_type"] = request.ControlType;
        if (!string.IsNullOrEmpty(request.RootId))
            selector["root_id"] = request.RootId;
        if (!string.IsNullOrEmpty(request.XPath))
            selector["xpath"] = request.XPath;
        // ui_set_value publishes the value beside automation_id, and ui_select_items
        // publishes the index list and mode; the released bridge reads each from the same
        // params object as the id.
        if (request.Kind == UiActionKind.SetValue && request.Value is { } value)
            selector["value"] = value;
        if (request.Kind == UiActionKind.SelectItems)
        {
            var indices = new JsonArray();
            foreach (var index in request.Indices ?? [])
                indices.Add(index);
            selector["indices"] = indices;
            selector["mode"] = request.Mode ?? ReplaceMode;
        }
        return selector;
    }

    internal static string? ReadText(JsonObject source, string name) =>
        source[name] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    /// <summary>The Python client's prefix on a bridge-reported failure.</summary>
    internal const string BridgeRaisedPrefix = "FlaUI bridge error: Internal error: ";

}

/// <summary>One action request, already inside the released argument bounds.</summary>
internal readonly record struct UiActionRequest(
    UiActionKind Kind,
    string? AutomationId,
    string? Name,
    string? ControlType,
    string? RootId,
    string? XPath,
    double? Value = null,
    int[]? Indices = null,
    string? Mode = null,
    string? ItemProperty = null,
    string? ItemValue = null,
    string? DialogPath = null,
    string? AcceptButton = null,
    JsonObject? GridRequest = null)
{
    internal JsonObject? ListRequest { get; init; }
}

/// <summary>The element identity a refusal or a blocked selector can report.</summary>
internal readonly record struct UiActionIdentity(string? AutomationId, string? Name, string? ControlType);
