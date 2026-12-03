using System.Globalization;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>The three released side-effecting pattern actions.</summary>
internal enum UiActionKind
{
    Toggle,
    Expand,
    Collapse,
}

/// <summary>
/// <c>ui_toggle</c>, <c>ui_expand</c> and <c>ui_collapse</c> as the installed release
/// publishes them: the frozen schema and docstring of each tool, the argument surface, the
/// released payloads, and the released refusals. Every member is pure — no UI Automation
/// call, no window and no process — so this one file is compiled into the bridge, the
/// standalone host and its contract checks.
///
/// The vocabulary is a closed three-value enum. No member names a bridge method, a pattern
/// interface or a type, so a request can select one of these three actions and nothing else.
/// </summary>
internal static class NativeUiActionContract
{
    internal const string ToolToggle = "ui_toggle";
    internal const string ToolExpand = "ui_expand";
    internal const string ToolCollapse = "ui_collapse";

    /// <summary>The frozen <c>ui_toggleArguments</c> schema, byte for byte.</summary>
    internal const string SchemaToggle =
        """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_toggleArguments","type":"object"}""";

    internal const string SchemaExpand =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"}},"required":["automation_id"],"title":"ui_expandArguments","type":"object"}""";

    internal const string SchemaCollapse =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"}},"required":["automation_id"],"title":"ui_collapseArguments","type":"object"}""";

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

    /// <summary>The released <c>ui_toggle</c> argument names, in schema order.</summary>
    internal static readonly string[] ToggleArguments =
        ["automation_id", "name", "control_type", "root_id", "xpath"];

    /// <summary>
    /// <c>ui_expand</c> and <c>ui_collapse</c> publish only <c>automation_id</c>; any other
    /// selector argument is refused at admission rather than silently dropped.
    /// </summary>
    internal static readonly string[] AutomationIdArguments = ["automation_id"];

    /// <summary>
    /// The prepare frame of the two-frame action exchange. The commit frame is
    /// <see cref="OperationCommit"/> and carries that operation name alone.
    /// </summary>
    internal const string OperationPrepare = "prepare_action";
    internal const string OperationCommit = "action";

    /// <summary>
    /// The released pywinauto text for both ExpandCollapse actions. That backend is asked
    /// for <c>ExpandCollapsePattern</c> and answers <c>{unsupported: True, reason}</c>; the
    /// tool wrapper publishes the reason as a tool error.
    /// </summary>
    internal const string ExpandCollapseUnsupportedReason = "FlaUI bridge required for ExpandCollapsePattern";

    /// <summary>The released text for a call that names no criterion at all.</summary>
    internal const string EmptyCriteriaReason = "At least one search criterion must be provided";

    /// <summary>The released refusal for an element that does not publish the action's pattern.</summary>
    internal const string RefusedInvalidArguments = "INVALID_TOOL_ARGUMENTS";
    internal const string RefusedPatternUnsupported = "UI_ACTION_PATTERN_UNSUPPORTED";
    internal const string RefusedTargetChanged = "UI_ACTION_TARGET_CHANGED";
    internal const string RefusedSelectionUnreadable = "UI_ACTION_SELECTION_UNREADABLE";
    internal const string RefusedNotFound = "UI_ACTION_NOT_FOUND";
    internal const string RefusedAmbiguous = "UI_ACTION_AMBIGUOUS";

    internal static string Tool(UiActionKind kind) => kind switch
    {
        UiActionKind.Toggle => ToolToggle,
        UiActionKind.Expand => ToolExpand,
        _ => ToolCollapse,
    };

    internal static string Name(UiActionKind kind) => kind switch
    {
        UiActionKind.Toggle => "toggle",
        UiActionKind.Expand => "expand",
        _ => "collapse",
    };

    internal static bool TryParseKind(string? name, out UiActionKind kind)
    {
        switch (name)
        {
            case "toggle": kind = UiActionKind.Toggle; return true;
            case "expand": kind = UiActionKind.Expand; return true;
            case "collapse": kind = UiActionKind.Collapse; return true;
            default: kind = default; return false;
        }
    }

    internal static bool Publishes(UiActionKind kind, string argument) =>
        kind == UiActionKind.Toggle
            ? ToggleArguments.Contains(argument, StringComparer.Ordinal)
            : AutomationIdArguments.Contains(argument, StringComparer.Ordinal);

    /// <summary>
    /// The released argument surface of one action: a string or absent for every
    /// <c>ui_toggle</c> criterion, and a non-empty string for the two automation-id-only
    /// actions. A key the published schema does not carry is refused, not ignored.
    /// </summary>
    internal static bool TryReadArguments(UiActionKind kind, JsonObject arguments, out UiActionRequest request)
    {
        request = default;
        if (arguments.Any(argument => !Publishes(kind, argument.Key)))
            return false;

        if (kind != UiActionKind.Toggle)
        {
            if (!TryReadCriterion(arguments, "automation_id", out var only) || string.IsNullOrWhiteSpace(only))
                return false;
            request = new UiActionRequest(kind, only, null, null, null, null);
            return true;
        }

        if (!TryReadCriterion(arguments, "automation_id", out var automationId) ||
            !TryReadCriterion(arguments, "name", out var name) ||
            !TryReadCriterion(arguments, "control_type", out var controlType) ||
            !TryReadCriterion(arguments, "root_id", out var rootId) ||
            !TryReadCriterion(arguments, "xpath", out var xpath))
        {
            return false;
        }

        request = new UiActionRequest(kind, automationId, name, controlType, rootId, xpath);
        return true;
    }

    private static bool TryReadCriterion(JsonObject arguments, string key, out string? value)
    {
        value = null;
        if (!arguments.TryGetPropertyValue(key, out var node) || node is null)
            return true;
        if (node is not JsonValue scalar || !scalar.TryGetValue<string>(out var text))
            return false;
        value = text;
        return true;
    }

    /// <summary>
    /// Whether the released signature would send anything to the provider at all. A
    /// <c>ui_toggle</c> that names nothing is the backend's <c>ValueError</c>.
    /// </summary>
    internal static bool HasCriterion(UiActionRequest request) =>
        !string.IsNullOrEmpty(request.AutomationId) || !string.IsNullOrEmpty(request.Name) ||
        !string.IsNullOrEmpty(request.ControlType) || !string.IsNullOrEmpty(request.RootId) ||
        !string.IsNullOrEmpty(request.XPath);

    /// <summary>
    /// The released <c>ui_expand</c> payload. <paramref name="wasAlready"/> is the state read
    /// before dispatch, never an inference from the call succeeding.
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
    /// The released <c>_exact_automation_id_mismatch_payload</c>. It is a <c>BLOCKED</c> data
    /// payload, not an error: <c>ui_toggle</c> answers with it and performs no action.
    /// </summary>
    internal static JsonObject Mismatch(UiActionKind kind, UiActionRequest request, UiActionIdentity? candidate) => new()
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

    /// <summary>
    /// The released text for an element that does not offer the action's pattern, in the
    /// two shapes the release produces: the toggle message names the element and every
    /// pattern the provider reports, and the ExpandCollapse message names the id alone.
    /// </summary>
    internal static string UnsupportedPatternText(
        UiActionKind kind, string automationId, string controlType, string name, IReadOnlyList<string> supported)
    {
        if (kind != UiActionKind.Toggle)
            return $"Element '{automationId}' does not support ExpandCollapsePattern";
        var patterns = supported.Count > 0 ? string.Join(", ", supported) : "none detected";
        return "Element does not support TogglePattern. " +
            $"Element: {controlType} '{name}' (id='{automationId}'). Supported patterns: {patterns}";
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
}

/// <summary>One action request, already inside the released argument bounds.</summary>
internal readonly record struct UiActionRequest(
    UiActionKind Kind,
    string? AutomationId,
    string? Name,
    string? ControlType,
    string? RootId,
    string? XPath);

/// <summary>The element identity a blocked selector can report without reading geometry.</summary>
internal readonly record struct UiActionIdentity(string AutomationId, string Name, string ControlType);
