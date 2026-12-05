using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// The pattern actions on the bridge-less route. This file is separate from the read
/// path on purpose: <see cref="Observe"/> still never issues an action, and every
/// dispatch lives here behind a prepared, individually authorized target.
///
/// The released pywinauto profile is asymmetric and this route follows it exactly:
/// <c>ui_toggle</c> is implemented there through <c>IFaceToggle</c>, so it is implemented
/// here through <c>IUIAutomationTogglePattern</c>; <c>ui_expand</c> and <c>ui_collapse</c>
/// answer <c>{unsupported: True, reason}</c> there, so they keep that refusal here instead
/// of inventing a capability the release does not have. No click, focus, keyboard or
/// pointer input is used anywhere.
/// </summary>
internal static partial class NativeUiFallbackReader
{
    /// <summary>
    /// Resolves one action's target inside the retained selected root and returns the
    /// released outcome: a prepared element (still undischarged), the released blocked
    /// selector payload, the released not-found or ambiguous text, or the released
    /// unsupported answer for an ExpandCollapse action.
    /// </summary>
    internal static JsonObject PrepareAction(
        CUIAutomation8Class automation, IUIAutomationElement top, NativeUiFallbackLaunch launch,
        JsonObject selector, UiActionKind kind, out IUIAutomationElement? element, out int[] elementRuntimeId)
    {
        element = null;
        elementRuntimeId = [];

        if (!NativeUiActionContract.TryReadSelector(kind, selector, out var request))
            return RefusedAction(NativeUiActionContract.RefusedInvalidArguments);

        // The released backend refuses both ExpandCollapse actions and every range write
        // before any lookup: each pattern it would need belongs to the bridge profile only.
        // The released tool wrapper turns that answer into an error whose text is the
        // reason, so each action keeps its own sentence.
        if (kind == UiActionKind.SetValue)
            return ActionError(NativeUiActionContract.SetValueUnsupportedReason);
        if (kind != UiActionKind.Toggle)
            return RefusedAction(NativeUiActionContract.RefusedUnsupported);

        if (!string.IsNullOrEmpty(request.XPath))
            return ActionError(NativeUiActionContract.FallbackXPathToggleReason);
        if (!NativeUiActionContract.HasCriterion(request))
            return ActionError(NativeUiActionContract.EmptyCriteriaReason);

        var envelope = new NativeUiFallbackEnvelope(
            NativeUiActionContract.Tool(kind), launch.ProcessIdentity, launch.RootHwnd, launch.ProcessId, selector, null);
        var window = new JsonObject();
        var resolved = Resolve(automation, top, launch, envelope, window, request.RootId, request.AutomationId,
            request.Name, request.ControlType);

        var criteria = NativeUiFallbackDiscovery.CriteriaText(request.AutomationId, request.Name, request.ControlType);
        if (resolved.Outcome != SearchOutcome.Unique)
        {
            var reason = resolved.Outcome == SearchOutcome.Ambiguous
                ? NativeUiFallbackDiscovery.AmbiguousReason(criteria, resolved.Matches)
                : NativeUiFallbackDiscovery.NotFoundReason(criteria);
            return ActionError(reason);
        }

        var candidate = resolved.Element!;
        var automationId = ReadString(candidate, UiaAutomationId);
        if (!string.IsNullOrEmpty(request.AutomationId) &&
            !StringComparer.Ordinal.Equals(automationId, request.AutomationId))
        {
            // The released backend answers a resolved element with another AutomationId
            // with this BLOCKED payload and toggles nothing.
            return new JsonObject
            {
                ["status"] = "blocked",
                ["result"] = NativeUiActionContract.FallbackMismatch(
                    request, new UiActionIdentity(automationId, ReadString(candidate, UiaName),
                        ControlTypeName(ReadInt(candidate, UiaControlType)))),
            };
        }

        if (!ReadTogglePattern(candidate, out var pattern))
        {
            return ActionError(NativeUiActionContract.FallbackUnsupportedToggleText(
                ControlTypeName(ReadInt(candidate, UiaControlType))));
        }

        var runtimeId = ReadRuntimeId(candidate);
        if (runtimeId is not { Length: > 0 })
            return RefusedAction(NativeUiActionContract.RefusedSelectionUnreadable);
        element = candidate;
        elementRuntimeId = runtimeId;
        return new JsonObject
        {
            ["status"] = "ready",
            ["elementRuntimeId"] = new JsonArray(runtimeId.Select(value => (JsonNode)JsonValue.Create(value)!).ToArray()),
        };
    }

    /// <summary>
    /// The one dispatch of a prepared action. The element is resolved again and must
    /// still be the one prepare captured; a provider call that throws after it started is
    /// reported as unknown, never as a refusal.
    /// </summary>
    internal static JsonObject ExecuteAction(
        CUIAutomation8Class automation, IUIAutomationElement top, NativeUiFallbackLaunch launch,
        JsonObject selector, UiActionKind kind, IReadOnlyList<int> preparedRuntimeId, Func<bool> current)
    {
        if (kind != UiActionKind.Toggle)
            return RefusedAction(NativeUiActionContract.RefusedUnsupported);
        if (!NativeUiActionContract.TryReadSelector(kind, selector, out var request))
            return RefusedAction(NativeUiActionContract.RefusedInvalidArguments);

        var envelope = new NativeUiFallbackEnvelope(
            NativeUiActionContract.Tool(kind), launch.ProcessIdentity, launch.RootHwnd, launch.ProcessId, selector, null);
        var resolved = Resolve(automation, top, launch, envelope, new JsonObject(), request.RootId,
            request.AutomationId, request.Name, request.ControlType);
        if (resolved.Outcome != SearchOutcome.Unique)
            return RefusedAction(NativeUiActionContract.RefusedTargetChanged);

        var element = resolved.Element!;
        var runtimeId = ReadRuntimeId(element);
        if (runtimeId is null || !runtimeId.AsSpan().SequenceEqual(preparedRuntimeId.ToArray()))
            return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        if (!ReadTogglePattern(element, out var pattern))
            return ActionError(NativeUiActionContract.FallbackUnsupportedToggleText(
                ControlTypeName(ReadInt(element, UiaControlType))));

        if (!current()) return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        string state;
        try
        {
            pattern!.Toggle();
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return new JsonObject { ["status"] = "unknown" };
        }

        try
        {
            state = NativeUiActionContract.ToggleStateName((int)pattern!.CurrentToggleState);
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return new JsonObject { ["status"] = "unknown" };
        }

        return new JsonObject
        {
            ["status"] = "succeeded",
            ["result"] = NativeUiActionContract.FallbackTogglePayload(
                ReadString(element, UiaAutomationId), ReadString(element, UiaName),
                ControlTypeName(ReadInt(element, UiaControlType)), state),
        };
    }

    /// <summary>
    /// The element's toggle pattern, or <c>false</c> when the provider does not offer it.
    /// A provider that cannot answer the question is not treated as offering the pattern.
    /// </summary>
    private static bool ReadTogglePattern(IUIAutomationElement element, out IUIAutomationTogglePattern? pattern)
    {
        pattern = null;
        try
        {
            return element.GetCurrentPattern(UIA_PatternIds.UIA_TogglePatternId) is IUIAutomationTogglePattern found &&
                   (pattern = found) is not null;
        }
        catch (COMException)
        {
            return false;
        }
    }

    private static JsonObject ActionError(string message) => new() { ["status"] = "failed", ["message"] = message };

    private static JsonObject RefusedAction(string code) => NativeUiActionTransport.Refused(code);

    private static List<IUIAutomationElement> ContentChildren(ReadContext context, IUIAutomationElement element)
    {
        var result = new List<IUIAutomationElement>();
        var children = context.Children(element);
        for (var index = 0; index < children.Length; index++)
        {
            var child = context.ElementAt(children, index);
            if (context.Classify(child) == ElementScope.Content)
                result.Add(child);
        }

        return result;
    }

    private static bool ReadSelectionItem(IUIAutomationElement element, out IUIAutomationSelectionItemPattern? pattern)
    {
        pattern = null;
        try
        {
            return element.GetCurrentPattern(UIA_PatternIds.UIA_SelectionItemPatternId)
                       is IUIAutomationSelectionItemPattern found && (pattern = found) is not null;
        }
        catch (COMException)
        {
            return false;
        }
    }
}
