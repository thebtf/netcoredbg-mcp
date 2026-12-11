using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacySmokeMediaPolicy
{
    private LegacySmokeMediaPolicy(List<string> sources) => RequiredSources = sources.AsReadOnly();

    internal IReadOnlyList<string> RequiredSources { get; }

    internal static LegacySmokeMediaPolicy? Parse(JsonNode? correlation, string prefix, ICollection<string> errors)
    {
        if (correlation is null) return null;
        string path = $"{prefix}.correlation";
        if (correlation is not JsonObject policy)
        {
            errors.Add($"{path} must be an object");
            return null;
        }

        int initialErrors = errors.Count;
        var unsupported = policy.Select(property => property.Key)
            .Where(key => key is not ("scope" or "required_sources"))
            .Order(StringComparer.Ordinal).ToArray();
        if (unsupported.Length > 0)
            errors.Add($"{path} has unsupported fields: [{string.Join(", ", unsupported.Select(key => $"'{key}'"))}]");
        if (LegacySmokeMediaCorrelation.Text(policy["scope"]) != LegacySmokeMediaCorrelation.Scope)
            errors.Add($"{path}.scope must be {LegacySmokeMediaCorrelation.Scope}");
        if (policy["required_sources"] is not JsonArray { Count: > 0 } declaredSources)
        {
            errors.Add($"{path}.required_sources must be a non-empty list");
            return null;
        }

        var sources = new List<string>(declaredSources.Count);
        var seen = new HashSet<string>(StringComparer.Ordinal);
        for (int index = 0; index < declaredSources.Count; index++)
        {
            string? source = LegacySmokeMediaCorrelation.Text(declaredSources[index]);
            if (string.IsNullOrWhiteSpace(source))
                errors.Add($"{path}.required_sources[{index}] must be a non-empty string");
            else if (!seen.Add(source))
                errors.Add($"{path}.required_sources[{index}] duplicates earlier source: {source}");
            else
                sources.Add(source);
        }
        return errors.Count == initialErrors ? new LegacySmokeMediaPolicy(sources) : null;
    }
}

// Created by the transition owner and source adapters from their local observations, never from a plan.
internal sealed record LegacySmokeMediaOrigin(long Generation, string SessionId, int ProcessId, ulong ProcessBirth,
    string RunId, string CaseId, string TransitionId, int TransitionIndex, string ActionId, string ActionKind)
{
    internal bool IsBound => Generation > 0 && ProcessId > 0 && ProcessBirth > 0 && TransitionIndex >= 0 &&
        !string.IsNullOrWhiteSpace(SessionId) && !string.IsNullOrWhiteSpace(RunId) &&
        !string.IsNullOrWhiteSpace(CaseId) && !string.IsNullOrWhiteSpace(TransitionId) &&
        !string.IsNullOrWhiteSpace(ActionId) && !string.IsNullOrWhiteSpace(ActionKind);

    internal bool CollidesWithPublicValue(string value) =>
        value == SessionId || value == RunId || value == CaseId || value == TransitionId ||
        value == ActionId || value == ActionKind ||
        value == ProcessId.ToString(CultureInfo.InvariantCulture) ||
        value == TransitionIndex.ToString(CultureInfo.InvariantCulture);
}

internal sealed record LegacySmokeMediaIdentity(string EngineSha256, string InstanceSha256)
{
    internal JsonObject Project() => new()
    {
        ["media_engine_sha256"] = EngineSha256,
        ["media_instance_sha256"] = InstanceSha256,
    };
}

internal sealed record LegacySmokeMediaSample(string Source, LegacySmokeMediaOrigin? Origin,
    LegacySmokeMediaIdentity? Identity, string? Reason);

internal static class LegacySmokeMediaCorrelation
{
    internal const string Schema = "netcoredbg.runtime_smoke.correlation.v1";
    internal const string Scope = "media_instance";
    private const string NotComparable = "NOT_COMPARABLE";

    internal static LegacySmokeMediaSample Observe(string source, LegacySmokeMediaOrigin? origin,
        string? engine, string? instance, bool admitted, LegacySmokeMediaRedactor redactor) =>
        ObserveCore(source, origin, engine, instance, admitted ? null : "sample is not eligible for correlation", redactor);

    internal static LegacySmokeMediaSample ObserveRaw(string source, LegacySmokeMediaOrigin? origin,
        JsonNode? correlation, bool admitted, LegacySmokeMediaRedactor redactor)
    {
        var raw = correlation as JsonObject;
        string? refusal = !admitted ? "sample is not eligible for correlation"
            : raw is null ? "product media identity was not observed"
            : Text(raw["schema"]) != Schema ? $"correlation.schema must be {Schema}"
            : null;
        return ObserveCore(source, origin, Text(raw?["media_engine_id"]), Text(raw?["media_instance_id"]), refusal, redactor);
    }

    private static LegacySmokeMediaSample ObserveCore(string source, LegacySmokeMediaOrigin? origin,
        string? engine, string? instance, string? refusal, LegacySmokeMediaRedactor redactor)
    {
        engine = engine?.Trim();
        instance = instance?.Trim();
        redactor.ObserveIdentity(engine, instance);
        if (refusal is not null)
            return new(source, origin, null, refusal);
        if (engine is not { Length: > 0 } || instance is not { Length: > 0 })
            return new(source, origin, null, "media_engine_id and media_instance_id are required");
        if (engine == source || instance == source || origin?.CollidesWithPublicValue(engine) == true ||
            origin?.CollidesWithPublicValue(instance) == true)
            return new(source, origin, null, "media identity collides with emitted provenance");
        return new(source, origin, new LegacySmokeMediaIdentity(Digest(engine), Digest(instance)), null);
    }

    internal static LegacySmokeMediaSample ObserveDapValues(string source, LegacySmokeMediaOrigin? origin,
        string? engine, string? instance, bool admitted, LegacySmokeMediaRedactor redactor) =>
        Observe(source, origin, DecodeDapString(engine), DecodeDapString(instance), admitted, redactor);

    internal static LegacySmokeMediaSample ObserveDapComposite(string source, LegacySmokeMediaOrigin? origin,
        string? composite, string separator, bool admitted, LegacySmokeMediaRedactor redactor)
    {
        string? decoded = DecodeDapString(composite);
        int separatorIndex = separator.Length > 0 ? decoded?.IndexOf(separator, StringComparison.Ordinal) ?? -1 : -1;
        return separatorIndex >= 0
            ? Observe(source, origin, decoded![..separatorIndex], decoded[(separatorIndex + separator.Length)..], admitted, redactor)
            : Observe(source, origin, null, null, admitted, redactor);
    }

    internal static JsonObject Project(LegacySmokeMediaSample sample, LegacySmokeMediaRedactor redactor, int? thread, int? frame)
    {
        JsonObject? provenance = null;
        if (sample.Origin is { } origin)
        {
            static string? Label(string? value, LegacySmokeMediaRedactor filter) => value is null ? null : filter.RedactLabel(value);
            provenance = new JsonObject
            {
                ["session_id"] = Label(origin.SessionId, redactor),
                ["debuggee"] = new JsonObject
                {
                    ["pid"] = origin.ProcessId, ["sequence"] = null,
                    ["generation"] = $"{origin.Generation.ToString(CultureInfo.InvariantCulture)}:{origin.ProcessBirth.ToString(CultureInfo.InvariantCulture)}",
                },
                ["run"] = new JsonObject
                {
                    ["id"] = Label(origin.RunId, redactor), ["case_id"] = Label(origin.CaseId, redactor),
                    ["transition_id"] = Label(origin.TransitionId, redactor), ["transition_index"] = origin.TransitionIndex,
                    ["action"] = new JsonObject { ["id"] = Label(origin.ActionId, redactor), ["kind"] = Label(origin.ActionKind, redactor) },
                },
                ["thread_id"] = thread, ["frame_id"] = frame,
            };
        }
        var envelope = new JsonObject
        {
            ["schema"] = Schema, ["status"] = sample.Identity is null ? NotComparable : "OBSERVED",
            ["provenance"] = provenance, ["media_identity"] = sample.Identity?.Project(),
        };
        if (sample.Reason is { } reason) envelope["reason"] = reason;
        return envelope;
    }

    internal static JsonObject? Compare(LegacySmokeMediaPolicy? policy, LegacySmokeMediaOrigin? expectedOrigin,
        IEnumerable<LegacySmokeMediaSample> samples, LegacySmokeMediaRedactor redactor)
    {
        if (policy is null) return null;

        var selected = new Dictionary<string, (LegacySmokeMediaSample First, bool Ambiguous)>(StringComparer.Ordinal);
        var required = new HashSet<string>(policy.RequiredSources, StringComparer.Ordinal);
        foreach (var sample in samples)
        {
            if (required.Contains(sample.Source) && !selected.TryAdd(sample.Source, (sample, false)))
                selected[sample.Source] = (selected[sample.Source].First, true);
        }

        var missing = new JsonArray();
        var invalid = new JsonArray();
        var ambiguous = new JsonArray();
        LegacySmokeMediaIdentity? identity = null;
        bool equal = expectedOrigin is { IsBound: true };
        foreach (string source in policy.RequiredSources)
        {
            if (!selected.TryGetValue(source, out var entry))
                missing.Add(redactor.RedactLabel(source));
            else if (entry.Ambiguous)
                ambiguous.Add(redactor.RedactLabel(source));
            else if (entry.First.Identity is not { } observed)
                invalid.Add(redactor.RedactLabel(source));
            else
            {
                identity ??= observed;
                equal &= entry.First.Origin == expectedOrigin && observed == identity;
            }
        }

        bool unavailable = missing.Count != 0 || invalid.Count != 0 || ambiguous.Count != 0;
        bool comparable = !unavailable && equal;
        var envelope = new JsonObject
        {
            ["schema"] = Schema,
            ["scope"] = Scope,
            ["status"] = comparable ? "PASS" : "BLOCKED",
            ["comparison"] = comparable ? "SAME_MEDIA_INSTANCE" : NotComparable,
        };
        if (comparable)
            envelope["identity"] = identity!.Project();
        else
            envelope["reason"] = unavailable ? "required correlation identity is unavailable" : "correlation tuples are unequal";

        var sources = new JsonArray();
        foreach (string source in policy.RequiredSources)
            sources.Add(redactor.RedactLabel(source));
        envelope["sources"] = sources;
        if (missing.Count > 0) envelope["missing_sources"] = missing;
        if (invalid.Count > 0) envelope["invalid_sources"] = invalid;
        if (ambiguous.Count > 0) envelope["ambiguous_sources"] = ambiguous;
        return envelope;
    }

    internal static string? Text(JsonNode? node) =>
        node is JsonValue scalar && scalar.TryGetValue<string>(out var text) ? text : null;

    private static string Digest(string value) => Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(value))).ToLowerInvariant();

    internal static string? DecodeDapString(string? value)
    {
        if (value?.Trim() is not { Length: >= 2 } trimmed || trimmed[0] != '"' || trimmed[^1] != '"')
            return value;
        try { return JsonSerializer.Deserialize<string>(trimmed); }
        catch (JsonException) { return value; }
    }
}

/// <summary>Removes observed media identities before evidence leaves the run that observed them.</summary>
public sealed class LegacySmokeMediaRedactor
{
    internal const string Replacement = "<redacted correlation identity>";
    private readonly object _sync = new();
    private readonly HashSet<string> _values = new(StringComparer.Ordinal);
    private Regex? _pattern;

    internal void ObserveIdentity(string? engine, string? instance)
    {
        lock (_sync)
        {
            bool addedEngine = engine is { Length: > 0 } && _values.Add(engine);
            bool addedInstance = instance is { Length: > 0 } && _values.Add(instance);
            if (addedEngine || addedInstance) _pattern = null;
        }
    }

    /// <summary>Redacts whole-token identity literals in one public label.</summary>
    public string RedactLabel(string value) => Pattern()?.Replace(value, Replacement) ?? value;

    /// <summary>Returns a sanitized copy of unprojected arbitrary JSON evidence.</summary>
    public JsonNode? RedactPublicJson(JsonNode? value, bool redactConditionValues = false) =>
        Redact(value, Pattern(), redactConditionValues, resultRecord: false);

    /// <summary>Sanitizes a trusted result record before adding its separately projected correlation envelope.</summary>
    public JsonObject RedactResultRecord(JsonObject value, bool redactConditionValues = false) =>
        (JsonObject)Redact(value, Pattern(), redactConditionValues, resultRecord: true)!;

    internal static JsonObject StreamDiagnostic(JsonObject row)
    {
        var progress = new JsonObject
        {
            ["kind"] = "app_diagnostics",
            ["case_index"] = row["case_index"]!.GetValue<int>(),
            ["transition_index"] = row["transition_index"]!.GetValue<int>(),
            ["probe_index"] = row["probe_index"]!.GetValue<int>(),
            ["phase"] = row["phase"]!.GetValue<string>(),
            ["status"] = row["status"]?.DeepClone(),
            ["reason"] = LegacySmokeMediaCorrelation.Text(row["status"]) == "RUNNING"
                ? "waiting for app_diagnostics" : "app_diagnostics observation completed",
        };
        if (row["progress"] is JsonObject acquisition)
        {
            string? field = LegacySmokeMediaCorrelation.Text(acquisition["field"]);
            progress["progress"] = new JsonObject
            {
                ["field"] = field is "wait_json" or "poll" ? field : "acquisition",
                ["metadata"] = new JsonObject(),
            };
        }
        return progress;
    }

    internal static JsonObject StreamTrace(JsonObject page)
    {
        if (page["entries"] is JsonArray rows)
            foreach (var row in rows.OfType<JsonObject>())
            {
                if (row.ContainsKey("file")) row["file"] = Replacement;
                if (row.ContainsKey("expression")) row["expression"] = Replacement;
                if (row.ContainsKey("value")) row["value"] = Replacement;
            }
        return page;
    }

    internal void ObserveRawIdentity(JsonObject? raw) => ObserveIdentity(
        LegacySmokeMediaCorrelation.Text(raw?["media_engine_id"])?.Trim(),
        LegacySmokeMediaCorrelation.Text(raw?["media_instance_id"])?.Trim());

    internal JsonObject RedactRun(JsonObject run) => (JsonObject)Redact(run, Pattern(), false, resultRecord: true, protocol: true)!;

    private Regex? Pattern()
    {
        lock (_sync) return CompilePattern();
    }

    private Regex? CompilePattern()
    {
        if (_values.Count == 0) return null;
        if (_pattern is not null) return _pattern;
        var variants = new HashSet<string>(_values, StringComparer.Ordinal);
        foreach (string value in _values)
        {
            variants.Add(JsonEscape(value, ascii: false));
            variants.Add(JsonEscape(value, ascii: true));
            variants.Add(JsonEncodedText.Encode(value).ToString());
        }
        string alternatives = string.Join('|', variants.OrderByDescending(value => value.Length).Select(Regex.Escape));
        return _pattern = new Regex($"(?<![A-Za-z0-9_])(?:{alternatives})(?![A-Za-z0-9_])", RegexOptions.CultureInvariant);
    }

    private static string JsonEscape(string value, bool ascii)
    {
        var escaped = new StringBuilder(value.Length);
        foreach (char ch in value)
        {
            string? fragment = ch switch
            {
                '"' => "\\\"", '\\' => "\\\\", '\b' => "\\b", '\f' => "\\f",
                '\n' => "\\n", '\r' => "\\r", '\t' => "\\t",
                < ' ' => "\\u" + ((int)ch).ToString("x4", CultureInfo.InvariantCulture),
                >= '\u007f' when ascii => "\\u" + ((int)ch).ToString("x4", CultureInfo.InvariantCulture),
                _ => null,
            };
            if (fragment is null) escaped.Append(ch);
            else escaped.Append(fragment);
        }
        return escaped.ToString();
    }

    private static JsonNode? Redact(JsonNode? value, Regex? pattern, bool redactConditionValues, bool resultRecord, bool protocol = false)
    {
        if (value is JsonObject mapping)
        {
            string? path = LegacySmokeMediaCorrelation.Text(mapping["jsonpath"]);
            bool condition = path is not null && (redactConditionValues ||
                path.Contains("media_engine_id", StringComparison.Ordinal) || path.Contains("media_instance_id", StringComparison.Ordinal));
            var output = new JsonObject();
            JsonArray? redactedFields = null;
            if (condition && (mapping.ContainsKey("expected") || mapping.ContainsKey("value")))
            {
                redactedFields = new JsonArray();
                if (mapping.ContainsKey("expected")) redactedFields.Add("expected");
                if (mapping.ContainsKey("value")) redactedFields.Add("value");
            }
            Dictionary<string, int>? suffixes = null;
            foreach ((string key, JsonNode? item) in mapping)
            {
                if (IsRawIdentity(key, item) || condition && key is ("expected" or "value")) continue;
                string outputKey = resultRecord && IsResultKey(key) || protocol && IsProtocolKey(key) ? key : Replace(pattern, key);
                outputKey = UniqueKey(outputKey, key, mapping, output, ref suffixes,
                    reserved: outputKey == "redacted_fields" && redactedFields is not null);
                bool stable = (resultRecord || protocol) && key is ("kind" or "status" or "route" or "schema" or "scope" or "comparison");
                bool structure = protocol && key is not ("value" or "actual" or "expected" or "before" or "after" or "diff" or "fields");
                output.Add(outputKey, stable && item is JsonValue ? item.DeepClone()
                    : Redact(item, pattern, redactConditionValues, resultRecord: false, protocol: structure));
            }
            if (redactedFields is not null) output.Add("redacted_fields", redactedFields);
            return output;
        }
        if (value is JsonArray array)
        {
            var output = new JsonArray();
            foreach (var item in array)
                output.Add(Redact(item, pattern, redactConditionValues, resultRecord: false, protocol: protocol));
            return output;
        }
        return pattern is not null && LegacySmokeMediaCorrelation.Text(value) is { } text
            ? JsonValue.Create(pattern.Replace(text, Replacement)) : value?.DeepClone();
    }

    private static string Replace(Regex? pattern, string value) => pattern?.Replace(value, Replacement) ?? value;

    private static bool IsRawIdentity(string key, JsonNode? value) => key is "media_engine_id" or "media_instance_id" ||
        key == "correlation" && value is JsonObject candidate &&
        (LegacySmokeMediaCorrelation.Text(candidate["schema"]) == LegacySmokeMediaCorrelation.Schema && !candidate.ContainsKey("status") ||
         candidate.ContainsKey("media_engine_id") && candidate.ContainsKey("media_instance_id"));

    private static bool IsProtocolKey(string key) => key is "kind" or "status" or "route" or "schema" or "scope" or "comparison" or
        "id" or "case_id" or "session_id" or "transition_id" or "transition_index" or "action" or "actions" or "cases" or
        "transitions" or "probes" or "before" or "after" or "diff" or "compact" or "cleanup" or "reason" or "result" or
        "evidence_refs" or "evidence_ref" or "name" or "expected" or "value" or "correlation" or "correlations" or
        "correlation_source" or "sources" or "identity" or "media_identity" or "provenance" or "run" or "debuggee" or
        "attempted" or "failures" or "failed_case_cleanups" or "tracepoints_removed" or "isolated_profiles_torn_down" or
        "debug_stop" or "process_registry_after" or "pending_file_worker" or
        "thread_id" or "frame_id" or "media_engine_sha256" or "media_instance_sha256" or "receipt" or "sequence";

    private static bool IsResultKey(string key) => key is "name" or "kind" or "status" or "value" or "expected" or
        "reason" or "result" or "selector" or "duration_ms" or "route" or "blocked" or "evidence_ref" or "correlation_source";

    private static string UniqueKey(string key, string original, JsonObject input, JsonObject output,
        ref Dictionary<string, int>? suffixes, bool reserved)
    {
        if (!reserved && !output.ContainsKey(key) && (original == key || !input.ContainsKey(key))) return key;
        suffixes ??= new Dictionary<string, int>(StringComparer.Ordinal);
        if (!suffixes.TryGetValue(key, out int suffix)) suffix = 2;
        string candidate;
        do { candidate = $"{key}#{suffix++}"; }
        while (input.ContainsKey(candidate) || output.ContainsKey(candidate));
        suffixes[key] = suffix;
        return candidate;
    }
}
