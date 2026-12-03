using System.Diagnostics;
using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Conditions;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// One already-authorized pattern action on one element of the bound process. The shape is
/// the invoke command's: <see cref="Prepare"/> may read the target and the element but never
/// dispatches, <see cref="Execute"/> runs at most once, and the element is re-resolved and
/// re-verified against the runtime identity captured by prepare immediately before the
/// provider call.
///
/// Only three provider operations exist here — <c>TogglePattern.Toggle</c>,
/// <c>ExpandCollapsePattern.Expand</c> and <c>ExpandCollapsePattern.Collapse</c>. There is no
/// click, no focus change, no keyboard or pointer input, and no retry: a provider call that
/// throws has already been dispatched and is reported as unknown.
///
/// Selection follows the released bridge: <c>ui_toggle</c> runs the released priority
/// cascade over its published criteria (exact AutomationId, then XPath, then name and
/// control type together, optionally scoped by <c>root_id</c>), and the two
/// ExpandCollapse actions resolve their published <c>automation_id</c> alone. Every
/// candidate is read only after its owning process and window are verified against the
/// bound target, so no selector can reach another process's UI.
/// </summary>
internal sealed class NativeUiActionCommand : IDisposable
{
    private const int MaximumNodes = 4_096;
    private readonly Process _process;
    private readonly string _processIdentity;
    private readonly IntPtr _hwnd;
    private readonly UiActionKind _kind;
    private readonly UiActionRequest _request;
    private readonly UIA3Automation _automation;
    private readonly int[] _rootRuntimeId;
    private readonly int[] _elementRuntimeId;
    private int _commitStarted;

    private NativeUiActionCommand(
        Process process, string processIdentity, IntPtr hwnd, UiActionKind kind, UiActionRequest request,
        UIA3Automation automation, int[] rootRuntimeId, int[] elementRuntimeId)
    {
        _process = process;
        _processIdentity = processIdentity;
        _hwnd = hwnd;
        _kind = kind;
        _request = request;
        _automation = automation;
        _rootRuntimeId = rootRuntimeId;
        _elementRuntimeId = elementRuntimeId;
    }

    internal static JsonObject Prepare(
        JsonObject request, int boundProcessId, UIA3Automation automation, out NativeUiActionCommand? command)
    {
        command = null;
        var hasExpected = request.TryGetPropertyValue("expectedTarget", out var expectedNode);
        if (request.Count != (hasExpected ? 7 : 6) ||
            request.Any(property => property.Key is not ("operation" or "action" or "processId" or
                "processIdentity" or "hwnd" or "selector" or "expectedTarget")) ||
            ReadString(request, "operation") != NativeUiActionContract.OperationPrepare ||
            !NativeUiActionContract.TryParseKind(ReadString(request, "action"), out var kind) ||
            (hasExpected && !IsExpectation(expectedNode)) ||
            request["processId"] is not JsonValue pidValue || !pidValue.TryGetValue<int>(out var pid) || pid != boundProcessId ||
            ReadString(request, "processIdentity") is not { Length: > 0 } identity ||
            request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) || hwnd == 0 ||
            request["selector"] is not JsonObject selector ||
            !NativeUiActionContract.TryReadSelector(kind, selector, out var action))
        {
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        }

        Process? process = null;
        try
        {
            process = Process.GetProcessById(pid);
            // Keep the actual process handle open, not merely its reusable numeric PID.
            _ = process.SafeHandle;
            var handle = new IntPtr(hwnd);
            if (!NativeUiInvokeCommand.IsTargetCurrent(process, identity, handle))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
            var main = windows.FirstOrDefault(window => ElementCommands.SafeHandle(window) == handle);
            if (main is null || !NativeUiInvokeCommand.IsRootBound(main, pid, handle))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            var expected = expectedNode as JsonObject;
            if (expected is not null &&
                (ReadString(expected, "processIdentity") != identity ||
                 ReadString(expected, "hwnd") != hwnd.ToString(CultureInfo.InvariantCulture)))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            var rootId = NativeUiInvokeCommand.ReadRuntimeId(main);

            var resolution = Resolve(kind, main, action, pid, handle, windows, automation);
            switch (resolution.Status)
            {
                case ResolutionStatus.Blocked:
                    return new JsonObject { ["status"] = "blocked", ["result"] = resolution.Payload };
                case ResolutionStatus.Raised:
                    return new JsonObject { ["status"] = "failed", ["message"] = resolution.Message };
            }

            var element = resolution.Element!;
            var elementId = NativeUiInvokeCommand.ReadRuntimeId(element);

            // Re-read the identities after the pattern probe so the command carries a
            // target that was the same element twice in a row.
            if (!ElementHolds(main, element, pid, handle, rootId, elementId) ||
                !NativeUiInvokeCommand.IsTargetCurrent(process, identity, handle))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            command = new NativeUiActionCommand(process, identity, handle, kind, action, automation, rootId, elementId);
            process = null;
            return new JsonObject
            {
                ["status"] = "ready",
                ["elementRuntimeId"] = new JsonArray(elementId.Select(value => (JsonNode)JsonValue.Create(value)!).ToArray()),
            };
        }
        catch (Exception)
        {
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }
        finally
        {
            process?.Dispose();
        }
    }

    /// <summary>
    /// The commit frame must echo the runtime identity this command prepared. A frame that
    /// names any other element, or none, is refused before anything is dispatched.
    /// </summary>
    internal bool HoldsPreparedIdentity(JsonNode? node) => NativeUiActionContract.ReadPreparedRuntimeId(
        new JsonObject { ["elementRuntimeId"] = node?.DeepClone() }).SequenceEqual(_elementRuntimeId);

    internal JsonObject Execute()
    {
        if (Interlocked.Exchange(ref _commitStarted, 1) != 0)
            return new JsonObject { ["status"] = "unknown" };
        JsonObject response;
        try
        {
            if (!NativeUiInvokeCommand.IsTargetCurrent(_process, _processIdentity, _hwnd))
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var main = _automation.FromHandle(_hwnd);
            if (!NativeUiInvokeCommand.IsRootBound(main, _process.Id, _hwnd) ||
                !NativeUiInvokeCommand.ReadRuntimeId(main).SequenceEqual(_rootRuntimeId))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            var windows = ElementCommands.GetProcessTopLevelWindows(_automation, _process.Id);
            var resolution = Resolve(_kind, main, _request, _process.Id, _hwnd, windows, _automation);
            if (resolution.Status != ResolutionStatus.Resolved)
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var element = resolution.Element!;
            if (!NativeUiInvokeCommand.ReadRuntimeId(element).SequenceEqual(_elementRuntimeId) ||
                !ElementHolds(main, element, _process.Id, _hwnd, _rootRuntimeId, _elementRuntimeId) ||
                !NativeUiInvokeCommand.IsTargetCurrent(_process, _processIdentity, _hwnd))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            response = _kind switch
            {
                UiActionKind.Toggle => Toggle(element),
                UiActionKind.SetValue => SetValue(element),
                UiActionKind.SelectItems => SelectItems(element),
                _ => ExpandCollapse(element),
            };
        }
        catch (Exception)
        {
            // Nothing was dispatched before the provider call, so this is a refusal.
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }

        return response;
    }

    /// <summary>
    /// The runtime identity prepare captured. The commit frame echoes it, so the second
    /// frame can only authorize the element the first frame actually resolved.
    /// </summary>
    internal int[] ElementRuntimeId => _elementRuntimeId;

    public void Dispose() => _process.Dispose();

    /// <summary>
    /// The released toggle: dispatch <c>TogglePattern.Toggle</c> once, then read the state
    /// the provider now reports. A state read that fails after the call cannot be told
    /// apart from a state the provider never applied, so it is reported as unknown, never
    /// as a refusal.
    /// </summary>
    private JsonObject Toggle(AutomationElement element)
    {
        if (!element.Patterns.Toggle.TryGetPattern(out var pattern))
            return Unsupported(element);
        try
        {
            pattern.Toggle();
        }
        catch (Exception)
        {
            return Unknown();
        }

        string newState;
        try
        {
            newState = NativeUiActionContract.ToggleStateName((int)pattern.ToggleState.Value);
        }
        catch (Exception)
        {
            return Unknown();
        }

        // Properties are read defensively exactly as the released bridge does, so a provider
        // that cannot report one of them still reports the toggle that happened.
        var info = ElementCommands.BuildElementInfo(element, includePatterns: false);
        info["toggled"] = true;
        info["newState"] = newState;
        return Succeeded(info);
    }

    /// <summary>
    /// The released <c>ui_set_value</c>: read the element's own Minimum and Maximum,
    /// answer an out-of-range request as data without calling the provider, and otherwise
    /// read the value the provider reports after the call.
    ///
    /// All three reads happen before the single dispatch, so a failed bound or value read
    /// is a refusal and never a partly applied write. Afterwards the provider's value is
    /// read again: a value equal to the request confirms it, a value that moved but equals
    /// neither the request nor the pre-call value is a control that snapped to its own
    /// step (a real range control does), and a value that did not move while the request
    /// asked for a different one is an unconfirmed write — reported unknown, never as the
    /// applied value.
    /// </summary>
    private JsonObject SetValue(AutomationElement element)
    {
        if (!element.Patterns.RangeValue.TryGetPattern(out var pattern))
            return Unsupported(element);

        var automationId = _request.AutomationId ?? string.Empty;
        double minimum, maximum, previous;
        try
        {
            minimum = pattern.Minimum.Value;
            maximum = pattern.Maximum.Value;
            previous = pattern.Value.Value;
        }
        catch (Exception)
        {
            // Nothing was written: the bounds and value the release compares were unreadable.
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }

        var requested = _request.Value ?? double.NaN;
        if (!double.IsFinite(requested))
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        if (requested < minimum || requested > maximum)
            return Succeeded(NativeUiActionContract.OutOfRangePayload(automationId, requested, minimum, maximum));

        try
        {
            pattern.SetValue(requested);
        }
        catch (Exception)
        {
            return Unknown();
        }

        double applied;
        try
        {
            applied = pattern.Value.Value;
        }
        catch (Exception)
        {
            return Unknown();
        }

        if (!double.IsFinite(applied) || applied < minimum || applied > maximum)
            return Unknown();
        // An unchanged value cannot evidence the write unless the request already matched
        // it; a moved value is the provider's own answer and is reported as observed.
        if (SameValue(applied, previous) && !SameValue(applied, requested))
            return Unknown();

        return Succeeded(NativeUiActionContract.SetValuePayload(automationId, applied, minimum, maximum));
    }

    /// <summary>
    /// Whether two provider values are the same reading. Equality of the parsed doubles is
    /// the only comparison the provider's own precision supports, so a value that moved
    /// by any amount is treated as moved.
    /// </summary>
    private static bool SameValue(double left, double right) => left == right;

    /// <summary>
    /// The released <c>ui_select_items</c> over SelectionItemPattern. The released bridge
    /// falls back to Ctrl+Click for an item without that pattern; this route does not,
    /// because physical input is never used — such a request reports the released
    /// "no selectable items" refusal instead of clicking, and nothing is selected.
    ///
    /// The item list is read through the released <c>SelectionTargets</c> priority, so the
    /// indices name the same rows the release would. After the calls each applied index is
    /// read back through its own pattern: an index the provider does not report as selected
    /// leaves the whole outcome unconfirmed, never claimed.
    /// </summary>
    private JsonObject SelectItems(AutomationElement container)
    {
        var automationId = _request.AutomationId ?? string.Empty;
        var requested = _request.Indices ?? [];
        var mode = _request.Mode ?? NativeUiActionContract.ReplaceMode;

        var targets = SelectionTargets(container, _process.Id, _hwnd);
        if (targets.Count == 0)
            return Unsupported(container);

        foreach (var index in requested)
        {
            if (index >= targets.Count)
            {
                // The released bridge raises this for the first index past the end, before
                // anything is selected, so this is a refusal and not an applied change.
                return Refused(NativeUiActionContract.RefusedInvalidArguments);
            }
        }

        var applied = NativeUiActionContract.AppliedIndices(requested);
        var isFirst = true;
        foreach (var index in applied)
        {
            if (!targets[index].Patterns.SelectionItem.TryGetPattern(out var pattern))
                return Refused(NativeUiActionContract.RefusedPatternUnsupported);
            try
            {
                if (isFirst && mode == NativeUiActionContract.ReplaceMode)
                    pattern.Select();
                else
                    pattern.AddToSelection();
            }
            catch (Exception)
            {
                // A provider call that threw may have selected earlier items already.
                return Unknown();
            }

            isFirst = false;
        }

        foreach (var index in applied)
        {
            bool selected;
            try
            {
                if (!targets[index].Patterns.SelectionItem.TryGetPattern(out var pattern))
                    return Unknown();
                selected = pattern.IsSelected.Value;
            }
            catch (Exception)
            {
                return Unknown();
            }

            if (!selected)
                return Unknown();
        }

        return Succeeded(NativeUiActionContract.SelectItemsPayload(
            automationId, applied, mode, NativeUiActionContract.SelectionMethod));
    }

    /// <summary>
    /// The released <c>SelectionTargets</c> order: selectable rows first (DataItem, Custom,
    /// ListItem), then any selectable child, then row-like descendants, then every child.
    /// Each candidate must belong to the bound process and the bound root window, so a
    /// selector can never reach another window's items.
    /// </summary>
    private static List<AutomationElement> SelectionTargets(AutomationElement container, int pid, IntPtr hwnd)
    {
        bool Bound(AutomationElement element) => HoldsBoundProcess(element, pid, hwnd);

        var rows = Children(container).Where(child => IsRowLike(child) && Bound(child)).ToList();
        if (rows.Count > 0)
            return rows;

        var selectable = Children(container)
            .Where(child => Bound(child) && child.Patterns.SelectionItem.TryGetPattern(out _))
            .ToList();
        if (selectable.Count > 0)
            return selectable;

        var descendants = Descendants(container).Where(child => IsRowLike(child) && Bound(child)).ToList();
        return descendants.Count > 0 ? descendants : Children(container).Where(Bound).ToList();
    }

    private static bool IsRowLike(AutomationElement element)
    {
        var controlType = element.ControlType;
        return controlType == ControlType.DataItem || controlType == ControlType.Custom ||
            controlType == ControlType.ListItem;
    }

    private static List<AutomationElement> Children(AutomationElement element)
    {
        try
        {
            return [.. element.FindAllChildren()];
        }
        catch (Exception)
        {
            return [];
        }
    }

    private static List<AutomationElement> Descendants(AutomationElement element)
    {
        try
        {
            return [.. element.FindAllDescendants()];
        }
        catch (Exception)
        {
            return [];
        }
    }

    /// <summary>
    /// The released expand/collapse: an element already in the requested state is answered
    /// without a provider call, so <c>was_already</c> is the read truth rather than an
    /// inference. The released payload carries the requested <c>automation_id</c>.
    /// </summary>
    private JsonObject ExpandCollapse(AutomationElement element)
    {
        if (!element.Patterns.ExpandCollapse.TryGetPattern(out var pattern))
            return Unsupported(element);

        bool already;
        try
        {
            already = NativeUiActionContract.AlreadySatisfied(_kind, (int)pattern.ExpandCollapseState.Value);
        }
        catch (Exception)
        {
            // The state was never read, so nothing has been dispatched.
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }

        if (!already)
        {
            try
            {
                if (_kind == UiActionKind.Expand)
                    pattern.Expand();
                else
                    pattern.Collapse();
            }
            catch (Exception)
            {
                return Unknown();
            }
        }

        var automationId = _request.AutomationId ?? string.Empty;
        var payload = _kind == UiActionKind.Expand
            ? NativeUiActionContract.ExpandPayload(automationId, already)
            : NativeUiActionContract.CollapsePayload(automationId, already);
        return Succeeded(payload);
    }

    /// <summary>
    /// The released element resolution of one action, bounded to the bound process's own
    /// windows. <c>ui_toggle</c> runs the released cascade; the two ExpandCollapse actions
    /// resolve their exact <c>automation_id</c> in the bound main window, as the released
    /// bridge does, and report the released not-found text for a miss.
    /// </summary>
    private static Resolution Resolve(
        UiActionKind kind, AutomationElement main, UiActionRequest request, int pid, IntPtr hwnd,
        List<AutomationElement> windows, UIA3Automation automation)
    {
        try
        {
            if (kind == UiActionKind.Toggle)
                return ResolveToggle(main, request, pid, hwnd, windows, automation);
            return ResolveAutomationId(main, request, pid);
        }
        catch (ExactAutomationIdMismatchException error)
        {
            // The released bridge answers this as data and the action never ran.
            return Resolution.Blocked(error.Payload);
        }
        catch (ArgumentException error)
        {
            // A control type the released parser does not know is raised, not resolved.
            return Resolution.Raised(error.Message);
        }
        catch (InvalidOperationException error)
        {
            return Resolution.Raised(error.Message);
        }
        catch (Exception)
        {
            return Resolution.Unreadable();
        }
    }

    private static Resolution ResolveToggle(
        AutomationElement main, UiActionRequest request, int pid, IntPtr hwnd, List<AutomationElement> windows,
        UIA3Automation automation)
    {
        var scope = main;
        if (!string.IsNullOrWhiteSpace(request.RootId))
        {
            var root = ResolveScopedRoot(windows, request.RootId, pid, hwnd);
            if (root.Status != ResolutionStatus.Resolved)
                return root;
            scope = root.Element!;
        }

        var paramsNode = new JsonObject
        {
            ["automationId"] = request.AutomationId,
            ["name"] = request.Name,
            ["controlType"] = request.ControlType,
            ["xpath"] = request.XPath,
        };
        // The released toggle runs its cascade in strict AutomationId mode, so an
        // automation_id that resolves nothing is the released BLOCKED payload.
        var element = ElementCommands.FindElementCascade(scope, paramsNode, automation, strictAutomationId: true);
        if (!HoldsBoundProcess(element, pid, hwnd))
            return Resolution.Unreadable();
        return Resolution.Resolved(element);
    }

    /// <summary>
    /// The released resolution of the three automation-id-only actions: the exact id is
    /// looked up in the bound main window, and a miss is the released raised text for that
    /// action. The element must belong to the bound process and to the bound root window.
    /// </summary>
    private static Resolution ResolveAutomationId(AutomationElement main, UiActionRequest request, int pid)
    {
        var automationId = request.AutomationId ?? string.Empty;
        var element = main.FindFirstDescendant(new ConditionFactory(main.Automation.PropertyLibrary)
            .ByAutomationId(automationId));
        if (element is null || !HoldsBoundProcess(element, pid, ElementCommands.SafeHandle(main)))
        {
            // The released bridge raises this text for a miss and publishes no action.
            return Resolution.Raised(NativeUiActionContract.MissingAutomationIdText(automationId));
        }

        return Resolution.Resolved(element);
    }

    /// <summary>
    /// The released <c>root_id</c> scope: a top-level window of the bound process that
    /// matches by AutomationId or name, else one descendant AutomationId unique across the
    /// bound windows. Ambiguity and absence are refusals, never a silent first match.
    /// </summary>
    private static Resolution ResolveScopedRoot(List<AutomationElement> windows, string rootId, int pid, IntPtr hwnd)
    {
        var windowMatches = windows.Where(window => MatchesWindowIdentity(window, rootId)).ToList();
        if (windowMatches.Count == 1)
            return Resolution.Resolved(windowMatches[0]);
        if (windowMatches.Count > 1)
            return Resolution.Raised($"Ambiguous root '{rootId}': {windowMatches.Count} top-level windows match. " +
                "Use set_active_window with a more specific criterion, or pass rootAutomationId as the unique " +
                "AutomationId.");

        var conditions = new ConditionFactory(windows[0].Automation.PropertyLibrary).ByAutomationId(rootId);
        var descendantMatches = new List<AutomationElement>();
        foreach (var window in windows)
        {
            var descendant = window.FindFirstDescendant(conditions);
            if (descendant is not null && HoldsBoundProcess(descendant, pid, hwnd))
                descendantMatches.Add(descendant);
        }

        // The released scoped lookup raises for both an absent and an ambiguous root.
        return descendantMatches.Count switch
        {
            1 => Resolution.Resolved(descendantMatches[0]),
            0 => Resolution.Raised($"Root element not found: '{rootId}'. Use get_tree to verify the element " +
                "exists or use set_active_window to target a top-level window by name."),
            _ => Resolution.Raised($"Ambiguous rootAutomationId '{rootId}': found in {descendantMatches.Count} " +
                "windows. Use set_active_window to target a specific top-level window first, " +
                "then pass rootAutomationId without ambiguity."),
        };
    }

    private static bool MatchesWindowIdentity(AutomationElement window, string rootId)
    {
        try
        {
            if (window.Properties.AutomationId.IsSupported && window.Properties.AutomationId.Value == rootId)
                return true;
        }
        catch (Exception)
        {
            // An unread identity is not a match.
        }

        try
        {
            return window.Properties.Name.IsSupported && window.Properties.Name.Value == rootId;
        }
        catch (Exception)
        {
            return false;
        }
    }

    /// <summary>
    /// The released pre-dispatch refusal for an element without the action's pattern. The
    /// element row is read defensively because the released message is built from it.
    /// </summary>
    private JsonObject Unsupported(AutomationElement element)
    {
        var patterns = new List<string>();
        try
        {
            foreach (var pattern in element.GetSupportedPatterns())
                patterns.Add(pattern.Name);
        }
        catch (Exception)
        {
            // A provider that cannot enumerate its patterns still reports the refusal.
        }

        return new JsonObject
        {
            ["status"] = "failed",
            ["message"] = NativeUiActionContract.UnsupportedPatternText(
                _kind, _request.AutomationId ?? string.Empty, SafeControlType(element), SafeName(element), patterns),
        };
    }

    /// <summary>
    /// The two identity facts an action depends on: the element belongs to the bound
    /// process and to the bound root window, and it is still the element whose runtime
    /// identity prepare captured.
    /// </summary>
    private static bool ElementHolds(
        AutomationElement root, AutomationElement element, int pid, IntPtr hwnd,
        int[] rootRuntimeId, int[] elementRuntimeId)
    {
        if (!NativeUiInvokeCommand.IsRootBound(root, pid, hwnd) ||
            !NativeUiInvokeCommand.ReadRuntimeId(root).SequenceEqual(rootRuntimeId) ||
            !NativeUiInvokeCommand.ReadRuntimeId(element).SequenceEqual(elementRuntimeId))
        {
            return false;
        }

        return HoldsBoundProcess(element, pid, hwnd);
    }

    private static bool HoldsBoundProcess(AutomationElement element, int pid, IntPtr hwnd)
    {
        try
        {
            return element.Properties.ProcessId.IsSupported && element.Properties.ProcessId.Value == pid &&
                ElementCommands.TryResolveOwningTopLevelHwnd(element, new[] { hwnd }, out var owning) && owning == hwnd;
        }
        catch (Exception)
        {
            return false;
        }
    }

    private static string SafeName(AutomationElement element)
    {
        try { return element.Name ?? string.Empty; }
        catch (Exception) { return string.Empty; }
    }

    private static string SafeControlType(AutomationElement element)
    {
        try { return element.ControlType.ToString(); }
        catch (Exception) { return "?"; }
    }

    /// <summary>
    /// The action expectation names the bound incarnation and window the host already
    /// holds. It never carries a runtime identity, because an action has no prior
    /// selection: the element is resolved here, and the commit frame is authorized against
    /// the identity prepare captured.
    /// </summary>
    private static bool IsExpectation(JsonNode? node) => node is JsonObject expected && expected.Count == 2 &&
        expected.All(property => property.Key is "processIdentity" or "hwnd") &&
        !string.IsNullOrWhiteSpace(ReadString(expected, "processIdentity")) &&
        IsPositiveInteger(ReadString(expected, "hwnd"));

    private static bool IsPositiveInteger(string? text) =>
        long.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out var value) && value > 0;

    private static bool IsRuntimeId(JsonNode? node) => node is JsonArray { Count: >= 1 and <= 64 } values &&
        values.All(value => value is JsonValue number && number.TryGetValue<int>(out _));

    private static bool RuntimeIdMatches(JsonNode? node, int[] runtimeId) => node is JsonArray values &&
        values.Count == runtimeId.Length && values.Select(value => value!.GetValue<int>()).SequenceEqual(runtimeId);

    private static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    private static JsonObject Unknown() => new() { ["status"] = "unknown" };

    private static JsonObject Succeeded(JsonObject result) => new() { ["status"] = "succeeded", ["result"] = result };

    private static string? ReadString(JsonObject source, string name) =>
        source[name] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private enum ResolutionStatus
    {
        Resolved,

        /// <summary>The released cascade returned a data payload and ran nothing.</summary>
        Blocked,
        /// <summary>The released backend raised this text; the tool surfaces it as an error.</summary>
        Raised,
        Unreadable,
    }

    private readonly record struct Resolution(ResolutionStatus Status, AutomationElement? Element, JsonObject? Payload, string? Message)
    {
        internal static Resolution Resolved(AutomationElement element) =>
            new(ResolutionStatus.Resolved, element, null, null);

        internal static Resolution Blocked(JsonObject payload) =>
            new(ResolutionStatus.Blocked, null, payload, null);

        internal static Resolution Raised(string message) =>
            new(ResolutionStatus.Raised, null, null, message);

        internal static Resolution Unreadable() => new(ResolutionStatus.Unreadable, null, null, null);
    }
}
