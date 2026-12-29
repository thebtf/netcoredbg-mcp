using System.Diagnostics;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed record LegacyRuntimeSmokeTracepointScope(
    Func<JsonObject, bool, bool, CancellationToken, LegacySmokeMediaTransition?, Task<JsonObject>> Observe,
    Func<string, LegacyRuntimeSmokeTraceHit> ReadHit,
    Func<IReadOnlyList<JsonObject>, Task<LegacyRuntimeSmokeTracepointCleanup>> Remove,
    Func<string, Task<LegacyRuntimeSmokeTracepointCleanup>> RemoveExact,
    Func<Task<LegacyRuntimeSmokeTracepointCleanup>> Cleanup,
    Func<LegacySmokeMediaTransition, CancellationToken, Task> MarkBeforeDispatch);

internal enum LegacyRuntimeSmokeTraceHit
{
    None,
    Pending,
    Recorded,
    RateLimited,
    ExpressionFailed,
}

internal readonly record struct LegacyRuntimeSmokeTraceHitFailure(string Classification, string Reason)
{
    internal static LegacyRuntimeSmokeTraceHitFailure? Describe(LegacyRuntimeSmokeTraceHit hit) => hit switch
    {
        LegacyRuntimeSmokeTraceHit.ExpressionFailed => new("TRACEPOINT_EXPRESSION_ERROR", "tracepoint expression evaluation failed"),
        LegacyRuntimeSmokeTraceHit.RateLimited => new("TRACEPOINT_RATE_LIMITED", "tracepoint rate limit prevented reliable route evidence"),
        _ => null,
    };
}

internal readonly record struct LegacyRuntimeSmokeTracepointCleanup(int Removed, string? Failure);

internal sealed record LegacyRuntimeSmokeCleanupScope(
    Func<Task<string?>> Stop,
    Func<Task<(int? Count, string? Error)>> ObserveRegistry,
    Func<Task<string?>> ClearTraceLog)
{
    internal Func<LegacySmokeV1Teardown, LegacyFixtureRestoreExecution?, Task<LegacySmokeV1CleanupObservation>>? FinishV1 { get; init; }
}

internal readonly record struct LegacySmokeDebuggerOrigin(long Generation, string SessionId)
{
    internal JsonObject Token() => new() { ["generation"] = Generation, ["session_id"] = SessionId };
}
internal readonly record struct LegacySmokeOutputSource(LegacySmokeDebuggerOrigin Origin, DapOutputBuffer Buffer);
internal readonly record struct LegacySmokeOutputCursor(LegacySmokeDebuggerOrigin? Origin, DapOutputBuffer.DeltaPosition Position)
{
    internal static LegacySmokeOutputCursor Idle => new(null, new(0, 0));

    internal JsonObject Token()
    {
        var token = new JsonObject { ["after_sequence"] = Position.AfterSequence, ["trimmed_before"] = Position.DiscardedThrough };
        if (Origin is { } origin) token["session"] = origin.Token();
        return token;
    }
}

internal readonly record struct LegacySmokeTraceCursor(LegacySmokeDebuggerOrigin? Origin, long AfterSequence, JsonElement Token)
{
    internal static JsonObject IdleToken() => new()
    {
        ["after_timestamp"] = null, ["after_ordinal"] = 0, ["global_after_timestamp"] = null, ["global_after_ordinal"] = 0,
        ["tracepoint_id"] = null, ["buffer_start_timestamp"] = null, ["buffer_size"] = 0,
        ["append_generation"] = 0, ["drop_generation"] = 0,
    };
}
internal readonly record struct LegacySmokeTraceSource(LegacySmokeDebuggerOrigin Origin,
    Func<LegacySmokeTraceCursor?, int, (JsonObject Cursor, JsonObject? Delta)> Read);

internal readonly record struct LegacySmokeDiagnosticCursor(int AfterIndex, int EntryCount)
{
    internal JsonObject Token() => new() { ["after_index"] = AfterIndex, ["entry_count"] = EntryCount };
}

internal sealed class LegacyRuntimeSmokeEffect
{
    internal LegacySmokeMediaTransition? Media { get; set; }
    internal LegacySmokeMediaRedactor? MediaRedactor { get; init; }
    internal string? MediaRunId { get; set; }
    internal Action<JsonObject>? DiagnosticProgress { get; set; }
    internal Action<string, JsonObject>? DiagnosticAcquisitionProgress { get; set; }
    internal LinuxFileObservationSession? DiagnosticFileObservation { get; set; }
    internal LegacySmokeDebuggerOrigin? CursorOrigin { get; set; }
    internal (LegacySmokeDebuggerOrigin Origin, long TraceSequence)? FirstLaunch { get; private set; }

    internal void PublishLaunch(LegacySmokeDebuggerOrigin origin, long traceSequence)
    {
        FirstLaunch ??= (origin, traceSequence);
        CursorOrigin = origin;
    }
    internal LegacySmokeUiBinding? Ui { get; init; }
    internal Func<Task<string?>>? DisconnectUi { get; set; }
    internal Func<Task<JsonObject?>>? V1DisconnectUi { get; init; }
    internal Func<JsonObject, string, CancellationToken, Task<JsonObject>>? V1ProviderText { get; init; }
    internal Func<JsonObject, LegacyRuntimeSmokeEffect, CancellationToken, Task<(JsonObject? Data, string? Error)>>? BaselineLaunch { get; init; }
    internal Func<LegacySmokeHygiene, CancellationToken, Task<JsonObject>>? BaselineHygiene { get; init; }
    internal bool BaselineCleanupUnconfirmed { get; set; }
    internal string? FixtureProjectRoot { get; init; }
    internal string? DiagnosticProjectRoot { get; init; }
    internal LegacySmokeEvidencePack? DeclaredPack { get; set; }
    internal LegacySmokeAppDiagnostics.LaunchSource? DiagnosticLaunch { get; set; }
    internal LegacyRuntimeSmokeTracepointScope? Tracepoints { get; init; }
    internal LegacyRuntimeSmokeCleanupScope? PlanCleanup { get; init; }
    internal LegacySmokeV1Scope? V1 { get; init; }
    internal bool V1UsesTeardownDebugger { get; init; }
    internal bool RequiresDebuggerDrain => PlanCleanup is not null || V1UsesTeardownDebugger;
    internal JsonObject? PlanCleanupEvidence { get; set; }
    internal bool ConfirmedFixtureCleanupRefusal { get; set; }
    internal Func<int?, CancellationToken, ValueTask<(int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)?>>? ProcessMetric { get; init; }

    /// <summary>
    /// A supplied passive observer window plus its release. Both null means the host opens the
    /// platform observer for the admitted run; a supplied pair is used by tests and by any host
    /// that already owns an equivalent observer.
    /// </summary>
    internal Func<string, string, bool, CancellationToken, Task<JsonObject>>? InputWindow { get; init; }
    internal Func<ValueTask>? InputRelease { get; init; }

    internal int TracepointsRemoved { get; private set; }
    internal string? TracepointCleanupFailure { get; private set; }

    internal void RecordTracepointCleanup(LegacyRuntimeSmokeTracepointCleanup cleanup)
    {
        TracepointsRemoved += cleanup.Removed;
        TracepointCleanupFailure ??= cleanup.Failure;
    }

    private int _evaluationDispatched;
    private int _evaluationResolved;

    /// <summary>The evaluator may have executed code; it is the point after which cancellation is unsafe.</summary>
    internal void MarkEvaluationDispatched()
    {
        // A new dispatch is a new pending effect: it clears any outcome an earlier evaluation
        // already observed, so a later hang is not masked by an older confirmation.
        Interlocked.Exchange(ref _evaluationResolved, 0);
        Interlocked.Exchange(ref _evaluationDispatched, 1);
    }

    /// <summary>
    /// The dispatched evaluator has returned an observed outcome, so its effect is known even if a
    /// later probe's deadline expires. A dispatched evaluation without this mark is still pending.
    /// </summary>
    internal void MarkEvaluationResolved() => Interlocked.Exchange(ref _evaluationResolved, 1);

    internal bool EvaluationDispatched => Volatile.Read(ref _evaluationDispatched) != 0;

    /// <summary>
    /// True only while a dispatched evaluation has no observed outcome. A confirmed PASS or a
    /// confirmed failure is not an unknown effect: it must not hold later runs.
    /// </summary>
    internal bool EvaluationUnresolved =>
        Volatile.Read(ref _evaluationDispatched) != 0 && Volatile.Read(ref _evaluationResolved) == 0;
}

internal sealed class LegacyRuntimeSmokeRuns
{
    private const int MaxCompletedRuns = 8;
    private const int MaxDiagnosticEntries = 128;
    private const int MaxResultBytes = 256 * 1024;
    // Even the smallest output entries cannot fill a larger page within the response budget.
    private static int MaxOutputPageEntries => MaxResultBytes /
        """{"sequence":0,"category":"","variables_reference":0,"text":""}"""u8.Length + 1;
    private const int StopTimeoutMs = 5000;
    private readonly Func<JsonObject, CancellationToken, Task<JsonObject>> _runner;
    private readonly LinuxFileObservationOwnership _fileOwnership;
    private readonly TimeProvider _clock = TimeProvider.System;
    private readonly object _gate = new();
    private readonly object _packGate = new();
    private readonly Dictionary<string, Run> _runs = new(StringComparer.Ordinal);
    private readonly Queue<string> _completed = new();
    private Run? _active;
    private bool _closed;
    private Run? _cleanupUnconfirmed;
    private DirectRun? _direct;
    private bool _directCleanupUnconfirmed;
    internal Action<string> FailureDiagnostic { get; init; } = static message => Console.Error.WriteLine(message);

    internal LegacyRuntimeSmokeRuns() : this(LegacyRuntimeSmokeFileRunner.RunAsync, LinuxFileObservationOwnership.Shared) { }

    internal LegacyRuntimeSmokeRuns(TimeProvider clock) : this() => _clock = clock;

    internal LegacyRuntimeSmokeRuns(Func<JsonObject, CancellationToken, Task<JsonObject>> runner, LinuxFileObservationOwnership fileOwnership)
    {
        _runner = runner;
        _fileOwnership = fileOwnership;
    }

    private abstract class Execution(string? owner, LegacyRuntimeSmokeEffect? effect, CancellationToken requestToken = default)
    {
        internal readonly long Started = Stopwatch.GetTimestamp();
        internal readonly string? Owner = owner;
        internal readonly LegacyRuntimeSmokeEffect? Effect = effect;
        internal readonly CancellationTokenSource Cancellation = requestToken.CanBeCanceled
            ? CancellationTokenSource.CreateLinkedTokenSource(requestToken)
            : new();
        internal readonly TaskCompletionSource Completion = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal int CancelUsers;
    }

    private sealed class Run(string? owner, string planName, LegacyRuntimeSmokeEffect? effect, bool diagnostics) : Execution(owner, effect)
    {
        internal readonly string Id = Guid.NewGuid().ToString("N");
        internal readonly string PlanName = planName;
        internal readonly List<JsonObject> Events = new();
        internal readonly Queue<(JsonObject Entry, int Size)>? Diagnostics = diagnostics ? new() : null;
        internal int DiagnosticsCount;
        internal int DiagnosticsBytes;
        internal bool StopTimedOut;
        internal string? CleanupReason;
        internal string Status = "RUNNING";
        internal JsonObject? Result;
    }

    private sealed class DirectRun(string? owner, LegacyRuntimeSmokeEffect? effect, CancellationToken requestToken)
        : Execution(owner, effect, requestToken)
    {
        internal bool StopRequested { get; private set; }
        internal JsonObject? Cleanup;

        // The registry gate owns the transition and cancellation-source lease.
        internal bool RequestStop()
        {
            if (StopRequested) return false;
            StopRequested = true;
            CancelUsers++;
            return true;
        }
    }

    public JsonObject Start(JsonObject plan, string? owner) => StartWithRunner(plan, owner, _runner);

    internal JsonObject StartWithRunner(JsonObject plan, string? owner, Func<JsonObject, CancellationToken, Task<JsonObject>> runner, LegacyRuntimeSmokeEffect? effect = null)
    {
        lock (_gate)
        {
            if (_closed)
                return new JsonObject { ["status"] = "BLOCKED", ["reason"] = "runtime smoke registry is closed", ["run_created"] = false, ["final"] = false };
            if (_cleanupUnconfirmed is not null || _directCleanupUnconfirmed)
                return new JsonObject { ["status"] = "BLOCKED", ["reason"] = "runtime smoke cleanup is unconfirmed", ["run_created"] = false, ["contaminated"] = true };
            if (_fileOwnership.UnresolvedReason is string retained)
                return new JsonObject
                {
                    ["status"] = "BLOCKED",
                    ["reason"] = "runtime smoke cleanup is unconfirmed: " + retained,
                    ["run_created"] = false,
                    ["contaminated"] = true
                };
            if (_active is not null || _direct is not null)
            {
                var blocked = new JsonObject { ["status"] = "BLOCKED", ["reason"] = "runtime smoke run already active", ["run_created"] = false, ["final"] = false };
                if (_active is not null && SameOwner(_active, owner))
                {
                    blocked["active_run_id"] = _active.Id;
                    blocked["active_status"] = _active.Status;
                }
                return blocked;
            }

            var copy = (JsonObject)plan.DeepClone();
            string planName = Text(copy["name"]) ?? Text(copy["id"]) ?? "runtime-smoke";
            if (effect?.MediaRedactor is not null) planName = "runtime-smoke";
            if (planName.Length > 512) planName = planName[..512] + "…";
            bool diagnostics = Text(copy["schema"]) == "netcoredbg.runtime_smoke.v2";
            var run = new Run(owner, planName, effect, diagnostics);
            if (effect is not null)
            {
                effect.MediaRunId = run.Id;
                if (diagnostics) effect.DiagnosticProgress = row => PublishDiagnostic(run, row);
            }
            AppendEvent(run, "started", "runtime smoke run started");
            _runs.Add(run.Id, run);
            _active = run;
            _ = Task.Run(() => ExecuteAsync(run, copy, runner));
            return Payload(run);
        }
    }

    internal Task<JsonObject> RunDirectAsync(JsonNode? plan, Func<JsonObject, CancellationToken, Task<JsonObject>>? observer,
        string? owner, LegacyRuntimeSmokeEffect? effect, CancellationToken requestToken)
    {
        DirectRun run;
        lock (_gate)
        {
            if (_closed) return Blocked("runtime smoke registry is closed");
            if (_cleanupUnconfirmed is not null || _directCleanupUnconfirmed)
                return Blocked("runtime smoke cleanup is unconfirmed");
            if (_fileOwnership.UnresolvedReason is string retained)
                return Blocked("runtime smoke cleanup is unconfirmed: " + retained);
            if (_active is not null || _direct is not null)
                return Blocked("runtime smoke run already active");
            _direct = run = new DirectRun(owner, effect, requestToken);
        }
        return Task.Run(() => ExecuteDirectAsync(run, plan, observer, requestToken));

        static Task<JsonObject> Blocked(string reason) =>
            Task.FromResult(new JsonObject { ["status"] = "BLOCKED", ["reason"] = reason });
    }

    private async Task<JsonObject> ExecuteDirectAsync(DirectRun run, JsonNode? plan,
        Func<JsonObject, CancellationToken, Task<JsonObject>>? observer, CancellationToken requestToken)
    {
        var effect = run.Effect;
        var cancellationToken = run.Cancellation.Token;
        JsonObject? result = null;
        try
        {
            result = await LegacyRuntimeSmokeFileRunner.RunAsync(plan, cancellationToken, observer, effect).ConfigureAwait(false);
            // Direct clients receive the released application error. Keep the final cleanup
            // result for admission of the next run rather than treating this as lost execution.
            if (result["exception"] is JsonObject error)
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation,
                    error["type"]!.GetValue<string>(), error["message"]!.GetValue<string>());
            return result;
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested && !requestToken.IsCancellationRequested)
        {
            result = StoppedResult(run, plan);
            return result;
        }
        finally
        {
            lock (_gate)
            {
                if (run.StopRequested && effect?.V1 is not null && result is not null && (bool?)result["stopped"] != true)
                    LegacyRuntimeSmokeV1.MarkStopped(result);
                // Only an evaluation present in code with no observed outcome is genuinely unknown.
                // A PASS confirmed before the cancellation arrived is not an unknown effect.
                var cleanup = result?["cleanup"] as JsonObject ?? effect?.PlanCleanupEvidence;
                if (effect?.TracepointCleanupFailure is not null ||
                    (result is null && effect?.EvaluationUnresolved == true) ||
                    ((result is not null || cleanup is not null) && NeedsPermanentCleanupHold(cleanup) &&
                     effect?.ConfirmedFixtureCleanupRefusal != true && !IsConfirmedRegistryRefusal(cleanup)) ||
                    (cancellationToken.IsCancellationRequested && effect?.EvaluationUnresolved == true))
                    _directCleanupUnconfirmed = true;
                run.Cleanup = cleanup;
                _direct = null;
                Complete(run);
            }
        }
    }

    private void PublishDiagnostic(Run run, JsonObject row)
    {
        lock (_gate)
        {
            if (!ReferenceEquals(_active, run) || run.Diagnostics is not { } entries) return;
            if (run.Effect?.MediaRedactor is not null) row = LegacySmokeMediaRedactor.StreamDiagnostic(row);
            int size = JsonSerializer.SerializeToUtf8Bytes(row).Length;
            run.DiagnosticsCount++;
            entries.Enqueue((row, size));
            run.DiagnosticsBytes += size;
            while (entries.Count > MaxDiagnosticEntries || run.DiagnosticsBytes > MaxResultBytes)
                run.DiagnosticsBytes -= entries.Dequeue().Size;
        }
    }

    private static LegacySmokeDiagnosticCursor? DiagnosticMark(Run run)
    {
        if (run.Diagnostics is null || (run.Result is not null && run.DiagnosticsCount == 0)) return null;
        return new(run.Result is null ? run.DiagnosticsCount : 0, run.DiagnosticsCount);
    }

    private static void ReadDiagnosticPage(Run run, LegacySmokeDiagnosticCursor position, int limit, JsonObject tokens, JsonObject deltas)
    {
        int total = run.DiagnosticsCount;
        int first = total - (run.Diagnostics?.Count ?? 0);
        int start = Math.Clamp(position.AfterIndex, first, total);
        int available = total - start;
        var entries = new JsonArray();
        if (run.Diagnostics is { } observations && limit > 0)
        {
            int skip = start - first;
            foreach (var item in observations)
            {
                if (skip > 0) { skip--; continue; }
                entries.Add(item.Entry.DeepClone());
                if (entries.Count == limit) break;
            }
        }
        tokens["app_diagnostics"] = new LegacySmokeDiagnosticCursor(start + entries.Count, total).Token();
        deltas["app_diagnostics"] = new JsonObject
        {
            ["entries"] = entries, ["available"] = available, ["limit"] = limit, ["limited"] = available > limit,
            ["stale_cursor"] = position.EntryCount > total || position.AfterIndex > total || position.AfterIndex < first,
            ["dropped_count"] = first,
        };
        if (run.Diagnostics is null)
        {
            deltas["app_diagnostics"]!["unavailable"] = true;
            deltas["app_diagnostics"]!["reason"] = "source unavailable for this run";
        }
    }

    public JsonObject GetResult(string runId, string? owner)
    {
        lock (_gate)
            return Find(runId, owner) is Run run ? Payload(run) : NotFound(runId);
    }

    public JsonObject TailEvents(string runId, string? owner, int afterCursor, int limit)
    {
        lock (_gate)
        {
            Run? run = Find(runId, owner);
            return run is null ? NotFound(runId) : Tail(run, afterCursor, limit);
        }
    }

    public JsonObject EvidenceBundle(string runId, string? owner, int afterCursor, int limit)
    {
        lock (_gate)
        {
            Run? run = Find(runId, owner);
            return run is null ? MissingBundle(runId, afterCursor, limit) : Bundle(run, afterCursor, limit);
        }
    }

    public JsonObject MarkEventCursor(string runId, string? owner, (bool DebugOutput, bool TraceSource, bool AppDiagnostics) include,
        LegacySmokeOutputSource? output, LegacySmokeTraceSource? trace)
    {
        lock (_gate)
        {
            Run? run = Find(runId, owner);
            if (run is null) return MissingDelta(runId, 0, 0);
            var cursor = Cursor(run, run.Events.Count);
            JsonObject Sources() => (JsonObject)(cursor["sources"] ??= new JsonObject());
            if (run.Effect?.CursorOrigin is { } origin)
            {
                if (include.DebugOutput && output is { } source && source.Origin == origin)
                    Sources()["debug_output"] = new LegacySmokeOutputCursor(origin, source.Buffer.MarkDelta()).Token();
                if (include.TraceSource && trace is { } traceSource && traceSource.Origin == origin)
                {
                    var (mark, _) = traceSource.Read(null, 0);
                    mark["session"] = origin.Token();
                    Sources()["trace_source"] = mark;
                }
            }
            else
            {
                if (include.DebugOutput) Sources()["debug_output"] = LegacySmokeOutputCursor.Idle.Token();
                if (include.TraceSource) Sources()["trace_source"] = LegacySmokeTraceCursor.IdleToken();
            }
            if (include.AppDiagnostics && DiagnosticMark(run) is { } diagnostic)
                Sources()["app_diagnostics"] = diagnostic.Token();
            return new JsonObject
            {
                ["status"] = "PASS",
                ["reason"] = "runtime smoke event cursor marked",
                ["run_id"] = run.Id,
                ["cursor"] = cursor,
                ["final"] = run.Result is not null,
                ["next_actions"] = new JsonArray("runtime_smoke_get_event_delta", "runtime_smoke_evidence_bundle", "runtime_smoke_tail_events")
            };
        }
    }

    public JsonObject GetEventDelta(string runId, string? owner, int afterCursor, int limit,
        LegacySmokeOutputCursor? outputCursor = null, LegacySmokeOutputSource? outputSource = null, LegacySmokeDiagnosticCursor? diagnosticCursor = null,
        LegacySmokeTraceCursor? traceCursor = null, LegacySmokeTraceSource? traceSource = null)
    {
        lock (_gate)
        {
            Run? run = Find(runId, owner);
            if (run is null) return MissingDelta(runId, afterCursor, limit);
            afterCursor = Math.Max(0, afterCursor);
            limit = Math.Max(0, limit);
            var events = EventPage(run, afterCursor, limit, compact: true);
            int continuation = events.Count > 0 ? events[events.Count - 1]!["cursor"]!.GetValue<int>() : run.Events.Count;
            var cursor = Cursor(run, continuation);
            var delta = new JsonObject
            {
                ["status"] = "PASS",
                ["reason"] = "runtime smoke event delta read",
                ["run_id"] = run.Id,
                ["events"] = events,
                ["event_cursor"] = EventCursor(afterCursor, run.Events.Count, limit),
                ["cursor"] = cursor,
                ["final"] = run.Result is not null,
                ["next_actions"] = new JsonArray("runtime_smoke_get_event_delta", "runtime_smoke_mark_event_cursor", "runtime_smoke_evidence_bundle", "runtime_smoke_tail_events")
            };
            bool selectedMedia = run.Effect?.MediaRedactor is not null;
            var origin = run.Effect?.CursorOrigin;
            if (run.Effect?.FirstLaunch is { } launch && launch.Origin == origin)
            {
                if (outputCursor is { Origin: null } idleOutput)
                    outputCursor = idleOutput with { Origin = origin };
                if (traceCursor is { Origin: null } idleTrace)
                    traceCursor = idleTrace with { Origin = origin, AfterSequence = launch.TraceSequence };
            }
            if (outputCursor is { } start)
            {
                var page = outputSource is { } source && source.Origin == start.Origin && start.Origin == origin
                    ? source.Buffer.ReadDelta(start.Position, Math.Min(limit, MaxOutputPageEntries))
                    : new DapOutputBuffer.Delta(start.Position, [], 0, start.Origin is not null || origin is not null, 0);
                if (start.Origin is null || !selectedMedia || start.Origin == origin)
                    cursor["sources"] = new JsonObject { ["debug_output"] = new LegacySmokeOutputCursor(start.Origin, page.Next).Token() };
                var entries = new JsonArray();
                foreach (var entry in page.Entries)
                {
                    var item = new JsonObject
                    {
                        ["sequence"] = entry.Sequence,
                        ["category"] = !selectedMedia || entry.Category is "console" or "important" or "stdout" or "stderr" or "telemetry"
                            ? entry.Category : LegacySmokeMediaRedactor.Replacement,
                        ["variables_reference"] = entry.VariablesReference,
                    };
                    LegacyRuntimeSmokeFileRunner.PutCompactText(item, "text", selectedMedia ? LegacySmokeMediaRedactor.Replacement : entry.Text);
                    entries.Add(item);
                }
                delta["source_deltas"] = new JsonObject
                {
                    ["debug_output"] = new JsonObject
                    {
                        ["entries"] = entries, ["available"] = page.Available, ["limit"] = limit,
                        ["limited"] = page.Available > entries.Count, ["stale_cursor"] = page.Stale, ["dropped_count"] = page.Dropped,
                    }
                };
            }
            if (traceCursor is { } trace)
            {
                var tokens = (JsonObject)(cursor["sources"] ??= new JsonObject());
                var deltas = (JsonObject)(delta["source_deltas"] ??= new JsonObject());
                if (traceSource is { } reader && reader.Origin == trace.Origin && trace.Origin == origin)
                {
                    var (next, page) = reader.Read(trace, limit);
                    next["session"] = reader.Origin.Token();
                    tokens["trace_source"] = next;
                    deltas["trace_source"] = selectedMedia && page is not null ? LegacySmokeMediaRedactor.StreamTrace(page) : page;
                }
                else
                {
                    if (trace.Origin is not { } traceOrigin)
                        tokens["trace_source"] = LegacySmokeTraceCursor.IdleToken();
                    else if (!selectedMedia)
                        tokens["trace_source"] = JsonNode.Parse(trace.Token.GetRawText());
                    else if (traceOrigin == origin)
                        tokens["trace_source"] = new JsonObject { ["session"] = traceOrigin.Token(), ["after_sequence"] = trace.AfterSequence };
                    deltas["trace_source"] = new JsonObject
                    {
                        ["entries"] = new JsonArray(), ["available"] = 0, ["limit"] = limit, ["limited"] = false,
                        ["stale_cursor"] = trace.Origin is not null || origin is not null, ["dropped_count"] = 0, ["truncated"] = false,
                    };
                }
            }
            if (diagnosticCursor is { } diagnostic)
            {
                var sources = (JsonObject)(cursor["sources"] ??= new JsonObject());
                var deltas = (JsonObject)(delta["source_deltas"] ??= new JsonObject());
                ReadDiagnosticPage(run, diagnostic, limit, sources, deltas);
            }
            return delta;
        }
    }

    internal static bool NeedsPermanentCleanupHold(JsonObject? cleanup)
    {
        if (Text(cleanup?["status"]) == "PASS") return false;
        // An observed later exit clears the shared worker owner. Do not turn that
        // temporary hold into a permanent one, or clear unrelated evaluation failures.
        return Text(cleanup?["pending_file_worker"]) is not { Length: > 0 } worker ||
               cleanup?["failures"] is not JsonArray { Count: 1 } failures || Text(failures[0]) != worker;
    }

    private static bool IsConfirmedRegistryRefusal(JsonObject? cleanup) =>
        cleanup?["debug_stop"] is null && cleanup?["pending_file_worker"] is null &&
        cleanup?["failures"] is JsonArray { Count: > 0 } failures && failures.All(static failure =>
            failure is JsonObject row && Text(row["kind"]) == "case.cleanup"
                ? row["failures"] is JsonArray { Count: > 0 } caseFailures && caseFailures.All(IsObservedRegistryAssertionFailure)
                : IsObservedRegistryAssertionFailure(failure));

    private static bool IsObservedRegistryAssertionFailure(JsonNode? failure) =>
        failure is JsonObject row && Text(row["kind"]) == "process.registry.assert_empty" &&
        row["result"] is JsonObject result && Text(result["status"]) == "FAIL" &&
        result["count"] is JsonValue count && count.TryGetValue<int>(out int live) && live > 0;

    internal JsonObject CleanupContract(string? owner, Action? resetEvidence)
    {
        lock (_gate)
        {
            bool active = _active is not null || _direct is not null;
            string? workerRetained = _fileOwnership.UnresolvedReason;
            if (!active && workerRetained is null && !_directCleanupUnconfirmed && resetEvidence is not null &&
                _cleanupUnconfirmed is Run recoverable && SameOwner(recoverable, owner) &&
                recoverable.Effect?.EvaluationUnresolved != true && recoverable.Effect?.TracepointCleanupFailure is null &&
                ((recoverable.StopTimedOut && Text(recoverable.Result?["cleanup"]?["status"]) == "PASS") ||
                 recoverable.Effect?.ConfirmedFixtureCleanupRefusal == true || IsConfirmedRegistryRefusal(
                     recoverable.Effect?.PlanCleanupEvidence ?? recoverable.Result?["cleanup"] as JsonObject)))
            {
                resetEvidence();
                _cleanupUnconfirmed = null;
                recoverable.CleanupReason = null;
                return new JsonObject
                {
                    ["status"] = "PASS",
                    ["reason"] = "runtime smoke cleanup contract satisfied",
                    ["contaminated"] = false,
                    ["cleanup_contract"] = new JsonObject
                    {
                        ["status"] = "PASS",
                        ["required_before"] = true,
                        ["attempted"] = new JsonArray("runtime_smoke_reset"),
                        ["failures"] = new JsonArray()
                    }
                };
            }
            bool unconfirmed = _cleanupUnconfirmed is not null || _directCleanupUnconfirmed || workerRetained is not null;
            string status = active ? "BLOCKED" : unconfirmed ? "FAIL" : "PASS";
            string reason = active ? "runtime smoke run is still active" :
                workerRetained is not null ? "runtime smoke cleanup is unconfirmed: " + workerRetained :
                unconfirmed ? "runtime smoke cleanup is unconfirmed" : "runtime smoke cleanup contract already clean";
            var response = new JsonObject
            {
                ["status"] = status,
                ["reason"] = reason,
                ["contaminated"] = unconfirmed,
                ["scope"] = "current_host_process",
                ["cleanup_contract"] = new JsonObject
                {
                    ["status"] = status,
                    ["required_before"] = unconfirmed,
                    ["attempted"] = new JsonArray(),
                    ["failures"] = workerRetained is not null ? new JsonArray(workerRetained) : new JsonArray()
                }
            };
            if (_active is Run run && SameOwner(run, owner)) response["run_id"] = run.Id;
            else if (_cleanupUnconfirmed is Run failed && SameOwner(failed, owner)) response["run_id"] = failed.Id;
            if (_cleanupUnconfirmed is { } pending && SameOwner(pending, owner) && pending.CleanupReason is { } pendingReason)
            {
                var contract = response["cleanup_contract"]!.AsObject();
                contract["reason"] = pendingReason;
                contract["next_action"] = "runtime_smoke_cleanup_contract";
            }
            if (unconfirmed) response["next_step"] = "Inspect the failed runtime smoke result and close the native host after owned work drains; a new host does not prove previous cleanup.";
            return response;
        }
    }

    public async Task<JsonObject> WaitForResultAsync(string runId, string? owner, int timeoutMs, int pollIntervalMs, int afterCursor, int eventLimit, CancellationToken cancellationToken)
    {
        Run? run;
        lock (_gate)
            run = Find(runId, owner);
        if (run is null)
            return MissingBundle(runId, afterCursor, eventLimit);

        var started = _clock.GetTimestamp();
        var timeout = TimeSpan.FromMilliseconds(timeoutMs);
        var interval = TimeSpan.FromMilliseconds(Math.Max(1, pollIntervalMs));
        while (true)
        {
            cancellationToken.ThrowIfCancellationRequested();
            JsonObject bundle;
            lock (_gate)
            {
                bundle = Bundle(run, afterCursor, eventLimit);
                if (run.Result is not null) return bundle;
            }
            var remaining = timeout - _clock.GetElapsedTime(started);
            if (remaining <= TimeSpan.Zero)
            {
                bundle["status"] = "BLOCKED";
                bundle["reason"] = "runtime smoke wait timed out";
                bundle["next_step"] = "Poll again with runtime_smoke_evidence_bundle or increase timeout_ms.";
                return bundle;
            }
            await Task.Delay(remaining < interval ? remaining : interval, _clock, cancellationToken).ConfigureAwait(false);
        }
    }

    public Task<JsonObject> StopAsync(string runId, string? owner, CancellationToken cancellationToken)
    {
        Run? run;
        lock (_gate) run = Find(runId, owner);
        return run is null ? Task.FromResult(NotFound(runId)) : StopRunAsync(run, cancellationToken);
    }

    internal bool HasOwnedDebuggerCleanup(string? owner)
    {
        lock (_gate)
        {
            Execution? run = (Execution?)_active ?? _direct;
            return run is { Effect: { } effect } && SameOwner(run, owner) &&
                (effect.PlanCleanup is not null || effect.V1 is not null || effect.Tracepoints is not null);
        }
    }

    internal async Task<(JsonObject? Result, bool RequiresDebuggerDrain)> StopActiveAsync(string? owner, CancellationToken cancellationToken)
    {
        Run? run;
        DirectRun? direct;
        bool cancel = false;
        lock (_gate)
        {
            run = _active is Run active && SameOwner(active, owner) ? active : null;
            direct = _direct is DirectRun pending && SameOwner(pending, owner) ? pending : null;
            cancel = direct?.RequestStop() == true;
        }
        if (run is not null)
        {
            var payload = await StopRunAsync(run, cancellationToken).ConfigureAwait(false);
            return DrainReceipt(run, (bool?)payload["final"] == true, payload["cleanup"]);
        }
        if (direct is null) return (null, false);
        if (cancel) Cancel(direct);
        await WaitForStopAsync(direct, cancellationToken).ConfigureAwait(false);
        lock (_gate)
            return DrainReceipt(direct, direct.Completion.Task.IsCompleted, direct.Cleanup);

        static (JsonObject Result, bool RequiresDebuggerDrain) DrainReceipt(Execution execution, bool final, JsonNode? cleanup) =>
            (new JsonObject
            {
                ["final"] = final,
                ["graceful_stop_unconfirmed"] = final && GracefulStopUnconfirmed(execution.Effect?.PlanCleanupEvidence ?? cleanup),
            }, execution.Effect?.RequiresDebuggerDrain == true);
    }

    private static bool GracefulStopUnconfirmed(JsonNode? cleanup) =>
        FailedGracefulStop(cleanup?["debug_stop"]) ||
        cleanup?["failures"] is JsonArray failures && failures.OfType<JsonObject>().Any(static failure =>
            FailedStopStep(failure) || Text(failure["kind"]) == "case.cleanup" &&
            failure["failures"] is JsonArray caseFailures && caseFailures.OfType<JsonObject>().Any(FailedStopStep));

    private static bool FailedStopStep(JsonObject failure) =>
        Text(failure["kind"]) == "debug.stop" && FailedGracefulStop(failure["result"]);

    private static bool FailedGracefulStop(JsonNode? stop) => stop is JsonObject details &&
        Text(details["mode"]) == "graceful" && Text(details["status"]) == "FAIL";

    private async Task<JsonObject> StopRunAsync(Run run, CancellationToken cancellationToken)
    {
        bool cancel = false;
        lock (_gate)
        {
            if (run.Result is not null) return Payload(run);
            if (run.Status != "STOPPING")
            {
                run.Status = "STOPPING";
                AppendEvent(run, "stop_requested", "runtime smoke stop requested");
                run.CancelUsers++;
                cancel = true;
            }
        }
        if (cancel) Cancel(run);
        bool observed = await WaitForStopAsync(run, cancellationToken).ConfigureAwait(false);
        lock (_gate)
        {
            if (!observed && ReferenceEquals(_active, run) && run.Result is null && !run.StopTimedOut)
            {
                run.StopTimedOut = true;
                run.CleanupReason = "runtime smoke stop timed out during cleanup";
                _cleanupUnconfirmed = run;
                AppendEvent(run, "stop_timeout", "runtime smoke stop is still cleaning up");
            }
            return Payload(run);
        }
    }

    private async Task<bool> WaitForStopAsync(Execution run, CancellationToken cancellationToken)
    {
        try
        {
            await run.Completion.Task.WaitAsync(TimeSpan.FromMilliseconds(StopTimeoutMs), _clock, cancellationToken).ConfigureAwait(false);
            return true;
        }
        catch (TimeoutException) { return false; }
    }

    public async Task CloseAsync(CancellationToken cancellationToken)
    {
        Run? run;
        DirectRun? direct;
        bool cancel = false, cancelDirect;
        lock (_gate)
        {
            _closed = true;
            run = _active;
            direct = _direct;
            cancelDirect = direct?.RequestStop() == true;
            if (run is not null && run.Status != "STOPPING")
            {
                run.Status = "STOPPING";
                AppendEvent(run, "stop_requested", "runtime smoke registry closing");
                run.CancelUsers++;
                cancel = true;
            }
        }
        if (cancel) Cancel(run!);
        if (run is not null) await run.Completion.Task.WaitAsync(TimeSpan.FromMilliseconds(StopTimeoutMs), cancellationToken).ConfigureAwait(false);
        if (cancelDirect) Cancel(direct!);
        if (direct is not null) await direct.Completion.Task.WaitAsync(TimeSpan.FromMilliseconds(StopTimeoutMs), cancellationToken).ConfigureAwait(false);
    }

    private async Task ExecuteAsync(Run run, JsonObject plan, Func<JsonObject, CancellationToken, Task<JsonObject>> runner)
    {
        JsonObject result;
        string eventKind;
        try
        {
            result = await runner(plan, run.Cancellation.Token).ConfigureAwait(false);
            eventKind = run.Effect?.V1 is not null && (bool?)result["stopped"] == true ? "stopped"
                : result["exception"] is JsonObject ? "failed" : "completed";
        }
        catch (OperationCanceledException) when (run.Cancellation.IsCancellationRequested)
        {
            result = StoppedResult(run, plan);
            eventKind = "stopped";
        }
        catch (Exception failure)
        {
            var cleanup = run.Effect?.PlanCleanupEvidence;
            result = new JsonObject
            {
                ["status"] = "FAIL",
                ["reason"] = run.Effect?.EvaluationUnresolved == true
                    ? "runtime smoke failed; evaluation may have executed. Do not retry automatically." : "runtime smoke execution failed",
                ["cleanup"] = cleanup is null ? null : run.Effect?.MediaRedactor?.RedactRun(cleanup) ?? cleanup.DeepClone(),
                ["evidence_refs"] = new JsonArray(),
            };
            eventKind = "failed";
            ReportFailure(run.Id, failure);
        }

        Publish(run, result, eventKind);
    }

    private void ReportFailure(string runId, Exception failure)
    {
        var ownAssembly = typeof(LegacyRuntimeSmokeRuns).Assembly;
        var sites = new StackTrace(failure, fNeedFileInfo: false).GetFrames()
            .Select(frame => frame.GetMethod())
            .Where(method => method?.DeclaringType?.Assembly == ownAssembly)
            .Take(8)
            .Select(method => $"{method!.DeclaringType!.Name}.{method.Name}");
        try
        {
            FailureDiagnostic($"Runtime smoke run {runId} failed ({failure.GetType().Name}); host frames: {string.Join(" <- ", sites)}");
        }
        catch (Exception error) when (error is IOException or ObjectDisposedException) { }
    }

    private JsonObject StoppedResult(Execution run, JsonNode? plan)
    {
        var result = LegacyRuntimeSmokeFileRunner.CreateStoppedResult(plan);
        var cleanup = result["cleanup"]!.AsObject();
        var unknownEffect = run.Effect?.EvaluationUnresolved == true;
        var retainedWorker = _fileOwnership.UnresolvedReason;
        var failures = cleanup["failures"]!.AsArray();
        if (unknownEffect) failures.Add("evaluation outcome is unconfirmed");
        if (retainedWorker is not null) failures.Add(retainedWorker);
        if (run.Effect?.TracepointCleanupFailure is { } tracepointFailure) failures.Add(tracepointFailure);
        var reason = unknownEffect ? "runtime smoke stopped; evaluation may have executed. Do not retry automatically." : "runtime smoke run stopped";
        if (failures.Count != 0) cleanup["status"] = "FAIL";
        cleanup["tracepoints_removed"] = run.Effect?.TracepointsRemoved ?? 0;
        if (retainedWorker is not null) cleanup["pending_file_worker"] = retainedWorker;
        if (run.Effect?.PlanCleanupEvidence is { } planCleanup)
            LegacyRuntimeSmokeFileRunner.MergePlanCleanup(cleanup, planCleanup);
        if (run.Effect?.MediaRedactor is { } redactor) result["cleanup"] = redactor.RedactRun(cleanup);
        var elapsed = (long)Stopwatch.GetElapsedTime(run.Started).TotalMilliseconds;
        LegacyRuntimeSmokeFileRunner.UpdateRunSummary(result, "IMPASSE", reason, 0, elapsed);
        return result;
    }

    private void Publish(Run run, JsonObject result, string eventKind)
    {
        lock (_gate)
        {
            if (run.Effect?.V1 is not null && run.Status == "STOPPING" && eventKind == "completed")
            {
                LegacyRuntimeSmokeV1.MarkStopped(result);
                eventKind = "stopped";
            }
            string? cleanupStatus = Text((result["cleanup"] as JsonObject)?["status"]);
            if (NeedsPermanentCleanupHold(result["cleanup"] as JsonObject))
            {
                _cleanupUnconfirmed = run;
                run.CleanupReason ??= Text(result["reason"]) ?? "runtime smoke cleanup is unconfirmed";
            }
            run.Status = eventKind == "stopped" ? "STOPPED" : Text(result["status"]) ?? "FAIL";
            result["run_id"] = run.Id;
            result["lifecycle_status"] = run.Status;
            result["next_cursor"] = run.Events.Count + 1;
            result["oldest_cursor"] = 1;
            result["dropped_count"] = 0;
            result["final"] = true;
            int resultBytes = Encoding.UTF8.GetByteCount(result.ToJsonString());
            if (resultBytes > LegacyRuntimeSmokeFileRunner.MaxEvidenceBytes
                && result["exception"] is JsonObject error && Text(error["message"]) is string message)
            {
                error.Remove("message");
                error["message_length"] = message.EnumerateRunes().Count();
                error["omitted_fields"] = new JsonArray("message");
                if (result["compact"] is JsonObject compact) compact["exception"] = error.DeepClone();
                resultBytes = Encoding.UTF8.GetByteCount(result.ToJsonString());
            }
            if (resultBytes > MaxResultBytes)
            {
                run.Status = "FAIL";
                result = new JsonObject
                {
                    ["status"] = "FAIL",
                    ["reason"] = "runtime smoke result exceeds 256 KiB retention limit",
                    ["run_id"] = run.Id,
                    ["lifecycle_status"] = "FAIL",
                    ["next_cursor"] = run.Events.Count + 1,
                    ["oldest_cursor"] = 1,
                    ["dropped_count"] = 0,
                    ["final"] = true,
                    ["cleanup"] = cleanupStatus is { Length: <= 512 } ? new JsonObject { ["status"] = cleanupStatus } : null,
                    ["evidence_refs"] = new JsonArray()
                };
                eventKind = "failed";
            }
            run.Result = result;
            AppendEvent(run, eventKind, Text(result["reason"]) is string reason && reason.Length > 512 ? reason[..512] + "…" : Text(result["reason"]));
            _active = null;
            _completed.Enqueue(run.Id);
            while (_completed.Count > MaxCompletedRuns) _runs.Remove(_completed.Dequeue());
            Complete(run);
        }
    }

    private static void Complete(Execution run)
    {
        if (run.CancelUsers == 0) run.Cancellation.Dispose();
        run.Completion.SetResult();
    }

    private void Cancel(Execution run)
    {
        try { run.Cancellation.Cancel(); }
        finally
        {
            lock (_gate)
            {
                if (--run.CancelUsers == 0 && run.Completion.Task.IsCompleted) run.Cancellation.Dispose();
            }
        }
    }

    internal void AttachEvidencePack(JsonObject data, string? owner)
    {
        if (Text(data["run_id"]) is not { } id || data["events"] is not JsonArray) return;
        LegacySmokeEvidencePack? pack;
        JsonObject? result;
        Run run;
        lock (_gate)
        {
            if (Find(id, owner) is not { } found) return;
            run = found;
            pack = run.Effect?.DeclaredPack;
            result = (bool?)data["final"] == true ? run.Result : null;
        }
        if (result is not null) pack = LegacySmokeEvidencePack.FromResult(result, pack);
        if (pack is null) return;
        if (run.Effect?.MediaRedactor is { } redactor) pack = pack with { PackId = redactor.RedactLabel(pack.PackId) };

        bool published = result is not null && run.Effect?.DiagnosticProjectRoot is { } project && TryWritePack(run, pack, result, project);
        var descriptor = pack.Descriptor(published);
        data["pack_manifest"] = descriptor;
        if (data["result"] is JsonObject summary) summary["pack_manifest"] = descriptor.DeepClone();
    }

    private bool TryWritePack(Run run, LegacySmokeEvidencePack pack, JsonObject result, string project)
    {
        try
        {
            if (pack.Document(result, run.Effect?.DiagnosticLaunch, out var directory) is not { } document || directory is null) return false;
            var destination = Path.Combine(directory, LegacySmokeEvidencePack.FileName);
            var bytes = JsonSerializer.SerializeToUtf8Bytes(document);
            if (bytes.Length > MaxResultBytes) return false;
            lock (_packGate)
            {
                using var scope = LegacyFixtureWriteScope.Open(project);
                scope.EnsureParentDirectory(destination);
                if (scope.ValidateDestination(destination))
                {
                    using var existing = LegacyFixtureRestoreExecution.OpenBaseline(destination, out _);
                    if (existing.Length > MaxResultBytes || JsonNode.Parse(existing) is not JsonObject current ||
                        LegacySmokeEvidencePack.ExistingRunId(current) is not { } previousId) return false;
                    if (previousId == run.Id) return JsonNode.DeepEquals(current, document);
                    lock (_gate)
                    {
                        if (!_runs.ContainsKey(run.Id) || _runs.TryGetValue(previousId, out var previous) && previous.Started >= run.Started)
                            return false;
                    }
                }
                using var output = scope.OpenDestination(destination);
                output.Write(bytes);
                output.SetLength(output.Position);
            }
            return true;
        }
        catch (Exception error) when (error is JsonException || LegacyFixtureRestoreExecution.IsFileFailure(error))
        {
            return false;
        }
    }

    private Run? Find(string runId, string? owner) =>
        _runs.TryGetValue(runId, out Run? run) && SameOwner(run, owner) ? run : null;

    private static bool SameOwner(Execution run, string? owner) => string.Equals(run.Owner, owner, StringComparison.Ordinal);
    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out string? text) && !string.IsNullOrEmpty(text) ? text : null;

    private static void AppendEvent(Run run, string kind, string? reason)
    {
        var item = new JsonObject
        {
            ["cursor"] = run.Events.Count + 1,
            ["kind"] = kind,
            ["status"] = run.Status,
            ["run_id"] = run.Id,
            ["timestamp"] = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds(),
            ["reason"] = reason
        };
        if (kind == "started") item["plan_name"] = run.PlanName;
        if (run.Result is { } result) item["result_compact"] = result["compact"]?.DeepClone();
        run.Events.Add(item);
    }

    private static JsonObject Payload(Run run, bool includeHistory = true)
    {
        var payload = run.Result is null ? RunningPayload(run) : (JsonObject)run.Result.DeepClone();
        if (run.CleanupReason is { } reason)
        {
            payload["contaminated"] = true;
            payload["cleanup_contract"] = new JsonObject
            {
                ["required"] = true, ["status"] = "REQUIRED", ["reason"] = reason,
                ["run_id"] = run.Id, ["next_action"] = "runtime_smoke_cleanup_contract",
            };
        }
        if (includeHistory && run.Result is null && run.Diagnostics is { } entries)
        {
            var history = new JsonArray();
            payload["app_diagnostics_history"] = history;
            if (entries.Count == 0) return payload;
            // Keep the newest rows that fit the response without advancing or trimming the diagnostic stream.
            long available = LegacyRuntimeSmokeFileRunner.MaxEvidenceBytes;
            available -= LegacyRuntimeSmokeFileRunner.BoundedBytes(payload, available) ?? available;
            int remaining = run.DiagnosticsBytes + entries.Count - 1;
            foreach (var (entry, size) in entries)
            {
                if (remaining <= available) history.Add(entry.DeepClone());
                remaining -= size + 1;
            }
        }
        return payload;
    }

    private static JsonObject RunningPayload(Run run) => new()
    {
        ["status"] = run.Status,
        ["reason"] = "runtime smoke run is still running",
        ["run_id"] = run.Id,
        ["plan_name"] = run.PlanName,
        ["next_cursor"] = run.Events.Count,
        ["oldest_cursor"] = 1,
        ["dropped_count"] = 0,
        ["final"] = false
    };

    private static JsonObject NotFound(string runId) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "runtime smoke run not found",
        ["run_id"] = runId
    };

    private static JsonArray EventPage(Run run, int afterCursor, int limit, bool compact)
    {
        var events = new JsonArray();
        foreach (var item in run.Events)
        {
            if (events.Count == limit) break;
            if (item["cursor"]!.GetValue<int>() > afterCursor)
                events.Add(compact ? LegacyRuntimeSmokeFileRunner.Compact(item) : item.DeepClone());
        }
        return events;
    }

    private static JsonObject Tail(Run run, int afterCursor, int limit)
    {
        var events = EventPage(run, Math.Max(0, afterCursor), Math.Max(0, limit), compact: false);
        return new JsonObject
        {
            ["status"] = run.Status,
            ["run_id"] = run.Id,
            ["events"] = events,
            ["next_cursor"] = run.Events.Count,
            ["oldest_cursor"] = 1,
            ["dropped_count"] = 0,
            ["stale_cursor"] = false,
            ["final"] = run.Result is not null
        };
    }

    private static JsonObject Cursor(Run run, int afterCursor) => new()
    {
        ["run_id"] = run.Id,
        ["after_cursor"] = afterCursor,
        ["next_cursor"] = afterCursor,
        ["oldest_cursor"] = 1,
        ["dropped_count"] = 0,
        ["stale_cursor"] = false
    };

    private static JsonObject EventCursor(int afterCursor, int highWatermark, int limit) => new()
    {
        ["after_cursor"] = afterCursor,
        ["next_cursor"] = highWatermark,
        ["oldest_cursor"] = 1,
        ["dropped_count"] = 0,
        ["stale_cursor"] = false,
        ["limit"] = limit
    };

    private static JsonObject MissingDelta(string runId, int afterCursor, int limit)
    {
        afterCursor = Math.Max(0, afterCursor);
        limit = Math.Max(0, limit);
        return new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "runtime smoke run not found",
            ["run_id"] = runId,
            ["events"] = new JsonArray(),
            ["event_cursor"] = new JsonObject { ["after_cursor"] = afterCursor, ["next_cursor"] = afterCursor, ["oldest_cursor"] = null, ["dropped_count"] = 0, ["stale_cursor"] = false, ["limit"] = limit },
            ["final"] = true,
            ["next_actions"] = new JsonArray("runtime_smoke_run_plan")
        };
    }

    private static JsonObject Bundle(Run run, int afterCursor, int eventLimit)
    {
        afterCursor = Math.Max(0, afterCursor);
        eventLimit = Math.Max(0, eventLimit);
        var events = EventPage(run, afterCursor, eventLimit, compact: true);
        JsonObject payload = Payload(run, includeHistory: false);
        bool final = run.Result is not null;
        var window = EventCursor(afterCursor, run.Events.Count, eventLimit);
        // A live bundle replays buffered progress. Only an explicit mark starts after it.
        if (!final && run.Diagnostics is { } entries)
            window["sources"] = new JsonObject { ["app_diagnostics"] = new LegacySmokeDiagnosticCursor(0, entries.Count).Token() };
        var bundle = new JsonObject
        {
            ["status"] = payload["status"]?.DeepClone(),
            ["reason"] = payload["reason"]?.DeepClone(),
            ["run_id"] = run.Id,
            ["plan_name"] = run.PlanName,
            ["lifecycle_status"] = run.Status,
            ["final"] = final,
            ["events"] = events,
            ["event_cursor"] = window,
            ["result"] = final ? BoundedResult(payload) : null,
            ["evidence_refs"] = (payload["compact"]?["evidence_refs"] ?? payload["evidence_refs"])?.DeepClone() ?? new JsonArray(),
            ["cleanup"] = (payload["compact"]?["cleanup"] ?? payload["cleanup"])?.DeepClone(),
            ["next_actions"] = final ? new JsonArray("runtime_smoke_get_result", "runtime_smoke_run_plan") : new JsonArray("runtime_smoke_wait_for_result", "runtime_smoke_get_result", "runtime_smoke_stop")
        };
        if (payload["diagnostic_launch"] is JsonObject launch)
        {
            bundle["diagnostic_launch"] = launch.DeepClone();
            if (bundle["result"] is JsonObject summary) summary["diagnostic_launch"] = launch.DeepClone();
        }
        if (payload["cleanup_contract"] is { } contract)
        {
            bundle["contaminated"] = true;
            bundle["cleanup_contract"] = contract.DeepClone();
            bundle["next_actions"] = new JsonArray("runtime_smoke_get_result", "runtime_smoke_cleanup_contract");
        }
        return bundle;
    }

    private static JsonObject BoundedResult(JsonObject payload)
    {
        var result = new JsonObject();
        foreach (var key in new[] { "status", "reason", "elapsed_ms", "action_count", "failed_assertions" })
            if (payload.ContainsKey(key)) result[key] = payload[key]?.DeepClone();
        var compact = payload["compact"] as JsonObject;
        result["cleanup"] = (compact?["cleanup"] ?? payload["cleanup"])?.DeepClone();
        result["evidence_refs"] = (compact?["evidence_refs"] ?? payload["evidence_refs"])?.DeepClone();
        if (compact is not null) result["compact"] = compact.DeepClone();
        if (BoundedDebugPreflight(payload["baseline"]) is { } preflight) result["debug_preflight"] = preflight;
        return result;
    }

    private static JsonObject? BoundedDebugPreflight(JsonNode? baseline)
    {
        if (baseline?["steps"] is not JsonArray steps) return null;
        var outcomes = new JsonArray();
        foreach (var step in steps.OfType<JsonObject>())
        {
            if (Text(step["kind"]) != "debug_hygiene_preflight") continue;
            var observed = step["result"]!;
            outcomes.Add(new JsonObject
            {
                ["id"] = step["id"]?.DeepClone(),
                ["kind"] = "debug_hygiene_preflight",
                ["status"] = step["status"]?.DeepClone(),
                ["cleared"] = LegacyRuntimeSmokeFileRunner.Compact(observed["cleared"]) ?? new JsonObject(),
                ["tracepoints_removed"] = observed["tracepoints_removed"]?.DeepClone() ?? 0,
                ["remaining_breakpoints"] = LegacyRuntimeSmokeFileRunner.Compact(observed["remaining_breakpoints"]) ?? new JsonArray(),
                ["cleanup_errors"] = LegacyRuntimeSmokeFileRunner.Compact(observed["cleanup_errors"]) ?? new JsonArray(),
            });
        }
        return outcomes.Count == 0 ? null : new JsonObject
        {
            ["status"] = baseline["status"]?.DeepClone(),
            ["steps"] = LegacyRuntimeSmokeFileRunner.Compact(outcomes),
        };
    }

    private static JsonObject MissingBundle(string runId, int afterCursor, int eventLimit)
    {
        afterCursor = Math.Max(0, afterCursor);
        eventLimit = Math.Max(0, eventLimit);
        return new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "runtime smoke run not found",
            ["run_id"] = runId,
            ["final"] = true,
            ["events"] = new JsonArray(),
            ["event_cursor"] = new JsonObject { ["after_cursor"] = afterCursor, ["next_cursor"] = afterCursor, ["oldest_cursor"] = null, ["dropped_count"] = 0, ["stale_cursor"] = false, ["limit"] = eventLimit },
            ["result"] = null,
            ["evidence_refs"] = new JsonArray(),
            ["cleanup"] = null,
            ["next_actions"] = new JsonArray("runtime_smoke_run_plan")
        };
    }
}
