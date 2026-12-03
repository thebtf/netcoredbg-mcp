using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// <c>ui_get_selected_item</c> on the released pywinauto profile: the four-key row of the
/// container's first selected child, or the released <c>index: -1</c> row.
///
/// The read is done on the retained root of the bound debuggee. The container is resolved
/// the same way <c>ui_read_text</c> resolves its element, so a <c>root_id</c> scopes the
/// lookup and an ambiguous or missing container is reported with the released text. No
/// item is selected, focused, scrolled or clicked: both the SelectionPattern read and the
/// per-child <c>IsSelected</c> scan are reads.
/// </summary>
internal static partial class NativeUiFallbackReader
{
    private static JsonObject ObserveSelectedItem(CUIAutomation8Class automation, IUIAutomationElement top,
        NativeUiFallbackLaunch launch, NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!TryReadSelectedItemArguments(envelope.Arguments, out var automationId, out var rootId))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        // The released signature has no `name` and no `control_type`: the container is named
        // by its AutomationId, and an XPath it publishes is bridge-only, so it is refused
        // here rather than silently ignored.
        if (!string.IsNullOrEmpty(XPath(envelope.Arguments)))
            return NativeUiFallbackDiscovery.Respond(window, null, TextXPathUnavailableReason);

        var criteria = NativeUiFallbackDiscovery.CriteriaText(automationId, null, null);
        var resolved = Resolve(automation, top, launch, envelope, window, rootId, automationId, null, null);
        if (resolved.Response is { } refusal)
            return refusal;
        if (resolved.Outcome != SearchOutcome.Unique)
        {
            return NativeUiFallbackDiscovery.Respond(window, null, resolved.Outcome == SearchOutcome.Ambiguous
                ? NativeUiFallbackDiscovery.AmbiguousReason(criteria, resolved.Matches)
                : NativeUiFallbackDiscovery.NotFoundReason(criteria));
        }

        try
        {
            var selected = SelectedChild(automation, resolved.Element!, envelope.ProcessId, launch);
            return NativeUiFallbackDiscovery.Respond(window,
                selected ?? NativeUiSelectionContract.FallbackEmptyPayload(), null);
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // A container whose children cannot be walked has no readable selection, which
            // the released profile answers with the -1 row rather than an error.
            return NativeUiFallbackDiscovery.Respond(window, NativeUiSelectionContract.FallbackEmptyPayload(),
                null);
        }
    }

    /// <summary>
    /// The released pywinauto selection read: the container's own SelectionPattern first,
    /// then a scan of its direct children for one that reports itself selected. <c>null</c>
    /// means nothing is selected or the children could not be read, which the release
    /// answers with the <c>-1</c> row — never with an error.
    /// </summary>
    private static JsonObject? SelectedChild(CUIAutomation8Class automation, IUIAutomationElement container,
        int processId, NativeUiFallbackLaunch launch)
    {
        var context = new ReadContext(automation, processId, new IntPtr(launch.RootHwnd));
        List<IUIAutomationElement> children;
        try
        {
            children = ContentChildren(context, container);
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return NativeUiSelectionContract.FallbackEmptyPayload();
        }

        // A SelectionPattern that answers names the selected element; its index comes from
        // matching that element back to the child list by runtime identity, not from order.
        var chosen = SelectionPatternSelection(container);
        if (chosen is not null)
        {
            var wanted = ReadRuntimeId(chosen);
            if (wanted is not null)
            {
                for (var index = 0; index < children.Count; index++)
                {
                    var candidate = ReadRuntimeId(children[index]);
                    if (candidate is not null && candidate.AsSpan().SequenceEqual(wanted))
                        return Row(children[index], index);
                }
            }
        }

        for (var index = 0; index < children.Count; index++)
        {
            if (!ReadSelectionItem(children[index], out var item))
                continue;
            try
            {
                if (item!.CurrentIsSelected != 0)
                    return Row(children[index], index);
            }
            catch (Exception exception) when (exception is not OutOfMemoryException)
            {
                // A child that cannot report its state is not a selected child.
            }
        }

        return null;
    }

    private static IUIAutomationElement? SelectionPatternSelection(IUIAutomationElement container)
    {
        try
        {
            if (container.GetCurrentPattern(UIA_PatternIds.UIA_SelectionPatternId)
                    is not IUIAutomationSelectionPattern selection)
                return null;
            var chosen = selection.GetCurrentSelection();
            return chosen is { Length: > 0 } ? chosen.GetElement(0) : null;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            // The pattern is unavailable or the collection cannot be walked; the released
            // code scans the children instead.
            return null;
        }
    }

    private static JsonObject Row(IUIAutomationElement element, int index) =>
        NativeUiSelectionContract.FallbackSelectedPayload(index, ReadString(element, UiaName),
            ReadString(element, UiaAutomationId), ControlTypeName(ReadInt(element, UiaControlType)));

    /// <summary>
    /// The published <c>ui_get_selected_item</c> arguments: the container's AutomationId
    /// plus an optional scoping root. Every other key is refused rather than dropped.
    /// </summary>
    internal static bool TryReadSelectedItemArguments(JsonObject arguments, out string automationId,
        out string? rootId)
    {
        rootId = null;
        automationId = NativeUiDiscoveryContract.Text(arguments, "automation_id") ?? string.Empty;
        return automationId.Length > 0 &&
               arguments.All(pair => NativeUiSelectionContract.Publishes(pair.Key)) &&
               NativeUiFallbackDiscovery.FitsText(automationId) &&
               NativeUiFallbackDiscovery.AcceptsRoot(arguments, ref rootId) &&
               (XPath(arguments) is null || NativeUiFallbackDiscovery.FitsText(XPath(arguments)!));
    }

    private static string? XPath(JsonObject arguments) =>
        arguments.TryGetPropertyValue("xpath", out var node) && node is JsonValue value &&
        value.TryGetValue<string>(out var text) && !string.IsNullOrWhiteSpace(text)
            ? text
            : null;
}
