using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

/// <summary>
/// Classifies one observer window into the released public `run_confidence` record. The mapping
/// matches the installed reference: a PASS is only clean when the window carried an event stream,
/// observed input is DIRTY_UNPROVEN, and every malformed or unavailable record is UNPROVEN.
/// </summary>
internal static class LegacyRuntimeSmokeConfidence
{
    internal const string CleanProven = "CLEAN_PROVEN";
    internal const string DirtyUnproven = "DIRTY_UNPROVEN";
    internal const string Unproven = "UNPROVEN";

    internal const string RestartGuidance =
        "Connect runtime.input_monitor.check or restart the scenario after removing external operator input.";

    internal static bool Requested(JsonNode? policy) =>
        policy is JsonObject confidence && confidence["no_operator"]?.GetValueKind() == JsonValueKind.True;

    internal static JsonObject FromWindow(JsonObject window)
    {
        string? status = Text(window["status"]);
        if (status is null) return UnprovenResult("input monitor returned no status", "monitor_malformed_result");
        string normalized = status.ToUpperInvariant();
        if (normalized == "PASS")
        {
            if (!HasEventStream(window))
                return Clean(Text(window["basis"]) ?? "external_input_monitor");
            return FromEventStream(window);
        }
        if (normalized is "DIRTY" or DirtyUnproven)
            return Dirty(window, Text(window["basis"]) ?? "win32_raw_input", Text(window["source"]) ?? "unattributable",
                observed: (window["monitor"]?["events"] as JsonArray)?.OfType<JsonObject>().FirstOrDefault());
        if (normalized == "BLOCKED")
        {
            string? reason = Text(window["reason"]);
            if (reason is null) return UnprovenResult("input monitor blocked", "monitor_blocked");
            bool unavailable = Text(window["basis"]) is "monitor_unavailable" || Text(window["basis"]) is null;
            return UnprovenResult(reason, unavailable ? "monitor_unavailable" : "monitor_blocked");
        }
        return UnprovenResult($"input monitor returned unsupported status: {normalized}", "monitor_unsupported_status");
    }

    internal static JsonObject BlockedDetails(JsonObject confidence)
    {
        string classification = Text(confidence["classification"]) ?? Unproven;
        return new JsonObject
        {
            ["reason"] = classification == DirtyUnproven
                ? "operator input contaminated the scenario"
                : "operator-free scenario confidence is unproven",
            ["requested"] = new JsonObject { ["run_confidence"] = new JsonObject { ["no_operator"] = true } },
            ["accepted"] = new JsonObject { ["classification"] = classification, ["product_verdict_allowed"] = false },
            ["next_step"] = Text(confidence["restart_guidance"]) ?? RestartGuidance,
        };
    }

    internal static JsonObject? Aggregate(IEnumerable<JsonObject?> records)
    {
        var present = records.OfType<JsonObject>().ToList();
        foreach (string classification in new[] { DirtyUnproven, Unproven })
        {
            var match = present.FirstOrDefault(row => Text(row["classification"]) == classification);
            if (match is not null) return (JsonObject)match.DeepClone();
        }
        var clean = present.FirstOrDefault(row => Text(row["classification"]) == CleanProven);
        return clean is not null
            ? (JsonObject)clean.DeepClone()
            : UnprovenResult("input monitor did not produce confidence evidence", "monitor_not_observed");
    }

    private static JsonObject FromEventStream(JsonObject window)
    {
        if (window["monitor"] is not JsonObject monitor || monitor["events"] is not JsonArray events)
            return Dirty(window, Text(window["basis"]) ?? "input_event_stream", "unattributable",
                "input event stream contained malformed events");
        foreach (var entry in events)
        {
            if (entry is not JsonObject observed)
                return Dirty(window, "input_event_stream", "unattributable", "input event stream contained malformed events");
            string source = Text(observed["source"]) ?? (observed["injected"]?.GetValueKind() == JsonValueKind.True
                ? "foreign_injected" : "physical");
            if (source != "runner_injected")
                return Dirty(window, Text(window["basis"]) ?? "input_event_stream", source, null, observed);
        }
        return Clean(Text(window["basis"]) ?? "input_event_stream");
    }

    private static bool HasEventStream(JsonObject window) =>
        window["monitor"] is JsonObject monitor && monitor.ContainsKey("events");

    private static JsonObject Clean(string basis) => new()
    {
        ["classification"] = CleanProven,
        ["product_verdict_allowed"] = true,
        ["basis"] = basis,
    };

    private static JsonObject Dirty(JsonObject window, string basis, string source, string? summary = null,
        JsonObject? observed = null)
    {
        var contamination = new JsonObject
        {
            ["source"] = Text(window["source"]) ?? source,
            ["window"] = Text(window["window"]) ?? "unknown",
        };
        if (observed is not null) contamination["event"] = observed.DeepClone();
        string? detail = summary ?? Text(window["summary"]);
        if (detail is not null) contamination["summary"] = detail;
        return new JsonObject
        {
            ["classification"] = DirtyUnproven,
            ["product_verdict_allowed"] = false,
            ["basis"] = basis,
            ["contamination"] = contamination,
            ["restart_guidance"] = "Restart the scenario from the beginning after external operator input stops.",
        };
    }

    private static JsonObject UnprovenResult(string reason, string basis) => new()
    {
        ["classification"] = Unproven,
        ["product_verdict_allowed"] = false,
        ["basis"] = basis,
        ["reason"] = reason,
        ["restart_guidance"] = RestartGuidance,
    };

    private static string? Text(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
