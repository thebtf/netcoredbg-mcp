using System.Diagnostics;
using System.Globalization;
using System.Numerics;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacyRuntimeSmokeFileRunner
{
    internal const int MaxFileBytes = 16 * 1024 * 1024;

    // Leave room for the outer MCP state and durable-run metadata added by both public routes.
    internal const int MaxEvidenceBytes = 255 * 1024;

    private const string ExecutionSubset = "Ordered v2 cases and transitions, including generated cases. Up to 16 observations per case. Actions support noop, ui.noop, wait and owned native UI operations. Settle supports idle_ms or an owned await_tracepoint_id with a bounded tracepoint_timeout_ms. Case metrics support action latency and observed memory thresholds, including wait and settle. Baseline supports control_set, debug_hygiene_preflight, fixture.restore and up to one isolated_profile.launch. Case cleanup removes its own tracepoints. Case and plan cleanup support fixture.restore, ui.disconnect, debug.trace_log.clear, graceful debug.stop and process.registry.assert_empty. Plan cleanup can remove a caller-owned tracepoint by exact ID. file.json requires local regular files on Windows, Linux or supported macOS APFS mounts; evaluation uses an owned debugger and can execute code.";

    private const string ActionLatency = "action_latency_ms";

    private const string WorkingSetDelta = "working_set_delta_mb";
    private const string PrivateBytesDelta = "private_bytes_delta_mb";
    private const string PartialMetric = "partial";

    private readonly record struct MemoryDelta(double? WorkingSet, double? PrivateBytes, string? Failure);

    private readonly record struct MetricBound(string Metric, bool IsMaximum, double Limit, JsonNode Declared)
    {
        internal JsonObject Failure(JsonNode measured) => new()
        {
            ["kind"] = "metric_threshold",
            ["metric"] = Metric,
            ["value"] = measured.DeepClone(),
            ["threshold"] = new JsonObject { [IsMaximum ? "max" : "min"] = Declared.DeepClone() },
        };
    }

    private static double? MetricNumber(JsonNode? node)
    {
        if (node is not JsonValue value) return null;
        return node.GetValueKind() switch
        {
            JsonValueKind.True => 1,
            JsonValueKind.False => 0,
            JsonValueKind.Number when value.TryGetValue<double>(out var number) => number,
            JsonValueKind.Number when value.TryGetValue<long>(out var integer) => integer,
            JsonValueKind.Number when double.TryParse(value.ToJsonString(), NumberStyles.Float,
                CultureInfo.InvariantCulture, out var limit) => limit,
            _ => null,
        };
    }

    private static IReadOnlyList<MetricBound> ReadMetricBounds(JsonObject? thresholds)
    {
        if (thresholds is null) return [];
        List<MetricBound>? bounds = null;
        foreach (var (metric, value) in thresholds)
        {
            if (metric is not (ActionLatency or WorkingSetDelta or PrivateBytesDelta or PartialMetric) || value is not JsonObject rule)
                continue;
            if (rule["max"] is { } max && MetricNumber(max) is double ceiling)
                (bounds ??= []).Add(new(metric, true, ceiling, max));
            if (rule["min"] is { } min && MetricNumber(min) is double floor)
                (bounds ??= []).Add(new(metric, false, floor, min));
        }
        return bounds is null ? Array.Empty<MetricBound>() : bounds;
    }

    private sealed record SmokeCase(JsonObject Data, List<SmokeTransition> Transitions, HashSet<JsonObject>? GuardedTracepoints,
        PreparedCleanup? Cleanup);
    private sealed record SmokeTransition(JsonObject Data, List<JsonObject> Before, List<JsonObject> After,
        LegacySmokeAction? Action, SettleMode Settle, LegacySmokeMediaPolicy? Media);
    private abstract record SettleMode;
    private sealed record IdleSettle(int Milliseconds) : SettleMode;
    private sealed record TracepointSettle(string Id, int TimeoutMs) : SettleMode;
    private readonly record struct SettleOutcome(SettleMode Mode, bool Completed, LegacyRuntimeSmokeTraceHitFailure? Failure = null)
    {
        internal string BlockedReason => Failure?.Reason ?? SettleBlockedReason;

        internal JsonObject Project()
        {
            if (Mode is IdleSettle idle) return new JsonObject { ["status"] = "PASS", ["idle_ms"] = idle.Milliseconds };
            var tracepoint = (TracepointSettle)Mode;
            var result = new JsonObject
            {
                ["status"] = Completed ? "PASS" : "BLOCKED",
                ["await_tracepoint_id"] = tracepoint.Id,
                ["tracepoint_timeout_ms"] = tracepoint.TimeoutMs,
            };
            if (!Completed) result["reason"] = BlockedReason;
            if (Failure is { } failure) result["classification"] = failure.Classification;
            return result;
        }
    }
    private const string SettleBlockedReason = "settle condition not met";

    private abstract record CleanupStep;
    private sealed record StopCleanupStep(string Mode) : CleanupStep;
    private sealed record FixtureCleanupStep(LegacyFixtureRestoreRequest Request) : CleanupStep;
    private sealed record TraceLogClearStep : CleanupStep;
    private sealed record UiDisconnectStep : CleanupStep;
    private sealed record ProfileTeardownStep(string Profile) : CleanupStep;
    private static readonly UiDisconnectStep DisconnectUiStep = new();
    private const string UiDisconnectKind = "ui.disconnect";
    private const string ProfileTeardownKind = "isolated_profile.teardown";
    private abstract record TracepointCleanupStep(string Id) : CleanupStep;
    private sealed record TracepointRemoveStep(string Id, List<JsonObject> Probes) : TracepointCleanupStep(Id);
    private sealed record ExactTracepointRemoveStep(string Id) : TracepointCleanupStep(Id);
    private static readonly TraceLogClearStep ClearTraceLogStep = new();
    private const string TraceLogClearKind = "debug.trace_log.clear";
    private const string TracepointRemoveKind = "debug.tracepoint.remove";
    private const string DebugStopKind = "debug.stop";
    private const string RegistryEmptyKind = "process.registry.assert_empty";
    private sealed record PreparedCleanup(List<CleanupStep> Steps, int RegistryAssertions)
    {
        internal int Count => Steps.Count + RegistryAssertions;
    }

    private const string BaselineLaunchKind = "isolated_profile.launch";

    private const string BaselineControlKind = "control_set";
    private const string BaselineHygieneKind = "debug_hygiene_preflight";
    private const string BaselineRestoreKind = "fixture.restore";

    private abstract record BaselineStep(string Id, string Kind);
    private sealed record BaselineLaunchStep(string Id, JsonObject Launch, JsonObject? Diagnostics) : BaselineStep(Id, BaselineLaunchKind);
    private sealed record BaselineControlStep(string Id, LegacySmokeAction Action) : BaselineStep(Id, BaselineControlKind);
    private sealed record BaselineHygieneStep(string Id, LegacySmokeHygiene Hygiene) : BaselineStep(Id, BaselineHygieneKind);
    private sealed record BaselineRestoreStep(string Id, LegacyFixtureRestoreRequest Request) : BaselineStep(Id, BaselineRestoreKind);

    private sealed class FixtureEffects(string? projectRoot) : IDisposable
    {
        private LegacyFixtureRestoreExecution? _scope;
        internal bool HasUnconfirmedWrite => _scope?.HasUnconfirmedWrite == true;

        internal async Task<JsonObject> RestoreAsync(LegacyFixtureRestoreRequest request, bool admit, CancellationToken token)
        {
            _scope ??= LegacyFixtureRestoreExecution.Open(projectRoot);
            if (admit) _scope.Admit(request, confirmBaseline: false);
            var receipt = await _scope.RestoreAsync(request, token).ConfigureAwait(false);
            receipt.Remove("baseline_file");
            return receipt;
        }

        public void Dispose() => _scope?.Dispose();
    }

    internal static JsonObject Validate(JsonNode? plan) => LegacyRuntimeSmokeV1.IsPlan(plan)
        ? LegacyRuntimeSmokeV1.Validate(plan!.AsObject()) : Prepare(plan, out _, out _, out _, out _);

    private static JsonObject Prepare(JsonNode? plan, out List<SmokeCase> executable, out PreparedCleanup? planCleanup,
        out List<BaselineStep>? baseline, out JsonObject? declaredDiagnostics)
    {
        executable = [];
        planCleanup = null;
        baseline = null;
        declaredDiagnostics = null;
        var result = LegacyRuntimeSmokeValidation.ValidateNative(plan, out var generated);
        result["native_execution_subset"] = ExecutionSubset;
        if (Text(result["status"]) == "INVALID_SETUP") return result;
        string? reason = Unsupported(plan, generated, executable, out planCleanup, out baseline, out declaredDiagnostics);
        if (reason is null && plan?["metrics_thresholds"] is JsonObject thresholds)
        {
            long budget = CaseEvidenceBudget(planCleanup, ReadMetricBounds(thresholds));
            if (BoundedBytes(thresholds, budget) is null) reason = "metric thresholds exceed the native response budget";
            else
            {
                var empty = CreateRunResult(result["generated_case_count"]!.GetValue<int>(), thresholds, NoGlobalInput(plan!["input_policy"]));
                UpdateRunSummary(empty, "PASS", "runtime smoke v2 scenario passed", int.MaxValue, long.MaxValue);
                if (BoundedBytes(empty, budget) is null) reason = "metric thresholds exceed the native response budget";
            }
        }
        if (reason is not null)
        {
            result["status"] = "BLOCKED";
            result["can_run"] = false;
            result["reason"] = reason;
            result["blocked"] = new JsonObject
            {
                ["reason"] = reason,
                ["requested"] = new JsonObject(),
                ["accepted"] = new JsonObject { ["native_subset"] = ExecutionSubset },
                ["next_step"] = "Use a supported plan or run this plan with the Python runtime."
            };
        }
        return result;
    }

    private static string? Unsupported(JsonNode? plan, List<JsonObject> generated, List<SmokeCase> executable,
        out PreparedCleanup? planCleanup, out List<BaselineStep>? baseline, out JsonObject? declaredDiagnostics)
    {
        planCleanup = null;
        baseline = null;
        declaredDiagnostics = null;
        if (plan is not JsonObject root || Text(root["schema"]) != "netcoredbg.runtime_smoke.v2") return "only v2 plans are supported";
        if (!Only(root, "schema", "name", "description", "cases", "generate", "budgets", "diagnostics", "cleanup", "baseline", "stop_on_first_failed_assertion", "metrics_thresholds", "input_policy", "run_confidence")) return "unsupported plan field";
        bool noGlobalInput = NoGlobalInput(root["input_policy"]);
        if (root.TryGetPropertyValue("diagnostics", out var metadata))
        {
            if (metadata is not JsonObject diagnostics || !Only(diagnostics, "app_diagnostics") ||
                diagnostics["app_diagnostics"] is not JsonObject app ||
                !Only(app, "diagnostic_launch") || app["diagnostic_launch"] is not JsonObject launch || !UsesAppDiagnostics(root))
                return "only app diagnostic launch plan metadata paired with an app_diagnostics probe is supported";
            declaredDiagnostics = LegacyRuntimeSmokeValidation.NormalizeAppDiagnosticsLaunch(launch);
            var evidence = declaredDiagnostics["evidence"]!.AsObject();
            if (Text(evidence["path"]) is not { Length: <= 4096 }) return "diagnostic JSON path must be bounded";
        }
        if (PrepareBaseline(root["baseline"], declaredDiagnostics, noGlobalInput, out baseline) is { } baselineError) return baselineError;
        bool hasLaunchDiagnostics = declaredDiagnostics is not null || baseline?.Exists(static step => step is BaselineLaunchStep { Diagnostics: not null }) == true;
        if (root["cleanup"] is JsonObject rootCleanup && !TryPreparePlanCleanup(rootCleanup, out planCleanup))
            return "only plan cleanup with up to 16 supported steps is allowed: debug.stop, process.registry.assert_empty, fixture.restore, ui.disconnect, debug.trace_log.clear or exact-ID debug.tracepoint.remove";
        if (root["budgets"] is JsonObject budgets && !Only(budgets, "max_actions", "max_elapsed_seconds")) return "unsupported budget field";
        if (root["generate"] is JsonObject generate && !Only(generate, "template", "matrix", "id_pattern")) return "unsupported generate field";
        foreach (var (item, rendered) in Cases(root, generated))
        {
            if (!(rendered ? Only(item, "id", "transitions", "rendered_from", "cleanup") : Only(item, "id", "transitions", "cleanup"))) return "unsupported case field";
            if (item["id"] is not null && Text(item["id"]) is null) return "case id must be a string";
            var transitions = (JsonArray?)item["transitions"];
            if (transitions is { Count: > 16 }) return "up to 16 transitions per case are supported";
            var prepared = new List<SmokeTransition>(transitions?.Count ?? 0);
            int probeCount = 0;
            foreach (var node in (IEnumerable<JsonNode?>?)transitions ?? [])
            {
                if (node is not JsonObject transition) return "each transition must be an object";
                if (!Only(transition, "id", "action", "settle", "probes", "correlation")) return "unsupported transition field";
                LegacySmokeMediaPolicy? media = null;
                if (transition["correlation"] is { } correlation)
                {
                    var errors = new List<string>();
                    media = LegacySmokeMediaPolicy.Parse(correlation, "transition", errors);
                    if (errors.Count > 0) return errors[0];
                    if (transition["action"] is JsonObject mediaAction && LegacySmokeMediaReceipt.Validate(mediaAction) is { } receiptError)
                        return receiptError;
                }
                if (transition["id"] is not null && Text(transition["id"]) is null) return "transition id must be a string";
                LegacySmokeAction? action = null;
                if (transition["action"] is { } rawAction)
                {
                    if (PrepareAction(rawAction, noGlobalInput, out var preparedAction) is { } actionError) return actionError;
                    action = preparedAction;
                }
                SettleMode settleMode;
                if (!transition.TryGetPropertyValue("settle", out var rawSettle)) settleMode = new IdleSettle(250);
                else
                {
                    if (rawSettle is not JsonObject settle || !Only(settle, "idle_ms", "await_tracepoint_id", "tracepoint_timeout_ms"))
                        return "unsupported settle field or value";
                    if (settle.TryGetPropertyValue("await_tracepoint_id", out var rawId))
                    {
                        if (ReadTracepointId(rawId) is not { } id)
                            return "settle await_tracepoint_id must be a nonempty string of at most 4096 characters";
                        if (!TryDuration(settle, 2000, out var timeout, "tracepoint_timeout_ms"))
                            return "settle tracepoint_timeout_ms must be a non-negative integer of at most 2147483647 milliseconds";
                        settleMode = new TracepointSettle(id, timeout);
                    }
                    else
                    {
                        if (!TryDuration(settle, 250, out var settleMs))
                            return "settle idle_ms must be a non-negative integer of at most 2147483647 milliseconds";
                        settleMode = new IdleSettle(settleMs);
                    }
                }
                var probes = transition["probes"] as IEnumerable<JsonNode?>;
                var before = new List<JsonObject>();
                var after = new List<JsonObject>();
                foreach (var probeNode in probes ?? [])
                {
                    if (++probeCount > 16) return "up to 16 probes per case are supported";
                    if (probeNode is not JsonObject candidate) return "each probe must be an object";
                    string? reason = UnsupportedProbe(candidate, allowLaunchDiagnostics: hasLaunchDiagnostics, media: media is not null);
                    if (reason is not null) return reason;
                    if (Text(candidate["kind"]) == "oracle_pack" && candidate["sources"] is JsonArray sources)
                    {
                        probeCount += sources.Count;
                        if (probeCount > 16) return "up to 16 probes per case are supported";
                    }
                    if (LegacyRuntimeSmokeV2.RunsInPhase(candidate, "before")) before.Add(candidate);
                    if (LegacyRuntimeSmokeV2.RunsInPhase(candidate, "after")) after.Add(candidate);
                }
                prepared.Add(new SmokeTransition(transition, before, after, action, settleMode, media));
            }
            HashSet<JsonObject>? guardedTracepoints = null;
            List<CleanupStep>? cleanupSteps = null;
            int registryAssertions = 0;
            if (item.TryGetPropertyValue("cleanup", out var cleanup))
            {
                if (cleanup is not JsonArray steps) return "cleanup must be a list";
                for (int index = steps.Count - 1; index >= 0; index--)
                {
                    if (steps[index] is not JsonObject request) return "cleanup step must be an object";
                    if (IsRegistryAssertion(request))
                    {
                        registryAssertions++;
                        continue;
                    }
                    if (PrepareSharedCleanupStep(request, index, executable.Count) is { } preparedStep)
                    {
                        (cleanupSteps ??= []).Add(preparedStep);
                        continue;
                    }
                    if (Text(request["kind"]) == BaselineRestoreKind) return "fixture.restore cleanup requires path and baseline_file";
                    if (!Only(request, "kind", "file", "line", "id")
                        || Text(request["kind"]) != TracepointRemoveKind || !TryTracepointLocation(request, out var guardFile, out var guardLine))
                        return "only cleanup of a tracepoint requested by this case is supported";
                    var pathComparer = OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal;
                    List<JsonObject>? matched = null;
                    foreach (var probe in LeafProbes(prepared.SelectMany(transition => transition.Before.Concat(transition.After))))
                    {
                        if (Text(probe["kind"]) != "debug.tracepoint" || !TryTracepointLocation(probe, out var probeFile, out var probeLine)
                            || probeLine != guardLine || !pathComparer.Equals(probeFile, guardFile)) continue;
                        (guardedTracepoints ??= new HashSet<JsonObject>()).Add(probe);
                        (matched ??= []).Add(probe);
                    }
                    if (matched is null) return "tracepoint cleanup does not match a probe in this case";
                    (cleanupSteps ??= []).Add(new TracepointRemoveStep(Text(request["id"]) ?? "", matched));
                }
            }
            var caseCleanup = cleanupSteps is null && registryAssertions == 0 ? null : new PreparedCleanup(cleanupSteps ?? [], registryAssertions);
            executable.Add(new SmokeCase(item, prepared, guardedTracepoints, caseCleanup));
        }
        return null;
    }

    private static string? PrepareBaseline(JsonNode? raw, JsonObject? fallbackDiagnostics, bool noGlobalInput,
        out List<BaselineStep>? baseline)
    {
        baseline = null;
        if (raw is null or JsonObject { Count: 0 }) return null;
        if (raw is not JsonObject config || !Only(config, "steps")) return "unsupported baseline field";
        if (config["steps"] is not JsonArray steps) return "baseline.steps must be a list";
        baseline = new(steps.Count);
        bool launches = false;
        foreach (var node in steps)
        {
            if (node is not JsonObject step) return "baseline step must be an object";
            string? id = Text(step["id"]);
            if (step["id"] is not null && id is null) return "baseline step id must be a string";
            if (string.IsNullOrEmpty(id)) id = $"baseline-{baseline.Count + 1}";
            switch (Text(step["kind"]))
            {
                case BaselineLaunchKind:
                    if (launches) return "baseline supports at most one isolated_profile.launch";
                    if (!Only(step, "id", "kind", "launch", "app_diagnostics")) return "unsupported baseline step field";
                    if (step["launch"] is not JsonObject launch) return "isolated_profile.launch requires a launch object";
                    if (ValidateBaselineLaunch(launch) is { } error) return error;
                    JsonObject? diagnostics = fallbackDiagnostics;
                    if (step["app_diagnostics"] is { } rawDiagnostics)
                    {
                        if (rawDiagnostics is not JsonObject diagnostic || !Only(diagnostic, "evidence_dir", "file_name"))
                            return "unsupported launch app_diagnostics field";
                        var evidenceDir = Text(diagnostic["evidence_dir"]);
                        var fileName = Text(diagnostic["file_name"]);
                        if (diagnostic["evidence_dir"] is not null && !OrdinaryDiagnosticPath(evidenceDir, directory: true) ||
                            diagnostic["file_name"] is not null && !OrdinaryDiagnosticPath(fileName, directory: false))
                            return "launch app_diagnostics expects an ordinary project-relative directory and file name";
                        diagnostics = LegacyRuntimeSmokeValidation.AppDiagnosticsLaunchContract(null, evidenceDir, fileName);
                    }
                    baseline.Add(new BaselineLaunchStep(id, launch, diagnostics));
                    launches = true;
                    break;
                case BaselineControlKind:
                    if (!Only(step, "id", "kind", "action")) return "unsupported baseline step field";
                    if (PrepareAction(step["action"], noGlobalInput, out var action) is { } actionError) return actionError;
                    baseline.Add(new BaselineControlStep(id, action));
                    break;
                case BaselineHygieneKind:
                    if (!Only(step, "id", "kind", "file", "clear_breakpoints", "clear_trace_log", "clear_exception_filters"))
                        return "unsupported baseline step field";
                    var rawFile = step["file"];
                    bool scoped = LegacyRuntimeSmokeValidation.Truth(rawFile);
                    string? file = scoped ? Text(rawFile) : null;
                    if (scoped && file is null) return "baseline hygiene file must be a string or null";
                    baseline.Add(new BaselineHygieneStep(id, new(file, Flag(step, "clear_breakpoints", true),
                        Flag(step, "clear_trace_log", true), Flag(step, "clear_exception_filters", false))));
                    break;
                case BaselineRestoreKind:
                    if (!Only(step, "id", "kind", "path", "baseline_file")) return "unsupported baseline step field";
                    if (Text(step["path"]) is not { Length: > 0 } path || Text(step["baseline_file"]) is not { Length: > 0 } baselineFile)
                        return "fixture.restore requires path and baseline_file";
                    baseline.Add(new BaselineRestoreStep(id, new($"baseline.steps[{baseline.Count}]", path, null, baselineFile)));
                    break;
                default:
                    return "only isolated_profile.launch, control_set, debug_hygiene_preflight and fixture.restore are supported in baseline.steps";
            }
        }
        return null;

        static bool Flag(JsonObject step, string key, bool fallback) =>
            step.TryGetPropertyValue(key, out var value) ? LegacyRuntimeSmokeValidation.Truth(value) : fallback;
    }

    private static bool OrdinaryDiagnosticPath(string? value, bool directory)
    {
        if (value is not { Length: <= 4096 }) return false;
        if (value.Length == 0) return true;
        var parts = value.Split(['/', '\\']);
        return (directory || parts.Length == 1) && parts.All(part => part.Length != 0 && part is not "." and not ".." &&
            part.All(c => char.IsLetterOrDigit(c) || c is '_' or '-' or '.') && !part.EndsWith('.'));
    }

    private static string? ValidateBaselineLaunch(JsonObject launch)
    {
        foreach (var (key, value) in launch)
        {
            switch (key)
            {
                case "program" or "cwd" or "build_project" or "build_configuration":
                    if (value is not null && Text(value) is null) return $"baseline launch {key} must be a string or null";
                    break;
                case "stop_at_entry" or "pre_build":
                    if (value is not JsonValue boolean || !boolean.TryGetValue<bool>(out _)) return $"baseline launch {key} must be a boolean";
                    break;
                case "args":
                    if (value is not null && (value is not JsonArray args || args.Any(arg => Text(arg) is null)))
                        return "baseline launch args must be a list of strings or null";
                    break;
                case "env":
                    if (value is not null && (value is not JsonObject env || env.Any(entry => entry.Value is not null && Text(entry.Value) is null)))
                        return "baseline launch env must be an object with string or null values";
                    break;
                default:
                    return "unsupported baseline launch field";
            }
        }
        return null;
    }

    private static bool TryPreparePlanCleanup(JsonObject cleanup, out PreparedCleanup? prepared)
    {
        prepared = null;
        if (!Only(cleanup, "steps")) return false;
        if (!cleanup.TryGetPropertyValue("steps", out var raw)) return true;
        if (raw is not JsonArray { Count: <= 16 } steps) return false;
        if (steps.Count == 0) return true;
        var ordered = new List<CleanupStep>(steps.Count);
        int assertions = 0;
        for (int i = steps.Count - 1; i >= 0; i--)
        {
            if (steps[i] is not JsonObject step) return false;
            if (IsRegistryAssertion(step)) assertions++;
            else if (Text(step["kind"]) == TracepointRemoveKind)
            {
                if (!Only(step, "kind", "id", "tracepoint_id")) return false;
                var id = ReadTracepointId(step["id"]);
                var alias = ReadTracepointId(step["tracepoint_id"]);
                if ((step.ContainsKey("id") && id is null) || (step.ContainsKey("tracepoint_id") && alias is null)
                    || (id is not null && alias is not null && id != alias) || (id ?? alias) is not { } exact)
                    return false;
                ordered.Add(new ExactTracepointRemoveStep(exact));
            }
            else if (PrepareSharedCleanupStep(step, i) is { } shared) ordered.Add(shared);
            else return false;
        }
        prepared = new(ordered, assertions);
        return true;
    }

    private static string? ReadTracepointId(JsonNode? raw) =>
        Text(raw) is { Length: > 0 and <= 4096 } id && !string.IsNullOrWhiteSpace(id) ? id : null;

    private static bool IsRegistryAssertion(JsonObject step) => Text(step["kind"]) == RegistryEmptyKind && Only(step, "kind");

    private static CleanupStep? PrepareSharedCleanupStep(JsonObject step, int index, int? caseIndex = null)
    {
        switch (Text(step["kind"]))
        {
            case DebugStopKind when Only(step, "kind", "mode"):
                var mode = Text(step["mode"]);
                if ((step["mode"] is not null && mode is null) || mode is { Length: > 128 }) return null;
                return new StopCleanupStep(string.IsNullOrEmpty(mode) ? "graceful" : mode);
            case BaselineRestoreKind:
                var location = caseIndex is int current ? $"cases[{current}].cleanup[{index}]" : $"cleanup.steps[{index}]";
                return TryCleanupRestore(step, location) is { } restore ? new FixtureCleanupStep(restore) : null;
            case TraceLogClearKind when Only(step, "kind"):
                return ClearTraceLogStep;
            case UiDisconnectKind when Only(step, "kind"):
                return DisconnectUiStep;
            case ProfileTeardownKind when Only(step, "kind", "profile"):
                if (step["profile"] is { } profile && Text(profile) is null) return null;
                return new ProfileTeardownStep(Text(step["profile"]) is { Length: > 0 } selected ? selected : "auto");
            default:
                return null;
        }
    }

    private static LegacyFixtureRestoreRequest? TryCleanupRestore(JsonObject step, string location) =>
        Only(step, "kind", "path", "baseline_file") && Text(step["path"]) is { Length: > 0 } path &&
        Text(step["baseline_file"]) is { Length: > 0 } file ? new(location, path, null, file) : null;

    private static bool NoGlobalInput(JsonNode? policy) =>
        policy is JsonObject input && input["no_global_input"]?.GetValueKind() == JsonValueKind.True;

    private static string? PrepareAction(JsonNode? raw, bool noGlobalInput, out LegacySmokeAction prepared)
    {
        prepared = null!;
        if (raw is not JsonObject action) return "unsupported action";
        if (action.TryGetPropertyValue("input_policy", out var policy))
        {
            if (policy is not JsonObject input || !Only(input, "no_global_input") ||
                (input.TryGetPropertyValue("no_global_input", out var flag) &&
                    flag?.GetValueKind() is not (JsonValueKind.True or JsonValueKind.False)))
                return "action input_policy requires an object with optional boolean no_global_input";
            noGlobalInput |= NoGlobalInput(input);
        }
        switch (Text(action["kind"]))
        {
            case "noop" or "ui.noop" when Only(action, "kind", "input_policy"):
                prepared = new LegacySmokeNoop(noGlobalInput);
                return null;
            case "wait" when Only(action, "kind", "idle_ms", "input_policy"):
                prepared = !action.TryGetPropertyValue("idle_ms", out var idle) ? new LegacySmokeWait(0, noGlobalInput)
                    : ReadWait(idle) is BigInteger milliseconds && milliseconds.Sign >= 0 ? new LegacySmokeWait(milliseconds, noGlobalInput)
                    : new LegacySmokeInvalidWait(idle, noGlobalInput);
                return null;
            case "ui.invoke" or "ui.click" or "ui.hover" or "ui.drag" or "ui.input.ensure_target" or "ui.click_verified" or
                "ui.right_click_verified" or "ui.double_click_verified" or "ui.key_sequence" or "ui.text.type_replace_selection" or
                "ui.grid.get_state" or "ui.grid.assert_range" or "ui.grid.ensure_visible" or "ui.grid.select" or "ui.grid.select_row" or
                "ui.grid.click_row" or "ui.grid.right_click_row" or "ui.grid.double_click_row":
                prepared = LegacySmokeUiAction.Prepare(Text(action["kind"])!, action, noGlobalInput);
                return null;
            default:
                return "unsupported runtime smoke action or action fields";
        }
    }

    private static BigInteger? ReadWait(JsonNode? raw)
    {
        if (Text(raw) is string text)
        {
            var trimmed = text.Trim();
            if (BigInteger.TryParse(trimmed, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var direct)) return direct;
            var digits = new StringBuilder(trimmed.Length);
            bool previousDigit = false;
            foreach (var rune in trimmed.EnumerateRunes())
            {
                if (rune.Value is '+' or '-' && digits.Length == 0) digits.Append((char)rune.Value);
                else if (rune.Value == '_' && previousDigit) { }
                else if (Rune.GetUnicodeCategory(rune) == UnicodeCategory.DecimalDigitNumber)
                {
                    digits.Append((char)('0' + (int)Rune.GetNumericValue(rune)));
                    previousDigit = true;
                    continue;
                }
                else return null;
                previousDigit = false;
            }
            return previousDigit && BigInteger.TryParse(digits.ToString(), NumberStyles.AllowLeadingSign,
                CultureInfo.InvariantCulture, out var normalized) ? normalized : null;
        }
        if (raw?.GetValueKind() != JsonValueKind.Number) return null;
        string literal = raw.ToJsonString();
        if (BigInteger.TryParse(literal, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var number)) return number;
        return double.TryParse(literal, NumberStyles.Float, CultureInfo.InvariantCulture, out var floating) &&
            double.IsFinite(floating) && Math.Truncate(floating) == floating ? new BigInteger(floating) : null;
    }

    private static bool TryDuration(JsonObject input, int fallback, out int duration, string field = "idle_ms")
    {
        duration = fallback;
        if (!input.TryGetPropertyValue(field, out var raw)) return true;
        long ms;
        bool valid = Text(raw) is string text
            ? long.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out ms)
            : JsonIntegerInput.TryRead(raw, out ms);
        if (!valid || ms is < 0 or > int.MaxValue) return false;
        duration = (int)ms;
        return true;
    }

    private static IEnumerable<(JsonObject Case, bool Rendered)> Cases(JsonObject root, List<JsonObject>? generated = null)
    {
        if (root["cases"] is JsonArray declared)
            foreach (var item in declared.OfType<JsonObject>()) yield return (item, false);
        if (root["generate"] is not null)
            foreach (var item in generated ?? LegacyRuntimeSmokeV2.Generate(root, [])) yield return (item, true);
    }

    private static string? UnsupportedProbe(JsonObject probe, bool allowLaunchDiagnostics = false, bool media = false)
    {
        if (probe["name"] is not null && Text(probe["name"]) is null) return "probe name must be a string";
        if (LegacySmokeUiProbe.Supports(Text(probe["kind"]))) return null;
        if (Text(probe["kind"]) == "app_diagnostics") return LegacySmokeAppDiagnostics.Unsupported(probe, allowLaunchDiagnostics, media);
        if (Text(probe["kind"]) == "debug.tracepoint")
        {
            if (!Only(probe, "kind", "phase", "phases", "name", "file", "line", "expression", "expected_hit_count", "expected_route", "expected", "expect", "correlation_source", "identity"))
                return "unsupported debug.tracepoint field";
            if (!TryTracepointLocation(probe, out _, out _) || Text(probe["expression"]) is not { Length: > 0 and <= 4096 })
                return "debug.tracepoint requires a local source, a positive line and a bounded expression";
            if (probe["expected_route"] is not null && Text(probe["expected_route"]) is not { Length: <= 4096 })
                return "debug.tracepoint expected_route must be a bounded string";
            return null;
        }
        if (Text(probe["kind"]) == "oracle_pack")
        {
            if (!Only(probe, "kind", "phase", "phases", "name", "schema", "id", "status", "checks", "limits",
                "description", "probes", "sources", "failure_modes", "redaction")) return "unsupported oracle_pack field";
            if (Text(probe["id"]) is not { Length: > 0 and <= 4096 }) return "oracle_pack requires a bounded ID";
            if (probe["sources"] is JsonArray sources)
            {
                if (sources.Count > 16) return "oracle_pack has too many sources";
                foreach (var source in sources)
                {
                    if (source is not JsonObject entry || entry["probe"] is not JsonObject input ||
                        (Text(input["kind"]) is not ("file.json" or "output.since" or "output.field" or "debug.evaluate" or "app_diagnostics" or "process.metric" or "debug.tracepoint") &&
                            !LegacySmokeUiProbe.Supports(Text(input["kind"]))))
                        return "native oracle_pack source kind is unsupported";
                    if (UnsupportedProbe(input, allowLaunchDiagnostics, media) is { } reason) return reason;
                }
            }
            return null;
        }
        if (Text(probe["kind"]) == "process.metric")
        {
            if (!Only(probe, "kind", "phase", "phases", "name", "pid", "process_id")) return "unsupported process.metric field";
            return TryMetricPid(probe, out _) ? null : "process.metric requires a positive PID if one is supplied";
        }
        if (Text(probe["kind"]) == "output.since")
        {
            if (!Only(probe, "kind", "phase", "phases", "name", "checkpoint", "required", "forbidden", "regex", "max_matches")) return "unsupported output.since field";
            if (probe["checkpoint"] is not null && Text(probe["checkpoint"]) is null) return "checkpoint must be a string or null";
            if (probe.ContainsKey("regex") && (probe["regex"] is not JsonValue regex || !regex.TryGetValue<bool>(out _))) return "regex must be a boolean";
            if (!Patterns(probe["required"]) || !Patterns(probe["forbidden"])) return "output.since patterns must be bounded lists of strings";
            if (probe.ContainsKey("max_matches") && !JsonIntegerInput.TryRead(probe["max_matches"], out _)) return "max_matches must be an integer or a JSON integer form";
            return null;
        }
        if (Text(probe["kind"]) == "output.field")
        {
            if (!Only(probe, "kind", "phase", "phases", "name", "checkpoint", "source", "reason", "field", "expected", "expect")) return "unsupported output.field field";
            foreach (var key in new[] { "checkpoint", "source", "reason", "field" })
                if (probe[key] is not null && (Text(probe[key]) is not string text || text.Length > 4096)) return $"{key} must be a bounded string or null";
            return null;
        }
        if (Text(probe["kind"]) == "debug.evaluate")
        {
            if (!Only(probe, "kind", "phase", "phases", "name", "expression", "expected", "correlation_source", "identity", "thread_id", "frame_name")) return "unsupported debug.evaluate field";
            if (Text(probe["expression"]) is not string evaluationExpression || evaluationExpression.Length > 4096) return "expression must be a bounded string";
            return null;
        }
        if (Text(probe["kind"]) != "file.json") return "unsupported native smoke probe kind";
        if (!OperatingSystem.IsWindows() && !LinuxFileObservationWire.Supported)
            return OperatingSystem.IsMacOS() ? "native file observation requires macOS 15.5 or later on x64 or arm64"
                : "native file observation requires Windows or 64-bit Linux";
        if (!Only(probe, "kind", "phase", "phases", "name", "path", "jsonpath", "path_expr", "expected", "expect")) return "unsupported probe field";
        string? path = Text(probe["path"]) is { Length: > 0 } rawPath ? ResolveFileProbePath(rawPath) : null;
        if (path is null || !LocalFilePath(path)) return OperatingSystem.IsWindows()
            ? "file path must be on a Windows drive reported as fixed, without device names or alternate streams"
            : OperatingSystem.IsMacOS() ? "file path must be an absolute local macOS path" : "file path must be an absolute local Linux path";
        if (FileJsonExpression(probe) is not { Length: > 0 and <= LegacyJsonPath.MaxExpressionLength }) return "jsonpath must be a nonempty bounded expression";
        return null;
    }

    private static string? FileJsonExpression(JsonObject probe)
    {
        var explicitExpression = probe["jsonpath"];
        var expression = Text(explicitExpression);
        return explicitExpression is null || expression == "" ? Text(probe["path_expr"]) : expression;
    }

    private static bool TryMetricPid(JsonObject probe, out int? pid)
    {
        pid = null;
        if ((probe["pid"] ?? probe["process_id"]) is not { } value) return true;
        long number;
        bool valid = Text(value) is string text
            ? long.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out number)
            : JsonIntegerInput.TryRead(value, out number);
        if (!valid || number is < 1 or > int.MaxValue) return false;
        pid = (int)number;
        return true;
    }

    private static bool TryTracepointLocation(JsonObject value, out string file, out long line)
    {
        file = "";
        line = 0;
        if (Text(value["file"]) is not { Length: > 0 and <= 4096 } path ||
            !JsonIntegerInput.TryRead(value["line"], out line) || line is < 1 or > int.MaxValue) return false;
        try { file = Path.GetFullPath(path); return true; }
        catch (Exception ex) when (ex is ArgumentException or NotSupportedException or IOException) { return false; }
    }

    private static string? ResolveFileProbePath(string path)
    {
        if (Path.IsPathFullyQualified(path)) return path;
        // The published probe resolves relative to the server, not to --project.
        // Do not normalize before the ordinary local-file rules check the components.
        return Path.IsPathRooted(path) ? null : Path.Combine(Environment.CurrentDirectory, path);
    }

    private static bool LocalFilePath(string path)
    {
        if (!OperatingSystem.IsWindows()) return LinuxFileObservationWire.Supported && path.StartsWith('/') &&
            !path.StartsWith("//", StringComparison.Ordinal) && !path.Contains('\0');
        if (path.Length < 4 || !char.IsAsciiLetter(path[0]) || path[1] != ':' || (path[2] != '\\' && path[2] != '/')) return false;
        foreach (string part in path[3..].Split(['\\', '/']))
        {
            if (part.Length == 0 || part is "." or ".." || part.EndsWith(' ') || part.EndsWith('.') || part.IndexOfAny(Path.GetInvalidFileNameChars()) >= 0) return false;
            string stem = part.Split('.')[0].TrimEnd(' ');
            if (Regex.IsMatch(stem, @"\A(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])\z", RegexOptions.IgnoreCase | RegexOptions.CultureInvariant)) return false;
        }
        try { return new DriveInfo(path[..3]).DriveType == DriveType.Fixed; }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or ArgumentException or System.Security.SecurityException)
        { return false; }
    }

    private static IEnumerable<JsonObject> Transitions(JsonNode? plan)
    {
        if (plan is not JsonObject root || Text(root["schema"]) != "netcoredbg.runtime_smoke.v2") yield break;
        foreach (var (item, _) in Cases(root))
            if (item["transitions"] is JsonArray transitions)
                foreach (var transition in transitions.OfType<JsonObject>()) yield return transition;
    }

    private static IEnumerable<JsonObject> Probes(JsonNode? plan)
    {
        foreach (var transition in Transitions(plan))
            if (transition["probes"] is JsonArray probes)
                foreach (var probe in LeafProbes(probes.OfType<JsonObject>())) yield return probe;
    }

    private static IEnumerable<JsonObject> LeafProbes(IEnumerable<JsonObject> probes)
    {
        foreach (var probe in probes)
        {
            if (Text(probe["kind"]) != "oracle_pack") yield return probe;
            else if (probe["sources"] is JsonArray sources)
                foreach (var source in sources.OfType<JsonObject>())
                    if (source["probe"] is JsonObject leaf) yield return leaf;
        }
    }

    internal static bool UsesOutput(JsonNode? plan) => Probes(plan).Any(probe => Text(probe["kind"]) is "output.since" or "output.field");
    internal static bool UsesEvaluation(JsonNode? plan) => Probes(plan).Any(probe => Text(probe["kind"]) == "debug.evaluate");
    internal static bool UsesMedia(JsonNode? plan) => (plan as JsonObject)?["cases"] is JsonArray cases && cases.OfType<JsonObject>().Any(item =>
        item["transitions"] is JsonArray transitions && transitions.OfType<JsonObject>().Any(transition => transition["correlation"] is JsonObject));

    internal static bool UsesTracepoint(JsonNode? plan) => Probes(plan).Any(probe => Text(probe["kind"]) == "debug.tracepoint")
        || Transitions(plan).Any(transition => transition["settle"] is JsonObject settle && settle.ContainsKey("await_tracepoint_id"))
        || (plan is JsonObject root && root["cleanup"] is JsonObject cleanup && cleanup["steps"] is JsonArray steps
            && steps.OfType<JsonObject>().Any(step => Text(step["kind"]) == TracepointRemoveKind));
    internal static bool UsesOwnedLaunch(JsonNode? plan) => UsesBaselineLaunch(plan) || LegacyRuntimeSmokeV1.UsesLaunch(plan);
    internal static bool UsesBaselineLaunch(JsonNode? plan) => BaselineSteps(plan, BaselineLaunchKind).Any();
    internal static bool UsesBaselineHygiene(JsonNode? plan) => BaselineSteps(plan, BaselineHygieneKind).Any();
    internal static bool UsesFixtureRestore(JsonNode? plan) => plan is JsonObject root && Text(root["schema"]) == "netcoredbg.runtime_smoke.v2" &&
        (BaselineSteps(plan, BaselineRestoreKind).Any() || root["cleanup"] is JsonObject cleanup && HasCleanupStep(cleanup["steps"], IsFixture) ||
         HasCaseCleanup(root, IsFixture));

    internal static bool UsesCaseDebugCleanup(JsonNode? plan) => plan is JsonObject root && Text(root["schema"]) == "netcoredbg.runtime_smoke.v2" &&
        HasCaseCleanup(root, static step => Text(step["kind"]) is TraceLogClearKind or DebugStopKind or RegistryEmptyKind);

    private static bool IsFixture(JsonObject step) => Text(step["kind"]) == BaselineRestoreKind;

    private static bool HasCaseCleanup(JsonObject root, Func<JsonObject, bool> matches) =>
        (root["cases"] is JsonArray cases && cases.OfType<JsonObject>().Any(item => HasCleanupStep(item["cleanup"], matches))) ||
        (root["generate"] is JsonObject generate && generate["template"] is JsonObject template && HasCleanupStep(template["cleanup"], matches));

    private static bool HasCleanupStep(JsonNode? node, Func<JsonObject, bool> matches) => node is JsonArray steps && steps.OfType<JsonObject>().Any(matches);

    internal static bool RequiresProjectRoot(JsonNode? plan) => UsesOwnedLaunch(plan) || UsesAppDiagnostics(plan) || UsesFixtureRestore(plan) ||
        LegacyRuntimeSmokeV1.UsesFreshness(plan) || LegacyRuntimeSmokeV1.UsesHygiene(plan) || LegacyRuntimeSmokeV1.UsesRestore(plan) ||
        BaselineSteps(plan, BaselineHygieneKind).Any(step => !string.IsNullOrEmpty(Text(step["file"])));

    private static IEnumerable<JsonObject> BaselineSteps(JsonNode? plan, string kind) => plan is JsonObject root &&
        Text(root["schema"]) == "netcoredbg.runtime_smoke.v2" && root["baseline"] is JsonObject baseline &&
        baseline["steps"] is JsonArray steps ? steps.OfType<JsonObject>().Where(step => Text(step["kind"]) == kind) : [];
    internal static bool UsesPlanCleanup(JsonNode? plan) => plan is JsonObject root &&
        root["cleanup"] is JsonObject cleanup && cleanup["steps"] is JsonArray { Count: > 0 };
    internal static bool UsesAppDiagnostics(JsonNode? plan) => Probes(plan).Any(probe => Text(probe["kind"]) == "app_diagnostics");

    internal static bool Patterns(JsonNode? node) => node is null ||
        (node is JsonArray { Count: <= 256 } items && items.All(item => Text(item) is string text && text.Length <= 4096));

    internal static Task<JsonObject> RunAsync(JsonNode? plan, CancellationToken cancellationToken) =>
        RunAsync(plan, cancellationToken, null);

    internal static async Task<JsonObject> RunAsync(JsonNode? plan, CancellationToken cancellationToken,
        Func<JsonObject, CancellationToken, Task<JsonObject>>? probeObserver, LegacyRuntimeSmokeEffect? effect = null)
    {
        if (LegacyRuntimeSmokeV1.IsPlan(plan))
            return await LegacyRuntimeSmokeV1.RunAsync(plan!.AsObject(), effect, cancellationToken).ConfigureAwait(false);
        bool usesFixtureRestore = UsesFixtureRestore(plan);
        if (cancellationToken.IsCancellationRequested && !usesFixtureRestore && !UsesCaseDebugCleanup(plan) &&
            !UsesPlanCleanup(plan) && !UsesTracepoint(plan)) cancellationToken.ThrowIfCancellationRequested();
        var started = Stopwatch.StartNew();
        JsonObject admission = Prepare(plan, out var executable, out var planCleanup, out var baseline, out var declaredDiagnostics);
        if (Text(admission["status"]) != "PASS")
        {
            admission["cleanup"] = Cleanup();
            return admission;
        }

        bool usesCaseCleanup = executable.Exists(static item => item.Cleanup is not null);
        using var fixtures = usesFixtureRestore ? new FixtureEffects(effect?.FixtureProjectRoot) : null;
        bool stopOnCaseCleanupFailure = LegacyRuntimeSmokeValidation.Truth(plan!["stop_on_first_failed_assertion"]);
        var metricsThresholds = plan!["metrics_thresholds"] as JsonObject;
        var metricBounds = ReadMetricBounds(metricsThresholds);
        long evidenceBudget = CaseEvidenceBudget(planCleanup, metricBounds);
        var captureMemory = effect?.ProcessMetric;
        var mediaRedactor = executable.Any(item => item.Transitions.Any(transition => transition.Media is not null))
            ? effect?.MediaRedactor ?? new LegacySmokeMediaRedactor() : null;
        string? mediaRunId = mediaRedactor is null ? null : effect?.MediaRunId ?? Guid.NewGuid().ToString("N");
        var receiptHistory = mediaRedactor is null ? null : new LegacySmokeReceiptHistory();
        var budgets = plan!["budgets"] as JsonObject;
        BigInteger? maxActions = budgets?["max_actions"] is { } actionsLimit
            ? BigInteger.Parse(actionsLimit.ToJsonString(), CultureInfo.InvariantCulture) : null;
        double? maxSeconds = budgets?["max_elapsed_seconds"] is { } elapsedLimit
            ? double.Parse(elapsedLimit.ToJsonString(), CultureInfo.InvariantCulture) : null;
        var result = CreateRunResult(admission["generated_case_count"]!.GetValue<int>(), metricsThresholds, NoGlobalInput(plan!["input_policy"]));
        if (declaredDiagnostics is not null) result["diagnostic_launch"] = declaredDiagnostics.DeepClone();
        var cases = result["cases"]!.AsArray();
        var refs = result["evidence_refs"]!.AsArray();
        var cleanup = result["cleanup"]!.AsObject();

        int actionCount = 0, nextCase = 0;
        string status = "PASS";
        string reason = "runtime smoke v2 scenario passed";

        bool observeOperator = LegacyRuntimeSmokeConfidence.Requested(plan!["run_confidence"]);
        Func<string, string, bool, CancellationToken, Task<JsonObject>>? inputWindow = null;
        Func<ValueTask>? inputRelease = null;
        if (observeOperator)
        {
            if (effect?.InputWindow is { } supplied && effect.InputRelease is { } release)
            {
                inputWindow = supplied;
                inputRelease = release;
            }
            else if (LegacyRuntimeSmokeInputObserver.TryOpen() is { } opened)
            {
                if (opened.Session is null)
                {
                    // Monitoring is unavailable, so no probe or action may run: the run is refused here
                    // and reports the real observation status instead of assuming a clean window.
                    var unavailable = LegacyRuntimeSmokeConfidence.FromWindow(new JsonObject
                    {
                        ["status"] = "BLOCKED",
                        ["basis"] = "monitor_unavailable",
                        ["reason"] = opened.Failure,
                    });
                    result["run_confidence"] = unavailable;
                    result["operator_isolated"] = false;
                    result["blocked"] = LegacyRuntimeSmokeConfidence.BlockedDetails(unavailable);
                    result["validation_errors"] = new JsonArray(opened.Failure ?? "input monitor unavailable");
                    status = "BLOCKED";
                    reason = Text(result["blocked"]!["reason"]) ?? "operator-free scenario confidence is unproven";
                    UpdateSummary();
                    return result;
                }
                inputWindow = opened.Session.Window;
                inputRelease = opened.Session.ReleaseAsync;
            }
        }

        using var execution = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        using var finished = new CancellationTokenSource();
        var deadline = maxSeconds is double seconds
            ? ExpireAsync(seconds, started, execution, finished.Token) : Task.CompletedTask;
        var executionToken = execution.Token;
        try
        {
            if (baseline is not null)
            {
                var baselineResult = new JsonObject
                {
                    ["status"] = "PASS",
                    ["steps"] = new JsonArray(),
                    ["cleanup"] = new JsonObject { ["status"] = "PASS", ["attempted"] = new JsonArray(), ["failures"] = new JsonArray() },
                };
                try
                {
                    await ExecuteBaselineAsync(baseline, baselineResult, effect, fixtures, CheckDeadline, executionToken).ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested && DeadlineExpired())
                {
                    (status, reason) = ("IMPASSE", TimeoutReason(effect));
                    baselineResult["status"] = status;
                    baselineResult["reason"] = reason;
                }
                finally
                {
                    var baselineCleanup = baselineResult["cleanup"]!.AsObject();
                    if (cancellationToken.IsCancellationRequested || status == "IMPASSE")
                        foreach (var attempt in baselineCleanup["attempted"]!.AsArray())
                            cleanup["attempted"]!.AsArray().Add(attempt?.DeepClone());
                    if (Text(baselineCleanup["status"]) == "FAIL")
                    {
                        cleanup["status"] = "FAIL";
                        cleanup["failures"]!.AsArray().Add(new JsonObject
                        {
                            ["kind"] = "baseline.cleanup", ["reason"] = "baseline cleanup failed",
                            ["failures"] = baselineCleanup["failures"]?.DeepClone(),
                        });
                    }
                }
                result["baseline"] = baselineResult;
                if (effect?.DiagnosticLaunch is { } diagnosticLaunch)
                    result["diagnostic_launch"] = diagnosticLaunch.Contract.DeepClone();
                cancellationToken.ThrowIfCancellationRequested();
                if (baselineResult["blocked"] is { } blocked)
                {
                    (status, reason) = ("INVALID_SETUP", "baseline setup failed");
                    result["blocked"] = blocked.DeepClone();
                }
                if (!FitsEvidence())
                {
                    result["baseline"] = null;
                    result.Remove("blocked");
                    result["baseline_evidence_omitted"] = true;
                    if (status == "PASS") (status, reason) = ("BLOCKED", "Baseline completed, but its evidence exceeds the native response budget.");
                }
            }

            while (nextCase < executable.Count && status == "PASS")
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (maxActions is BigInteger limit && actionCount >= limit)
                {
                    (status, reason) = ("IMPASSE", "action budget exhausted");
                    break;
                }
                if (DeadlineExpired())
                {
                    (status, reason) = ("IMPASSE", TimeoutReason(effect));
                    break;
                }

                var item = executable[nextCase++];
                var caseResult = CreateCaseResult(item);
                cases.Add(caseResult);
                var caseCleanup = caseResult["cleanup"]!.AsObject();
                var returned = caseResult["transitions"]!.AsArray();
                LinuxFileObservationSession? fileObservation = null;
                var tracepoints = effect?.Tracepoints;
                LegacyRuntimeSmokeTracepointCleanup traceCleanup = default;
                LegacyJsonPathException? evaluationFailure = null;
                string? workerReason = null;
                bool unknownCaseEffect = false;
                bool unconfirmedEvaluation = false;
                bool evidenceOmitted = false;
                JsonObject? confidenceBlocked = null;
                try
                {
                    foreach (var transition in item.Transitions)
                    {
                        cancellationToken.ThrowIfCancellationRequested();
                        if (maxActions is BigInteger actionLimit && actionCount >= actionLimit)
                        {
                            (status, reason) = ("IMPASSE", "action budget exhausted");
                            break;
                        }
                        if (DeadlineExpired())
                        {
                            (status, reason) = ("IMPASSE", TimeoutReason(effect));
                            break;
                        }
                        var actions = new JsonArray();
                        var before = new JsonArray();
                        var after = new JsonArray();
                        var metricClock = new Stopwatch();
                        MemoryDelta memory = default;
                        bool beforeComplete = false;
                        SettleOutcome? settleOutcome = null;
                        bool timedOut = false;
                        bool unknownEffect = false;
                        string? unknownReason = null;
                        Dictionary<(string Probe, string? Pack, string? Source), (int Pid, ulong Birth, double WorkingSetMb, double? PrivateMb, long Timestamp)>? metricBaselines = null;
                        async Task<JsonObject> ObserveMetricAsync(JsonObject probe, bool afterPhase, string? pack, string? source)
                        {
                            var observed = new JsonObject
                            {
                                ["name"] = Text(probe["name"]) is { Length: > 0 } name ? name : "process.metric",
                                ["kind"] = "process.metric",
                                ["status"] = "BLOCKED",
                                ["value"] = null,
                            };
                            var key = (ProbeKey(probe), pack, source);
                            (int Pid, ulong Birth, double WorkingSetMb, double? PrivateMb, long Timestamp) baseline = default;
                            if (afterPhase && (metricBaselines is null || !metricBaselines.TryGetValue(key, out baseline)))
                            {
                                observed["reason"] = "process.metric baseline is missing";
                                return observed;
                            }
                            _ = TryMetricPid(probe, out int? pid);
                            if (effect?.ProcessMetric is not { } capture || await capture(pid, executionToken).ConfigureAwait(false) is not { } sample)
                            {
                                observed["reason"] = "owned target process metrics are unavailable";
                                return observed;
                            }
                            if (afterPhase && (sample.Pid != baseline.Pid || sample.Birth != baseline.Birth))
                            {
                                observed["reason"] = "process.metric target changed since the baseline";
                                return observed;
                            }
                            double workingSet = Math.Round(sample.WorkingSetBytes / 1048576d, 3);
                            double? privateBytes = sample.PrivateBytes is ulong bytes ? Math.Round(bytes / 1048576d, 3) : null;
                            observed["status"] = "PASS";
                            observed["pid"] = sample.Pid;
                            if (afterPhase)
                            {
                                observed["value"] = new JsonObject
                                {
                                    ["action_latency_ms"] = (long)Stopwatch.GetElapsedTime(baseline.Timestamp).TotalMilliseconds,
                                    ["working_set_delta_mb"] = Math.Round(workingSet - baseline.WorkingSetMb, 3),
                                    ["private_bytes_delta_mb"] = privateBytes is double current && baseline.PrivateMb is double original
                                        ? Math.Round(current - original, 3) : null,
                                };
                            }
                            else
                            {
                                (metricBaselines ??= new())[key] = (sample.Pid, sample.Birth, workingSet, privateBytes, Stopwatch.GetTimestamp());
                                observed["value"] = new JsonObject { ["working_set_mb"] = workingSet, ["private_bytes_mb"] = privateBytes };
                            }
                            return observed;
                        }
                        bool FileObservationRetained() => fileObservation?.CleanupFailure is not null ||
                            LinuxFileObservationOwnership.Shared.UnresolvedReason is not null;

                        bool selectedMedia = effect?.MediaRedactor is not null;
                        JsonObject DiagnosticRow(JsonObject probe, bool afterPhase, int probeIndex, string? status) => selectedMedia
                            ? new JsonObject
                            {
                                ["case_index"] = nextCase - 1, ["transition_index"] = returned.Count, ["probe_index"] = probeIndex,
                                ["phase"] = afterPhase ? "after" : "before", ["status"] = status,
                            }
                            : new JsonObject
                            {
                                ["case_id"] = caseResult["id"]?.DeepClone(), ["transition_index"] = returned.Count,
                                ["phase"] = afterPhase ? "after" : "before", ["probe"] = Text(probe["name"]) ?? "app_diagnostics",
                                ["status"] = status,
                            };

                        var mediaAction = transition.Data["action"] as JsonObject;
                        var media = transition.Media is { } policy
                            ? new LegacySmokeMediaTransition(policy, mediaRedactor!, receiptHistory!, tracepoints?.MarkBeforeDispatch) : null;
                        if (effect is not null) effect.Media = media;
                        async ValueTask<LegacySmokeMediaOrigin?> ObserveOriginAsync()
                        {
                            if (mediaAction is null || effect?.CursorOrigin is not { } debugger || captureMemory is null ||
                                await captureMemory(null, executionToken).ConfigureAwait(false) is not { } target || debugger != effect.CursorOrigin)
                                return null;
                            return new(debugger.Generation, debugger.SessionId, target.Pid, target.Birth, mediaRunId!,
                                Text(item.Data["id"]) ?? "case", Text(transition.Data["id"]) ?? $"transition-{returned.Count}",
                                returned.Count, Text(mediaAction["id"]) ?? "action", Text(mediaAction["kind"])!);
                        }

                        Dictionary<JsonObject, JsonObject>? declaredRequests = null;
                        JsonObject DiagnosticRequest(JsonObject probe, bool prepare = false)
                        {
                            if (declaredDiagnostics is null || effect?.DiagnosticLaunch is not null) return probe;
                            if (declaredRequests?.TryGetValue(probe, out var request) == true) return request;
                            var bound = LegacySmokeAppDiagnostics.BindDeclaredLaunch(probe, declaredDiagnostics);
                            if (prepare && !ReferenceEquals(bound, probe))
                                (declaredRequests ??= new(ReferenceEqualityComparer.Instance)).Add(probe, bound);
                            return bound;
                        }

                        var viewports = new Dictionary<(string Path, string? Source), LegacySmokeUiProbe.Viewport>();
                        async Task<JsonObject> ObserveLeafAsync(JsonObject probe, bool afterPhase, int probeIndex, string? pack = null, string? source = null)
                        {
                            CheckDeadline();
                            string kind = Text(probe["kind"])!;
                            var request = kind == "app_diagnostics" ? DiagnosticRequest(probe) : probe;
                            bool mediaSource = media is not null && LegacySmokeMediaTransition.Label(probe) is not null;
                            if (media is not null) media.AfterPhase = afterPhase;
                            var sourceOrigin = mediaSource && afterPhase ? await ObserveOriginAsync().ConfigureAwait(false) : null;
                            JsonObject observation;
                            if (kind == "file.json")
                            {
                                if (LinuxFileObservationWire.Supported) fileObservation ??= new LinuxFileObservationSession();
                                observation = await ObserveAsync(probe, afterPhase, fileObservation, executionToken).ConfigureAwait(false);
                            }
                            else if (kind == "debug.tracepoint" && tracepoints is not null)
                                observation = await tracepoints.Observe(probe, item.GuardedTracepoints?.Contains(probe) == true,
                                    afterPhase, executionToken, mediaSource ? media : null).ConfigureAwait(false);
                            else if (kind == "process.metric")
                                observation = await ObserveMetricAsync(probe, afterPhase, pack, source).ConfigureAwait(false);
                            else if (LegacySmokeUiProbe.Supports(kind))
                                observation = await LegacySmokeUiProbe.ObserveAsync(probe, effect?.Ui, afterPhase, viewports,
                                    (pack ?? ProbeKey(probe), source), executionToken).ConfigureAwait(false);
                            else if (probeObserver is null || kind == "debug.tracepoint")
                                observation = MissingObserver(probe, kind);
                            else
                            {
                                if (kind == "app_diagnostics" && effect is not null)
                                {
                                    if (!mediaSource && LegacySmokeAppDiagnostics.UsesScopedWorker(request))
                                        effect.DiagnosticFileObservation = fileObservation ??= new LinuxFileObservationSession();
                                    if (effect.DiagnosticProgress is { } publish) effect.DiagnosticAcquisitionProgress = (field, metadata) =>
                                    {
                                        var row = DiagnosticRow(probe, afterPhase, probeIndex, "RUNNING");
                                        if (selectedMedia) row["progress"] = new JsonObject { ["field"] = field };
                                        else
                                        {
                                            row["reason"] = Text(metadata["reason"]) ?? $"waiting for app_diagnostics.{field}";
                                            row["progress"] = new JsonObject { ["field"] = field, ["metadata"] = metadata };
                                            string appName = Text(probe["app"]?["name"]) ?? "app";
                                            row["evidence_ref"] = $"diagnostic:app_diagnostics:{appName}";
                                        }
                                        publish(row);
                                    };
                                    try { observation = await probeObserver(request, executionToken).ConfigureAwait(false); }
                                    finally
                                    {
                                        effect.DiagnosticAcquisitionProgress = null;
                                        effect.DiagnosticFileObservation = null;
                                    }
                                }
                                else observation = await probeObserver(request, executionToken).ConfigureAwait(false);
                            }
                            if (kind == "output.field") ApplyOutputFieldExpectation(probe, observation, afterPhase);
                            if (kind == "debug.evaluate" && observation["outcome_unknown"]?.GetValue<bool>() != true)
                            {
                                effect?.MarkEvaluationResolved();
                                if (!mediaSource && Text(observation["status"]) == "PASS" && probe.TryGetPropertyValue("expected", out var expected))
                                {
                                    observation["expected"] = expected?.DeepClone();
                                    if (afterPhase && !JsonNode.DeepEquals(observation["value"], expected))
                                    {
                                        observation["status"] = "FAIL";
                                        observation["reason"] = "expected value did not match";
                                    }
                                }
                            }
                            if (kind == "app_diagnostics" && effect?.DiagnosticProgress is { } complete)
                            {
                                var row = DiagnosticRow(probe, afterPhase, probeIndex, Text(observation["status"]));
                                if (!selectedMedia)
                                    foreach (var key in new[] { "reason", "value", "evidence_ref" })
                                        if (observation.ContainsKey(key)) row[key] = Compact(observation[key]);
                                complete(row);
                            }
                            if (mediaSource)
                            {
                                var current = sourceOrigin is null ? null : await ObserveOriginAsync().ConfigureAwait(false);
                                media!.AddProbe(request, observation, current == sourceOrigin ? current : null, afterPhase);
                            }
                            return observation;
                        }

                        async Task<bool> ObservePhaseAsync(List<JsonObject> probes, JsonArray results, bool afterPhase)
                        {
                            int probeIndex = 0;
                            foreach (var probe in probes)
                            {
                                string path = ProbeKey(probe);
                                JsonObject observation;
                                if (Text(probe["kind"]) == "oracle_pack")
                                {
                                    CheckDeadline();
                                    observation = await ObserveOraclePackAsync(probe,
                                        (source, leaf) => ObserveLeafAsync(leaf, afterPhase, probeIndex++, path, source), FileObservationRetained).ConfigureAwait(false);
                                }
                                else observation = await ObserveLeafAsync(probe, afterPhase, probeIndex++).ConfigureAwait(false);
                                observation["path"] = path;
                                results.Add(observation);
                                unknownEffect = observation["outcome_unknown"]?.GetValue<bool>() == true;
                                if (unknownEffect) unknownReason = Text(observation["reason"]);
                                cancellationToken.ThrowIfCancellationRequested();
                                if (unknownEffect || FileObservationRetained()) return false;
                                CheckDeadline();
                            }
                            return true;
                        }
                        JsonObject? transitionConfidence = null;
                        bool mediaComplete = false;
                        try
                        {
                            CheckDeadline();
                            if (inputWindow is not null)
                            {
                                var window = await inputWindow(Text(item.Data["id"]) ?? "", Text(transition.Data["id"]) ?? "", false, executionToken).ConfigureAwait(false);
                                CheckDeadline();
                                transitionConfidence = LegacyRuntimeSmokeConfidence.FromWindow(window);
                                if (transitionConfidence["product_verdict_allowed"]?.GetValue<bool>() != true)
                                {
                                    confidenceBlocked = LegacyRuntimeSmokeConfidence.BlockedDetails(transitionConfidence);
                                    beforeComplete = false;
                                }
                            }
                            if (confidenceBlocked is null)
                            {
                                if (media is not null) media.Origin = await ObserveOriginAsync().ConfigureAwait(false);
                                beforeComplete = await ObservePhaseAsync(transition.Before, before, afterPhase: false).ConfigureAwait(false);
                            }
                            if (beforeComplete && confidenceBlocked is null)
                            {
                                var originalMemory = captureMemory is null ? null : await captureMemory(null, executionToken).ConfigureAwait(false);
                                CheckDeadline();
                                metricClock.Start();
                                if (transition.Action is { } action)
                                {
                                    if (media is not null && effect is not null)
                                    {
                                        media.CapturePublications = token =>
                                        {
                                            foreach (var probe in LeafProbes(transition.After))
                                            {
                                                if (Text(probe["kind"]) != "app_diagnostics") continue;
                                                var request = DiagnosticRequest(probe, prepare: true);
                                                media.RememberDiagnostic(request, LegacySmokeAppDiagnostics.PrepareMediaBoundary(request,
                                                    effect.DiagnosticProjectRoot, effect.DiagnosticLaunch, token));
                                            }
                                        };
                                    }
                                    var sourceOrigin = media is null ? null : await ObserveOriginAsync().ConfigureAwait(false);
                                    var completed = await ExecuteActionAsync(action, effect?.Ui, executionToken,
                                        mediaAction is null || media is null ? null : LegacySmokeMediaReceipt.Read(mediaAction), media).ConfigureAwait(false);
                                    if (media is not null && mediaAction is not null)
                                    {
                                        var current = sourceOrigin is null ? null : await ObserveOriginAsync().ConfigureAwait(false);
                                        media.AddAction(mediaAction, completed, current == sourceOrigin ? current : null);
                                    }
                                    if (mediaAction is not null)
                                    {
                                        completed["kind"] = mediaAction["kind"]?.DeepClone();
                                        if (mediaAction["id"] is { } id) completed["id"] = id.DeepClone();
                                    }
                                    actions.Add(completed);
                                    unknownEffect = completed["outcome_unknown"]?.GetValue<bool>() == true;
                                    if (unknownEffect) unknownReason = Text(completed["reason"]);
                                    else CheckDeadline();
                                }
                                if (!unknownEffect && (actions.Count == 0 || Text(actions[0]?["status"]) == "PASS"))
                                {
                                    settleOutcome = await ExecuteSettleAsync(transition.Settle, tracepoints, executionToken).ConfigureAwait(false);
                                    CheckDeadline();
                                }
                                metricClock.Stop();
                                if (!unknownEffect && originalMemory is { } first)
                                {
                                    var end = await captureMemory!(null, executionToken).ConfigureAwait(false);
                                    CheckDeadline();
                                    if (end is { } last)
                                    {
                                        memory = first.Pid == last.Pid && first.Birth == last.Birth
                                            ? new(MemoryDifference(first.WorkingSetBytes, last.WorkingSetBytes),
                                                first.PrivateBytes is ulong initial && last.PrivateBytes is ulong final
                                                    ? MemoryDifference(initial, final) : null, null)
                                            : new(null, null, "target process changed during the transition");
                                    }
                                }
                                if (settleOutcome is { Completed: true }) await ObservePhaseAsync(transition.After, after, afterPhase: true).ConfigureAwait(false);
                                if (!unknownEffect && inputWindow is not null && confidenceBlocked is null)
                                {
                                    var window = await inputWindow(Text(item.Data["id"]) ?? "", Text(transition.Data["id"]) ?? "", true, executionToken).ConfigureAwait(false);
                                    CheckDeadline();
                                    transitionConfidence = LegacyRuntimeSmokeConfidence.FromWindow(window);
                                    if (transitionConfidence["product_verdict_allowed"]?.GetValue<bool>() != true)
                                        confidenceBlocked = LegacyRuntimeSmokeConfidence.BlockedDetails(transitionConfidence);
                                }
                                if (media?.Origin is { } origin && !unknownEffect && settleOutcome is { Completed: true } && confidenceBlocked is null)
                                    mediaComplete = origin == await ObserveOriginAsync().ConfigureAwait(false);
                            }
                        }
                        catch (LegacyJsonPathException ex) when (ex.Kind == LegacyJsonPathErrorKind.Evaluation)
                        {
                            evaluationFailure = ex;
                        }
                        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested && DeadlineExpired())
                        {
                            timedOut = true;
                            if (inputWindow is not null)
                                transitionConfidence = LegacyRuntimeSmokeConfidence.FromWindow(new JsonObject
                                {
                                    ["status"] = "BLOCKED",
                                    ["basis"] = "monitor_blocked",
                                    ["reason"] = TimeoutReason(effect),
                                });
                            if (!beforeComplete) before.Clear();
                            after.Clear();
                        }
                        finally
                        {
                            metricClock.Stop();
                            if (effect is not null) effect.Media = null;
                        }

                        cancellationToken.ThrowIfCancellationRequested();
                        workerReason = fileObservation?.CleanupFailure ?? LinuxFileObservationOwnership.Shared.UnresolvedReason;
                        if (evaluationFailure is not null) break;
                        unknownCaseEffect = unknownEffect;
                        unconfirmedEvaluation = effect?.EvaluationUnresolved == true && (timedOut || unknownEffect);
                        actionCount += actions.Count;
                        long latency = (long)Math.Round(metricClock.Elapsed.TotalMilliseconds);
                        var fileBudget = new FileEvidenceBudget(before, after, includeDiff: !timedOut && settleOutcome is not { Completed: false });
                        int priorRefs = refs.Count;
                        if (confidenceBlocked is not null && !unconfirmedEvaluation)
                        {
                            var refused = ProjectTransition(item, transition, actions, new JsonArray(), new JsonArray(), refs,
                                latency, settleOutcome, null, unknownEffect, workerReason);
                            refused["status"] = "BLOCKED";
                            refused["reason"] = Text(confidenceBlocked["reason"]) ?? "operator-free scenario confidence is unproven";
                            refused["blocked"] = confidenceBlocked.DeepClone();
                            refused["run_confidence"] = transitionConfidence?.DeepClone();
                            (status, reason) = ("BLOCKED", Text(refused["reason"])!);
                            SetCaseStatus(caseResult, status, reason);
                            caseResult["blocked"] = confidenceBlocked.DeepClone();
                            if (transitionConfidence is not null) caseResult["run_confidence"] = transitionConfidence.DeepClone();
                            TryAppendTransition(caseResult, refused, latency, FitsEvidence);
                            break;
                        }
                        var correlation = media?.Compare(mediaComplete);
                        while (true)
                        {
                            var projected = ProjectTransition(item, transition, actions, before, after, refs,
                                latency, settleOutcome, timedOut ? TimeoutReason(effect) : null, unknownEffect, workerReason, memory);
                            if (correlation is not null)
                            {
                                projected["correlation"] = correlation.DeepClone();
                                if (Text(projected["status"]) == "PASS" && Text(correlation["status"]) != "PASS")
                                {
                                    projected["status"] = "BLOCKED";
                                    projected["reason"] = correlation["reason"]?.DeepClone();
                                }
                            }
                            if (transitionConfidence is not null) projected["run_confidence"] = transitionConfidence.DeepClone();
                            (status, reason) = (Text(projected["status"])!, Text(projected["reason"])!);
                            SetCaseStatus(caseResult, status, reason);
                            var blocked = projected["blocked"];
                            if (blocked is not null)
                            {
                                caseResult["blocked"] = blocked.DeepClone();
                                result["blocked"] = blocked.DeepClone();
                            }
                            var correlations = result["correlations"] as JsonArray;
                            if (correlation is not null)
                            {
                                if (correlations is null) result["correlations"] = correlations = new JsonArray();
                                var summary = correlation.DeepClone().AsObject();
                                summary["case_id"] = caseResult["id"]?.DeepClone();
                                summary["transition_id"] = projected["id"]?.DeepClone();
                                summary["transition_index"] = returned.Count;
                                correlations.Add(summary);
                            }
                            if (TryAppendTransition(caseResult, projected, latency, FitsEvidence)) break;
                            if (correlation is not null) correlations!.RemoveAt(correlations.Count - 1);
                            if (blocked is not null)
                            {
                                caseResult.Remove("blocked");
                                result.Remove("blocked");
                            }
                            while (refs.Count > priorRefs) refs.RemoveAt(refs.Count - 1);
                            if (fileBudget.HasValues)
                            {
                                var phases = before.Parent!.AsObject();
                                phases.Remove("before");
                                phases.Remove("after");
                                fileBudget.BlockLargest();
                                continue;
                            }
                            evidenceOmitted = true;
                            result["case_evidence_omitted"] = true;
                            if (unknownEffect) reason = unknownReason ?? "The smoke effect is unknown. Do not retry automatically.";
                            else if (!timedOut && workerReason is null)
                                (status, reason) = ("BLOCKED", "The complete case evidence exceeds the native response budget.");
                            break;
                        }
                        if (status != "PASS" || evidenceOmitted) break;
                    }
                }
                finally
                {
                    try
                    {
                        if (fileObservation is not null) await fileObservation.DisposeAsync().ConfigureAwait(false);
                    }
                    finally
                    {
                        try { await ApplyCaseCleanupAsync(item, caseCleanup).ConfigureAwait(false); }
                        finally
                        {
                            if (tracepoints is not null)
                            {
                                traceCleanup = await tracepoints.Cleanup().ConfigureAwait(false);
                                effect!.RecordTracepointCleanup(traceCleanup);
                            }
                        }
                    }
                }

                cancellationToken.ThrowIfCancellationRequested();
                workerReason ??= fileObservation?.CleanupFailure ?? LinuxFileObservationOwnership.Shared.UnresolvedReason;
                if (unconfirmedEvaluation)
                {
                    MarkUnconfirmed(cleanup);
                    MarkUnconfirmed(caseCleanup);
                }
                if (workerReason is not null)
                {
                    MarkWorkerCleanupUnconfirmed(cleanup, workerReason);
                    MarkWorkerCleanupUnconfirmed(caseCleanup, workerReason);
                }
                ApplyTracepointCleanup(cleanup, traceCleanup);
                ApplyTracepointCleanup(caseCleanup, traceCleanup);
                if (evaluationFailure is not null)
                {
                    if (returned.Count == 0) cases.RemoveAt(cases.Count - 1);
                    result["exception"] = new JsonObject
                    {
                        ["type"] = evaluationFailure.ErrorType,
                        ["message"] = evaluationFailure.Message
                    };
                    (status, reason) = ("FAIL", "runtime smoke runner raised exception");
                    SetCaseStatus(caseResult, status, reason);
                    break;
                }
                bool failedThreshold = false;
                var caseMetrics = caseResult["metrics"]!.AsObject();
                MergeCaseMemory(caseMetrics, returned);
                if (!evidenceOmitted && metricBounds.Count != 0)
                {
                    var violations = caseResult["failed_assertions"]!.AsArray();
                    foreach (var bound in metricBounds)
                    {
                        var measured = caseMetrics[bound.Metric];
                        if (MetricNumber(measured) is double actual && (bound.IsMaximum ? actual > bound.Limit : actual < bound.Limit))
                            violations.Add(bound.Failure(measured!));
                    }
                    if (status == "PASS" && violations.Count > 0)
                    {
                        (status, reason) = ("FAIL", "metric threshold exceeded");
                        failedThreshold = true;
                    }
                }
                if (!failedThreshold && !unknownCaseEffect && (workerReason ?? traceCleanup.Failure) is { } cleanupError)
                {
                    (status, reason) = ("FAIL", cleanupError);
                    if (returned.Count > 0 && item.Transitions.Count == 1)
                    {
                        returned[0]!["status"] = status;
                        returned[0]!["reason"] = reason;
                    }
                }
                if (status == "PASS" && fixtures?.HasUnconfirmedWrite == true)
                    (status, reason) = ("FAIL", "fixture write is unconfirmed; do not retry automatically");
                SetCaseStatus(caseResult, status, reason);
                if (inputWindow is not null && caseResult["run_confidence"] is null)
                    caseResult["run_confidence"] = LegacyRuntimeSmokeConfidence.Aggregate(returned
                        .OfType<JsonObject>().Select(row => (JsonObject?)row["run_confidence"]));
                if (evidenceOmitted && returned.Count == 0) cases.RemoveAt(cases.Count - 1);
                if (status == "PASS" && stopOnCaseCleanupFailure && Text(caseCleanup["status"]) == "FAIL")
                    (status, reason) = ("FAIL", "case cleanup failed");
                if (status == "PASS") reason = "runtime smoke v2 scenario passed";
                if (status != "PASS" || evidenceOmitted) break;
            }
        }
        finally
        {
            finished.Cancel();
            await deadline.ConfigureAwait(false);
            if (inputRelease is not null)
            {
                try { await inputRelease().ConfigureAwait(false); }
                catch (TimeoutException exception)
                {
                    cleanup["status"] = "FAIL";
                    cleanup["failures"]!.AsArray().Add(new JsonObject
                    {
                        ["kind"] = "runtime.input_monitor", ["reason"] = exception.Message,
                    });
                    if (effect is not null) effect.PlanCleanupEvidence = cleanup;
                }
            }
            if (cancellationToken.IsCancellationRequested && usesCaseCleanup)
                while (nextCase < executable.Count)
                    await ApplyCaseCleanupAsync(executable[nextCase++], null).ConfigureAwait(false);
            if (planCleanup is not null)
            {
                var observedCleanup = await ExecuteCleanupAsync(planCleanup, effect, fixtures).ConfigureAwait(false);
                MergePlanCleanup(cleanup, observedCleanup);
            }
            if (effect is { BaselineCleanupUnconfirmed: true })
            {
                cleanup["status"] = "FAIL";
                cleanup["failures"]!.AsArray().Add("Debug session startup cleanup is unconfirmed.");
            }
            if (fixtures?.HasUnconfirmedWrite == true)
            {
                cleanup["status"] = "FAIL";
                cleanup["failures"]!.AsArray().Add(new JsonObject
                {
                    ["kind"] = BaselineRestoreKind, ["reason"] = "Fixture write is unconfirmed; do not retry automatically.",
                });
            }
            if (effect is not null && (usesCaseCleanup || usesFixtureRestore || planCleanup is not null || effect.BaselineCleanupUnconfirmed))
                effect.PlanCleanupEvidence = cleanup;
        }
        cancellationToken.ThrowIfCancellationRequested();
        if (Text(cleanup["status"]) == "FAIL" && status is not ("FAIL" or "IMPASSE" or "INVALID_SETUP"))
            (status, reason) = ("FAIL", "teardown failed");
        if (observeOperator && inputWindow is not null)
        {
            var aggregate = LegacyRuntimeSmokeConfidence.Aggregate(result["cases"]!.AsArray()
                .OfType<JsonObject>().Select(row => (JsonObject?)row["run_confidence"]))!;
            result["run_confidence"] = aggregate;
            if (aggregate["product_verdict_allowed"]?.GetValue<bool>() != true)
            {
                result["operator_isolated"] = false;
                result["blocked"] = LegacyRuntimeSmokeConfidence.BlockedDetails(aggregate);
                if (status == "PASS")
                    (status, reason) = ("BLOCKED", Text(result["blocked"]!["reason"])!);
            }
        }
        UpdateSummary();
        if (BoundedBytes(result, evidenceBudget) is null)
        {
            result["cleanup"] = Compact(cleanup, textLimit: 64, listLimit: 1);
            foreach (var caseRow in result["cases"]!.AsArray().OfType<JsonObject>())
                if (caseRow["cleanup"] is JsonObject caseEvidence)
                    caseRow["cleanup"] = Compact(caseEvidence, textLimit: 64, listLimit: 1);
            result["cleanup_evidence_omitted"] = true;
            UpdateSummary();
        }
        return mediaRedactor is null ? result : mediaRedactor.RedactRun(result);

        async Task ApplyCaseCleanupAsync(SmokeCase item, JsonObject? caseCleanup)
        {
            if (item.Cleanup is not { } declared) return;
            var observed = await ExecuteCleanupAsync(declared, effect, fixtures).ConfigureAwait(false);
            MergeCaseCleanup(Text(item.Data["id"]) ?? "", caseCleanup, cleanup, observed);
        }

        bool DeadlineExpired() => maxSeconds is double limit &&
            (executionToken.IsCancellationRequested || started.Elapsed.TotalSeconds >= limit);

        void CheckDeadline()
        {
            executionToken.ThrowIfCancellationRequested();
            if (DeadlineExpired()) throw new OperationCanceledException(executionToken);
        }

        bool FitsEvidence()
        {
            UpdateSummary();
            bool Fits() => BoundedBytes(mediaRedactor is null ? result : mediaRedactor.RedactRun(result), evidenceBudget) is not null;

            // Validation already returns the native help. Drop its duplicate before rejecting an observation.
            return Fits() || (result.Remove("native_execution_subset") && Fits());
        }

        void UpdateSummary() => UpdateRunSummary(result, status, reason, actionCount, started.ElapsedMilliseconds);
    }

    internal static JsonObject CreateStoppedResult(JsonNode? plan)
    {
        var v2 = plan is JsonObject root && Text(root["schema"]) == "netcoredbg.runtime_smoke.v2";
        // Each admitted matrix row yields one case. A stop can precede execution, so don't render the plan again.
        int generated = v2 && plan!["generate"] is JsonObject generate && generate["matrix"] is JsonArray matrix ? matrix.Count : 0;
        var result = CreateRunResult(v2 ? generated : null, thresholds: null, noGlobalInput: v2 && NoGlobalInput(plan!["input_policy"]));
        result["stopped"] = true;
        return result;
    }

    private static JsonObject CreateRunResult(int? generatedCaseCount, JsonObject? thresholds, bool noGlobalInput)
    {
        var cleanup = Cleanup();
        cleanup["failed_case_cleanups"] = new JsonArray();
        var result = new JsonObject
        {
            ["completed_steps"] = new JsonArray(),
            ["failed_assertions"] = new JsonArray(),
            ["cleanup"] = cleanup,
            ["evidence_refs"] = new JsonArray(),
            ["cases"] = new JsonArray(),
        };
        if (generatedCaseCount is null) return result;
        result["generated_case_count"] = generatedCaseCount.Value;
        result["baseline"] = null;
        result["metrics_thresholds"] = thresholds?.DeepClone();
        if (noGlobalInput) RecordNoGlobalInput(result);
        LegacyRuntimeSmokeValidation.AddSchemaHelp(result, includeV2: true);
        LegacyRuntimeSmokeV2.AddAcceptedKinds(result);
        result["native_execution_subset"] = ExecutionSubset;
        return result;
    }

    private static long CaseEvidenceBudget(PreparedCleanup? cleanup, IReadOnlyList<MetricBound> bounds)
    {
        long budget = MaxEvidenceBytes - 1024L * (1 + (cleanup?.Count ?? 0));
        foreach (var bound in bounds)
            budget -= (BoundedBytes(bound.Failure(JsonValue.Create(double.MinValue)!), MaxEvidenceBytes) ?? MaxEvidenceBytes) + 1;
        return budget;
    }

    internal static void UpdateRunSummary(JsonObject result, string status, string reason, int actionCount, long elapsed)
    {
        result["status"] = status;
        result["reason"] = reason;
        result["elapsed_ms"] = elapsed;
        result["action_count"] = actionCount;
        var compact = new JsonObject
        {
            ["status"] = status,
            ["reason"] = reason,
            ["elapsed_ms"] = elapsed,
            ["action_count"] = actionCount,
            ["case_count"] = result["cases"]!.AsArray().Count,
            ["cleanup"] = Compact(result["cleanup"]!),
            ["evidence_refs"] = Compact(result["evidence_refs"]!),
        };
        if (result["generated_case_count"] is { } generated) compact["generated_case_count"] = generated.DeepClone();
        if (result["exception"] is { } error) compact["exception"] = Compact(error);
        if (result["correlations"] is { } correlations) compact["correlations"] = Compact(correlations);
        if (result["case_evidence_omitted"] is { } omitted) compact["case_evidence_omitted"] = omitted.DeepClone();
        if (result["baseline_evidence_omitted"] is { } baselineOmitted) compact["baseline_evidence_omitted"] = baselineOmitted.DeepClone();
        if (result["input_policy"] is not null) RecordNoGlobalInput(compact);
        if (result["run_confidence"] is JsonObject confidence) compact["run_confidence"] = Compact(confidence);
        if (result["operator_isolated"] is not null) compact["operator_isolated"] = result["operator_isolated"]?.DeepClone();
        result["compact"] = compact;
    }

    private static void RecordNoGlobalInput(JsonObject result)
    {
        result["input_policy"] = new JsonObject { ["no_global_input"] = true };
        result["operator_isolated"] = true;
    }

    private static async ValueTask<JsonObject> ExecuteActionAsync(LegacySmokeAction action, LegacySmokeUiBinding? ui, CancellationToken token,
        LegacySmokeMediaReceipt? receipt = null, LegacySmokeMediaTransition? media = null)
    {
        if (action is LegacySmokeUiAction native) return await native.ExecuteAsync(ui, token, receipt, media).ConfigureAwait(false);
        if (action is LegacySmokeUnavailableAction unavailable) return new JsonObject
        {
            ["status"] = "BLOCKED", ["route"] = unavailable.Kind, ["reason"] = unavailable.Reason, ["delivery"] = "Refused", ["duration_ms"] = 0,
        };
        if (action is not LegacySmokeInvalidWait && media is not null) await media.MarkBeforeDispatchAsync(token).ConfigureAwait(false);
        JsonObject result;
        if (action is LegacySmokeInvalidWait invalid)
            result = new JsonObject
            {
                ["status"] = "BLOCKED", ["route"] = "wait", ["reason"] = "invalid wait duration", ["duration_ms"] = 0,
                ["requested"] = new JsonObject { ["idle_ms"] = invalid.Requested?.DeepClone() },
                ["accepted"] = new JsonObject { ["idle_ms"] = "non-negative integer milliseconds" },
                ["next_step"] = "Provide wait idle_ms as a non-negative integer.",
            };
        else if (action is LegacySmokeWait wait)
        {
            var started = Stopwatch.GetTimestamp();
            for (var remaining = wait.Milliseconds; remaining.Sign > 0;)
            {
                int chunk = (int)BigInteger.Min(remaining, int.MaxValue);
                await Task.Delay(chunk, token).ConfigureAwait(false);
                remaining -= chunk;
            }
            var elapsed = Stopwatch.GetElapsedTime(started).Ticks / TimeSpan.TicksPerMillisecond;
            result = new JsonObject { ["status"] = "PASS", ["route"] = "wait",
                ["idle_ms"] = JsonNode.Parse(wait.Milliseconds.ToString(CultureInfo.InvariantCulture)), ["duration_ms"] = elapsed };
        }
        else result = new JsonObject { ["status"] = "PASS", ["route"] = "noop", ["duration_ms"] = 0 };
        if (action.NoGlobalInput)
        {
            RecordNoGlobalInput(result);
            result["input_classification"] = "BACKGROUND_SAFE";
            result["physical_fallback_attempted"] = false;
        }
        return result;
    }

    private static async Task ExecuteBaselineAsync(List<BaselineStep> baseline, JsonObject result, LegacyRuntimeSmokeEffect? effect,
        FixtureEffects? fixtures, Action checkDeadline, CancellationToken executionToken)
    {
        var steps = result["steps"]!.AsArray();
        List<LegacyFixtureRestoreRequest>? restored = null;
        bool completed = false;
        try
        {
            foreach (var step in baseline)
            {
                checkDeadline();
                JsonObject data;
                if (step is BaselineLaunchStep launch)
                {
                    (JsonObject? observed, string? error, LegacySmokeAppDiagnostics.LaunchSource? diagnostics) =
                        await ExecuteBaselineLaunchAsync(launch, effect, executionToken).ConfigureAwait(false);
                    if (observed is not null && diagnostics is not null) effect!.DiagnosticLaunch = diagnostics;
                    data = observed is not null ? new JsonObject { ["status"] = "PASS", ["reason"] = "launch completed", ["result"] = observed }
                        : new JsonObject
                        {
                            ["status"] = "BLOCKED",
                            ["reason"] = error ?? "launch failed",
                            ["requested"] = new JsonObject { ["adapter"] = "launch" },
                            ["accepted"] = new JsonObject { ["adapter_names"] = new JsonArray("launch") },
                            ["next_step"] = "Connect a service adapter for launch."
                        };
                    if (diagnostics is not null) data["diagnostic_launch"] = diagnostics.Contract.DeepClone();
                }
                else if (step is BaselineControlStep control)
                {
                    data = await ExecuteActionAsync(control.Action, effect?.Ui, executionToken).ConfigureAwait(false);
                }
                else if (step is BaselineRestoreStep restore)
                {
                    data = await RestoreFixtureAsync(fixtures, restore.Request, admit: true, executionToken).ConfigureAwait(false);
                    if (Text(data["status"]) == "PASS") (restored ??= []).Add(restore.Request);
                }
                else
                {
                    var hygiene = ((BaselineHygieneStep)step).Hygiene;
                    data = effect?.BaselineHygiene is { } executeHygiene
                        ? await executeHygiene(hygiene, executionToken).ConfigureAwait(false)
                        : new JsonObject { ["status"] = "BLOCKED", ["reason"] = "hygiene service unavailable" };
                }
                var status = Text(data["status"]) ?? "PASS";
                var outcome = new JsonObject { ["id"] = step.Id, ["kind"] = step.Kind, ["status"] = status, ["result"] = data };
                steps.Add(outcome);
                if (status == "PASS") continue;

                result["status"] = "BLOCKED";
                result["reason"] = "baseline setup failed";
                result["failed_step_id"] = step.Id;
                result["failed_step"] = outcome.DeepClone();
                result["blocked"] = new JsonObject
                {
                    ["reason"] = "baseline setup failed",
                    ["requested"] = new JsonObject { ["step_id"] = step.Id, ["kind"] = step.Kind },
                    ["accepted"] = new JsonObject { ["baseline_step_kinds"] = new JsonArray(BaselineControlKind, BaselineHygieneKind, BaselineRestoreKind, BaselineLaunchKind) },
                    ["next_step"] = "Fix the failing baseline step before running cases."
                };
                return;
            }
            if (restored is not null) checkDeadline();
            completed = true;
        }
        finally
        {
            if (!completed && (restored is not null || result.ContainsKey("blocked")))
            {
                var baselineCleanup = Cleanup();
                if (restored is not null)
                    for (int index = restored.Count - 1; index >= 0; index--)
                        await RestoreCleanupAsync(fixtures, restored[index], admit: false, baselineCleanup).ConfigureAwait(false);
                result["cleanup"] = baselineCleanup;
            }
        }
    }

    private static async Task<(JsonObject? Observed, string? Error, LegacySmokeAppDiagnostics.LaunchSource? Diagnostics)>
        ExecuteBaselineLaunchAsync(BaselineLaunchStep step, LegacyRuntimeSmokeEffect? effect, CancellationToken token)
    {
        if (effect?.BaselineLaunch is not { } execute) return (null, "launch service unavailable", null);
        var launch = step.Launch;
        LegacySmokeAppDiagnostics.LaunchSource? diagnostics = null;
        if (step.Diagnostics is { } contract)
        {
            if (effect.DiagnosticProjectRoot is not { } project) return (null, "diagnostic launch project root is unavailable", null);
            launch = launch.DeepClone().AsObject();
            try { diagnostics = LegacySmokeAppDiagnostics.PrepareLaunch(contract, launch, project, token); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException)
            { return (null, $"diagnostic launch source is unavailable: {error.Message}", null); }
        }
        var (observed, failure) = await execute(launch, effect, token).ConfigureAwait(false);
        return (observed, failure, diagnostics);
    }

    private static async Task<JsonObject> RestoreFixtureAsync(FixtureEffects? fixtures, LegacyFixtureRestoreRequest request, bool admit,
        CancellationToken token)
    {
        if (fixtures is null) return LegacyFixtureRestoreExecution.AdapterRefusal("Project root is required for fixture restore");
        try { return await fixtures.RestoreAsync(request, admit, token).ConfigureAwait(false); }
        catch (Exception exception) when (LegacyFixtureRestoreExecution.IsFileFailure(exception))
        {
            return LegacyFixtureRestoreExecution.AdapterRefusal(exception switch
            {
                LegacyFixtureOutsideRootException => "Restore path outside project root",
                LegacyFixtureParentMissingException missing => missing.AdapterReason,
                LegacyFixtureBaselineReadException => exception.Message,
                _ => $"fixture restore write failed: {exception.Message}",
            });
        }
    }

    private static async Task RestoreCleanupAsync(FixtureEffects? fixtures, LegacyFixtureRestoreRequest request, bool admit, JsonObject cleanup)
    {
        cleanup["attempted"]!.AsArray().Add($"{BaselineRestoreKind}:{request.Path}");
        var outcome = await RestoreFixtureAsync(fixtures, request, admit, CancellationToken.None).ConfigureAwait(false);
        if (Text(outcome["status"]) == "PASS") return;
        cleanup["status"] = "FAIL";
        cleanup["failures"]!.AsArray().Add(new JsonObject
        {
            ["kind"] = BaselineRestoreKind, ["reason"] = Text(outcome["reason"]), ["result"] = outcome,
        });
    }

    private static void MergeCaseCleanup(string caseId, JsonObject? item, JsonObject plan, JsonObject restored)
    {
        var attempted = restored["attempted"]!.AsArray();
        foreach (var attempt in attempted) plan["attempted"]!.AsArray().Add($"case:{caseId}:{Text(attempt)}");
        if (item is not null) MergePlanCleanup(item, restored);
        plan["tracepoints_removed"] = plan["tracepoints_removed"]!.GetValue<int>() + restored["tracepoints_removed"]!.GetValue<int>();
        if (Text(restored["status"]) != "FAIL") return;
        plan["status"] = "FAIL";
        plan["failed_case_cleanups"]!.AsArray().Add(new JsonObject
        {
            ["case_id"] = caseId, ["failures"] = restored["failures"]?.DeepClone(),
        });
        plan["failures"]!.AsArray().Add(new JsonObject
        {
            ["kind"] = "case.cleanup", ["case_id"] = caseId, ["reason"] = "case cleanup failed", ["failures"] = restored["failures"]?.DeepClone(),
        });
    }

    private static async Task<JsonObject> ExecuteCleanupAsync(PreparedCleanup plan, LegacyRuntimeSmokeEffect? effect, FixtureEffects? fixtures)
    {
        var scope = effect?.PlanCleanup;
        var cleanup = Cleanup();
        var attempted = cleanup["attempted"]!.AsArray();
        var failures = cleanup["failures"]!.AsArray();
        var stopAttempted = false;
        string? stopError = null;
        foreach (var step in plan.Steps)
        {
            if (step is FixtureCleanupStep restore)
            {
                await RestoreCleanupAsync(fixtures, restore.Request, admit: true, cleanup).ConfigureAwait(false);
                continue;
            }
            if (step is TracepointCleanupStep tracepoint)
            {
                attempted.Add($"{TracepointRemoveKind}:{tracepoint.Id}");
                if (effect?.Tracepoints is not { } traceScope)
                {
                    AddFailure(TracepointRemoveKind, new JsonObject { ["status"] = "BLOCKED", ["reason"] = "tracepoint cleanup service unavailable" });
                    continue;
                }
                var removed = tracepoint is TracepointRemoveStep guarded
                    ? await traceScope.Remove(guarded.Probes).ConfigureAwait(false)
                    : await traceScope.RemoveExact(tracepoint.Id).ConfigureAwait(false);
                cleanup["tracepoints_removed"] = cleanup["tracepoints_removed"]!.GetValue<int>() + removed.Removed;
                if (removed.Failure is { } error)
                    AddFailure(TracepointRemoveKind, new JsonObject { ["status"] = "FAIL", ["reason"] = error });
                continue;
            }
            if (step is TraceLogClearStep)
            {
                attempted.Add(TraceLogClearKind);
                var error = scope is null ? "trace log cleanup service unavailable" : await scope.ClearTraceLog().ConfigureAwait(false);
                if (error is not null) AddFailure(TraceLogClearKind, new JsonObject { ["status"] = "FAIL", ["reason"] = error });
                continue;
            }
            if (step is UiDisconnectStep)
            {
                attempted.Add(UiDisconnectKind);
                var error = effect?.DisconnectUi is { } disconnect ? await disconnect().ConfigureAwait(false) : "UI cleanup service unavailable";
                if (error is not null) AddFailure(UiDisconnectKind, new JsonObject { ["status"] = "FAIL", ["reason"] = error });
                continue;
            }
            if (step is ProfileTeardownStep profile)
            {
                attempted.Add($"{ProfileTeardownKind}:{profile.Profile}");
                AddFailure(ProfileTeardownKind, new JsonObject
                {
                    ["status"] = "BLOCKED", ["reason"] = "adapter unavailable: " + ProfileTeardownKind,
                    ["requested"] = new JsonObject { ["adapter"] = ProfileTeardownKind },
                });
                continue;
            }
            var mode = ((StopCleanupStep)step).Mode;
            attempted.Add(DebugStopKind + ":" + mode);
            JsonObject observation;
            if (mode == "graceful")
            {
                if (!stopAttempted)
                {
                    stopAttempted = true;
                    stopError = scope is null ? "debug stop service unavailable" : await scope.Stop().ConfigureAwait(false);
                }
                observation = stopError is null
                    ? new JsonObject { ["status"] = "PASS", ["mode"] = mode, ["result"] = new JsonObject { ["success"] = true } }
                    : new JsonObject { ["status"] = "FAIL", ["mode"] = mode, ["reason"] = stopError };
            }
            else
            {
                observation = new JsonObject
                {
                    ["status"] = "BLOCKED",
                    ["reason"] = "unsupported debug.stop mode: " + mode,
                    ["requested"] = new JsonObject { ["adapter"] = "debug.stop" },
                    ["accepted"] = new JsonObject { ["adapter_names"] = new JsonArray("debug.stop") },
                    ["next_step"] = "Connect a service adapter for debug.stop.",
                };
            }
            cleanup["debug_stop"] = new JsonObject { ["status"] = Text(observation["status"]), ["mode"] = mode, ["result"] = observation };
            if (Text(observation["status"]) != "PASS") AddFailure(DebugStopKind, observation.DeepClone());
        }
        for (int i = 0; i < plan.RegistryAssertions; i++)
        {
            attempted.Add(RegistryEmptyKind);
            (int? count, string? error) = scope is null ? (null, "process registry service unavailable")
                : await scope.ObserveRegistry().ConfigureAwait(false);
            if (count is int observed) cleanup["process_registry_after"] = observed;
            if (error is null && count == 0) continue;
            var failure = new JsonObject { ["status"] = "FAIL", ["reason"] = error ?? "process registry not empty" };
            if (count is int live) failure["count"] = live;
            AddFailure(RegistryEmptyKind, failure);
        }
        return cleanup;

        void AddFailure(string kind, JsonNode observation)
        {
            cleanup["status"] = "FAIL";
            failures.Add(new JsonObject { ["kind"] = kind, ["reason"] = Text(observation["reason"]), ["result"] = observation });
        }
    }

    internal static void MergePlanCleanup(JsonObject cleanup, JsonObject plan)
    {
        foreach (var attempt in plan["attempted"]!.AsArray()) cleanup["attempted"]!.AsArray().Add(attempt?.DeepClone());
        foreach (var failure in plan["failures"]!.AsArray()) cleanup["failures"]!.AsArray().Add(failure?.DeepClone());
        if (Text(plan["status"]) == "FAIL") cleanup["status"] = "FAIL";
        if (plan["failed_case_cleanups"] is JsonArray failedCases)
            foreach (var failure in failedCases) cleanup["failed_case_cleanups"]!.AsArray().Add(failure?.DeepClone());
        cleanup["tracepoints_removed"] = cleanup["tracepoints_removed"]!.GetValue<int>() + plan["tracepoints_removed"]!.GetValue<int>();
        cleanup["debug_stop"] = plan["debug_stop"]?.DeepClone();
        cleanup["process_registry_after"] = plan["process_registry_after"]?.DeepClone();
    }

    internal static async Task ExpireAsync(double seconds, Stopwatch started, CancellationTokenSource execution,
        CancellationToken finished)
    {
        try
        {
            double remaining;
            while ((remaining = seconds - started.Elapsed.TotalSeconds) > 0)
                await Task.Delay((int)Math.Clamp(Math.Ceiling(remaining * 1000), 1, int.MaxValue), finished).ConfigureAwait(false);
            execution.Cancel();
        }
        catch (OperationCanceledException) when (finished.IsCancellationRequested) { }
    }

    private static async ValueTask<SettleOutcome> ExecuteSettleAsync(SettleMode mode,
        LegacyRuntimeSmokeTracepointScope? tracepoints, CancellationToken cancellationToken)
    {
        if (mode is IdleSettle idle)
        {
            if (idle.Milliseconds != 0) await Task.Delay(idle.Milliseconds, cancellationToken).ConfigureAwait(false);
            return new(idle, true);
        }

        var tracepoint = (TracepointSettle)mode;
        var duration = TimeSpan.FromMilliseconds(tracepoint.TimeoutMs);
        var started = Stopwatch.GetTimestamp();
        do
        {
            cancellationToken.ThrowIfCancellationRequested();
            var hit = tracepoints?.ReadHit(tracepoint.Id) ?? LegacyRuntimeSmokeTraceHit.None;
            if (tracepoint.TimeoutMs == 0 || Stopwatch.GetElapsedTime(started) < duration)
            {
                if (hit == LegacyRuntimeSmokeTraceHit.Recorded) return new(tracepoint, true);
                if (LegacyRuntimeSmokeTraceHitFailure.Describe(hit) is { } failure) return new(tracepoint, false, failure);
            }
            var remaining = duration - Stopwatch.GetElapsedTime(started);
            if (remaining <= TimeSpan.Zero) break;
            await Task.Delay(remaining < TimeSpan.FromMilliseconds(50) ? remaining : TimeSpan.FromMilliseconds(50),
                cancellationToken).ConfigureAwait(false);
        } while (Stopwatch.GetElapsedTime(started) < duration);
        return new(tracepoint, false);
    }

    private static JsonObject ProjectTransition(SmokeCase item, SmokeTransition transition, JsonArray actions,
        JsonArray before, JsonArray after, JsonArray refs, long latency, SettleOutcome? settle, string? timeout, bool unknownEffect,
        string? workerReason, MemoryDelta memory = default)
    {
        JsonObject? selectedFailure = null;
        int failureRank = 0;
        foreach (var row in actions.Concat(after).Concat(before).OfType<JsonObject>())
        {
            int rank = Text(row["status"]) switch { "FAIL" => 3, "BLOCKED" => 2, "IMPASSE" => 1, "PASS" => 0, _ => 2 };
            if (row["outcome_unknown"]?.GetValue<bool>() == true)
            {
                selectedFailure = row;
                break;
            }
            if (rank > failureRank)
            {
                failureRank = rank;
                selectedFailure = row;
            }
        }
        bool conditionBlocked = settle is { Completed: false };
        string status = unknownEffect ? "IMPASSE" : workerReason is not null ? "FAIL"
            : timeout is not null ? "IMPASSE"
            : failureRank == 3 ? "FAIL" : conditionBlocked ? "BLOCKED"
            : failureRank switch { 2 => "BLOCKED", 1 => "IMPASSE", _ => "PASS" };
        string reason = unknownEffect ? Text(selectedFailure?["reason"]) ?? "The smoke effect is unknown. Do not retry automatically."
            : workerReason ?? timeout
            ?? (status == "PASS" ? "transition passed" : status == "BLOCKED" && conditionBlocked ? settle!.Value.BlockedReason : Text(selectedFailure?["reason"]) ?? "transition failed");
        var beforeValues = ProjectPhase(before, "before");
        var afterValues = ProjectPhase(after, "after");
        var diff = new JsonObject();
        if (timeout is null && !conditionBlocked)
        {
            foreach (var key in beforeValues.Select(row => row.Key).Union(afterValues.Select(row => row.Key), StringComparer.Ordinal).Order(StringComparer.Ordinal))
            {
                var from = beforeValues[key];
                var to = afterValues[key];
                if (!Equal(from, to)) diff[key] = new JsonObject { ["from"] = from?.DeepClone(), ["to"] = to?.DeepClone() };
            }
        }

        JsonObject ProjectPhase(JsonArray observations, string phase)
        {
            var values = new JsonObject();
            foreach (var observation in observations.OfType<JsonObject>())
            {
                values[Text(observation["path"])!] = observation["value"]?.DeepClone();
                if (Text(observation["evidence_ref"]) is string evidence)
                    refs.Add(new JsonObject { ["case_id"] = item.Data["id"]?.DeepClone(), ["phase"] = phase,
                        ["probe"] = observation["name"]?.DeepClone(), ["evidence_ref"] = evidence });
            }
            return values;
        }
        var metrics = Metrics(latency, memory);
        var transitionResult = new JsonObject
        {
            ["id"] = transition.Data["id"]?.DeepClone(),
            ["status"] = status,
            ["reason"] = reason,
            ["actions"] = actions.DeepClone(),
            ["metrics"] = metrics,
            ["before"] = beforeValues,
            ["after"] = afterValues,
            ["diff"] = diff,
            ["probes"] = new JsonObject { ["before"] = before, ["after"] = after }
        };
        if (settle is { } outcome) transitionResult["settle"] = outcome.Project();
        if (status == "BLOCKED" && conditionBlocked)
            transitionResult["blocked"] = new JsonObject
            {
                ["reason"] = settle!.Value.BlockedReason,
                ["requested"] = new JsonObject(),
                ["accepted"] = new JsonObject(),
                ["next_step"] = "Inspect the blocked transition.",
            };
        return transitionResult;
    }

    private static JsonObject CreateCaseResult(SmokeCase item)
    {
        var caseCleanup = Cleanup();
        caseCleanup["case_id"] = Text(item.Data["id"]) ?? "";
        var result = new JsonObject
        {
            ["id"] = item.Data["id"]?.DeepClone(),
            ["actions"] = new JsonArray(),
            ["transitions"] = new JsonArray(),
            ["before"] = new JsonObject(),
            ["after"] = new JsonObject(),
            ["diff"] = new JsonObject(),
            ["metrics"] = Metrics(0),
            ["failed_assertions"] = new JsonArray(),
            ["cleanup"] = caseCleanup
        };
        if (item.Data["rendered_from"] is { } rendered) result["rendered_from"] = rendered.DeepClone();
        return result;
    }

    private static void SetCaseStatus(JsonObject result, string status, string reason)
    {
        result["status"] = status;
        result["reason"] = status == "PASS" ? "case passed" : reason;
    }

    private static bool TryAppendTransition(JsonObject result, JsonObject transition, long latency, Func<bool> fits)
    {
        var transitions = result["transitions"]!.AsArray();
        var actions = result["actions"]!.AsArray();
        var metrics = result["metrics"]!.AsObject();
        long previousLatency = metrics["action_latency_ms"]!.GetValue<long>();
        int firstAction = actions.Count;
        var previousValues = new List<(JsonObject Target, string Key, bool Existed, JsonNode? Value)>();

        transitions.Add(transition);
        foreach (var action in transition["actions"]!.AsArray()) actions.Add(action?.DeepClone());
        metrics["action_latency_ms"] = previousLatency + latency;
        Merge("before");
        Merge("after");
        Merge("diff");
        if (fits()) return true;

        transitions.RemoveAt(transitions.Count - 1);
        while (actions.Count > firstAction) actions.RemoveAt(actions.Count - 1);
        metrics["action_latency_ms"] = previousLatency;
        foreach (var (target, key, existed, value) in previousValues)
        {
            if (existed) target[key] = value;
            else target.Remove(key);
        }
        return false;

        void Merge(string field)
        {
            var target = result[field]!.AsObject();
            foreach (var (key, value) in transition[field]!.AsObject())
            {
                bool existed = target.TryGetPropertyValue(key, out var previous);
                previousValues.Add((target, key, existed, previous));
                target[key] = value?.DeepClone();
            }
        }
    }

    /// <summary>
    /// Exact report bytes for a node, or null as soon as the running total passes <paramref name="limit"/>.
    /// No value is serialised to measure it: a string is measured with the same
    /// <see cref="JavaScriptEncoder"/> <see cref="Utf8JsonWriter"/> uses, and a number is measured
    /// from the spelling it was parsed with, so the walk stops before an oversized measurement
    /// can materialise it.
    /// </summary>
    internal static long? BoundedBytes(JsonNode? node, long limit)
    {
        long remaining = limit;
        return Fits(node) ? limit - remaining : null;

        bool Charge(long bytes) => (remaining -= bytes) >= 0;
        bool FitsString(string text)
        {
            if (!Charge(2) || text.Length > remaining) return false;
            var encoder = JavaScriptEncoder.Default;
            int plain = 0;
            while (plain < text.Length && text[plain] < 128 && !encoder.WillEncode(text[plain])) plain++;
            if (!Charge(plain)) return false;
            if (plain == text.Length) return true;
            var input = text.AsSpan(plain);
            Span<char> chunk = stackalloc char[256];
            while (!input.IsEmpty)
            {
                encoder.Encode(input, chunk, out int consumed, out int written);
                if (!Charge(Encoding.UTF8.GetByteCount(chunk[..written]))) return false;
                input = input[consumed..];
            }
            return true;
        }
        bool Fits(JsonNode? value)
        {
            switch (value)
            {
                case null: return Charge(4);
                case JsonObject obj:
                    if (!Charge(2L + Math.Max(0, obj.Count - 1) + obj.Count)) return false; // braces, commas, colons
                    foreach (var (key, child) in obj)
                        if (!FitsString(key) || !Fits(child)) return false;
                    return true;
                case JsonArray array:
                    if (!Charge(2L + Math.Max(0, array.Count - 1))) return false;
                    foreach (var child in array) if (!Fits(child)) return false;
                    return true;
                case JsonValue scalar:
                    return scalar.TryGetValue<string>(out var text) ? FitsString(text) : Charge(LegacySmokeJson.NonStringBytes(scalar));
                default: return false;
            }
        }
    }

    private static string ProbeKey(JsonObject probe) => Text(probe["name"]) is { Length: > 0 } name
        ? Text(probe["kind"]) + "." + name : Text(probe["kind"])!;

    private sealed class FileEvidenceBudget
    {
        private readonly List<(long Bytes, int Order, JsonObject Row)> _files = [];

        internal FileEvidenceBudget(JsonArray before, JsonArray after, bool includeDiff)
        {
            long bytes = 0;
            // Every value is repeated in the case and transition. When both phases observed values,
            // an unchanged value has no diff. The exact finished envelope is checked separately.
            int copies = includeDiff && (before.Count == 0 || after.Count == 0) ? 4 : 2;
            foreach (var row in before.Concat(after).OfType<JsonObject>())
            {
                if (Text(row["kind"]) != "file.json" || (row["value"] is null && row["expected"] is null)) continue;
                long? rowBytes = BoundedBytes(row, MaxEvidenceBytes);
                long cost = rowBytes ?? MaxEvidenceBytes + 1;
                if (rowBytes is not null && row["value"] is { } value)
                {
                    long? valueBytes = BoundedBytes(value, MaxEvidenceBytes);
                    cost = valueBytes is null ? MaxEvidenceBytes + 1 : cost + copies * valueBytes.Value;
                }
                bytes += cost;
                _files.Add((cost, _files.Count, row));
            }
            _files.Sort(static (a, b) => a.Bytes == b.Bytes ? a.Order.CompareTo(b.Order) : a.Bytes.CompareTo(b.Bytes));
            while (bytes > MaxEvidenceBytes && _files.Count > 0) bytes -= BlockLargest();
        }

        internal bool HasValues => _files.Count != 0;
        internal long BlockLargest()
        {
            var (cost, _, row) = _files[^1];
            _files.RemoveAt(_files.Count - 1);
            row["observation_status"] = Text(row["status"]);
            row["status"] = "BLOCKED";
            row["reason"] = "The complete file.json evidence exceeds the native response budget; no partial value was returned.";
            row.Remove("value");
            row.Remove("expected");
            row.Remove("evidence_ref");
            return cost;
        }
    }

    private static JsonObject MissingObserver(JsonObject probe, string kind) => new()
    {
        ["name"] = Text(probe["name"]) ?? kind, ["kind"] = kind, ["status"] = "BLOCKED", ["reason"] = "probe observation is unavailable"
    };

    private static void ApplyOutputFieldExpectation(JsonObject probe, JsonObject observed, bool afterPhase)
    {
        if (Text(observed["status"]) != "PASS" ||
            (!probe.TryGetPropertyValue("expected", out var expected) && !probe.TryGetPropertyValue("expect", out expected))) return;
        observed["expected"] = expected?.DeepClone();
        if (!afterPhase) return;
        var actual = observed["value"]!.GetValue<string>();
        if (expected is JsonValue value && value.TryGetValue<string>(out var text) &&
            (text.StartsWith("contains:", StringComparison.Ordinal)
                ? actual.Contains(text[9..], StringComparison.Ordinal)
                : string.Equals(actual, text, StringComparison.Ordinal))) return;
        observed["status"] = "FAIL";
        observed["reason"] = "expected value did not match";
    }

    private static async Task<JsonObject> ObserveOraclePackAsync(JsonObject probe,
        Func<string, JsonObject, Task<JsonObject>> observe, Func<bool> fileObservationRetained)
    {
        const string kind = "oracle_pack";
        const string disagreement = "DISAGREEING_SOURCES";
        var sources = new JsonArray();
        var manifest = new JsonArray();
        var comparable = new Dictionary<string, JsonNode?>(StringComparer.Ordinal);
        string sourceStatus = "PASS";
        string? unknownOutcome = null;
        if (probe["sources"] is JsonArray entries)
        {
            foreach (var entry in entries.OfType<JsonObject>())
            {
                var input = entry["probe"]!.AsObject();
                string sourceKind = Text(input["kind"])!;
                string id = Text(entry["id"])!;
                var observation = await observe(id, input).ConfigureAwait(false);
                string current = Text(observation["status"])!;
                var source = new JsonObject { ["id"] = id, ["kind"] = sourceKind, ["status"] = current };
                if (observation.TryGetPropertyValue("value", out var selected))
                {
                    if (current == "PASS") comparable.Add(id, selected);
                    source["value"] = ProjectOracleValue(selected);
                }
                string classification = current switch
                {
                    "FAIL" => "ORACLE_SOURCE_FAILED",
                    "BLOCKED" => "ORACLE_SOURCE_BLOCKED",
                    "IMPASSE" => "ORACLE_SOURCE_IMPASSE",
                    _ => "ORACLE_SOURCE_PASS"
                };
                var provenance = new JsonObject
                {
                    ["id"] = id, ["kind"] = sourceKind, ["status"] = current, ["classification"] = classification
                };
                foreach (string field in new[] { "reason", "evidence_ref" })
                    if (Text(observation[field]) is { Length: > 0 } text)
                    {
                        source[field] = text;
                        provenance[field] = text;
                    }
                sources.Add(source);
                manifest.Add(provenance);
                if (current == "FAIL" || current == "BLOCKED" && sourceStatus != "FAIL"
                    || current == "IMPASSE" && sourceStatus == "PASS") sourceStatus = current;
                if (observation["outcome_unknown"]?.GetValue<bool>() == true)
                {
                    unknownOutcome = Text(observation["reason"]) ?? "The smoke effect is unknown. Do not retry automatically.";
                    break;
                }
                if (fileObservationRetained()) break;
            }
        }
        string status = unknownOutcome is null ? Text(probe["status"]) ?? "PASS" : "IMPASSE";
        bool disagree = false;
        if (status == "PASS")
        {
            if (sourceStatus != "PASS") status = sourceStatus;
            else if (comparable.Count > 1)
            {
                var first = comparable.First().Value;
                disagree = comparable.Any(item => !Equal(first, item.Value, typedNumbers: true));
                if (disagree)
                {
                    status = "BLOCKED";
                    foreach (var entry in manifest.OfType<JsonObject>()) entry["classification"] = disagreement;
                }
            }
        }
        string packId = Text(probe["id"])!;
        var checks = probe["checks"]!.AsArray();
        var limits = probe["limits"]!.AsObject();
        var value = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1", ["id"] = packId, ["status"] = status,
            ["check_count"] = checks.Count, ["checks"] = checks.DeepClone(), ["source_count"] = sources.Count,
            ["sources"] = sources, ["limits"] = limits.DeepClone(), ["manifest"] = new JsonObject { ["sources"] = manifest }
        };
        if (Text(probe["description"]) is { Length: > 0 } description) value["description"] = description;
        var result = new JsonObject
        {
            ["name"] = Text(probe["name"]) is { Length: > 0 } name ? name : kind,
            ["kind"] = kind, ["status"] = status, ["evidence_ref"] = $"diagnostic:oracle_pack:{packId}"
        };
        if (unknownOutcome is not null)
        {
            result["outcome_unknown"] = true;
            result["reason"] = unknownOutcome;
        }
        else if (disagree)
        {
            value["source_values"] = new JsonObject(sources.OfType<JsonObject>()
                .Where(source => comparable.ContainsKey(Text(source["id"])!))
                .Select(source => KeyValuePair.Create(Text(source["id"])!, source["value"]?.DeepClone())));
            result["reason"] = disagreement;
            result["classification"] = disagreement;
            result["accepted"] = new JsonObject { ["source_values"] = "all comparable source values agree" };
            result["next_step"] = "Inspect source evidence and fix the disagreeing oracle inputs.";
        }
        else if (status == "BLOCKED" && Text(probe["status"]) != "BLOCKED")
        {
            result["reason"] = "oracle source blocked";
            result["accepted"] = new JsonObject { ["source_status"] = "PASS" };
            result["next_step"] = "Inspect source evidence and make every source runnable.";
        }
        else if (status == "BLOCKED") result["reason"] = "oracle pack reported BLOCKED";
        else if (status == "FAIL") result["reason"] = Text(probe["status"]) == "FAIL" ? "oracle pack reported FAIL" : "oracle source failed";
        else if (status == "IMPASSE") result["reason"] = "oracle source impasse";
        var bounded = BoundDiagnosticEvidence(value, limits);
        result["value"] = bounded;
        if (status == "BLOCKED" && result.ContainsKey("accepted"))
        {
            string field = disagree ? "source_values" : "sources";
            result["requested"] = bounded.TryGetPropertyValue(field, out var detail)
                ? new JsonObject { [field] = detail?.DeepClone() }
                : new JsonObject { ["omitted_fields"] = new JsonArray(field) };
        }
        return result;
    }

    private static JsonNode? ProjectOracleValue(JsonNode? value)
    {
        if (value is JsonObject document)
        {
            var projected = new JsonObject();
            foreach (var (key, item) in document)
                if (!LegacyRuntimeSmokeValidation.OmitsDiagnosticField(key))
                    projected[key] = ProjectOracleValue(item);
            return projected;
        }
        if (value is JsonArray array)
            return new JsonArray(array.Select(ProjectOracleValue).ToArray());
        return value?.DeepClone();
    }

    internal static JsonObject BoundDiagnosticEvidence(JsonObject value, JsonObject limits)
    {
        var compact = Compact(value, ReadLimit("max_text_length"), ReadLimit("max_list_items"), omitTrees: true)!.AsObject();
        if (BoundedBytes(compact, ReadLimit("max_json_bytes")) is not null) return compact;
        return new JsonObject
        {
            ["schema"] = compact["schema"]?.DeepClone(), ["status"] = compact["status"]?.DeepClone(),
            ["json_bytes"] = Encoding.UTF8.GetByteCount(compact.ToJsonString()),
            ["omitted_fields"] = new JsonArray("diagnostic_value")
        };

        int ReadLimit(string name)
        {
            var number = limits[name]!.AsValue();
            return number.TryGetValue<long>(out long integer) ? (int)integer : number.GetValue<int>();
        }
    }

    private static async Task<JsonObject> ObserveAsync(JsonObject probe, bool afterPhase, LinuxFileObservationSession? fileObservation,
        CancellationToken cancellationToken)
    {
        string requested = Text(probe["path"])!;
        string path = ResolveFileProbePath(requested)!;
        // Prepare has already checked the original components. Only normalize admitted relative paths.
        if (OperatingSystem.IsWindows() && !Path.IsPathFullyQualified(requested)) path = Path.GetFullPath(path);
        string expression = FileJsonExpression(probe)!;
        string name = Text(probe["name"]) is string n && n.Length > 0 ? n : "file.json";
        var result = new JsonObject { ["name"] = name, ["kind"] = "file.json", ["status"] = "FAIL", ["value"] = null, ["resolved_path"] = path };
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            byte[] content;
            string resolvedPath = path;
            if (OperatingSystem.IsWindows())
            {
                FileStream file;
                if (FileJsonDiagnosticAlias.Matches(path))
                {
                    file = FileJsonDiagnosticAlias.Open(path, MaxFileBytes, cancellationToken, out resolvedPath);
                    result["resolved_path"] = resolvedPath;
                }
                else
                {
                    string current = Path.GetPathRoot(path)!;
                    string[] parts = path[current.Length..].Split(['\\', '/']);
                    for (int i = 0; i < parts.Length; i++)
                    {
                        cancellationToken.ThrowIfCancellationRequested();
                        current = Path.Combine(current, parts[i]);
                        var attributes = File.GetAttributes(current);
                        if ((attributes & (FileAttributes.Device | FileAttributes.ReparsePoint)) != 0 ||
                            (i == parts.Length - 1 && (attributes & FileAttributes.Directory) != 0) ||
                            (i != parts.Length - 1 && (attributes & FileAttributes.Directory) == 0))
                        {
                            result["reason"] = "path is not a regular file or contains a reparse point";
                            result["missing_side"] = "file";
                            return result;
                        }
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    file = new FileStream(path, FileMode.Open, FileAccess.Read,
                        FileShare.ReadWrite | FileShare.Delete, 8192, FileOptions.Asynchronous | FileOptions.SequentialScan);
                }
                await using var stream = file;
                if (!stream.CanSeek || stream.Length > MaxFileBytes)
                {
                    result["reason"] = $"file is not a regular file or exceeds {MaxFileBytes} bytes";
                    return result;
                }
                using var buffer = new MemoryStream((int)Math.Min(stream.Length, MaxFileBytes));
                var bytes = new byte[8192];
                int count;
                while ((count = await stream.ReadAsync(bytes.AsMemory(), cancellationToken).ConfigureAwait(false)) != 0)
                {
                    if (buffer.Length + count > MaxFileBytes)
                    {
                        result["reason"] = $"file exceeds {MaxFileBytes} bytes";
                        return result;
                    }
                    buffer.Write(bytes, 0, count);
                }
                content = buffer.ToArray();
            }
            else
            {
                // A kernel-side block cannot keep the parent waiting past the observation deadline.
                if (fileObservation is null)
                    throw new LinuxFileObservationUnavailableException(OperatingSystem.IsMacOS()
                        ? "The Darwin file observation worker was not prepared for this run."
                        : "The Linux file observation worker was not prepared for this run.");
                (content, resolvedPath) = await fileObservation.ObserveAsync(path, MaxFileBytes, cancellationToken).ConfigureAwait(false);
                result["resolved_path"] = resolvedPath;
            }
            cancellationToken.ThrowIfCancellationRequested();
            var document = LegacySmokeJson.Read(content);
            var matches = LegacyJsonPath.Select(expression, document, cancellationToken);
            JsonNode? value = matches.Count switch { 0 => null, 1 => matches[0], _ => new JsonArray(matches.ToArray()) };
            result["jsonpath"] = expression;
            if (!LegacySmokeJson.FitsWire(value))
            {
                result["reason"] = "Selected JSON value contains an unpaired Unicode surrogate and cannot be returned as MCP text.";
                return result;
            }
            result["value"] = value;
            result["evidence_ref"] = $"file:{Path.GetFileName(resolvedPath)}:{expression}";
            result["status"] = "PASS";
            if (probe.TryGetPropertyValue("expected", out var expected) || probe.TryGetPropertyValue("expect", out expected))
            {
                result["expected"] = expected?.DeepClone();
                if (afterPhase)
                {
                    bool matchesExpected = Text(expected) is string text && text.StartsWith("contains:", StringComparison.Ordinal)
                        ? LegacyRuntimeSmokeV2.PyString(value).Contains(text[9..], StringComparison.Ordinal)
                        : Equal(value, expected);
                    if (!matchesExpected) { result["status"] = "FAIL"; result["reason"] = "expected value did not match"; }
                }
            }
        }
        catch (OperationCanceledException) { throw; }
        catch (LegacyJsonPathBoundException ex)
        {
            result["status"] = "BLOCKED";
            result["reason"] = ex.Message;
            result["jsonpath"] = expression;
        }
        catch (LegacyJsonPathException ex) when (ex.Kind != LegacyJsonPathErrorKind.Evaluation)
        {
            result["reason"] = "jsonpath evaluation failed";
            result["jsonpath"] = expression;
            result["error"] = ex.Message;
        }
        catch (LinuxFileObservationTimeoutException ex)
        {
            result["status"] = "BLOCKED";
            result["reason"] = ex.Message;
            result["jsonpath"] = expression;
        }
        catch (LinuxFileObservationUnavailableException ex)
        {
            result["status"] = "BLOCKED";
            result["reason"] = ex.Message;
            result["jsonpath"] = expression;
        }
        catch (NotRegularJsonFileException) { result["reason"] = "path is not a file"; result["missing_side"] = "file"; }
        catch (FileNotFoundException) { result["reason"] = "json file missing"; result["missing_side"] = "file"; }
        catch (DirectoryNotFoundException) { result["reason"] = "json file missing"; result["missing_side"] = "file"; }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or JsonException or DecoderFallbackException or ArgumentException or NotSupportedException)
        {
            result["reason"] = ex is JsonException or DecoderFallbackException ? "jsonpath evaluation failed" : "json file read failed";
            result["jsonpath"] = expression;
            result["error"] = ex.Message;
        }
        return result;
    }
    internal static bool DiagnosticConditionEquals(JsonNode? left, JsonNode? right) => Equal(left, right, distinguishBooleans: true);

    private static bool Equal(JsonNode? left, JsonNode? right, bool typedNumbers = false, bool distinguishBooleans = false)
    {
        if (left is null || right is null) return left is null && right is null;
        var leftKind = left.GetValueKind();
        var rightKind = right.GetValueKind();
        if (leftKind != rightKind && (typedNumbers || distinguishBooleans &&
            (leftKind is JsonValueKind.True or JsonValueKind.False || rightKind is JsonValueKind.True or JsonValueKind.False))) return false;
        if (left is JsonArray sequence && right is JsonArray other)
            return sequence.Count == other.Count && sequence.Select((item, i) => Equal(item, other[i], typedNumbers, distinguishBooleans)).All(equal => equal);
        if (left is JsonObject mapping && right is JsonObject comparison)
            return mapping.Count == comparison.Count && mapping.All(pair => comparison.TryGetPropertyValue(pair.Key, out var item) && Equal(pair.Value, item, typedNumbers, distinguishBooleans));
        if (left.GetValueKind() is JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False &&
            right.GetValueKind() is JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False)
        {
            var l = left.AsValue();
            var r = right.AsValue();
            if (l.TryGetValue<long>(out var li) && r.TryGetValue<long>(out var ri)) return li == ri;
            var a = Number(l);
            var b = Number(r);
            if (a.Integer is null && b.Integer is null) return typedNumbers
                ? BitConverter.DoubleToInt64Bits(a.Float) == BitConverter.DoubleToInt64Bits(b.Float)
                : a.Float == b.Float;
            if (typedNumbers && (a.Integer is null || b.Integer is null)) return false;
            if (a.Integer is not null && b.Integer is not null) return a.Integer == b.Integer;
            var floating = a.Integer is null ? a.Float : b.Float;
            // Compare against the exact integer represented by the double. Converting
            // the arbitrary-precision JSON integer to double instead loses bits above 2^53.
            return double.IsFinite(floating) && Math.Truncate(floating) == floating &&
                new BigInteger(floating).ToString(CultureInfo.InvariantCulture) == (a.Integer ?? b.Integer);
        }
        return JsonNode.DeepEquals(left, right);
    }

    private static (string? Integer, double Float) Number(JsonValue node)
    {
        if (node.TryGetValue<bool>(out var boolean)) return (boolean ? "1" : "0", 0);
        var text = node.TryGetValue<JsonElement>(out var raw) ? raw.GetRawText() : node.ToJsonString();
        return text.AsSpan().IndexOfAny('.', 'e', 'E') < 0
            ? (text == "-0" ? "0" : text, 0)
            : (null, double.Parse(text, CultureInfo.InvariantCulture));
    }

    internal static void PutCompactText(JsonObject row, string key, string value)
    {
        int length = value.Length;
        if (length > 240) length = value.EnumerateRunes().Count();
        if (length <= 240) row[key] = value;
        else
        {
            row[key + "_length"] = length;
            var omitted = (JsonArray)(row["omitted_fields"] ??= new JsonArray());
            omitted.Add(key);
        }
    }

    internal static JsonNode? Compact(JsonNode? value, int textLimit = 240, int listLimit = 8, bool omitTrees = false)
    {
        if (value is JsonObject obj)
        {
            var result = new JsonObject();
            var omitted = new JsonArray();
            foreach (var item in obj)
            {
                if (omitTrees && (item.Key is "children" or "descendants" or "tree"
                    || item.Key.EndsWith("_tree", StringComparison.Ordinal))) continue;
                if (Text(item.Value) is string text && text.EnumerateRunes().Count() is var length && length > textLimit)
                {
                    result[item.Key + "_length"] = length;
                    omitted.Add(item.Key);
                }
                else result[item.Key] = Compact(item.Value, textLimit, listLimit, omitTrees);
            }
            if (omitted.Count > 0) result["omitted_fields"] = omitted;
            return result;
        }
        if (value is JsonArray array)
        {
            var result = new JsonArray();
            foreach (var item in array.Take(listLimit)) result.Add(Compact(item, textLimit, listLimit, omitTrees));
            if (array.Count > listLimit) result.Add(new JsonObject { ["omitted_count"] = array.Count - listLimit });
            return result;
        }
        if (Text(value) is string scalar && scalar.EnumerateRunes().Count() is var count && count > textLimit)
            return new JsonObject { ["text_length"] = count };
        return value?.DeepClone();
    }

    // A deadline that expired after an evaluation's outcome arrived left nothing unknown, so its
    // reason must not warn against retrying.
    private static string TimeoutReason(LegacyRuntimeSmokeEffect? effect) => effect?.EvaluationUnresolved == true
        ? "elapsed time budget exhausted; evaluation may have executed. Do not retry automatically."
        : "elapsed time budget exhausted";

    private static void MarkUnconfirmed(JsonObject cleanup)
    {
        cleanup["status"] = "FAIL";
        cleanup["failures"]!.AsArray().Add("evaluation outcome is unconfirmed");
    }

    // An uninterruptible kernel wait cannot be observed from managed code, so the child's exit
    // is what closes its cleanup. Until that exit is observed the ownership stays reported.
    private static void MarkWorkerCleanupUnconfirmed(JsonObject cleanup, string reason)
    {
        cleanup["pending_file_worker"] = reason;
        cleanup["status"] = "FAIL";
        if (cleanup["failures"] is JsonArray failures)
        {
            if (!failures.Any(node => Text(node) == reason)) failures.Add(reason);
        }
        else cleanup["failures"] = new JsonArray(reason);
    }


    private static void ApplyTracepointCleanup(JsonObject cleanup, LegacyRuntimeSmokeTracepointCleanup traceCleanup)
    {
        if (traceCleanup.Removed != 0)
            cleanup["tracepoints_removed"] = cleanup["tracepoints_removed"]!.GetValue<int>() + traceCleanup.Removed;
        if (traceCleanup.Failure is not { } failure) return;
        cleanup["status"] = "FAIL";
        cleanup["failures"]!.AsArray().Add(failure);
    }

    private static double MemoryDifference(ulong before, ulong after) =>
        Math.Round(Math.Round(after / 1048576d, 3) - Math.Round(before / 1048576d, 3), 3);

    private static JsonObject Metrics(long latency, MemoryDelta memory = default) => new()
    {
        [ActionLatency] = latency,
        [WorkingSetDelta] = memory.WorkingSet,
        [PrivateBytesDelta] = memory.PrivateBytes,
        [PartialMetric] = memory.WorkingSet is null || memory.PrivateBytes is null,
        ["field_status"] = new JsonObject
        {
            [ActionLatency] = MemoryStatus(null),
            [WorkingSetDelta] = MemoryStatus(memory.WorkingSet is null ? memory.Failure ?? "target process metrics not observed" : null),
            [PrivateBytesDelta] = MemoryStatus(memory.PrivateBytes is null
                ? memory.Failure ?? (memory.WorkingSet is null ? "target process metrics not observed" : "private bytes unavailable")
                : null),
        }
    };

    private static JsonObject MemoryStatus(string? reason) => reason is null
        ? new JsonObject { ["status"] = "PASS" }
        : new JsonObject { ["status"] = "BLOCKED", ["reason"] = reason };

    private static void MergeCaseMemory(JsonObject metrics, JsonArray transitions)
    {
        var fields = metrics["field_status"]!.AsObject();
        bool rss = Merge(WorkingSetDelta);
        bool privateBytes = Merge(PrivateBytesDelta);
        metrics[PartialMetric] = !rss || !privateBytes;

        bool Merge(string field)
        {
            double sum = 0;
            foreach (var transition in transitions)
            {
                var observed = transition!["metrics"]!;
                if (observed[field] is not { } measured)
                {
                    fields[field] = observed["field_status"]![field]!.DeepClone();
                    return false;
                }
                sum += measured.GetValue<double>();
            }
            if (transitions.Count == 0) return false;
            metrics[field] = Math.Round(sum, 3);
            fields[field] = MemoryStatus(null);
            return true;
        }
    }

    private static JsonObject Cleanup() => new()
    {
        ["status"] = "PASS",
        ["attempted"] = new JsonArray(),
        ["failures"] = new JsonArray(),
        ["tracepoints_removed"] = 0,
        ["isolated_profiles_torn_down"] = 0,
        ["debug_stop"] = null,
        ["process_registry_after"] = null
    };

    private static bool Only(JsonObject obj, params string[] accepted) => obj.All(pair => accepted.Contains(pair.Key, StringComparer.Ordinal));
    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
