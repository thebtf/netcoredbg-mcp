using System.Diagnostics;
using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.Definitions;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// Read-only projection of the released discovery tools onto the bound debuggee.
/// Every window and selector is re-verified against the bound process incarnation;
/// a caller-supplied handle is echoed only after it matches a live owned top-level
/// window, so this route cannot retarget, activate or focus another process's UI.
/// </summary>
internal static class NativeUiLegacyDiscoveryCommand
{
    private const string ToolTree = "ui_get_window_tree";
    private const string ToolSwitch = "ui_switch_window";
    private const string ToolFind = "ui_find_element";
    private const string ToolQuery = "ui_query";

    private const string RefusedUnreadable = "UI_DISCOVERY_UNREADABLE";
    private const string RefusedTargetUnavailable = "UI_DISCOVERY_TARGET_UNAVAILABLE";
    private const string RefusedTargetChanged = "UI_DISCOVERY_TARGET_CHANGED";

    private const int MaximumNodes = 4_096;
    private const int MaximumSelectorScalars = 256;
    private const int MaximumRuntimeIdLength = 64;

    private static readonly string[] Tools = [ToolTree, ToolSwitch, ToolFind, ToolQuery];

    private static readonly string[] EnvelopeProperties =
        ["operation", "processId", "processIdentity", "hwnd", "tool", "arguments", "selectedWindow"];

    private static readonly string[] ElementArgumentProperties =
        ["automation_id", "name", "control_type", "root_id", "xpath", "fields", "max_results"];

    internal static bool IsLegacyDiscovery(JsonObject request) => Text(request, "operation") == "legacy_discovery";

    internal static JsonObject Observe(JsonObject request, int boundProcessId, UIA3Automation automation)
    {
        if (!TryParseEnvelope(request, boundProcessId, out var envelope))
            return Refused(RefusedUnreadable);

        Process? process = null;
        try
        {
            process = Process.GetProcessById(boundProcessId);
            _ = process.SafeHandle;
            var mainHandle = new IntPtr(envelope.Hwnd);
            if (!NativeUiInvokeCommand.IsTargetCurrent(process, envelope.Identity, mainHandle))
                return Refused(RefusedTargetUnavailable);

            // The caller's own handle is a comparison value, never a selection: every
            // window on this route comes from the bound process's live top-level list.
            var windows = ElementCommands.GetProcessTopLevelWindows(automation, boundProcessId);
            var main = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == mainHandle);
            if (main is null || !NativeUiInvokeCommand.IsRootBound(main, boundProcessId, mainHandle))
                return Refused(RefusedTargetChanged);

            if (envelope.Tool == ToolSwitch)
            {
                var mainScope = new WindowScope(main, envelope.Hwnd,
                    envelope.Hwnd.ToString(CultureInfo.InvariantCulture),
                    NativeUiInvokeCommand.ReadRuntimeId(main));
                var switched = ObserveSwitch(boundProcessId, windows, envelope.Arguments);
                if (switched.Refusal is { } switchRefusal)
                    return Refused(switchRefusal);
                var resulting = switched.Window ?? mainScope;
                var switchedRecheck = Recheck(automation, process, envelope.Identity, boundProcessId, mainHandle,
                    resulting);
                return switchedRecheck is not null
                    ? Refused(switchedRecheck)
                    : Respond(switched, resulting);
            }

            var scopeFailure = TryResolveScope(envelope.SelectedWindow, windows, main, boundProcessId, envelope.Hwnd,
                out var scope);
            if (scopeFailure is not null)
                return Refused(scopeFailure);

            // Every read below is bounded to the selected root: a control that
            // belongs to another enumerated top-level HWND is that window's, even
            // when UIA nests it inside the selected root's control tree.
            var outcome = envelope.Tool switch
            {
                ToolTree => ObserveTree(windows, scope, boundProcessId, envelope.Arguments),
                ToolFind => ObserveFind(boundProcessId, envelope.Identity, windows, scope, envelope.Arguments),
                ToolQuery => ObserveQuery(automation, boundProcessId, windows, scope, envelope.Arguments),
                _ => ToolOutcome.Refused(RefusedUnreadable),
            };
            if (outcome.Refusal is { } refusal)
                return Refused(refusal);

            var recheck = Recheck(automation, process, envelope.Identity, boundProcessId, mainHandle,
                outcome.Window ?? scope);
            if (recheck is not null)
                return Refused(recheck);
            if (outcome.TreeProvenance is { } provenance &&
                !TreeProvenanceHolds(automation, boundProcessId, provenance))
                return Refused(RefusedTargetChanged);
            return Respond(outcome, outcome.Window ?? scope);
        }
        catch (Exception)
        {
            return Refused(RefusedUnreadable);
        }
        finally
        {
            process?.Dispose();
        }
    }

    private static JsonObject Respond(ToolOutcome outcome, WindowScope resulting)
    {
        var response = new JsonObject
        {
            ["kind"] = "legacy_discovery",
            ["window"] = WindowIdentity(resulting.HwndText, resulting.RuntimeId),
        };
        if (outcome.Error is { } error)
            response["error"] = error;
        else if (outcome.Data is { } data)
            response["data"] = data;
        else
            return Refused(RefusedUnreadable);
        if (outcome.Target is { } target)
            response["target"] = target;
        return response;
    }

    internal static bool TryParseEnvelope(JsonObject request, int boundProcessId, out LegacyDiscoveryEnvelope envelope)
    {
        envelope = default;
        if (request.Count != EnvelopeProperties.Length ||
            request.Any(property => !EnvelopeProperties.Contains(property.Key, StringComparer.Ordinal)))
        {
            return false;
        }

        if (Text(request, "operation") != "legacy_discovery" ||
            !Integer(request["processId"], out var pid) || pid != boundProcessId ||
            Text(request, "processIdentity") is not { Length: > 0 } identity ||
            request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) || hwnd <= 0 ||
            Text(request, "tool") is not { } tool || !Tools.Contains(tool, StringComparer.Ordinal) ||
            request["arguments"] is not JsonObject arguments)
        {
            return false;
        }

        JsonObject? selectedWindow = null;
        if (request["selectedWindow"] is JsonObject selected)
        {
            if (!TryReadWindowIdentity(selected, out _, out _, out _))
                return false;
            selectedWindow = selected;
        }
        else if (request["selectedWindow"] is not null)
        {
            return false;
        }

        envelope = new LegacyDiscoveryEnvelope(tool, identity, hwnd, arguments, selectedWindow);
        return true;
    }

    internal static bool TryReadWindowIdentity(JsonObject window, out long hwnd, out int[] runtimeId, out string hwndText)
    {
        hwnd = 0;
        runtimeId = [];
        hwndText = string.Empty;
        if (window.Count != 2)
            return false;
        var text = Text(window, "hwnd");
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
            if (values[index] is not JsonValue value || !value.TryGetValue<int>(out ids[index]))
                return false;
        }

        runtimeId = ids;
        hwndText = text;
        return true;
    }

    internal static JsonObject WindowIdentity(string hwndText, int[] runtimeId) => new()
    {
        ["hwnd"] = hwndText,
        ["runtimeId"] = RuntimeId(runtimeId),
    };

    internal static bool TryReadTreeLimits(JsonObject arguments, out int maxDepth, out int maxChildren)
    {
        maxDepth = 3;
        maxChildren = 50;
        return Whitelist(arguments, "max_depth", "max_children") &&
               OptionalInteger(arguments, "max_depth", 0, 32, ref maxDepth) &&
               OptionalInteger(arguments, "max_children", 1, 256, ref maxChildren);
    }

    internal static bool TryReadWindowSelector(JsonObject arguments, out string? automationId, out string? name)
    {
        automationId = null;
        name = null;
        return Whitelist(arguments, "automation_id", "name") &&
               OptionalSelector(arguments, "automation_id", ref automationId) &&
               OptionalSelector(arguments, "name", ref name) &&
               (automationId is not null || name is not null);
    }

    internal static bool TryReadElementArguments(
        JsonObject arguments,
        out JsonObject selector,
        out string? rootId,
        out string? xpath,
        out JsonArray? fields,
        out int maxResults)
    {
        selector = new JsonObject();
        rootId = null;
        xpath = null;
        fields = null;
        maxResults = 20;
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
                string.IsNullOrWhiteSpace(expression))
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

        if (arguments.TryGetPropertyValue("max_results", out var maxResultsNode) && maxResultsNode is not null)
        {
            // Released clamp: the bridge bounds the page instead of refusing it.
            if (maxResultsNode is not JsonValue maxResultsValue ||
                !maxResultsValue.TryGetValue<int>(out var requested))
            {
                return false;
            }

            maxResults = Math.Clamp(requested, 1, 20);
        }

        if (automationId is not null)
            selector["automationId"] = automationId;
        if (name is not null)
            selector["name"] = name;
        if (controlType is not null)
            selector["controlType"] = controlType;
        return true;
    }

    /// <summary>
    /// Released window-selection priority: AutomationId wins over Name across the
    /// whole list, and duplicates are a refusal rather than a first match.
    /// Returns -1 for no match, -2 for ambiguity and otherwise the window index.
    /// </summary>
    internal static int SelectUniqueWindow(
        IReadOnlyList<(string AutomationId, string Name)> windows, string? automationId, string? name)
    {
        if (automationId is not null)
        {
            var matches = Enumerable.Range(0, windows.Count)
                .Where(index => string.Equals(windows[index].AutomationId, automationId, StringComparison.Ordinal))
                .Take(2).ToArray();
            if (matches.Length != 0)
                return matches.Length == 1 ? matches[0] : -2;
        }

        if (name is null)
            return -1;
        var nameMatches = Enumerable.Range(0, windows.Count)
            .Where(index => string.Equals(windows[index].Name, name, StringComparison.Ordinal))
            .Take(2).ToArray();
        return nameMatches.Length switch { 0 => -1, 1 => nameMatches[0], _ => -2 };
    }

    private static ToolOutcome ObserveTree(
        List<AutomationElement> windows, WindowScope scope, int pid, JsonObject arguments)
    {
        if (!TryReadTreeLimits(arguments, out var maxDepth, out var maxChildren))
            return ToolOutcome.Refused(RefusedUnreadable);

        // Provenance is captured before the build so a window that appears or is
        // replaced mid-walk cannot be published as part of this observation.
        var provenance = new List<(long Hwnd, int[] RuntimeId)>(windows.Count);
        foreach (var window in windows)
        {
            var handle = ElementCommands.SafeHandle(window);
            if (handle == IntPtr.Zero)
                return ToolOutcome.Refused(RefusedUnreadable);
            provenance.Add((handle.ToInt64(), NativeUiInvokeCommand.ReadRuntimeId(window)));
        }

        var array = new JsonArray();
        try
        {
            var budget = MaximumNodes;
            foreach (var window in windows)
            {
                array.Add(BoundTree(window, maxDepth, maxChildren, 0, pid,
                    new NativeRootBoundary(windows, window), ref budget));
            }
        }
        catch (InvalidOperationException)
        {
            // A foreign or truncated descendant makes the whole tree unpublished:
            // a partial tree would misrepresent which nodes were verified.
            return ToolOutcome.Refused(RefusedUnreadable);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        var primary = SafeText(() => scope.Root.Name);
        if (primary.Length == 0 && windows.Count != 0)
            primary = SafeText(() => windows[0].Name);
        return ToolOutcome.Success(new JsonObject
        {
            ["windows"] = array,
            ["count"] = array.Count,
            ["primary"] = primary,
        }, null, null) with
        { TreeProvenance = provenance, Window = scope };
    }

    /// <summary>
    /// Tree node for one verified bound-process element. Every child is checked
    /// before it is read, so a window that hosts another process's content (or a
    /// subtree that disappears mid-walk) refuses the observation rather than
    /// publishing foreign nodes. A child that is another live top-level window of
    /// the bound process is that window's own root: it is published in its own
    /// <c>windows[]</c> entry and never inside this tree.
    /// </summary>
    private static JsonObject BoundTree(
        AutomationElement element, int maxDepth, int maxChildren, int depth, int pid, NativeRootBoundary boundary,
        ref int budget)
    {
        if (budget-- <= 0)
            throw new InvalidOperationException("The bounded tree walk exceeded its node budget.");
        if (!element.Properties.ProcessId.TryGetValue(out var observedPid) || observedPid != pid)
            throw new InvalidOperationException("An element outside the bound process was observed.");

        var node = ElementCommands.BuildElementInfo(element, includePatterns: depth == 0);
        if (depth >= maxDepth)
            return node;

        var children = element.FindAllChildren();
        if (children.Length > budget)
            throw new InvalidOperationException("The bounded tree walk exceeded its node budget.");

        var childArray = new JsonArray();
        var contentCount = 0;
        foreach (var child in children)
        {
            if (!child.Properties.ProcessId.TryGetValue(out var childPid) || childPid != pid)
                throw new InvalidOperationException("A child is outside the bound process.");
            if (boundary.IsOtherRoot(child)) continue;
            if (++contentCount <= maxChildren)
                childArray.Add(BoundTree(child, maxDepth, maxChildren, depth + 1, pid, boundary, ref budget));
        }
        if (contentCount > maxChildren)
            childArray.Add(new JsonObject { ["truncated"] = true, ["total"] = contentCount });

        node["children"] = childArray;
        return node;
    }

    private static ToolOutcome ObserveSwitch(int pid, List<AutomationElement> windows, JsonObject arguments)
    {
        if (!TryReadWindowSelector(arguments, out var automationId, out var name))
            return ToolOutcome.Refused(RefusedUnreadable);

        // A switch re-enumerates owned live roots, so a stale prior selection never
        // blocks recovery and no previously supplied handle participates in it.
        var identities = windows
            .Select(window => (AutomationId: SafeText(() => window.Properties.AutomationId.ValueOrDefault),
                Name: SafeText(() => window.Name)))
            .ToArray();
        var selection = SelectUniqueWindow(identities, automationId, name);
        if (selection < 0)
        {
            return ToolOutcome.Failed(selection == -1
                ? $"No top-level window of the bound process matches {(automationId is not null ? $"automation_id '{automationId}'" : $"name '{name}'")}."
                : "More than one top-level window matches; pass a unique automation_id.");
        }

        var match = windows[selection];
        var handle = ElementCommands.SafeHandle(match);
        if (handle == IntPtr.Zero || !NativeUiInvokeCommand.IsRootBound(match, pid, handle))
            return ToolOutcome.Refused(RefusedTargetChanged);
        var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(match);
        return ToolOutcome.Success(new JsonObject
        {
            ["switched"] = true,
            ["title"] = SafeText(() => match.Name),
            ["automationId"] = SafeText(() => match.AutomationId),
        }, null, new WindowScope(match, handle.ToInt64(),
            handle.ToInt64().ToString(CultureInfo.InvariantCulture), runtimeId));
    }

    private static ToolOutcome ObserveFind(
        int pid, string identity, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        if (!TryReadElementArguments(arguments, out var selector, out var rootId, out var xpath, out _, out _))
            return ToolOutcome.Refused(RefusedUnreadable);
        if (selector.Count == 0 && xpath is null)
            return ToolOutcome.Failed("At least one search criterion is required: automation_id, name, control_type, or xpath.");
        var rootFailure = ResolveSearchRoot(scope, rootId, pid, windows, out var searchRoot, out var rootError);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
            return ToolOutcome.Failed(rootError);

        // Content of another enumerated top-level HWND is that window's own root.
        var boundary = new NativeRootBoundary(windows, searchRoot);

        // Released find_element: ordinary criteria are ANDed and searched as
        // descendants in document order; XPath is used only when no ordinary
        // criterion is supplied, and it reports its full match count.
        AutomationElement? element;
        int? matchCount = null;
        string? warning = null;
        try
        {
            if (selector.Count != 0)
            {
                element = FirstBoundMatch(searchRoot, AutomationIdOf(selector), NameOf(selector),
                    ControlTypeOf(selector), pid, boundary);
            }
            else
            {
                var matches = ScopedDiscoveryXPath.Select(searchRoot, pid, xpath!, boundary.IsOtherRoot);
                matchCount = matches.Count;
                element = matches.Count == 0 ? null : matches[0];
                if (matches.Count > 1)
                {
                    warning = $"XPath matched {matches.Count} elements; returning first. " +
                              "Use more specific XPath to avoid ambiguity.";
                }
            }
        }
        catch (ArgumentException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (InvalidOperationException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        if (element is null)
        {
            // Released FindByXPath reports only found/xpath/matchCount on a miss,
            // while the ordinary selector miss carries the search-root context.
            if (matchCount is not null)
            {
                return ToolOutcome.Success(new JsonObject
                {
                    ["found"] = false,
                    ["xpath"] = xpath,
                    ["matchCount"] = matchCount,
                }, null, null) with
                { Window = scope };
            }

            return NotFound(pid, windows, searchRoot);
        }

        JsonObject info;
        try
        {
            info = ElementCommands.BuildElementInfo(element);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        if (matchCount is not null)
        {
            info["matchCount"] = matchCount;
            if (warning is not null)
                info["warning"] = warning;
        }

        // Authority for an action is admitted only by an exact AutomationId-only
        // resolution that is unique across the entire selected root.
        var target = TryBuildTarget(pid, identity, scope, windows, element, out var proven) ? proven : null;
        return ToolOutcome.Success(info, target, null) with { Window = scope };
    }

    /// <summary>
    /// First descendant of the selected root that satisfies every supplied ordinary
    /// criterion. The walk is preorder over verified bound-process nodes, so a
    /// foreign or unreadable descendant refuses the observation instead of being
    /// skipped or read. Another enumerated top-level window of the bound process is
    /// not a descendant to search: its controls belong to its own root.
    /// </summary>
    private static AutomationElement? FirstBoundMatch(
        AutomationElement root, string? automationId, string? name, ControlType? controlType, int pid,
        NativeRootBoundary boundary)
    {
        // Released search is FindFirstDescendant, so the root itself is traversed
        // but never returned as its own match.
        if (!root.Properties.ProcessId.TryGetValue(out var rootPid) || rootPid != pid)
            throw new InvalidOperationException("An element outside the bound process was observed.");

        var pending = new Stack<AutomationElement>();
        var visited = 1;
        PushBoundChildren(root, pending, pid, boundary, ref visited);
        while (pending.Count != 0)
        {
            var current = pending.Pop();
            if (++visited > MaximumNodes)
                throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
            if (MatchesBoundSelector(current, automationId, name, controlType))
                return current;

            PushBoundChildren(current, pending, pid, boundary, ref visited);
        }

        return null;
    }

    /// <summary>
    /// Pushes verified children in document order. Each child's process identity
    /// is read before it enters the walk, so a foreign subtree refuses the search
    /// instead of being read or silently skipped; a child that is another live
    /// top-level window of the bound process is left out of this root's search.
    /// </summary>
    private static void PushBoundChildren(
        AutomationElement parent, Stack<AutomationElement> pending, int pid, NativeRootBoundary boundary,
        ref int visited)
    {
        var children = parent.FindAllChildren();
        if (visited + pending.Count + children.Length > MaximumNodes)
            throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
        for (var index = children.Length - 1; index >= 0; index--)
        {
            if (!children[index].Properties.ProcessId.TryGetValue(out var childPid) || childPid != pid)
                throw new InvalidOperationException("An element outside the bound process was observed.");
            if (boundary.IsOtherRoot(children[index]))
                continue;
            pending.Push(children[index]);
        }
    }

    private static bool MatchesBoundSelector(
        AutomationElement element, string? automationId, string? name, ControlType? controlType)
    {
        if (automationId is not null &&
            !string.Equals(SafeText(() => element.Properties.AutomationId.ValueOrDefault), automationId,
                StringComparison.Ordinal))
            return false;
        if (name is not null && !string.Equals(SafeText(() => element.Name), name, StringComparison.Ordinal))
            return false;
        if (controlType is not null)
        {
            try
            {
                if (element.ControlType != controlType.Value)
                    return false;
            }
            catch (Exception)
            {
                return false;
            }
        }

        return true;
    }

    private static string? AutomationIdOf(JsonObject selector) =>
        selector["automationId"] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static string? NameOf(JsonObject selector) =>
        selector["name"] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static ControlType? ControlTypeOf(JsonObject selector)
    {
        if (selector["controlType"] is not JsonValue value || !value.TryGetValue<string>(out var text))
            return null;
        if (!Enum.TryParse<ControlType>(text, true, out var controlType) ||
            !Enum.IsDefined(typeof(ControlType), controlType))
            throw new ArgumentException($"Unknown controlType: {text}");
        return controlType;
    }

    /// <summary>
    /// Released query priority: AutomationId first, then XPath, then name and/or
    /// control type. Each stage returns the first match in document order and the
    /// walk refuses a foreign or unreadable descendant instead of skipping it,
    /// while another live top-level window of the bound process stays outside this
    /// root's search.
    /// </summary>
    private static AutomationElement? CascadeMatch(
        AutomationElement root, JsonObject selector, string? xpath, int pid, NativeRootBoundary boundary)
    {
        var automationId = AutomationIdOf(selector);
        if (automationId is not null)
        {
            var match = FirstBoundMatch(root, automationId, null, null, pid, boundary);
            if (match is not null)
                return match;
        }

        if (xpath is not null)
        {
            var matches = ScopedDiscoveryXPath.Select(root, pid, xpath, boundary.IsOtherRoot);
            return matches.Count == 0 ? null : matches[0];
        }

        var name = NameOf(selector);
        var controlType = ControlTypeOf(selector);
        return name is null && controlType is null
            ? null
            : FirstBoundMatch(root, null, name, controlType, pid, boundary);
    }

    /// <summary>
    /// Direct children of a verified node, each checked against the bound process
    /// before any property is read or projected. A child that is another live
    /// top-level window of the bound process is not this node's content.
    /// </summary>
    private static List<AutomationElement> BoundChildren(
        AutomationElement parent, int maximum, int pid, NativeRootBoundary boundary)
    {
        var children = parent.FindAllChildren();
        var result = new List<AutomationElement>(Math.Min(children.Length, Math.Max(0, maximum)));
        for (var index = 0; index < children.Length && result.Count < maximum; index++)
        {
            if (!children[index].Properties.ProcessId.TryGetValue(out var observedPid) || observedPid != pid)
                throw new InvalidOperationException("An element outside the bound process was observed.");
            if (boundary.IsOtherRoot(children[index]))
                continue;
            result.Add(children[index]);
        }

        return result;
    }

    private static ToolOutcome NotFound(int pid, List<AutomationElement> windows, AutomationElement searchRoot) =>
        ToolOutcome.Success(new JsonObject
        {
            ["found"] = false,
            ["searchRootName"] = SafeText(() => searchRoot.Name),
            ["searchRootAutomationId"] = SafeText(() => searchRoot.AutomationId),
            ["searchRootOffscreen"] = SafeBool(() => searchRoot.Properties.IsOffscreen.ValueOrDefault),
            ["processId"] = pid,
            ["topLevelWindowCount"] = windows.Count,
        }, null, null);

    private static ToolOutcome ObserveQuery(
        UIA3Automation automation, int pid, List<AutomationElement> windows, WindowScope scope,
        JsonObject arguments)
    {
        if (!TryReadElementArguments(arguments, out var selector, out var rootId, out var xpath, out var fields,
                out var maxResults))
            return ToolOutcome.Refused(RefusedUnreadable);
        if (fields is null)
            return ToolOutcome.Refused(RefusedUnreadable);
        var invalid = LegacyQueryProjection.InvalidFields(arguments);
        if (invalid is not null)
            return ToolOutcome.Success(invalid, null, null) with { Window = scope };

        var rootFailure = ResolveSearchRoot(scope, rootId, pid, windows, out var searchRoot, out var rootError);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
            return ToolOutcome.Failed(rootError);

        // Content of another enumerated top-level HWND is that window's own root.
        var boundary = new NativeRootBoundary(windows, searchRoot);

        // Released query mirrors the find cascade: AutomationId, then XPath, then
        // name/control type, first match wins; selector-free keeps root+children.
        IReadOnlyList<AutomationElement> elements;
        int matchCount;
        try
        {
            if (selector.Count == 0 && xpath is null)
            {
                // Released ResolveElements collects the root plus up to maxResults
                // children, so element_count can exceed the returned page by one.
                var children = BoundChildren(searchRoot, maxResults, pid, boundary);
                elements = new[] { searchRoot }.Concat(children).ToArray();
                matchCount = elements.Count;
            }
            else
            {
                var match = CascadeMatch(searchRoot, selector, xpath, pid, boundary);
                elements = match is null ? [] : new[] { match };
                matchCount = match is null ? 0 : 1;
            }
        }
        catch (ArgumentException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (InvalidOperationException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        if (matchCount == 0)
            return ToolOutcome.Failed("Element not found for the query selector.");

        var windowMap = new Dictionary<IntPtr, AutomationElement>();
        foreach (var window in windows)
        {
            var handle = ElementCommands.SafeHandle(window);
            if (handle != IntPtr.Zero)
                windowMap.TryAdd(handle, window);
        }

        JsonObject raw;
        try
        {
            var requestedFields = SnapshotCommands.ReadFields(new JsonObject { ["fields"] = fields.DeepClone() });
            raw = SnapshotCommands.BuildQueryResult(requestedFields, maxResults, elements, automation, windowMap, pid);
        }
        catch (ArgumentException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }

        return ToolOutcome.Success(LegacyQueryProjection.Project(raw, arguments), null, null) with { Window = scope };
    }

    private static string? ResolveSearchRoot(
        WindowScope scope, string? rootId, int pid, List<AutomationElement> windows, out AutomationElement root,
        out string? error)
    {
        root = scope.Root;
        error = null;
        if (rootId is null)
            return null;
        if (string.Equals(SafeText(() => scope.Root.Properties.AutomationId.ValueOrDefault), rootId,
                StringComparison.Ordinal) ||
            string.Equals(SafeText(() => scope.Root.Name), rootId, StringComparison.Ordinal))
        {
            return null;
        }

        GuardedSelectorResolution resolution;
        try
        {
            // A root_id may only name a control of the selected window's own
            // subtree, never one that belongs to another enumerated top-level HWND.
            resolution = ElementCommands.ResolveUniqueBoundElement(scope.Root,
                new JsonObject { ["automationId"] = rootId }, pid, MaximumNodes,
                excluded: new NativeRootBoundary(windows, scope.Root).IsOtherRoot);
        }
        catch (Exception)
        {
            return RefusedUnreadable;
        }

        switch (resolution.Outcome)
        {
            case GuardedSelectorOutcome.Unique:
                root = resolution.Element!;
                return null;
            case GuardedSelectorOutcome.Missing:
                error = $"Root element not found: '{rootId}'.";
                return null;
            case GuardedSelectorOutcome.Ambiguous:
                error = $"Ambiguous root '{rootId}': more than one element matches in the selected window.";
                return null;
            default:
                return RefusedUnreadable;
        }
    }

    private static bool TryBuildTarget(
        int pid, string identity, WindowScope scope, List<AutomationElement> windows, AutomationElement element,
        out JsonObject target)
    {
        target = new JsonObject();
        try
        {
            var handle = new IntPtr(scope.Hwnd);
            if (!ElementCommands.TryResolveOwningTopLevelHwnd(element, new[] { handle }, out var owning) ||
                owning != handle)
                return false;
            if (!element.Properties.ProcessId.TryGetValue(out var observedPid) || observedPid != pid)
                return false;
            if (!element.Properties.AutomationId.TryGetValue(out var automationId) ||
                string.IsNullOrWhiteSpace(automationId) ||
                !NativeUiWindowTreeCommand.FitsText(automationId, MaximumSelectorScalars))
            {
                return false;
            }

            // Action authority under #501: one exact readable AutomationId, unique
            // across the whole selected root, and the same element observed now.
            var proof = ElementCommands.ResolveUniqueBoundElement(scope.Root,
                new JsonObject { ["automationId"] = automationId }, pid, MaximumNodes,
                requireReadableAutomationId: true,
                excluded: new NativeRootBoundary(windows, scope.Root).IsOtherRoot);
            if (proof.Outcome != GuardedSelectorOutcome.Unique ||
                !NativeUiInvokeCommand.ReadRuntimeId(proof.Element!).AsSpan()
                    .SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(element)))
            {
                return false;
            }

            var elementRuntimeId = NativeUiInvokeCommand.ReadRuntimeId(element);
            if (!NativeUiInvokeCommand.IsRootBound(scope.Root, pid, handle) ||
                !NativeUiInvokeCommand.ReadRuntimeId(scope.Root).AsSpan().SequenceEqual(scope.RuntimeId))
            {
                return false;
            }

            target = new JsonObject
            {
                ["processIdentity"] = identity,
                ["hwnd"] = scope.HwndText,
                ["rootRuntimeId"] = RuntimeId(scope.RuntimeId),
                ["elementRuntimeId"] = RuntimeId(elementRuntimeId),
            };
            return true;
        }
        catch (Exception)
        {
            return false;
        }
    }

    private static string? TryResolveScope(
        JsonObject? selectedWindow,
        List<AutomationElement> windows,
        AutomationElement main,
        int pid,
        long mainHwnd,
        out WindowScope scope)
    {
        scope = default;
        if (selectedWindow is null)
        {
            scope = new WindowScope(main, mainHwnd, mainHwnd.ToString(CultureInfo.InvariantCulture),
                NativeUiInvokeCommand.ReadRuntimeId(main));
            return null;
        }

        if (!TryReadWindowIdentity(selectedWindow, out var hwnd, out var runtimeId, out var hwndText))
            return RefusedTargetChanged;
        var handle = new IntPtr(hwnd);
        var match = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == handle);
        if (match is null || !NativeUiInvokeCommand.IsRootBound(match, pid, handle) ||
            !NativeUiInvokeCommand.ReadRuntimeId(match).AsSpan().SequenceEqual(runtimeId))
        {
            return RefusedTargetChanged;
        }

        scope = new WindowScope(match, hwnd, hwndText, runtimeId);
        return null;
    }

    private static string? Recheck(
        UIA3Automation automation,
        Process process,
        string identity,
        int pid,
        IntPtr mainHandle,
        WindowScope resulting)
    {
        if (!NativeUiInvokeCommand.IsTargetCurrent(process, identity, mainHandle))
            return RefusedTargetChanged;
        var live = ElementCommands.GetProcessTopLevelWindows(automation, pid);
        var current = live.FirstOrDefault(window => ElementCommands.SafeHandle(window) == new IntPtr(resulting.Hwnd));
        if (current is null || !NativeUiInvokeCommand.IsRootBound(current, pid, new IntPtr(resulting.Hwnd)) ||
            !NativeUiInvokeCommand.ReadRuntimeId(current).AsSpan().SequenceEqual(resulting.RuntimeId))
        {
            return RefusedTargetChanged;
        }

        return null;
    }

    /// <summary>
    /// Confirms that a published all-window tree still describes the same live
    /// owned windows with the same runtime identities. Called after the build so a
    /// partial or replaced enumeration is refused instead of published.
    /// </summary>
    internal static bool TreeProvenanceHolds(
        UIA3Automation automation, int pid, IReadOnlyList<(long Hwnd, int[] RuntimeId)> provenance)
    {
        try
        {
            var live = ElementCommands.GetProcessTopLevelWindows(automation, pid);
            if (live.Count != provenance.Count)
                return false;
            for (var index = 0; index < live.Count; index++)
            {
                var handle = ElementCommands.SafeHandle(live[index]);
                if (handle.ToInt64() != provenance[index].Hwnd ||
                    !NativeUiInvokeCommand.ReadRuntimeId(live[index]).AsSpan()
                        .SequenceEqual(provenance[index].RuntimeId))
                {
                    return false;
                }
            }

            return true;
        }
        catch (Exception)
        {
            return false;
        }
    }

    private static bool Whitelist(JsonObject arguments, params string[] names) =>
        arguments.All(property => names.Contains(property.Key, StringComparer.Ordinal));

    private static bool OptionalInteger(JsonObject arguments, string name, int minimum, int maximum, ref int target)
    {
        if (!arguments.TryGetPropertyValue(name, out var node) || node is null)
            return true;
        if (node is not JsonValue value || !value.TryGetValue<int>(out var number) || number < minimum || number > maximum)
            return false;
        target = number;
        return true;
    }

    private static bool OptionalSelector(JsonObject arguments, string name, ref string? target)
    {
        if (!arguments.TryGetPropertyValue(name, out var node) || node is null)
            return true;
        if (node is not JsonValue value || !value.TryGetValue<string>(out var text) ||
            string.IsNullOrWhiteSpace(text) || !NativeUiWindowTreeCommand.FitsText(text, MaximumSelectorScalars))
        {
            return false;
        }

        target = text;
        return true;
    }

    private static JsonArray RuntimeId(int[] values)
    {
        var result = new JsonArray();
        foreach (var value in values)
            result.Add(value);
        return result;
    }

    private static bool Integer(JsonNode? value, out int number)
    {
        number = 0;
        return value is JsonValue field && field.TryGetValue<int>(out number);
    }

    private static string? Text(JsonObject value, string name) =>
        value[name] is JsonValue field && field.TryGetValue<string>(out var text) ? text : null;

    private static string SafeText(Func<string?> read)
    {
        try { return read() ?? string.Empty; }
        catch { return string.Empty; }
    }

    private static bool SafeBool(Func<bool> read)
    {
        try { return read(); }
        catch { return false; }
    }

    private static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    internal readonly record struct LegacyDiscoveryEnvelope(
        string Tool, string Identity, long Hwnd, JsonObject Arguments, JsonObject? SelectedWindow);

    internal readonly record struct WindowScope(AutomationElement Root, long Hwnd, string HwndText, int[] RuntimeId);

    private sealed record ToolOutcome(
        JsonObject? Data,
        JsonObject? Target,
        string? Error,
        WindowScope? Window,
        string? Refusal,
        IReadOnlyList<(long Hwnd, int[] RuntimeId)>? TreeProvenance = null)
    {
        internal static ToolOutcome Success(JsonObject data, JsonObject? target, WindowScope? window) =>
            new(data, target, null, window, null);

        internal static ToolOutcome Failed(string error) => new(null, null, error, null, null);

        internal static ToolOutcome Refused(string code) => new(null, null, null, null, code);
    }
}
