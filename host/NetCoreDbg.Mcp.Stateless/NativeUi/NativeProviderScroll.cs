using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using Interop.UIAutomationClient;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class NativeProviderScroll
{
    internal const string Tool = "ui_scroll";
    internal const string Description = "Scroll a UI control.\n\n        Note: If app is STOPPED at breakpoint, resume with continue_execution() first.\n\n        Args:\n            automation_id: AutomationId of the scrollable control\n            direction: \"up\", \"down\", \"left\", \"right\"\n            amount: Number of scroll units (default 3)\n        ";
    internal const string Schema = """{"properties":{"amount":{"default":3,"title":"Amount","type":"integer"},"automation_id":{"title":"Automation Id","type":"string"},"direction":{"default":"down","title":"Direction","type":"string"}},"required":["automation_id"],"title":"ui_scrollArguments","type":"object"}""";
    internal const string Unconfirmed = "The scroll outcome could not be confirmed; do not automatically retry.";

    internal static bool TryReadArguments(Dictionary<string, JsonElement> args, out JsonObject selector)
    {
        selector = null!;
        if (args.Keys.Any(key => key is not ("automation_id" or "direction" or "amount")) ||
            !args.TryGetValue("automation_id", out var rawId) || rawId.ValueKind != JsonValueKind.String ||
            rawId.GetString() is not { Length: > 0 } id || string.IsNullOrWhiteSpace(id)) return false;
        var direction = "down";
        if (args.TryGetValue("direction", out var rawDirection))
        {
            if (rawDirection.ValueKind != JsonValueKind.String || rawDirection.GetString() is not ("up" or "down" or "left" or "right")) return false;
            direction = rawDirection.GetString()!;
        }
        long amount = 3;
        if (args.TryGetValue("amount", out var rawAmount) && !JsonIntegerInput.TryRead(rawAmount, out amount)) return false;
        selector = new JsonObject { ["automation_id"] = id, ["direction"] = direction, ["amount"] = amount };
        return true;
    }

    internal static bool IsReport(JsonObject request, JsonObject body) =>
        request["scrollSelector"] is JsonObject selector && body.Count == 3 &&
        body["scrolled"] is JsonValue applied && applied.TryGetValue<bool>(out var success) && success &&
        JsonNode.DeepEquals(body["direction"], selector["direction"]) && JsonNode.DeepEquals(body["amount"], selector["amount"]);

    internal static int Exchange(JsonObject selector, CUIAutomation8Class automation, IntPtr hwnd, int processId, int[] rootId,
        IUIAutomationElement root, JsonObject window, Func<bool> sessionHolds, Func<IUIAutomationElement, bool> holdsRoot,
        Func<IUIAutomationElement, bool> inPinnedRoot, Action<JsonObject> send, Func<JsonObject?> read)
    {
        int Fail(string message) { send(new JsonObject { ["status"] = "failed", ["message"] = message }); return 0; }
        if (selector.Count != 3 || (string?)selector["automation_id"] is not { Length: > 0 } id || string.IsNullOrWhiteSpace(id) ||
            (string?)selector["direction"] is not ("up" or "down" or "left" or "right") ||
            !JsonIntegerInput.TryRead(selector["amount"], out var amount)) return 1;
        var direction = (string)selector["direction"]!;
        var horizontal = direction is "left" or "right";
        var forward = direction is "down" or "right";
        var step = forward ? ScrollAmount.ScrollAmount_LargeIncrement : ScrollAmount.ScrollAmount_LargeDecrement;
        const ScrollAmount none = ScrollAmount.ScrollAmount_NoAmount;
        bool IsRootCurrent(IUIAutomationElement current) => sessionHolds() && holdsRoot(current) && rootId.AsSpan().SequenceEqual(current.GetRuntimeId());
        NativeUiFallbackReader.SearchResult Find(IUIAutomationElement current) =>
            NativeUiFallbackReader.Search(automation, current, id, null, null, processId, hwnd, mode: NativeUiFallbackReader.SearchMode.RealizedFocus);
        static IUIAutomationScrollPattern? Pattern(IUIAutomationElement e) =>
            e.GetCurrentPattern(UIA_PatternIds.UIA_ScrollPatternId) as IUIAutomationScrollPattern;
        double? ReadPosition(IUIAutomationScrollPattern provider)
        {
            if ((horizontal ? provider.CurrentHorizontallyScrollable : provider.CurrentVerticallyScrollable) == 0) return null;
            var percent = horizontal ? provider.CurrentHorizontalScrollPercent : provider.CurrentVerticalScrollPercent;
            return percent is >= 0 and <= 100 ? percent : null;
        }

        if (!IsRootCurrent(root)) return Fail("The scroll window changed before preparation.");
        var found = Find(root);
        if (found.Outcome != NativeUiFallbackReader.SearchOutcome.Unique || found.Element is not { } element)
            return Fail(found.Outcome switch
            {
                NativeUiFallbackReader.SearchOutcome.Missing => "No matching scroll control was found.",
                NativeUiFallbackReader.SearchOutcome.Ambiguous => "The scroll selector is ambiguous.",
                _ => "The scroll selector could not be verified."
            });
        var elementId = element.GetRuntimeId();
        if (elementId is not { Length: > 0 and <= 64 } || !inPinnedRoot(element) || !IsRootCurrent(root))
            return Fail("The scroll control was not verified in the selected window.");
        if (Pattern(element) is not { } initial || ReadPosition(initial) is null)
            return Fail("The control does not support scrolling on the requested axis.");

        var runtime = JsonSerializer.SerializeToNode(elementId);
        send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["elementRuntimeId"] = runtime });
        if (read() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
            !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["elementRuntimeId"], runtime)) return 1;

        var liveRoot = automation.ElementFromHandle(hwnd);
        if (!IsRootCurrent(liveRoot) || automation.CompareElements(root, liveRoot) == 0 || Find(liveRoot) is not
            { Outcome: NativeUiFallbackReader.SearchOutcome.Unique, Element: { } live } || automation.CompareElements(element, live) == 0)
            return Fail("The scroll control changed before dispatch.");
        bool Current() => IsRootCurrent(liveRoot) && inPinnedRoot(live) && live.CurrentAutomationId == id &&
            elementId.AsSpan().SequenceEqual(live.GetRuntimeId());
        if (!Current() || Pattern(live) is not { } provider || ReadPosition(provider) is not { } position)
            return Fail("The scroll control changed before dispatch.");

        var deadline = Stopwatch.StartNew();
        for (long page = 0; page < amount && position != (forward ? 100 : 0); page++)
        {
            if (deadline.ElapsedMilliseconds >= 8000 || !Current()) return Fail(page == 0 ? "The scroll control changed before dispatch." : Unconfirmed);
            provider.Scroll(horizontal ? step : none, horizontal ? none : step);
            var started = Stopwatch.GetTimestamp();
            while (true)
            {
                if (!Current() || ReadPosition(provider) is not { } observed) return Fail(Unconfirmed);
                if (forward ? observed > position : observed < position)
                {
                    position = observed;
                    break;
                }
                if (observed != position || Stopwatch.GetElapsedTime(started).TotalMilliseconds >= 750) return Fail(Unconfirmed);
                Thread.Sleep(15);
            }
        }

        if (!Current()) return Fail(Unconfirmed);
        send(new JsonObject
        {
            ["status"] = "complete",
            ["data"] = new JsonObject { ["scrolled"] = true, ["direction"] = direction, ["amount"] = amount }
        });
        return 0;
    }
}
