using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// The read-only Windows UI Automation reader behind the bridge-less discovery
/// fallback. It observes exactly one bound live process and never issues an action:
/// there is no Invoke/SetValue/SetFocus/WindowPattern call anywhere on this path,
/// and no element target is ever emitted, so a fallback find can never authorize
/// invoke. Identity is revalidated after every read: same birth identity, same
/// retained root handle, same runtime identity.
/// </summary>
internal static class NativeUiFallbackReader
{
    private const int UiaBoundingRectangle = 30001;
    private const int UiaProcessId = 30002;
    private const int UiaControlType = 30003;
    private const int UiaName = 30005;
    private const int UiaIsEnabled = 30010;
    private const int UiaAutomationId = 30011;
    private const int UiaClassName = 30012;
    private const int UiaHasKeyboardFocus = 30008;
    private const int UiaNativeWindowHandle = 30020;
    private const int UiaIsOffscreen = 30022;

    internal static bool IsSupported => OperatingSystem.IsWindows();

    /// <summary>
    /// Runs one envelope against the bound process and returns the release-shaped
    /// helper response. A refusal is a payload, never an exception the pipe must
    /// interpret.
    /// </summary>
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
                    NativeUiFallbackDiscovery.ToolTree => ObserveTree(automation, top, envelope, window),
                    NativeUiFallbackDiscovery.ToolFind => FindWithinDeadline(automation, process, launch, top, envelope, window),
                    NativeUiFallbackDiscovery.ToolQuery => ObserveQuery(envelope, window),
                    NativeUiFallbackDiscovery.ToolSwitch => RefuseSwitch(envelope, window),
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
        NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiFallbackDiscovery.TryReadTreeLimits(envelope.Arguments, out var maxDepth, out var maxChildren))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        var context = new ReadContext(automation, envelope.ProcessId);
        var tree = BuildTree(context, top, maxDepth, maxChildren, 0);
        return tree is null
            ? NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedLimitExceeded)
            : NativeUiFallbackDiscovery.Respond(window, tree, null);
    }

    private static JsonObject FindWithinDeadline(CUIAutomation8Class automation, Process process,
        NativeUiFallbackLaunch launch, IUIAutomationElement top, NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        var start = Stopwatch.GetTimestamp();
        while (true)
        {
            if (!Revalidate(automation, process, launch, window))
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedTargetChanged);
            var result = ObserveFind(automation, top, envelope, window);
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
    private static JsonObject ObserveFind(CUIAutomation8Class automation, IUIAutomationElement top, NativeUiFallbackEnvelope envelope,
        JsonObject window)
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
            var root = Search(automation, top, rootId, null, null, envelope.ProcessId);
            if (root.Outcome != SearchOutcome.Unique)
                return NativeUiFallbackDiscovery.Missing(window, rootCriteria);
            scope = root.Element!;
            if (selector.Count == 0)
                return NativeUiFallbackDiscovery.Respond(window, BuildElementInfo(scope), null);
        }

        var found = Search(automation, scope, automationId, name, controlType, envelope.ProcessId);
        return found.Outcome switch
        {
            SearchOutcome.Unique => NativeUiFallbackDiscovery.Respond(window, BuildElementInfo(found.Element!), null),
            _ => NativeUiFallbackDiscovery.Missing(window, criteria),
        };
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

    private static bool Revalidate(CUIAutomation8Class automation, Process process, NativeUiFallbackLaunch launch,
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
    /// One bounded, release-shaped tree node. Every property read is individually
    /// guarded: a provider that does not implement a property must not abort the walk.
    /// </summary>
    private static JsonObject? BuildTree(ReadContext context, IUIAutomationElement element, int maxDepth,
        int maxChildren, int currentDepth)
    {
        if (!context.Budget.TryTake())
            return null;
        context.RequireOwned(element);
        var node = BuildElementInfo(element);
        if (currentDepth >= maxDepth)
            return node;

        var children = context.Children(element);
        if (children is null)
            return node;

        var count = children.Length;
        node["childCount"] = count;
        var array = new JsonArray();
        var taken = Math.Min(count, maxChildren);
        for (var index = 0; index < taken; index++)
        {
            var child = context.ElementAt(children, index);
            if (child is null)
                continue;
            var built = BuildTree(context, child, maxDepth, maxChildren, currentDepth + 1);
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
        ["isEnabled"] = ReadInt(element, UiaIsEnabled) != 0,
        ["isVisible"] = ReadInt(element, UiaIsOffscreen) == 0,
        ["hasKeyboardFocus"] = ReadInt(element, UiaHasKeyboardFocus) != 0,
        ["childCount"] = 0,
        ["children"] = new JsonArray(),
    };

    private static JsonObject ReadRectangle(IUIAutomationElement element)
    {
        try
        {
            if (element.GetCurrentPropertyValue(UiaBoundingRectangle) is double[] bounds && bounds.Length == 4)
            {
                return new JsonObject
                {
                    ["left"] = ToInt(bounds[0]),
                    ["top"] = ToInt(bounds[1]),
                    ["right"] = ToInt(bounds[0] + bounds[2]),
                    ["bottom"] = ToInt(bounds[1] + bounds[3]),
                };
            }
        }
        catch (COMException)
        {
            // A provider without a bounding rectangle reads as the released zero rect.
        }

        return new JsonObject { ["left"] = 0, ["top"] = 0, ["right"] = 0, ["bottom"] = 0 };
    }

    private static int ToInt(double value) =>
        double.IsFinite(value) ? (int)Math.Round(Math.Clamp(value, int.MinValue, int.MaxValue)) : 0;

    private static string ReadString(IUIAutomationElement element, int property)
    {
        try
        {
            return element.GetCurrentPropertyValue(property) as string ?? string.Empty;
        }
        catch (COMException)
        {
            return string.Empty;
        }
    }

    private static int ReadInt(IUIAutomationElement element, int property)
    {
        try
        {
            return element.GetCurrentPropertyValue(property) switch { int value => value, true => 1, _ => 0 };
        }
        catch (COMException)
        {
            return 0;
        }
    }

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

    /// <summary>
    /// The released cascade is a single combined-criteria descendant search: every
    /// supplied criterion must hold, and the first match in document order wins while
    /// a second match is an ambiguity rather than a silent choice. Every visited
    /// element must expose the bound process, so a foreign subtree is refused.
    /// </summary>
    private static SearchResult Search(CUIAutomation8Class automation, IUIAutomationElement scope, string? automationId, string? name,
        string? controlType, int processId, bool includeSelf = false)
    {
        var context = new ReadContext(automation, processId);
        var pending = new Queue<IUIAutomationElement>();
        if (includeSelf)
            pending.Enqueue(scope);
        else
            context.EnqueueChildren(scope, pending);

        IUIAutomationElement? match = null;
        var matches = 0;
        var visited = 0;
        while (pending.Count != 0)
        {
            var current = pending.Dequeue();
            if (++visited > NativeUiFallbackDiscovery.MaximumNodes)
                throw new InvalidOperationException("The search exceeded the observation limit.");

            // A subtree owned by another process is outside the bound window's own
            // process: it is never read and never descended, and it is not an error.
            if (ReadInt(current, UiaProcessId) != processId)
                continue;

            // Released find_elements runs with visible_only=True, so an offscreen
            // element is not a candidate even when its properties match.
            if (ReadInt(current, UiaIsOffscreen) == 0 &&
                Matches(current, automationId, name, controlType))
            {
                match ??= current;
                if (++matches > 1)
                    return new SearchResult(SearchOutcome.Ambiguous, match, matches);
            }

            context.EnqueueChildren(current, pending);
        }

        return match is null
            ? new SearchResult(SearchOutcome.Missing, null, 0)
            : new SearchResult(SearchOutcome.Unique, match, 1);
    }

    private static bool Matches(IUIAutomationElement element, string? automationId, string? name, string? controlType)
    {
        if (automationId is not null &&
            !string.Equals(ReadString(element, UiaAutomationId), automationId, StringComparison.Ordinal))
            return false;
        if (name is not null && !string.Equals(ReadString(element, UiaName), name, StringComparison.Ordinal))
            return false;
        if (controlType is not null &&
            !string.Equals(ControlTypeName(ReadInt(element, UiaControlType)), controlType,
                StringComparison.OrdinalIgnoreCase))
            return false;
        return true;
    }

    /// <summary>UIA control type id to the released pywinauto control type name.</summary>
    private static string ControlTypeName(int controlType) => controlType switch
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

    private enum SearchOutcome
    {
        Missing,
        Unique,
        Ambiguous,
    }

    private readonly record struct SearchResult(SearchOutcome Outcome, IUIAutomationElement? Element, int Matches);

    private sealed class NodeBudget(int maximum)
    {
        private int _taken;

        internal bool TryTake() => _taken++ < maximum;
    }

    private sealed class ReadContext(CUIAutomation8Class automation, int processId)
    {
        private IUIAutomationCondition? _true;

        internal NodeBudget Budget { get; } = new(NativeUiFallbackDiscovery.MaximumNodes);

        internal void RequireOwned(IUIAutomationElement element)
        {
            if (ReadInt(element, UiaProcessId) != processId)
                throw new InvalidOperationException("Unverified element in the owned subtree.");
        }

        internal IUIAutomationElementArray? Children(IUIAutomationElement element)
        {
            RequireOwned(element);
            try
            {
                _true ??= automation.CreateTrueCondition();
                return element.FindAll(TreeScope.TreeScope_Children, _true);
            }
            catch (COMException)
            {
                return null;
            }
        }

        internal IUIAutomationElement? ElementAt(IUIAutomationElementArray children, int index)
        {
            try
            {
                return children.GetElement(index);
            }
            catch (COMException)
            {
                return null;
            }
        }

        internal void EnqueueChildren(IUIAutomationElement element, Queue<IUIAutomationElement> pending)
        {
            var children = Children(element);
            if (children is null)
                return;
            if (children.Length > NativeUiFallbackDiscovery.MaximumNodes - pending.Count)
                throw new InvalidOperationException("The search exceeded the observation limit.");
            for (var index = 0; index < children.Length; index++)
            {
                var child = ElementAt(children, index);
                if (child is not null)
                    pending.Enqueue(child);
            }
        }
    }
}
