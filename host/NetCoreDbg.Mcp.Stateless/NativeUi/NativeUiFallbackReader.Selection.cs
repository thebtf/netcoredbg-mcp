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

        // Unlike text extraction, the released optional list reader always uses the scoped AutomationId.
        // It does not evaluate a supplied XPath or turn it into a different target.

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

        var containerId = ReadRuntimeId(container);
        bool AdmittedOwner(IUIAutomationSelectionItemPattern item)
        {
            var owner = item.CurrentSelectionContainer;
            return owner is null || (containerId is not null && context.Classify(owner) == ElementScope.Content &&
                ReadRuntimeId(owner) is { } id && id.AsSpan().SequenceEqual(containerId));
        }

        // Keep the released direct-child index. A row below a passive wrapper can have
        // an identity but no index in that list; a nested selection owner is a boundary.
        if (SelectionPatternSelection(container) is { } chosen && ReadRuntimeId(chosen) is { } wanted)
        {
            bool Matches(IUIAutomationElement candidate) => ReadRuntimeId(candidate) is { } id && id.AsSpan().SequenceEqual(wanted) &&
                (!ReadSelectionItem(candidate, out var item) || AdmittedOwner(item!));
            try
            {
                for (var index = 0; index < children.Count; index++)
                    if (Matches(children[index])) return Row(children[index], index);
                foreach (var candidate in context.ContentDescendants(container,
                    static node => node.GetCurrentPattern(UIA_PatternIds.UIA_SelectionPatternId) is IUIAutomationSelectionPattern))
                    if (Matches(candidate)) return Row(candidate, -1);
            }
            catch (Exception exception) when (exception is COMException or InvalidOperationException)
            {
                // The aggregate lookup did not identify a row. Direct children can still report selection.
            }
        }

        for (var index = 0; index < children.Count; index++)
        {
            if (!ReadSelectionItem(children[index], out var item))
                continue;
            try
            {
                if (item!.CurrentIsSelected != 0 && AdmittedOwner(item))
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
