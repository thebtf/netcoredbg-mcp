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
    private const int MaximumActionNodes = 4_096;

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
        // reason, so each action keeps its own sentence. Selection is implemented there
        // through SelectionItemPattern, so it continues below.
        if (kind == UiActionKind.SetValue)
            return ActionError(NativeUiActionContract.SetValueUnsupportedReason);
        if (kind == UiActionKind.SelectItems)
            return PrepareSelection(automation, top, launch, selector, out element, out elementRuntimeId);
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
        JsonObject selector, UiActionKind kind, IReadOnlyList<int> preparedRuntimeId)
    {
        if (kind == UiActionKind.SelectItems)
            return ExecuteSelection(automation, top, launch, selector, preparedRuntimeId);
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

    /// <summary>
    /// The released pywinauto profile does serve <c>ui_select_items</c>: it selects each
    /// requested index through <c>SelectionItemPattern</c> and reports what it selected.
    /// Its second strategy — Ctrl+Click on cached rectangles — is physical input, so this
    /// route never takes it: an item without the pattern is the released held refusal and
    /// nothing is clicked.
    ///
    /// Prepare resolves the container inside the retained root and reads its item list once,
    /// so the commit is authorized against the exact container and the index bounds are
    /// checked before any item is touched.
    /// </summary>
    private static JsonObject PrepareSelection(
        CUIAutomation8Class automation, IUIAutomationElement top, NativeUiFallbackLaunch launch,
        JsonObject selector, out IUIAutomationElement? element, out int[] elementRuntimeId)
    {
        element = null;
        elementRuntimeId = [];
        if (!NativeUiActionContract.TryReadSelector(UiActionKind.SelectItems, selector, out var request))
            return RefusedAction(NativeUiActionContract.RefusedInvalidArguments);

        var envelope = new NativeUiFallbackEnvelope(
            NativeUiActionContract.Tool(UiActionKind.SelectItems), launch.ProcessIdentity, launch.RootHwnd,
            launch.ProcessId, selector, null);
        var resolved = Resolve(automation, top, launch, envelope, new JsonObject(), null, request.AutomationId,
            null, null);
        var criteria = NativeUiFallbackDiscovery.CriteriaText(request.AutomationId, null, null);
        if (resolved.Outcome != SearchOutcome.Unique)
        {
            return ActionError(resolved.Outcome == SearchOutcome.Ambiguous
                ? NativeUiFallbackDiscovery.AmbiguousReason(criteria, resolved.Matches)
                : NativeUiFallbackDiscovery.NotFoundReason(criteria));
        }

        var container = resolved.Element!;
        var runtimeId = ReadRuntimeId(container);
        if (runtimeId is not { Length: > 0 })
            return RefusedAction(NativeUiActionContract.RefusedSelectionUnreadable);

        var items = SelectionItems(automation, container, launch);
        if (items is null)
            return ActionError(NativeUiActionContract.SelectItemsUnsupportedText(request.AutomationId!));

        var applied = NativeUiActionContract.AppliedIndices(request.Indices ?? []);
        foreach (var index in applied)
        {
            // The released bridge raises for the first index past the end before it
            // selects anything, so an out-of-range request changes nothing here either.
            if (index >= items.Count)
                return ActionError(NativeUiActionContract.IndexOutOfRangeText(index, items.Count));
        }

        element = container;
        elementRuntimeId = runtimeId;
        return new JsonObject
        {
            ["status"] = "ready",
            ["elementRuntimeId"] = new JsonArray(runtimeId.Select(value => (JsonNode)JsonValue.Create(value)!).ToArray()),
        };
    }

    private static JsonObject ExecuteSelection(
        CUIAutomation8Class automation, IUIAutomationElement top, NativeUiFallbackLaunch launch,
        JsonObject selector, IReadOnlyList<int> preparedRuntimeId)
    {
        if (!NativeUiActionContract.TryReadSelector(UiActionKind.SelectItems, selector, out var request))
            return RefusedAction(NativeUiActionContract.RefusedInvalidArguments);

        var envelope = new NativeUiFallbackEnvelope(
            NativeUiActionContract.Tool(UiActionKind.SelectItems), launch.ProcessIdentity, launch.RootHwnd,
            launch.ProcessId, selector, null);
        var resolved = Resolve(automation, top, launch, envelope, new JsonObject(), null, request.AutomationId,
            null, null);
        if (resolved.Outcome != SearchOutcome.Unique)
            return RefusedAction(NativeUiActionContract.RefusedTargetChanged);

        var container = resolved.Element!;
        var runtimeId = ReadRuntimeId(container);
        if (runtimeId is null || !runtimeId.AsSpan().SequenceEqual(preparedRuntimeId.ToArray()))
            return RefusedAction(NativeUiActionContract.RefusedTargetChanged);

        var items = SelectionItems(automation, container, launch);
        if (items is null)
            return ActionError(NativeUiActionContract.SelectItemsUnsupportedText(request.AutomationId!));

        var applied = NativeUiActionContract.AppliedIndices(request.Indices ?? []);
        foreach (var index in applied)
        {
            if (index >= items.Count)
                return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        }

        var mode = request.Mode ?? NativeUiActionContract.ReplaceMode;

        // The released pywinauto path walks every child once: a requested child is
        // selected (Select for the first one in replace mode, AddToSelection otherwise),
        // and in replace mode an unrequested child that exposes the pattern has its
        // selection removed — that is how "replace" clears a stale selection. The bridge
        // does not do this, so it stays on this route only.
        var appliedSet = applied.ToHashSet();
        var selectedCount = 0;
        var isFirst = true;
        for (var index = 0; index < items.Count; index++)
        {
            if (!ReadSelectionItem(items[index], out var pattern))
            {
                if (appliedSet.Contains(index))
                    return RefusedAction(NativeUiActionContract.RefusedPatternUnsupported);
                continue;
            }

            if (!appliedSet.Contains(index))
            {
                if (mode == NativeUiActionContract.ReplaceMode)
                {
                    try
                    {
                        pattern!.RemoveFromSelection();
                    }
                    catch (Exception exception) when (exception is not OutOfMemoryException)
                    {
                        // An item that refuses deselection leaves the final selection
                        // unconfirmed, so nothing is claimed.
                        return new JsonObject { ["status"] = "unknown" };
                    }
                }

                continue;
            }

            try
            {
                if (isFirst && mode == NativeUiActionContract.ReplaceMode)
                    pattern!.Select();
                else
                    pattern!.AddToSelection();
            }
            catch (Exception exception) when (exception is not OutOfMemoryException)
            {
                // Earlier items may already have changed; the whole outcome is unconfirmed.
                return new JsonObject { ["status"] = "unknown" };
            }

            selectedCount++;
            isFirst = false;
        }

        if (selectedCount != applied.Length)
            return new JsonObject { ["status"] = "unknown" };

        // Each applied index is read back through its own pattern. The released profile
        // reports what it asked for; an index the provider does not report as selected is
        // not turned into a claim here.
        foreach (var index in applied)
        {
            if (!ReadSelectionItem(items[index], out var pattern))
                return new JsonObject { ["status"] = "unknown" };
            bool selected;
            try
            {
                // The interop exposes this UIA BOOL as an int; only a nonzero value is true.
                selected = pattern!.CurrentIsSelected != 0;
            }
            catch (Exception exception) when (exception is not OutOfMemoryException)
            {
                return new JsonObject { ["status"] = "unknown" };
            }

            if (!selected)
                return new JsonObject { ["status"] = "unknown" };
        }

        return new JsonObject
        {
            ["status"] = "succeeded",
            ["result"] = NativeUiActionContract.FallbackSelectItemsPayload(
                request.Indices ?? [], selectedCount, mode, NativeUiActionContract.FallbackSelectionMethod),
        };
    }

    /// <summary>
    /// The container's selectable items in the released <c>SelectionTargets</c> order:
    /// row-like children first, then any child exposing SelectionItem, then row-like
    /// descendants, then every child. <c>null</c> means nothing in the container exposes
    /// the pattern, which is the released "no selectable items" answer.
    /// </summary>
    private static List<IUIAutomationElement>? SelectionItems(
        CUIAutomation8Class automation, IUIAutomationElement container, NativeUiFallbackLaunch launch)
    {
        var context = new ReadContext(automation, launch.ProcessId, new IntPtr(launch.RootHwnd));
        var children = ContentChildren(context, container);

        var rows = children.Where(child => IsRowLike(child) && ReadSelectionItem(child, out _)).ToList();
        if (rows.Count > 0)
            return rows;

        var selectable = children.Where(child => ReadSelectionItem(child, out _)).ToList();
        if (selectable.Count > 0)
            return selectable;

        var descendants = ContentDescendants(context, container)
            .Where(child => IsRowLike(child) && ReadSelectionItem(child, out _))
            .ToList();
        if (descendants.Count > 0)
            return descendants;

        // A control with no item at all is empty, not unsupported: the caller asked for
        // indices and every one of them is out of range.
        return children.Count == 0 ? [] : null;
    }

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

    private static List<IUIAutomationElement> ContentDescendants(ReadContext context, IUIAutomationElement element)
    {
        var result = new List<IUIAutomationElement>();
        var pending = new Queue<IUIAutomationElement>();
        context.EnqueueChildren(element, pending);
        while (pending.Count != 0)
        {
            var current = pending.Dequeue();
            if (!context.Budget.TryTake())
                throw new InvalidOperationException("The search exceeded the observation limit.");
            if (context.Classify(current) != ElementScope.Content)
                continue;
            result.Add(current);
            context.EnqueueChildren(current, pending);
        }

        return result;
    }

    /// <summary>UIA DataItem, Custom and ListItem — the released row-like control types.</summary>
    private static bool IsRowLike(IUIAutomationElement element) =>
        TryReadInt(element, UiaControlType, out var controlType) && controlType is 50029 or 50025 or 50007;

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
