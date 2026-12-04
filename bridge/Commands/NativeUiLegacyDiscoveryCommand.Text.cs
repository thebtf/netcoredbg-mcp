using System.Text;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal static partial class NativeUiLegacyDiscoveryCommand
{
    private static ToolOutcome ObserveTextField(string tool, int pid, List<AutomationElement> windows, WindowScope scope, JsonObject arguments)
    {
        if (arguments.Count == 0 || arguments.Any(p => p.Key is not ("root_id" or "automation_id" or "name" or "control_type" or "xpath")) ||
            !TryReadElementArguments(arguments, out var selector, out var rootId, out var xpath, out _, out _))
            return ToolOutcome.Refused(RefusedUnreadable);
        var failure = ResolveSearchRoot(scope, rootId, pid, windows, out var root, out var error, releasedFocusError: true);
        if (failure is not null) return ToolOutcome.Refused(failure);
        if (error is not null) return ToolOutcome.Failed(error);
        var boundary = new NativeRootBoundary(windows, scope.Root);
        var walk = DiscoveryWalk.For(windows.Count);
        var field = selector.Count == 0 && xpath is null && tool == NativeTextObservation.State ? root :
            CascadeMatch(root, selector, xpath, pid, boundary, walk);
        if (field is null)
        {
            if (tool == NativeTextObservation.State) return ToolOutcome.Failed("FlaUI bridge error: Internal error: Element not found for the query selector.");
            if (xpath is not null) selector["xpath"] = xpath;
            return ToolOutcome.Failed("FlaUI bridge error: Internal error: Element not found. Search: " + ElementCommands.DescribeSearch(selector));
        }
        var runtime = NativeUiInvokeCommand.ReadRuntimeId(field);
        bool Current() => ScopedDiscoveryXPath.WithinRoot(root, scope.Root, pid, n => !boundary.IsContentOfRoot(n)) &&
            ScopedDiscoveryXPath.WithinRoot(field, root, pid, n => !boundary.IsContentOfRoot(n)) &&
            NativeUiInvokeCommand.ReadRuntimeId(field).AsSpan().SequenceEqual(runtime);
        if (!Current()) return ToolOutcome.Refused(RefusedTargetChanged);
        if (!field.Properties.IsPassword.TryGetValue(out var secret) || secret) return ToolOutcome.Refused(RefusedUnreadable);
        try
        {
            var data = tool == NativeTextObservation.State ? SnapshotCommands.SelectedTextState(field) :
                ElementCommands.ExtractResolvedText(field, DiscoveryResponseJson.MaximumFrameBytes + 1,
                    () => DescendantText(field, pid, boundary, walk));
            _ = NativeTextObservation.Complete((string?)data["text"]);
            return Current() ? ToolOutcome.Success(data, null, scope) : ToolOutcome.Refused(RefusedTargetChanged);
        }
        catch (NativeTextLimitException) { return ToolOutcome.Refused("UI_DISCOVERY_LIMIT_EXCEEDED"); }
    }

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
                    if (node.ControlType == ControlType.Text && node.Name is { Length: > 0 } name)
                    {
                        if (name.Length > DiscoveryResponseJson.MaximumFrameBytes - text.Length - (text.Length == 0 ? 0 : 1)) throw new NativeTextLimitException();
                        if (text.Length != 0) text.Append(' ');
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
