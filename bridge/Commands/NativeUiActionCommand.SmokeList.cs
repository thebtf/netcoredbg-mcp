using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;

namespace FlaUIBridge.Commands;

internal sealed partial class NativeUiActionCommand
{
    private sealed record ListMutation(AutomationElement List, AutomationElement Item, AutomationElement Recipient,
        int[] ListId, int[] ItemId, int[] RecipientId, nint Foreground, bool Enter);

    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();

    private static ListMutation? ResolveList(AutomationElement main, UiActionRequest request, int pid,
        List<AutomationElement> windows)
    {
        var arguments = request.ListRequest!;
        var boundary = new NativeRootBoundary(windows, main);
        bool Excluded(AutomationElement element) => !boundary.IsContentOfRoot(element);
        AutomationElement? Unique(AutomationElement root, JsonObject criteria)
        {
            var match = ElementCommands.ResolveUniqueBoundElement(root, criteria, pid, MaximumNodes,
                excluded: Excluded, maximumExcludedRoots: windows.Count);
            return match.Outcome == GuardedSelectorOutcome.Unique ? match.Element : null;
        }
        AutomationElement? Resolve(AutomationElement root, JsonObject selector, string? defaultControl)
        {
            if ((string?)selector["root_id"] is { } rootId && root.AutomationId != rootId && root.Name != rootId)
            {
                var scoped = Unique(root, new JsonObject { ["automationId"] = rootId });
                if (scoped is null) return null;
                root = scoped;
            }
            var criteria = new JsonObject();
            if (selector["automation_id"] is { } id) criteria["automationId"] = id.DeepClone();
            if (selector["name"] is { } name) criteria["name"] = name.DeepClone();
            if (((string?)selector["control_type"] ?? defaultControl) is { } type) criteria["controlType"] = type;
            if ((string?)selector["xpath"] is not { } xpath) return Unique(root, criteria);
            var targets = ScopedDiscoveryXPath.Select(root, pid, xpath, Excluded);
            if (criteria.Count != 0) targets = ElementCommands.MatchGuardedCandidates(targets, criteria);
            return targets.Count == 1 ? targets[0] : null;
        }

        var list = Resolve(main, arguments["selector"]!.AsObject(), "List");
        if (list is null || !ScopedDiscoveryXPath.WithinRoot(list, main, pid, Excluded)) return null;
        var itemArgs = arguments["item"]!.AsObject();
        var item = itemArgs["index"] is JsonValue index ? Indexed(list, index.GetValue<int>()) : Resolve(list, itemArgs, "ListItem");
        if (item is null || !ScopedDiscoveryXPath.WithinRoot(item, list, pid, Excluded)) return null;
        var recipient = item;
        bool enter = false;
        if (request.Kind == UiActionKind.ListToggle)
        {
            recipient = Resolve(item, arguments["child"]!.AsObject(), null);
            if (recipient is null || !ScopedDiscoveryXPath.WithinRoot(recipient, item, pid, Excluded) || !recipient.Patterns.Toggle.TryGetPattern(out _))
                return null;
        }
        else
        {
            enter = string.Equals((string?)arguments["invoke"], "enter", StringComparison.OrdinalIgnoreCase) || !item.Patterns.Invoke.TryGetPattern(out _);
            if (enter && (bool?)arguments["stealth"] == true) return null;
        }
        return new(list, item, recipient, NativeUiInvokeCommand.ReadRuntimeId(list), NativeUiInvokeCommand.ReadRuntimeId(item),
            NativeUiInvokeCommand.ReadRuntimeId(recipient), GetForegroundWindow(), enter);

        AutomationElement? Indexed(AutomationElement root, int wanted)
        {
            var pending = new Stack<AutomationElement>();
            pending.Push(root);
            int visited = 0;
            while (pending.TryPop(out var element))
            {
                if (Excluded(element)) continue;
                if (++visited > MaximumNodes || element.Properties.ProcessId.Value != pid) return null;
                if (!ReferenceEquals(element, root) && (element.ControlType is ControlType.ListItem or ControlType.DataItem) && wanted-- == 0)
                    return element;
                var children = element.FindAllChildren();
                if (visited + pending.Count + children.Length > MaximumNodes) return null;
                for (int i = children.Length - 1; i >= 0; i--) pending.Push(children[i]);
            }
            return null;
        }
    }

    private JsonObject ApplyListMutation(ListMutation prepared, AutomationElement main, List<AutomationElement> windows)
    {
        var target = ResolveList(main, _request, _process.Id, windows);
        if (target is null || target.Enter != prepared.Enter || target.Enter && target.Foreground != prepared.Foreground ||
            !target.ListId.AsSpan().SequenceEqual(prepared.ListId) || !target.ItemId.AsSpan().SequenceEqual(prepared.ItemId) ||
            !target.RecipientId.AsSpan().SequenceEqual(prepared.RecipientId)) return Refused(NativeUiActionContract.RefusedTargetChanged);

        bool Current() => NativeUiInvokeCommand.IsProcessWindowCurrent(_process, _processIdentity, _hwnd) &&
            ElementHolds(main, target.List, _process.Id, _hwnd, _rootRuntimeId, target.ListId, windows) &&
            ElementHolds(main, target.Item, _process.Id, _hwnd, _rootRuntimeId, target.ItemId, windows) &&
            ElementHolds(main, target.Recipient, _process.Id, _hwnd, _rootRuntimeId, target.RecipientId, windows);
        if (!Current()) return Refused(NativeUiActionContract.RefusedTargetChanged);
        void RequireCurrent()
        {
            if (!Current()) throw new InvalidOperationException("The original list recipient changed.");
        }
        bool enterPending = false;
        void FocusForEnter(AutomationElement item)
        {
            RequireCurrent();
            if (!target.Enter || GetForegroundWindow() != prepared.Foreground) throw new InvalidOperationException("Foreground changed before list focus.");
            if (GetForegroundWindow() != _hwnd) ClickCommands.EnsureForeground(main);
            RequireCurrent();
            if (GetForegroundWindow() != _hwnd) throw new InvalidOperationException("The list window could not be verified in foreground.");
            item.Focus();
            if (GetForegroundWindow() != _hwnd || !item.Properties.HasKeyboardFocus.ValueOrDefault)
                throw new InvalidOperationException("The original list item did not receive focus.");
            enterPending = true;
        }

        try
        {
            var args = _request.ListRequest!;
            var result = _kind == UiActionKind.ListInvoke
                ? ListCommands.InvokeResolvedItem(target.Item, target.Enter ? "enter" : (string)args["invoke"]!, FocusForEnter, RequireCurrent)
                : ListCommands.ToggleResolvedItem(target.Item, target.Recipient, (string?)args["target_state"], RequireCurrent);
            RequireCurrent();
            if (enterPending)
            {
                result["invoked"] = false;
                result["listRecipient"] = Ready(target.RecipientId)["elementRuntimeId"]!.DeepClone();
            }
            return Succeeded(result);
        }
        catch (Exception) { return Unknown(); }
    }
}
