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
    private const int MaxFileBytes = 16 * 1024 * 1024;

    // Leave room for the outer MCP state and durable-run metadata added by both public routes.
    private const int MaxEvidenceBytes = 255 * 1024;

    internal static JsonObject Validate(JsonNode? plan)
    {
        var result = LegacyRuntimeSmokeValidation.ValidateNative(plan);
        result["accepted_action_kinds"] = new JsonArray("ui.noop");
        result["accepted_probe_kinds"] = new JsonArray("file.json", "output.since", "output.field", "debug.evaluate");
        result["accepted_probe_phases"] = new JsonArray("after");
        result["native_execution_subset"] = "One inline v2 case with up to 16 after-only file.json (local regular files on Windows and Linux), output.since, output.field, or debug.evaluate probes in order; evaluation requires a selected stopped frame and can execute code. Optional ui.noop, default budgets, and no cleanup. Validation vocabulary does not imply broader execution support.";
        if (Text(result["status"]) == "INVALID_SETUP") return result;
        string? reason = Unsupported(plan);
        if (reason is not null)
        {
            result["status"] = "BLOCKED";
            result["can_run"] = false;
            result["reason"] = reason;
            result["blocked"] = new JsonObject
            {
                ["reason"] = reason,
                ["requested"] = new JsonObject(),
                ["accepted"] = new JsonObject { ["native_subset"] = "one inline v2 case with up to 16 supported after-only probes, optional ui.noop and default budgets, and no cleanup" },
                ["next_step"] = "Use a supported plan or run this plan with the Python runtime."
            };
        }
        else
        {
            result["status"] = "PASS";
            result["can_run"] = true;
        }
        return result;
    }

    private static string? Unsupported(JsonNode? plan)
    {
        if (plan is not JsonObject root || Text(root["schema"]) != "netcoredbg.runtime_smoke.v2") return "only inline v2 plans are supported";
        if (!Only(root, "schema", "name", "description", "cases", "budgets")) return "unsupported plan field";
        if (root.ContainsKey("budgets") && (root["budgets"] is not JsonObject budgets || !Only(budgets, "max_actions", "max_elapsed_seconds") || budgets.Count != 2 || !IntegerEquals(budgets["max_actions"], 1) || !IntegerEquals(budgets["max_elapsed_seconds"], 5))) return "only default budgets max_actions=1 and max_elapsed_seconds=5 are supported";
        if (root["cases"] is not JsonArray { Count: 1 } cases || cases[0] is not JsonObject item) return "exactly one inline case is supported";
        if (!Only(item, "id", "transitions")) return "unsupported case field";
        if (item["id"] is not null && Text(item["id"]) is null) return "case id must be a string";
        if (item["transitions"] is not JsonArray { Count: 1 } transitions || transitions[0] is not JsonObject transition) return "exactly one transition is supported";
        if (!Only(transition, "id", "action", "settle", "probes")) return "unsupported transition field";
        if (transition.ContainsKey("action") && (transition["action"] is not JsonObject action || !Only(action, "kind") || Text(action["kind"]) != "ui.noop")) return "only ui.noop without extra action fields is supported";
        if (transition["id"] is not null && Text(transition["id"]) is null) return "transition id must be a string";
        if (transition.ContainsKey("settle") && (transition["settle"] is not JsonObject settle || !Only(settle, "idle_ms") || (settle.ContainsKey("idle_ms") && (settle["idle_ms"] is not JsonValue idle || !idle.TryGetValue<int>(out int ms) || ms != 0)))) return "only settle idle_ms=0 or the default settle is supported";
        if (transition["probes"] is not JsonArray { Count: >= 1 and <= 16 } probes) return "one to 16 probes are supported";
        foreach (var node in probes)
        {
            if (node is not JsonObject candidate) return "each probe must be an object";
            string? reason = UnsupportedProbe(candidate);
            if (reason is not null) return reason;
        }
        return null;
    }

    private static string? UnsupportedProbe(JsonObject probe)
    {
        if (Text(probe["phase"]) != "after") return "only an explicit after-phase probe is supported";
        if (probe["name"] is not null && Text(probe["name"]) is null) return "probe name must be a string";
        if (Text(probe["kind"]) == "output.since")
        {
            if (!Only(probe, "kind", "phase", "name", "checkpoint", "required", "forbidden", "regex", "max_matches")) return "unsupported output.since field";
            if (probe["checkpoint"] is not null && Text(probe["checkpoint"]) is null) return "checkpoint must be a string or null";
            if (probe.ContainsKey("regex") && (probe["regex"] is not JsonValue regex || !regex.TryGetValue<bool>(out _))) return "regex must be a boolean";
            if (!Patterns(probe["required"]) || !Patterns(probe["forbidden"])) return "output.since patterns must be bounded lists of strings";
            if (probe.ContainsKey("max_matches") && !JsonIntegerInput.TryRead(probe["max_matches"], out _)) return "max_matches must be an integer or a JSON integer form";
            return null;
        }
        if (Text(probe["kind"]) == "output.field")
        {
            if (!Only(probe, "kind", "phase", "name", "checkpoint", "source", "reason", "field", "expected", "expect")) return "unsupported output.field field";
            foreach (var key in new[] { "checkpoint", "source", "reason", "field" })
                if (probe[key] is not null && (Text(probe[key]) is not string text || text.Length > 4096)) return $"{key} must be a bounded string or null";
            return null;
        }
        if (Text(probe["kind"]) == "debug.evaluate")
        {
            if (!Only(probe, "kind", "phase", "name", "expression", "expected")) return "unsupported debug.evaluate field";
            if (Text(probe["expression"]) is not string evaluationExpression || evaluationExpression.Length > 4096) return "expression must be a bounded string";
            return null;
        }
        if (Text(probe["kind"]) != "file.json") return "only file.json, output.since, output.field, and debug.evaluate probes are supported";
        if (!OperatingSystem.IsWindows() && !LinuxRegularJsonFile.Supported) return "native file observation requires Windows or 64-bit Linux";
        if (!Only(probe, "kind", "phase", "name", "path", "jsonpath", "expected", "expect")) return "unsupported probe field";
        string? path = Text(probe["path"]);
        if (path is null || !LocalFilePath(path)) return OperatingSystem.IsWindows()
            ? "file path must be on a Windows drive reported as fixed, without device names or alternate streams"
            : "file path must be an absolute local Linux path";
        if (string.Equals(Path.GetFileName(path), "diagnostic-latest.json", StringComparison.Ordinal)) return "diagnostic-latest.json alias is not supported";
        if (Text(probe["jsonpath"]) is not { Length: > 0 and <= LegacyJsonPath.MaxExpressionLength }) return "jsonpath must be a nonempty bounded expression";
        return null;
    }

    private static bool LocalFilePath(string path)
    {
        if (!OperatingSystem.IsWindows()) return LinuxRegularJsonFile.Supported && path.StartsWith('/') &&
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

    private static JsonArray? Probes(JsonNode? plan) =>
        plan is JsonObject root && root["cases"] is JsonArray { Count: 1 } cases && cases[0] is JsonObject item
        && item["transitions"] is JsonArray { Count: 1 } transitions && transitions[0] is JsonObject transition
        && transition["probes"] is JsonArray probes ? probes : null;

    internal static bool UsesOutput(JsonNode? plan) => Probes(plan)?.Any(node =>
        node is JsonObject probe && Text(probe["kind"]) is "output.since" or "output.field") == true;
    internal static bool UsesEvaluation(JsonNode? plan) => Probes(plan)?.Any(node =>
        node is JsonObject probe && Text(probe["kind"]) == "debug.evaluate") == true;

    private static bool Patterns(JsonNode? node) => node is null ||
        (node is JsonArray { Count: <= 256 } items && items.All(item => Text(item) is string text && text.Length <= 4096));

    internal static Task<JsonObject> RunAsync(JsonNode? plan, CancellationToken cancellationToken) =>
        RunAsync(plan, cancellationToken, null);


    internal static async Task<JsonObject> RunAsync(JsonNode? plan, CancellationToken cancellationToken,
        Func<JsonObject, CancellationToken, Task<JsonObject>>? probeObserver, LegacyRuntimeSmokeEffect? effect = null)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var started = Stopwatch.StartNew();
        JsonObject admission = Validate(plan);
        if (Text(admission["status"]) != "PASS")
        {
            admission["cleanup"] = Cleanup();
            return admission;
        }
        var root = (JsonObject)plan!;
        var item = (JsonObject)((JsonArray)root["cases"]!)[0]!;
        var transition = (JsonObject)((JsonArray)item["transitions"]!)[0]!;
        var probes = (JsonArray)transition["probes"]!;
        var idleMs = transition["settle"] is JsonObject settle && settle.ContainsKey("idle_ms") ? 0 : 250;
        bool budgeted = root.ContainsKey("budgets");
        using var budgetCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        if (budgeted)
        {
            var remaining = TimeSpan.FromSeconds(5) - started.Elapsed;
            if (remaining <= TimeSpan.Zero) budgetCancellation.Cancel();
            else budgetCancellation.CancelAfter(remaining);
        }
        var executionToken = budgetCancellation.Token;
        var actions = new JsonArray();
        var metricClock = Stopwatch.StartNew();
        var observed = new JsonArray();
        bool settled = false;
        bool timedOut = false;
        bool unknownEffect = false;
        string? fileCleanupFailure = null;
        LegacyJsonPathException? evaluationFailure = null;
        LinuxFileObservationSession? fileObservation = null;
        if (OperatingSystem.IsLinux() && probes.Any(node => Text(node?["kind"]) == "file.json"))
            fileObservation = new LinuxFileObservationSession();
        try
        {
            try
            {
                executionToken.ThrowIfCancellationRequested();
                if (transition.ContainsKey("action"))
                    actions.Add(new JsonObject { ["status"] = "PASS", ["route"] = "noop", ["duration_ms"] = 0 });
                if (idleMs != 0) await Task.Delay(idleMs, executionToken).ConfigureAwait(false);
                settled = true;
                metricClock.Stop();
                foreach (var node in probes)
                {
                    var probe = (JsonObject)node!;
                    executionToken.ThrowIfCancellationRequested();
                    var observation = Text(probe["kind"]) is "output.since" or "output.field" or "debug.evaluate"
                        ? probeObserver is null
                            ? new JsonObject { ["name"] = Text(probe["name"]) ?? Text(probe["kind"]), ["kind"] = Text(probe["kind"]), ["status"] = "BLOCKED", ["reason"] = "probe observation is unavailable" }
                            : await probeObserver(probe, executionToken).ConfigureAwait(false)
                        : await ObserveAsync(probe, fileObservation, executionToken).ConfigureAwait(false);
                    cancellationToken.ThrowIfCancellationRequested();
                    observed.Add(observation);
                    if (fileObservation?.CleanupFailure is not null || LinuxFileObservationOwnership.Shared.UnresolvedReason is not null)
                    {
                        unknownEffect = observation["outcome_unknown"]?.GetValue<bool>() == true;
                        break;
                    }
                    if (observation["outcome_unknown"]?.GetValue<bool>() == true)
                    {
                        unknownEffect = true;
                        break;
                    }
                    if (budgeted && (executionToken.IsCancellationRequested || started.Elapsed >= TimeSpan.FromSeconds(5))) { timedOut = true; break; }
                }
            }
            catch (LegacyJsonPathException ex) when (ex.Kind == LegacyJsonPathErrorKind.Evaluation)
            {
                evaluationFailure = ex;
            }
            catch (OperationCanceledException) when (budgeted && !cancellationToken.IsCancellationRequested && executionToken.IsCancellationRequested)
            {
                timedOut = true;
            }
        }
        finally
        {
            metricClock.Stop();
            // The worker is drained on every exit path, so its ownership is either confirmed by
            // an observed exit or reported as unconfirmed. Every wait here is bounded.
            if (fileObservation is not null)
            {
                try { await fileObservation.DisposeAsync().ConfigureAwait(false); }
                finally { fileCleanupFailure = fileObservation.CleanupFailure; }
            }
        }
        cancellationToken.ThrowIfCancellationRequested();
        if (evaluationFailure is not null && fileCleanupFailure is null && LinuxFileObservationOwnership.Shared.UnresolvedReason is null)
            return LegacyRuntimeSmokeRuns.SelectionFailure(evaluationFailure, admission, started.ElapsedMilliseconds, Cleanup());
        if (timedOut) observed.Clear();
        var fileBudget = observed.Any(node => Text(node?["kind"]) == "file.json") ? new FileEvidenceBudget(observed, probes) : null;
        while (true)
        {
            var result = ProjectResult();
            var fits = fileBudget?.HasValues != true || BoundedBytes(result, MaxEvidenceBytes) is not null;
            cancellationToken.ThrowIfCancellationRequested();
            if (budgeted && !timedOut && (executionToken.IsCancellationRequested || started.Elapsed >= TimeSpan.FromSeconds(5)))
            {
                timedOut = true;
                observed.Parent?.AsObject().Remove("after");
                observed.Clear();
                return ProjectResult();
            }
            if (fits) return result;
            // The exact envelope (including keys, escaped metadata and evidence refs) did
            // not fit. Reproject without rerunning a probe or losing cleanup information.
            observed.Parent?.AsObject().Remove("after");
            fileBudget!.BlockLargest(observed);
        }

        JsonObject ProjectResult()
        {
            JsonObject? selectedFailure = null;
            int failureRank = 0;
            foreach (var row in observed.OfType<JsonObject>())
            {
                int rank = Text(row["status"]) switch { "FAIL" => 3, "BLOCKED" => 2, "IMPASSE" => 1, "PASS" => 0, _ => 2 };
                if (rank > failureRank || row["outcome_unknown"]?.GetValue<bool>() == true)
                { failureRank = rank; selectedFailure = row; }
            }
            // An unowned-until-exit worker is a cleanup failure, not a passing run: it is reported
            // in the status, every cleanup block and the compact payload.
            string? workerReason = fileCleanupFailure ?? LinuxFileObservationOwnership.Shared.UnresolvedReason;
            string status = unknownEffect ? "IMPASSE" : workerReason is not null ? "FAIL"
                : timedOut ? "IMPASSE"
                : failureRank switch { 3 => "FAIL", 2 => "BLOCKED", 1 => "IMPASSE", _ => "PASS" };
            string reason = unknownEffect ? Text(selectedFailure?["reason"]) ?? "Evaluation outcome is unknown. Do not retry automatically."
                : workerReason is not null ? workerReason
                : timedOut ? TimeoutReason(effect)
                : status == "PASS" ? "transition passed" : Text(selectedFailure?["reason"]) ?? "transition failed";
            string caseReason = status == "PASS" ? "case passed" : reason;
            string resultReason = status == "PASS" ? "runtime smoke v2 scenario passed" : reason;
            var after = new JsonObject();
            var diff = new JsonObject();
            var refs = new JsonArray();
            for (int i = 0; i < observed.Count; i++)
            {
                var probe = (JsonObject)probes[i]!;
                var observation = (JsonObject)observed[i]!;
                string kind = Text(probe["kind"])!;
                string name = Text(probe["name"]) is string n && n.Length > 0 ? n : kind;
                string key = ProbeKey(probe);
                observation["path"] = key;
                JsonNode? value = observation["value"];
                after[key] = value?.DeepClone();
                if (value is not null) diff[key] = new JsonObject { ["from"] = null, ["to"] = value.DeepClone() };
                if (Text(observation["evidence_ref"]) is string evidence)
                    refs.Add(new JsonObject { ["case_id"] = item["id"]?.DeepClone(), ["phase"] = "after", ["probe"] = name, ["evidence_ref"] = evidence });
            }
            var metrics = Metrics((long)Math.Round(metricClock.Elapsed.TotalMilliseconds));
            var transitionResult = new JsonObject
            {
                ["id"] = transition["id"]?.DeepClone(),
                ["status"] = status,
                ["reason"] = reason,
                ["actions"] = actions.DeepClone(),
                ["metrics"] = metrics,
                ["before"] = new JsonObject(),
                ["after"] = after,
                ["diff"] = diff,
                ["probes"] = new JsonObject { ["before"] = new JsonArray(), ["after"] = observed }
            };
            if (settled) transitionResult["settle"] = new JsonObject { ["status"] = "PASS", ["idle_ms"] = idleMs };
            var caseCleanup = Cleanup();
            bool unconfirmedEffect = effect?.EvaluationDispatched == true && (timedOut || unknownEffect);
            if (unconfirmedEffect) MarkUnconfirmed(caseCleanup);
            if (workerReason is not null) MarkWorkerCleanupUnconfirmed(caseCleanup, workerReason);
            caseCleanup["case_id"] = Text(item["id"]) ?? "";
            var caseResult = new JsonObject
            {
                ["id"] = item["id"]?.DeepClone(),
                ["status"] = status,
                ["reason"] = caseReason,
                ["actions"] = actions.DeepClone(),
                ["transitions"] = new JsonArray(transitionResult),
                ["before"] = new JsonObject(),
                ["after"] = after.DeepClone(),
                ["diff"] = diff.DeepClone(),
                ["metrics"] = metrics.DeepClone(),
                ["failed_assertions"] = new JsonArray(),
                ["cleanup"] = caseCleanup
            };
            var cleanup = Cleanup();
            if (unconfirmedEffect) MarkUnconfirmed(cleanup);
            if (workerReason is not null) MarkWorkerCleanupUnconfirmed(cleanup, workerReason);
            cleanup["failed_case_cleanups"] = new JsonArray();
            long elapsed = started.ElapsedMilliseconds;
            var result = new JsonObject
            {
                ["status"] = status,
                ["reason"] = resultReason,
                ["elapsed_ms"] = elapsed,
                ["action_count"] = actions.Count,
                ["completed_steps"] = new JsonArray(),
                ["failed_assertions"] = new JsonArray(),
                ["cleanup"] = cleanup,
                ["evidence_refs"] = refs,
                ["generated_case_count"] = 0,
                ["cases"] = new JsonArray(caseResult),
                ["baseline"] = null,
                ["metrics_thresholds"] = null
            };
            foreach (string field in new[] { "accepted_schema_values", "accepted_top_level_keys_v2", "accepted_action_kinds", "accepted_probe_kinds", "accepted_probe_phases", "native_execution_subset" })
                if (admission.ContainsKey(field)) result[field] = admission[field]?.DeepClone();
            result["compact"] = new JsonObject
            {
                ["status"] = status,
                ["reason"] = resultReason,
                ["elapsed_ms"] = elapsed,
                ["action_count"] = actions.Count,
                ["generated_case_count"] = 0,
                ["case_count"] = 1,
                ["cleanup"] = Compact(cleanup),
                ["evidence_refs"] = Compact(refs)
            };
            cancellationToken.ThrowIfCancellationRequested();
            return result;
        }
    }

    /// <summary>
    /// Exact report bytes for a node, or null as soon as the running total passes <paramref name="limit"/>.
    /// No value is serialised to measure it: a string is measured with the same
    /// <see cref="JavaScriptEncoder"/> <see cref="Utf8JsonWriter"/> uses, and a number is measured
    /// from the spelling it was parsed with, so the walk stops before an oversized measurement
    /// can materialise it.
    /// </summary>
    private static long? BoundedBytes(JsonNode? node, long limit)
    {
        long total = 0;
        return Walk(node) is long bytes && total <= limit ? bytes : null;

        // Charges bytes already counted; false means the limit was passed at this point.
        bool Charge(long bytes)
        {
            total += bytes;
            return total <= limit;
        }

        // Each node charges exactly its own bytes, children included through their own calls, and
        // returns its exact size so a parent can add only the punctuation between children.
        long? Walk(JsonNode? value)
        {
            switch (value)
            {
                case null:
                    return Charge(4) ? 4 : null;
                case JsonObject obj:
                    {
                        if (obj.Count == 0) return Charge(2) ? 2 : null;
                        if (!Charge(1)) return null; // '{'
                        long size = 1;
                        bool first = true;
                        foreach (var pair in obj)
                        {
                            if (!first) { if (!Charge(1)) return null; size++; } // ','
                            first = false;
                            // A key can only be shorter than its UTF-8 form, so this refuses an
                            // impossible key before the encoder allocates for it.
                            if (total + pair.Key.Length > limit) return null;
                            long key = StringBytes(pair.Key) + 3; // "key":
                            if (!Charge(key)) return null;
                            size += key;
                            if (Walk(pair.Value) is not long child) return null;
                            size += child;
                        }
                        if (!Charge(1)) return null; // '}'
                        return size + 1;
                    }
                case JsonArray array:
                    {
                        if (array.Count == 0) return Charge(2) ? 2 : null;
                        if (!Charge(1)) return null; // '['
                        long size = 1;
                        for (int i = 0; i < array.Count; i++)
                        {
                            if (i != 0) { if (!Charge(1)) return null; size++; } // ','
                            if (Walk(array[i]) is not long child) return null;
                            size += child;
                        }
                        if (!Charge(1)) return null; // ']'
                        return size + 1;
                    }
                case JsonValue scalar:
                    {
                        long length;
                        if (scalar.TryGetValue<string>(out var text))
                        {
                            if (total + text.Length > limit) return null;
                            length = StringBytes(text) + 2;
                        }
                        // A number or literal keeps the spelling it was parsed with.
                        else if (scalar.TryGetValue<JsonElement>(out var element)) length = element.GetRawText().Length;
                        else length = Encoding.UTF8.GetByteCount(scalar.ToJsonString());
                        return Charge(length) ? length : null;
                    }
                default:
                    return null;
            }
        }
    }

    private static readonly JavaScriptEncoder WireEncoder = JavaScriptEncoder.Default;

    // The bytes one JSON string takes on the wire, without its quotes. Plain printable ASCII that
    // the default encoder never escapes is one byte per character, so it costs no encode buffer;
    // anything else is measured with the same encoder Utf8JsonWriter uses.
    private static long StringBytes(string text)
    {
        foreach (char c in text)
            if (c is < ' ' or > '~' || c is '"' or '\\' or '<' or '>' or '&' or '\'' or '+' or '`')
                return Encoding.UTF8.GetByteCount(WireEncoder.Encode(text));
        return text.Length;
    }

    private static string ProbeKey(JsonObject probe) => Text(probe["name"]) is { Length: > 0 } name
        ? Text(probe["kind"]) + "." + name : Text(probe["kind"])!;

    private sealed class FileEvidenceBudget
    {
        private readonly List<(long Bytes, int Index)> _files = [];

        internal FileEvidenceBudget(JsonArray observed, JsonArray probes)
        {
            // Shared names overwrite map projections; only unique keys guarantee four extra
            // copies. This lower bound rejects an impossible batch before constructing those maps.
            var keys = new HashSet<string>(StringComparer.Ordinal);
            var duplicates = new HashSet<string>(StringComparer.Ordinal);
            foreach (var probe in probes.OfType<JsonObject>())
            {
                var key = ProbeKey(probe);
                if (!keys.Add(key)) duplicates.Add(key);
            }
            long bytes = 0;
            for (int i = 0; i < observed.Count; ++i)
            {
                var row = observed[i]!.AsObject();
                if (Text(row["kind"]) != "file.json" || (row["value"] is null && row["expected"] is null)) continue;
                // A row at or over the whole budget is charged one byte above it: it is blocked
                // first, and the closure stops measuring before that row can be materialised.
                long? rowBytes = BoundedBytes(row, MaxEvidenceBytes);
                long cost = rowBytes ?? MaxEvidenceBytes + 1;
                if (row["value"] is { } value && !duplicates.Contains(ProbeKey(probes[i]!.AsObject())))
                {
                    long? valueBytes = BoundedBytes(value, MaxEvidenceBytes);
                    cost = rowBytes is null || valueBytes is null ? MaxEvidenceBytes + 1 : cost + 4 * valueBytes.Value;
                }
                bytes += cost;
                _files.Add((cost, i));
            }
            _files.Sort();
            while (bytes > MaxEvidenceBytes && _files.Count > 0) bytes -= BlockLargest(observed);
        }

        internal bool HasValues => _files.Count != 0;
        internal long BlockLargest(JsonArray observed)
        {
            var (cost, index) = _files[^1];
            _files.RemoveAt(_files.Count - 1);
            var row = observed[index]!.AsObject();
            row["observation_status"] = Text(row["status"]);
            row["status"] = "BLOCKED";
            row["reason"] = "The complete file.json evidence exceeds the native response budget; no partial value was returned.";
            row.Remove("value");
            row.Remove("expected");
            row.Remove("evidence_ref");
            return cost;
        }
    }

    private static async Task<JsonObject> ObserveAsync(JsonObject probe, LinuxFileObservationSession? fileObservation,
        CancellationToken cancellationToken)
    {
        string path = Text(probe["path"])!;
        string expression = Text(probe["jsonpath"])!;
        string name = Text(probe["name"]) is string n && n.Length > 0 ? n : "file.json";
        var result = new JsonObject { ["name"] = name, ["kind"] = "file.json", ["status"] = "FAIL", ["value"] = null, ["resolved_path"] = path };
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            byte[] content;
            string resolvedPath = path;
            if (OperatingSystem.IsWindows())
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
                await using var stream = new FileStream(path, FileMode.Open, FileAccess.Read,
                    FileShare.ReadWrite | FileShare.Delete, 8192, FileOptions.Asynchronous | FileOptions.SequentialScan);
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
                // The path lookup, the mount classification and the read happen in a child this
                // run owns, so a kernel-side block cannot outlive the deadline.
                if (fileObservation is null)
                    throw new LinuxFileObservationUnavailableException("The Linux file observation worker was not prepared for this run.");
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
                bool matchesExpected = Text(expected) is string text && text.StartsWith("contains:", StringComparison.Ordinal)
                    ? LegacyRuntimeSmokeV2.PyString(value).Contains(text[9..], StringComparison.Ordinal)
                    : Equal(value, expected);
                if (!matchesExpected) { result["status"] = "FAIL"; result["reason"] = "expected value did not match"; }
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
    private static bool Equal(JsonNode? left, JsonNode? right)
    {
        if (left is null || right is null) return left is null && right is null;
        if (left is JsonArray sequence && right is JsonArray other)
            return sequence.Count == other.Count && sequence.Select((item, i) => Equal(item, other[i])).All(equal => equal);
        if (left is JsonObject mapping && right is JsonObject comparison)
            return mapping.Count == comparison.Count && mapping.All(pair => comparison.TryGetPropertyValue(pair.Key, out var item) && Equal(pair.Value, item));
        if (left.GetValueKind() is JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False &&
            right.GetValueKind() is JsonValueKind.Number or JsonValueKind.True or JsonValueKind.False)
        {
            var l = left.AsValue();
            var r = right.AsValue();
            if (l.TryGetValue<long>(out var li) && r.TryGetValue<long>(out var ri)) return li == ri;
            var a = Number(l);
            var b = Number(r);
            if (a.Integer is null && b.Integer is null) return a.Float == b.Float;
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

    internal static JsonNode? Compact(JsonNode? value)
    {
        if (value is JsonObject obj)
        {
            var result = new JsonObject();
            var omitted = new JsonArray();
            foreach (var item in obj)
            {
                if (Text(item.Value) is string text && text.EnumerateRunes().Count() is var length && length > 240)
                {
                    result[item.Key + "_length"] = length;
                    omitted.Add(item.Key);
                }
                else result[item.Key] = Compact(item.Value);
            }
            if (omitted.Count > 0) result["omitted_fields"] = omitted;
            return result;
        }
        if (value is JsonArray array)
        {
            var result = new JsonArray();
            foreach (var item in array.Take(8)) result.Add(Compact(item));
            if (array.Count > 8) result.Add(new JsonObject { ["omitted_count"] = array.Count - 8 });
            return result;
        }
        if (Text(value) is string scalar && scalar.EnumerateRunes().Count() is var count && count > 240)
            return new JsonObject { ["text_length"] = count };
        return value?.DeepClone();
    }

    private static string TimeoutReason(LegacyRuntimeSmokeEffect? effect) => effect?.EvaluationDispatched == true
        ? "elapsed time budget exhausted; evaluation may have executed. Do not retry automatically."
        : "elapsed time budget exhausted";

    private static void MarkUnconfirmed(JsonObject cleanup)
    {
        cleanup["status"] = "FAIL";
        cleanup["failures"] = new JsonArray("evaluation outcome is unconfirmed");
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


    private static JsonObject Metrics(long latency) => new()
    {
        ["action_latency_ms"] = latency,
        ["working_set_delta_mb"] = null,
        ["private_bytes_delta_mb"] = null,
        ["partial"] = true,
        ["field_status"] = new JsonObject
        {
            ["action_latency_ms"] = new JsonObject { ["status"] = "PASS" },
            ["working_set_delta_mb"] = new JsonObject { ["status"] = "BLOCKED", ["reason"] = "target process metrics not observed" },
            ["private_bytes_delta_mb"] = new JsonObject { ["status"] = "BLOCKED", ["reason"] = "target process metrics not observed" }
        }
    };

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
    private static bool IntegerEquals(JsonNode? node, int expected) => node is JsonValue value && value.TryGetValue<int>(out int actual) && actual == expected;
    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
