using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativeUiFallbackReader
{
    private static JsonObject ObserveTextField(CUIAutomation8Class automation, IUIAutomationElement top, IntPtr hwnd,
        NativeUiFallbackEnvelope envelope, JsonObject window)
    {
        var args = envelope.Arguments;
        JsonObject Error(string code, int? count = null) => NativeUiFallbackDiscovery.Respond(window, NativeTextObservation.Failure(code, count), null);
        JsonObject Refuse() => NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
        if (args.Count == 0 || args.Any(p => p.Key is not ("automation_id" or "name" or "control_type" or "root_id" or "xpath")) ||
            !NativeUiFallbackDiscovery.TryReadElementArguments(args, out var selector, out var rootId, out var xpath, out _, out _)) return Refuse();
        if (envelope.Tool == NativeTextObservation.State)
            return NativeUiFallbackDiscovery.Respond(window, new JsonObject
            {
                ["status"] = "BLOCKED",
                ["unsupported"] = true,
                ["backend"] = "pywinauto",
                ["reason"] = NativeUiFallbackDiscovery.QueryUnavailableReason
            }, null);
        if (xpath is not null) return Error("fallback_xpath");
        var context = new ReadContext(automation, envelope.ProcessId, hwnd);
        var field = top;
        var root = top;
        JsonObject? Resolve(string? id, string? name, string? type, bool scopeRoot = false)
        {
            var search = SearchWithin(context, field, id, name, type);
            if (search.Outcome == SearchOutcome.Unique) { field = search.Element!; return null; }
            return search.Outcome switch
            {
                SearchOutcome.Missing => Error(scopeRoot ? "fallback_root_missing" : "fallback_missing"),
                SearchOutcome.Ambiguous => Error(scopeRoot ? "fallback_root_ambiguous" : "fallback_ambiguous", search.Matches),
                _ => Refuse()
            };
        }
        if (rootId is not null)
        {
            if (Resolve(rootId, null, null, scopeRoot: true) is { } refused) return refused;
            root = field;
        }
        if (selector.Count != 0 && Resolve((string?)selector["automationId"], (string?)selector["name"], (string?)selector["controlType"]) is { } miss) return miss;
        var runtime = ReadRuntimeId(field);
        bool Within(IUIAutomationElement element, IUIAutomationElement ancestor)
        {
            var walker = automation.ControlViewWalker;
            for (var step = 0; element is not null && step < NativeUiFocusObservation.MaximumAncestorDepth; ++step)
            {
                if (context.Classify(element) != ElementScope.Content) return false;
                if (automation.CompareElements(element, ancestor) != 0) return true;
                element = walker.GetParentElement(element);
            }
            return false;
        }
        bool Current() => runtime is not null && ReadRuntimeId(field) is { } current && runtime.AsSpan().SequenceEqual(current) &&
            Within(field, root) && Within(root, top);
        if (!Current() || !TryReadInt(field, UIA_PropertyIds.UIA_IsPasswordPropertyId, out var protectedValue) || protectedValue != 0) return Refuse();
        string? Read(Func<string?> source)
        {
            try { return NativeTextObservation.Complete(source()); }
            catch (COMException) { return null; }
        }
        var incompleteRange = false;
        string? WindowText()
        {
            if (field.GetCurrentPattern(UIA_PatternIds.UIA_TextPatternId) is not IUIAutomationTextPattern textPattern) return null;
            var range = textPattern.DocumentRange;
            var value = NativeTextObservation.Complete(range.GetText(DiscoveryResponseJson.MaximumObservationFrameBytes + 1));
            incompleteRange = true;
            if (value is null) return null;
            if (value.Length == 0)
                incompleteRange = range.CompareEndpoints(TextPatternRangeEndpoint.TextPatternRangeEndpoint_Start,
                    range, TextPatternRangeEndpoint.TextPatternRangeEndpoint_End) != 0;
            else
                incompleteRange = range.FindText(value, 0, 0) is not { } found || found.Compare(range) == 0;
            return incompleteRange ? null : value;
        }
        string? Descendants()
        {
            var parents = new Stack<(IUIAutomationElementArray Array, int Index)>();
            var children = context.Children(field);
            var index = 0;
            var text = new StringBuilder();
            while (true)
            {
                if (index >= children.Length)
                {
                    if (!parents.TryPop(out var parent)) break;
                    (children, index) = parent;
                    continue;
                }
                if (!context.Budget.TryTake()) throw new NativeTextLimitException();
                var child = context.ElementAt(children, index++);
                if (context.Classify(child) != ElementScope.Content) continue;
                if (!Within(child, field) || !TryReadInt(child, UIA_PropertyIds.UIA_IsPasswordPropertyId, out var password)) throw new InvalidOperationException();
                if (password != 0) continue;
                if (child.CurrentControlType == UIA_ControlTypeIds.UIA_TextControlTypeId)
                {
                    var id = ReadRuntimeId(child);
                    var name = child.CurrentName ?? string.Empty;
                    if (id is null || !Within(child, field) || !TryReadInt(child, UIA_PropertyIds.UIA_IsPasswordPropertyId, out var nowProtected) || nowProtected != 0 ||
                        ReadRuntimeId(child) is not { } live || !id.AsSpan().SequenceEqual(live)) throw new InvalidOperationException();
                    if (name.Length > DiscoveryResponseJson.MaximumObservationFrameBytes - text.Length - (text.Length == 0 ? 0 : 1)) throw new NativeTextLimitException();
                    if (name.Length != 0 && text.Length != 0) text.Append(' ');
                    text.Append(name);
                }
                var nested = context.Children(child);
                if (nested.Length == 0) continue;
                parents.Push((children, index));
                children = nested;
                index = 0;
            }
            return text.ToString();
        }
        try
        {
            string source = "ValuePattern";
            var value = Read(() => (field.GetCurrentPattern(UIA_PatternIds.UIA_ValuePatternId) as IUIAutomationValuePattern)?.CurrentValue);
            if (string.IsNullOrEmpty(value)) { source = "Name"; value = Read(() => field.CurrentName); }
            if (string.IsNullOrEmpty(value)) { source = "WindowText"; value = Read(WindowText); }
            if (string.IsNullOrEmpty(value)) { source = "LegacyIAccessible.Name"; value = Read(() => field.GetCurrentPropertyValue(UIA_PropertyIds.UIA_LegacyIAccessibleNamePropertyId) as string); }
            if (string.IsNullOrEmpty(value)) { source = "LegacyIAccessible.Value"; value = Read(() => field.GetCurrentPropertyValue(UIA_PropertyIds.UIA_LegacyIAccessibleValuePropertyId) as string); }
            if (string.IsNullOrEmpty(value)) { source = "TextDescendants"; value = Descendants(); }
            if (string.IsNullOrEmpty(value))
            {
                if (incompleteRange) return Refuse();
                source = "None";
                value = string.Empty;
            }
            return Current() && TryReadInt(field, UIA_PropertyIds.UIA_IsPasswordPropertyId, out var nowProtected) && nowProtected == 0 ? NativeUiFallbackDiscovery.Respond(window, new JsonObject { ["text"] = value, ["source"] = source }, null) : Refuse();
        }
        catch (NativeTextLimitException) { return NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedLimitExceeded); }
    }
}
