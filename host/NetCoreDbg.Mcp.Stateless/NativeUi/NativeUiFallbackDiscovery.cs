using System.Globalization;
using System.Text;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// One-bounded-exchange launch of the fallback discovery helper: the executable and
/// the arguments that precede the generated pipe name, nonce and bound process id.
/// Reused by the shared UI helper slot, which owns cancellation, drains and cleanup.
/// </summary>
internal readonly record struct NativeUiHelperLaunch(string Executable, string[] Prefix);

/// <summary>
/// The read-only release-compatible discovery contract used when the standalone
/// session has no configured FlaUI bridge. Selection is a configuration decision
/// made once: an absent bridge selects this fallback, while an explicitly configured
/// but unusable or failing bridge stays fail-closed and never reaches it.
///
/// Every member here is pure: argument shape, helper command planning, window
/// identity comparison and the release-shaped refusal payloads. No UI Automation
/// provider, window or process is touched, so the contract is testable without a GUI.
/// </summary>
internal static class NativeUiFallbackDiscovery
{
    internal const string PipeMode = "--native-ui-fallback-pipe";
    internal const string HostAssemblyName = "NetCoreDbg.Mcp.Stateless";
    internal const string ToolTree = "ui_get_window_tree";
    internal const string ToolFind = "ui_find_element";
    internal const string ToolSwitch = "ui_switch_window";
    internal const string ToolQuery = "ui_query";
    internal const string ToolFocus = FlaUIBridge.Commands.NativeUiFocusObservation.ToolFocus;
    internal const string ToolFocusedElement = FlaUIBridge.Commands.NativeUiFocusObservation.ToolFocusedElement;

    internal const int MaximumNodes = 4_096;
    internal const int MaximumSelectorScalars = 256;
    internal const int MaximumDepth = 32;
    internal const int MaximumChildren = 256;
    internal const int MaximumResults = 20;
    internal const int MaximumRuntimeIdLength = 64;
    internal const int MaximumArguments = 65_536;
    internal const string MaximumFrameBytesExceeded = "UI_DISCOVERY_LIMIT_EXCEEDED";

    internal const string RefusedUnreadable = "UI_DISCOVERY_UNREADABLE";
    internal const string RefusedTargetUnavailable = "UI_DISCOVERY_TARGET_UNAVAILABLE";
    internal const string RefusedTargetChanged = "UI_DISCOVERY_TARGET_CHANGED";
    internal const string RefusedLimitExceeded = "UI_DISCOVERY_LIMIT_EXCEEDED";
    internal const string RefusedUnavailable = "UI_DISCOVERY_UNAVAILABLE";

    /// <summary>Released pywinauto text for an XPath search, raised as NotImplementedError.</summary>
    internal const string XPathUnavailableReason =
        "XPath search requires FlaUI backend. " +
        "Install FlaUIBridge.exe or use automationId/name/controlType search instead.";

    /// <summary>Released pywinauto text for a window retarget request.</summary>
    internal const string SwitchUnavailableReason =
        "switch_window requires the FlaUI bridge backend. " +
        "The pywinauto backend does not support multi-window retargeting.";

    /// <summary>Released pywinauto text for a focused field query.</summary>
    internal const string QueryUnavailableReason =
        "FlaUI bridge required for focused UI evidence. " +
        "The pywinauto backend cannot provide bounded field proof.";

    internal const string EmptyCriteriaReason = "At least one search criterion must be provided";

    private static readonly string[] EnvelopeProperties =
        ["operation", "processId", "processIdentity", "hwnd", "tool", "arguments", "selectedWindow"];
    private static readonly string[] ElementArgumentProperties =
        ["automation_id", "name", "control_type", "root_id", "xpath", "fields", "max_results"];

    /// <summary>
    /// Plans the helper command from the running host. A framework-dependent host is
    /// re-entered through the dotnet muxer; a published apphost is re-entered directly.
    /// Anything else resolves no command, and the caller fails closed.
    /// </summary>
    internal static bool TryResolveHelperCommand(string? processPath, string? assemblyPath,
        out NativeUiHelperLaunch launch)
    {
        launch = default;
        if (string.IsNullOrWhiteSpace(processPath))
            return false;

        string resolvedProcess;
        try
        {
            resolvedProcess = Path.GetFullPath(processPath);
        }
        catch (Exception)
        {
            return false;
        }

        if (!File.Exists(resolvedProcess))
            return false;

        var fileName = Path.GetFileNameWithoutExtension(resolvedProcess);
        if (string.Equals(fileName, "dotnet", StringComparison.OrdinalIgnoreCase))
        {
            if (string.IsNullOrWhiteSpace(assemblyPath))
                return false;
            string resolvedAssembly;
            try
            {
                resolvedAssembly = Path.GetFullPath(assemblyPath);
            }
            catch (Exception)
            {
                return false;
            }

            if (!File.Exists(resolvedAssembly))
                return false;
            launch = new NativeUiHelperLaunch(resolvedProcess, [resolvedAssembly, PipeMode]);
            return true;
        }

        // A published apphost carries the host assembly name; any other host (test
        // runner, debugger host) would not answer the private mode, so refuse it.
        if (!string.Equals(fileName, HostAssemblyName, StringComparison.Ordinal) ||
            !resolvedProcess.EndsWith(".exe", StringComparison.OrdinalIgnoreCase))
            return false;
        launch = new NativeUiHelperLaunch(resolvedProcess, [PipeMode]);
        return true;
    }

    /// <summary>
    /// Reads the private helper arguments: mode, pipe, nonce, bound process id,
    /// process birth identity and the retained root handle.
    /// </summary>
    internal static bool TryParseHelperArguments(string[] arguments, out NativeUiFallbackLaunch launch)
    {
        return TryParseLaunch(arguments, PipeMode, out launch);
    }

    internal static bool TryParseLaunch(string[] arguments, string mode, out NativeUiFallbackLaunch launch)
    {
        launch = default;
        if (arguments.Length != 6 || !string.Equals(arguments[0], mode, StringComparison.Ordinal))
            return false;
        if (string.IsNullOrWhiteSpace(arguments[1]) || arguments[1].Length > 128 ||
            string.IsNullOrWhiteSpace(arguments[2]) || arguments[2].Length != 64)
            return false;
        if (!int.TryParse(arguments[3], NumberStyles.None, CultureInfo.InvariantCulture, out var processId) ||
            processId <= 0)
            return false;
        if (!long.TryParse(arguments[5], NumberStyles.None, CultureInfo.InvariantCulture, out var hwnd) ||
            hwnd <= 0)
            return false;
        if (!IsProcessIdentity(arguments[4], processId))
            return false;

        launch = new NativeUiFallbackLaunch(arguments[1], arguments[2], processId, arguments[4], hwnd);
        return true;
    }

    /// <summary>The birth identity the session already publishes: pid plus creation ticks.</summary>
    internal static string ProcessIdentity(int processId, long startTicks) => string.Concat(
        "process_",
        processId.ToString(CultureInfo.InvariantCulture),
        "_start_",
        startTicks.ToString(CultureInfo.InvariantCulture));

    internal static bool IsProcessIdentity(string? identity, int processId)
    {
        if (string.IsNullOrEmpty(identity))
            return false;
        var prefix = string.Concat("process_", processId.ToString(CultureInfo.InvariantCulture), "_start_");
        if (!identity.StartsWith(prefix, StringComparison.Ordinal))
            return false;
        return long.TryParse(identity.AsSpan(prefix.Length), NumberStyles.None, CultureInfo.InvariantCulture, out var ticks) &&
               ticks > 0;
    }

    internal static long StartTicks(string identity, int processId)
    {
        var prefix = string.Concat("process_", processId.ToString(CultureInfo.InvariantCulture), "_start_");
        return long.Parse(identity.AsSpan(prefix.Length), NumberStyles.None, CultureInfo.InvariantCulture);
    }

    /// <summary>
    /// Strict envelope check. Mirrors the bridge route: the bound process id, the
    /// tool set, an object argument bag and an optional window identity, with no
    /// unknown properties accepted.
    /// </summary>
    internal static bool TryReadEnvelope(JsonObject request, int boundProcessId, out NativeUiFallbackEnvelope envelope)
    {
        envelope = default;
        if (NativeUiDiscoveryContract.Text(request, "operation") != "legacy_discovery" ||
            request.Count != EnvelopeProperties.Length ||
            request.Any(property => !EnvelopeProperties.Contains(property.Key, StringComparer.Ordinal)))
        {
            return false;
        }

        if (!Integer(request["processId"], out var processId) || processId != boundProcessId ||
            NativeUiDiscoveryContract.Text(request, "processIdentity") is not { } identity ||
            !IsProcessIdentity(identity, processId) ||
            request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) || hwnd <= 0 ||
            NativeUiDiscoveryContract.Text(request, "tool") is not { } tool ||
            !NativeUiReadContract.SupportsObservation(tool) ||
            request["arguments"] is not JsonObject arguments)
        {
            return false;
        }

        JsonObject? selectedWindow = null;
        if (request["selectedWindow"] is JsonObject selected)
        {
            if (!TryReadWindowIdentity(selected, out _, out _))
                return false;
            selectedWindow = selected;
        }
        else if (request["selectedWindow"] is JsonValue || request["selectedWindow"] is JsonArray)
        {
            return false;
        }

        if (tool == NativeUiReadContract.SmokeDrag && selectedWindow is null) return false;
        envelope = new NativeUiFallbackEnvelope(tool, identity, hwnd, processId, arguments, selectedWindow);
        return true;
    }

    internal static bool TryReadWindowIdentity(JsonObject window, out long hwnd, out int[] runtimeId)
    {
        hwnd = 0;
        runtimeId = [];
        if (window.Count != 2)
            return false;
        var text = NativeUiDiscoveryContract.Text(window, "hwnd");
        if (string.IsNullOrEmpty(text) || text.Length > 32 ||
            !long.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out hwnd) || hwnd <= 0)
        {
            return false;
        }

        if (window["runtimeId"] is not JsonArray { Count: >= 1 and <= MaximumRuntimeIdLength } values)
            return false;
        var ids = new int[values.Count];
        for (var index = 0; index < values.Count; index++)
        {
            if (!Integer(values[index], out ids[index]))
                return false;
        }

        runtimeId = ids;
        return true;
    }

    internal static JsonObject WindowIdentity(long hwnd, IReadOnlyList<int> runtimeId)
    {
        var ids = new JsonArray();
        foreach (var value in runtimeId)
            ids.Add(value);
        return new JsonObject
        {
            ["hwnd"] = hwnd.ToString(CultureInfo.InvariantCulture),
            ["runtimeId"] = ids,
        };
    }

    /// <summary>
    /// The caller's retained selection is a comparison value, never a selection.
    /// A supplied window must still be the bound handle with the same runtime identity.
    /// </summary>
    internal static bool SelectedWindowHolds(JsonObject? selectedWindow, long hwnd, IReadOnlyList<int> runtimeId)
    {
        if (selectedWindow is null)
            return true;
        if (!TryReadWindowIdentity(selectedWindow, out var selectedHwnd, out var selectedRuntimeId))
            return false;
        return selectedHwnd == hwnd && selectedRuntimeId.AsSpan().SequenceEqual(runtimeId.ToArray());
    }

    /// <summary>Released tool argument ranges; the host validates the same bounds over MCP.</summary>
    internal static bool TryReadTreeLimits(JsonObject arguments, out int maxDepth, out int maxChildren)
    {
        maxDepth = 3;
        maxChildren = 50;
        return Whitelist(arguments, "max_depth", "max_children") &&
               OptionalInteger(arguments, "max_depth", 0, MaximumDepth, ref maxDepth) &&
               OptionalInteger(arguments, "max_children", 1, MaximumChildren, ref maxChildren);
    }

    internal static bool TryReadWindowSelector(JsonObject arguments, out string? automationId, out string? name)
    {
        automationId = null;
        name = null;
        return Whitelist(arguments, "automation_id", "name") &&
               OptionalSelector(arguments, "automation_id", ref automationId) &&
               OptionalSelector(arguments, "name", ref name);
    }

    internal static bool TryReadElementArguments(JsonObject arguments, out JsonObject selector,
        out string? rootId, out string? xpath, out JsonArray? fields, out int maxResults)
    {
        selector = new JsonObject();
        rootId = null;
        xpath = null;
        fields = null;
        maxResults = MaximumResults;
        if (!Whitelist(arguments, ElementArgumentProperties))
            return false;

        string? automationId = null;
        string? name = null;
        string? controlType = null;
        if (!OptionalSelector(arguments, "automation_id", ref automationId) ||
            !OptionalSelector(arguments, "name", ref name) ||
            !OptionalSelector(arguments, "control_type", ref controlType) ||
            !OptionalSelector(arguments, "root_id", ref rootId))
        {
            return false;
        }

        if (arguments.TryGetPropertyValue("xpath", out var xpathNode) && xpathNode is not null)
        {
            if (xpathNode is not JsonValue xpathValue || !xpathValue.TryGetValue<string>(out var expression) ||
                string.IsNullOrWhiteSpace(expression) || expression.Length > MaximumArguments)
            {
                return false;
            }

            xpath = expression;
        }

        if (arguments.TryGetPropertyValue("fields", out var fieldsNode) && fieldsNode is not null)
        {
            if (fieldsNode is not JsonArray array ||
                array.Any(item => item is not JsonValue value || !value.TryGetValue<string>(out _)))
            {
                return false;
            }

            fields = (JsonArray)array.DeepClone();
        }

        if (arguments.TryGetPropertyValue("max_results", out var limit) && limit is not null)
        {
            if (!Integer(limit, out var requested)) return false;
            maxResults = Math.Clamp(requested, 1, MaximumResults);
        }

        if (automationId is not null)
            selector["automationId"] = automationId;
        if (name is not null)
            selector["name"] = name;
        if (controlType is not null)
            selector["controlType"] = controlType;
        return true;
    }

    /// <summary>Released pywinauto text for a DataGrid selection query.</summary>
    internal const string GridUnavailableReason =
        "FlaUI bridge required for DataGrid evidence. " +
        "The pywinauto backend cannot provide UIA Grid/Selection proof.";

    /// <summary>
    /// Released pywinauto payload for a focused field query. The public wrapper turns
    /// the backend's intermediate UNSUPPORTED into BLOCKED with no elements.
    ///
    /// A <c>selection</c>-only query against a DataGrid selector is routed to the grid
    /// reader first, so it publishes the DataGrid reason instead of the generic one.
    /// </summary>
    internal static JsonObject QueryBlocked(JsonObject? selector = null, JsonArray? fields = null) => new()
    {
        ["status"] = "BLOCKED",
        ["unsupported"] = true,
        ["backend"] = "pywinauto",
        ["reason"] = IsGridSelectionQuery(selector, fields) ? GridUnavailableReason : QueryUnavailableReason,
        ["elements"] = new JsonArray(),
    };

    /// <summary>Released <c>_is_datagrid_selection_query</c>: selection-only, no XPath, grid control type.</summary>
    private static bool IsGridSelectionQuery(JsonObject? selector, JsonArray? fields)
    {
        if (fields is not { Count: 1 } || fields[0] is not JsonValue only ||
            !only.TryGetValue<string>(out var field) || !string.Equals(field, "selection", StringComparison.Ordinal))
        {
            return false;
        }

        var controlType = selector is null ? null : NativeUiDiscoveryContract.Text(selector, "controlType");
        return controlType is not null &&
               (string.Equals(controlType, "datagrid", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(controlType, "data_grid", StringComparison.OrdinalIgnoreCase) ||
                string.Equals(controlType, "grid", StringComparison.OrdinalIgnoreCase));
    }

    internal const string RouteBridge = "bridge";
    internal const string RouteFallback = "fallback";
    internal const string RouteRefused = "refused";

    /// <summary>
    /// Chooses which backend serves the five released discovery tools. Kept as one
    /// pure decision so the three configurations stay distinguishable:
    ///
    /// <list type="bullet">
    /// <item>nothing configured and the fallback can run — <c>fallback</c>;</item>
    /// <item>a configured bridge that resolves to a bridge file — <c>bridge</c>;</item>
    /// <item>everything else, including a configured bridge that does not resolve and
    /// any non-Windows host — <c>refused</c> with <c>UI_DISCOVERY_UNAVAILABLE</c>.</item>
    /// </list>
    ///
    /// A configured but unusable bridge must never be served by the fallback: that
    /// would report a broken primary installation as a successful read.
    /// </summary>
    internal static JsonObject SelectRoute(string? configuredBridge, string? resolvedBridge, bool platformWindows = true,
        bool helperAvailable = true)
    {
        if (!string.IsNullOrWhiteSpace(configuredBridge))
        {
            return resolvedBridge is not null && IsBridgeFile(resolvedBridge)
                ? new JsonObject { ["route"] = RouteBridge, ["bridge"] = resolvedBridge }
                : new JsonObject { ["route"] = RouteRefused, ["code"] = RefusedUnavailable };
        }

        if (!platformWindows || !helperAvailable)
            return new JsonObject { ["route"] = RouteRefused, ["code"] = RefusedUnavailable };

        return new JsonObject { ["route"] = RouteFallback };
    }

    private static bool IsBridgeFile(string path) =>
        path.EndsWith(".exe", StringComparison.OrdinalIgnoreCase) ||
        path.EndsWith(".dll", StringComparison.OrdinalIgnoreCase);

    internal static JsonObject Respond(JsonObject window, JsonObject? data, string? error)
    {
        var response = new JsonObject
        {
            ["kind"] = "legacy_discovery",
            ["window"] = window.DeepClone(),
        };
        if (error is not null)
            response["error"] = error;
        else if (data is not null)
            response["data"] = data;
        return response;
    }

    internal static JsonObject Missing(JsonObject window, string criteria)
    {
        var result = Respond(window, null, NotFoundReason(criteria));
        result["errorType"] = "element_not_found";
        return result;
    }

    internal static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    internal static string CriteriaText(string? automationId, string? name, string? controlType)
    {
        var parts = new List<string>(3);
        if (automationId is not null)
            parts.Add($"'auto_id': '{automationId}'");
        if (name is not null)
            parts.Add($"'title': '{name}'");
        if (controlType is not null)
            parts.Add($"'control_type': '{controlType}'");
        return "{" + string.Join(", ", parts) + "}";
    }

    /// <summary>Released pywinauto <c>ElementNotFoundError</c> text for a wrapped selector.</summary>
    internal static string NotFoundReason(string criteria) =>
        $"Element not found with criteria {criteria}: timed out";

    /// <summary>Released pywinauto <c>ElementAmbiguousError</c> text for a wrapped selector.</summary>
    internal static string AmbiguousReason(string criteria, int matches) =>
        $"There are {matches} elements that match the criteria {criteria}";

    /// <summary>
    /// The released selector bound. A selector is capped at
    /// <see cref="MaximumSelectorScalars"/> Unicode scalars, not UTF-16 units: a
    /// surrogate pair is one character, so counting <see cref="string.Length"/> would
    /// refuse a long-but-legal selector, or admit a lone surrogate as a character.
    /// </summary>
    internal static bool FitsText(string value)
    {
        var scalars = 0;
        foreach (var rune in value.EnumerateRunes())
        {
            if (++scalars > MaximumSelectorScalars || Rune.IsControl(rune))
                return false;
        }

        return true;
    }

    private static bool Whitelist(JsonObject arguments, params string[] names) =>
        arguments.All(property => names.Contains(property.Key, StringComparer.Ordinal));

    private static bool OptionalInteger(JsonObject arguments, string name, int minimum, int maximum, ref int target)
    {
        if (!arguments.TryGetPropertyValue(name, out var node) || node is null)
            return true;
        if (!Integer(node, out var number) || number < minimum || number > maximum)
            return false;
        target = number;
        return true;
    }

    /// <summary>
    /// The released optional scoping root: absent, null or a fitting string. It is the same
    /// rule every selector field uses, exposed so the selected-item read admits
    /// <c>root_id</c> exactly as the text read does.
    /// </summary>
    internal static bool AcceptsRoot(JsonObject arguments, ref string? rootId) =>
        OptionalSelector(arguments, "root_id", ref rootId);

    private static bool OptionalSelector(JsonObject arguments, string name, ref string? target)
    {
        if (!arguments.TryGetPropertyValue(name, out var node) || node is null)
            return true;
        if (node is not JsonValue value || !value.TryGetValue<string>(out var text) ||
            string.IsNullOrWhiteSpace(text) || !FitsText(text))
        {
            return false;
        }

        target = text;
        return true;
    }

    private static bool Integer(JsonNode? value, out int number)
    {
        number = 0;
        return value is JsonValue field && field.TryGetValue<int>(out number);
    }
}

internal readonly record struct NativeUiFallbackLaunch(
    string PipeName,
    string Nonce,
    int ProcessId,
    string ProcessIdentity,
    long RootHwnd);

internal readonly record struct NativeUiFallbackEnvelope(
    string Tool,
    string Identity,
    long Hwnd,
    int ProcessId,
    JsonObject Arguments,
    JsonObject? SelectedWindow);
