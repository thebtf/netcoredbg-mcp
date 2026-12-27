using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacyRuntimeSmokeFacade
{
    private readonly LegacyRuntimeSmokeRuns _runs;

    internal LegacyRuntimeSmokeFacade() : this(new LegacyRuntimeSmokeRuns()) { }
    internal LegacyRuntimeSmokeFacade(LegacyRuntimeSmokeRuns runs) => _runs = runs;

    internal sealed record Prepared(JsonObject? Plan, JsonObject Data, string? ProjectRoot = null);

    internal static bool IsTool(string name) => name is "runtime_smoke_validate_plan" or "runtime_smoke_validate_probe" or "runtime_smoke_run_probe"
        or "runtime_smoke_run_plan" or "runtime_smoke_get_result" or "runtime_smoke_wait_for_result" or "runtime_smoke_stop"
        or "runtime_smoke_start" or "runtime_smoke_evidence_bundle" or "runtime_smoke_tail_events"
        or "runtime_smoke_mark_event_cursor" or "runtime_smoke_get_event_delta" or "runtime_smoke_cleanup_contract";

    internal static bool RequiresOwner(string name) => name is not ("runtime_smoke_validate_probe" or "runtime_smoke_validate_plan") && IsTool(name);

    internal static bool IsReadOnly(string name) => name is "runtime_smoke_validate_plan" or "runtime_smoke_validate_probe" or "runtime_smoke_get_result"
        or "runtime_smoke_wait_for_result" or "runtime_smoke_evidence_bundle" or "runtime_smoke_tail_events"
        or "runtime_smoke_mark_event_cursor" or "runtime_smoke_get_event_delta";

    internal static bool ValidArguments(string name, IReadOnlyDictionary<string, JsonElement> arguments)
    {
        foreach (var key in arguments.Keys)
        {
            var valid = name switch
            {
                "runtime_smoke_validate_probe" or "runtime_smoke_run_probe" => key is "probe" or "name" or "phase" or "budgets" or "debug_preflight" or "tracepoint_guard" or "agent_mode",
                "runtime_smoke_validate_plan" => key is "plan" or "plan_path",
                "runtime_smoke_run_plan" => key is "plan" or "plan_path" or "agent_mode",
                "runtime_smoke_start" => key == "plan",
                "runtime_smoke_evidence_bundle" => key is "run_id" or "after_cursor" or "event_limit" or "agent_mode",
                "runtime_smoke_tail_events" => key is "run_id" or "after_cursor" or "limit",
                "runtime_smoke_mark_event_cursor" => key is "run_id" or "agent_mode" or "include_debug_output" or "include_trace_source" or "include_app_diagnostics",
                "runtime_smoke_get_event_delta" => key is "cursor" or "event_limit" or "agent_mode",
                "runtime_smoke_cleanup_contract" => false,
                "runtime_smoke_get_result" or "runtime_smoke_stop" => key == "run_id",
                "runtime_smoke_wait_for_result" => key is "run_id" or "timeout_ms" or "poll_interval_ms" or "after_cursor" or "event_limit" or "agent_mode",
                _ => false,
            };
            if (!valid) return false;
        }
        return true;
    }

    internal async Task<Prepared> PrepareAsync(string name, IReadOnlyDictionary<string, JsonElement> arguments,
        Func<CancellationToken, ValueTask<string?>> resolveRoot, CancellationToken token)
    {
        if (arguments.TryGetValue("agent_mode", out var agentMode) && agentMode.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
            return new(null, Invalid("agent_mode must be a boolean"));

        if (name is "runtime_smoke_validate_probe" or "runtime_smoke_run_probe")
        {
            foreach (var (key, value) in arguments)
            {
                var valid = key switch
                {
                    "name" => value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                    "phase" => value.ValueKind == JsonValueKind.String,
                    "budgets" or "tracepoint_guard" => value.ValueKind is JsonValueKind.Object or JsonValueKind.Null,
                    "debug_preflight" => value.ValueKind is JsonValueKind.True or JsonValueKind.False,
                    _ => true,
                };
                if (!valid) return new(null, Invalid($"{key} has an invalid type"));
            }
            if (!arguments.TryGetValue("probe", out var rawProbe) || rawProbe.ValueKind != JsonValueKind.Object)
                return new(null, Invalid("probe must be an object"));
            var options = new JsonObject();
            foreach (var key in new[] { "name", "phase", "budgets", "debug_preflight", "tracepoint_guard" })
                if (arguments.TryGetValue(key, out var value)) options[key] = JsonNode.Parse(value.GetRawText());
            try
            {
                var probe = JsonNode.Parse(rawProbe.GetRawText())!.AsObject();
                var (plan, validation) = LegacyRuntimeSmokeProbe.Prepare(probe, options);
                if (name != "runtime_smoke_run_probe" || !CanRun(validation)) return new(null, validation);
                var root = LegacyRuntimeSmokeFileRunner.RequiresProjectRoot(plan)
                    ? await resolveRoot(token).ConfigureAwait(false) : null;
                return new(plan, validation, root);
            }
            catch (ArgumentException exception)
            {
                return new(null, Invalid(exception.Message));
            }
        }

        var hasPlan = arguments.TryGetValue("plan", out var rawPlan) && rawPlan.ValueKind != JsonValueKind.Null;
        var hasPath = arguments.TryGetValue("plan_path", out var rawPath) && rawPath.ValueKind == JsonValueKind.String && !string.IsNullOrEmpty(rawPath.GetString());
        if ((arguments.ContainsKey("plan_path") && rawPath.ValueKind is not (JsonValueKind.String or JsonValueKind.Null)) ||
            (hasPlan && rawPlan.ValueKind != JsonValueKind.Object))
            return new(null, Invalid("plan must be an object and plan_path must be a string"));
        if (hasPlan == hasPath)
            return new(null, PlanInputError("provide exactly one runtime smoke plan input: plan or plan_path", null));
        if (!hasPath)
        {
            var prepared = PreparePlan(JsonNode.Parse(rawPlan.GetRawText())!.AsObject(), null);
            return name != "runtime_smoke_validate_plan" &&
                LegacyRuntimeSmokeFileRunner.RequiresProjectRoot(prepared.Plan)
                ? prepared with { ProjectRoot = await resolveRoot(token).ConfigureAwait(false) } : prepared;
        }

        var project = await resolveRoot(token).ConfigureAwait(false);
        var file = await LegacyRuntimeSmokePlanFile.ReadAsync(project, rawPath.GetString()!, token).ConfigureAwait(false);
        return file.Plan is { } loadedPlan ? PreparePlan(loadedPlan, file.Source) with { ProjectRoot = project }
            : new(null, PlanInputError(file.Error!, file.Source));
    }

    internal JsonObject Start(string name, Prepared prepared, string? owner, Func<JsonObject, CancellationToken, Task<JsonObject>>? runner = null, LegacyRuntimeSmokeEffect? effect = null)
    {
        if (prepared.Plan is null) return prepared.Data;
        var pack = name == "runtime_smoke_start" ? null : LegacySmokeEvidencePack.FromPlan(prepared.Plan);
        if (pack is not null && effect?.MediaRedactor is not null)
            pack = pack with { PackId = LegacySmokeMediaRedactor.Replacement };
        if (effect is not null) effect.DeclaredPack = pack;
        var result = runner is null ? _runs.Start(prepared.Plan, owner) : _runs.StartWithRunner(prepared.Plan, owner, runner, effect);
        if (name != "runtime_smoke_start") result["validation"] = ValidationSummary(prepared.Data);
        if (pack is not null) result["pack_manifest"] = pack.Descriptor();
        if (name == "runtime_smoke_run_probe")
        {
            result["run_created"] = result["run_id"] is not null;
            result["probe"] = prepared.Data["probe"]?.DeepClone();
            result["generated_plan"] = prepared.Data["generated_plan"]?.DeepClone();
        }
        return result;
    }

    internal Task<JsonObject> RunDirectAsync(JsonNode? plan, Func<JsonObject, CancellationToken, Task<JsonObject>>? observer,
        string? owner, LegacyRuntimeSmokeEffect? effect, CancellationToken cancellationToken) =>
        _runs.RunDirectAsync(plan, observer, owner, effect, cancellationToken);

    internal bool HasOwnedDebuggerCleanup(string? owner) => _runs.HasOwnedDebuggerCleanup(owner);

    internal JsonObject GetResult(string runId, string? owner) => _runs.GetResult(runId, owner);

    internal void AttachEvidencePack(JsonObject data, string? owner) => _runs.AttachEvidencePack(data, owner);

    internal JsonObject CleanupContract(string? owner, Action? resetEvidence) => _runs.CleanupContract(owner, resetEvidence);

    internal JsonObject Observe(string name, IReadOnlyDictionary<string, JsonElement> arguments, string? owner,
        LegacySmokeOutputSource? output = null, LegacySmokeTraceSource? trace = null)
    {
        if (arguments.TryGetValue("agent_mode", out var mode) && mode.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
            return Invalid("agent_mode must be a boolean");
        bool agentMode = mode.ValueKind == JsonValueKind.True;

        if (name == "runtime_smoke_get_event_delta")
        {
            if (!arguments.TryGetValue("cursor", out var cursor) || cursor.ValueKind != JsonValueKind.Object)
                return Invalid("cursor token must be an object");
            LegacySmokeOutputCursor? outputCursor = null;
            LegacySmokeDiagnosticCursor? diagnosticCursor = null;
            LegacySmokeTraceCursor? traceCursor = null;
            if (cursor.TryGetProperty("sources", out var sources) && sources.ValueKind != JsonValueKind.Null)
            {
                if (sources.ValueKind != JsonValueKind.Object) return Invalid("cursor token sources must be an object");
                foreach (var property in sources.EnumerateObject())
                {
                    if (property.Name == "debug_output")
                    {
                        if (!TryReadOutputCursor(property.Value, out var sourceCursor)) return Invalid("cursor token debug_output cursor is invalid");
                        outputCursor = sourceCursor;
                    }
                    else if (property.Name == "trace_source")
                    {
                        if (Encoding.UTF8.GetByteCount(property.Value.GetRawText()) > 16 * 1024)
                            return Invalid("cursor token trace_source cursor is invalid");
                        if (TryReadDebuggerOrigin(property.Value, out var origin) &&
                            TryReadSourcePosition(property.Value, "after_sequence", out var sequence))
                            traceCursor = new(origin, sequence, property.Value);
                        else if (MatchesIdleToken(property.Value, LegacySmokeTraceCursor.IdleToken()))
                            traceCursor = new(null, 0, property.Value);
                        else return Invalid("cursor token trace_source cursor is invalid");
                    }
                    else if (property.Name == "app_diagnostics")
                    {
                        if (property.Value.ValueKind != JsonValueKind.Object ||
                            !TryReadSourcePosition(property.Value, "after_index", out var index) || index > int.MaxValue ||
                            !TryReadSourcePosition(property.Value, "entry_count", out var count) || count > int.MaxValue)
                            return Invalid("cursor token app_diagnostics cursor is invalid");
                        diagnosticCursor = new((int)index, (int)count);
                    }
                    else return Blocked("Native event cursors do not yet support this source.");
                }
            }
            if (!cursor.TryGetProperty("run_id", out var runIdValue) || runIdValue.ValueKind != JsonValueKind.String ||
                string.IsNullOrEmpty(runIdValue.GetString()) || runIdValue.GetString()!.Length > 128)
                return Invalid("cursor token requires a valid run_id");
            var after = 0;
            if ((cursor.TryGetProperty("after_cursor", out var position) || cursor.TryGetProperty("next_cursor", out position)) &&
                (position.ValueKind != JsonValueKind.Number || !position.TryGetInt32(out after) || after < 0))
                return Invalid("cursor token after_cursor must be a non-negative integer");
            if (!Number(arguments, "event_limit", 50, out var limit)) return Invalid("event_limit must be a non-negative integer");
            var delta = _runs.GetEventDelta(runIdValue.GetString()!, owner, after, limit, outputCursor, output, diagnosticCursor, traceCursor, trace);
            return agentMode ? LegacyRuntimeSmokeAgentGuidance.ApplyLifecycleObservation(delta) : delta;
        }

        if (!arguments.TryGetValue("run_id", out var rawRunId) || rawRunId.ValueKind != JsonValueKind.String ||
            string.IsNullOrEmpty(rawRunId.GetString()) || rawRunId.GetString()!.Length > 128)
            return Invalid("run_id is required");
        var runId = rawRunId.GetString()!;
        if (name == "runtime_smoke_mark_event_cursor")
        {
            if (!Include("include_debug_output", out bool includeOutput)) return Invalid("include_debug_output must be a boolean or null");
            if (!Include("include_app_diagnostics", out bool includeDiagnostics)) return Invalid("include_app_diagnostics must be a boolean or null");
            if (!Include("include_trace_source", out bool includeTrace)) return Invalid("include_trace_source must be a boolean or null");
            var mark = _runs.MarkEventCursor(runId, owner, (includeOutput, includeTrace, includeDiagnostics), output, trace);
            return agentMode ? LegacyRuntimeSmokeAgentGuidance.ApplyCursorMark(mark) : mark;

            bool Include(string key, out bool included)
            {
                included = agentMode;
                if (!arguments.TryGetValue(key, out var option) || option.ValueKind == JsonValueKind.Null) return true;
                included = option.ValueKind == JsonValueKind.True;
                return option.ValueKind is JsonValueKind.True or JsonValueKind.False;
            }
        }
        if (!Number(arguments, "after_cursor", 0, out var afterCursor)) return Invalid("after_cursor must be non-negative");
        var limitKey = name == "runtime_smoke_tail_events" ? "limit" : "event_limit";
        if (!Number(arguments, limitKey, 50, out var eventLimit)) return Invalid($"{limitKey} must be a non-negative integer");
        if (name == "runtime_smoke_tail_events") return _runs.TailEvents(runId, owner, afterCursor, eventLimit);
        var bundle = _runs.EvidenceBundle(runId, owner, afterCursor, eventLimit);
        return agentMode ? LegacyRuntimeSmokeAgentGuidance.ApplyLifecycleObservation(bundle) : bundle;
    }

    private static bool TryReadOutputCursor(JsonElement value, out LegacySmokeOutputCursor cursor)
    {
        cursor = LegacySmokeOutputCursor.Idle;
        if (!TryReadDebuggerOrigin(value, out var origin)) return MatchesIdleToken(value, cursor.Token());
        if (!TryReadSourcePosition(value, "after_sequence", out var after) ||
            !TryReadSourcePosition(value, "trimmed_before", out var trimmed)) return false;
        cursor = new(origin, new(after, trimmed));
        return true;
    }

    private static bool MatchesIdleToken(JsonElement value, JsonObject token)
    {
        if (value.ValueKind != JsonValueKind.Object || value.EnumerateObject().Count() != token.Count) return false;
        foreach (var (name, expected) in token)
        {
            if (expected is null)
            {
                if (!value.TryGetProperty(name, out var field) || field.ValueKind != JsonValueKind.Null) return false;
            }
            else if (!TryReadSourcePosition(value, name, out var number) || number != 0) return false;
        }
        return true;
    }

    private static bool TryReadDebuggerOrigin(JsonElement value, out LegacySmokeDebuggerOrigin origin)
    {
        origin = default;
        if (value.ValueKind != JsonValueKind.Object || !value.TryGetProperty("session", out var session) ||
            session.ValueKind != JsonValueKind.Object || !TryReadSourcePosition(session, "generation", out var generation) ||
            !session.TryGetProperty("session_id", out var id) || id.ValueKind != JsonValueKind.String ||
            id.GetString() is not { Length: > 0 and <= 128 } sessionId)
            return false;
        origin = new(generation, sessionId);
        return true;
    }

    private static bool TryReadSourcePosition(JsonElement obj, string name, out long number)
    {
        number = 0;
        return obj.TryGetProperty(name, out var item) && item.ValueKind == JsonValueKind.Number &&
            item.TryGetInt64(out number) && number >= 0;
    }

    internal async Task<JsonObject> WaitAsync(string runId, string? owner, IReadOnlyDictionary<string, JsonElement> arguments, CancellationToken cancellationToken)
    {
        if (arguments.TryGetValue("agent_mode", out var mode) && mode.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
            return Invalid("agent_mode must be a boolean");
        if (!Number(arguments, "timeout_ms", 1000, out var timeout) ||
            !Number(arguments, "poll_interval_ms", 100, out var interval) ||
            !Number(arguments, "after_cursor", 0, out var cursor) ||
            !Number(arguments, "event_limit", 50, out var limit))
            return Invalid("wait arguments must be non-negative integers within native limits");
        var bundle = await _runs.WaitForResultAsync(runId, owner, timeout, interval, cursor, limit, cancellationToken).ConfigureAwait(false);
        return mode.ValueKind == JsonValueKind.True ? LegacyRuntimeSmokeAgentGuidance.ApplyLifecycleObservation(bundle, wait: true) : bundle;
    }

    internal Task<JsonObject> StopAsync(string runId, string? owner, CancellationToken cancellationToken) => _runs.StopAsync(runId, owner, cancellationToken);
    internal Task<(JsonObject? Result, bool RequiresDebuggerDrain)> StopActiveAsync(string? owner, CancellationToken cancellationToken) =>
        _runs.StopActiveAsync(owner, cancellationToken);
    internal Task CloseAsync(CancellationToken cancellationToken) => _runs.CloseAsync(cancellationToken);

    private static bool Number(IReadOnlyDictionary<string, JsonElement> arguments, string name, int fallback, out int value)
    {
        value = fallback;
        return !arguments.TryGetValue(name, out var raw) ||
            (raw.ValueKind == JsonValueKind.Number && raw.TryGetInt32(out value) && value >= 0);
    }

    private static bool CanRun(JsonObject data) => data["can_run"] is JsonValue value && value.TryGetValue<bool>(out var canRun) && canRun;

    private static Prepared PreparePlan(JsonObject plan, JsonObject? source)
    {
        var result = LegacyRuntimeSmokeFileRunner.Validate(plan);
        if (source is not null) result["plan_source"] = source;
        return new(CanRun(result) ? plan : null, result);
    }

    private static JsonObject PlanInputError(string reason, JsonObject? source)
    {
        var data = LegacyRuntimeSmokeValidation.ValidateNative(null);
        data["validation_errors"] = new JsonArray(reason);
        data["accepted_input"] = new JsonObject
        {
            ["plan"] = "inline JSON object",
            ["plan_path"] = "path to a UTF-8 JSON or YAML object plan file",
        };
        if (source is not null) data["plan_source"] = source;
        return data;
    }

    private static JsonObject ValidationSummary(JsonObject data)
    {
        var summary = new JsonObject();
        foreach (var key in new[] { "status", "can_run", "validation_errors", "case_count", "generated_case_count", "evidence_contract", "plan_source" })
            if (data.ContainsKey(key)) summary[key] = data[key]?.DeepClone();
        return summary;
    }

    private static JsonObject Invalid(string reason) => new()
    {
        ["status"] = "INVALID_SETUP",
        ["can_run"] = false,
        ["run_created"] = false,
        ["validation_errors"] = new JsonArray(reason),
        ["reason"] = reason,
    };

    private static JsonObject Blocked(string reason) => new()
    {
        ["status"] = "BLOCKED",
        ["can_run"] = false,
        ["run_created"] = false,
        ["reason"] = reason,
    };
}
