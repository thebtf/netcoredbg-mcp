using System.Diagnostics;
using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

internal sealed class NativeUiInvokeCommand : IDisposable
{
    private const int MaximumNodes = 4_096;
    private readonly Process _process;
    private readonly string _processIdentity;
    private readonly IntPtr _hwnd;
    private readonly string _automationId;
    private readonly UIA3Automation _automation;
    private readonly int[] _rootRuntimeId;
    private readonly int[] _elementRuntimeId;
    private readonly SelectionMode _selectionMode;
    private readonly JsonObject? _namedSelector;
    private int _commitStarted;

    private enum SelectionMode { Legacy, StrictId, Observed, LegacyExact }

    private NativeUiInvokeCommand(
        Process process, string processIdentity, IntPtr hwnd, string automationId, UIA3Automation automation,
        int[] rootRuntimeId, int[] elementRuntimeId, SelectionMode selectionMode, JsonObject? namedSelector)
    {
        _process = process;
        _processIdentity = processIdentity;
        _hwnd = hwnd;
        _automationId = automationId;
        _automation = automation;
        _rootRuntimeId = rootRuntimeId;
        _elementRuntimeId = elementRuntimeId;
        _selectionMode = selectionMode;
        _namedSelector = namedSelector;
    }

    internal static JsonObject Prepare(
        JsonObject request, int boundProcessId, UIA3Automation automation, out NativeUiInvokeCommand? command)
    {
        command = null;
        var hasExpected = request.TryGetPropertyValue("expectedTarget", out var expectedNode);
        var operation = ReadString(request, "operation");
        var named = operation == "prepare_legacy_named";
        var namedSelector = request["namedSelector"] as JsonObject;
        var legacyExact = operation == "prepare_legacy_exact";
        var observed = named || legacyExact || operation == "prepare_observed";
        var automationId = ReadString(request, "automationId");
        if (request.Count != (named ? 7 : hasExpected ? 6 : 5) ||
            request.Any(property => property.Key is not ("operation" or "processId" or "processIdentity" or "hwnd" or "automationId" or "expectedTarget" or "namedSelector")) ||
            (hasExpected && !IsExpectation(expectedNode)) ||
            operation is not ("prepare" or "prepare_observed" or "prepare_legacy_named" or "prepare_legacy_exact") || (observed && !hasExpected) ||
            request["processId"] is not JsonValue pidValue || !pidValue.TryGetValue<int>(out var pid) || pid != boundProcessId ||
            ReadString(request, "processIdentity") is not { Length: > 0 } identity ||
            request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) || hwnd == 0 ||
            automationId is null || (named
                ? namedSelector is null || !IsNamedSelector(namedSelector, automationId)
                : request.ContainsKey("namedSelector") || !ElementCommands.IsValidGuardedSelectorText(automationId)))
        {
            return Refused("INVALID_TOOL_ARGUMENTS");
        }
        var selectionMode = legacyExact ? SelectionMode.LegacyExact : observed ? SelectionMode.Observed :
            hasExpected ? SelectionMode.StrictId : SelectionMode.Legacy;

        Process? process = null;
        try
        {
            process = Process.GetProcessById(pid);
            // Keep the actual process handle open, not merely its reusable numeric PID.
            _ = process.SafeHandle;
            var handle = new IntPtr(hwnd);
            if (!IsTargetCurrent(process, identity, handle))
                return Refused(hasExpected ? "UI_INVOKE_TARGET_CHANGED" : "UI_INVOKE_TARGET_UNAVAILABLE");
            var root = automation.FromHandle(handle);
            if (!IsRootBound(root, pid, handle))
                return Refused(hasExpected ? "UI_INVOKE_TARGET_CHANGED" : "UI_INVOKE_TARGET_UNAVAILABLE");
            var expected = expectedNode as JsonObject;
            int[]? rootId = null;
            if (expected is not null)
            {
                rootId = ReadActionRuntimeId(root, selectionMode);
                if (ReadString(expected, "processIdentity") != identity ||
                    ReadString(expected, "hwnd") != hwnd.ToString(CultureInfo.InvariantCulture) ||
                    !RuntimeIdMatches(expected["rootRuntimeId"], rootId))
                    return Refused("UI_INVOKE_TARGET_CHANGED");
            }
            var expectedElementId = observed
                ? ((JsonArray)expected!["elementRuntimeId"]!).Select(value => value!.GetValue<int>()).ToArray()
                : null;
            if (legacyExact)
            {
                // Discovery already proved this ID unique in the owned root. Invoke must prove it again
                // after authorization, including any duplicate added since discovery.
                command = new NativeUiInvokeCommand(process, identity, handle, automationId, automation,
                    rootId!, expectedElementId!, SelectionMode.LegacyExact, null);
                process = null;
                return new JsonObject { ["status"] = "ready" };
            }
            var resolution = Resolve(automation, root, automationId, pid, selectionMode, expectedElementId, handle, namedSelector);
            if (resolution.Outcome != GuardedSelectorOutcome.Unique)
                return SelectorRefusal(resolution.Outcome, selectionMode);
            var element = resolution.Element!;
            if (selectionMode != SelectionMode.Legacy && !HasExpectedAutomationId(element, automationId))
                return Refused("UI_INVOKE_TARGET_CHANGED");
            int[]? elementId = null;
            if (expected is not null)
            {
                elementId = ReadActionRuntimeId(element, selectionMode);
                if (!RuntimeIdMatches(expected["elementRuntimeId"], elementId))
                    return Refused("UI_INVOKE_TARGET_CHANGED");
            }
            if (!element.Patterns.Invoke.TryGetPattern(out _))
                return Refused("UI_INVOKE_PATTERN_UNSUPPORTED");
            rootId ??= ReadActionRuntimeId(root, selectionMode);
            elementId ??= ReadActionRuntimeId(element, selectionMode);
            if (!TargetHoldsAfterProbe(root, element, pid, handle, automationId, rootId, elementId, selectionMode) ||
                !IsTargetCurrent(process, identity, handle))
                return Refused("UI_INVOKE_TARGET_CHANGED");
            command = new NativeUiInvokeCommand(process, identity, handle, automationId, automation, rootId, elementId, selectionMode, namedSelector);
            process = null;
            return new JsonObject { ["status"] = "ready" };
        }
        catch (System.Reflection.AmbiguousMatchException)
        {
            return Refused("UI_INVOKE_NAMED_AMBIGUOUS");
        }
        catch (Exception)
        {
            return Refused("UI_INVOKE_SELECTION_UNREADABLE");
        }
        finally
        {
            process?.Dispose();
        }
    }

    internal JsonObject Invoke()
    {
        if (Interlocked.Exchange(ref _commitStarted, 1) != 0)
            return new JsonObject { ["status"] = "unknown" };
        try
        {
            if (!IsTargetCurrent(_process, _processIdentity, _hwnd))
                return Refused("UI_INVOKE_TARGET_CHANGED");
            var root = _automation.FromHandle(_hwnd);
            if (!IsRootBound(root, _process.Id, _hwnd) || !ReadActionRuntimeId(root, _selectionMode).SequenceEqual(_rootRuntimeId))
                return Refused("UI_INVOKE_TARGET_CHANGED");
            var resolution = Resolve(_automation, root, _automationId, _process.Id, _selectionMode, _elementRuntimeId, _hwnd, _namedSelector);
            if (resolution.Outcome != GuardedSelectorOutcome.Unique)
                return SelectorRefusal(resolution.Outcome, _selectionMode);
            var element = resolution.Element!;
            if (!ReadActionRuntimeId(element, _selectionMode).SequenceEqual(_elementRuntimeId) ||
                (_selectionMode != SelectionMode.Legacy && !HasExpectedAutomationId(element, _automationId)))
                return Refused("UI_INVOKE_TARGET_CHANGED");
            if (!element.Patterns.Invoke.TryGetPattern(out var pattern))
                return Refused("UI_INVOKE_PATTERN_UNSUPPORTED");
            if (!TargetHoldsAfterProbe(root, element, _process.Id, _hwnd, _automationId, _rootRuntimeId, _elementRuntimeId, _selectionMode) ||
                !IsTargetCurrent(_process, _processIdentity, _hwnd))
                return Refused("UI_INVOKE_TARGET_CHANGED");

            // No physical input, input-idle wait, property reads, or retries after this call.
            try
            {
                pattern.Invoke();
                return new JsonObject { ["status"] = "succeeded" };
            }
            catch (Exception)
            {
                return new JsonObject { ["status"] = "unknown" };
            }
        }
        catch (System.Reflection.AmbiguousMatchException)
        {
            return Refused("UI_INVOKE_NAMED_AMBIGUOUS");
        }
        catch (Exception)
        {
            return Refused("UI_INVOKE_SELECTION_UNREADABLE");
        }
    }

    public void Dispose() => _process.Dispose();

    private static GuardedSelectorResolution Resolve(
        UIA3Automation automation, AutomationElement root, string automationId, int pid, SelectionMode mode, int[]? expectedRuntimeId,
        IntPtr hwnd, JsonObject? namedSelector)
    {
        if (namedSelector is not null)
        {
            var element = NativeUiLegacyDiscoveryCommand.ResolveNamedInvoke(automation, root, pid, hwnd, namedSelector);
            return new GuardedSelectorResolution(element is null ? GuardedSelectorOutcome.Missing : GuardedSelectorOutcome.Unique,
                element, element is null ? 0 : 1, null);
        }
        if (mode == SelectionMode.LegacyExact)
        {
            // Re-prove the discovery selector; a raw runtime-ID traversal can visit extra provider projections.
            var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
            return NativeUiLegacyDiscoveryCommand.ResolveOwnedInvokeId(root, pid, windows, automationId);
        }
        if (mode == SelectionMode.Legacy)
            return ElementCommands.ResolveUniqueBoundElement(
                root, new JsonObject { ["automationId"] = automationId }, pid, MaximumNodes, requireReadableAutomationId: true);

        var walker = root.Automation.TreeWalkerFactory.GetRawViewWalker();
        var pending = new Queue<AutomationElement>();
        pending.Enqueue(root);
        var observedSelection = mode == SelectionMode.Observed ? new ObservedIdentitySelection(pid, expectedRuntimeId!) : default;
        AutomationElement? match = null;
        var discovered = 1;
        var unreadableId = false;
        while (pending.Count != 0)
        {
            var current = pending.Dequeue();
            int? processId = current.Properties.ProcessId.TryGetValue(out var observedPid) ? observedPid : null;

            bool matches;
            if (mode == SelectionMode.Observed)
            {
                if (!observedSelection.TryVisit(processId, TryReadSelectionRuntimeId(current), out matches))
                    return observedSelection.Complete(traversalComplete: false) == GuardedSelectorOutcome.Ambiguous
                        ? Ambiguous() : Unreadable(match);
            }
            else if (processId != pid)
                return Unreadable(match);
            else if (!current.Properties.AutomationId.TryGetValue(out var id))
            {
                matches = false;
            }
            else if (id is not null && NativeUiWindowTreeCommand.FitsText(id, 256))
            {
                matches = StringComparer.Ordinal.Equals(id, automationId);
            }
            else
            {
                // Unknown IDs cannot prove uniqueness, but do not erase two known equal IDs.
                unreadableId = true;
                matches = false;
            }
            if (matches)
            {
                if (match is not null)
                    return Ambiguous();
                match = current;
            }

            // Enumerate incrementally; neither a wide nor a deep provider tree is materialized unboundedly.
            var child = walker.GetFirstChild(current);
            while (child is not null)
            {
                if (discovered == MaximumNodes)
                    return Unreadable(match);
                pending.Enqueue(child);
                discovered++;
                child = walker.GetNextSibling(child);
            }
        }
        if (unreadableId)
            return Unreadable(match);
        var outcome = mode == SelectionMode.Observed
            ? observedSelection.Complete(traversalComplete: true)
            : match is null ? GuardedSelectorOutcome.Missing : GuardedSelectorOutcome.Unique;
        return new GuardedSelectorResolution(outcome, match, match is null ? 0 : 1, null);
    }

    private static GuardedSelectorResolution Unreadable(AutomationElement? match) =>
        new(GuardedSelectorOutcome.Unobservable, null, match is null ? 0 : 1, "The complete bounded selection could not be read.");

    private static GuardedSelectorResolution Ambiguous() =>
        new(GuardedSelectorOutcome.Ambiguous, null, 2, "The requested selection is not unique.");

    private static bool TryReadAutomationId(AutomationElement element, out string? id)
    {
        id = null;
        try { return element.Properties.AutomationId.TryGetValue(out id) && id is not null; }
        catch (Exception) { return false; }
    }

    private static bool HasExpectedAutomationId(AutomationElement element, string expectedId)
    {
        if (!TryReadAutomationId(element, out var id))
            throw new InvalidOperationException("The selected element's AutomationId is unreadable.");
        return StringComparer.Ordinal.Equals(id, expectedId);
    }

    private static int[]? TryReadSelectionRuntimeId(AutomationElement element)
    {
        try { return ReadRuntimeId(element); }
        catch (Exception) { return null; }
    }

    internal struct ObservedIdentitySelection
    {
        private readonly int _pid;
        private readonly int[] _expectedRuntimeId;
        private int _visited;
        private bool _matched;
        private GuardedSelectorOutcome? _refusal;

        internal ObservedIdentitySelection(int pid, int[] expectedRuntimeId)
        {
            _pid = pid;
            _expectedRuntimeId = expectedRuntimeId;
            _visited = 0;
            _matched = false;
            _refusal = null;
        }

        internal bool TryVisit(int? processId, int[]? runtimeId, out bool matches)
        {
            matches = false;
            if (_refusal.HasValue)
                return false;
            if (++_visited > MaximumNodes || processId != _pid || runtimeId is not { Length: >= 1 and <= 64 })
            {
                _refusal = GuardedSelectorOutcome.Unobservable;
                return false;
            }
            var isMatch = runtimeId.AsSpan().SequenceEqual(_expectedRuntimeId);
            if (isMatch && _matched)
            {
                _refusal = GuardedSelectorOutcome.Ambiguous;
                return false;
            }
            matches = isMatch;
            _matched |= matches;
            return true;
        }

        internal GuardedSelectorOutcome Complete(bool traversalComplete) => _refusal ??
            (!traversalComplete ? GuardedSelectorOutcome.Unobservable :
             _matched ? GuardedSelectorOutcome.Unique : GuardedSelectorOutcome.Missing);
    }


    private static bool IsNamedSelector(JsonObject args, string observedId) =>
        args.All(pair => pair.Key is "name" or "control_type" or "root_id" or "automation_id" or "xpath") &&
        (observedId == "" ? args["automation_id"] is null && args["xpath"] is null :
            ElementCommands.IsValidGuardedSelectorText(observedId) && (args["automation_id"] is null || ReadString(args, "automation_id") == observedId)) &&
        ReadString(args, "name") is { } name && ElementCommands.IsValidGuardedSelectorText(name);

    private static bool IsExpectation(JsonNode? node) => node is JsonObject expected && expected.Count == 4 &&
        expected.All(property => property.Key is "processIdentity" or "hwnd" or "rootRuntimeId" or "elementRuntimeId") &&
        !string.IsNullOrWhiteSpace(ReadString(expected, "processIdentity")) && !string.IsNullOrWhiteSpace(ReadString(expected, "hwnd")) &&
        IsRuntimeId(expected["rootRuntimeId"]) && IsRuntimeId(expected["elementRuntimeId"]);

    private static bool IsRuntimeId(JsonNode? node) => node is JsonArray { Count: >= 1 and <= 64 } values &&
        values.All(value => value is JsonValue number && number.TryGetValue<int>(out _));

    private static bool RuntimeIdMatches(JsonNode? node, int[] runtimeId) => node is JsonArray values &&
        values.Count == runtimeId.Length && values.Select(value => value!.GetValue<int>()).SequenceEqual(runtimeId);

    internal static bool IsRootBound(AutomationElement root, int pid, IntPtr hwnd) =>
        root.Properties.ProcessId.IsSupported && root.Properties.ProcessId.Value == pid &&
        root.Properties.NativeWindowHandle.IsSupported && root.Properties.NativeWindowHandle.Value == hwnd;

    private static bool TargetHoldsAfterProbe(AutomationElement root, AutomationElement element, int pid, IntPtr hwnd,
        string automationId, int[] rootId, int[] elementId, SelectionMode mode)
    {
        if (mode == SelectionMode.Legacy)
            return IsElementBound(element, pid, hwnd, automationId) && IsRootBound(root, pid, hwnd);

        // Fetch the identity fields together after the pattern probe, never from the discovery snapshot.
        using var activation = NativeUiLegacyDiscoveryCommand.SelectorCache(root).Activate();
        var window = root.FrameworkAutomationElement.GetUpdatedCache();
        if (window is null || !IsRootBound(window, pid, hwnd) || !ReadRuntimeId(window).AsSpan().SequenceEqual(rootId))
            return false;
        var current = element.FrameworkAutomationElement.GetUpdatedCache();
        return current is not null && ReadRuntimeId(current).AsSpan().SequenceEqual(elementId) &&
            IsElementBound(current, pid, hwnd, automationId);
    }

    private static bool IsElementBound(AutomationElement element, int pid, IntPtr hwnd, string automationId) =>
        element.Properties.ProcessId.IsSupported && element.Properties.ProcessId.Value == pid &&
        element.Properties.AutomationId.IsSupported &&
        StringComparer.Ordinal.Equals(element.Properties.AutomationId.Value, automationId) &&
        ElementCommands.TryResolveOwningTopLevelHwnd(element, new[] { hwnd }, out var actualHwnd) && actualHwnd == hwnd;

    internal static int[] ReadRuntimeId(AutomationElement element)
    {
        if (!element.Properties.RuntimeId.IsSupported || element.Properties.RuntimeId.Value is not { Length: >= 1 and <= 64 } runtimeId)
            throw new InvalidOperationException("UIA runtime identity is unavailable.");
        return runtimeId;
    }

    private static int[] ReadActionRuntimeId(AutomationElement element, SelectionMode mode)
    {
        if (mode != SelectionMode.Legacy)
            return ReadRuntimeId(element);
        if (!element.Properties.RuntimeId.IsSupported || element.Properties.RuntimeId.Value is not { Length: > 0 } runtimeId)
            throw new InvalidOperationException("UIA runtime identity is unavailable.");
        return runtimeId;
    }

    internal static bool IsTargetCurrent(Process process, string identity, IntPtr hwnd) =>
        IsProcessWindowCurrent(process, identity, hwnd) && NativeApplicationWindow.Resolve(process) == hwnd;

    internal static bool IsProcessWindowCurrent(Process process, string identity, IntPtr hwnd)
    {
        process.Refresh();
        return !process.HasExited &&
            StringComparer.Ordinal.Equals(identity, string.Concat(
                "process_", process.Id.ToString(CultureInfo.InvariantCulture), "_start_",
                process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture))) &&
            ElementCommands.GetWindowThreadProcessId(hwnd, out var pid) != 0 && pid == (uint)process.Id;
    }

    private static JsonObject SelectorRefusal(GuardedSelectorOutcome outcome, SelectionMode mode) => Refused(outcome switch
    {
        GuardedSelectorOutcome.Missing => mode == SelectionMode.Legacy ? "ELEMENT_NOT_FOUND" : "UI_INVOKE_TARGET_CHANGED",
        GuardedSelectorOutcome.Ambiguous => mode == SelectionMode.LegacyExact ? "UI_INVOKE_NAMED_AMBIGUOUS" : "ELEMENT_AMBIGUOUS",
        _ => "UI_INVOKE_SELECTION_UNREADABLE",
    });

    private static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    private static string? ReadString(JsonObject source, string name) =>
        source[name] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
