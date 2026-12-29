using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using System.Xml;
using System.Xml.XPath;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static partial class NativePhysicalClick
{
    internal const string HoverTool = "ui_hover";
    internal const string HoverSchema = """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"timeout_ms":{"default":5000,"title":"Timeout Ms","type":"integer"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_hoverArguments","type":"object"}""";
    internal const string HoverStealth = "ui_hover is unavailable in stealth mode because it moves the real pointer; call ui_bring_to_front to exit stealth mode first";
    internal const string HoverUncertain = "The physical hover outcome is unknown; do not automatically retry.";
    private const string HoverCapability = "selector-scoped pointer hover";
    private const int HoverSettleMs = 50;

    internal sealed record Hover(Selector Criteria, int TimeoutMs) : Intent;
    private sealed class HoverDeadlineReached(string phase, long elapsedMs) : TimeoutException
    {
        internal string Phase { get; } = phase;
        internal long ElapsedMs { get; } = elapsedMs;
    }

    internal static JsonObject? HoverDeadline(Hover hover, string phase, long elapsedMs)
    {
        var reserve = HoverReserve(phase);
        if (elapsedMs < hover.TimeoutMs - reserve) return null;
        return new JsonObject
        {
            ["status"] = "BLOCKED", ["pointerMutationState"] = "not_started", ["phase"] = phase,
            ["reason"] = reserve > 0 ? "hover deadline cannot accommodate required pre-mutation work" : "hover deadline exceeded",
            ["timeoutMs"] = hover.TimeoutMs, ["elapsedMs"] = elapsedMs, ["requiredRemainingMs"] = reserve,
            ["remainingMs"] = Math.Max(0, hover.TimeoutMs - elapsedMs),
            ["requested"] = new JsonObject { ["timeoutMs"] = hover.TimeoutMs },
            ["accepted"] = new JsonObject { ["deadline"] = $"elapsedMs + requiredRemainingMs must be less than {hover.TimeoutMs}" },
            ["next_step"] = "Use a responsive foreground target or increase timeout_ms within 1..30000.",
        };
    }

    private static int HoverReserve(string phase) => phase == "move_pointer" ? HoverSettleMs : 0;

    internal static bool IsHoverDeadlineReport(JsonObject request, JsonObject data) =>
        (bool?)request["primary"] == true && request["hoverSelector"] is JsonObject args && ReadHover(args) is { } hover &&
        data["phase"] is JsonValue phase && phase.TryGetValue<string>(out var label) &&
        label is "resolve_root" or "resolve_target" or "validate_target" or "move_pointer" &&
        data["elapsedMs"] is JsonValue elapsed && elapsed.TryGetValue<long>(out var ms) && ms >= 0 &&
        JsonNode.DeepEquals(data, HoverDeadline(hover, label, ms));

    internal static bool TryHoverTimeout(Dictionary<string, JsonElement> arguments, out int timeout)
    {
        timeout = 5000;
        if (!arguments.TryGetValue("timeout_ms", out var raw)) return true;
        return raw.ValueKind == JsonValueKind.Number && raw.TryGetInt32(out timeout) && timeout is >= 1 and <= 30000;
    }

    internal static Hover? ReadHover(JsonObject args)
    {
        foreach (var (key, value) in args)
        {
            if (key == "timeout_ms") continue;
            if (key is not ("automation_id" or "name" or "control_type" or "root_id" or "xpath") ||
                value is not null && (value is not JsonValue text || !text.TryGetValue<string>(out _))) return null;
        }
        var timeout = 5000;
        if (args.TryGetPropertyValue("timeout_ms", out var raw) &&
            (raw is not JsonValue valueNode || !valueNode.TryGetValue(out timeout) || timeout is < 1 or > 30000)) return null;
        return new Hover(new Selector((string?)args["automation_id"], (string?)args["name"], (string?)args["control_type"],
            (string?)args["root_id"], (string?)args["xpath"]), timeout);
    }

    private static JsonObject HoverRequest(Hover hover)
    {
        var selector = new JsonObject();
        var (id, name, type, root, xpath) = hover.Criteria;
        if (id is not null) selector["automation_id"] = id;
        if (name is not null) selector["name"] = name;
        if (type is not null) selector["control_type"] = type;
        if (root is not null) selector["root_id"] = root;
        if (xpath is not null) selector["xpath"] = xpath;
        return new JsonObject { ["selector"] = selector, ["timeout_ms"] = hover.TimeoutMs };
    }

    internal static JsonObject HoverUnsupported(Hover hover) => new()
    {
        ["status"] = "BLOCKED", ["backend"] = "pywinauto", ["capability"] = HoverCapability,
        ["reason"] = HoverCapability + " requires the FlaUI bridge backend",
        ["requested"] = HoverRequest(hover),
        ["accepted"] = new JsonObject { ["backend"] = "FlaUI", ["capability"] = HoverCapability },
        ["next_step"] = "Install or build FlaUIBridge.exe and retry ui_hover.",
    };

    internal static JsonObject HoverNotStarted(Hover hover, string? reason) => new()
    {
        ["status"] = "BLOCKED", ["phase"] = "admission", ["pointerMutationState"] = "not_started",
        ["reason"] = reason ?? "The original foreground element could not be verified; no pointer movement was dispatched.",
        ["requested"] = HoverRequest(hover), ["timeoutMs"] = hover.TimeoutMs,
        ["next_step"] = "Inspect the selected foreground window, visibility and selector before retrying.",
    };

    internal static JsonObject HoverUnknown(Hover hover, string? reason = null) => new()
    {
        ["status"] = "BLOCKED", ["phase"] = "acknowledgement", ["pointerMutationState"] = "unknown",
        ["reason"] = reason ?? HoverUncertain, ["requested"] = HoverRequest(hover), ["timeoutMs"] = hover.TimeoutMs,
        ["next_step"] = "Inspect the real pointer and original window. Do not automatically retry.",
    };

    private static bool MatchesHoverPrepared(JsonObject request, JsonObject ready) =>
        (bool?)request["primary"] == true && request["hoverSelector"] is JsonObject args && ReadHover(args) is { } hover &&
        ready["physicalHover"] is JsonObject { Count: 4 } permit && ReadHoverPoint(permit["point"]) is not null &&
        permit["receiver"] is JsonValue receiver && receiver.TryGetValue<long>(out var hwnd) && hwnd != 0 &&
        permit["resolvedSelector"] is JsonObject resolved && MatchesHoverSelector(hover.Criteria, resolved) &&
        NativeUiActionContract.ReadPreparedRuntimeId(permit["elementRuntimeId"]).Length > 0;

    private static bool MatchesHoverSelector(Selector criteria, JsonObject resolved) => (string?)resolved["criterion"] switch
    {
        "automationId" => resolved.Count == 2 && !string.IsNullOrWhiteSpace(criteria.AutomationId) &&
            (string?)resolved["automationId"] == criteria.AutomationId,
        "xpath" => resolved.Count == 2 && !string.IsNullOrWhiteSpace(criteria.XPath) && (string?)resolved["xpath"] == criteria.XPath,
        "name+controlType" => resolved.Count == 3 && (!string.IsNullOrWhiteSpace(criteria.Name) || !string.IsNullOrWhiteSpace(criteria.ControlType)) &&
            (string?)resolved["name"] == criteria.Name && (string?)resolved["controlType"] == criteria.ControlType,
        _ => false,
    };

    private static PhysicalClick? ReadHoverPoint(JsonNode? node) =>
        node is JsonObject { Count: 2 } obj && obj["x"] is JsonValue x && x.TryGetValue<int>(out var sx) &&
        obj["y"] is JsonValue y && y.TryGetValue<int>(out var sy) ? new PhysicalClick(sx, sy) : null;

    internal static bool IsHoverReport(JsonObject request, JsonNode? prepared, JsonObject window, JsonObject data)
    {
        if (request["hoverSelector"] is not JsonObject args || ReadHover(args) is not { } hover ||
            !JsonNode.DeepEquals(request["selectedWindow"], window) || prepared is not JsonObject permit ||
            (int?)data["timeoutMs"] != hover.TimeoutMs) return false;
        if (IsHoverDeadlineReport(request, data)) return true;
        if ((string?)data["status"] == "BLOCKED" && (string?)data["pointerMutationState"] == "unknown")
            return (string?)data["reason"] == HoverUncertain;
        if ((string?)data["status"] == "FAIL" && (string?)data["pointerMutationState"] == "moved")
            return (string?)data["phase"] == "postconditions" && JsonNode.DeepEquals(permit["point"], data["actualPointer"]);
        return (string?)data["status"] == "PASS" && (string?)data["phase"] == "complete" &&
            (string?)data["pointerMutationState"] == "moved" && (int?)data["matchCount"] == 1 &&
            (long?)data["elapsedMs"] is >= 0 and var ms && ms <= hover.TimeoutMs &&
            long.TryParse((string?)window["hwnd"], NumberStyles.None, CultureInfo.InvariantCulture, out var hwnd) && hwnd > 0 &&
            (long?)data["targetRootHwnd"] == hwnd && (long?)data["foregroundHwndBefore"] == hwnd &&
            (long?)data["foregroundHwndAfter"] == hwnd && (int?)data["targetProcessId"] == (int?)request["processId"] &&
            (bool?)data["foregroundVerified"] == true && data["focusBefore"] is JsonObject &&
            JsonNode.DeepEquals(data["focusBefore"], data["focusAfter"]) && (bool?)data["focusUnchanged"] == true &&
            JsonNode.DeepEquals(permit["resolvedSelector"], data["resolvedSelector"]) &&
            JsonNode.DeepEquals(permit["point"], data["requestedPoint"]) && JsonNode.DeepEquals(permit["point"], data["actualPointer"]) &&
            data["target"] is JsonObject && data["hitElement"] is JsonObject && data["targetRect"] is JsonObject rect &&
            ReadHoverPoint(permit["point"]) is { } point && (long?)rect["x"] is { } x && (long?)rect["y"] is { } y &&
            (long?)rect["width"] is > 0 and var width && (long?)rect["height"] is > 0 and var height &&
            point.X - x >= 0 && point.X - x < width && point.Y - y >= 0 && point.Y - y < height &&
            (string?)data["hitRelation"] is "self" or "descendant" && (bool?)data["underPointer"] == true &&
            (bool?)data["hovered"] == true && (bool?)data["click"] == false && (string?)data["button"] == "none";
    }

    internal static int ExchangeHover(Hover hover, IUIAutomation automation, IUIAutomationElement root, nint hwnd, int pid, JsonObject window,
        Func<IUIAutomationElement, bool> inWindow, Func<bool> holds, Action<JsonObject> send, Func<JsonObject?> readCommit, Func<bool> connected)
    {
        int Fail(string reason) { send(Failed(reason)); return 0; }
        var clock = Stopwatch.StartNew();
        var oldDpi = SetThreadDpiAwarenessContext(new nint(-4));
        if (oldDpi == 0) return Fail("Physical screen coordinates could not be established.");
        var dispatched = false;
        try
        {
            var walker = automation.RawViewWalker;
            bool TimeLeft() => clock.ElapsedMilliseconds < hover.TimeoutMs && connected();
            bool CheckBeforeMove(string phase)
            {
                var elapsed = clock.ElapsedMilliseconds;
                if (elapsed >= hover.TimeoutMs - HoverReserve(phase)) throw new HoverDeadlineReached(phase, elapsed);
                return connected();
            }
            (IUIAutomationElement Element, string Relation)? Hit(IUIAutomationElement target, PhysicalClick point)
            {
                var hit = automation.ElementFromPoint(new tagPOINT { x = point.X, y = point.Y });
                if (hit is null || !inWindow(hit)) return null;
                var element = hit;
                for (int i = 0; i < 64 && element is not null && (dispatched ? TimeLeft() : CheckBeforeMove("validate_target")); i++, element = walker.GetParentElement(element))
                {
                    if (automation.CompareElements(target, element) != 0) return (hit, i == 0 ? "self" : "descendant");
                    if (automation.CompareElements(root, element) != 0) break;
                }
                return null;
            }
            bool Foreground(out GuiThreadInfo gui)
            {
                gui = new() { Size = (uint)Marshal.SizeOf<GuiThreadInfo>() };
                return GetForegroundWindow() == hwnd && GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid &&
                    GetGUIThreadInfo(0, ref gui) && gui.Focus != 0 && GetAncestor(gui.Focus, 2) == hwnd && gui.Capture == 0 && (gui.Flags & 0x1e) == 0;
            }
            if (!holds() || !Foreground(out _) || !inWindow(root))
                return Fail("The selected window is not the original foreground window.");
            var selection = ResolveHover(root, hover.Criteria, automation, hwnd, pid, inWindow, CheckBeforeMove, preparing: true);
            if (selection.Element is not { } target) return Fail(selection.Reason!);
            if (!inWindow(target) || target.GetRuntimeId() is not { Length: > 0 and <= 64 } targetId ||
                target.CurrentIsOffscreen != 0) return Fail("The hover target is not visible in the selected window.");
            var bounds = HoverBounds(target);
            var point = bounds.Center;
            var desktop = Desktop.Read();
            var receiver = OwnedHit(hwnd, pid, point);
            bool OwnsPoint() => bounds.Left < bounds.Right && bounds.Top < bounds.Bottom && MonitorFromPoint(point, 0) != 0 &&
                GetClipCursor(out var clip) && clip.Contains(point) && GetWindowRect(hwnd, out var area) && area.Contains(point) &&
                receiver != 0 && OwnedHit(hwnd, pid, point) == receiver && Uncovered(hwnd, point) && Desktop.Read() == desktop;
            if (desktop.Move(point) is not { } move || !OwnsPoint() || Hit(target, point) is null || !CheckBeforeMove("validate_target"))
                return Fail("The physical point does not hit the original hover target or is covered.");
            var permit = new JsonObject
            {
                ["point"] = Position(point), ["receiver"] = (long)receiver,
                ["elementRuntimeId"] = JsonSerializer.SerializeToNode(targetId), ["resolvedSelector"] = selection.Selector,
            };
            send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["physicalHover"] = permit.DeepClone() });
            if (readCommit() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["physicalHover"], permit)) return 1;

            var fresh = ResolveHover(root, hover.Criteria, automation, hwnd, pid, inWindow, CheckBeforeMove);
            if (fresh.Element is not { } live) return Fail(fresh.Reason!);
            if (automation.CompareElements(target, live) == 0 || !inWindow(live) ||
                !targetId.AsSpan().SequenceEqual(live.GetRuntimeId()) || HoverBounds(live) != bounds ||
                !JsonNode.DeepEquals(selection.Selector, fresh.Selector) || live.CurrentIsOffscreen != 0 || Hit(live, point) is null)
                return Fail("The uniquely resolved hover target or its hit changed before movement.");
            var targetInfo = HoverElementInfo(live);
            if (!Foreground(out var guiAtFocusRead)) return Fail("The selected window lost foreground before movement.");
            var focus = automation.GetFocusedElement();
            if (focus is null || !inWindow(focus)) return Fail("Keyboard focus in the selected window could not be verified.");
            var focusBefore = HoverElementInfo(focus);
            if (Hit(live, point) is null || !holds() || !OwnsPoint() || !Foreground(out var before) || before.Focus != guiAtFocusRead.Focus ||
                GetAsyncKeyState(1) < 0 || GetAsyncKeyState(2) < 0 || GetAsyncKeyState(4) < 0 ||
                GetAsyncKeyState(5) < 0 || GetAsyncKeyState(6) < 0)
                return Fail("The foreground, receiver or mouse button state changed before movement.");
            if (!CheckBeforeMove("move_pointer")) return 1;
            if (SendDragInput(1, in move, Marshal.SizeOf<DragInput>()) != 1)
                return Fail("Windows did not accept the hover move packet.");
            dispatched = true;
            var settling = Stopwatch.StartNew();
            bool Arrived() => GetPhysicalCursorPos(out var actual) && actual == point;
            while (!Arrived() && TimeLeft() && settling.ElapsedMilliseconds < HoverSettleMs) Thread.Sleep(1);
            if (!Arrived()) return Report(HoverUnknown(hover));
            var hit = Hit(live, point);
            var hitInfo = hit is { } observed ? HoverElementInfo(observed.Element) : null;
            var afterFocus = automation.GetFocusedElement();
            var focusAfter = afterFocus is null ? null : HoverElementInfo(afterFocus);
            var sameFocus = afterFocus is not null && automation.CompareElements(focus, afterFocus) != 0 && JsonNode.DeepEquals(focusBefore, focusAfter);
            if (hit is null || !sameFocus || HoverBounds(live) != bounds || !holds() || !OwnsPoint() || !Foreground(out var after) || before.Focus != after.Focus ||
                !Arrived() || !TimeLeft())
                return Report(new JsonObject
                {
                    ["status"] = "FAIL", ["phase"] = "postconditions", ["pointerMutationState"] = "moved",
                    ["actualPointer"] = Position(point), ["timeoutMs"] = hover.TimeoutMs,
                    ["reason"] = "Pointer movement was observed but the original hit, foreground, focus or deadline could not be confirmed.",
                });
            return Report(new JsonObject
            {
                ["status"] = "PASS", ["phase"] = "complete", ["pointerMutationState"] = "moved",
                ["resolvedSelector"] = selection.Selector!.DeepClone(), ["matchCount"] = 1, ["target"] = targetInfo,
                ["targetRootHwnd"] = (long)hwnd, ["targetProcessId"] = pid,
                ["foregroundHwndBefore"] = (long)hwnd, ["foregroundHwndAfter"] = (long)hwnd, ["foregroundVerified"] = true,
                ["focusBefore"] = focusBefore, ["focusAfter"] = focusAfter, ["focusUnchanged"] = true,
                ["targetRect"] = HoverRect(bounds),
                ["requestedPoint"] = Position(point), ["actualPointer"] = Position(point),
                ["hitElement"] = hitInfo, ["hitRelation"] = hit.Value.Relation, ["underPointer"] = true, ["hovered"] = true,
                ["click"] = false, ["button"] = "none", ["timeoutMs"] = hover.TimeoutMs, ["elapsedMs"] = clock.ElapsedMilliseconds,
            });
        }
        catch (HoverDeadlineReached deadline)
        {
            return Report(HoverDeadline(hover, deadline.Phase, deadline.ElapsedMs)!);
        }
        catch (Exception ex) when (ex is not IOException)
        {
            return dispatched ? Report(HoverUnknown(hover)) : Fail("The original hover selector, hit or focus could not be verified.");
        }
        finally { _ = SetThreadDpiAwarenessContext(oldDpi); }
        int Report(JsonObject data) { send(new JsonObject { ["status"] = "complete", ["data"] = data }); return 0; }
    }
    private static (IUIAutomationElement? Element, JsonObject? Selector, string? Reason) ResolveHover(
        IUIAutomationElement root, Selector criteria, IUIAutomation automation, nint hwnd, int pid,
        Func<IUIAutomationElement, bool> inWindow, Func<string, bool> checkBudget, bool preparing = false)
    {
        var phase = "resolve_root";
        bool TimeLeft() => checkBudget(phase);
        bool Local(IUIAutomationElement element) => element.CurrentProcessId == pid &&
            (element.CurrentNativeWindowHandle == 0 || GetAncestor(new nint(element.CurrentNativeWindowHandle), 2) == hwnd);
        List<IUIAutomationElement> Find(IUIAutomationCondition condition)
        {
            var elements = root.FindAll(TreeScope.TreeScope_Descendants, condition);
            var found = new List<IUIAutomationElement>(2);
            for (int i = 0; i < elements.Length && found.Count < 2; i++)
            {
                if (!TimeLeft()) throw new IOException("The hover client disconnected during selector resolution.");
                var element = elements.GetElement(i);
                if (Local(element) && inWindow(element)) found.Add(element);
            }
            if (!TimeLeft()) throw new IOException("The hover client disconnected during selector resolution.");
            return found;
        }
        IUIAutomationCondition ById(string value) => automation.CreatePropertyCondition(30011, value);
        if (!TimeLeft()) throw new IOException("The hover client disconnected before selector resolution.");
        if (!string.IsNullOrWhiteSpace(criteria.RootId))
        {
            var scopes = Find(ById(criteria.RootId));
            if (root.CurrentAutomationId == criteria.RootId) scopes.Add(root);
            if (scopes.Count != 1) return (null, null, "The hover root selector is missing or ambiguous in the selected window.");
            root = scopes[0];
        }
        phase = "resolve_target";
        static (IUIAutomationElement?, JsonObject?, string?) Result(List<IUIAutomationElement> matches, JsonObject selector) => matches.Count == 1
            ? (matches[0], selector, null) : (null, null, "The hover target selector is ambiguous.");
        if (TimeLeft() && !string.IsNullOrWhiteSpace(criteria.AutomationId))
        {
            var condition = ById(criteria.AutomationId);
            var selector = new JsonObject { ["criterion"] = "automationId", ["automationId"] = criteria.AutomationId };
            // Preparation only proposes a point. Commit requires the full uniqueness check before any movement.
            if (preparing && root.FindFirst(TreeScope.TreeScope_Descendants, condition) is { } candidate && Local(candidate) && inWindow(candidate))
                return (candidate, selector, null);
            var matches = Find(condition);
            if (matches.Count != 0) return Result(matches, selector);
        }
        if (TimeLeft() && !string.IsNullOrWhiteSpace(criteria.XPath))
        {
            var matches = FindHoverXPath(root, automation.ControlViewWalker, criteria.XPath, Local, TimeLeft);
            if (!TimeLeft()) throw new IOException("The hover client disconnected during XPath resolution.");
            if (matches.Count != 0) return Result(matches, new JsonObject { ["criterion"] = "xpath", ["xpath"] = criteria.XPath });
        }
        if (TimeLeft() && (!string.IsNullOrWhiteSpace(criteria.Name) || !string.IsNullOrWhiteSpace(criteria.ControlType)))
        {
            var condition = string.IsNullOrWhiteSpace(criteria.Name) ? null : automation.CreatePropertyCondition(30005, criteria.Name);
            if (!string.IsNullOrWhiteSpace(criteria.ControlType))
            {
                var type = Enumerable.Range(50000, 41).FirstOrDefault(id =>
                    string.Equals(NativeUiFallbackReader.ControlTypeName(id), criteria.ControlType, StringComparison.OrdinalIgnoreCase) ||
                    id.ToString(CultureInfo.InvariantCulture) == criteria.ControlType);
                if (type == 0) return (null, null, "The hover control type is invalid.");
                var typeCondition = automation.CreatePropertyCondition(30003, type);
                condition = condition is null ? typeCondition : automation.CreateAndCondition(condition, typeCondition);
            }
            var matches = Find(condition!);
            if (matches.Count != 0) return Result(matches, new JsonObject
            {
                ["criterion"] = "name+controlType", ["name"] = criteria.Name, ["controlType"] = criteria.ControlType,
            });
        }
        return (null, null, "The hover target selector did not resolve within the selected window.");
    }

    private static List<IUIAutomationElement> FindHoverXPath(IUIAutomationElement root, IUIAutomationTreeWalker walker,
        string xpath, Func<IUIAutomationElement, bool> local, Func<bool> timeLeft)
    {
        var document = new XmlDocument();
        var scope = document.CreateDocumentFragment();
        var elements = new Dictionary<XmlNode, IUIAutomationElement> { [scope] = root };
        void ReadChildren(XmlNode parent, IUIAutomationElement element, int depth)
        {
            for (var child = walker.GetFirstChildElement(element); child is not null; child = walker.GetNextSiblingElement(child))
            {
                if (depth >= 64 || elements.Count >= 4096 || !timeLeft())
                    throw new InvalidOperationException("The complete scoped hover XPath tree could not be read.");
                if (!local(child)) continue;
                var type = NativeUiFallbackReader.ControlTypeName(child.CurrentControlType);
                var node = document.CreateElement(type.Length == 0 ? "Unknown" : type);
                node.SetAttribute("AutomationId", child.CurrentAutomationId);
                node.SetAttribute("Name", child.CurrentName);
                node.SetAttribute("ClassName", child.CurrentClassName);
                node.SetAttribute("HelpText", child.CurrentHelpText);
                elements.Add(node, child);
                parent.AppendChild(node);
                ReadChildren(node, child, depth + 1);
            }
        }
        ReadChildren(scope, root, 0);
        var matches = new List<IUIAutomationElement>(2);
        foreach (XmlNode match in scope.SelectNodes(xpath)!)
        {
            if (!elements.TryGetValue(match, out var element)) throw new XPathException("Hover XPath must select an element.");
            matches.Add(element);
            if (matches.Count == 2) break;
        }
        return matches;
    }

    private static WindowRect HoverBounds(IUIAutomationElement element)
    {
        var box = element.CurrentBoundingRectangle;
        return new(box.left, box.top, box.right, box.bottom);
    }

    private static JsonObject HoverRect(WindowRect bounds) => new()
    {
        ["x"] = bounds.Left, ["y"] = bounds.Top,
        ["width"] = (long)bounds.Right - bounds.Left, ["height"] = (long)bounds.Bottom - bounds.Top,
    };

    private static JsonObject HoverElementInfo(IUIAutomationElement element)
    {
        static string Limit(string? text) => text is { Length: > 512 } ? text[..512] : text ?? "";
        return new JsonObject
        {
            ["found"] = true, ["automationId"] = Limit(element.CurrentAutomationId), ["name"] = Limit(element.CurrentName),
            ["className"] = Limit(element.CurrentClassName), ["controlType"] = NativeUiFallbackReader.ControlTypeName(element.CurrentControlType),
            ["rect"] = HoverRect(HoverBounds(element)),
        };
    }
}
