using System.Diagnostics;
using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// One already-authorized pattern action on one element of the bound process. The shape is
/// the invoke command's: <see cref="Prepare"/> may read the target and the element but never
/// dispatches, <see cref="Execute"/> runs at most once, and the element is re-verified
/// against its runtime identity immediately before the provider call.
///
/// Only three provider operations exist here — <c>TogglePattern.Toggle</c>,
/// <c>ExpandCollapsePattern.Expand</c> and <c>ExpandCollapsePattern.Collapse</c>. There is no
/// click, no focus change, no keyboard or pointer input, and no retry: a provider call that
/// throws has already been dispatched and is reported as unknown.
/// </summary>
internal sealed class NativeUiActionCommand : IDisposable
{
    private const int MaximumNodes = 4_096;
    private readonly Process _process;
    private readonly string _processIdentity;
    private readonly IntPtr _hwnd;
    private readonly string _automationId;
    private readonly UiActionKind _kind;
    private readonly UIA3Automation _automation;
    private readonly int[] _rootRuntimeId;
    private readonly int[] _elementRuntimeId;
    private int _commitStarted;

    private NativeUiActionCommand(
        Process process, string processIdentity, IntPtr hwnd, string automationId, UiActionKind kind,
        UIA3Automation automation, int[] rootRuntimeId, int[] elementRuntimeId)
    {
        _process = process;
        _processIdentity = processIdentity;
        _hwnd = hwnd;
        _automationId = automationId;
        _kind = kind;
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
                "processIdentity" or "hwnd" or "automationId" or "expectedTarget")) ||
            ReadString(request, "operation") != NativeUiActionContract.OperationPrepare ||
            !NativeUiActionContract.TryParseKind(ReadString(request, "action"), out var kind) ||
            (hasExpected && !IsExpectation(expectedNode)) ||
            request["processId"] is not JsonValue pidValue || !pidValue.TryGetValue<int>(out var pid) || pid != boundProcessId ||
            ReadString(request, "processIdentity") is not { Length: > 0 } identity ||
            request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) || hwnd == 0 ||
            ReadString(request, "automationId") is not { } automationId || !ElementCommands.IsValidGuardedSelectorText(automationId))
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
            var root = automation.FromHandle(handle);
            if (!NativeUiInvokeCommand.IsRootBound(root, pid, handle))
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var expected = expectedNode as JsonObject;
            var rootId = NativeUiInvokeCommand.ReadRuntimeId(root);
            if (expected is not null &&
                (ReadString(expected, "processIdentity") != identity ||
                 ReadString(expected, "hwnd") != hwnd.ToString(CultureInfo.InvariantCulture) ||
                 !RuntimeIdMatches(expected["rootRuntimeId"], rootId)))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            var resolution = ElementCommands.ResolveUniqueBoundElement(
                root, new JsonObject { ["automationId"] = automationId }, pid, MaximumNodes,
                requireReadableAutomationId: true);
            if (resolution.Outcome != GuardedSelectorOutcome.Unique)
                return SelectorRefusal(resolution.Outcome);
            var element = resolution.Element!;
            var elementId = NativeUiInvokeCommand.ReadRuntimeId(element);
            if (expected is not null && !RuntimeIdMatches(expected["elementRuntimeId"], elementId))
                return Refused(NativeUiActionContract.RefusedTargetChanged);

            if (!SupportsPattern(element, kind))
                return Unsupported(kind, automationId, element);

            // Re-read every identity after the pattern probe so the command carries a target
            // that was still the same element twice in a row.
            if (!ElementHolds(root, element, pid, handle, automationId, rootId, elementId) ||
                !NativeUiInvokeCommand.IsTargetCurrent(process, identity, handle))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            command = new NativeUiActionCommand(process, identity, handle, automationId, kind, automation, rootId, elementId);
            process = null;
            return new JsonObject { ["status"] = "ready" };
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

    internal JsonObject Execute()
    {
        if (Interlocked.Exchange(ref _commitStarted, 1) != 0)
            return new JsonObject { ["status"] = "unknown" };
        try
        {
            if (!NativeUiInvokeCommand.IsTargetCurrent(_process, _processIdentity, _hwnd))
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var root = _automation.FromHandle(_hwnd);
            if (!NativeUiInvokeCommand.IsRootBound(root, _process.Id, _hwnd) ||
                !NativeUiInvokeCommand.ReadRuntimeId(root).SequenceEqual(_rootRuntimeId))
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            var resolution = ElementCommands.ResolveUniqueBoundElement(
                root, new JsonObject { ["automationId"] = _automationId }, _process.Id, MaximumNodes,
                requireReadableAutomationId: true);
            if (resolution.Outcome != GuardedSelectorOutcome.Unique)
                return SelectorRefusal(resolution.Outcome);
            var element = resolution.Element!;
            if (!ElementHolds(root, element, _process.Id, _hwnd, _automationId, _rootRuntimeId, _elementRuntimeId) ||
                !NativeUiInvokeCommand.IsTargetCurrent(_process, _processIdentity, _hwnd))
            {
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }

            return _kind switch
            {
                UiActionKind.Toggle => Toggle(element),
                _ => ExpandCollapse(element),
            };
        }
        catch (Exception)
        {
            return Refused(NativeUiActionContract.RefusedSelectionUnreadable);
        }
    }

    public void Dispose() => _process.Dispose();

    /// <summary>
    /// The released toggle: dispatch <c>TogglePattern.Toggle</c> once, then read the state the
    /// provider now reports. A state read that fails after the call cannot be told apart from
    /// a state the provider never applied, so it is reported as unknown, never as a refusal.
    /// </summary>
    private JsonObject Toggle(AutomationElement element)
    {
        if (!element.Patterns.Toggle.TryGetPattern(out var pattern))
            return Unsupported(_kind, _automationId, element);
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
        return new JsonObject { ["status"] = "succeeded", ["result"] = info };
    }

    /// <summary>
    /// The released expand/collapse: an element already in the requested state is answered
    /// without a provider call, so <c>was_already</c> is the truth rather than an inference.
    /// </summary>
    private JsonObject ExpandCollapse(AutomationElement element)
    {
        if (!element.Patterns.ExpandCollapse.TryGetPattern(out var pattern))
            return Unsupported(_kind, _automationId, element);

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

        var payload = _kind == UiActionKind.Expand
            ? NativeUiActionContract.ExpandPayload(_automationId, already)
            : NativeUiActionContract.CollapsePayload(_automationId, already);
        return new JsonObject { ["status"] = "succeeded", ["result"] = payload };
    }

    private static bool SupportsPattern(AutomationElement element, UiActionKind kind)
    {
        try
        {
            return kind == UiActionKind.Toggle
                ? element.Patterns.Toggle.TryGetPattern(out _)
                : element.Patterns.ExpandCollapse.TryGetPattern(out _);
        }
        catch (Exception)
        {
            return false;
        }
    }

    /// <summary>
    /// The released pre-dispatch refusal for an element without the action's pattern. The
    /// element row is read defensively because the release builds the message from it.
    /// </summary>
    private static JsonObject Unsupported(UiActionKind kind, string automationId, AutomationElement element)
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

        var text = NativeUiActionContract.UnsupportedPatternText(
            kind, automationId, SafeControlType(element), SafeName(element), patterns);
        return new JsonObject
        {
            ["status"] = "refused",
            ["code"] = NativeUiActionContract.RefusedPatternUnsupported,
            ["message"] = text,
        };
    }

    private static string SafeName(AutomationElement element)
    {
        try { return element.Name ?? ""; }
        catch (Exception) { return ""; }
    }

    private static string SafeControlType(AutomationElement element)
    {
        try { return element.ControlType.ToString(); }
        catch (Exception) { return "?"; }
    }

    private static bool ElementHolds(
        AutomationElement root, AutomationElement element, int pid, IntPtr hwnd, string automationId,
        int[] rootRuntimeId, int[] elementRuntimeId)
    {
        if (!NativeUiInvokeCommand.IsRootBound(root, pid, hwnd) ||
            !NativeUiInvokeCommand.ReadRuntimeId(root).SequenceEqual(rootRuntimeId) ||
            !NativeUiInvokeCommand.ReadRuntimeId(element).SequenceEqual(elementRuntimeId))
        {
            return false;
        }

        return element.Properties.ProcessId.IsSupported && element.Properties.ProcessId.Value == pid &&
            element.Properties.AutomationId.IsSupported &&
            StringComparer.Ordinal.Equals(element.Properties.AutomationId.Value, automationId) &&
            ElementCommands.TryResolveOwningTopLevelHwnd(element, new[] { hwnd }, out var owning) && owning == hwnd;
    }

    private static bool IsExpectation(JsonNode? node) => node is JsonObject expected && expected.Count == 4 &&
        expected.All(property => property.Key is "processIdentity" or "hwnd" or "rootRuntimeId" or "elementRuntimeId") &&
        !string.IsNullOrWhiteSpace(ReadString(expected, "processIdentity")) &&
        !string.IsNullOrWhiteSpace(ReadString(expected, "hwnd")) &&
        IsRuntimeId(expected["rootRuntimeId"]) && IsRuntimeId(expected["elementRuntimeId"]);

    private static bool IsRuntimeId(JsonNode? node) => node is JsonArray { Count: >= 1 and <= 64 } values &&
        values.All(value => value is JsonValue number && number.TryGetValue<int>(out _));

    private static bool RuntimeIdMatches(JsonNode? node, int[] runtimeId) => node is JsonArray values &&
        values.Count == runtimeId.Length && values.Select(value => value!.GetValue<int>()).SequenceEqual(runtimeId);

    private static JsonObject SelectorRefusal(GuardedSelectorOutcome outcome) => Refused(outcome switch
    {
        GuardedSelectorOutcome.Missing => NativeUiActionContract.RefusedNotFound,
        GuardedSelectorOutcome.Ambiguous => NativeUiActionContract.RefusedAmbiguous,
        _ => NativeUiActionContract.RefusedSelectionUnreadable,
    });

    private static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    private static JsonObject Unknown() => new() { ["status"] = "unknown" };

    private static string? ReadString(JsonObject source, string name) =>
        source[name] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
