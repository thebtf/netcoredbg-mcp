using System.Text;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal static partial class NativeUiLegacyDiscoveryCommand
{
    private static ToolOutcome ObserveTextField(string tool, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        bool receiptPin = arguments.Remove("_smokeReceiptPin", out var capture) && (bool?)capture == true;
        int[]? expectedRuntime = null;
        if (arguments.Remove("_smokeRuntimeId", out var pin))
        {
            expectedRuntime = NativeUiActionContract.ReadPreparedRuntimeId(pin);
            if (expectedRuntime.Length == 0) return ToolOutcome.Refused(RefusedUnreadable);
        }
        if (arguments.Count == 0 || arguments.Any(p => p.Key is not ("root_id" or "automation_id" or "name" or "control_type" or "xpath")) ||
            !TryReadElementArguments(arguments, out var selector, out var rootId, out var xpath, out _, out _))
            return ToolOutcome.Refused(RefusedUnreadable);
        var failure = ResolveSearchRoot(scope, rootId, pid, windows, out var root, out var error, releasedFocusError: true);
        if (failure is not null) return ToolOutcome.Refused(failure);
        ToolOutcome Error(string code) => ToolOutcome.Success(NativeTextObservation.Failure(code), null, scope);
        if (error is not null) return Error(error.StartsWith("Ambiguous root", StringComparison.Ordinal) ? "primary_root_ambiguous" : "primary_root_missing");
        var boundary = new NativeRootBoundary(windows, scope.Root);
        var walk = DiscoveryWalk.For(windows.Count);
        AutomationElement? field;
        try { field = selector.Count == 0 && xpath is null && tool == NativeTextObservation.State ? root : CascadeMatch(root, selector, xpath, pid, boundary, walk); }
        catch (ArgumentException) when (selector.ContainsKey("controlType") && !TryControlType((string?)selector["controlType"], out _)) { return Error("primary_invalid_type"); }
        if (field is null) return Error("primary_missing");
        var runtime = NativeUiInvokeCommand.ReadRuntimeId(field);
        if (expectedRuntime is not null && !expectedRuntime.AsSpan().SequenceEqual(runtime))
            return ToolOutcome.Refused(RefusedTargetChanged);
        bool Current() => ScopedDiscoveryXPath.WithinRoot(root, scope.Root, pid, n => !boundary.IsContentOfRoot(n)) &&
            ScopedDiscoveryXPath.WithinRoot(field, root, pid, n => !boundary.IsContentOfRoot(n)) &&
            NativeUiInvokeCommand.ReadRuntimeId(field).AsSpan().SequenceEqual(runtime);
        if (!Current()) return ToolOutcome.Refused(RefusedTargetChanged);
        if (!field.Properties.IsPassword.TryGetValue(out var secret) || secret) return ToolOutcome.Refused(RefusedUnreadable);
        try
        {
            var data = tool == NativeTextObservation.State ? SnapshotCommands.SelectedTextState(field) :
                ElementCommands.ExtractResolvedText(field, DiscoveryResponseJson.MaximumObservationFrameBytes + 1,
                    () => DescendantText(field, pid, boundary, walk));
            _ = NativeTextObservation.Complete((string?)data["text"]);
            if (receiptPin) data["receiptRuntimeId"] = new JsonArray(runtime.Select(id => (JsonNode?)JsonValue.Create(id)).ToArray());
            return Current() && field.Properties.IsPassword.TryGetValue(out var password) && !password ? ToolOutcome.Success(data, null, scope) : ToolOutcome.Refused(RefusedTargetChanged);
        }
        catch (NativeTextLimitException) { return ToolOutcome.Refused("UI_DISCOVERY_LIMIT_EXCEEDED"); }
    }

    private static bool TryControlType(string? text, out ControlType value) =>
        Enum.TryParse(text, ignoreCase: true, out value) && Enum.IsDefined(value);

    private static string DescendantText(AutomationElement field, int pid, NativeRootBoundary boundary, DiscoveryWalk budget)
    {
        var walker = field.Automation.TreeWalkerFactory.GetControlViewWalker();
        var parents = new Stack<AutomationElement>();
        var text = new StringBuilder();
        var node = walker.GetFirstChild(field);
        while (node is not null)
        {
            if (!node.Properties.ProcessId.TryGetValue(out var owner) || owner != pid) throw new InvalidOperationException("Unbound text descendant.");
            if (boundary.IsContentOfRoot(node))
            {
                if (!budget.TryAdmit()) throw new NativeTextLimitException();
                if (!ScopedDiscoveryXPath.WithinRoot(node, field, pid, n => !boundary.IsContentOfRoot(n))) throw new InvalidOperationException("Text descendant moved.");
                if (!node.Properties.IsPassword.TryGetValue(out var password)) throw new InvalidOperationException("Unknown text protection.");
                if (!password)
                {
                    if (node.ControlType == ControlType.Text)
                    {
                        var id = NativeUiInvokeCommand.ReadRuntimeId(node);
                        var name = node.Name ?? string.Empty;
                        if (!ScopedDiscoveryXPath.WithinRoot(node, field, pid, n => !boundary.IsContentOfRoot(n)) ||
                            !node.Properties.IsPassword.TryGetValue(out var nowProtected) || nowProtected ||
                            !NativeUiInvokeCommand.ReadRuntimeId(node).AsSpan().SequenceEqual(id)) throw new InvalidOperationException("Text descendant changed.");
                        if (name.Length > DiscoveryResponseJson.MaximumObservationFrameBytes - text.Length - (text.Length == 0 ? 0 : 1)) throw new NativeTextLimitException();
                        if (name.Length != 0 && text.Length != 0) text.Append(' ');
                        text.Append(name);
                    }
                    if (walker.GetFirstChild(node) is { } child) { parents.Push(node); node = child; continue; }
                }
            }
            else if (!budget.TryExclude()) throw new NativeTextLimitException();
            var next = walker.GetNextSibling(node);
            while (next is null && parents.TryPop(out var parent)) next = walker.GetNextSibling(parent);
            node = next;
        }
        return text.ToString();
    }
}
