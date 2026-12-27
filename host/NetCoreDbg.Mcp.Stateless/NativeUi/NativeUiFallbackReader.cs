using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;
using NativeUiFocusObservation = FlaUIBridge.Commands.NativeUiFocusObservation;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// The containment decisions of the bridge-less reader, kept free of UIA and Win32
/// calls so the boundary can be checked without a desktop: which observed window of
/// the bound process is still content of the selected root, and which is another live
/// window that merely sits below it in the UIA tree.
/// </summary>
internal static class NativeUiFallbackContainment
{
    /// <summary>
    /// True when one element's native window belongs to the selected root's own window.
    ///
    /// Three facts admit an element, and each covers a case the others miss:
    /// <list type="bullet">
    /// <item>the element's handle is the root handle — the root row itself;</item>
    /// <item>its top-level ancestor (<c>GA_ROOT</c>) is the root — an ordinary control,
    /// which WinForms gives its own HWND, sits inside the window that contains it;</item>
    /// <item>the root appears in its owner chain (<c>GW_OWNER</c>) — the modal dialog a
    /// window owns, which UIA can present as a child row of its owner and which the
    /// reference trace reads as real content of the selected fallback root.</item>
    /// </list>
    ///
    /// An element with no native window is content: it is a provider node inside the
    /// root and has no window of its own to be foreign with.
    ///
    /// A resolved top-level window that is neither inside the root nor owned by it is
    /// another live window of the same process. Reading it would report a control the
    /// selected root does not contain, and revalidating the root would not notice.
    /// </summary>
    internal static bool IsContent(long handle, long topLevelAncestor, long rootHandle,
        IReadOnlyList<long> ownerChain)
    {
        if (handle == 0 || handle == rootHandle)
            return true;
        if (topLevelAncestor == rootHandle)
            return true;
        foreach (var owner in ownerChain)
        {
            if (owner == rootHandle)
                return true;
        }

        return false;
    }
}

/// <summary>
/// The read-only Windows UI Automation reader behind the bridge-less discovery
/// fallback. It observes exactly one bound live process and never issues an action:
/// there is no Invoke/SetValue/SetFocus/WindowPattern call anywhere on this path,
/// and no element target is ever emitted, so a fallback find can never authorize
/// invoke. Identity is revalidated after every read: same birth identity, same
/// retained root handle, same runtime identity.
/// </summary>
internal static partial class NativeUiFallbackReader
{
    internal enum SearchMode { Visible, VisibleRichTitle, RealizedFocus }
    private const int UiaProcessId = 30002;
    private const int UiaControlType = 30003;
    private const int UiaName = 30005;
    private const int UiaIsEnabled = 30010;
    private const int UiaAutomationId = 30011;
    private const int UiaClassName = 30012;
    private const int UiaHasKeyboardFocus = 30008;
    private const int UiaNativeWindowHandle = 30020;
    private const int UiaIsOffscreen = 30022;

    private const int MaximumOwnerHops = 16;
    private const uint GetAncestorRoot = 2;
    private const uint GetWindowOwner = 4;

    internal static bool IsSupported => OperatingSystem.IsWindows();

    /// <summary>
    /// Runs one envelope against the bound process and returns the release-shaped
    /// helper response. A refusal is a payload, never an exception the pipe must
    /// interpret.
    /// </summary>
    internal static JsonObject ObserveInitialWindow(JsonObject request, NativeUiFallbackLaunch launch)
    {
        if (request.Count != 4 || (string?)request["operation"] != "bind_window_state_primary" ||
            (int?)request["processId"] != launch.ProcessId || (string?)request["processIdentity"] != launch.ProcessIdentity ||
            (long?)request["hwnd"] != launch.RootHwnd) return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        using var process = Process.GetProcessById(launch.ProcessId);
        _ = process.SafeHandle;
        var hwnd = new IntPtr(launch.RootHwnd);
        var automation = new CUIAutomation8Class();
        if (process.HasExited || !BirthIdentityHolds(process, launch.ProcessIdentity) || NativeApplicationWindow.Resolve(process) != hwnd ||
            automation.ElementFromHandle(hwnd) is not { } root || !HoldsBoundProcess(root, launch.ProcessId, hwnd) || ReadRuntimeId(root) is not { } rid)
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetChanged);
        var window = NativeUiFallbackDiscovery.WindowIdentity(launch.RootHwnd, rid);
        return Revalidate(automation, process, launch, window) ? new JsonObject { ["kind"] = "window_state_primary", ["window"] = window } :
            NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetChanged);
    }

    internal static JsonObject Observe(NativeUiFallbackEnvelope envelope, NativeUiFallbackLaunch launch)
    {
        Process? process = null;
        try
        {
            try
            {
                process = Process.GetProcessById(launch.ProcessId);
                _ = process.SafeHandle;
            }
            catch (Exception exception) when (exception is ArgumentException or InvalidOperationException)
            {
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetUnavailable);
            }

            if (process.HasExited || !BirthIdentityHolds(process, launch.ProcessIdentity))
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetUnavailable);

            var automation = new CUIAutomation8Class();
            var rootHwnd = new IntPtr(launch.RootHwnd);
            var top = automation.ElementFromHandle(rootHwnd);
            if (top is null || !HoldsBoundProcess(top, launch.ProcessId, rootHwnd))
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetUnavailable);

            var rootRuntimeId = ReadRuntimeId(top);
            if (rootRuntimeId is not { Length: > 0 })
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
            var window = NativeUiFallbackDiscovery.WindowIdentity(launch.RootHwnd, rootRuntimeId);
            if (!NativeUiFallbackDiscovery.SelectedWindowHolds(envelope.SelectedWindow, launch.RootHwnd, rootRuntimeId))
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetChanged);

            JsonObject response;
            try
            {
                response = envelope.Tool switch
                {
                    NativeUiFallbackDiscovery.ToolTree => ObserveTree(automation, top, launch, envelope, window),
                    NativeUiFallbackDiscovery.ToolFind => FindWithinDeadline(automation, process, launch, top, envelope, window),
                    NativeUiReadContract.SmokeDrag => ObserveSmokeDragCache(automation, top, rootHwnd, envelope, window),
                    NativeUiFallbackDiscovery.ToolQuery => ObserveQuery(envelope, window),
                    FlaUIBridge.Commands.NativeTextObservation.Extract or FlaUIBridge.Commands.NativeTextObservation.State =>
                        ObserveTextField(automation, top, rootHwnd, envelope, window),
                    NativeUiFallbackDiscovery.ToolSwitch => RefuseSwitch(envelope, window),
                    NativeUiPropertyContract.ToolProperty => ObserveProperty(automation, top, launch, envelope, window),
                    NativeUiPropertyContract.ToolText => ObserveText(automation, top, launch, envelope, window),
                    NativeUiSelectionContract.ToolSelectedItem => ObserveSelectedItem(automation, top, launch, envelope, window),
                    NativeUiFallbackDiscovery.ToolFocus => RefuseFocus(envelope, window),
                    NativeUiFallbackDiscovery.ToolFocusedElement => ObserveFocusedElement(automation, launch, envelope, window),
                    _ => NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable),
                };
            }
            catch (COMException)
            {
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
            }
            catch (InvalidOperationException)
            {
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
            }

            if (NativeUiDiscoveryContract.Text(response, "status") == "refused")
                return response;

            // The published observation must still describe the same live root.
            return Revalidate(automation, process, launch, window)
                ? response
                : NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetChanged);
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        }
        finally
        {
            process?.Dispose();
        }
    }

    /// <summary>
    /// Released pywinauto <c>ui_get_window_tree</c>: one top-window tree in the
    /// ElementInfo shape, with no windows/count/primary wrapper.
    /// </summary>
    private static JsonObject ObserveTree(CUIAutomation8Class automation, IUIAutomationElement top,
        NativeUiFallbackLaunch launch, NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiFallbackDiscovery.TryReadTreeLimits(envelope.Arguments, out var maxDepth, out var maxChildren))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        var context = new ReadContext(automation, envelope.ProcessId, new IntPtr(launch.RootHwnd));
        var cache = new JsonObject();
        var tree = BuildTree(context, top, maxDepth, maxChildren, cache);
        if (tree is null) return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedLimitExceeded);
        var result = NativeUiFallbackDiscovery.Respond(window, tree, null);
        result[FlaUIBridge.Commands.NativeGestureObservation.Key] = cache;
        return result;
    }

    private static JsonObject FindWithinDeadline(CUIAutomation8Class automation, Process process,
        NativeUiFallbackLaunch launch, IUIAutomationElement top, NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        var start = Stopwatch.GetTimestamp();
        while (true)
        {
            if (!Revalidate(automation, process, launch, window))
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetChanged);
            var result = ObserveFind(automation, top, new IntPtr(launch.RootHwnd), envelope, window);
            if (NativeUiDiscoveryContract.Text(result, "errorType") != "element_not_found") return result;
            var remaining = TimeSpan.FromSeconds(5) - Stopwatch.GetElapsedTime(start);
            if (remaining <= TimeSpan.Zero) return result;
            Thread.Sleep(remaining.TotalMilliseconds > 100 ? TimeSpan.FromMilliseconds(100) : remaining);
        }
    }

    /// <summary>
    /// Released pywinauto <c>ui_find_element</c>: resolve root_id first, then a
    /// combined-criteria descendant search; the root alone returns the root.
    /// A nonempty XPath is refused with the released FlaUI-requirement text.
    /// </summary>
    private static JsonObject ObserveFind(CUIAutomation8Class automation, IUIAutomationElement top, IntPtr rootHwnd,
        NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiFallbackDiscovery.TryReadElementArguments(envelope.Arguments, out var selector, out var rootId,
                out var xpath, out _, out _))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        // Released order: XPath is rejected by the backend before any lookup, and a
        // criterion-free call is a ValueError unless a root_id scopes it.
        if (xpath is not null)
            return NativeUiFallbackDiscovery.Respond(window, null, NativeUiFallbackDiscovery.XPathUnavailableReason);
        if (selector.Count == 0 && rootId is null)
            return NativeUiFallbackDiscovery.Respond(window, null, NativeUiFallbackDiscovery.EmptyCriteriaReason);

        var automationId = NativeUiDiscoveryContract.Text(selector, "automationId");
        var name = NativeUiDiscoveryContract.Text(selector, "name");
        var controlType = NativeUiDiscoveryContract.Text(selector, "controlType");
        var criteria = NativeUiFallbackDiscovery.CriteriaText(automationId, name, controlType);

        var scope = top;
        if (rootId is not null)
        {
            // The released scoped lookup resolves the scope root by AutomationId and
            // returns it unchanged when no further criterion follows.
            var rootCriteria = NativeUiFallbackDiscovery.CriteriaText(rootId, null, null);
            var root = Search(automation, top, rootId, null, null, envelope.ProcessId, rootHwnd);
            switch (root.Outcome)
            {
                // A scope root that could not be decided must not be reported as absent:
                // the lookup below would then search nothing and publish a miss for it.
                case SearchOutcome.Unobservable:
                    return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
                // Two confirmed matches prove the scope is ambiguous; that is not absence.
                case SearchOutcome.Ambiguous:
                    return NativeUiFallbackDiscovery.Respond(window, null,
                        NativeUiFallbackDiscovery.AmbiguousReason(rootCriteria, root.Matches));
                case SearchOutcome.Unique:
                    break;
                default:
                    return NativeUiFallbackDiscovery.Missing(window, rootCriteria);
            }

            scope = root.Element!;
            if (selector.Count == 0)
                return ObservedFind(window, scope);
        }

        var found = Search(automation, scope, automationId, name, controlType, envelope.ProcessId, rootHwnd);
        return found.Outcome switch
        {
            SearchOutcome.Unique => ObservedFind(window, found.Element!),
            SearchOutcome.Ambiguous => NativeUiFallbackDiscovery.Respond(window, null,
                NativeUiFallbackDiscovery.AmbiguousReason(criteria, found.Matches)),
            // An in-scope element the provider could not read is not an absent element.
            SearchOutcome.Unobservable => NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable),
            _ => NativeUiFallbackDiscovery.Missing(window, criteria),
        };
    }

    private static JsonObject ObserveSmokeDragCache(CUIAutomation8Class automation, IUIAutomationElement root, IntPtr hwnd,
        NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        var args = envelope.Arguments;
        if (envelope.SelectedWindow is null || args.Count != 3 || NativeUiDiscoveryContract.Text(args, "kind") != "cached" ||
            !args.TryGetPropertyValue("automation_id", out var identifier) ||
            !NativeUiFallbackDiscovery.TryReadElementArguments(new JsonObject { ["automation_id"] = identifier?.DeepClone() },
                out var selector, out _, out _, out _, out _) || args["bounds"] is not JsonObject { Count: 4 } bounds ||
            !ReadEdge(bounds, "left", out var left) || !ReadEdge(bounds, "top", out var top) || !ReadEdge(bounds, "right", out var right) ||
            !ReadEdge(bounds, "bottom", out var bottom) || right <= left || bottom <= top)
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        var id = NativeUiDiscoveryContract.Text(selector, "automationId");
        var match = SearchWithin(new ReadContext(automation, envelope.ProcessId, hwnd), root, id, null, null, refine: BoundsMatch);
        if (match.Outcome is SearchOutcome.Ambiguous or SearchOutcome.Missing)
            return NativeUiFallbackDiscovery.Respond(window, null, "Cached element bounds do not establish one usable target in the original window.");
        if (match.Outcome != SearchOutcome.Unique || match.Element is not { } element || ReadRuntimeId(element) is not { } runtime ||
            !ReadFlag(element, UiaIsEnabled) || !ReadVisible(element) || BoundsMatch(element) != FallbackMatch.Confirmed ||
            ReadRuntimeId(element) is not { } confirmed || !runtime.AsSpan().SequenceEqual(confirmed))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        var pin = bounds.DeepClone().AsObject();
        pin["runtimeId"] = new JsonArray(runtime.Select(value => (JsonNode?)JsonValue.Create(value)).ToArray());
        return NativeUiFallbackDiscovery.Respond(window, new JsonObject { ["element"] = pin }, null);

        static bool ReadEdge(JsonObject bounds, string key, out int value)
        {
            value = 0;
            return bounds[key] is JsonValue node && node.TryGetValue(out value);
        }

        FallbackMatch BoundsMatch(IUIAutomationElement candidate)
        {
            try
            {
                var box = candidate.CurrentBoundingRectangle;
                return (box.left, box.top, box.right, box.bottom) == (left, top, right, bottom)
                    ? FallbackMatch.Confirmed : FallbackMatch.Rejected;
            }
            catch (COMException) { return FallbackMatch.Unconfirmed; }
        }
    }

    private static JsonObject ObservedFind(JsonObject window, IUIAutomationElement element)
    {
        var result = NativeUiFallbackDiscovery.Respond(window, BuildElementInfo(element), null);
        if (ReadRuntimeId(element) is { Length: > 0 } id)
            result["observedElement"] = new JsonArray(id.Select(i => (JsonNode)JsonValue.Create(i)!).ToArray());
        return result;
    }

    /// <summary>
    /// Released pywinauto <c>ui_query</c>: the backend reports focused field evidence
    /// as unsupported, and the public wrapper publishes BLOCKED with no elements.
    /// Invalid fields are rejected by the host before this point.
    /// </summary>
    private static JsonObject ObserveQuery(NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiFallbackDiscovery.TryReadElementArguments(envelope.Arguments, out var selector, out _,
                out var xpath, out var fields, out _))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        // A query always carries an explicit field list; the host rejects it otherwise.
        if (fields is null)
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        // Released order: an XPath selector never reaches the DataGrid branch, so it
        // always publishes the generic focused-evidence reason.
        if (xpath is not null)
            selector = new JsonObject();
        return NativeUiFallbackDiscovery.Respond(window,
            NativeUiFallbackDiscovery.QueryBlocked(selector, fields), null);
    }

    /// <summary>
    /// Released pywinauto <c>ui_focus(action="assert")</c>: the bridge-less backend cannot
    /// prove focus containment, so every admitted call is refused with the released
    /// UNSUPPORTED payload and no focus read is taken.
    /// </summary>
    private static JsonObject RefuseFocus(NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiFocusObservation.FitsFocusArguments(envelope.Arguments))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        return NativeUiFallbackDiscovery.Respond(window, NativeUiFocusObservation.UnsupportedAssert(), null);
    }

    /// <summary>
    /// Take one focus sample and trace it to a window of the bound process. A proven
    /// foreign focus is represented by the release's empty identity.
    /// </summary>
    private static JsonObject ObserveFocusedElement(CUIAutomation8Class automation, NativeUiFallbackLaunch launch,
        NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (envelope.Arguments.Count != 0)
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        IUIAutomationElement? focused;
        try { focused = automation.GetFocusedElement(); }
        catch (COMException) { focused = null; }

        // Containment is decided against the retained root handle, never against a handle
        // the caller echoed. A proven foreign element answers with the released empty
        // identity; an element whose own identity cannot be read refuses the observation
        // instead of claiming the root holds no focus.
        var context = new ReadContext(automation, envelope.ProcessId, new IntPtr(launch.RootHwnd));
        NativeUiFocusObservation.FocusScope decision;
        try
        {
            decision = focused is null
                ? NativeUiFocusObservation.FocusScope.Absent
                : FocusRoot(automation, focused, launch.ProcessId, context, envelope.SelectedWindow is null);
        }
        catch (InvalidOperationException)
        {
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        }

        if (decision == NativeUiFocusObservation.FocusScope.Undecidable)
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        if (decision == NativeUiFocusObservation.FocusScope.Absent)
            return NativeUiFallbackDiscovery.Respond(window,
                NativeUiFocusObservation.FocusedElementFields(null, null, null), null);

        return NativeUiFallbackDiscovery.Respond(window, NativeUiFocusObservation.FocusedElementFields(
            ReadString(focused!, UiaName),
            ReadString(focused!, UiaAutomationId),
            ControlTypeName(ReadInt(focused!, UiaControlType))), null);
    }

    private static NativeUiFocusObservation.FocusScope FocusRoot(CUIAutomation8Class automation,
        IUIAutomationElement focused, int pid, ReadContext context, bool implicitWindow)
    {
        var walker = automation.ControlViewWalker;
        IUIAutomationElement? current = focused;
        for (var depth = 0; current is not null && depth < NativeUiFocusObservation.MaximumAncestorDepth; depth++)
        {
            if (RequireReadInt(current, UiaProcessId, "owning process") != pid)
                return NativeUiFocusObservation.FocusScope.Absent;
            var handle = RequireReadInt(current, UiaNativeWindowHandle, "native window handle");
            if (handle != 0)
            {
                var root = GetAncestor(new IntPtr(handle), GetAncestorRoot);
                if (root == IntPtr.Zero || automation.ElementFromHandle(root) is not { } top ||
                    !HoldsBoundProcess(top, pid, root)) return NativeUiFocusObservation.FocusScope.Undecidable;
                return NativeUiFocusObservation.ScopeOf(true, implicitWindow || context.Classify(current) == ElementScope.Content);
            }
            current = walker.GetParentElement(current);
        }
        return NativeUiFocusObservation.FocusScope.Undecidable;
    }

    /// <summary>
    /// Released pywinauto <c>ui_switch_window</c>: multi-window retargeting needs the
    /// FlaUI bridge, so every valid selector is reported as an error and nothing is
    /// retargeted, activated or focused.
    /// </summary>
    private static JsonObject RefuseSwitch(NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiFallbackDiscovery.TryReadWindowSelector(envelope.Arguments, out var automationId, out var name))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        return automationId is null && name is null
            ? NativeUiFallbackDiscovery.Respond(window, null,
                "ui_switch_window requires at least one of: name, automation_id")
            : NativeUiFallbackDiscovery.Respond(window, null, NativeUiFallbackDiscovery.SwitchUnavailableReason);
    }

    internal static bool Revalidate(CUIAutomation8Class automation, Process process, NativeUiFallbackLaunch launch,
        JsonObject window)
    {
        if (process.HasExited || !BirthIdentityHolds(process, launch.ProcessIdentity))
            return false;
        if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var hwnd, out var runtimeId))
            return false;
        try
        {
            var rootHwnd = new IntPtr(hwnd);
            var top = automation.ElementFromHandle(rootHwnd);
            if (top is null || !HoldsBoundProcess(top, launch.ProcessId, rootHwnd))
                return false;
            var current = ReadRuntimeId(top);
            return current is not null && current.AsSpan().SequenceEqual(runtimeId);
        }
        catch (COMException)
        {
            return false;
        }
    }

    private static bool BirthIdentityHolds(Process process, string identity)
    {
        try
        {
            var expected = NativeUiFallbackDiscovery.StartTicks(identity, process.Id);
            return process.StartTime.ToUniversalTime().Ticks == expected;
        }
        catch (Exception exception) when (exception is InvalidOperationException or ArgumentException or NotSupportedException)
        {
            return false;
        }
    }

    private static bool HoldsBoundProcess(IUIAutomationElement element, int processId, IntPtr handle)
    {
        try
        {
            if (element.GetCurrentPropertyValue(UiaProcessId) is not int observed || observed != processId)
                return false;
            return element.GetCurrentPropertyValue(UiaNativeWindowHandle) is int native &&
                   native != 0 && new IntPtr(native) == handle;
        }
        catch (COMException)
        {
            return false;
        }
    }

    /// <summary>
    /// One bounded, release-shaped tree node. A property the provider does not implement
    /// publishes its released default and never aborts the walk; an enumeration or a
    /// boundary read that fails is a refusal of the whole observation instead of a
    /// silently shorter tree.
    ///
    /// Every child the walk touches spends one unit of the traversal budget before it is
    /// decided, so a sibling that is left out as another window's own root is charged
    /// rather than free: a tree that is mostly foreign neighbours can no longer walk
    /// unbounded. Only ownership is read for such a sibling — no field, name or control
    /// type of a foreign element is ever read.
    /// </summary>
    private static JsonObject? BuildTree(ReadContext context, IUIAutomationElement element, int maxDepth,
        int maxChildren, JsonObject cache)
    {
        if (!context.Budget.TryTake())
            return null;
        return BuildTreeNode(context, element, maxDepth, maxChildren, 0, cache);
    }

    private static JsonObject? BuildTreeNode(ReadContext context, IUIAutomationElement element, int maxDepth,
        int maxChildren, int currentDepth, JsonObject cache)
    {
        var node = BuildElementInfo(element);
        FlaUIBridge.Commands.NativeGestureObservation.Observe(cache, node, () => ReadRuntimeId(element));
        if (currentDepth >= maxDepth)
            return node;

        var children = context.Children(element);
        var count = children.Length;
        node["childCount"] = count;
        var array = new JsonArray();
        var taken = Math.Min(count, maxChildren);
        for (var index = 0; index < taken; index++)
        {
            if (!context.Budget.TryTake())
                return null;
            var child = context.ElementAt(children, index);
            if (context.Classify(child) != ElementScope.Content)
                continue;
            var built = BuildTreeNode(context, child, maxDepth, maxChildren, currentDepth + 1, cache);
            if (built is null)
                return null;
            array.Add(built);
        }

        node["children"] = array;
        return node;
    }

    /// <summary>The released ElementInfo dictionary, key for key.</summary>
    private static JsonObject BuildElementInfo(IUIAutomationElement element) => new()
    {
        ["automationId"] = ReadString(element, UiaAutomationId),
        ["controlType"] = ControlTypeName(ReadInt(element, UiaControlType)),
        ["name"] = ReadString(element, UiaName),
        ["className"] = ReadString(element, UiaClassName),
        ["rectangle"] = ReadRectangle(element),
        ["isEnabled"] = ReadFlag(element, UiaIsEnabled),
        ["isVisible"] = ReadVisible(element),
        ["hasKeyboardFocus"] = ReadFlag(element, UiaHasKeyboardFocus),
        ["childCount"] = 0,
        ["children"] = new JsonArray(),
    };

    /// <summary>
    /// A published boolean row. The release starts every field at <c>False</c> and keeps
    /// that value when the property cannot be read, so an unread flag is <c>False</c> and
    /// never the <c>True</c> a defaulted integer would produce.
    /// </summary>
    private static bool ReadFlag(IUIAutomationElement element, int property) =>
        TryReadInt(element, property, out var value) && value != 0;

    /// <summary>
    /// The released <c>is_visible</c> source. The release starts the field at
    /// <c>False</c> and keeps it when the read throws, so an offscreen flag that could
    /// not be read publishes <c>false</c> — never the <c>true</c> that "not offscreen"
    /// would give a defaulted value.
    /// </summary>
    private static bool ReadVisible(IUIAutomationElement element) =>
        TryReadInt(element, UiaIsOffscreen, out var offscreen) && offscreen == 0;

    private static JsonObject ReadRectangle(IUIAutomationElement element)
    {
        try
        {
            var bounds = element.CurrentBoundingRectangle;
            return new JsonObject
            {
                ["left"] = bounds.left,
                ["top"] = bounds.top,
                ["right"] = bounds.right,
                ["bottom"] = bounds.bottom,
            };
        }
        catch (COMException)
        {
            // A provider without a bounding rectangle reads as the released zero rect.
        }

        return new JsonObject { ["left"] = 0, ["top"] = 0, ["right"] = 0, ["bottom"] = 0 };
    }

    /// <summary>
    /// A tolerant row read: a provider that does not implement the property publishes
    /// the released default, exactly as the release's own serializer does.
    /// </summary>
    private static string ReadString(IUIAutomationElement element, int property) =>
        TryReadString(element, property, out var value) ? value : string.Empty;

    /// <summary>The tolerant integer row read, for the released ElementInfo defaults.</summary>
    private static int ReadInt(IUIAutomationElement element, int property) =>
        TryReadInt(element, property, out var value) ? value : 0;

    /// <summary>
    /// The strict string read. A property that decides a boundary, a visibility or a
    /// match is never replaced by its default: an unread value is not an observation.
    /// </summary>
    private static bool TryReadString(IUIAutomationElement element, int property, out string value)
    {
        try
        {
            // For string selectors the typed UIA getters distinguish a successful empty
            // BSTR (including a null BSTR) from an HRESULT failure. A generic VARIANT
            // marshalled as null does not carry that distinction for unnamed controls.
            if (property is UiaName or UiaAutomationId)
            {
                value = (property == UiaName ? element.CurrentName : element.CurrentAutomationId) ?? string.Empty;
                return true;
            }
            return NativeUiFallbackSelection.TryAsText(element.GetCurrentPropertyValue(property), out value);
        }
        catch (COMException)
        {
            value = string.Empty;
            return false;
        }
    }

    /// <summary>The strict integer read; <c>true</c> and <c>false</c> properties read as 1 and 0.</summary>
    private static bool TryReadInt(IUIAutomationElement element, int property, out int value)
    {
        try
        {
            return NativeUiFallbackSelection.TryAsNumber(element.GetCurrentPropertyValue(property), out value);
        }
        catch (COMException)
        {
            value = 0;
            return false;
        }
    }

    private static int RequireReadInt(IUIAutomationElement element, int property, string what) =>
        TryReadInt(element, property, out var value)
            ? value
            : throw new InvalidOperationException($"The {what} of an element could not be read.");

    private static int[]? ReadRuntimeId(IUIAutomationElement element)
    {
        try
        {
            var runtimeId = element.GetRuntimeId();
            return runtimeId is { Length: > 0 and <= NativeUiFallbackDiscovery.MaximumRuntimeIdLength }
                ? runtimeId
                : null;
        }
        catch (COMException)
        {
            return null;
        }
    }

    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);

    [DllImport("user32.dll")]
    private static extern IntPtr GetWindow(IntPtr hwnd, uint command);

    /// <summary>
    /// The released cascade is a single combined-criteria descendant search: every
    /// supplied criterion must hold, and the first match in document order wins while
    /// a second match is an ambiguity rather than a silent choice. Only elements that
    /// belong to the bound root's own window are read; a foreign process's subtree and
    /// another live top-level window are skipped without being an error, and each one is
    /// charged to the traversal budget before it is left behind.
    ///
    /// A property that could not be read is neither a match nor a proven non-match, so an
    /// element it leaves undecided keeps the whole search unobservable: it can never let a
    /// single confirmed element look unique, nor a search with no confirmed element look
    /// empty. Only two confirmed matches prove ambiguity.
    /// </summary>
    internal static SearchResult Search(CUIAutomation8Class automation, IUIAutomationElement scope, string? automationId, string? name,
        string? controlType, int processId, IntPtr rootHwnd, bool includeSelf = false, SearchMode mode = SearchMode.Visible,
        Func<IUIAutomationElement, FallbackMatch>? observeRoot = null)
    {
        return SearchWithin(new ReadContext(automation, processId, rootHwnd), scope, automationId, name, controlType, includeSelf, mode, observeRoot);
    }

    internal static (IUIAutomationElement Scope, IUIAutomationElement Target)? FindScopedRecipient(
        CUIAutomation8Class automation, IUIAutomationElement top, string? scopeId, string? automationId,
        string? name, string? controlType, int pid, IntPtr hwnd, SearchMode mode, Func<IUIAutomationElement, bool> inWindow,
        string? attribute, string? expected)
    {
        var context = new ReadContext(automation, pid, hwnd);
        FallbackMatch Matches(IUIAutomationElement element, string? id, string? title, string? type) =>
            NativeUiFallbackSelection.Judge(id, title, type, ReadMatchFacts(element, id, title, type, mode),
                visibleOnly: mode != SearchMode.RealizedFocus);
        FallbackMatch Scope(IUIAutomationElement element)
        {
            var result = Matches(element, scopeId, null, null);
            return result == FallbackMatch.Confirmed && !inWindow(element) ? FallbackMatch.Unconfirmed : result;
        }
        FallbackMatch Target(IUIAutomationElement element) => Matches(element, automationId, name, controlType);
        string? Attribute(IUIAutomationElement element) => attribute switch
        {
            "AutomationId" => element.CurrentAutomationId,
            "Name" => element.CurrentName,
            "ClassName" => element.CurrentClassName,
            _ => throw new InvalidOperationException(),
        };
        IReadOnlyList<IUIAutomationElement> Project(IUIAutomationElement scope)
        {
            // Pool threads use the MTA. Keep the walker and its cache request local to this projection.
            var client = new CUIAutomation8Class();
            var walker = client.ControlViewWalker;
            var ownership = OwnershipCache(client);
            return ScopedExactAttributeTraversal.Select<IUIAutomationElement>(scope,
                (e, child) => child ? walker.GetFirstChildElementBuildCache(e, ownership) : walker.GetNextSiblingElementBuildCache(e, ownership),
                e => (ReferenceEquals(e, scope) ? e.CurrentProcessId : e.CachedProcessId) == pid,
                e => { var local = e.CachedNativeWindowHandle; return local != IntPtr.Zero && GetAncestor(local, GetAncestorRoot) != hwnd; },
                Attribute, expected!, false, inWindow);
        }

        return NativeUiFallbackSelection.FindScoped<IUIAutomationElement, IUIAutomationElementArray>(
            top, context.SearchChildren, context.Admitted, scopeId is null ? null : Scope, Target,
            attribute is null ? null : Project, (a, b) => automation.CompareElements(a, b) != 0,
            element => Attribute(element) == expected);
    }

    internal static IUIAutomationCacheRequest OwnershipCache(CUIAutomation8Class automation)
    {
        var cache = automation.CreateCacheRequest();
        cache.TreeScope = TreeScope.TreeScope_Element;
        cache.AddProperty(UiaProcessId);
        cache.AddProperty(UiaNativeWindowHandle);
        return cache;
    }

    private static SearchResult SearchWithin(ReadContext context, IUIAutomationElement scope, string? automationId, string? name,
        string? controlType, bool includeSelf = false, SearchMode mode = SearchMode.Visible,
        Func<IUIAutomationElement, FallbackMatch>? observeRoot = null, Func<IUIAutomationElement, FallbackMatch>? refine = null)
    {
        var pending = new Queue<IUIAutomationElement>();
        if (includeSelf)
        {
            if (!context.Budget.TryTake()) throw new InvalidOperationException("The search exceeded the observation limit.");
            pending.Enqueue(scope);
        }
        else
            context.EnqueueChildren(context.SearchChildren(scope), pending);

        FallbackMatch ObserveSelector(IUIAutomationElement element) => NativeUiFallbackSelection.Judge(automationId, name, controlType,
            ReadMatchFacts(element, automationId, name, controlType, mode), visibleOnly: mode != SearchMode.RealizedFocus);
        Func<IUIAutomationElement, FallbackMatch> readSelector = ObserveSelector;
        IUIAutomationElement? match = null;
        var confirmed = 0;
        var unconfirmed = 0;
        var admitted = mode == SearchMode.Visible || observeRoot is not null ? null : new Queue<IUIAutomationElement>();
        while (pending.Count != 0 || admitted is { Count: > 0 })
        {
            // Match the entire frontier before reading descendants. At the node limit,
            // refuse the first nonempty branch before asking for any more selectors.
            if (admitted is { Count: > 0 } && (pending.Count == 0 || context.Budget.Exhausted))
            {
                foreach (var children in OwnedChildBatch.Read(admitted, context.SearchChildren))
                    context.EnqueueChildren(children, pending);
                continue;
            }

            var current = pending.Dequeue();
            FallbackMatch candidate;
            var descend = true;
            if (observeRoot is not null)
                (candidate, descend) = context.ObserveBatchCandidate(current, readSelector, observeRoot);
            else
            {
                if (context.Classify(current, cached: !ReferenceEquals(current, scope)) == ElementScope.Foreign)
                    continue;
                candidate = readSelector(current);
            }

            if (candidate == FallbackMatch.Confirmed && refine is not null) candidate = refine(current);
            switch (candidate)
            {
                case FallbackMatch.Confirmed:
                    match ??= current;
                    confirmed++;
                    if (confirmed > 1)
                        return new SearchResult(SearchOutcome.Ambiguous, match, confirmed);
                    break;
                case FallbackMatch.Unconfirmed:
                    unconfirmed++;
                    break;
            }

            if (!descend) continue;
            if (admitted is not null) admitted.Enqueue(current);
            else context.EnqueueChildren(context.SearchChildren(current), pending);
        }

        return NativeUiFallbackSelection.Decide(confirmed, unconfirmed) switch
        {
            FallbackSelection.Ambiguous => new SearchResult(SearchOutcome.Ambiguous, match, confirmed),
            FallbackSelection.Unique => new SearchResult(SearchOutcome.Unique, match, 1),
            FallbackSelection.Missing => new SearchResult(SearchOutcome.Missing, null, 0),
            _ => new SearchResult(SearchOutcome.Unobservable, null, confirmed),
        };
    }

    /// <summary>
    /// The strictly read facts of one in-scope element. Nothing here falls back to a
    /// released default: the tolerant row reads exist for the published payload, where an
    /// unread field is reported as its default, and must not decide a match.
    /// </summary>
    private static NativeUiFallbackSelection.MatchFacts ReadMatchFacts(IUIAutomationElement element, string? wantedId, string? wantedName, string? wantedType, SearchMode mode)
    {
        var offscreen = 0;
        var actualId = string.Empty;
        var actualName = string.Empty;
        var actualType = 0;
        var automationId = wantedId is not null && TryReadString(element, UiaAutomationId, out actualId);
        var viable = !automationId || actualId == wantedId;
        var visible = viable && mode != SearchMode.RealizedFocus && TryReadInt(element, UiaIsOffscreen, out offscreen);
        var inspect = viable && (!visible || offscreen == 0);
        var controlType = inspect && wantedType is not null && TryReadInt(element, UiaControlType, out actualType);
        var inspectName = !controlType || string.Equals(ControlTypeName(actualType), wantedType, StringComparison.OrdinalIgnoreCase);
        var name = inspect && inspectName && wantedName is not null && (mode == SearchMode.VisibleRichTitle ? TryFocusTitle(element, wantedName, out actualName) : TryReadString(element, UiaName, out actualName));
        return new NativeUiFallbackSelection.MatchFacts(
            visible,
            visible && offscreen == 0,
            automationId,
            automationId ? actualId : string.Empty,
            name,
            name ? actualName : string.Empty,
            controlType,
            controlType ? ControlTypeName(actualType) : string.Empty);
    }

    // pywinauto uses a control's TextPattern document as its title when available.
    private static bool TryFocusTitle(IUIAutomationElement element, string wanted, out string observed)
    {
        observed = string.Empty;
        if (!TryReadString(element, UiaClassName, out var className)) return false;
        if (className.Length == 0) return TryReadString(element, UiaName, out observed);
        if (!TryReadInt(element, UIA_PropertyIds.UIA_IsTextPatternAvailablePropertyId, out var textAvailable)) return false;
        if (textAvailable == 0) return TryReadString(element, UiaName, out observed);
        if (!TryReadInt(element, UIA_PropertyIds.UIA_IsPasswordPropertyId, out var password) || password != 0) return false;
        try
        {
            if (element.GetCurrentPattern(UIA_PatternIds.UIA_TextPatternId) is not IUIAutomationTextPattern text) return false;
            observed = text.DocumentRange.GetText(wanted.Length + 1);
            return observed is not null;
        }
        catch (COMException) { return false; }
    }

    internal static string ControlTypeName(int controlType) => controlType switch
    {
        50000 => "Button",
        50001 => "Calendar",
        50002 => "CheckBox",
        50003 => "ComboBox",
        50004 => "Edit",
        50005 => "Hyperlink",
        50006 => "Image",
        50007 => "ListItem",
        50008 => "List",
        50009 => "Menu",
        50010 => "MenuBar",
        50011 => "MenuItem",
        50012 => "ProgressBar",
        50013 => "RadioButton",
        50014 => "ScrollBar",
        50015 => "Slider",
        50016 => "Spinner",
        50017 => "StatusBar",
        50018 => "Tab",
        50019 => "TabItem",
        50020 => "Text",
        50021 => "ToolBar",
        50022 => "ToolTip",
        50023 => "Tree",
        50024 => "TreeItem",
        50025 => "Custom",
        50026 => "Group",
        50027 => "Thumb",
        50028 => "DataGrid",
        50029 => "DataItem",
        50030 => "Document",
        50031 => "SplitButton",
        50032 => "Window",
        50033 => "Pane",
        50034 => "Header",
        50035 => "HeaderItem",
        50036 => "Table",
        50037 => "TitleBar",
        50038 => "Separator",
        50039 => "SemanticZoom",
        50040 => "AppBar",
        _ => string.Empty,
    };

    internal enum SearchOutcome
    {
        Missing,
        Unique,
        Ambiguous,

        /// <summary>
        /// At least one potential match stayed undecided because its root membership,
        /// visibility or a criterion could not be verified. The search published no selection.
        /// </summary>
        Unobservable,
    }

    internal readonly record struct SearchResult(SearchOutcome Outcome, IUIAutomationElement? Element, int Matches);

    private sealed class NodeBudget(int maximum)
    {
        private int _remaining = maximum;

        internal bool Exhausted => _remaining == 0;

        internal bool TryTake(int count = 1)
        {
            if (count < 0 || count > _remaining) return false;
            _remaining -= count;
            return true;
        }
    }

    /// <summary>
    /// Where one visited element stands relative to the bound root.
    /// </summary>
    private enum ElementScope
    {
        /// <summary>Inside this root: readable, matchable and descendable.</summary>
        Content,

        /// <summary>
        /// Another process's subtree, or another live window that is not this root's
        /// own. It is never read, never matched and never descended — and it is not an
        /// error, because the released enumeration tolerates foreign neighbours.
        /// </summary>
        Foreign,
    }

    private sealed class ReadContext(CUIAutomation8Class automation, int processId, IntPtr rootHwnd)
    {
        private IUIAutomationCondition? _true;
        private IUIAutomationCacheRequest? _ownership;

        internal NodeBudget Budget { get; } = new(NativeUiFallbackDiscovery.MaximumNodes);

        internal (FallbackMatch Match, bool Descend) ObserveBatchCandidate(IUIAutomationElement element,
            Func<IUIAutomationElement, FallbackMatch> readSelector, Func<IUIAutomationElement, FallbackMatch> observeExactRoot) =>
            NativeUiFallbackSelection.ObserveBatchCandidate(element, processId, rootHwnd.ToInt64(),
                static item => TryReadInt(item, UiaProcessId, out var pid) ? pid : 0,
                static item => TryReadInt(item, UiaNativeWindowHandle, out var handle) && handle != 0
                    ? GetAncestor(new IntPtr(handle), GetAncestorRoot).ToInt64() : 0,
                readSelector, observeExactRoot);

        /// <summary>
        /// Decides the boundary of the bound root for one element.
        ///
        /// The released bridge-less backend is not the released bridge: it keeps one
        /// selected root and serializes that root's own tree, and the reference trace
        /// shows a Win32-owned dialog of the selected root appearing as a child row with
        /// its own content. So an owned window whose owner chain reaches this root stays
        /// content. What must not be read is another live window that this root merely
        /// happens to sit above in the UIA tree.
        ///
        /// A property that decides the boundary is never defaulted: an unreadable owner
        /// process, window handle or owner chain is an unconfirmed element, and the whole
        /// observation is refused instead of guessed.
        /// </summary>
        internal ElementScope Classify(IUIAutomationElement element, bool cached = false)
        {
            int Read(int property, string name)
            {
                if (!cached) return RequireReadInt(element, property, name);
                return NativeUiFallbackSelection.TryAsNumber(element.GetCachedPropertyValue(property), out var value)
                    ? value : throw new InvalidOperationException($"The {name} of an element could not be read.");
            }

            if (Read(UiaProcessId, "owning process") != processId)
                return ElementScope.Foreign;

            var handle = Read(UiaNativeWindowHandle, "native window handle");
            if (handle == 0)
                return ElementScope.Content;

            var native = new IntPtr(handle);
            var top = GetAncestor(native, GetAncestorRoot);
            var chain = OwnerChain(top == IntPtr.Zero ? native : top);
            return NativeUiFallbackContainment.IsContent(handle, top.ToInt64(), rootHwnd.ToInt64(), chain)
                ? ElementScope.Content
                : ElementScope.Foreign;
        }

        /// <summary>
        /// The owner chain of a live window, ending at the first window with no owner.
        /// A chain still unowned at the hop bound is not a decision about containment,
        /// so it refuses the observation instead of guessing.
        /// </summary>
        private static long[] OwnerChain(IntPtr start)
        {
            var chain = new List<long>(2);
            var current = start;
            for (var hop = 0; hop < MaximumOwnerHops; hop++)
            {
                current = GetWindow(current, GetWindowOwner);
                if (current == IntPtr.Zero)
                    return [.. chain];
                chain.Add(current.ToInt64());
            }

            throw new InvalidOperationException("The owner chain of an element did not terminate.");
        }

        /// <summary>
        /// The children of one element. An enumeration the provider could not answer is a
        /// refusal, never an empty branch: an unread branch cannot be reported as a tree
        /// without children, nor can it leave another branch looking unique.
        /// </summary>
        internal IUIAutomationElementArray Children(IUIAutomationElement element, IUIAutomationCacheRequest? cache = null)
        {
            try
            {
                _true ??= automation.CreateTrueCondition();
                return cache is null ? element.FindAll(TreeScope.TreeScope_Children, _true)
                    : element.FindAllBuildCache(TreeScope.TreeScope_Children, _true, cache);
            }
            catch (COMException exception)
            {
                throw new InvalidOperationException("The children of an element could not be enumerated.", exception);
            }
        }

        internal IUIAutomationElement ElementAt(IUIAutomationElementArray children, int index)
        {
            try
            {
                return children.GetElement(index);
            }
            catch (COMException exception)
            {
                throw new InvalidOperationException("A child element could not be read.", exception);
            }
        }

        internal IEnumerable<IUIAutomationElement> ContentDescendants(IUIAutomationElement root,
            Predicate<IUIAutomationElement>? prune = null)
        {
            var pending = new Stack<(IUIAutomationElementArray Children, int Next, int Count)>();
            var direct = Children(root);
            pending.Push((direct, 0, direct.Length));
            while (pending.TryPop(out var branch))
            {
                if (branch.Next >= branch.Count) continue;
                if (!Budget.TryTake()) throw new InvalidOperationException("The read exceeded the observation limit.");
                pending.Push((branch.Children, branch.Next + 1, branch.Count));
                var child = ElementAt(branch.Children, branch.Next);
                if (Classify(child) != ElementScope.Content || prune?.Invoke(child) == true) continue;
                yield return child;
                var children = Children(child);
                pending.Push((children, 0, children.Length));
            }
        }

        internal IUIAutomationElementArray SearchChildren(IUIAutomationElement element) =>
            Children(element, _ownership ??= OwnershipCache(automation));

        internal IEnumerable<IUIAutomationElement> Admitted(IUIAutomationElementArray children)
        {
            var count = children.Length;
            if (!Budget.TryTake(count)) throw new InvalidOperationException("The search exceeded the observation limit.");
            for (var index = 0; index < count; index++)
            {
                var child = ElementAt(children, index);
                if (Classify(child, cached: true) == ElementScope.Content) yield return child;
            }
        }

        internal void EnqueueChildren(IUIAutomationElementArray children, Queue<IUIAutomationElement> pending)
        {
            var count = children.Length;
            if (!Budget.TryTake(count)) throw new InvalidOperationException("The search exceeded the observation limit.");
            for (var index = 0; index < count; index++)
                pending.Enqueue(ElementAt(children, index));
        }
    }
}
