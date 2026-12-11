using System.Diagnostics;
using System.Globalization;
using System.Numerics;
using System.Text.Json;
using System.Text.Json.Nodes;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal abstract record LegacySmokeV1Step(string Phase, string Name);

internal sealed record LegacySmokeV1OutputStep(string Phase, string Name, string Checkpoint, string[] Required,
    string[] Forbidden, bool Regex, long MaxMatches) : LegacySmokeV1Step(Phase, Name);

internal sealed record LegacySmokeV1LaunchStep(string Phase, Dictionary<string, JsonElement> Arguments)
    : LegacySmokeV1Step(Phase, "launch");

internal readonly record struct LegacySmokeHygiene(string? File, bool ClearBreakpoints, bool ClearTraceLog, bool ClearExceptionFilters);

internal sealed record LegacySmokeV1HygieneStep(string Phase, LegacySmokeHygiene Hygiene)
    : LegacySmokeV1Step(Phase, "debug_hygiene_preflight");

internal sealed record LegacySmokeV1FreshnessStep(string Phase, LegacyDebugFreshness.Arguments Arguments)
    : LegacySmokeV1Step(Phase, "verify_debug_freshness");

internal sealed record LegacySmokeV1RestoreStep(string Phase, LegacyFixtureRestoreRequest Restore)
    : LegacySmokeV1Step(Phase, "fixture.restore");

internal sealed record LegacySmokeV1GroupClearStep(string Phase, string Group)
    : LegacySmokeV1Step(Phase, "instrumentation_group_clear");

internal sealed record LegacySmokeV1StopStep(string Phase) : LegacySmokeV1Step(Phase, "debug.stop");

internal sealed record LegacySmokeV1RegistryCountStep(string Phase) : LegacySmokeV1Step(Phase, "process.registry.count");

internal sealed record LegacySmokeV1EvaluateStep(string Phase, string Expression, int? ThreadId, string? FrameName)
    : LegacySmokeV1Step(Phase, "debug.evaluate");

internal abstract record LegacySmokeV1TraceStep(string Phase, string Name) : LegacySmokeV1Step(Phase, Name);

internal readonly record struct LegacySmokeV1TraceLocation(string File, int Line);

internal sealed record LegacySmokeV1TracepointStep(string Phase, LegacySmokeV1TraceLocation Location, string Expression, string TracePhase)
    : LegacySmokeV1TraceStep(Phase, "debug.tracepoint");

internal sealed record LegacySmokeV1TraceRemoveStep(string Phase, string Id, LegacySmokeV1TraceLocation? Location)
    : LegacySmokeV1TraceStep(Phase, "debug.tracepoint.remove");

internal sealed record LegacySmokeV1TraceClearStep(string Phase) : LegacySmokeV1TraceStep(Phase, "debug.trace_log.clear");

internal readonly record struct LegacySmokeV1Teardown(bool Stop, bool Hygiene, bool Reset, LegacyFixtureRestoreRequest[]? Restores = null,
    string[]? Groups = null);

internal sealed record LegacySmokeV1CleanupObservation(string? StopError, string? ResetError, string? ScopeError,
    string[]? GroupsBefore, string[]? RemainingGroups, string[]? RemainingCheckpoints)
{
    internal JsonObject? Hygiene { get; init; }
    internal JsonObject? UiDisconnect { get; init; }
    internal JsonObject[]? GroupClears { get; init; }
    internal LegacyFixtureRestoreOutcome[]? Restores { get; init; }
}

internal sealed record LegacySmokeV1Scope(string? ProjectRoot,
    Func<LegacySmokeV1Step, LegacyRuntimeSmokeEffect, CancellationToken, Task<JsonObject>> RunStep,
    Func<LegacySmokeV1Teardown, LegacyFixtureRestoreExecution?, Task<LegacySmokeV1CleanupObservation>> Cleanup);

internal static class LegacyRuntimeSmokeV1
{
    private const string Schema = "netcoredbg.runtime_smoke.v1";
    private const string Checkpoint = "output_checkpoint";
    private const string AssertSince = "output_assert_since";
    private const string Launch = "launch";
    private const string Freshness = "freshness";
    private const string Preflight = "preflight";
    private const string Hygiene = "debug_hygiene_preflight";
    private const string Restore = "fixture.restore";
    private const string GroupClear = "instrumentation_group_clear";
    private const string VerifyFreshness = "verify_debug_freshness";
    private const string Tracepoint = "debug.tracepoint";
    private const string TraceRemove = "debug.tracepoint.remove";
    private const string TraceClear = "debug.trace_log.clear";
    private const string InputMonitor = "runtime.input_monitor.check";
    private const string BeforeAction = "before_action", AfterAction = "after_action";
    private static readonly string[] FreshnessFields = ["expected_process_id", "expected_process_name", "expected_workspace", "expected_sources", "expected_modules", "expected_artifacts", "require_active_process"];
    private static readonly string[] LaunchFields = ["program", "cwd", "args", "env", "stop_at_entry", "pre_build", "build_project", "build_configuration"];
    private static readonly (string Collection, string Phase)[] Phases =
        [("steps", "step"), ("actions", "action"), ("assertions", "assertion"), ("evidence", "evidence")];
    private static readonly string[] V2Only = ["baseline", "generate", "cases", "diagnostics", "metrics_thresholds", "input_policy", "run_confidence"];

    private enum InputWindow { Before, After }

    private readonly record struct InputKey(string CaseId, string Transition, bool Indexed)
    {
        internal string ObserverId => Indexed ? "index:" + Transition : Transition;
    }

    private sealed record InputCheck(string Phase, InputWindow Window, InputKey Key) : LegacySmokeV1Step(Phase, InputMonitor);

    private sealed record InputRefusal(string Phase, string Window, string Reason) : LegacySmokeV1Step(Phase, InputMonitor);

    private sealed record Plan(List<LegacySmokeV1Step> Steps, LegacySmokeV1Teardown Teardown, bool StopOnFailure,
        int MaxActions, double MaxSeconds);

    internal static bool IsPlan(JsonNode? plan) => plan is JsonObject root &&
        (Text(root["schema"]) == Schema || (root["schema"] is null && !V2Only.Any(root.ContainsKey)));

    internal static bool UsesLaunch(JsonNode? plan) => UsesOperation(plan, Launch, Launch);
    internal static bool UsesFreshness(JsonNode? plan) => UsesOperation(plan, Freshness, VerifyFreshness);
    internal static bool UsesHygiene(JsonNode? plan) => plan is JsonObject root && IsPlan(root) &&
        (Truth(root[Preflight]) || UsesOperation(plan, Preflight, Hygiene));

    internal static bool UsesTrace(JsonNode? plan) => plan is JsonObject root && IsPlan(root) &&
        (IsTrace(root[Preflight]) || root[Preflight] is JsonArray setup && setup.Any(IsTrace) ||
         Phases.Any(phase => root[phase.Collection] is JsonArray items && items.Any(IsTrace)));

    private static bool IsTrace(JsonNode? step) => step is JsonObject raw && OperationName(raw) is Tracepoint or TraceRemove or TraceClear;

    internal static bool UsesRestore(JsonNode? plan) => plan is JsonObject root && IsPlan(root) &&
        (UsesOperation(plan, Restore, Restore) ||
         root["teardown"] is JsonObject teardown && teardown["restore_files"] is JsonArray { Count: > 0 } ||
         root["cleanup"] is JsonObject cleanup && cleanup["restore_files"] is JsonArray { Count: > 0 });

    private static bool UsesOperation(JsonNode? plan, string section, string operation) => plan is JsonObject root && IsPlan(root) &&
        (root[section] is JsonObject configured && OperationName(configured, operation) == operation ||
         Phases.Any(phase => root[phase.Collection] is JsonArray items && items.Any(item => item is JsonObject step && OperationName(step) == operation)));

    internal static (bool Stops, bool UsesTeardownDebugger) DescribeDebuggerDrain(JsonNode? plan)
    {
        if (plan is not JsonObject root || !IsPlan(root)) return default;
        bool valid = TryCleanup(root, out var teardown) is null;
        return (valid && teardown.Stop || UsesOperation(plan, "debug.stop", "debug.stop"),
            valid && (teardown.Hygiene || teardown.Restores is { Length: > 0 }));
    }

    internal static JsonObject Validate(JsonObject root)
    {
        Prepare(root, out var admission);
        return admission;
    }

    private static Plan? Prepare(JsonObject root, out JsonObject admission)
    {
        if (BoundedBytes(root, MaxFileBytes) is null)
        {
            admission = LegacyRuntimeSmokeValidation.ValidateNative(null);
            admission["validation_errors"] = new JsonArray("runtime smoke plan exceeds the input size limit");
            return null;
        }
        admission = LegacyRuntimeSmokeValidation.ValidateNative(root);
        if ((bool?)admission["can_run"] != true) return null;

        var steps = new List<LegacySmokeV1Step>();
        string? reason = Parse(root, steps, out var teardown, out bool invalid);
        if (reason is not null)
        {
            admission["status"] = invalid ? "INVALID_SETUP" : "BLOCKED";
            admission["can_run"] = false;
            admission["reason"] = reason;
            if (invalid) admission["validation_errors"]!.AsArray().Add(reason);
            return null;
        }

        var budgets = root["budgets"] as JsonObject;
        int maxActions = budgets?["max_actions"] is { } actions
            ? (int)BigInteger.Min(int.MaxValue, BigInteger.Parse(actions.ToJsonString(), CultureInfo.InvariantCulture)) : 25;
        double maxSeconds = budgets?["max_elapsed_seconds"] is { } elapsed
            ? Math.Max(0.001, double.Parse(elapsed.ToJsonString(), CultureInfo.InvariantCulture)) : 60;
        return new(steps, teardown, !root.ContainsKey("stop_on_first_failed_assertion") || Truth(root["stop_on_first_failed_assertion"]),
            maxActions, maxSeconds);
    }

    private static string? Parse(JsonObject root, List<LegacySmokeV1Step> steps, out LegacySmokeV1Teardown teardown, out bool invalid)
    {
        invalid = false;
        string? reason = TryCleanup(root, out teardown);
        if (reason is not null) return reason;
        if (Boolean(root[Preflight], out bool preflight) && preflight)
            steps.Add(new LegacySmokeV1HygieneStep(Preflight, new(null, true, true, false)));
        else if (root[Preflight] is JsonObject setup && Add(setup, Preflight, Preflight, Hygiene, out invalid) is { } setupError)
            return setupError;
        else if (root[Preflight] is JsonArray setups)
            for (int index = 0; index < setups.Count; index++)
            {
                if (setups[index] is not JsonObject item) { invalid = true; return $"preflight[{index}] must be an object"; }
                if (Add(item, Preflight, $"preflight[{index}]", Hygiene, out invalid) is { } error) return error;
            }
        if (root["budgets"] is JsonObject budgets && budgets.Any(pair => pair.Key is not ("max_actions" or "max_elapsed_seconds")))
            return "unsupported v1 budget field";
        if (root[Launch] is JsonObject launch)
        {
            if (Add(launch, Launch, Launch, Launch, out invalid) is { } launchError) return launchError;
            if (Phases.Any(phase => root[phase.Collection] is JsonArray items && items.OfType<JsonObject>().Any(LegacySmokeV1UiStep.UsesUi)))
                steps.Add(LegacySmokeV1UiStep.Prepare("ui", "ui.ensure_connected", new JsonObject()));
        }
        if (root[Freshness] is JsonObject freshness && Add(freshness, Freshness, Freshness, VerifyFreshness, out invalid) is { } freshnessError)
            return freshnessError;
        foreach (var (collection, phase) in Phases)
        {
            if (root[collection] is not JsonArray items) continue;
            for (int index = 0; index < items.Count; index++)
                if (Add(items[index]!.AsObject(), phase, $"{collection}[{index}]", null, out invalid) is { } error)
                    return error;
        }
        return null;

        string? Add(JsonObject raw, string phase, string location, string? defaultName, out bool invalidArgument)
        {
            invalidArgument = false;
            bool publicOp = raw.ContainsKey("op");
            var name = OperationName(raw, defaultName);
            bool implicitName = defaultName is not null && !publicOp && !raw.ContainsKey("name");
            if (!implicitName && raw.ContainsKey("args") && raw["args"] is not JsonObject)
            {
                invalidArgument = true;
                return $"{location}.args must be an object";
            }
            var args = implicitName ? raw : raw["args"] as JsonObject;
            if (name == Launch)
            {
                var launchArgs = new Dictionary<string, JsonElement>(StringComparer.Ordinal);
                foreach (string key in LaunchFields)
                {
                    var value = Argument(key, out bool present);
                    if (!present || key == "build_configuration" && !Truth(value)) continue;
                    launchArgs.Add(key, key is "pre_build" or "stop_at_entry"
                        ? JsonSerializer.SerializeToElement(Truth(value)) : JsonSerializer.SerializeToElement(value));
                }
                steps.Add(new LegacySmokeV1LaunchStep(phase, launchArgs));
                return null;
            }
            if (name == Hygiene)
            {
                var rawFile = Argument("file", out _);
                string? file = Truth(rawFile) ? Text(rawFile) : null;
                if (Truth(rawFile) && file is null)
                {
                    invalidArgument = true;
                    return $"{location} contains an invalid hygiene file";
                }
                steps.Add(new LegacySmokeV1HygieneStep(phase, new(file, Flag("clear_breakpoints", true),
                    Flag("clear_trace_log", true), Flag("clear_exception_filters", false))));
                return null;
            }
            if (name == VerifyFreshness)
            {
                var values = new Dictionary<string, JsonElement>(StringComparer.Ordinal);
                foreach (string key in FreshnessFields)
                {
                    var value = Argument(key, out bool present);
                    if (present) values.Add(key, JsonSerializer.SerializeToElement(value));
                }
                if (!LegacyDebugFreshness.TryParse(values, out var freshnessArgs))
                {
                    invalidArgument = true;
                    return $"{location} contains invalid freshness arguments";
                }
                steps.Add(new LegacySmokeV1FreshnessStep(phase, freshnessArgs));
                return null;
            }
            if (name == InputMonitor)
            {
                steps.Add(ParseInputCheck(phase, args));
                return null;
            }
            if (name == GroupClear)
            {
                if (Text(Argument("name", out _)) is not { } group)
                {
                    invalidArgument = true;
                    return $"{location} contains an invalid instrumentation group name";
                }
                steps.Add(new LegacySmokeV1GroupClearStep(phase, group));
                return null;
            }
            if (name == Restore)
            {
                var path = Text(Argument("path", out _));
                var text = Text(Argument("baseline_text", out _));
                var file = Text(Argument("baseline_file", out _));
                if (string.IsNullOrEmpty(path) || (text is null) == string.IsNullOrEmpty(file))
                {
                    invalidArgument = true;
                    return $"{location} contains invalid fixture restore arguments";
                }
                steps.Add(new LegacySmokeV1RestoreStep(phase, new(location, path, text, file)));
                return null;
            }
            if (name is "debug.stop" or "process.registry.count" or "debug.evaluate" or Tracepoint or TraceRemove or TraceClear)
            {
                if (raw.Any(pair => pair.Key is not ("id" or "name" or "args")))
                {
                    invalidArgument = true;
                    return $"{location} requires legacy name/args syntax";
                }
                LegacySmokeV1Step? step = name switch
                {
                    "debug.stop" when Only("mode") && (args?["mode"] is null || Text(args?["mode"]) is "" or "graceful") =>
                        new LegacySmokeV1StopStep(phase),
                    "process.registry.count" when args is null or { Count: 0 } => new LegacySmokeV1RegistryCountStep(phase),
                    "debug.evaluate" when Only("expression", "thread_id", "frame_name") &&
                        Text(args?["expression"]) is { Length: <= 4096 } expression && !string.IsNullOrWhiteSpace(expression) &&
                        TryThreadId(args?["thread_id"], out var thread) &&
                        (args?["frame_name"] is null || thread is not null && !string.IsNullOrWhiteSpace(Text(args?["frame_name"]))) =>
                        new LegacySmokeV1EvaluateStep(phase, expression, thread, Text(args?["frame_name"])),
                    Tracepoint when Only("file", "line", "expression", "phase") && TraceLocation(args) is { } traceLocation &&
                        Text(args?["expression"]) is { Length: <= 4096 } traceExpression &&
                        (args?["phase"] is null || Text(args["phase"]) is { Length: <= 4096 }) =>
                        new LegacySmokeV1TracepointStep(phase, traceLocation, traceExpression, Text(args?["phase"]) ?? ""),
                    TraceRemove when Only("tracepoint_id", "file", "line") &&
                        (args?["tracepoint_id"] is null || Text(args["tracepoint_id"]) is { Length: <= 8192 }) &&
                        (args?["file"] is null && args?["line"] is null || TraceLocation(args) is not null) =>
                        new LegacySmokeV1TraceRemoveStep(phase, Text(args?["tracepoint_id"]) ?? "", TraceLocation(args)),
                    TraceClear when args is null or { Count: 0 } => new LegacySmokeV1TraceClearStep(phase),
                    _ => null,
                };
                if (step is null)
                {
                    invalidArgument = true;
                    return $"{location} contains invalid {name} arguments";
                }
                steps.Add(step);
                return null;
            }
            if (name is not null && LegacySmokeV1UiStep.Supports(name))
            {
                var values = args?.DeepClone().AsObject() ?? new JsonObject();
                if (publicOp)
                    foreach (var (key, value) in raw)
                        if (key is not ("id" or "op" or "args")) values[key] = value?.DeepClone();
                steps.Add(LegacySmokeV1UiStep.Prepare(phase, name, values));
                return null;
            }
            if (name is not (Checkpoint or AssertSince)) return $"{location} is outside the native v1 operation subset";

            string checkpointKey = name == Checkpoint ? "name" : "checkpoint";
            if (name == AssertSince && (args?.Any(pair => !Allowed(pair.Key)) == true ||
                publicOp && raw.Any(pair => pair.Key is not ("id" or "op" or "args") && !Allowed(pair.Key))))
            {
                invalidArgument = true;
                return $"{location} contains an unsupported output assertion argument";
            }
            var checkpointValue = Argument(checkpointKey, out bool hasCheckpoint);
            string? checkpoint = hasCheckpoint ? Text(checkpointValue) : "default";
            var required = Argument("required", out _);
            var forbidden = Argument("forbidden", out _);
            var regexValue = Argument("regex", out bool hasRegex);
            var maxMatchesValue = Argument("max_matches", out bool hasMaxMatches);
            bool regex = true;
            long maxMatches = 20;
            if (checkpoint is null or { Length: > 4096 } || name == AssertSince &&
                (!Patterns(required) || !Patterns(forbidden) || (hasRegex && !Boolean(regexValue, out regex)) ||
                (hasMaxMatches && !JsonIntegerInput.TryRead(maxMatchesValue, out maxMatches))))
            {
                invalidArgument = true;
                return $"{location} contains invalid or oversized output arguments";
            }
            var requiredPatterns = name == AssertSince ? Strings(required) : [];
            var forbiddenPatterns = name == AssertSince ? Strings(forbidden) : [];
            if (requiredPatterns.Length + forbiddenPatterns.Length > 256 ||
                requiredPatterns.Concat(forbiddenPatterns).Sum(pattern => pattern.Length) > 256 * 1024)
            {
                invalidArgument = true;
                return $"{location} exceeds the output pattern limit";
            }
            steps.Add(new LegacySmokeV1OutputStep(phase, name, checkpoint, requiredPatterns, forbiddenPatterns, regex, maxMatches));
            return null;

            bool Only(params string[] keys) => args is null || args.All(pair => keys.Contains(pair.Key));

            bool Flag(string key, bool fallback)
            {
                var value = Argument(key, out bool present);
                return present ? Truth(value) : fallback;
            }

            JsonNode? Argument(string key, out bool present)
            {
                if (publicOp && key != "args" && raw.TryGetPropertyValue(key, out var top)) { present = true; return top; }
                present = args?.ContainsKey(key) == true;
                return args?[key];
            }
        }

        static bool Allowed(string key) => key is "checkpoint" or "required" or "forbidden" or "regex" or "max_matches";
    }

    private static LegacySmokeV1Step ParseInputCheck(string phase, JsonObject? args)
    {
        string? window = Text(args?["window"])?.Trim();
        if (window is not (BeforeAction or AfterAction))
            return new InputRefusal(phase, window is { Length: > 0 and <= 64 } ? window : "unknown", "input monitor unsupported window");
        if (Identity(args?["case_id"]) is not { } caseId || string.IsNullOrWhiteSpace(caseId) || !Truth(args?["case_id"]))
            return new InputRefusal(phase, window, "input monitor missing case identity");

        bool indexed = args?["transition_id"] is null;
        string? transition = Identity(args?[indexed ? "transition_index" : "transition_id"]);
        if (transition is null)
            return new InputRefusal(phase, window, "input monitor missing transition identity");
        return new InputCheck(phase, window == BeforeAction ? InputWindow.Before : InputWindow.After,
            new(caseId, transition, indexed));

        static string? Identity(JsonNode? value)
        {
            if (Text(value) is { Length: <= 4096 } text) return text;
            if (value is not JsonValue number || number.GetValueKind() != JsonValueKind.Number) return null;
            var element = number.TryGetValue<JsonElement>(out var raw) ? raw : JsonSerializer.SerializeToElement(number);
            return element.TryGetInt64(out long integer) ? integer.ToString(CultureInfo.InvariantCulture) : null;
        }
    }

    private static JsonObject RefuseInput(string window, string reason) => new()
    {
        ["status"] = "BLOCKED", ["basis"] = "monitor_unavailable", ["window"] = window, ["reason"] = reason,
    };

    private static LegacySmokeV1TraceLocation? TraceLocation(JsonObject? args) =>
        Text(args?["file"]) is { Length: > 0 and <= 4096 } file &&
        (JsonIntegerInput.TryRead(args?["line"], out long line) ||
         long.TryParse(Text(args?["line"]), NumberStyles.Integer, CultureInfo.InvariantCulture, out line)) &&
        line is > 0 and <= int.MaxValue ? new(file, (int)line) : null;

    private static bool TryThreadId(JsonNode? value, out int? threadId)
    {
        threadId = null;
        if (value is null) return true;
        if (value is not JsonValue number || number.GetValueKind() != JsonValueKind.Number) return false;
        var element = number.TryGetValue<JsonElement>(out var raw) ? raw : JsonSerializer.SerializeToElement(number);
        if (!element.TryGetInt32(out int id) || id <= 0) return false;
        threadId = id;
        return true;
    }

    private static string? OperationName(JsonObject raw, string? defaultName = null) => raw.ContainsKey("op")
        ? LegacyRuntimeSmokeValidation.OperationAlias(Text(raw["op"]))
        : raw.ContainsKey("name") ? Text(raw["name"]) : defaultName;

    private static string? TryCleanup(JsonObject root, out LegacySmokeV1Teardown teardown)
    {
        teardown = default;
        bool reset = true;
        JsonNode? stopMode = null;
        bool hygiene = false;
        List<LegacyFixtureRestoreRequest>? restores = null;
        List<string>? groups = null;
        foreach (string section in new[] { "teardown", "cleanup" })
        {
            if (!root.TryGetPropertyValue(section, out var raw)) continue;
            if (raw is not JsonObject config) return $"{section} must be an object";
            foreach (var (key, value) in config)
            {
                switch (key)
                {
                    case "stop_debug": stopMode = value; break;
                    case "reset_runtime_smoke": reset = Truth(value); break;
                    case "debug_hygiene": hygiene = Truth(value); break;
                    case "instrumentation_groups" when value is JsonArray names:
                        foreach (var name in names)
                        {
                            if (Text(name) is not { } group) return $"{section}.instrumentation_groups must contain strings";
                            (groups ??= []).Add(group);
                        }
                        break;
                    case "restore_files" when value is JsonArray files:
                        for (int index = 0; index < files.Count; index++)
                        {
                            if (files[index] is not JsonObject entry || Text(entry["path"]) is not { Length: > 0 } path)
                                return $"invalid {section}.restore_files[{index}]";
                            var text = Text(entry["baseline_text"]);
                            var file = Text(entry["baseline_file"]);
                            if ((text is null) == string.IsNullOrEmpty(file)) return $"invalid {section}.restore_files[{index}] baseline";
                            (restores ??= []).Add(new($"{section}.restore_files[{index}]", path, text, file));
                        }
                        break;
                    default: return $"unsupported v1 {section} field: {key}";
                }
            }
        }
        bool stop = Text(stopMode) == "graceful" || Boolean(stopMode, out bool enabled) && enabled;
        teardown = new(stop, hygiene, reset, restores?.ToArray(), groups?.ToArray());
        return !stop && Truth(stopMode) ? "only graceful v1 debug stop is supported" : null;
    }

    internal static async Task<JsonObject> RunAsync(JsonObject root, LegacyRuntimeSmokeEffect? effect, CancellationToken cancellationToken)
    {
        var started = Stopwatch.StartNew();
        var plan = Prepare(root, out var admission);
        var completed = new JsonArray();
        var failed = new JsonArray();
        var refs = new JsonArray();
        var result = new JsonObject { ["completed_steps"] = completed, ["failed_assertions"] = failed, ["evidence_refs"] = refs };
        int actionCount = 0;
        string status = "PASS", reason = "runtime smoke scenario passed";
        const string elapsedReason = "elapsed time budget exhausted";
        long remaining = MaxEvidenceBytes - 8192;
        if (plan is null)
        {
            status = Text(admission["status"])!;
            result["can_run"] = false;
            reason = Text(admission["reason"]) ?? "invalid plan schema";
            AddSchemaHelp();
            result["validation_errors"] = admission["validation_errors"]?.DeepClone();
            result["cleanup"] = CleanupResult(default, new(null, null, null, null, null, null), observed: false);
            return Summarize();
        }

        using var execution = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        using var finished = new CancellationTokenSource();
        double maxSeconds = plan.MaxSeconds;
        var deadline = ExpireAsync(maxSeconds, started, execution, finished.Token);
        var scope = effect?.V1;
        var teardown = plan.Teardown with { Restores = null };
        LegacyFixtureRestoreExecution? fixtures = null;
        LegacyRuntimeSmokeInputSession? input = null;
        InputKey? currentInputWindow = null;
        try
        {
            foreach (var step in TryPrepareRestores(plan) ? plan.Steps : [])
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (actionCount >= plan.MaxActions) { (status, reason) = ("IMPASSE", "action budget exhausted"); break; }
                if (Expired()) { (status, reason) = ("IMPASSE", elapsedReason); break; }
                JsonObject observed;
                try
                {
                    observed = step switch
                    {
                        InputCheck check => await CheckInputAsync(check, execution.Token).ConfigureAwait(false),
                        LegacySmokeV1UiStep ui => await ui.RunAsync(effect, execution.Token).ConfigureAwait(false),
                        InputRefusal refusal => RefuseInput(refusal.Window, refusal.Reason),
                        LegacySmokeV1RestoreStep restore => await fixtures!.RestoreAsync(restore.Restore, execution.Token).ConfigureAwait(false),
                        _ when scope is null => new JsonObject { ["status"] = "BLOCKED", ["reason"] = "owned runtime smoke operation service unavailable" },
                        _ => await scope.RunStep(step, effect!, execution.Token).ConfigureAwait(false),
                    };
                }
                catch (OperationCanceledException) when (execution.IsCancellationRequested) { throw; }
                catch (LegacyFixtureParentMissingException exception)
                {
                    observed = LegacyFixtureRestoreExecution.AdapterRefusal(exception.AdapterReason);
                }
                catch (Exception exception)
                {
                    observed = new JsonObject
                    {
                        ["status"] = "FAIL", ["reason"] = "runtime smoke operation raised exception", ["operation"] = step.Name,
                        ["exception"] = new JsonObject { ["type"] = exception.GetType().Name, ["message"] = exception.Message },
                    };
                }
                actionCount++;
                string stepStatus = Text(observed["status"]) switch
                {
                    null or "PASS" or "WARN" => "PASS",
                    "BLOCKED" => "BLOCKED",
                    "IMPASSE" => "IMPASSE",
                    "INVALID_SETUP" => "INVALID_SETUP",
                    _ => "FAIL",
                };
                var stepRefs = observed["evidence_refs"] as JsonArray;
                var record = new JsonObject { ["phase"] = step.Phase, ["name"] = step.Name, ["status"] = stepStatus, ["result"] = observed };
                if (stepRefs is { Count: > 0 }) record["evidence_refs"] = stepRefs.DeepClone();
                bool expired = Expired();
                JsonObject? failure = null;
                if (!expired && stepStatus != "PASS" && step.Phase == "assertion")
                    failure = new() { ["name"] = step.Name, ["reason"] = Text(observed["reason"]) ?? "assertion failed" };
                if (!Charge(record, completed.Count) || failure is not null && (!Charge(failure, failed.Count) || !Charge(observed, failed.Count)) ||
                    stepRefs is not null && !stepRefs.Select((item, index) => (item, index)).All(entry => Charge(entry.item, refs.Count + entry.index)))
                {
                    (status, reason) = ("IMPASSE", expired ? elapsedReason : "runtime smoke evidence exceeds the result size limit");
                    result["step_evidence_omitted"] = true;
                    break;
                }
                completed.Add(record);
                if (stepRefs is not null) foreach (var item in stepRefs) refs.Add(item?.DeepClone());
                if (expired) { (status, reason) = ("IMPASSE", elapsedReason); break; }
                if (failure is not null)
                {
                    failure["result"] = observed.DeepClone();
                    failed.Add(failure);
                }
                if (Boolean(observed["outcome_unknown"], out bool unknown) && unknown)
                {
                    (status, reason) = ("IMPASSE", Text(observed["reason"]) ?? "runtime smoke operation outcome is unknown");
                    break;
                }
                if (failure is not null)
                {
                    if (plan.StopOnFailure) { (status, reason) = ("FAIL", "assertion failed"); break; }
                }
                else if (stepStatus != "PASS")
                {
                    (status, reason) = stepStatus switch
                    {
                        "BLOCKED" => ("BLOCKED", Text(observed["reason"]) ?? "runtime smoke action blocked"),
                        "IMPASSE" => ("IMPASSE", Text(observed["reason"]) ?? "runtime smoke action impasse"),
                        _ => ("FAIL", Text(observed["reason"]) ?? "runtime smoke action failed"),
                    };
                    break;
                }
            }
            if (status == "PASS" && failed.Count > 0) (status, reason) = ("FAIL", "assertions failed");
        }
        catch (OperationCanceledException) when (execution.IsCancellationRequested)
        {
            (status, reason) = ("IMPASSE", elapsedReason);
        }
        finally
        {
            finished.Cancel();
            try { await deadline.ConfigureAwait(false); }
            finally
            {
                try
                {
                    string? inputReleaseError = null;
                    if (input is not null)
                    {
                        try { await input.ReleaseAsync().ConfigureAwait(false); }
                        catch (Exception exception) { inputReleaseError = exception.Message; }
                    }
                    var cleanup = await FinishAsync(teardown, scope, fixtures, effect, inputReleaseError).ConfigureAwait(false);
                    if (effect is not null) effect.PlanCleanupEvidence = cleanup;
                    result["cleanup"] = cleanup;
                }
                finally { fixtures?.Dispose(); }
            }
        }
        if (Text(result["cleanup"]?["status"]) == "FAIL" && status is not ("FAIL" or "IMPASSE"))
            (status, reason) = ("FAIL", "teardown failed");

        Summarize();
        if (cancellationToken.IsCancellationRequested) MarkStopped(result);
        if (BoundedBytes(result, MaxEvidenceBytes) is not null) return result;
        result["cleanup"] = Compact(result["cleanup"], textLimit: 64, listLimit: 1);
        result["compact"]!["cleanup"] = Compact(result["cleanup"]);
        result["cleanup_evidence_omitted"] = true;
        return result;

        async Task<JsonObject> CheckInputAsync(InputCheck check, CancellationToken token)
        {
            bool after = check.Window == InputWindow.After;
            string window = after ? AfterAction : BeforeAction;
            if (after && currentInputWindow != check.Key)
                return RefuseInput(window, "input monitor missing active window");

            token.ThrowIfCancellationRequested();
            currentInputWindow = null;
            if (input is null)
            {
                if (effect?.InputWindow is { } supplied && effect.InputRelease is { } release)
                    input = new(supplied, release);
                else
                {
                    var opened = LegacyRuntimeSmokeInputObserver.TryOpen();
                    if (opened.Session is not { } session)
                        return RefuseInput(window, opened.Failure ?? "input monitor unavailable");
                    input = session;
                }
            }

            var observed = await input.Window(check.Key.CaseId, check.Key.ObserverId, after, token).ConfigureAwait(false);
            string? observationStatus = Text(observed["status"]);
            if (observationStatus is not ("PASS" or "DIRTY" or "BLOCKED"))
                return RefuseInput(window, "input monitor did not report a window verdict");
            if (!after && observationStatus == "PASS") currentInputWindow = check.Key;
            return observed;
        }

        bool TryPrepareRestores(Plan accepted)
        {
            var restores = accepted.Teardown.Restores;
            var operations = accepted.Steps.OfType<LegacySmokeV1RestoreStep>();
            if (restores is null && !operations.Any()) return true;
            var requests = (restores ?? []).Concat(operations.Select(static step => step.Restore));
            var prepared = LegacyFixtureRestoreExecution.Prepare(scope?.ProjectRoot, requests);
            fixtures = prepared.Execution;
            if (prepared.Errors.Count == 0)
            {
                teardown = accepted.Teardown;
                return true;
            }
            (status, reason) = ("FAIL", "invalid plan schema");
            result["validation_errors"] = prepared.Errors;
            AddSchemaHelp();
            teardown = new(false, false, true);
            return false;
        }

        void AddSchemaHelp()
        {
            foreach (var (key, value) in admission)
                if (key.StartsWith("accepted_", StringComparison.Ordinal) || key is "operation_aliases" or "operation_required_fields")
                    result[key] = value?.DeepClone();
        }

        bool Expired() => execution.IsCancellationRequested || started.Elapsed.TotalSeconds > maxSeconds;

        bool Charge(JsonNode? item, int index)
        {
            if (BoundedBytes(item, remaining) is not long bytes) return false;
            remaining -= bytes + 1;
            if (index >= 8) return true;
            if (BoundedBytes(Compact(item), remaining) is not long compactBytes) return false;
            remaining -= compactBytes + 1;
            return true;
        }

        JsonObject Summarize()
        {
            result["status"] = status;
            result["reason"] = reason;
            result["action_count"] = actionCount;
            result["elapsed_ms"] = started.ElapsedMilliseconds;
            var compact = new JsonObject();
            foreach (string key in new[] { "status", "reason", "elapsed_ms", "action_count", "failed_assertions", "cleanup", "evidence_refs", "completed_steps" })
                compact[key] = Compact(result[key]);
            result["compact"] = compact;
            return result;
        }
    }

    internal static void MarkStopped(JsonObject result)
    {
        Reset(result);
        if (result["compact"] is JsonObject compact) Reset(compact);
        result["stopped"] = true;
        result.Remove("step_evidence_omitted");

        static void Reset(JsonObject summary)
        {
            summary["status"] = "IMPASSE";
            summary["reason"] = "runtime smoke run stopped";
            summary["action_count"] = 0;
            summary["completed_steps"]!.AsArray().Clear();
            summary["failed_assertions"]!.AsArray().Clear();
            summary["evidence_refs"]!.AsArray().Clear();
        }
    }

    private static async Task<JsonObject> FinishAsync(LegacySmokeV1Teardown teardown, LegacySmokeV1Scope? scope,
        LegacyFixtureRestoreExecution? fixtures, LegacyRuntimeSmokeEffect? effect, string? inputReleaseError)
    {
        LegacySmokeV1CleanupObservation observed;
        try
        {
            observed = scope is null ? Unavailable("owned runtime smoke cleanup service unavailable")
                : await scope.Cleanup(teardown, fixtures).ConfigureAwait(false);
        }
        catch (Exception exception)
        {
            observed = Unavailable(exception.Message);
        }
        var cleanup = CleanupResult(teardown, observed);
        if (inputReleaseError is not null)
        {
            cleanup["status"] = "FAIL";
            cleanup["failures"]!.AsArray().Add(new JsonObject { ["operation"] = InputMonitor, ["reason"] = inputReleaseError });
        }
        if (effect?.EvaluationUnresolved == true)
        {
            cleanup["status"] = "FAIL";
            cleanup["failures"]!.AsArray().Add(new JsonObject
            {
                ["operation"] = "debug.evaluate", ["reason"] = "evaluation outcome is unconfirmed",
            });
        }
        if (fixtures?.HasUnconfirmedWrite == true)
        {
            cleanup["status"] = "FAIL";
            cleanup["failures"]!.AsArray().Add(new JsonObject
            {
                ["operation"] = Restore, ["reason"] = "Fixture write is unconfirmed; do not retry automatically.",
            });
        }
        if (effect is not null && fixtures is { HasUnconfirmedWrite: false } && observed.Restores is not null &&
            cleanup["failures"] is JsonArray { Count: > 0 } failures && failures.All(static row => Text(row?["operation"]) == Restore))
            effect.ConfirmedFixtureCleanupRefusal = true;
        return cleanup;

        LegacySmokeV1CleanupObservation Unavailable(string error) => new(null, null, error, null, null, null);
    }

    private static JsonObject CleanupResult(LegacySmokeV1Teardown teardown, LegacySmokeV1CleanupObservation observation, bool observed = true)
    {
        var attempted = new JsonArray();
        var failures = new JsonArray();
        var resetFailures = new JsonArray();
        var restoredFiles = new JsonArray();
        JsonObject? debugStop = null;
        var remaining = RuntimeState(observation.RemainingGroups, observation.RemainingCheckpoints);
        string? scopeError = observation.ScopeError;
        if (observed && scopeError is null && (observation.GroupsBefore is null || observation.RemainingGroups is null || observation.RemainingCheckpoints is null))
            scopeError = "runtime smoke cleanup scope was not observed";
        if (scopeError is not null) failures.Add(new JsonObject { ["operation"] = "runtime_smoke_scope", ["reason"] = scopeError });
        if (teardown.Groups is { } plannedGroups && observation.GroupClears is { } clearedGroups)
            for (int index = 0; index < clearedGroups.Length; index++)
            {
                var name = plannedGroups[index];
                var outcome = clearedGroups[index];
                attempted.Add($"{GroupClear}:{name}");
                if (Text(outcome["status"]) != "PASS") failures.Add(new JsonObject
                {
                    ["operation"] = GroupClear, ["name"] = name, ["reason"] = Text(outcome["reason"]) ?? "instrumentation cleanup failed",
                    ["result"] = outcome,
                });
            }
        if (observation.GroupsBefore is { Length: > 0 } groups)
            failures.Add(new JsonObject
            {
                ["operation"] = "runtime_smoke_residue", ["reason"] = "runtime smoke state still owns instrumentation groups",
                ["remaining_runtime_smoke_state"] = RuntimeState(groups, null),
            });
        if (observation.UiDisconnect is { } disconnect)
        {
            attempted.Add("ui.disconnect");
            if (Text(disconnect["status"]) != "PASS") failures.Add(new JsonObject
            {
                ["operation"] = "ui.disconnect", ["reason"] = Text(disconnect["reason"]), ["result"] = disconnect.DeepClone(),
            });
        }
        if (teardown.Stop || observation.StopError is not null)
        {
            if (teardown.Stop) attempted.Add("stop_debug:graceful");
            string? stopError = observation.StopError ?? scopeError;
            debugStop = new JsonObject { ["status"] = stopError is null ? "PASS" : "FAIL", ["mode"] = "graceful" };
            if (stopError is null) debugStop["result"] = new JsonObject { ["success"] = true };
            else
            {
                debugStop["reason"] = stopError;
                failures.Add(new JsonObject { ["operation"] = "stop_debug", ["mode"] = "graceful", ["reason"] = stopError, ["result"] = debugStop.DeepClone() });
            }
        }
        if (teardown.Restores is { } planned && observation.Restores is { } observedRestores)
            for (int index = 0; index < observedRestores.Length; index++)
            {
                var outcome = observedRestores[index];
                attempted.Add($"restore_file:{planned[index].Path}");
                if (outcome.Result is { } restored) restoredFiles.Add(restored);
                else failures.Add(new JsonObject { ["operation"] = Restore, ["path"] = outcome.Path, ["reason"] = outcome.Error });
            }
        if (teardown.Hygiene)
        {
            attempted.Add(Hygiene);
            if (Text(observation.Hygiene?["status"]) != "PASS")
                failures.Add(new JsonObject
                {
                    ["operation"] = Hygiene,
                    ["reason"] = Text(observation.Hygiene?["reason"]) ?? scopeError ?? "debug hygiene cleanup failed",
                    ["result"] = observation.Hygiene,
                });
        }
        if (teardown.Reset)
        {
            attempted.Add("runtime_smoke_reset");
            if (observation.RemainingGroups is { Length: > 0 })
                ResetFailure("instrumentation_groups", "instrumentation groups require asynchronous cleanup");
            if ((observation.ResetError ?? scopeError) is { } resetError)
                ResetFailure("runtime_smoke_reset", resetError);
            else if (observation.RemainingCheckpoints is { Length: > 0 })
                ResetFailure("output_checkpoints", "runtime smoke reset left output checkpoints");
        }
        var cleanup = new JsonObject
        {
            ["status"] = failures.Count == 0 ? "PASS" : "FAIL", ["attempted"] = attempted, ["failures"] = failures,
            ["restored_files"] = restoredFiles, ["debug_stop"] = debugStop,
            ["reset_failures"] = resetFailures,
            ["remaining_runtime_smoke_state"] = remaining,
        };
        if (observation.UiDisconnect is { } observedDisconnect) cleanup["ui_disconnect"] = observedDisconnect;
        return cleanup;

        void ResetFailure(string name, string error)
        {
            var failure = new JsonObject { ["name"] = name, ["error"] = error };
            resetFailures.Add(failure);
            failures.Add(new JsonObject { ["operation"] = "runtime_smoke_reset", ["reason"] = error, ["result"] = failure.DeepClone() });
        }
    }

    private static JsonObject RuntimeState(string[]? groups, string[]? checkpoints) => new()
    {
        ["instrumentation_groups"] = groups is null ? null : StringArray(groups),
        ["output_checkpoints"] = checkpoints is null ? null : StringArray(checkpoints),
    };

    private static JsonArray StringArray(string[] items) => new(items.Select(item => (JsonNode?)JsonValue.Create(item)).ToArray());
    private static string[] Strings(JsonNode? node) => node is JsonArray values ? values.Select(item => Text(item)!).ToArray() : [];
    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
    private static bool Boolean(JsonNode? node, out bool boolean)
    {
        boolean = false;
        return node is JsonValue value && value.TryGetValue<bool>(out boolean);
    }
    private static bool Truth(JsonNode? node) => node switch
    {
        null => false,
        JsonArray items => items.Count != 0,
        JsonObject fields => fields.Count != 0,
        JsonValue value => value.GetValueKind() switch
        {
            JsonValueKind.False => false,
            JsonValueKind.String => Text(value)!.Length != 0,
            JsonValueKind.Number => double.Parse(value.ToJsonString(), CultureInfo.InvariantCulture) != 0,
            _ => true,
        },
        _ => true,
    };
}
