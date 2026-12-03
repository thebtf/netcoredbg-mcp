using System.Globalization;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>The released side-effecting pattern actions.</summary>
internal enum UiActionKind
{
    Toggle,
    Expand,
    Collapse,
    SetValue,
}

/// <summary>
/// <c>ui_toggle</c>, <c>ui_expand</c> and <c>ui_collapse</c> as the installed release
/// publishes them: the frozen schema and docstring of each tool, the argument surface,
/// the released payloads and the released refusals. Every member is pure — no UI
/// Automation call, no window, no process — so this one file is compiled into the
/// bridge, the standalone host and its contract checks.
///
/// The vocabulary is a closed three-value enum. No member names a bridge method, a
/// pattern interface or a type, so a request can select one of these three actions and
/// nothing else.
/// </summary>
internal static class NativeUiActionContract
{
    internal const string ToolToggle = "ui_toggle";
    internal const string ToolExpand = "ui_expand";
    internal const string ToolCollapse = "ui_collapse";
    internal const string ToolSetValue = "ui_set_value";

    /// <summary>The frozen <c>ui_toggleArguments</c> schema, byte for byte.</summary>
    internal const string SchemaToggle =
        """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_toggleArguments","type":"object"}""";

    internal const string SchemaExpand =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"}},"required":["automation_id"],"title":"ui_expandArguments","type":"object"}""";

    internal const string SchemaCollapse =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"}},"required":["automation_id"],"title":"ui_collapseArguments","type":"object"}""";

    internal const string SchemaSetValue =
        """{"properties":{"automation_id":{"title":"Automation Id","type":"string"},"value":{"title":"Value","type":"number"}},"required":["automation_id","value"],"title":"ui_set_valueArguments","type":"object"}""";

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
    internal const string RefusedPatternUnsupported = "UI_ACTION_PATTERN_UNSUPPORTED";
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
        UiActionKind.Toggle => ToolToggle,
        UiActionKind.Expand => ToolExpand,
        UiActionKind.SetValue => ToolSetValue,
        _ => ToolCollapse,
    };

    internal static string Name(UiActionKind kind) => kind switch
    {
        UiActionKind.Toggle => "toggle",
        UiActionKind.Expand => "expand",
        UiActionKind.SetValue => "set_value",
        _ => "collapse",
    };

    internal static bool TryParseKind(string? name, out UiActionKind kind)
    {
        switch (name)
        {
            case "toggle": kind = UiActionKind.Toggle; return true;
            case "expand": kind = UiActionKind.Expand; return true;
            case "collapse": kind = UiActionKind.Collapse; return true;
            case "set_value": kind = UiActionKind.SetValue; return true;
            default: kind = default; return false;
        }
    }

    /// <summary>
    /// Whether the released signature of this action publishes an argument at all. The
    /// automation-id-only actions and <c>ui_set_value</c> publish nothing else; a key
    /// their schema does not carry is refused at admission instead of being ignored.
    /// </summary>
    internal static bool Publishes(UiActionKind kind, string argument) => kind switch
    {
        UiActionKind.Toggle => ToggleArguments.Contains(argument, StringComparer.Ordinal),
        UiActionKind.SetValue => SetValueArguments.Contains(argument, StringComparer.Ordinal),
        _ => AutomationIdArguments.Contains(argument, StringComparer.Ordinal),
    };

    /// <summary>
    /// The released argument surface of one action: a string or absent for every
    /// <c>ui_toggle</c> criterion, the element's id plus its required numeric value for
    /// <c>ui_set_value</c>, and a non-empty string for the automation-id-only actions.
    /// </summary>
    internal static bool TryReadSelector(UiActionKind kind, JsonObject selector, out UiActionRequest request)
    {
        request = default;
        if (selector.Any(argument => !Publishes(kind, argument.Key)))
            return false;

        if (kind == UiActionKind.SetValue)
        {
            if (!TryReadCriterion(selector, "automation_id", out var valueId) || string.IsNullOrWhiteSpace(valueId) ||
                !TryReadFiniteNumber(selector, "value", out var value))
                return false;
            request = new UiActionRequest(kind, valueId, null, null, null, null, Value: value);
            return true;
        }

        if (kind != UiActionKind.Toggle)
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
        var candidate = ReadIdentity(backend);
        return Mismatch(request.Kind, request, candidate, backend);
    }

    private static UiActionIdentity? ReadIdentity(JsonObject backend)
    {
        if (backend["candidate"] is JsonObject candidate &&
            ReadText(candidate, "automationId") is { } candidateId)
        {
            return new UiActionIdentity(candidateId, ReadText(candidate, "name") ?? string.Empty,
                ReadText(candidate, "controlType") ?? string.Empty);
        }

        return ReadText(backend, "automationId") is { } id
            ? new UiActionIdentity(id, ReadText(backend, "name") ?? string.Empty,
                ReadText(backend, "controlType") ?? string.Empty)
            : null;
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
        ["toggled"] = false,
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

    /// <summary>The released selector block an action sends to the bridge.</summary>
    internal static JsonObject BridgeSelector(UiActionRequest request)
    {
        var selector = new JsonObject();
        if (!string.IsNullOrEmpty(request.AutomationId))
            selector["automationId"] = request.AutomationId;
        if (!string.IsNullOrEmpty(request.Name))
            selector["name"] = request.Name;
        if (!string.IsNullOrEmpty(request.ControlType))
            selector["controlType"] = request.ControlType;
        if (!string.IsNullOrEmpty(request.RootId))
            selector["rootAutomationId"] = request.RootId;
        if (!string.IsNullOrEmpty(request.XPath))
            selector["xpath"] = request.XPath;
        // ui_set_value publishes the value beside automation_id, and the released bridge
        // reads both from the same params object.
        if (request.Kind == UiActionKind.SetValue && request.Value is { } value)
            selector["value"] = value;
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
    double? Value = null);

/// <summary>The element identity a refusal or a blocked selector can report.</summary>
internal readonly record struct UiActionIdentity(string AutomationId, string Name, string ControlType);
