using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class NativeSelectorClickWire
{
    internal const string Tool = "ui_click";
    internal const string Prepare = "prepare_owned_selector_click";

    internal static bool ValidSelector(JsonObject selector) => selector.Count is > 0 and <= 5 &&
        selector.All(p => p.Key is "automation_id" or "name" or "control_type" or "root_id" or "xpath" &&
            p.Value is JsonValue value && value.TryGetValue<string>(out var text) && !string.IsNullOrWhiteSpace(text));

    internal static string? ExactId(JsonObject selector) => selector.Count == 1 ? (string?)selector["automation_id"] : null;
    internal static bool IsRuntimeId(JsonNode? node) => node is JsonArray { Count: >= 1 and <= 64 } ids &&
        ids.All(id => id is JsonValue value && value.TryGetValue<int>(out _));

    internal static bool MatchesPrepared(JsonObject request, JsonNode? payload)
    {
        if (payload is not JsonObject { Count: 5 } permit || request["selector"] is not JsonObject selector ||
            !JsonNode.DeepEquals(selector, permit["selector"]) || !IsRuntimeId(permit["elementRuntimeId"]) ||
            !IsRuntimeId(permit["scopeRuntimeId"])) return false;
        return (string?)permit["route"] switch
        {
            "invoke" => ExactId(selector) is not null && permit.ContainsKey("point") && permit["point"] is null,
            "physical" => permit["point"] is JsonObject { Count: 4 } point && ReadPoint(point, "x", out _) && ReadPoint(point, "y", out _) &&
                point["dpi"] is JsonValue dpi && dpi.TryGetValue<uint>(out var scale) && scale > 0 &&
                point["receiver"] is JsonValue receiver && receiver.TryGetValue<long>(out var hwnd) && hwnd != 0,
            _ => false,
        };
    }

    internal static bool MatchesReport(JsonObject request, JsonNode? payload, JsonObject data)
    {
        if (!MatchesPrepared(request, payload)) return false;
        var exact = ExactId((JsonObject)request["selector"]!);
        var stealth = (bool)request["stealth"]!;
        if ((string?)payload!["route"] == "invoke") return JsonNode.DeepEquals(InvokeResult(exact!, stealth), data);
        if (!ReadPoint(payload["point"], "x", out var x) || !ReadPoint(payload["point"], "y", out var y)) return false;
        int duration = 0;
        if (exact is not null && stealth && (!ReadPoint(data, "flash_ms", out duration) || duration < 0)) return false;
        return JsonNode.DeepEquals(PhysicalResult(exact, stealth, x, y, duration), data);
    }

    internal const string ForegroundTrace = "selectorForeground";

    internal static bool MatchesForegroundTrace(JsonNode? trace, JsonObject request, JsonObject window, string? status)
    {
        static bool Phase(JsonNode? node) => node is JsonObject { Count: 2 } row &&
            row["tick"] is JsonValue tick && tick.TryGetValue<uint>(out _) &&
            row["hwnd"] is JsonValue hwnd && hwnd.TryGetValue<long>(out _);

        return status is "complete" or "unknown" && trace is JsonObject { Count: 7 } row &&
            row["targetHwnd"] is JsonValue target && target.TryGetValue<long>(out var targetHwnd) &&
            long.TryParse((string?)window["hwnd"], System.Globalization.NumberStyles.None, System.Globalization.CultureInfo.InvariantCulture,
                out var selectedHwnd) && targetHwnd == selectedHwnd &&
            row["targetPid"] is JsonValue pid && pid.TryGetValue<int>(out var targetPid) && targetPid == (int?)request["processId"] &&
            row["pinnedHwnd"] is JsonValue pinned && pinned.TryGetValue<long>(out var pinnedHwnd) && pinnedHwnd != 0 &&
            row["restorationConfirmed"] is JsonValue confirmed && confirmed.TryGetValue<bool>(out var restored) &&
            restored == (status == "complete") && Phase(row["dispatch"]) && Phase(row["returned"]) && Phase(row["restored"]);
    }

    private static bool ReadPoint(JsonNode? value, string key, out int result)
    {
        result = 0;
        return value?[key] is JsonValue integer && integer.TryGetValue(out result);
    }

    internal static JsonObject InvokeResult(string id, bool stealth)
    {
        var data = new JsonObject { ["clicked"] = true, ["automationId"] = id, ["method"] = "InvokePattern" };
        if (stealth) data["mode"] = "stealth";
        return data;
    }

    internal static JsonObject PhysicalResult(string? id, bool stealth, int x, int y, int flashMs)
    {
        if (id is null) return new JsonObject { ["clicked"] = true, ["method"] = "element_search" };
        var data = new JsonObject { ["clicked"] = true, ["automationId"] = id, ["method"] = stealth ? "flash-focus" : "MouseClick", ["x"] = x, ["y"] = y };
        if (stealth) { data["mode"] = "flash-focus"; data["flash_ms"] = flashMs; }
        return data;
    }
}
