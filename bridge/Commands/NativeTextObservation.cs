using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal sealed class NativeTextLimitException() : InvalidOperationException("The text exceeds the observation limit.") { }

internal static class NativeTextObservation
{
    internal const string Extract = "text_extract", State = "text_state";
    internal static readonly string[] Fields = ["focus", "selection", "value", "text", "enabled", "visible"];

    // A provider may return fewer characters than requested. Read one extra so a truncated prefix
    // is never published as a complete string or a selection offset. The wire still enforces bytes.
    internal static string? Complete(string? text) => text?.Length > DiscoveryResponseJson.MaximumObservationFrameBytes
        ? throw new NativeTextLimitException() : text;

    internal static JsonObject Range(int? start, int? end, string? text, int count)
    {
        var range = new JsonObject { ["supported"] = true, ["source"] = "TextPattern", ["range_count"] = count };
        if (start is { } s) range["start"] = s;
        if (end is { } e) range["end"] = e;
        if (start.HasValue && end.HasValue) range["length"] = Math.Max(0, end.Value - start.Value);
        if (text is not null) range["selected_text"] = Complete(text);
        return range;
    }

    internal static JsonObject AssertSelection(JsonObject state, long start, long end)
    {
        if ((string?)state["status"] != "PASS") return state;
        var found = state["selection"] as JsonObject;
        var expected = new JsonObject { ["start"] = start, ["end"] = end };
        var result = new JsonObject { ["expected_selection"] = expected, ["selector"] = state["selector"]?.DeepClone() };
        var actual = found?.DeepClone().AsObject() ?? new JsonObject();
        result["actual_selection"] = actual;
        if ((bool?)found?["supported"] != true || (int?)found?["range_count"] != 1 ||
            found?["start"] is not JsonValue a || !a.TryGetValue<int>(out var s) ||
            found["end"] is not JsonValue b || !b.TryGetValue<int>(out var e))
        {
            if (found is not null && !actual.ContainsKey("source") && state["source"] is { } source) actual["source"] = source.DeepClone();
            result["status"] = "BLOCKED";
            result["matched"] = false;
            result["reason"] = "TextBox selection evidence unavailable";
            result["state"] = state.DeepClone();
            return result;
        }
        var matched = s == start && e == end;
        result["status"] = matched ? "PASS" : "FAIL";
        result["matched"] = matched;
        if (!matched) result["reason"] = "selection mismatch";
        return result;
    }

    internal static JsonObject Failure(string code, int? matches = null)
    {
        var data = new JsonObject { ["failure"] = code };
        if (matches is { } count) data["matches"] = count;
        return data;
    }

    internal static bool IsFieldFailure(JsonObject data) => data["failure"] is JsonValue value && value.TryGetValue<string>(out var reason) && reason switch
    {
        "primary_missing" or "primary_root_missing" or "primary_root_ambiguous" or "primary_invalid_type" or
        "fallback_xpath" or "fallback_missing" or "fallback_root_missing" => data.Count == 1,
        "fallback_ambiguous" or "fallback_root_ambiguous" => data.Count == 2 && data["matches"] is JsonValue n && n.TryGetValue<int>(out var count) && count is >= 2 and <= 4096,
        _ => false
    };

    internal static bool IsFieldReply(string tool, JsonObject data)
    {
        static bool String(JsonNode? v) => v is JsonValue j && j.TryGetValue<string>(out _);
        static bool Bool(JsonNode? v) => v is JsonValue j && j.TryGetValue<bool>(out _);
        static bool Index(JsonNode? v) => v is JsonValue j && j.TryGetValue<int>(out var i) && i >= 0;
        if (tool == Extract) return data.Count == 2 && String(data["text"]) && String(data["source"]) &&
            (string?)data["source"] is "ValuePattern" or "TextPattern" or "Name" or "WindowText" or "LegacyIAccessible.Name" or "LegacyIAccessible.Value" or "TextDescendants" or "None";
        if (tool != State || !String(data["status"])) return false;
        if ((string?)data["status"] == "BLOCKED") return data.Count == 4 && Bool(data["unsupported"]) && (bool?)data["unsupported"] == true &&
            String(data["backend"]) && (string?)data["backend"] == "pywinauto" && String(data["reason"]) &&
            (string?)data["reason"] == "FlaUI bridge required for focused UI evidence. The pywinauto backend cannot provide bounded field proof.";
        if ((string?)data["status"] != "PASS" || !String(data["text"]) || !data.ContainsKey("value") ||
            data["value"] is not null && !String(data["value"]) || !Bool(data["enabled"]) || !Bool(data["visible"]) || !String(data["source"]) ||
            data["selection"] is not JsonObject selection || data.Any(p => p.Key is not ("status" or "text" or "value" or "enabled" or "visible" or "source" or "selection" or "focus_within" or "caret_index"))) return false;
        if ((selection.ContainsKey("start") || selection.ContainsKey("end")) && (!Bool(selection["supported"]) || (bool?)selection["supported"] != true ||
            !Index(selection["range_count"]) || (int?)selection["range_count"] < 1 || !String(selection["source"]) || (string?)selection["source"] != "TextPattern")) return false;
        return (!data.ContainsKey("focus_within") || Bool(data["focus_within"])) && (!data.ContainsKey("caret_index") || Index(data["caret_index"])) &&
            selection.All(p => p.Key switch
            {
                "start" or "end" or "length" or "range_count" => Index(p.Value),
                "source" or "selected_text" => String(p.Value),
                "supported" or "selected" => Bool(p.Value),
                _ => false
            });
    }

    internal static JsonObject QueryFailure(JsonObject selector, string error) => new()
    {
        ["status"] = "BLOCKED",
        ["reason"] = "TextBox state query_ui raised exception: " + error,
        ["requested"] = new JsonObject { ["selector"] = selector, ["fields"] = System.Text.Json.JsonSerializer.SerializeToNode(Fields) },
        ["accepted"] = new JsonObject { ["backend"] = "connected UI backend supporting query_ui" },
        ["next_step"] = "Inspect UI backend or bridge transport diagnostics."
    };
}
