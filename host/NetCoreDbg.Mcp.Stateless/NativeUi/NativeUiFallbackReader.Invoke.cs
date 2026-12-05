using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativeUiFallbackReader
{
    // Invoked only by the separately authorized action pipe, never by Observe().
    internal static JsonObject BoundInvoke(CUIAutomation8Class automation, IUIAutomationElement top,
        NativeUiFallbackLaunch launch, JsonObject window, JsonObject selector, Func<bool> current,
        int[]? observedElement, int[]? prepared, out int[] runtimeId)
    {
        runtimeId = [];
        if (!NativeUiActionContract.TryReadSelector(UiActionKind.Invoke, selector, out var request) ||
            !NativeUiActionContract.HasCriterion(request) || !string.IsNullOrEmpty(request.XPath))
            return RefusedAction(NativeUiActionContract.RefusedInvalidArguments);
        if (!current()) return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        var envelope = new NativeUiFallbackEnvelope(NativeUiActionContract.ToolInvoke, launch.ProcessIdentity,
            launch.RootHwnd, launch.ProcessId, selector, null);
        var resolved = Resolve(automation, top, launch, envelope, window, request.RootId, request.AutomationId,
            request.Name, request.ControlType);
        if (resolved.Outcome != SearchOutcome.Unique || resolved.Element is not { } element)
            return RefusedAction(prepared is not null ? NativeUiActionContract.RefusedTargetChanged : resolved.Outcome switch
            {
                SearchOutcome.Missing => "UI_ACTION_NOT_FOUND",
                SearchOutcome.Ambiguous => "UI_ACTION_AMBIGUOUS",
                _ => NativeUiActionContract.RefusedSelectionUnreadable,
            });
        bool ExactName() => !string.IsNullOrWhiteSpace(request.Name) &&
            TryReadString(element, UiaName, out var name) && StringComparer.Ordinal.Equals(name, request.Name);

        if (!TryReadString(element, UiaAutomationId, out var id) ||
            (!string.IsNullOrEmpty(request.AutomationId) && !StringComparer.Ordinal.Equals(request.AutomationId, id)) ||
            (id.Length == 0 ? !ExactName() : string.IsNullOrWhiteSpace(id)))
            return RefusedAction(NativeUiActionContract.RefusedSelectionUnreadable);
        var identity = ReadRuntimeId(element);
        if (identity is not { Length: >= 1 and <= 64 } ||
            (observedElement is not null && !identity.AsSpan().SequenceEqual(observedElement)) ||
            (prepared is not null && !identity.AsSpan().SequenceEqual(prepared)) ||
            !InvokeBelongsToRoot(automation, element, launch, window))
            return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        if (id.Length != 0)
        {
            var unique = Search(automation, top, id, null, null, launch.ProcessId, new IntPtr(launch.RootHwnd));
            if (unique.Outcome != SearchOutcome.Unique || unique.Element is null ||
                ReadRuntimeId(unique.Element) is not { } exact || !identity.AsSpan().SequenceEqual(exact))
                return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        }
        if (element.GetCurrentPattern(UIA_PatternIds.UIA_InvokePatternId) is not IUIAutomationInvokePattern invoke)
            return RefusedAction(NativeUiActionContract.RefusedPatternUnsupported);
        runtimeId = identity;
        if (prepared is null)
            return new JsonObject { ["status"] = "ready", ["elementRuntimeId"] = new JsonArray(identity.Select(i => (JsonNode)JsonValue.Create(i)!).ToArray()) };

        var data = new JsonObject
        {
            ["invoked"] = true,
            ["method"] = "InvokePattern",
            ["automationId"] = id,
            ["name"] = ReadString(element, UiaName),
            ["controlType"] = ControlTypeName(ReadInt(element, UiaControlType))
        };
        if (!current() || ReadRuntimeId(element) is not { } last || !last.AsSpan().SequenceEqual(prepared) ||
            !TryReadString(element, UiaAutomationId, out var finalId) || !StringComparer.Ordinal.Equals(finalId, id) ||
            (id.Length == 0 && !ExactName()) || !InvokeBelongsToRoot(automation, element, launch, window))
            return RefusedAction(NativeUiActionContract.RefusedTargetChanged);
        try { invoke.Invoke(); }
        catch (Exception e) when (e is not OutOfMemoryException) { return new JsonObject { ["status"] = "unknown" }; }
        return new JsonObject { ["status"] = "succeeded", ["result"] = data };
    }

    private static bool InvokeBelongsToRoot(CUIAutomation8Class automation, IUIAutomationElement element,
        NativeUiFallbackLaunch launch, JsonObject window)
    {
        if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var hwnd, out var rootId) || hwnd != launch.RootHwnd)
            return false;
        var handle = new IntPtr(hwnd);
        var walker = automation.RawViewWalker;
        for (var depth = 0; element is not null && depth < 128; ++depth, element = walker.GetParentElement(element))
        {
            if (element.GetCurrentPropertyValue(UiaProcessId) is not int pid || pid != launch.ProcessId ||
                element.GetCurrentPropertyValue(UiaNativeWindowHandle) is not int native) return false;
            if (ReadRuntimeId(element) is not { } current) return false;
            if (current.AsSpan().SequenceEqual(rootId)) return new IntPtr(native) == handle;
            if (native != 0 && GetAncestor(new IntPtr(native), GetAncestorRoot) != handle) return false;
        }
        return false;
    }
}
