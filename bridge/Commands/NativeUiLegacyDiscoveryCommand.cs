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
internal static partial class NativeUiLegacyDiscoveryCommand
{
    private const string ToolTree = "ui_get_window_tree";
    private const string ToolSwitch = "ui_switch_window";
    private const string ToolFind = "ui_find_element";
    private const string ToolQuery = "ui_query";
    private const string ToolFocus = NativeUiFocusObservation.ToolFocus;
    private const string ToolFocusedElement = NativeUiFocusObservation.ToolFocusedElement;

    private const string RefusedUnreadable = "UI_DISCOVERY_UNREADABLE";
    private const string RefusedTargetUnavailable = "UI_DISCOVERY_TARGET_UNAVAILABLE";
    private const string RefusedTargetChanged = "UI_DISCOVERY_TARGET_CHANGED";

    private const int MaximumNodes = 4_096;

    /// <summary>
    /// Matches the cap of the live top-level window enumeration
    /// (<c>NativeTopLevelWindowDiscovery.MaximumEnumeratedWindows</c>), so the excluded
    /// allowance can never exceed the number of roots the caller could have enumerated.
    /// </summary>
    private const int MaximumEnumeratedRoots = 1_024;
    private const int MaximumSelectorScalars = 256;
    private const int MaximumRuntimeIdLength = 64;

    private static readonly string[] EnvelopeProperties =
        ["operation", "processId", "processIdentity", "hwnd", "tool", "arguments", "selectedWindow"];

    private static readonly string[] ElementArgumentProperties =
        ["automation_id", "name", "control_type", "root_id", "xpath", "fields", "max_results"];

    internal static bool IsLegacyDiscovery(JsonObject request) => Text(request, "operation") == "legacy_discovery";

    internal static JsonObject Observe(JsonObject request, int boundProcessId, UIA3Automation automation, bool snapshot)
    {
        if (!TryParseEnvelope(request, boundProcessId, out var envelope))
            return Refused(RefusedUnreadable);

        Process? process = null;
        var stage = WindowReadStage.Process;
        try
        {
            process = Process.GetProcessById(boundProcessId);
            _ = process.SafeHandle;
            var mainHandle = new IntPtr(envelope.Hwnd);
            if (!NativeUiInvokeCommand.IsTargetCurrent(process, envelope.Identity, mainHandle))
                return Refused(RefusedTargetUnavailable);

            // The caller's own handle is a comparison value, never a selection: every
            // window on this route comes from the bound process's live top-level list.
            stage = WindowReadStage.Enumerate;
            var windows = ElementCommands.GetProcessTopLevelWindows(automation, boundProcessId);
            var main = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == mainHandle);
            if (main is null || !NativeUiInvokeCommand.IsRootBound(main, boundProcessId, mainHandle))
                return Refused(RefusedTargetChanged);

            var provenance = new (long Hwnd, int[] RuntimeId)[windows.Count];
            for (int i = 0; i < windows.Count; i++)
            {
                var handle = ElementCommands.SafeHandle(windows[i]);
                if (handle == IntPtr.Zero) return Refused(RefusedUnreadable);
                provenance[i] = (handle.ToInt64(), NativeUiInvokeCommand.ReadRuntimeId(windows[i]));
            }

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
                    resulting, provenance);
                return switchedRecheck is not null
                    ? Refused(switchedRecheck)
                    : Respond(switched, resulting);
            }

            stage = WindowReadStage.SelectedScope;
            var scopeFailure = TryResolveScope(envelope.SelectedWindow, main, windows, boundProcessId,
                envelope.Tool is ToolFocus or ToolFocusedElement,
                out var scope);
            if (scopeFailure is not null)
                return Refused(scopeFailure);

            // Selector reads stay below their selected root. A process-scoped focus
            // read can also observe another enumerated window of this same instance.
            stage = WindowReadStage.Observe;
            var outcome = envelope.Tool switch
            {
                ToolTree => ObserveTree(windows, scope, boundProcessId, envelope.Arguments),
                ToolFind => ObserveFind(boundProcessId, envelope.Identity, windows, scope, envelope.Arguments, scope.Hwnd == envelope.Hwnd),
                ToolQuery => ObserveQuery(automation, boundProcessId, windows, scope, envelope.Arguments, snapshot),
                NativeUiPropertyContract.ToolProperty => ObserveProperty(automation, boundProcessId, windows, scope, envelope.Arguments),
                NativeUiPropertyContract.ToolText => ObserveText(automation, boundProcessId, windows, scope, envelope.Arguments),
                NativeUiSelectionContract.ToolSelectedItem => ObserveSelectedItem(automation, boundProcessId, windows, scope, envelope.Arguments),
                NativeUiGridContract.ToolGrid => ObserveGrid(boundProcessId, windows, scope, envelope.Arguments),
                NativeUiReadContract.SmokeDrag => ObserveSmokeDrag(boundProcessId, windows, scope, envelope.Arguments),
                NativeTextObservation.Extract or NativeTextObservation.State => ObserveTextField(envelope.Tool, boundProcessId, windows, scope, envelope.Arguments),
                ToolFocus => ObserveFocus(automation, boundProcessId, windows, scope, envelope.Arguments),
                ToolFocusedElement => ObserveFocusedElement(automation, boundProcessId, windows, scope, envelope.Arguments, envelope.SelectedWindow is null),
                _ => ToolOutcome.Refused(RefusedUnreadable),
            };
            if (outcome.Refusal is { } refusal)
                return Refused(refusal);

            stage = WindowReadStage.Recheck;
            var recheck = Recheck(automation, process, envelope.Identity, boundProcessId, mainHandle,
                outcome.Window ?? scope, provenance);
            if (recheck is not null)
                return Refused(recheck);

            return Respond(outcome, outcome.Window ?? scope);
        }
        catch (SnapshotObservationLimitException)
        {
            return Refused("UI_DISCOVERY_LIMIT_EXCEEDED");
        }
        catch (Exception error)
        {
            return Refused(NativeWindowReadDiagnostic.Code(stage, error));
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
        if (outcome.NamedObservation is { } comparison)
            response["namedObservation"] = comparison;
        if (outcome.GestureCache is { Count: > 0 } cache)
            response[NativeGestureObservation.Key] = cache;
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
            Text(request, "tool") is not { } tool || !NativeUiReadContract.SupportsObservation(tool) ||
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

        if (tool == NativeUiGridContract.ToolGrid && (selectedWindow is null || !NativeUiGridContract.IsReadObservation(arguments)) ||
            tool == NativeUiReadContract.SmokeDrag && selectedWindow is null)
            return false;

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

        if (!IsGridSelectionQuery(arguments) && arguments.TryGetPropertyValue("max_results", out var maxResultsNode) && maxResultsNode is not null)
        {
            // Released clamp: the bridge bounds the page instead of refusing it.
            if (maxResultsNode is not JsonValue maxResultsValue) return false;
            if (maxResultsValue.TryGetValue<int>(out var pageSize)) maxResults = Math.Clamp(pageSize, 1, 20);
            else if (maxResultsValue.TryGetValue<long>(out var wide)) maxResults = (int)Math.Clamp(wide, 1, 20);
            else return false;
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

    /// <summary>
    /// Accounting for one discovery read. Three counters, each an independent hard cap:
    /// at most <see cref="MaximumNodes"/> elements are published as this root's content,
    /// at most as many direct children as the caller has already enumerated live
    /// top-level windows are stepped over as that window's own root, and every charge —
    /// admitted node or stepped-over sibling — spends one inspection of one fixed
    /// ceiling that admits the sum of both allowances and no more. A sibling another root
    /// owns therefore spends the excluded allowance and never the result-node budget it
    /// used to consume, while total provider work for the read stays one bounded number.
    /// Exhaustion fails closed: the caller refuses instead of publishing a partial
    /// observation, so a sibling that was skipped is never reported as a covered search.
    /// </summary>
    private sealed class DiscoveryWalk
    {
        private readonly int _nodeLimit;
        private readonly int _excludedLimit;
        private int _admissions;
        private int _excluded;
        private int _inspections;

        private DiscoveryWalk(int excludedLimit, int nodeLimit) => (_excludedLimit, _nodeLimit) = (excludedLimit, nodeLimit);

        private int InspectionLimit => _nodeLimit + MaximumEnumeratedRoots;

        /// <summary>
        /// A read of one root. <paramref name="rootCount"/> is the already enumerated
        /// live top-level window count of the bound process, itself capped by the
        /// enumeration that produced it, and it is also the excluded-edge allowance: a
        /// tree read walks every root in turn, so at most that many sibling edges can be
        /// stepped over across the whole read.
        /// </summary>
        internal static DiscoveryWalk For(int rootCount, int nodeLimit = MaximumNodes) =>
            new(Math.Clamp(rootCount, 0, MaximumEnumeratedRoots), nodeLimit);

        /// <summary>
        /// True when <paramref name="count"/> more identities could still be read in
        /// this walk. Used before a child enumeration is iterated, so a node whose
        /// children exceed the remaining capacity refuses instead of being read.
        /// </summary>
        internal bool CanInspect(int count) => count >= 0 && count <= InspectionLimit - _inspections;

        internal bool TryInspect()
        {
            if (_inspections >= InspectionLimit) return false;
            _inspections++;
            return true;
        }

        /// <summary>Charges one element published as this root's content.</summary>
        internal bool TryAdmit()
        {
            if (_admissions >= _nodeLimit || !TryInspect())
                return false;
            _admissions++;
            return true;
        }

        /// <summary>Charges one direct child admitted as another enumerated root.</summary>
        internal bool TryExclude()
        {
            if (_excluded >= _excludedLimit || !TryInspect())
                return false;
            _excluded++;
            return true;
        }
    }

    private static ToolOutcome ObserveTree(
        List<AutomationElement> windows, WindowScope scope, int pid, JsonObject arguments)
    {
        if (!TryReadTreeLimits(arguments, out var maxDepth, out var maxChildren))
            return ToolOutcome.Refused(RefusedUnreadable);

        var array = new JsonArray();
        var cache = new JsonObject();
        try
        {
            var walk = DiscoveryWalk.For(windows.Count);
            foreach (var window in windows)
            {
                array.Add(BoundTree(window, maxDepth, maxChildren, 0, pid,
                    new NativeRootBoundary(windows, window), walk, ElementCommands.SafeHandle(window).ToInt64() == scope.Hwnd ? cache : null));
            }
        }
        catch (Exception error)
        {
            return ToolOutcome.Refused(NativeWindowReadDiagnostic.Code(WindowReadStage.TreeProperties, error));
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
        { Window = scope, GestureCache = cache };
    }

    /// <summary>
    /// Tree node for one verified bound-process element. Every child is checked
    /// before it is read, so a window that hosts another process's content (or a
    /// subtree that disappears mid-walk) refuses the observation rather than
    /// publishing foreign nodes. A child that is another live top-level window of
    /// the bound process is that window's own root: it is published in its own
    /// <c>windows[]</c> entry and never inside this tree, and it is charged to the
    /// excluded-edge allowance rather than to this tree's node budget.
    /// </summary>
    private static JsonObject BoundTree(
        AutomationElement element, int maxDepth, int maxChildren, int depth, int pid, NativeRootBoundary boundary,
        DiscoveryWalk walk, JsonObject? cache)
    {
        if (!walk.TryAdmit())
            throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
        if (!element.Properties.ProcessId.TryGetValue(out var observedPid) || observedPid != pid)
            throw new InvalidOperationException("An element outside the bound process was observed.");

        var node = ElementCommands.BuildElementInfo(element, includePatterns: depth == 0);
        if (cache is not null) NativeGestureObservation.Observe(cache, node, () => ReadRuntimeIdOrNull(element));
        if (depth >= maxDepth)
            return node;

        var children = element.FindAllChildren();
        if (!walk.CanInspect(children.Length))
            throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);

        var childArray = new JsonArray();
        var contentCount = 0;
        foreach (var child in children)
        {
            if (!walk.CanInspect(1))
                throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
            if (!child.Properties.ProcessId.TryGetValue(out var childPid) || childPid != pid)
                throw new NativeWindowReadException(WindowReadStage.TreeChildOwner);
            if (!boundary.IsContentOfRoot(child))
            {
                if (!walk.TryExclude())
                    throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
                continue;
            }

            if (++contentCount <= maxChildren)
                childArray.Add(BoundTree(child, maxDepth, maxChildren, depth + 1, pid, boundary, walk, cache));
            else if (!walk.TryInspect())
                throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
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

    internal static (AutomationElement Scope, AutomationElement Target)? ResolveClick(
        UIA3Automation automation, AutomationElement root, int pid, JsonObject arguments, bool exact)
    {
        if (!TryReadElementArguments(arguments, out var selector, out var rootId, out var xpath, out _, out _) ||
            selector.Count == 0 && xpath is null) return null;
        var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
        if (exact)
        {
            var resolved = ResolveOwnedInvokeId(root, pid, windows, AutomationIdOf(selector)!);
            if (resolved.Outcome == GuardedSelectorOutcome.Ambiguous) throw new System.Reflection.AmbiguousMatchException("The click selector is ambiguous.");
            return resolved.Outcome == GuardedSelectorOutcome.Unique ? (root, resolved.Element!) : null;
        }
        var boundary = new NativeRootBoundary(windows, root);
        var walk = DiscoveryWalk.For(windows.Count);
        var scope = rootId is null || MatchesSelectedRootIdentity(root, rootId) ? root :
            FirstBoundMatch(root, rootId, null, null, pid, boundary, walk, requireUnique: true, requireReadable: true);
        if (scope is null) return null;
        if (selector.Count != 0)
        {
            var found = FirstBoundMatch(scope, AutomationIdOf(selector), NameOf(selector), ControlTypeOf(selector), pid, boundary, walk, requireUnique: true, requireReadable: true);
            return found is null ? null : (scope, found);
        }
        var matches = ScopedDiscoveryXPath.Select(scope, pid, xpath!, node => !boundary.IsContentOfRoot(node));
        if (matches.Count > 1) throw new System.Reflection.AmbiguousMatchException("The click selector is ambiguous.");
        return matches.Count == 1 ? (scope, matches[0]) : null;
    }

    private static ToolOutcome ObserveFind(
        int pid, string identity, List<AutomationElement> windows, WindowScope scope, JsonObject arguments, bool originalWindow)
    {
        bool evidence = arguments["_smokeFindEvidence"] is JsonValue token && token.TryGetValue<bool>(out var requested) && requested;
        if (evidence) arguments.Remove("_smokeFindEvidence");
        var uniqueForInvoke = arguments["_uniqueForInvoke"] is JsonValue flag && flag.TryGetValue<bool>(out var strict) && strict;
        if (uniqueForInvoke) arguments.Remove("_uniqueForInvoke");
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
        var boundary = new NativeRootBoundary(windows, scope.Root);
        var walk = DiscoveryWalk.For(windows.Count);

        // Released find_element: ordinary criteria are ANDed and searched as
        // descendants in document order; XPath is used only when no ordinary
        // criterion is supplied, and it reports its full match count.
        AutomationElement? element;
        int? matchCount = null;
        string? warning = null;
        (string Id, int[] RuntimeId)? exact = null;
        var exactId = uniqueForInvoke && rootId is null && selector.Count == 1 ? AutomationIdOf(selector) : null;
        try
        {
            if (exactId is not null)
            {
                var resolution = ResolveOwnedInvokeId(scope.Root, pid, windows, exactId);
                if (resolution.Outcome == GuardedSelectorOutcome.Unobservable) return ToolOutcome.Refused(RefusedUnreadable);
                if (resolution.Outcome == GuardedSelectorOutcome.Ambiguous) return ToolOutcome.Failed("The invocation selector is ambiguous.");
                element = resolution.Element;
                if (element is not null)
                {
                    var runtimeId = NativeUiInvokeCommand.ReadRuntimeId(element);
                    if (runtimeId.AsSpan().SequenceEqual(scope.RuntimeId)) element = null;
                    else exact = (exactId, runtimeId);
                }
            }
            else if (selector.Count != 0)
            {
                element = FirstBoundMatch(searchRoot, AutomationIdOf(selector), NameOf(selector),
                    ControlTypeOf(selector), pid, boundary, walk, requireUnique: uniqueForInvoke);
            }
            else
            {
                var matches = ScopedDiscoveryXPath.Select(searchRoot, pid, xpath!, node => !boundary.IsContentOfRoot(node));
                matchCount = matches.Count;
                if (uniqueForInvoke && matches.Count > 1) return ToolOutcome.Failed("The invocation selector is ambiguous.");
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
            if (evidence)
            {
                if (element.Properties.IsOffscreen.TryGetValue(out var offscreen)) info["visible"] = !offscreen;
                if (element.Properties.IsEnabled.TryGetValue(out var enabled)) info["enabled"] = enabled;
            }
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
        var target = originalWindow && TryBuildTarget(pid, identity, scope, windows, element, exact, out var proven) ? proven : null;
        var comparison = originalWindow && target is null && !string.IsNullOrWhiteSpace(Text(info, "name")) && Text(info, "automationId") == ""
            ? ObserveEmptyId(identity, scope, element) : null;
        return ToolOutcome.Success(info, target, null) with { Window = scope, NamedObservation = comparison };
    }

    private static JsonObject? ObserveEmptyId(string identity, WindowScope scope, AutomationElement element)
    {
        try
        {
            if (!element.Properties.AutomationId.TryGetValue(out var id) || id != "") return null;
            return new JsonObject
            {
                ["processIdentity"] = identity,
                ["hwnd"] = scope.HwndText,
                ["rootRuntimeId"] = RuntimeId(scope.RuntimeId),
                ["elementRuntimeId"] = RuntimeId(NativeUiInvokeCommand.ReadRuntimeId(element)),
            };
        }
        catch (Exception) { return null; } // The read still succeeds without an identity for later comparison.
    }

    internal static FlaUI.Core.CacheRequest SelectorCache(AutomationElement root)
    {
        var properties = root.Automation.PropertyLibrary.Element;
        return new FlaUI.Core.CacheRequest
        {
            TreeScope = TreeScope.Element,
            AutomationElementMode = AutomationElementMode.Full,
            Properties = { properties.ProcessId, properties.AutomationId, properties.NativeWindowHandle, properties.RuntimeId },
        };
    }

    /// <summary>
    /// First descendant of the selected root that satisfies every supplied ordinary
    /// criterion. First-match reads keep preorder. All walks verify process ownership, so a
    /// foreign or unreadable descendant refuses the observation instead of being
    /// skipped or read. Another enumerated top-level window of the bound process is
    /// not a descendant to search: its controls belong to its own root.
    /// </summary>
    private static AutomationElement? FirstBoundMatch(
        AutomationElement root, string? automationId, string? name, ControlType? controlType, int pid,
        NativeRootBoundary boundary, DiscoveryWalk walk, Action<AutomationElement>? onMiss = null, bool requireUnique = false, bool requireReadable = false)
    {
        // Released search is FindFirstDescendant, so the root itself is traversed
        // but never returned as its own match.
        if (!root.Properties.ProcessId.TryGetValue(out var rootPid) || rootPid != pid)
            throw new InvalidOperationException("An element outside the bound process was observed.");

        if (!walk.TryAdmit())
            throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
        var cache = onMiss is null ? SelectorCache(root) : null;
        if (name is not null) cache?.Add(root.Automation.PropertyLibrary.Element.Name);
        if (controlType.HasValue) cache?.Add(root.Automation.PropertyLibrary.Element.ControlType);
        using var activation = cache?.Activate();
        bool Matches(AutomationElement element) => requireReadable
            ? MatchesActionSelector(element, automationId, name, controlType)
            : MatchesBoundSelector(element, automationId, name, controlType);

        if (requireUnique)
        {
            AutomationElement[] Children(AutomationElement parent)
            {
                // FlaUI keeps the active request on the calling thread.
                using var worker = cache?.Activate();
                return parent.FindAllChildren();
            }

            var admitted = new Queue<AutomationElement>();
            admitted.Enqueue(root);
            AutomationElement? found = null;
            foreach (var children in OwnedChildBatch.Read(admitted, Children))
            {
                if (!walk.CanInspect(children.Length))
                    throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
                foreach (var child in children)
                {
                    if (!AdmitChild(child, pid, boundary, walk)) continue;
                    if (Matches(child))
                    {
                        if (found is not null)
                        {
                            if (requireReadable) throw new System.Reflection.AmbiguousMatchException("The invocation selector is ambiguous.");
                            throw new InvalidOperationException("The invocation selector is ambiguous.");
                        }
                        found = child;
                    }
                    else onMiss?.Invoke(child);
                    admitted.Enqueue(child);
                }
            }
            return found;
        }

        var pending = new Stack<AutomationElement>();
        PushBoundChildren(root, pending, pid, boundary, walk);
        while (pending.TryPop(out var current))
        {
            if (Matches(current)) return current;
            onMiss?.Invoke(current);
            PushBoundChildren(current, pending, pid, boundary, walk);
        }
        return null;
    }

    /// <summary>
    /// Pushes verified children in document order. Each child's process identity
    /// is read before it enters the walk, so a foreign subtree refuses the search
    /// instead of being read or silently skipped; a child that is another live
    /// top-level window of the bound process is left out of this root's search and
    /// charged to the excluded-edge allowance instead of the walk's node budget.
    /// </summary>
    private static void PushBoundChildren(
        AutomationElement parent, Stack<AutomationElement> pending, int pid, NativeRootBoundary boundary,
        DiscoveryWalk walk)
    {
        var children = parent.FindAllChildren();
        if (!walk.CanInspect(children.Length))
            throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
        for (var index = children.Length - 1; index >= 0; index--)
        {
            if (AdmitChild(children[index], pid, boundary, walk)) pending.Push(children[index]);
        }
    }

    private static bool AdmitChild(AutomationElement child, int pid, NativeRootBoundary boundary, DiscoveryWalk walk)
    {
        if (!child.Properties.ProcessId.TryGetValue(out var childPid) || childPid != pid)
            throw new InvalidOperationException("An element outside the bound process was observed.");
        var content = boundary.IsContentOfRoot(child);
        if (!(content ? walk.TryAdmit() : walk.TryExclude()))
            throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
        return content;
    }

    private static bool MatchesBoundSelector(
        AutomationElement element, string? automationId, string? name, ControlType? controlType)
    {
        if (automationId is not null &&
            !string.Equals(element.Properties.AutomationId.ValueOrDefault, automationId,
                StringComparison.Ordinal))
            return false;
        if (name is not null && !string.Equals(element.Name, name, StringComparison.Ordinal))
            return false;
        return controlType is null || element.ControlType == controlType.Value;
    }

    private static bool MatchesActionSelector(AutomationElement element, string? id, string? name, ControlType? type)
    {
        if (type.HasValue)
        {
            if (!element.Properties.ControlType.TryGetValue(out var observed)) return false;
            if (observed != type.Value) return false;
        }
        // An unlabeled element cannot match a nonempty name. UIA reports provider read failures
        // separately; do not catch those here or a possibly matching element could be skipped.
        if (name is not null && !string.Equals(name, element.Properties.Name.ValueOrDefault, StringComparison.Ordinal))
            return false;
        if (id is null) return true;
        if (!element.Properties.AutomationId.TryGetValue(out var actual)) return false;
        if (actual is null) throw new InvalidOperationException("Unreadable AutomationId.");
        return id == actual;
    }

    private static string? AutomationIdOf(JsonObject selector) =>
        selector["automationId"] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static string? NameOf(JsonObject selector) =>
        selector["name"] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static ControlType? ControlTypeOf(JsonObject selector)
    {
        if (selector["controlType"] is not JsonValue value || !value.TryGetValue<string>(out var text))
            return null;
        if (!TryControlType(text, out var controlType))
            throw new ArgumentException($"Unknown controlType: {text}");
        return controlType;
    }

    /// <summary>
    /// Released query priority: AutomationId first, then XPath, then name and/or
    /// control type. Each stage returns the first match in document order and the
    /// walk refuses a foreign or unreadable descendant instead of skipping it,
    /// while another live top-level window of the bound process stays outside this
    /// root's search. All stages of one read share <paramref name="walk"/>, so the
    /// cascade cannot multiply the provider work of a single observation.
    /// </summary>
    private static AutomationElement? CascadeMatch(
        AutomationElement root, JsonObject selector, string? xpath, int pid, NativeRootBoundary boundary,
        DiscoveryWalk walk)
    {
        var automationId = AutomationIdOf(selector);
        var name = NameOf(selector);
        var ordinary = name is not null || selector.ContainsKey("controlType");
        AutomationElement? fallback = null;
        System.Runtime.ExceptionServices.ExceptionDispatchInfo? fallbackError = null;
        ControlType? type = null;
        bool typeRead = false;
        void Remember(AutomationElement current)
        {
            if (fallback is not null || fallbackError is not null) return;
            try
            {
                if (!typeRead) { type = ControlTypeOf(selector); typeRead = true; }
                if (MatchesBoundSelector(current, null, name, type)) fallback = current;
            }
            catch (Exception error) when (error is not OutOfMemoryException)
            {
                // A lower-priority property failure matters only if neither ID nor XPath won.
                fallbackError = System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(error);
            }
        }
        if (automationId is not null)
        {
            var match = FirstBoundMatch(root, automationId, null, null, pid, boundary, walk, ordinary ? Remember : null);
            if (match is not null) return match;
        }
        if (xpath is not null)
        {
            var matches = ScopedDiscoveryXPath.Select(root, pid, xpath, node => !boundary.IsContentOfRoot(node), firstOnly: true);
            if (matches.Count != 0) return matches[0];
        }
        if (!ordinary) return null;
        if (automationId is null) return FirstBoundMatch(root, null, name, ControlTypeOf(selector), pid, boundary, walk);
        fallbackError?.Throw();
        if (!typeRead) _ = ControlTypeOf(selector);
        if (fallback is not null && !ScopedDiscoveryXPath.WithinRoot(fallback, root, pid, node => !boundary.IsContentOfRoot(node)))
            throw new NativeWindowReadException(WindowReadStage.TreeChildOwner);
        return fallback;
    }

    /// <summary>
    /// Direct children of a verified node, each checked against the bound process
    /// before any property is read or projected. A child that is another live
    /// top-level window of the bound process is not this node's content.
    /// </summary>
    private static List<AutomationElement> BoundChildren(
        AutomationElement parent, int maximum, int pid, NativeRootBoundary boundary, DiscoveryWalk walk)
    {
        var children = parent.FindAllChildren();
        var result = new List<AutomationElement>(Math.Min(children.Length, Math.Max(0, maximum)));
        for (var index = 0; index < children.Length && result.Count < maximum; index++)
        {
            if (!children[index].Properties.ProcessId.TryGetValue(out var observedPid) || observedPid != pid)
                throw new InvalidOperationException("An element outside the bound process was observed.");
            if (!boundary.IsContentOfRoot(children[index]))
            {
                if (!walk.TryExclude())
                    throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
                continue;
            }

            if (!walk.TryAdmit())
                throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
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
        JsonObject arguments, bool snapshot)
    {
        // The released grid-selection route never reads the page limit, so only the
        // route that applies it parses it below.
        var gridQuery = IsGridSelectionQuery(arguments);
        if (!TryReadElementArguments(arguments, out var selector, out var rootId, out var xpath,
                out var fields, out var maxResults))
            return ToolOutcome.Refused(RefusedUnreadable);
        if (fields is null)
            return ToolOutcome.Refused(RefusedUnreadable);
        var invalid = LegacyQueryProjection.InvalidFields(arguments);
        if (invalid is not null)
            return ToolOutcome.Success(invalid, null, null) with { Window = scope };

        if (!gridQuery)
        {
            // Released SnapshotCommands.UiQuery converts the supplied page limit to
            // Int32 and then clamps it; a value outside that range is a bridge error.
            try
            {
                maxResults = SnapshotCommands.QueryPageSize(arguments["max_results"]);
            }
            catch (FormatException ex)
            {
                return ToolOutcome.Failed($"FlaUI bridge error: Internal error: {ex.Message}");
            }
        }

        var rootFailure = ResolveSearchRoot(scope, rootId, pid, windows, out var searchRoot, out var rootError);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
            return ToolOutcome.Failed(rootError);

        // Content of another enumerated top-level HWND is that window's own root.
        var boundary = new NativeRootBoundary(windows, scope.Root);
        var walk = DiscoveryWalk.For(windows.Count);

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
                if (!walk.TryAdmit())
                    throw new InvalidOperationException("The bounded search did not cover the complete selected window.");
                var children = BoundChildren(searchRoot, maxResults, pid, boundary, walk);
                elements = new[] { searchRoot }.Concat(children).ToArray();
                matchCount = elements.Count;
            }
            else
            {
                AutomationElement? match;
                if (gridQuery)
                {
                    var type = selector["controlType"]!.GetValue<string>();
                    if (!Enum.TryParse<ControlType>(type, true, out var gridType))
                        return ToolOutcome.Failed($"FlaUI bridge error: Internal error: Unknown DataGrid controlType: {type}");
                    match = FirstBoundMatch(searchRoot, AutomationIdOf(selector), NameOf(selector), gridType, pid, boundary, walk);
                }
                else match = CascadeMatch(searchRoot, selector, xpath, pid, boundary, walk);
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
        {
            // Released grid_selected_rows resolves through ResolveGrid, whose miss is
            // a "DataGrid target not found." error rather than the query miss text.
            return ToolOutcome.Failed(gridQuery
                ? GridTargetNotFound
                : "Element not found for the query selector.");
        }

        if (gridQuery)
            return QuerySelectedRows(automation, elements[0], selector, fields, pid, boundary, windows.Count)
                with
            { Window = scope };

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
            raw = SnapshotCommands.BuildQueryResult(requestedFields, maxResults, elements, automation, windowMap, pid, snapshot);
        }
        catch (ArgumentException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }

        return ToolOutcome.Success(LegacyQueryProjection.Project(raw, arguments), null, null) with { Window = scope };
    }

    private const string GridTargetNotFound = "FlaUI bridge error: Internal error: DataGrid target not found.";

    /// <summary>
    /// Released <c>ui_query</c> DataGrid selection route: <c>fields == ["selection"]</c>
    /// with no XPath and a grid control type takes the special
    /// <c>grid_selected_rows</c> producer instead of the generic element page, and the
    /// page limit is never read on that route.
    /// </summary>
    private static bool IsGridSelectionQuery(JsonObject arguments)
    {
        if (arguments["xpath"] is not null)
            return false;
        if (arguments["fields"] is not JsonArray requested ||
            requested.Count != 1 ||
            requested[0] is not JsonValue field ||
            !field.TryGetValue<string>(out var name) ||
            !string.Equals(name, "selection", StringComparison.Ordinal))
            return false;
        if (arguments["control_type"] is not JsonValue selectorValue ||
            !selectorValue.TryGetValue<string>(out var controlType))
            return false;
        return controlType.Trim().ToLowerInvariant() is "datagrid" or "data_grid" or "grid";
    }



    /// <summary>
    /// Projects the selected rows of one already revalidated element in the released
    /// <c>query_ui_fields</c> selection shape. The element is never re-resolved, no other
    /// window of the bound process participates, and every row, header and cell the read
    /// touches is checked against the bound process and the selected root first.
    /// </summary>
    private static ToolOutcome QuerySelectedRows(
        UIA3Automation automation, AutomationElement element, JsonObject selector, JsonArray fields,
        int pid, NativeRootBoundary boundary, int rootCount)
    {
        // The released ResolveGrid always adds a control type, so a selector that
        // matched another control never reaches the row producer.
        var requested = selector["controlType"] is JsonValue controlValue &&
                        controlValue.TryGetValue<string>(out var text)
            ? text
            : "DataGrid";

        JsonObject grid;
        try
        {
            if (!Enum.TryParse<ControlType>(requested, true, out var expected) ||
                element.ControlType != expected)
                return ToolOutcome.Failed(GridTargetNotFound);

            grid = GridCommands.SelectedRowsOf(element, automation,
                new GridCommands.GridReadScope(pid, boundary, rootCount));
        }
        catch (NativeWindowReadException error)
        {
            return ToolOutcome.Refused(NativeWindowReadDiagnostic.Code(WindowReadStage.Observe, error));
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

        if (grid["unsupported"]?.GetValue<bool>() == true ||
            grid["status"]?.GetValue<string>() is "BLOCKED" or "UNSUPPORTED")
        {
            var blocked = grid.DeepClone().AsObject();
            blocked["status"] = "BLOCKED";
            blocked["elements"] = new JsonArray();
            return ToolOutcome.Success(blocked, null, null);
        }

        var rows = new JsonArray();
        if (grid["selected_rows"] is JsonArray selected)
        {
            foreach (var row in selected)
            {
                if (row is JsonObject record)
                    rows.Add(StripUnboundedEvidence(record));
            }
        }

        var subject = QuerySubject(selector);
        var count = rows.Count;
        var elementBody = new JsonObject
        {
            ["element_id"] = subject,
            ["selection"] = new JsonObject
            {
                ["source"] = "grid_selected_rows",
                ["selected_count"] = count,
                ["selected_rows"] = rows,
            },
        };
        return ToolOutcome.Success(new JsonObject
        {
            ["status"] = grid["status"]?.GetValue<string>() ?? "PASS",
            ["fields"] = new JsonArray("selection"),
            ["elements"] = new JsonArray(elementBody),
            ["element_count"] = 1,
            ["returned_count"] = 1,
            ["omitted_count"] = 0,
            ["evidence_refs"] = new JsonArray(new JsonObject
            {
                ["kind"] = "ui_query",
                ["ref"] = "ui_query:" + subject,
                ["summary"] = $"returned=1 omitted=0 fields={string.Join(',', fields.Select(item => item))} " +
                              $"selected_rows={count}",
            }),
        }, null, null);
    }

    /// <summary>Released <c>selector_ref</c>: the first non-empty selector value, else the root.</summary>
    private static string QuerySubject(JsonObject selector)
    {
        foreach (var key in new[] { "automationId", "name", "controlType" })
        {
            if (selector[key] is JsonValue value && value.TryGetValue<string>(out var text) &&
                !string.IsNullOrEmpty(text))
                return text;
        }

        return "root";
    }

    /// <summary>Released <c>_strip_unbounded_evidence</c>: keep the row, drop whole-tree keys.</summary>
    private static JsonObject StripUnboundedEvidence(JsonObject row)
    {
        var copy = new JsonObject();
        foreach (var property in row)
        {
            if (property.Key is "full_tree" or "raw_tree" or "ui_tree" or "window_tree")
                continue;
            copy[property.Key] = property.Value?.DeepClone();
        }

        return copy;
    }

    /// <summary>
    /// Released <c>ui_focus(action="assert")</c> on the scoped route. The selector is
    /// resolved inside the selected owned root, one fresh OS focus read is taken, and the
    /// answer is the released PASS/FAIL envelope. Nothing moves focus, and a focused
    /// element outside the bound root never reaches <c>actual</c>: the released
    /// <c>actual: null</c> stands instead, so another window's control identity has no
    /// path to the caller.
    /// </summary>
    private static ToolOutcome ObserveFocus(
        UIA3Automation automation, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        // The host decides the action and the empty selector first, but the bridge enforces
        // both again: an action outside the one released read, or a call with no criterion,
        // never reaches a selector resolution here.
        var selector = NativeUiFocusObservation.Selector(arguments);
        if (!NativeUiFocusObservation.FitsFocusArguments(arguments) || selector.Count == 0)
            return ToolOutcome.Refused(RefusedUnreadable);

        var rootFailure = ResolveSearchRoot(scope, RootIdOf(selector), pid, windows, out var searchRoot, out var rootError, releasedFocusError: true);
        if (rootFailure is not null)
            return ToolOutcome.Refused(rootFailure);
        if (rootError is not null)
        {
            // A root the scoped resolver could not find is a selector miss, not a transfer
            // error: the released contract answers with the selector-blocked envelope.
            return ToolOutcome.Success(new JsonObject
            {
                ["status"] = "FAIL",
                ["reason"] = rootError,
            }, null, null) with
            { Window = scope };
        }

        var boundary = new NativeRootBoundary(windows, scope.Root);
        var walk = DiscoveryWalk.For(windows.Count);

        AutomationElement expected;
        try
        {
            var bridgeSelector = BridgeSelector(selector);
            var xpath = Text(selector, "xpath");
            expected = xpath is not null && bridgeSelector.Count == 0
                ? FirstBoundXPath(searchRoot, xpath, pid, boundary)
                : CascadeMatch(searchRoot, bridgeSelector, xpath, pid, boundary, walk)
                  ?? throw new InvalidOperationException(
                      $"Element not found. Search: {ElementCommands.DescribeSearch(bridgeSelector)}");
        }
        catch (ArgumentException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (InvalidOperationException ex) when (NativeUiFocusObservation.IsSelectorMiss(ex.Message))
        {
            return ToolOutcome.Success(new JsonObject
            {
                ["status"] = "FAIL",
                ["reason"] = $"FlaUI bridge error: Internal error: {ex.Message}",
            }, null, null) with
            { Window = scope };
        }
        catch (InvalidOperationException ex)
        {
            return ToolOutcome.Failed(ex.Message);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        JsonObject expectedInfo;
        JsonObject? admitted;
        bool matched;
        try
        {
            expectedInfo = ElementCommands.BuildElementInfo(expected, includePatterns: false);
            var focused = ReadFocused(automation);
            var decision = ClassifyFocus(focused, scope, boundary, pid, false, true, ReadRuntimeIdOrNull(expected), out admitted, out matched);
            if (decision == NativeUiFocusObservation.FocusScope.Undecidable)
                return ToolOutcome.Refused(RefusedUnreadable);
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        return ToolOutcome.Success(NativeUiFocusObservation.AssertResult(expectedInfo, admitted, matched), null, null)
            with
        { Window = scope };
    }

    /// <summary>
    /// Released <c>ui_get_focused_element</c> on the scoped route. One fresh OS focus read
    /// per call. Before an explicit window switch the release reads process-wide focus;
    /// after a switch this route stays within the selected owned window.
    /// </summary>
    private static ToolOutcome ObserveFocusedElement(
        UIA3Automation automation, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments, bool implicitWindow)
    {
        if (arguments.Count != 0)
            return ToolOutcome.Refused(RefusedUnreadable);

        var boundary = new NativeRootBoundary(windows, scope.Root);
        JsonObject data;
        try
        {
            var focused = ReadFocused(automation);
            var decision = ClassifyFocus(focused, scope, boundary, pid, implicitWindow, false, null, out var admitted, out _);
            if (decision == NativeUiFocusObservation.FocusScope.Undecidable)
                return ToolOutcome.Refused(RefusedUnreadable);
            data = admitted is null
                ? NativeUiFocusObservation.EmptyFocusedElement()
                : NativeUiFocusObservation.FocusedElement(admitted, FocusedValueOf(focused));
        }
        catch (Exception)
        {
            return ToolOutcome.Refused(RefusedUnreadable);
        }

        return ToolOutcome.Success(data, null, null) with { Window = scope };
    }

    /// <summary>
    /// The released focused-element read. A provider that cannot answer is an empty
    /// observation, not a refusal: the release treats an unavailable focused element as
    /// absence, and no identity is inferred from it.
    /// </summary>
    private static AutomationElement? ReadFocused(UIA3Automation automation)
    {
        try { return automation.FocusedElement(); }
        catch (Exception) { return null; }
    }

    /// <summary>
    /// Resolve a global focus observation back to an attested window before returning
    /// element details. Unreadable ancestry is not the same as absent focus.
    /// </summary>
    private static NativeUiFocusObservation.FocusScope ClassifyFocus(
        AutomationElement? focused, WindowScope selected, NativeRootBoundary boundary, int pid,
        bool allowOtherOwnedWindows, bool comparing, int[]? expected, out JsonObject? info, out bool matched)
    {
        info = null;
        matched = false;
        if (focused is null) return NativeUiFocusObservation.FocusScope.Absent;
        bool? containsExpected = false;
        var current = focused;
        for (var depth = 0; current is not null && depth < NativeUiFocusObservation.MaximumAncestorDepth; depth++)
        {
            if (!current.Properties.ProcessId.TryGetValue(out var owner))
                return NativeUiFocusObservation.FocusScope.Undecidable;
            if (owner != pid) return NativeUiFocusObservation.FocusScope.Absent;
            var ownership = boundary.Classify(current);
            if (ownership == RootOwnership.Unknown) return NativeUiFocusObservation.FocusScope.Undecidable;
            if (ownership == RootOwnership.SeparateRoot && !allowOtherOwnedWindows)
                return NativeUiFocusObservation.FocusScope.Absent;
            if (comparing && containsExpected != true)
                containsExpected = NativeUiFocusObservation.AccumulateIdentity(containsExpected, ReadRuntimeIdOrNull(current), expected);
            // A node not itself in the window list is not proof of ancestry: ascend until an
            // actual admitted root is reached. Never read or publish a foreign control's data.
            if (current.Equals(selected.Root) || ownership == RootOwnership.SeparateRoot)
            {
                if (comparing && containsExpected is null) return NativeUiFocusObservation.FocusScope.Undecidable;
                info = ElementCommands.BuildElementInfo(focused, includePatterns: false);
                matched = containsExpected == true;
                return NativeUiFocusObservation.FocusScope.Admitted;
            }
            current = current.Parent;
        }
        return NativeUiFocusObservation.FocusScope.Undecidable;
    }

    private static int[]? ReadRuntimeIdOrNull(AutomationElement element)
    {
        try
        {
            return element.Properties.RuntimeId.TryGetValue(out var runtimeId) && runtimeId is { Length: >= 1 and <= MaximumRuntimeIdLength }
                ? runtimeId
                : null;
        }
        catch (Exception)
        {
            return null;
        }
    }

    private static string FocusedValueOf(AutomationElement? focused) =>
        focused is null ? string.Empty : FocusCommands.FocusedValue(focused);

    private static string? RootIdOf(JsonObject arguments) => Text(arguments, "root_id");

    /// <summary>The released bridge selector: snake_case criteria mapped to the bridge's own keys.</summary>
    private static JsonObject BridgeSelector(JsonObject arguments)
    {
        var selector = new JsonObject();
        if (Text(arguments, "automation_id") is { } automationId)
            selector["automationId"] = automationId;
        if (Text(arguments, "name") is { } name)
            selector["name"] = name;
        if (Text(arguments, "control_type") is { } controlType)
            selector["controlType"] = controlType;
        return selector;
    }

    private static AutomationElement FirstBoundXPath(
        AutomationElement root, string xpath, int pid, NativeRootBoundary boundary)
    {
        var matches = ScopedDiscoveryXPath.Select(root, pid, xpath, node => !boundary.IsContentOfRoot(node), firstOnly: true);
        return matches.Count != 0
            ? matches[0]
            : throw new InvalidOperationException(
                $"Element not found. Search: {ElementCommands.DescribeSearch(new JsonObject { ["xpath"] = xpath })}");
    }

    private static bool MatchesSelectedRootIdentity(AutomationElement root, string rootId) =>
        StringComparer.Ordinal.Equals(SafeText(() => root.Properties.AutomationId.ValueOrDefault), rootId) ||
        StringComparer.Ordinal.Equals(SafeText(() => root.Name), rootId);

    private static string? ResolveSearchRoot(
        WindowScope scope, string? rootId, int pid, List<AutomationElement> windows, out AutomationElement root,
        out string? error, bool releasedFocusError = false)
    {
        root = scope.Root;
        error = null;
        if (rootId is null)
            return null;
        if (MatchesSelectedRootIdentity(scope.Root, rootId))
        {
            return null;
        }

        GuardedSelectorResolution resolution;
        try
        {
            // A root_id may only name a control of the selected window's own
            // subtree, never one that belongs to another enumerated top-level HWND.
            var boundary = new NativeRootBoundary(windows, scope.Root);
            resolution = ElementCommands.ResolveUniqueBoundElement(scope.Root,
                new JsonObject { ["automationId"] = rootId }, pid, MaximumNodes,
                excluded: node => !boundary.IsContentOfRoot(node),
                maximumExcludedRoots: windows.Count);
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
                error = releasedFocusError ? $"FlaUI bridge error: Internal error: {ElementCommands.MissingRootMessage(rootId)}"
                    : $"Root element not found: '{rootId}'.";
                return null;
            case GuardedSelectorOutcome.Ambiguous:
                error = $"Ambiguous root '{rootId}': more than one element matches in the selected window.";
                return null;
            default:
                return RefusedUnreadable;
        }
    }

    internal static AutomationElement? UniqueActionIdDescendant(AutomationElement scope, string id, int pid,
        NativeRootBoundary boundary, int windowCount) =>
        FirstBoundMatch(scope, id, null, null, pid, boundary, DiscoveryWalk.For(windowCount), requireUnique: true, requireReadable: true);

    // The private legacy named action resolves its own selector on both sides of the commit boundary.
    internal static AutomationElement? ResolveNamedInvoke(UIA3Automation automation, AutomationElement root, int pid,
        IntPtr hwnd, JsonObject args)
    {
        if (!TryReadElementArguments(args, out var selector, out var rootId, out _, out _, out _) ||
            NameOf(selector) is not { } name) return null;
        var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
        var handles = windows.Select(ElementCommands.SafeHandle).ToArray();
        if (handles.Contains(IntPtr.Zero) || !handles.Contains(hwnd)) return null;
        var boundary = new NativeRootBoundary(windows, root);
        var searchRoot = root;
        if (rootId is not null)
        {
            var descendant = FirstBoundMatch(root, rootId, null, null, pid, boundary, DiscoveryWalk.For(windows.Count), requireUnique: true, requireReadable: true);
            if ((root.Properties.AutomationId.TryGetValue(out var rootAutomationId) && rootAutomationId == rootId) ||
                (root.Properties.Name.TryGetValue(out var rootName) && rootName == rootId))
            {
                if (descendant is not null) throw new System.Reflection.AmbiguousMatchException("The search root is ambiguous.");
            }
            else if (descendant is not null) searchRoot = descendant;
            else return null;
        }
        var element = FirstBoundMatch(searchRoot, AutomationIdOf(selector), name, ControlTypeOf(selector), pid, boundary,
            DiscoveryWalk.For(windows.Count), requireUnique: true, requireReadable: true);
        return element is not null && ElementCommands.TryResolveOwningTopLevelHwnd(element, handles, out var owner) && owner == hwnd ? element : null;
    }

    internal static GuardedSelectorResolution ResolveOwnedInvokeId(
        AutomationElement root, int pid, List<AutomationElement> windows, string automationId)
    {
        if (!ElementCommands.IsValidGuardedSelectorText(automationId))
            return new GuardedSelectorResolution(GuardedSelectorOutcome.Unobservable, null, 0, "Invalid action selector.");
        try
        {
            var boundary = new NativeRootBoundary(windows, root);
            var match = UniqueActionIdDescendant(root, automationId, pid, boundary, windows.Count);
            if (MatchesActionSelector(root, automationId, null, null))
            {
                if (match is not null) return Ambiguous();
                match = root;
            }
            return match is null
                ? new GuardedSelectorResolution(GuardedSelectorOutcome.Missing, null, 0, null)
                : new GuardedSelectorResolution(GuardedSelectorOutcome.Unique, match, 1, null);
        }
        catch (System.Reflection.AmbiguousMatchException) { return Ambiguous(); }
        catch (Exception error) when (error is not OutOfMemoryException)
        {
            return new GuardedSelectorResolution(GuardedSelectorOutcome.Unobservable, null, 0, "The complete selector could not be read.");
        }

        static GuardedSelectorResolution Ambiguous() => new(GuardedSelectorOutcome.Ambiguous, null, 2, null);
    }

    private static bool TryBuildTarget(
        int pid, string identity, WindowScope scope, List<AutomationElement> windows, AutomationElement element,
        (string Id, int[] RuntimeId)? exact, out JsonObject target)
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

            var elementRuntimeId = NativeUiInvokeCommand.ReadRuntimeId(element);
            if (exact is { } resolved)
            {
                if (resolved.Id != automationId || !resolved.RuntimeId.AsSpan().SequenceEqual(elementRuntimeId)) return false;
            }
            else
            {
                var proof = ResolveOwnedInvokeId(scope.Root, pid, windows, automationId);
                if (proof.Outcome != GuardedSelectorOutcome.Unique ||
                    !NativeUiInvokeCommand.ReadRuntimeId(proof.Element!).AsSpan().SequenceEqual(elementRuntimeId))
                    return false;
            }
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

    /// <summary>
    /// Resolve the root a read is answered under. An explicit selection must be a live
    /// owned top-level window. An implicit read keeps the released launch-window rule,
    /// except for the two read-only focus observations: the release answers those against
    /// its primary window, so they use the same released score over the same owned list,
    /// and the host independently re-proves the resulting handle before accepting it.
    /// A miss never re-selects, so a focused element outside the chosen root stays absence
    /// rather than quietly moving the answer to another window.
    /// </summary>
    private static string? TryResolveScope(
        JsonObject? selectedWindow,
        AutomationElement main,
        List<AutomationElement> windows,
        int pid,
        bool implicitFocusRead,
        out WindowScope scope)
    {
        scope = default;
        if (selectedWindow is null && !implicitFocusRead)
        {
            var mainHandle = ElementCommands.SafeHandle(main);
            scope = new WindowScope(main, mainHandle.ToInt64(),
                mainHandle.ToInt64().ToString(CultureInfo.InvariantCulture),
                NativeUiInvokeCommand.ReadRuntimeId(main));
            return null;
        }

        if (selectedWindow is null)
        {
            var primary = ElementCommands.SelectPrimaryWindow(windows);
            if (primary is null) return RefusedUnreadable;
            var primaryHandle = ElementCommands.SafeHandle(primary);
            if (primaryHandle == IntPtr.Zero || !NativeUiInvokeCommand.IsRootBound(primary, pid, primaryHandle))
                return RefusedTargetChanged;
            scope = new WindowScope(primary, primaryHandle.ToInt64(), primaryHandle.ToInt64().ToString(CultureInfo.InvariantCulture),
                NativeUiInvokeCommand.ReadRuntimeId(primary));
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
        WindowScope resulting,
        IReadOnlyList<(long Hwnd, int[] RuntimeId)> provenance)
    {
        if (!NativeUiInvokeCommand.IsTargetCurrent(process, identity, mainHandle))
            return RefusedTargetChanged;
        var live = ElementCommands.GetProcessTopLevelWindows(automation, pid);
        if (!TopologyMatches(live, provenance)) return RefusedTargetChanged;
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
    private static bool TopologyMatches(
        IReadOnlyList<AutomationElement> live, IReadOnlyList<(long Hwnd, int[] RuntimeId)> provenance)
    {
        try
        {
            if (live.Count != provenance.Count)
                return false;
            var expected = new Dictionary<long, int[]>(provenance.Count);
            foreach (var (hwnd, runtime) in provenance)
                if (hwnd == 0 || !expected.TryAdd(hwnd, runtime)) return false;
            foreach (var window in live)
            {
                var hwnd = ElementCommands.SafeHandle(window).ToInt64();
                if (!expected.Remove(hwnd, out var runtime) ||
                    !NativeUiInvokeCommand.ReadRuntimeId(window).AsSpan().SequenceEqual(runtime)) return false;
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
        string? Refusal)
    {
        internal JsonObject? NamedObservation { get; init; }
        internal JsonObject? GestureCache { get; init; }

        internal static ToolOutcome Success(JsonObject data, JsonObject? target, WindowScope? window) =>
            new(data, target, null, window, null);

        internal static ToolOutcome Failed(string error) => new(null, null, error, null, null);

        internal static ToolOutcome Refused(string code) => new(null, null, null, null, code);
    }
}
