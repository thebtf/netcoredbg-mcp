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
    private const string Wait = "runtime_smoke_wait_for_result";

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
            cursor = LifecycleCursor(data, runId, data["next_cursor"]?.GetValue<int>() ?? 0);
            next = Evidence;
            requestArguments = new JsonObject { ["run_id"] = runId, ["agent_mode"] = true, ["event_limit"] = EventLimit };
        }
        else next = RunPlan;

        string reason = runId is null ? "runtime smoke run not started" : "run is not final";
        data["agent_mode"] = Compact(next, requestArguments, cursor, new JsonObject
        {
            ["time_to_verdict_ms"] = NoData(reason),
            ["retry_count"] = NoData(runId is null ? reason : "retry count evidence is not present"),
            ["evidence_completeness"] = NoData(reason),
            ["wrong_target_prevention"] = NoData(reason),
            ["focus_foreground_checks"] = NoData(reason),
        });
    }

    internal static JsonObject ApplyCursorMark(JsonObject data)
    {
        if (data["cursor"] is not JsonObject cursor) return ApplyLifecycleObservation(data);
        var marked = (JsonObject)cursor.DeepClone();
        var arguments = new JsonObject { ["cursor"] = cursor.DeepClone(), ["agent_mode"] = true, ["event_limit"] = EventLimit };
        const string reason = "source evidence is absent";
        data["agent_mode"] = Compact(GetDelta, arguments, marked, new JsonObject
        {
            ["time_to_verdict_ms"] = NoData(reason), ["retry_count"] = NoData(reason),
            ["evidence_completeness"] = NoData(reason), ["wrong_target_prevention"] = NoData(reason),
            ["focus_foreground_checks"] = NoData(reason),
        });
        return data;
    }

    internal static JsonObject ApplyLifecycleObservation(JsonObject data, bool wait = false)
    {
        var window = data["event_cursor"]!.AsObject();
        bool found = window["oldest_cursor"] is not null;
        var events = data["events"]!.AsArray();
        bool final = data["final"]!.GetValue<bool>();
        var result = data["result"] as JsonObject;
        string reason = !found ? "runtime smoke run not found" : final ? "source evidence is absent" : "run is not final";
        var metrics = new JsonObject
        {
            ["time_to_verdict_ms"] = final && result?["elapsed_ms"] is JsonValue elapsed && elapsed.TryGetValue<long>(out long milliseconds)
                ? new JsonObject { ["status"] = "MEASURED", ["value"] = milliseconds } : NoData(reason),
            ["retry_count"] = NoData(found ? "retry count evidence is not present" : reason),
            ["evidence_completeness"] = found && final ? new JsonObject
            {
                ["status"] = result is not null && events.Count > 0 ? "COMPLETE" : "PARTIAL",
                ["signals"] = new JsonObject { ["result"] = result is not null, ["events"] = events.Count > 0, ["event_cursor"] = true },
            } : NoData(reason),
            ["wrong_target_prevention"] = NoData(found && final ? "wrong-target prevention evidence is not present" : reason),
            ["focus_foreground_checks"] = NoData(found && final ? "focus/foreground evidence is not present" : reason),
        };
        if (!found)
        {
            data["agent_mode"] = Compact(RunPlan, null, null, metrics);
            return data;
        }

        // The window's high-water mark can include events the caller has not read yet.
        var next = events.Count > 0 ? events[^1]!["cursor"]!.GetValue<int>() : window["after_cursor"]!.GetValue<int>();
        var cursor = data["cursor"] as JsonObject ?? LifecycleCursor(window, data["run_id"]!.GetValue<string>(), next);
        if (cursor["after_cursor"]!.GetValue<int>() != next)
        {
            cursor["after_cursor"] = next;
            cursor["next_cursor"] = next;
        }
        if (wait && final && data["contaminated"]?.GetValue<bool>() == true && Text(data["cleanup_contract"]?["next_action"]) == Cleanup)
        {
            data["agent_mode"] = Compact(Cleanup, new JsonObject(), cursor.Parent is null ? cursor : (JsonObject)cursor.DeepClone(), metrics);
            return data;
        }
        bool waiting = wait && !final && (window["sources"]?["app_diagnostics"]?["entry_count"]?.GetValue<int>() ?? 0) == 0;
        var arguments = waiting ? new JsonObject
        {
            ["run_id"] = cursor["run_id"]!.GetValue<string>(), ["after_cursor"] = next,
            ["agent_mode"] = true, ["event_limit"] = EventLimit, ["timeout_ms"] = 5000, ["poll_interval_ms"] = 500,
        } : new JsonObject { ["cursor"] = cursor.DeepClone(), ["agent_mode"] = true, ["event_limit"] = EventLimit };
        data["agent_mode"] = Compact(waiting ? Wait : GetDelta, arguments, cursor.Parent is null ? cursor : (JsonObject)cursor.DeepClone(), metrics);
        return data;
    }

    private static JsonObject Compact(string next, JsonObject? requestArguments, JsonObject? cursor, JsonObject metrics)
    {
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
            ["metrics"] = metrics,
            ["event_cursor_tools"] = new JsonArray(MarkCursor, GetDelta),
        };
        if (requestArguments is not null) guidance["next_request"] = new JsonObject { ["tool"] = next, ["arguments"] = requestArguments };
        if (cursor is not null) guidance["cursor"] = cursor;
        return guidance;
    }

    private static JsonObject NoData(string reason) => new() { ["status"] = Missing, ["reason"] = reason };

    private static JsonObject LifecycleCursor(JsonObject data, string runId, int next)
    {
        var cursor = new JsonObject
        {
            ["run_id"] = runId, ["after_cursor"] = next, ["next_cursor"] = next,
            ["oldest_cursor"] = data["oldest_cursor"]?.DeepClone(), ["dropped_count"] = data["dropped_count"]?.GetValue<int>() ?? 0,
            ["stale_cursor"] = data["stale_cursor"]?.GetValue<bool>() ?? false,
        };
        if (data["sources"] is JsonObject sources) cursor["sources"] = sources.DeepClone();
        return cursor;
    }

    private static string? Text(JsonNode? node) => node is JsonValue { } value && value.TryGetValue<string>(out var text) ? text : null;
}
