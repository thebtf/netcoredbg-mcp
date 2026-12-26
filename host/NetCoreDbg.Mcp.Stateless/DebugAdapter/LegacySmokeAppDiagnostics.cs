using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacySmokeAppDiagnostics
{
    private const string Kind = "app_diagnostics";
    private const string Schema = "netcoredbg.runtime_smoke.diagnostics.v1";
    private const int MaximumBytes = 16 * 1024 * 1024;
    private const string MissingMediaBoundary = "diagnostic file boundary is unavailable";
    private const string StaleMediaArtifact = "diagnostic JSON not observed after action boundary";

    private enum AcquisitionKind { Wait, Poll }

    private sealed record FileAcquisition(AcquisitionKind Kind, JsonObject Options)
    {
        internal string Field => Kind == AcquisitionKind.Wait ? "wait_json" : "poll";
    }

    private static FileAcquisition? FileSource(JsonObject probe) => probe["wait_json"] is JsonObject wait
        ? new(AcquisitionKind.Wait, wait) : probe["poll"] is JsonObject poll ? new(AcquisitionKind.Poll, poll) : null;

    internal static bool UsesScopedWorker(JsonObject probe) => LinuxFileObservationWire.Supported &&
        FileSource(probe) is { Kind: AcquisitionKind.Wait, Options: var options } && options["pattern"] is null;

    internal static string? Unsupported(JsonObject probe, bool allowLaunchSource = false, bool media = false)
    {
        var acquisition = FileSource(probe);
        if (probe["wait_json"] is not null && probe["poll"] is not null)
            return "native app_diagnostics requires at most one explicit source";
        if ((acquisition is not null || allowLaunchSource || probe["artifacts"] is not null) &&
            !OperatingSystem.IsWindows() && !LinuxRegularJsonFile.Supported)
        {
            if (!OperatingSystem.IsMacOS()) return "native diagnostic files require Windows or 64-bit Linux";
            if (!DarwinRegularJsonFile.Supported) return "Darwin diagnostic files require macOS 15.5 or later on x64 or arm64";
            if (!UsesScopedWorker(probe) || allowLaunchSource || media || probe["artifacts"] is not null)
                return "Darwin diagnostic files support only an explicit wait_json file without a pattern, launch source, media correlation or artifact checks";
        }
        if (probe.Any(item => item.Key is not ("kind" or "phase" or "phases" or "name" or "schema" or "app" or "process" or "workspace"
                or "loaded_sources" or "sources" or "modules" or "artifacts" or "status" or "observations" or "limits" or "redaction" or "wait_json" or "poll" or "correlation_source")))
            return "unsupported app_diagnostics field";
        if (probe.ContainsKey("correlation_source") && string.IsNullOrWhiteSpace(Text(probe["correlation_source"])))
            return "app_diagnostics.correlation_source must be a non-empty string";
        if (acquisition is null) return null;
        var source = acquisition.Options;
        if (source.Any(item => item.Key is not ("path" or "pattern" or "timeout_ms" or "poll_interval_ms") &&
            item.Key != (acquisition.Kind == AcquisitionKind.Wait ? "condition" : "since")))
            return "unsupported app_diagnostics field";
        if (Text(source["path"]) is not { Length: > 0 and <= 4096 }) return "diagnostic JSON path must be bounded";
        if (source["condition"] is JsonObject condition && Text(condition["jsonpath"]) is not { Length: > 0 and <= LegacyJsonPath.MaxExpressionLength })
            return "diagnostic JSONPath must be bounded";
        if (Text(source["pattern"]) is { } pattern)
        {
            if (pattern.Length > 256) return "diagnostic file-name pattern must be bounded";
            try { _ = DiagnosticPattern(pattern); }
            catch (Exception error) when (error is ArgumentException or NotSupportedException)
            { return "invalid diagnostic file-name pattern"; }
        }
        foreach (string field in new[] { "timeout_ms", "poll_interval_ms" })
            if (source.ContainsKey(field) && (source[field] is not JsonValue value || !value.TryGetValue<int>(out _)))
                return $"app_diagnostics.{acquisition.Field}.{field} must be a bounded integer";
        return null;
    }

    private const string DeclaredLaunchField = "_declared_diagnostic_launch";

    internal static JsonObject BindDeclaredLaunch(JsonObject probe, JsonObject contract)
    {
        if (probe["wait_json"] is not null || probe["poll"] is not null) return probe;
        var bound = probe.DeepClone().AsObject();
        bound[DeclaredLaunchField] = contract.DeepClone();
        return bound;
    }

    private static LaunchSource? DeclaredLaunch(JsonObject probe) => probe[DeclaredLaunchField] is JsonObject declaration
        ? new(declaration, Environment.CurrentDirectory, boundary: null, advertisedBoundary: null) : null;

    internal sealed class LaunchSource(JsonObject contract, string? workingDirectory, (decimal Modified, string Name)? boundary,
        (decimal Modified, string Name)? advertisedBoundary)
    {
        internal JsonObject Contract => contract;
        internal (JsonObject Probe, (decimal Modified, string Name)? DirectBoundary) Apply(JsonObject probe,
            PinnedFrameSourceRoot? root, CancellationToken token)
        {
            var evidence = contract["evidence"]!.AsObject();
            var since = boundary;
            bool directoryFallback = false;
            if (root is not null && workingDirectory is not null)
            {
                try
                {
                    var fullDirectory = Path.GetFullPath(Text(evidence["directory"])!, workingDirectory);
                    var fullFile = Path.GetFullPath(Text(evidence["path"])!, workingDirectory);
                    root.RequireDiagnosticPathWithinProject(fullDirectory);
                    root.RequireDiagnosticPathWithinProject(fullFile);
                    var advertised = Inspect(root, fullFile, advertisedBoundary, token);
                    if (advertised is { } file) since = file;
                    directoryFallback = advertised is null || Inspect(root, fullDirectory, since, token) is not null;
                }
                catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException)
                {
                    // Let the bounded file read report the path or access failure.
                }
            }
            var source = new JsonObject { ["path"] = evidence[directoryFallback ? "directory" : "path"]?.DeepClone(),
                ["timeout_ms"] = 0, ["poll_interval_ms"] = 50 };
            if (directoryFallback && since is { } cursor)
                source["since"] = Cursor(cursor);
            var bound = probe.DeepClone().AsObject();
            bound.Remove(DeclaredLaunchField);
            bound[directoryFallback ? "poll" : "wait_json"] = source;
            return (bound, directoryFallback ? null : advertisedBoundary);
        }

        internal JsonObject BindMediaFile(JsonObject probe)
        {
            var bound = probe.DeepClone().AsObject();
            bound.Remove(DeclaredLaunchField);
            bound["wait_json"] = new JsonObject
            {
                ["path"] = contract["evidence"]!["path"]?.DeepClone(), ["timeout_ms"] = 0, ["poll_interval_ms"] = 50,
            };
            return bound;
        }

        internal string? WorkingDirectory => workingDirectory;

        internal static JsonObject Cursor((decimal Modified, string Name) cursor) => new()
        {
            ["mtime_ns"] = cursor.Modified, ["name"] = cursor.Name,
        };
    }

    internal static LaunchSource PrepareLaunch(JsonObject contract, JsonObject launch, string project, CancellationToken token)
    {
        string cwd = Text(launch["cwd"]) is { Length: > 0 } workingDirectory ? Path.GetFullPath(workingDirectory)
            : Path.GetDirectoryName(Path.GetFullPath(Text(launch["program"])!))!;
        var evidence = contract["evidence"]!.AsObject();
        string directory = Path.GetFullPath(Text(evidence["directory"])!, cwd);
        string file = Path.GetFullPath(Text(evidence["path"])!, cwd);
        using var root = PinnedFrameSourceRoot.TryOpen(project) ?? throw new IOException("Diagnostic launch project root is not available.");
        root.RequireDiagnosticPathWithinProject(directory);
        root.RequireDiagnosticPathWithinProject(file);
        var boundary = Inspect(root, directory, null, token);
        // A declared file can be extensionless, so the directory's JSON cursor may not cover it.
        var advertisedBoundary = Inspect(root, file, boundary, token) ?? boundary;
        var copy = contract.DeepClone().AsObject();
        if (boundary is { } cursor) copy["_launch_boundary_since"] = LaunchSource.Cursor(cursor);
        var environment = launch["env"] as JsonObject;
        if (environment is null) launch["env"] = environment = new JsonObject();
        var names = contract["env_var_names"]!.AsObject();
        environment[Text(names["directory"])!] = evidence["directory"]?.DeepClone();
        environment[Text(names["path"])!] = evidence["path"]?.DeepClone();
        environment[Text(names["schema"])!] = Schema;
        return new(copy, cwd, boundary, advertisedBoundary);
    }

    private static (decimal Modified, string Name)? Inspect(PinnedFrameSourceRoot? root, string path,
        (decimal Modified, string Name)? since, CancellationToken token)
    {
        try
        {
            var found = root?.FindNewestDiagnostic(path, static name => name.EndsWith(".json", OperatingSystem.IsWindows()
                ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal), since, MaximumBytes, open: false, token);
            return found is { } selected ? (selected.Modified, Path.GetFileName(selected.Path)) : null;
        }
        catch (Exception failure) when (failure is FileNotFoundException or DirectoryNotFoundException ||
            failure is IOException { InnerException: Win32Exception { NativeErrorCode: 2 or 3 } }) { return null; }
    }

    private static int Compare((decimal Modified, string Name) left, (decimal Modified, string Name) right)
    {
        int time = left.Modified.CompareTo(right.Modified);
        return time != 0 ? time : PinnedFrameSourceRoot.CompareDiagnosticNames(left.Name, right.Name);
    }

    internal abstract record MediaBoundary
    {
        internal int? PublisherPid { get; init; }
        internal static MediaBoundary BeforeAction { get; } = new BeforeActionBoundary();

        private sealed record BeforeActionBoundary : MediaBoundary;
    }

    private sealed record MediaFileBoundary(string Path, string Directory, (ulong Device, ulong Low, ulong High) DirectoryIdentity,
        string Field, string? Pattern, IReadOnlySet<PinnedFrameSourceRoot.DiagnosticFileVersion> Versions) : MediaBoundary
    {
        internal bool ScansDirectory => Path == Directory;

        internal bool MatchesDirectory(PinnedFrameSourceRoot root) => root.ReadDiagnosticDirectoryIdentity(Directory) == DirectoryIdentity;

        internal bool IsNew(SafeFileHandle file) => !Versions.Contains(PinnedFrameSourceRoot.ReadDiagnosticFileVersion(file));
    }

    internal static MediaBoundary? PrepareMediaBoundary(JsonObject probe, string? project, LaunchSource? launch, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        if (project is null || !OperatingSystem.IsWindows() && !LinuxRegularJsonFile.Supported) return null;
        launch ??= DeclaredLaunch(probe);
        var acquisition = FileSource(probe);
        string? launchDirectory = null;
        if (acquisition is null && launch is not null)
        {
            acquisition = FileSource(launch.BindMediaFile(probe));
            launchDirectory = launch.WorkingDirectory;
        }
        if (acquisition is null) return null;
        using var root = PinnedFrameSourceRoot.TryOpen(project);
        if (root is null) return null;
        try
        {
            string path = Path.TrimEndingDirectorySeparator(ResolveFilePath(Text(acquisition.Options["path"])!, launchDirectory));
            root.RequireDiagnosticPathWithinProject(path);
            var matcher = FilePattern(acquisition);
            string directory = Path.GetDirectoryName(path)!;
            (ulong Device, ulong Low, ulong High) identity;
            if (matcher is null)
            {
                // A first publication can create its parent. Bind the nearest existing owned ancestor.
                while (true)
                {
                    try
                    {
                        identity = root.ReadDiagnosticDirectoryIdentity(directory);
                        break;
                    }
                    catch (Exception failure) when (MissingFile(failure))
                    {
                        var parent = Path.GetDirectoryName(directory);
                        if (parent is null) return null;
                        directory = parent;
                    }
                }
            }
            else
            {
                try
                {
                    identity = root.ReadDiagnosticDirectoryIdentity(path);
                    directory = path;
                }
                catch (Exception failure) when (MissingFile(failure) ||
                    failure is IOException { InnerException: Win32Exception { NativeErrorCode: 267 } })
                {
                    identity = root.ReadDiagnosticDirectoryIdentity(directory);
                }
            }
            var versions = new HashSet<PinnedFrameSourceRoot.DiagnosticFileVersion>();
            if (directory == path)
                _ = root.FindNewestDiagnostic(path, matcher!.IsMatch, null, MaximumBytes, open: false, token, CaptureVersion, identity);
            else
            {
                try
                {
                    using var file = root.OpenFile(path, MaximumBytes);
                    versions.Add(PinnedFrameSourceRoot.ReadDiagnosticFileVersion(file.SafeFileHandle));
                }
                catch (Exception failure) when (MissingFile(failure)) { }
            }
            var boundary = new MediaFileBoundary(path, directory, identity, acquisition.Field, matcher?.ToString(), versions);
            return boundary.MatchesDirectory(root) ? boundary : null;

            bool CaptureVersion(SafeFileHandle file)
            {
                versions.Add(PinnedFrameSourceRoot.ReadDiagnosticFileVersion(file));
                return false;
            }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException)
        {
            return null;
        }
    }

    internal static async Task<JsonObject> ObserveAsync(JsonObject probe, string? project,
        Func<LegacyDebugFreshness.Arguments, CancellationToken, Task<JsonObject>> freshnessObserver, CancellationToken token,
        LaunchSource? launch = null, Action<string, JsonObject>? progress = null,
        MediaBoundary? media = null, Action<JsonObject?, bool>? observeMedia = null,
        LinuxFileObservationSession? fileObservation = null)
    {
        bool selectedMedia = media is not null || observeMedia is not null;
        bool requireMediaBoundary = selectedMedia && media != MediaBoundary.BeforeAction;
        launch ??= DeclaredLaunch(probe);
        var acquisition = FileSource(probe);
        bool workerWait = !selectedMedia && UsesScopedWorker(probe);
        using var root = !workerWait && project is not null && (acquisition is not null || launch is not null || probe["artifacts"] is not null)
            ? PinnedFrameSourceRoot.TryOpen(project) : null;
        string? launchDirectory = null;
        (decimal Modified, string Name)? directBoundary = null;
        if (launch is not null && acquisition is null)
        {
            if (requireMediaBoundary) probe = launch.BindMediaFile(probe);
            else (probe, directBoundary) = launch.Apply(probe, root, token);
            acquisition = FileSource(probe);
            launchDirectory = launch.WorkingDirectory;
        }
        string sourceId = $"{Kind}.{acquisition?.Field ?? "observations"}";
        JsonObject? payload = null, acquisitionEvidence = null;
        if (acquisition is not null)
            (payload, acquisitionEvidence) = await ReadAsync(acquisition, root, launchDirectory, directBoundary, token, progress,
                selectedMedia, requireMediaBoundary, media as MediaFileBoundary, workerWait ? fileObservation : null, project).ConfigureAwait(false);
        if (selectedMedia && acquisitionEvidence is not null) acquisitionEvidence = ProjectMediaAcquisition(acquisitionEvidence);
        var declaration = payload is null ? probe : Merge(probe, payload, selectedMedia);
        bool reported = acquisition is null || payload is not null;
        JsonObject? freshness = null;
        bool invalid = false;
        List<string>? errors = null;
        if (reported)
        {
            errors = [];
            LegacyRuntimeSmokeValidation.ValidateDiagnostic(declaration, Kind, errors);
            if (!LegacyDebugFreshness.TryParse(FreshnessInputs(declaration), out var expected)) errors.Add("invalid diagnostic freshness expectation");
            if (workerWait && DarwinRegularJsonFile.Supported && expected.Artifacts.Length != 0) errors.Add("Darwin app_diagnostics does not support diagnostic artifact checks");
            invalid = errors.Count > 0;
            if (!invalid)
                freshness = await ObserveFreshnessAsync(expected, freshnessObserver, root, launchDirectory,
                    workerWait ? fileObservation : null, project, token).ConfigureAwait(false);
        }

        var rawCorrelation = payload?["correlation"] as JsonObject;
        bool admitted = media is MediaFileBoundary && payload is not null && !invalid && Text(freshness?["status"]) != "FAIL";
        var publisher = (payload?["process"] as JsonObject)?["process_id"] ?? (payload?["process"] as JsonObject)?["id"]
            ?? (payload?["app"] as JsonObject)?["process_id"];
        if (admitted && publisher is null && (media?.PublisherPid is not null || ProcessId(probe) is not null)) admitted = false;
        if (admitted && publisher is { } claimed)
        {
            var actual = (freshness?["process"] as JsonObject)?["process_id"];
            if (actual is null && JsonIntegerInput.TryRead(claimed, out long sourcePid) && sourcePid is > 0 and <= int.MaxValue)
            {
                var original = await freshnessObserver(new((int)sourcePid, null, null, [], [], [], true), token).ConfigureAwait(false);
                actual = original["process"]?["process_id"];
            }
            admitted = JsonIntegerInput.TryRead(claimed, out long claimedPid) && JsonIntegerInput.TryRead(actual, out long observedPid) &&
                claimedPid > 0 && observedPid == claimedPid && (media?.PublisherPid is not int owner || owner == claimedPid);
        }
        observeMedia?.Invoke(rawCorrelation, admitted);
        LegacySmokeMediaRedactor? mediaRedactor = null;
        if (selectedMedia)
        {
            mediaRedactor = new LegacySmokeMediaRedactor();
            LearnIdentity(mediaRedactor, probe["correlation"] as JsonObject);
            LearnIdentity(mediaRedactor, rawCorrelation);
        }

        var app = (invalid ? probe : declaration)["app"]!.AsObject();
        string name = Text(app["name"]) is { Length: > 0 } appName ? appName : "app";
        string reference = $"diagnostic:{Kind}:{name}";
        string status = reported && !invalid ? Text(declaration["status"]) ?? "PASS" : "BLOCKED";
        bool freshnessMismatch = status == "PASS" && Text(freshness?["status"]) == "FAIL";
        if (freshnessMismatch) status = "FAIL";
        string? reason = invalid ? "invalid app_diagnostics diagnostic" : !reported ? Text(acquisitionEvidence?["reason"]) : status switch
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
            return PublicResult();
        }

        var observations = reported ? declaration["observations"]!.AsArray() : new JsonArray();
        var limits = declaration["limits"]!.AsObject();
        var manifest = new JsonObject
        {
            ["id"] = sourceId, ["kind"] = Kind, ["status"] = status, ["evidence_ref"] = reference,
            ["classification"] = acquisition is null ? "APP_DIAGNOSTICS_REPORTED" : reported ? "APP_DIAGNOSTICS_OBSERVED" : reason switch
            {
                "diagnostic JSON not observed" => "APP_DIAGNOSTICS_MISSING",
                "diagnostic JSON not observed after since cursor" or StaleMediaArtifact => "APP_DIAGNOSTICS_STALE",
                "diagnostic JSON is not readable" => "APP_DIAGNOSTICS_UNREADABLE",
                _ => "APP_DIAGNOSTICS_BLOCKED"
            },
            ["limits"] = limits.DeepClone(),
        };
        string? artifact = Text(acquisitionEvidence?["matched_path"]);
        if (artifact is null && acquisition?.Kind == AcquisitionKind.Wait && acquisitionEvidence?["pattern"] is null)
            artifact = Text(acquisitionEvidence?["path"]);
        if (artifact is not null && Path.HasExtension(artifact))
            manifest["artifact_path"] = Path.IsPathFullyQualified(artifact) ? Path.GetFileName(artifact) : artifact.Replace('\\', '/');
        if (Text(acquisitionEvidence?["reason"]) is string sourceReason) manifest["reason"] = sourceReason;
        if (declaration["redaction"] is JsonObject redaction && redaction["omit_fields"] is JsonArray omit)
            manifest["redaction"] = new JsonObject { ["status"] = "PASS", ["omitted_count"] = omit.Count };
        if (freshness is not null) manifest["freshness"] = freshness.DeepClone();
        var value = new JsonObject
        {
            ["schema"] = Schema, ["app"] = app.DeepClone(), ["status"] = status,
            ["observation_count"] = observations.Count, ["observations"] = observations.DeepClone(),
        };
        if (acquisition is not null) value[acquisition.Field] = acquisitionEvidence;
        value["limits"] = limits.DeepClone();
        value["manifest"] = new JsonObject { ["sources"] = new JsonArray(manifest) };
        if (freshness is not null) value["freshness"] = freshness;
        var bounded = LegacyRuntimeSmokeFileRunner.BoundDiagnosticEvidence(value, limits);
        result["value"] = bounded;
        result["evidence_ref"] = reference;
        if (!reported && acquisition is not null)
        {
            string field = acquisition.Field;
            result["requested"] = bounded[field] is { } detail
                ? new JsonObject { [field] = detail.DeepClone() }
                : new JsonObject { ["omitted_fields"] = new JsonArray(field) };
            result["accepted"] = new JsonObject { ["source"] = sourceId, ["poll"] = "app_diagnostics.poll", ["wait_json"] = "app_diagnostics.wait_json" };
            result["next_step"] = $"Retry {sourceId} after the app writes the diagnostic artifact.";
        }
        else if (status == "BLOCKED" && observations.OfType<JsonObject>().FirstOrDefault(item => Text(item["status"]) == "BLOCKED") is { } blocked)
        {
            foreach (var field in new[] { "reason", "requested", "accepted", "next_step", "backend_result" })
                if (blocked.TryGetPropertyValue(field, out var detail))
                    result[field] = LegacyRuntimeSmokeFileRunner.Compact(detail, omitTrees: true);
        }
        return PublicResult();

        JsonObject PublicResult() => mediaRedactor?.RedactResultRecord(result, redactConditionValues: true) ?? result;

        static void LearnIdentity(LegacySmokeMediaRedactor redactor, JsonObject? candidate) =>
            redactor.ObserveIdentity(Text(candidate?["media_engine_id"])?.Trim(), Text(candidate?["media_instance_id"])?.Trim());
    }

    private static async Task<JsonObject?> ObserveFreshnessAsync(LegacyDebugFreshness.Arguments expected,
        Func<LegacyDebugFreshness.Arguments, CancellationToken, Task<JsonObject>> freshnessObserver,
        PinnedFrameSourceRoot? root, string? launchDirectory, LinuxFileObservationSession? fileObservation,
        string? project, CancellationToken token)
    {
        var artifacts = expected.Artifacts;
        var sessionExpectations = expected with { Artifacts = [] };
        JsonObject? freshness = null;
        if (expected.ProcessId is not null || expected.ProcessName is not null || expected.Workspace is not null ||
            expected.Sources.Length != 0 || expected.Modules.Length != 0 || expected.RequireActive)
            freshness = await freshnessObserver(sessionExpectations, token).ConfigureAwait(false);
        if (artifacts.Length == 0) return freshness;

        freshness ??= JsonSerializer.SerializeToNode(LegacyDebugFreshness.Verify(sessionExpectations, null, null, null, null,
            JsonSerializer.SerializeToElement(Array.Empty<object>())))!.AsObject();
        var existing = new JsonArray();
        var missing = new JsonArray();
        var mismatches = freshness["mismatches"]!.AsArray();
        string directory = launchDirectory ?? Environment.CurrentDirectory;
        foreach (string artifact in artifacts)
        {
            token.ThrowIfCancellationRequested();
            string display = artifact.Length == 0 ? "." : artifact;
            try
            {
                if (artifact.Length != 0)
                {
                    string full = Path.TrimEndingDirectorySeparator(Path.GetFullPath(artifact, directory));
                    display = Path.IsPathRooted(artifact) ? full : Path.GetRelativePath(directory, full);
                    if (fileObservation is not null)
                        await fileObservation.RequireDiagnosticArtifactAsync(full, project!, token).ConfigureAwait(false);
                    if (fileObservation is not null || root?.HasDiagnosticArtifact(full) == true)
                    {
                        existing.Add(display);
                        continue;
                    }
                }
            }
            catch (Exception exception) when (exception is ArgumentException or IOException or UnauthorizedAccessException or NotSupportedException) { }
            missing.Add(display);
            mismatches.Add(new JsonObject { ["kind"] = "artifact_missing", ["expected"] = display });
        }
        freshness["artifacts"] = new JsonObject { ["existing"] = existing, ["missing"] = missing };
        if (missing.Count != 0)
        {
            freshness["status"] = "FAIL";
            freshness["reason"] = "debug freshness mismatch";
        }
        return freshness;
    }

    private static async Task<(JsonObject? Payload, JsonObject Evidence)> ReadAsync(FileAcquisition acquisition, PinnedFrameSourceRoot? root,
        string? launchDirectory, (decimal Modified, string Name)? directBoundary, CancellationToken token, Action<string, JsonObject>? progress,
        bool selectedMedia, bool requireMediaBoundary, MediaFileBoundary? media, LinuxFileObservationSession? fileObservation, string? project)
    {
        var wait = acquisition.Options;
        bool poll = acquisition.Kind == AcquisitionKind.Poll;
        string raw = Text(wait["path"])!;
        int timeout = (int?)wait["timeout_ms"] ?? 0;
        int interval = Math.Max(1, (int?)wait["poll_interval_ms"] ?? 50);
        var evidence = new JsonObject { ["path"] = raw, ["observed"] = false, ["polls"] = 0, ["timeout_ms"] = timeout };
        if (selectedMedia) evidence["observed_after_action"] = false;
        (decimal Modified, string Name)? since = null;
        var pattern = Text(wait["pattern"]);
        if (pattern is not null) evidence["pattern"] = pattern;
        if (wait["since"] is JsonObject cursor)
        {
            var supplied = cursor["mtime_ns"]!;
            decimal modified = decimal.TryParse(supplied.ToJsonString(), NumberStyles.Float, CultureInfo.InvariantCulture, out var value)
                ? value : decimal.MaxValue;
            since = (modified, Text(cursor["name"])!);
            evidence["since"] = new JsonObject { ["mtime_ns"] = supplied.DeepClone(), ["name"] = since.Value.Name };
        }
        var matcher = FilePattern(acquisition);
        var missing = media?.Versions.Count > 0 ? StaleMediaArtifact : since is null && directBoundary is null
            ? "diagnostic JSON not observed" : "diagnostic JSON not observed after since cursor";
        string path;
        try { path = ResolveFilePath(raw, launchDirectory); }
        catch (Exception exception) when (exception is ArgumentException or IOException or NotSupportedException)
        { evidence["reason"] = "diagnostic JSON path is invalid"; return (null, evidence); }
        if (root is null && (fileObservation is null || project is null))
        {
            evidence["reason"] = "diagnostic JSON path is invalid";
            evidence["validation_error"] = "The current project root is not available for a scoped read.";
            return (null, evidence);
        }
        if (requireMediaBoundary)
        {
            path = Path.TrimEndingDirectorySeparator(path);
            if (media is null || media.Path != path || media.Field != acquisition.Field || media.Pattern != matcher?.ToString())
            {
                evidence["reason"] = MissingMediaBoundary;
                return (null, evidence);
            }
            if (!media.ScansDirectory) matcher = null;
        }
        Func<SafeFileHandle, bool>? eligible = media is null ? null : media.IsNew;
        var started = Stopwatch.GetTimestamp();
        int polls = 0;
        JsonObject? previous = null;
        while (true)
        {
            token.ThrowIfCancellationRequested();
            evidence["polls"] = ++polls;
            try
            {
                byte[] content;
                if (fileObservation is not null)
                {
                    TimeSpan? acquisitionBudget = timeout == 0 ? null : TimeSpan.FromMilliseconds(timeout) - Stopwatch.GetElapsedTime(started);
                    if (acquisitionBudget is { } time && time <= TimeSpan.Zero)
                    {
                        evidence["reason"] ??= missing;
                        return (null, evidence);
                    }
                    var observed = await fileObservation.ObserveDiagnosticAsync(path, MaximumBytes, project!, acquisitionBudget, token)
                        .ConfigureAwait(false);
                    content = observed.Bytes;
                    token.ThrowIfCancellationRequested();
                    evidence["matched_path"] = path;
                    evidence["cursor"] = new JsonObject { ["name"] = Path.GetFileName(path), ["mtime_ns"] = observed.Modified };
                }
                else
                {
                    var scopedRoot = root!;
                    if (media is not null && !media.MatchesDirectory(scopedRoot))
                    {
                        evidence["reason"] = MissingMediaBoundary;
                        return (null, evidence);
                    }
                    var selected = matcher is null ? null : scopedRoot.FindNewestDiagnostic(path, matcher.IsMatch, since, MaximumBytes, open: true,
                        token, eligible, media?.DirectoryIdentity);
                    using var file = matcher is null ? scopedRoot.OpenFile(path, MaximumBytes) : selected?.File;
                    if (file is null) throw new FileNotFoundException(missing);
                    string matchedPath = selected?.Path ?? path;
                    decimal modified = selected?.Modified ?? PinnedFrameSourceRoot.DiagnosticWriteNanoseconds(file.SafeFileHandle);
                    string name = Path.GetFileName(matchedPath);
                    if (directBoundary is { } boundary && Compare((modified, name), boundary) <= 0)
                        throw new FileNotFoundException(missing);
                    PinnedFrameSourceRoot.DiagnosticFileVersion? mediaVersion = null;
                    if (media is not null)
                    {
                        mediaVersion = PinnedFrameSourceRoot.ReadDiagnosticFileVersion(file.SafeFileHandle);
                        if (media.Versions.Contains(mediaVersion.Value) ||
                            matcher is null && since is { } cursorBoundary && Compare((mediaVersion.Value.Modified, name), cursorBoundary) <= 0)
                            throw new FileNotFoundException(missing);
                    }
                    evidence["matched_path"] = matchedPath;
                    evidence["cursor"] = new JsonObject { ["name"] = name, ["mtime_ns"] = modified };
                    long length = file.Length;
                    if (length > MaximumBytes) throw new IOException("Diagnostic JSON exceeds the read limit.");
                    content = new byte[(int)length];
                    await file.ReadExactlyAsync(content, token).ConfigureAwait(false);
                    token.ThrowIfCancellationRequested();
                    if (file.ReadByte() != -1 || (selected is not null || directBoundary is not null) &&
                        PinnedFrameSourceRoot.DiagnosticWriteNanoseconds(file.SafeFileHandle) != modified)
                        throw new IOException("Diagnostic JSON changed during the read.");
                    if (mediaVersion is { } version)
                    {
                        using var current = scopedRoot.OpenFile(matchedPath, MaximumBytes);
                        if (PinnedFrameSourceRoot.ReadDiagnosticFileVersion(file.SafeFileHandle) != version ||
                            PinnedFrameSourceRoot.ReadDiagnosticFileVersion(current.SafeFileHandle) != version || !media!.MatchesDirectory(scopedRoot))
                            throw new IOException("Diagnostic JSON changed during the read.");
                    }
                }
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
                            PublishProgress();
                            return (null, evidence);
                        }
                    }
                    if (matched)
                    {
                        evidence["observed"] = true;
                        if (requireMediaBoundary) evidence["observed_after_action"] = true;
                        evidence.Remove("reason");
                        evidence.Remove("error");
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
            catch (Exception exception) when (MissingFile(exception))
            {
                if (evidence["reason"] is null) evidence["reason"] = missing;
            }
            catch (Exception exception) when (exception is LinuxFileObservationTimeoutException or LinuxFileObservationUnavailableException)
            {
                evidence["reason"] = "diagnostic JSON is not readable";
                evidence["error"] = exception.Message;
                PublishProgress();
                return (null, evidence);
            }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or JsonException or System.Text.DecoderFallbackException)
            {
                evidence["reason"] = "diagnostic JSON is not readable";
                if (poll) evidence["error"] = exception.Message;
            }
            PublishProgress();
            int remaining = (int)Math.Max(0, timeout - Stopwatch.GetElapsedTime(started).TotalMilliseconds);
            if (remaining == 0) return (null, evidence);
            await Task.Delay(Math.Min(remaining, interval), token).ConfigureAwait(false);
        }

        void PublishProgress()
        {
            if (progress is null || (previous is not null && previous.Count == evidence.Count &&
                evidence.All(item => item.Key == "polls" || previous.ContainsKey(item.Key) && JsonNode.DeepEquals(item.Value, previous[item.Key])))) return;
            previous = (JsonObject)evidence.DeepClone();
            var metadata = selectedMedia ? ProjectMediaAcquisition(evidence) : (JsonObject)LegacyRuntimeSmokeFileRunner.Compact(evidence)!;
            if (Text(metadata["reason"]) == missing) metadata.Remove("reason");
            if (metadata["condition"] is JsonObject condition)
            {
                var removed = new JsonArray();
                foreach (var key in new[] { "expected", "value" })
                {
                    bool redacted = condition.Remove(key);
                    redacted |= condition.Remove(key + "_length");
                    if (redacted) removed.Add(key);
                }
                if (removed.Count != 0)
                {
                    if (condition["omitted_fields"] is JsonArray omitted)
                    {
                        for (int i = omitted.Count - 1; i >= 0; i--)
                            if (Text(omitted[i]) is "expected" or "value") omitted.RemoveAt(i);
                        if (omitted.Count == 0) condition.Remove("omitted_fields");
                    }
                    condition["redacted_fields"] = removed;
                }
            }
            progress(acquisition.Field, metadata);
        }
    }

    private static JsonObject ProjectMediaAcquisition(JsonObject evidence)
    {
        var projected = new JsonObject();
        foreach (string field in new[] { "observed", "observed_after_action", "polls", "timeout_ms", "candidate_observed", "reason" })
            if (evidence.TryGetPropertyValue(field, out var value)) projected[field] = value?.DeepClone();
        if (evidence["condition"] is JsonObject condition)
        {
            var conditionProjection = new JsonObject();
            foreach (string field in new[] { "matched", "terminal" })
                if (condition.TryGetPropertyValue(field, out var value)) conditionProjection[field] = value?.DeepClone();
            projected["condition"] = conditionProjection;
        }
        return projected;
    }

    private static bool MissingFile(Exception error) => error is FileNotFoundException or DirectoryNotFoundException ||
        error is IOException { InnerException: Win32Exception { NativeErrorCode: 2 or 3 } };

    private static string ResolveFilePath(string raw, string? directory) => directory is null ? Path.GetFullPath(raw) : Path.GetFullPath(raw, directory);

    private static Regex? FilePattern(FileAcquisition acquisition) => Text(acquisition.Options["pattern"]) is { } pattern
        ? DiagnosticPattern(pattern) : acquisition.Kind == AcquisitionKind.Poll ? DiagnosticPattern("*.json") : null;

    private static Regex DiagnosticPattern(string pattern)
    {
        var expression = new StringBuilder(@"\A");
        for (int index = 0; index < pattern.Length; index++)
        {
            char character = pattern[index];
            if (character == '*') expression.Append(".*");
            else if (character == '?') expression.Append('.');
            else if (character == '[')
            {
                int start = index + 1;
                bool negate = start < pattern.Length && pattern[start] == '!';
                if (negate) start++;
                int end = pattern.IndexOf(']', start < pattern.Length && pattern[start] == ']' ? start + 1 : start);
                if (end <= start) { expression.Append(@"\["); continue; }
                expression.Append(negate ? "[^" : "[");
                for (int member = start; member < end; member++)
                {
                    var item = pattern[member];
                    if (item is '[' or ']' or '^' or '\\') expression.Append('\\');
                    expression.Append(item);
                }
                expression.Append(']');
                index = end;
            }
            else expression.Append(Regex.Escape(character.ToString()));
        }
        expression.Append(@"\z");
        return new Regex(expression.ToString(), RegexOptions.NonBacktracking | RegexOptions.CultureInvariant | RegexOptions.Singleline |
            (OperatingSystem.IsWindows() ? RegexOptions.IgnoreCase : RegexOptions.None));
    }

    private static JsonObject Merge(JsonObject probe, JsonObject payload, bool selectedMedia)
    {
        var merged = probe.DeepClone().AsObject();
        foreach (var (key, value) in payload)
        {
            if (key is "wait_json" or "poll" || selectedMedia && key == "correlation") continue;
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
        Set("expected_process_id", ProcessId(probe));
        Set("expected_process_name", app?["process_name"] ?? app?["expected_process_name"] ?? process?["process_name"] ?? process?["name"] ?? process?["expected_process_name"] ?? process?["expected_name"]);
        Set("expected_workspace", workspace is null ? probe["workspace"] : workspace["path"] ?? workspace["expected"] ?? workspace["expected_path"] ?? workspace["root"]);
        Set("expected_sources", app?["expected_sources"] ?? probe["loaded_sources"] ?? probe["sources"] ?? workspace?["sources"]);
        Set("expected_modules", app?["expected_modules"] ?? (modules is null ? probe["modules"] : modules["expected"] ?? modules["paths"] ?? modules["names"] ?? modules["modules"]));
        var artifacts = probe["artifacts"] as JsonObject;
        Set("expected_artifacts", artifacts is null ? probe["artifacts"]
            : artifacts["expected"] ?? artifacts["paths"] ?? artifacts["names"] ?? artifacts["modules"] ?? artifacts["artifacts"]);
        Set("require_active_process", app?["require_active_process"] ?? process?["require_active_process"] ?? process?["require_active"]);
        return result;

        void Set(string key, JsonNode? value)
        {
            if (value is not null) result.Add(key, JsonSerializer.SerializeToElement(value));
        }
    }

    private static JsonNode? ProcessId(JsonObject source)
    {
        var app = source["app"] as JsonObject;
        var process = source["process"] as JsonObject;
        return app?["process_id"] ?? app?["expected_process_id"] ?? process?["process_id"] ?? process?["id"] ??
            process?["expected_process_id"] ?? process?["expected_id"];
    }

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
