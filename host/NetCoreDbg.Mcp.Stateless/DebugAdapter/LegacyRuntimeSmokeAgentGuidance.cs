using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacyRuntimeSmokeAgentGuidance
{
    private const int EventLimit = 20;
    private const string Missing = "NO DATA";
    private const string RunPlan = "runtime_smoke_run_plan";
    private const string RunProbe = "runtime_smoke_run_probe";
    private const string ValidateProbe = "runtime_smoke_validate_probe";
    private const string Evidence = "runtime_smoke_evidence_bundle";
    private const string Cleanup = "runtime_smoke_cleanup_contract";
    private const string MarkCursor = "runtime_smoke_mark_event_cursor";
    private const string GetDelta = "runtime_smoke_get_event_delta";

    internal static void ApplyAdmission(string tool, IReadOnlyDictionary<string, JsonElement> arguments, JsonObject data)
    {
        if (!arguments.TryGetValue("agent_mode", out var enabled) || enabled.ValueKind != JsonValueKind.True) return;
        string? runId = Text(data["run_id"]) ?? Text(data["active_run_id"]);
        JsonObject? cursor = null;
        JsonObject? requestArguments = null;
        string next;
        if ((tool == ValidateProbe || tool == RunProbe && !data.ContainsKey("validation")) &&
            arguments.TryGetValue("probe", out var probe) && probe.ValueKind == JsonValueKind.Object)
        {
            next = data["can_run"]?.GetValue<bool>() == true ? RunProbe : ValidateProbe;
            requestArguments = new JsonObject { ["probe"] = JsonNode.Parse(probe.GetRawText()), ["agent_mode"] = true };
            foreach (string key in new[] { "name", "budgets", "tracepoint_guard" })
                if (arguments.TryGetValue(key, out var value) && value.ValueKind != JsonValueKind.Null)
                    requestArguments[key] = JsonNode.Parse(value.GetRawText());
            if (arguments.TryGetValue("phase", out var phase) && phase.ValueKind == JsonValueKind.String && phase.GetString() != "after")
                requestArguments["phase"] = phase.GetString();
            if (arguments.TryGetValue("debug_preflight", out var preflight) && preflight.ValueKind == JsonValueKind.True)
                requestArguments["debug_preflight"] = true;
        }
        else if (data["contaminated"]?.GetValue<bool>() == true)
        {
            next = Cleanup;
            requestArguments = new JsonObject();
        }
        else if (runId is not null)
        {
            cursor = AdmissionCursor(data, runId);
            next = Evidence;
            requestArguments = new JsonObject { ["run_id"] = runId, ["agent_mode"] = true, ["event_limit"] = EventLimit };
        }
        else next = RunPlan;

        string reason = runId is null ? "runtime smoke run not started" : "run is not final";
        var guidance = new JsonObject
        {
            ["profile"] = "compact",
            ["defaults"] = new JsonObject
            {
                ["profile"] = "agent", ["timeout_ms"] = 5000, ["poll_interval_ms"] = 500, ["event_limit"] = EventLimit,
                ["raw_evidence"] = new JsonObject
                {
                    ["include_raw_dumps"] = false, ["tree_dump_policy"] = "omit", ["screenshot_policy"] = "artifact-reference",
                },
                ["verdicts"] = new JsonArray("PASS", "FAIL", "BLOCKED", "INVALID_SETUP", "ERROR"),
                ["single_flight"] = new JsonObject { ["overlap"] = "reject", ["returns_active_run"] = true },
                ["cleanup"] = new JsonObject { ["require_cleanup_contract"] = true, ["surface_contamination"] = true },
            },
            ["primary_next_action"] = next,
            ["metrics_contract"] = new JsonObject
            {
                ["fields"] = new JsonArray("time_to_verdict_ms", "retry_count", "evidence_completeness", "wrong_target_prevention", "focus_foreground_checks"),
                ["missing_state"] = Missing,
            },
            ["metrics"] = new JsonObject
            {
                ["time_to_verdict_ms"] = NoData(reason),
                ["retry_count"] = NoData(runId is null ? reason : "retry count evidence is not present"),
                ["evidence_completeness"] = NoData(reason),
                ["wrong_target_prevention"] = NoData(reason),
                ["focus_foreground_checks"] = NoData(reason),
            },
            ["event_cursor_tools"] = new JsonArray(MarkCursor, GetDelta),
        };
        if (requestArguments is not null) guidance["next_request"] = new JsonObject { ["tool"] = next, ["arguments"] = requestArguments };
        if (cursor is not null) guidance["cursor"] = cursor;
        data["agent_mode"] = guidance;

        static JsonObject NoData(string reason) => new() { ["status"] = Missing, ["reason"] = reason };
    }

    private static JsonObject AdmissionCursor(JsonObject data, string runId)
    {
        var next = data["next_cursor"]?.GetValue<int>() ?? 0;
        return new JsonObject
        {
            ["run_id"] = runId, ["after_cursor"] = next, ["next_cursor"] = next,
            ["oldest_cursor"] = data["oldest_cursor"]?.DeepClone(), ["dropped_count"] = data["dropped_count"]?.GetValue<int>() ?? 0,
            ["stale_cursor"] = data["stale_cursor"]?.GetValue<bool>() ?? false,
        };
    }

    private static string? Text(JsonNode? node) => node is JsonValue { } value && value.TryGetValue<string>(out var text) ? text : null;
}
