using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacySmokeAppDiagnostics
{
    private const string Kind = "app_diagnostics";
    private const string Schema = "netcoredbg.runtime_smoke.diagnostics.v1";
    private const int MaximumBytes = 16 * 1024 * 1024;

    internal static string? Unsupported(JsonObject probe)
    {
        if (!OperatingSystem.IsWindows() && !LinuxRegularJsonFile.Supported) return "native diagnostic files require Windows or 64-bit Linux";
        if (probe["wait_json"] is not JsonObject wait || probe["poll"] is not null || wait["pattern"] is not null)
            return "native app_diagnostics requires one explicit wait_json file";
        if (wait.Any(item => item.Key is not ("path" or "condition" or "timeout_ms" or "poll_interval_ms")) ||
            probe.Any(item => item.Key is not ("kind" or "phase" or "phases" or "name" or "schema" or "app" or "process" or "workspace"
                or "loaded_sources" or "sources" or "modules" or "status" or "observations" or "limits" or "redaction" or "wait_json")))
            return "unsupported app_diagnostics field";
        if (Text(wait["path"]) is not { Length: > 0 and <= 4096 }) return "diagnostic JSON path must be bounded";
        if (wait["condition"] is JsonObject condition && Text(condition["jsonpath"]) is not { Length: > 0 and <= LegacyJsonPath.MaxExpressionLength })
            return "diagnostic JSONPath must be bounded";
        foreach (string field in new[] { "timeout_ms", "poll_interval_ms" })
            if (wait.ContainsKey(field) && (wait[field] is not JsonValue value || !value.TryGetValue<int>(out _)))
                return $"app_diagnostics.wait_json.{field} must be a bounded integer";
        return null;
    }

    internal static async Task<JsonObject> ObserveAsync(JsonObject probe, string? project,
        Func<LegacyDebugFreshness.Arguments, CancellationToken, Task<JsonObject>> freshnessObserver, CancellationToken token)
    {
        var wait = probe["wait_json"]!.AsObject();
        var lookup = await ReadAsync(wait, project, token).ConfigureAwait(false);
        var declaration = probe;
        JsonObject? freshness = null;
        bool invalid = false;
        List<string>? errors = null;
        if (lookup.Payload is { } payload)
        {
            declaration = Merge(probe, payload);
            errors = [];
            LegacyRuntimeSmokeValidation.ValidateDiagnostic(declaration, Kind, errors);
            if (declaration["artifacts"] is not null) errors.Add("artifact freshness paths are not supported by native app_diagnostics");
            if (!LegacyDebugFreshness.TryParse(FreshnessInputs(declaration), out var expected)) errors.Add("invalid diagnostic freshness expectation");
            invalid = errors.Count > 0;
            if (!invalid && (expected.ProcessId is not null || expected.ProcessName is not null || expected.Workspace is not null ||
                expected.Sources.Length != 0 || expected.Modules.Length != 0 || expected.RequireActive))
                freshness = await freshnessObserver(expected, token).ConfigureAwait(false);
        }

        var app = (invalid ? probe : declaration)["app"]!.AsObject();
        string name = Text(app["name"]) is { Length: > 0 } appName ? appName : "app";
        string reference = $"diagnostic:{Kind}:{name}";
        bool acquired = lookup.Payload is not null;
        string status = acquired && !invalid ? Text(declaration["status"]) ?? "PASS" : "BLOCKED";
        bool freshnessMismatch = status == "PASS" && Text(freshness?["status"]) == "FAIL";
        if (freshnessMismatch) status = "FAIL";
        string? reason = invalid ? "invalid app_diagnostics diagnostic" : !acquired ? Text(lookup.Evidence["reason"]) : status switch
        {
            "BLOCKED" => "app diagnostics reported BLOCKED",
            "FAIL" when freshnessMismatch => "app diagnostics freshness mismatch",
            "FAIL" => "app diagnostics reported FAIL",
            _ => null
        };
        var result = new JsonObject
        {
            ["name"] = Text(probe["name"]) is { Length: > 0 } label ? label : Kind,
            ["kind"] = Kind, ["status"] = status,
        };
        if (reason is not null) result["reason"] = reason;
        if (invalid)
        {
            result["value"] = null;
            var errorsValue = new JsonArray(errors!.Select(message => (JsonNode?)JsonValue.Create(message)).ToArray());
            result["validation_errors"] = LegacyRuntimeSmokeFileRunner.Compact(errorsValue);
            result["requested"] = new JsonObject { ["kind"] = Kind, ["validation_errors"] = result["validation_errors"]?.DeepClone() };
            result["accepted"] = new JsonObject { ["schema"] = Schema, ["probe_kinds"] = new JsonArray(Kind) };
            result["next_step"] = "Fix the app_diagnostics payload before running it.";
            return result;
        }

        var observations = acquired ? declaration["observations"]!.AsArray() : new JsonArray();
        var limits = declaration["limits"]!.AsObject();
        var manifest = new JsonObject
        {
            ["id"] = "app_diagnostics.wait_json", ["kind"] = Kind, ["status"] = status, ["evidence_ref"] = reference,
            ["classification"] = acquired ? "APP_DIAGNOSTICS_OBSERVED" : reason switch
            {
                "diagnostic JSON not observed" => "APP_DIAGNOSTICS_MISSING",
                "diagnostic JSON is not readable" => "APP_DIAGNOSTICS_UNREADABLE",
                _ => "APP_DIAGNOSTICS_BLOCKED"
            },
            ["limits"] = limits.DeepClone(),
        };
        if ((Text(lookup.Evidence["matched_path"]) ?? Text(lookup.Evidence["path"])) is string artifact &&
            Path.HasExtension(artifact)) manifest["artifact_path"] = Path.IsPathFullyQualified(artifact)
                ? Path.GetFileName(artifact) : artifact.Replace('\\', '/');
        if (Text(lookup.Evidence["reason"]) is string sourceReason) manifest["reason"] = sourceReason;
        if (declaration["redaction"] is JsonObject redaction && redaction["omit_fields"] is JsonArray omit)
            manifest["redaction"] = new JsonObject { ["status"] = "PASS", ["omitted_count"] = omit.Count };
        if (freshness is not null) manifest["freshness"] = freshness.DeepClone();
        var value = new JsonObject
        {
            ["schema"] = Schema, ["app"] = app.DeepClone(), ["status"] = status,
            ["observation_count"] = observations.Count, ["observations"] = observations.DeepClone(),
            ["wait_json"] = lookup.Evidence, ["limits"] = limits.DeepClone(),
            ["manifest"] = new JsonObject { ["sources"] = new JsonArray(manifest) },
        };
        if (freshness is not null) value["freshness"] = freshness;
        var bounded = LegacyRuntimeSmokeFileRunner.BoundDiagnosticEvidence(value, limits);
        result["value"] = bounded;
        result["evidence_ref"] = reference;
        if (!acquired)
        {
            result["requested"] = bounded["wait_json"] is { } detail
                ? new JsonObject { ["wait_json"] = detail.DeepClone() }
                : new JsonObject { ["omitted_fields"] = new JsonArray("wait_json") };
            result["accepted"] = new JsonObject { ["source"] = "app_diagnostics.wait_json", ["poll"] = "app_diagnostics.poll", ["wait_json"] = "app_diagnostics.wait_json" };
            result["next_step"] = "Retry app_diagnostics.wait_json after the app writes the diagnostic artifact.";
        }
        else if (status == "BLOCKED" && observations.OfType<JsonObject>().FirstOrDefault(item => Text(item["status"]) == "BLOCKED") is { } blocked)
        {
            foreach (var field in new[] { "reason", "requested", "accepted", "next_step", "backend_result" })
                if (blocked.TryGetPropertyValue(field, out var detail))
                    result[field] = LegacyRuntimeSmokeFileRunner.Compact(detail, omitTrees: true);
        }
        return result;
    }

    private static async Task<(JsonObject? Payload, JsonObject Evidence)> ReadAsync(JsonObject wait, string? project, CancellationToken token)
    {
        string raw = Text(wait["path"])!;
        int timeout = (int?)wait["timeout_ms"] ?? 0;
        int interval = Math.Max(1, (int?)wait["poll_interval_ms"] ?? 50);
        var evidence = new JsonObject { ["path"] = raw, ["observed"] = false, ["polls"] = 0, ["timeout_ms"] = timeout };
        string path;
        try { path = Path.GetFullPath(raw); }
        catch (Exception exception) when (exception is ArgumentException or IOException or NotSupportedException)
        { evidence["reason"] = "diagnostic JSON path is invalid"; return (null, evidence); }
        using var root = project is null ? null : PinnedFrameSourceRoot.TryOpen(project);
        if (root is null)
        {
            evidence["reason"] = "diagnostic JSON path is invalid";
            evidence["validation_error"] = "The current project root is not available for a scoped read.";
            return (null, evidence);
        }
        var started = Stopwatch.GetTimestamp();
        int polls = 0;
        while (true)
        {
            token.ThrowIfCancellationRequested();
            evidence["polls"] = ++polls;
            try
            {
                using var file = root.OpenFile(path, MaximumBytes);
                evidence["matched_path"] = path;
                long ticks = File.GetLastWriteTimeUtc(file.SafeFileHandle).Ticks - DateTime.UnixEpoch.Ticks;
                var nanoseconds = ((decimal)ticks * 100).ToString(CultureInfo.InvariantCulture);
                evidence["cursor"] = new JsonObject { ["name"] = Path.GetFileName(path), ["mtime_ns"] = JsonNode.Parse(nanoseconds) };
                long length = file.Length;
                if (length > MaximumBytes) throw new IOException("Diagnostic JSON exceeds the read limit.");
                var content = new byte[(int)length];
                await file.ReadExactlyAsync(content, token).ConfigureAwait(false);
                token.ThrowIfCancellationRequested();
                if (file.ReadByte() != -1) throw new IOException("Diagnostic JSON changed during the read.");
                if (LegacySmokeJson.Read(content) is not JsonObject payload)
                    evidence["reason"] = "diagnostic JSON must be an object";
                else if (!LegacySmokeJson.FitsWire(payload))
                    evidence["reason"] = "diagnostic JSON is not readable";
                else
                {
                    bool matched = true;
                    if (wait["condition"] is JsonObject condition)
                    {
                        var unsafeEvidence = new List<string>();
                        LegacyRuntimeSmokeValidation.ValidateDiagnosticEvidence(payload, Kind, unsafeEvidence);
                        if (unsafeEvidence.Count != 0)
                        {
                            evidence["reason"] = "diagnostic JSON contains fields that must be omitted";
                            return (null, evidence);
                        }
                        var projected = new JsonObject
                        {
                            ["jsonpath"] = condition["jsonpath"]!.DeepClone(), ["expected"] = condition["expected"]?.DeepClone(),
                        };
                        evidence["condition"] = projected;
                        evidence["candidate_observed"] = true;
                        try
                        {
                            var values = LegacyJsonPath.Select(Text(condition["jsonpath"])!, payload, token);
                            JsonNode? actual = values.Count switch { 0 => null, 1 => values[0], _ => new JsonArray(values.ToArray()) };
                            projected["value"] = actual;
                            projected["matched"] = matched = LegacyRuntimeSmokeFileRunner.DiagnosticConditionEquals(actual, condition["expected"]);
                        }
                        catch (LegacyJsonPathException exception) when (exception.Kind != LegacyJsonPathErrorKind.Evaluation)
                        {
                            projected["value"] = null;
                            projected["matched"] = false;
                            projected["terminal"] = true;
                            projected["error"] = $"condition jsonpath evaluation failed: {exception.Message}";
                            evidence["reason"] = "diagnostic JSON condition not satisfied";
                            return (null, evidence);
                        }
                    }
                    if (matched)
                    {
                        evidence["observed"] = true;
                        evidence.Remove("reason");
                        return (payload, evidence);
                    }
                    evidence["reason"] = "diagnostic JSON condition not satisfied";
                }
            }
            catch (ArgumentException)
            {
                evidence["reason"] = "diagnostic JSON path is invalid";
                return (null, evidence);
            }
            catch (Exception exception) when (exception is FileNotFoundException or DirectoryNotFoundException ||
                exception is IOException { InnerException: Win32Exception { NativeErrorCode: 2 or 3 } })
            {
                if (evidence["reason"] is null) evidence["reason"] = "diagnostic JSON not observed";
            }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or JsonException or System.Text.DecoderFallbackException)
            {
                evidence["reason"] = "diagnostic JSON is not readable";
            }
            int remaining = (int)Math.Max(0, timeout - Stopwatch.GetElapsedTime(started).TotalMilliseconds);
            if (remaining == 0) return (null, evidence);
            await Task.Delay(Math.Min(remaining, interval), token).ConfigureAwait(false);
        }
    }

    private static JsonObject Merge(JsonObject probe, JsonObject payload)
    {
        var merged = probe.DeepClone().AsObject();
        foreach (var (key, value) in payload)
        {
            if (key == "wait_json") continue;
            if ((key is "app" or "process" or "workspace") && merged[key] is JsonObject declared && value is JsonObject observed)
                foreach (var (field, fieldValue) in observed) declared[field] = fieldValue?.DeepClone();
            else
                merged[key] = value?.DeepClone();
        }
        return merged;
    }

    private static Dictionary<string, JsonElement> FreshnessInputs(JsonObject probe)
    {
        var app = probe["app"] as JsonObject;
        var process = probe["process"] as JsonObject;
        var workspace = probe["workspace"] as JsonObject;
        var modules = probe["modules"] as JsonObject;
        var result = new Dictionary<string, JsonElement>();
        Set("expected_process_id", app?["process_id"] ?? app?["expected_process_id"] ?? process?["process_id"] ?? process?["id"] ?? process?["expected_process_id"] ?? process?["expected_id"]);
        Set("expected_process_name", app?["process_name"] ?? app?["expected_process_name"] ?? process?["process_name"] ?? process?["name"] ?? process?["expected_process_name"] ?? process?["expected_name"]);
        Set("expected_workspace", workspace is null ? probe["workspace"] : workspace["path"] ?? workspace["expected"] ?? workspace["expected_path"] ?? workspace["root"]);
        Set("expected_sources", app?["expected_sources"] ?? probe["loaded_sources"] ?? probe["sources"] ?? workspace?["sources"]);
        Set("expected_modules", app?["expected_modules"] ?? (modules is null ? probe["modules"] : modules["expected"] ?? modules["paths"] ?? modules["names"] ?? modules["modules"]));
        Set("require_active_process", app?["require_active_process"] ?? process?["require_active_process"] ?? process?["require_active"]);
        return result;

        void Set(string key, JsonNode? value)
        {
            if (value is not null) result.Add(key, JsonSerializer.SerializeToElement(value));
        }
    }

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
