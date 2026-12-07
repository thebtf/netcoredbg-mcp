using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// The two read-only provider tools on the bridge-less route: <c>ui_property</c> and
/// <c>ui_read_text</c>. Both resolve their element inside the retained selected root
/// through the same bounded search the discovery reads use, read only UIA properties,
/// and never emit an action target or change the bound window.
///
/// The payloads follow the released <c>pywinauto</c> profile, which differs from the
/// bridge profile in one visible way: this backend raises for a selector that resolves
/// nothing, so a property miss is the released blocked selector with the raised text
/// inside it, and a text miss is an error. The bridge route reports a property miss as
/// <c>found=false</c> instead, exactly as the release does on that backend.
/// </summary>
internal static partial class NativeUiFallbackReader
{
    /// <summary>Released pywinauto text for an XPath text read.</summary>
    internal const string TextXPathUnavailableReason =
        "XPath search requires FlaUI backend. " +
        "Use automationId/name/controlType for text extraction on pywinauto.";

    /// <summary>
    /// One named property read. A text-family name runs the released multi-strategy
    /// reader; any other name reads the published element row, and a name the row does
    /// not publish has no value.
    /// </summary>
    private static JsonObject ObserveProperty(CUIAutomation8Class automation, IUIAutomationElement top,
        NativeUiFallbackLaunch launch, NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiPropertyContract.TryReadPropertyArguments(envelope.Arguments, out var request))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        var property = request.Property ?? string.Empty;
        var textRead = NativeUiPropertyContract.IsTextProperty(property);
        var selector = NativeUiPropertyContract.Selector(request);

        if (!string.IsNullOrEmpty(request.XPath))
            return NativeUiFallbackDiscovery.Respond(window, null,
                textRead ? TextXPathUnavailableReason : NativeUiFallbackDiscovery.XPathUnavailableReason);

        var criteria = NativeUiFallbackDiscovery.CriteriaText(request.AutomationId, request.Name, request.ControlType);
        var resolved = Resolve(automation, top, launch, envelope, window, request.RootId, request.AutomationId,
            request.Name, request.ControlType);
        if (resolved.Response is { } refusal)
            return refusal;
        if (resolved.Outcome != SearchOutcome.Unique)
        {
            if (textRead && resolved.Outcome == SearchOutcome.Missing && !resolved.RootMissing &&
                !string.IsNullOrEmpty(request.RootId))
                return NativeUiFallbackDiscovery.Respond(window, null, "timed out");
            if (resolved.RootMissing)
                criteria = NativeUiFallbackDiscovery.CriteriaText(request.RootId, null, null);
            var reason = resolved.Outcome == SearchOutcome.Ambiguous
                ? NativeUiFallbackDiscovery.AmbiguousReason(criteria, resolved.Matches)
                : NativeUiFallbackDiscovery.NotFoundReason(criteria);
            if (textRead && resolved.Outcome == SearchOutcome.Ambiguous)
                return NativeUiFallbackDiscovery.Respond(window, null, reason);
            return NativeUiFallbackDiscovery.Respond(window, NativeUiPropertyContract.SelectorBlocked(selector,
                new JsonObject { ["status"] = "BLOCKED", ["reason"] = reason }), null);
        }

        var element = resolved.Element!;
        if (textRead)
        {
            if (!TryReadText(automation, element, launch, envelope.ProcessId, out var text, out var source))
                return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
            return NativeUiFallbackDiscovery.Respond(window,
                NativeUiPropertyContract.PropertyResult(selector, property, JsonValue.Create(text), source), null);
        }

        var info = BuildElementInfo(element);
        return NativeUiFallbackDiscovery.Respond(window, NativeUiPropertyContract.PropertyResult(selector, property,
            NativeUiPropertyContract.PublishedValue(info, property), null, info), null);
    }

    /// <summary>One <c>ui_read_text</c> read on the released pywinauto profile.</summary>
    private static JsonObject ObserveText(CUIAutomation8Class automation, IUIAutomationElement top,
        NativeUiFallbackLaunch launch, NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        if (!NativeUiPropertyContract.TryReadTextArguments(envelope.Arguments, out var request))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);

        if (!string.IsNullOrEmpty(request.XPath))
            return NativeUiFallbackDiscovery.Respond(window, null, TextXPathUnavailableReason);

        var resolved = Resolve(automation, top, launch, envelope, window, request.RootId, request.AutomationId,
            request.Name, null);
        if (resolved.Response is { } refusal)
            return refusal;
        if (resolved.Outcome != SearchOutcome.Unique)
        {
            if (resolved.Outcome == SearchOutcome.Missing && !resolved.RootMissing && !string.IsNullOrEmpty(request.RootId))
                return NativeUiFallbackDiscovery.Respond(window, null, "timed out");
            var criteria = resolved.RootMissing
                ? NativeUiFallbackDiscovery.CriteriaText(request.RootId, null, null)
                : NativeUiFallbackDiscovery.CriteriaText(request.AutomationId, request.Name, null);
            return NativeUiFallbackDiscovery.Respond(window, null, resolved.Outcome == SearchOutcome.Ambiguous
                ? NativeUiFallbackDiscovery.AmbiguousReason(criteria, resolved.Matches)
                : NativeUiFallbackDiscovery.NotFoundReason(criteria));
        }

        if (!TryReadText(automation, resolved.Element!, launch, envelope.ProcessId, out var text, out var source))
            return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        return NativeUiFallbackDiscovery.Respond(window, NativeUiPropertyContract.ReadTextPayload(text, source), null);
    }

    /// <summary>
    /// Resolves the read's element the way the release does: a supplied <c>root_id</c>
    /// scopes the search and is itself the answer when no other criterion follows, and a
    /// criterion-free read with no root is the released <c>ValueError</c>. A root that
    /// cannot be decided, or is ambiguous, is reported before any search runs.
    /// </summary>
    private static ResolvedElement Resolve(CUIAutomation8Class automation, IUIAutomationElement top,
        NativeUiFallbackLaunch launch, NativeUiFallbackEnvelope envelope, JsonObject window, string? rootId,
        string? automationId, string? name, string? controlType)
    {
        var rootHwnd = new IntPtr(launch.RootHwnd);
        var scope = top;
        if (!string.IsNullOrEmpty(rootId))
        {
            var root = Search(automation, top, rootId, null, null, envelope.ProcessId, rootHwnd);
            switch (root.Outcome)
            {
                case SearchOutcome.Unobservable:
                    return new ResolvedElement(SearchOutcome.Unobservable, null, 0,
                        NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable));
                case SearchOutcome.Ambiguous:
                    return new ResolvedElement(SearchOutcome.Ambiguous, null, root.Matches,
                        NativeUiFallbackDiscovery.Respond(window, null,
                            NativeUiFallbackDiscovery.AmbiguousReason(
                                NativeUiFallbackDiscovery.CriteriaText(rootId, null, null), root.Matches)));
                case SearchOutcome.Missing:
                    return new ResolvedElement(SearchOutcome.Missing, null, 0, null, RootMissing: true);
                default:
                    scope = root.Element!;
                    break;
            }

            if (string.IsNullOrEmpty(automationId) && string.IsNullOrEmpty(name) && string.IsNullOrEmpty(controlType))
                return new ResolvedElement(SearchOutcome.Unique, scope, 1, null, SelectorRoot: scope);
        }
        else if (string.IsNullOrEmpty(automationId) && string.IsNullOrEmpty(name) && string.IsNullOrEmpty(controlType))
        {
            return new ResolvedElement(SearchOutcome.Missing, null, 0,
                NativeUiFallbackDiscovery.Respond(window, null, NativeUiFallbackDiscovery.EmptyCriteriaReason));
        }

        var found = Search(automation, scope, automationId, name, controlType, envelope.ProcessId, rootHwnd);
        return found.Outcome == SearchOutcome.Unobservable
            ? new ResolvedElement(SearchOutcome.Unobservable, null, found.Matches,
                NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable))
            : new ResolvedElement(found.Outcome, found.Element, found.Matches, null,
                SelectorRoot: string.IsNullOrEmpty(rootId) ? null : scope);
    }

    /// <summary>
    /// The released multi-strategy text read over the pywinauto order. A strategy the
    /// provider cannot answer is stepped over, exactly as the release does.
    /// </summary>
    private static bool TryReadText(CUIAutomation8Class automation, IUIAutomationElement element,
        NativeUiFallbackLaunch launch, int processId, out string text, out string source)
    {
        try
        {
            (text, source) = NativeUiPropertyContract.ReadFirstText(NativeUiPropertyContract.FallbackStrategies,
                strategy => ReadStrategy(element, strategy), () => DescendantText(automation, element, launch, processId));
            return true;
        }
        catch (Exception)
        {
            text = string.Empty;
            source = "None";
            return false;
        }
    }

    private static string? ReadStrategy(IUIAutomationElement element, string strategy) => strategy switch
    {
        "ValuePattern" => CurrentValue(element),
        "Name" => TryReadString(element, UiaName, out var name) ? name : null,
        "LegacyIAccessible.Name" => LegacyText(element, value: false),
        "LegacyIAccessible.Value" => LegacyText(element, value: true),
        _ => null,
    };

    private static string? CurrentValue(IUIAutomationElement element)
    {
        try
        {
            return element.GetCurrentPattern(UIA_PatternIds.UIA_ValuePatternId) is IUIAutomationValuePattern value
                ? value.CurrentValue
                : null;
        }
        catch (Exception exception) when (exception is COMException or InvalidCastException)
        {
            return null;
        }
    }

    private static string? LegacyText(IUIAutomationElement element, bool value)
    {
        try
        {
            if (element.GetCurrentPattern(UIA_PatternIds.UIA_LegacyIAccessiblePatternId)
                is not IUIAutomationLegacyIAccessiblePattern legacy)
                return null;
            return value ? legacy.CurrentValue : legacy.CurrentName;
        }
        catch (Exception exception) when (exception is COMException or InvalidCastException)
        {
            return null;
        }
    }

    /// <summary>
    /// The released visible-descendant text: the names of the Text descendants, joined
    /// with one space. Only content of the selected root is read, and the traversal is
    /// charged against the same node budget as every other read, so this pass cannot walk
    /// further than the tree read.
    /// </summary>
    private static string DescendantText(CUIAutomation8Class automation, IUIAutomationElement element,
        NativeUiFallbackLaunch launch, int processId)
    {
        var context = new ReadContext(automation, processId, new IntPtr(launch.RootHwnd));
        var texts = new List<string>();
        foreach (var current in context.ContentDescendants(element))
        {
            if (RequireReadInt(current, UiaControlType, "text descendant control type") != UIA_ControlTypeIds.UIA_TextControlTypeId)
                continue;
            if (!TryReadString(current, UiaName, out var name))
                throw new InvalidOperationException("A Text descendant's name could not be read.");
            if (name.Length > 0) texts.Add(name);
        }
        return string.Join(" ", texts);
    }

    private readonly record struct ResolvedElement(
        SearchOutcome Outcome, IUIAutomationElement? Element, int Matches, JsonObject? Response, bool RootMissing = false,
        IUIAutomationElement? SelectorRoot = null);
}
