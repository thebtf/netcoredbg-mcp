using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private const string LegacySmokeTraceGroupPrefix = ":smoke-trace:";
        private const int MaximumSmokeTraceLogBytes = 32 * 1024;

        private readonly record struct LegacySmokeDispatchTrace(LegacyTracepoint Point, LegacyTraceHitScope Scope,
            long? Sequence, long Attempts);

        private const string TracePathSegment = "[A-Za-z_][A-Za-z0-9_]*(?:\\[\\s*(?:\\d+|\"[^\"]*\"|'[^']*')\\s*\\])*";
        private const string TraceAtom = "(?:(?:" + TracePathSegment + ")(?:\\." + TracePathSegment + ")*|(?:\\d+(?:\\.\\d+)?|true|false|null|None|\"[^\"]*\"|'[^']*'))";
        private static readonly Regex LegacyV1TraceExpression = new(@"\A\s*[+-]?\s*" + TraceAtom + @"(?:\s*[+*/-]\s*" + TraceAtom + @")*\s*\z",
            RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);

        private HashSet<LegacyTracepoint> AdmitLegacySmokeV1Tracepoints(string? owner) => _legacyTracepoints
            .Where(point => point.Caller == owner && !_legacyGroups.Values.Any(group => group.Tracepoints.Contains(point)))
            .ToHashSet();

        private (LegacyRuntimeSmokeTracepointScope V2, Func<LegacySmokeV1TraceStep, CancellationToken, Task<JsonObject>> RunV1)
            CreateLegacySmokeTracepointScope(long generation, string? sessionId, string? owner, HashSet<LegacyTracepoint>? v1Points = null)
        {
            var guardedGroups = new List<LegacyInstrumentationGroup>();
            var guardedBindings = new Dictionary<JsonObject, LegacyInstrumentationGroup>(ReferenceEqualityComparer.Instance);
            var dispatchTraces = new Dictionary<JsonObject, LegacySmokeDispatchTrace>(ReferenceEqualityComparer.Instance);
            LegacySmokeMediaTransition? dispatchMedia = null;
            var uncertainRemovals = new Dictionary<LegacyInstrumentationGroup, string>();
            var guardedSources = new Dictionary<string, string>(_legacyBreakpointPathComparer);
            string? unresolvedWrite = null;

            bool TryGetSession(out NetCoreDbgSession session, out SessionSlot slot, bool allowDraining = false)
            {
                if (sessionId is not null && _legacySessionGeneration == generation && _legacySessionId == sessionId
                    && !_legacyStarting && !_legacySessionStopActive && (allowDraining || !_legacyDrainingSmoke)
                    && !_legacyAttachClosing && _legacyHasOwner && _legacyOwner == owner
                    && _sessions.TryGetValue(sessionId, out var current) && ReferenceEquals(current, _legacyBreakpointObserverSession)
                    && _slots.TryGetValue(sessionId, out var currentSlot) && !currentSlot.IsClosing && _isUsable(current))
                {
                    session = current;
                    slot = currentSlot;
                    return true;
                }
                session = null!;
                slot = null!;
                return false;
            }

            LegacyRuntimeSmokeTraceHit ReadHit(string id)
            {
                if (!_legacyGate.Wait(0)) return LegacyRuntimeSmokeTraceHit.None;
                try
                {
                    if (_legacyStopping || !TryGetSession(out var session, out _)) return LegacyRuntimeSmokeTraceHit.None;
                    var point = _legacyTracepoints.Find(point => point.Id == id);
                    if (point is not { Armed: true } || point.Caller != owner || point.SmokeHits.Scope != point.HitScope(generation, owner)
                        || !IsLegacyTraceSourceConfirmed(point.File))
                        return LegacyRuntimeSmokeTraceHit.None;
                    var group = _legacyGroups.Values.FirstOrDefault(group => group.Tracepoints.Contains(point));
                    if (group is not null && (!guardedGroups.Contains(group) || uncertainRemovals.ContainsKey(group)))
                        return LegacyRuntimeSmokeTraceHit.None;
                    return LegacyPhysicalBinding(point.File, point.Line)?.Incarnation == point.ObservedIncarnation
                        && session.HasVerifiedLegacyBreakpoint(point.File, point.Line, point.ObservedIncarnation, point.BreakpointId, point.DapLine)
                        ? point.SmokeHits.Outcome : LegacyRuntimeSmokeTraceHit.None;
                }
                finally { _legacyGate.Release(); }
            }

            bool DispatchBindingCurrent(JsonObject probe, LegacySmokeDispatchTrace binding, NetCoreDbgSession session)
            {
                var point = binding.Point;
                return guardedBindings.TryGetValue(probe, out var group) && guardedGroups.Contains(group)
                    && !uncertainRemovals.ContainsKey(group) && _legacyGroups.GetValueOrDefault(group.Name) == group
                    && group.Tracepoints.Contains(point) && _legacyTracepoints.Contains(point) && point.Caller == owner
                    && IsLegacyTraceSourceConfirmed(point.File) && binding.Scope == point.HitScope(generation, owner)
                    && LegacyTraceObservationCurrent(point) && session.HasVerifiedLegacyBreakpoint(point.File, point.Line,
                        binding.Scope.PhysicalIncarnation, point.BreakpointId, point.DapLine);
            }

            async Task MarkBeforeDispatchAsync(LegacySmokeMediaTransition media, CancellationToken token)
            {
                if (!ReferenceEquals(dispatchMedia, media)) return;
                await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    if (!ReferenceEquals(dispatchMedia, media) || _legacyStopping || !TryGetSession(out var session, out _)) return;
                    WithLegacyBreakpointState(() =>
                    {
                        // A breakpoint stop already in progress may not have reached the trace log yet.
                        if (session.CaptureStoppedContext() is { State.StopReason: "breakpoint" }) return false;
                        var sequence = _legacyTraceAppendCount;
                        foreach (var probe in dispatchTraces.Keys.ToArray())
                        {
                            var binding = dispatchTraces[probe];
                            if (DispatchBindingCurrent(probe, binding, session) && binding.Point.SmokeHits.Pending == 0)
                                dispatchTraces[probe] = binding with { Sequence = sequence, Attempts = binding.Point.HitCount };
                        }
                        return true;
                    });
                }
                finally { _legacyGate.Release(); }
            }

            async Task<JsonObject> ObserveAsync(JsonObject? probe, bool guarded, bool after, CancellationToken cancellationToken,
                LegacySmokeV1TracepointStep? legacy = null, LegacySmokeMediaTransition? media = null)
            {
                const string kind = "debug.tracepoint";
                var name = probe?["name"]?.GetValue<string>();
                var result = legacy is not null ? new JsonObject { ["status"] = "BLOCKED", ["operation"] = kind } : new JsonObject
                {
                    ["name"] = string.IsNullOrEmpty(name) ? kind : name,
                    ["kind"] = kind,
                    ["status"] = "BLOCKED",
                    ["value"] = null,
                };
                JsonObject Block(string reason)
                {
                    result["reason"] = reason;
                    return result;
                }
                string path, expression;
                int line;
                if (legacy is not null)
                {
                    (path, line) = legacy.Location;
                    expression = legacy.Expression;
                    if (!LegacyV1TraceExpression.IsMatch(expression))
                    {
                        result["status"] = "FAIL";
                        result["classification"] = "UNSAFE_EXPRESSION";
                        result["file"] = path;
                        result["line"] = line;
                        return Block("unsafe tracepoint expression");
                    }
                }
                else
                {
                    if (probe!["file"] is not JsonValue pathNode || !pathNode.TryGetValue<string>(out var source)
                        || source.Length is 0 or > 4096 || !JsonIntegerInput.TryRead(probe["line"], out var rawLine)
                        || rawLine is < 1 or > int.MaxValue)
                        return Block("Tracepoint source or line is unavailable.");
                    path = source;
                    line = (int)rawLine;
                    expression = probe["expression"]!.GetValue<string>();
                }
                if (Encoding.UTF8.GetByteCount(expression) > 4096)
                    return Block("Tracepoint expression exceeds the retained size limit.");
                cancellationToken.ThrowIfCancellationRequested();
                if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(path, out var file, requireExistingFile: true)
                    || Encoding.UTF8.GetByteCount(file) > 4096)
                    return Block("Tracepoint source is unavailable.");

                await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                try
                {
                    if (legacy is not null && _legacyStopping || !TryGetSession(out var session, out var slot))
                        return Block("No current owned debug session.");
                    if (guarded && !guardedSources.TryAdd(path, file)
                        && !_legacyBreakpointPathComparer.Equals(guardedSources[path], file))
                        return Block("The guarded tracepoint source changed between observations.");
                    if (!IsLegacyTraceSourceConfirmed(file))
                        return Block("Breakpoint application is unconfirmed. Stop the session before changing this source.");

                    var matching = WithLegacyBreakpointState(() => _legacyTracepoints.Where(point =>
                        _legacyBreakpointPathComparer.Equals(point.File, file)
                        && (point.Line == line || ((guarded || legacy is not null) && LegacyTraceObservationCurrent(point) && point.DapLine == line))).ToArray());
                    if (guarded && matching.Any(point => !guardedGroups.Any(group => group.Tracepoints.Contains(point))))
                        return Block("The guarded location already has a caller-owned tracepoint.");
                    if (legacy is not null && matching.Any(point => !OwnsV1Point(point)))
                        return Block("The tracepoint is not a direct point admitted for this caller.");
                    if (legacy is null && matching.Any(point => point.Caller != owner))
                        return Block("The tracepoint is owned by another caller.");
                    if (matching.FirstOrDefault(point => point.Expression != expression) is { } conflicting)
                    {
                        result["classification"] = "TRACEPOINT_POLICY_CONFLICT";
                        if (legacy is not null)
                        {
                            result["file"] = file;
                            result["line"] = line;
                            result["existing_tracepoint_id"] = conflicting.Id;
                        }
                        return Block("existing tracepoint expression conflicts with requested expression");
                    }
                    if (matching.Length > 1)
                        return Block("More than one tracepoint owns this location.");
                    var point = matching.SingleOrDefault();
                    if (media is not null && after && (point is null || !ReferenceEquals(dispatchMedia, media)
                        || !dispatchTraces.TryGetValue(probe!, out var original) || !ReferenceEquals(original.Point, point)))
                        return Block("The original guarded tracepoint is unavailable.");
                    if (!guarded && point is not null && guardedGroups.Any(group => group.Tracepoints.Contains(point)))
                        return Block("The tracepoint is owned by this case's guard.");
                    if (point is null)
                    {
                        var direct = FindLegacyBreakpoint(file, line);
                        if (direct >= 0 && (!string.IsNullOrEmpty(_legacyBreakpoints[direct].Condition)
                                || !string.IsNullOrEmpty(_legacyBreakpoints[direct].HitCondition))
                            || _legacyGroups.Values.SelectMany(static group => group.Breakpoints).Any(candidate =>
                                candidate.Line == line && _legacyBreakpointPathComparer.Equals(candidate.File, file)
                                && (!string.IsNullOrEmpty(candidate.Condition) || !string.IsNullOrEmpty(candidate.HitCondition))))
                            return Block("Tracepoint would change an existing breakpoint predicate.");
                        if (LegacyOwnedBreakpointCount() >= MaximumBreakpointCount || _legacyGroups.Count >= MaximumBreakpointCount)
                            return Block("Breakpoint limit reached.");
                        var incarnation = ++_legacyBreakpointIncarnation;
                        var identity = LegacyPhysicalBinding(file, line)?.Identity ?? incarnation;
                        point = new LegacyTracepoint($"tp-{++_legacyTraceCounter}", file, line, expression, incarnation, identity)
                        { Caller = owner };
                        var group = new LegacyInstrumentationGroup(LegacySmokeTraceGroupPrefix + point.Id);
                        group.Tracepoints.Add(point);
                        var (failure, unknown) = await UpdateLegacySmokeTracepointAsync(session, slot, sessionId!, group, point,
                            remove: false, cancellationToken).ConfigureAwait(false);
                        if (legacy is not null)
                        {
                            result["file"] = file;
                            result["line"] = line;
                            result["tracepoint_id"] = point.Id;
                        }
                        if (!unknown && failure is not null)
                        {
                            if (legacy is not null) result["retained"] = false;
                            return Block(failure);
                        }
                        if (unknown || !TryGetSession(out _, out _, allowDraining: true))
                        {
                            unresolvedWrite = "Tracepoint arming outcome is unknown. Do not retry automatically.";
                            result["status"] = "IMPASSE";
                            result["outcome_unknown"] = true;
                            return Block(unresolvedWrite);
                        }
                        if (guarded) guardedGroups.Add(group);
                        else
                        {
                            _legacyGroups.Remove(group.Name);
                            v1Points?.Add(point);
                        }
                    }
                    if (guarded && guardedGroups.Find(group => group.Tracepoints.Contains(point)) is { } binding)
                        guardedBindings.TryAdd(probe!, binding);
                    if (!WithLegacyBreakpointState(() => LegacyTraceObservationCurrent(point)))
                        return Block("The debugger did not verify this tracepoint.");
                    if (guarded && point.DapLine is int boundLine && _legacyTracepoints.Any(other => !ReferenceEquals(other, point)
                        && _legacyBreakpointPathComparer.Equals(other.File, file) && LegacyTraceObservationCurrent(other)
                        && (other.DapLine ?? other.Line) == boundLine))
                        return Block("The debugger bound the guarded tracepoint to a location already owned by another tracepoint.");
                    LegacySmokeDispatchTrace? dispatchTrace = null;
                    if (media is not null)
                    {
                        if (!after)
                        {
                            if (!ReferenceEquals(dispatchMedia, media))
                            {
                                dispatchTraces.Clear();
                                dispatchMedia = media;
                            }
                            WithLegacyBreakpointState(() =>
                            {
                                var candidate = new LegacySmokeDispatchTrace(point, point.HitScope(generation, owner), null, 0);
                                if (guarded && DispatchBindingCurrent(probe!, candidate, session)) dispatchTraces[probe!] = candidate;
                                return true;
                            });
                        }
                        else if (!_legacyStopping && dispatchTraces.TryGetValue(probe!, out var dispatched)
                            && WithLegacyBreakpointState(() => DispatchBindingCurrent(probe!, dispatched, session)))
                            dispatchTrace = dispatched;
                    }
                    return ProjectLegacySmokeTracepoint(result, probe, point, after, legacy, generation, owner, media, dispatchTrace);
                }
                finally { _legacyGate.Release(); }
            }

            async Task<LegacyRuntimeSmokeTracepointCleanup> CleanupAsync()
            {
                int removed = 0;
                string? failure = unresolvedWrite;
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    foreach (var group in guardedGroups.ToArray())
                    {
                        var observed = await RemoveUnderGateAsync(group).ConfigureAwait(false);
                        removed += observed.Removed;
                        failure ??= observed.Failure;
                    }
                    guardedBindings.Clear();
                    dispatchTraces.Clear();
                    dispatchMedia = null;
                    guardedSources.Clear();
                    unresolvedWrite = null;
                    return new LegacyRuntimeSmokeTracepointCleanup(removed, failure);
                }
                finally { _legacyGate.Release(); }
            }

            async Task<LegacyRuntimeSmokeTracepointCleanup> RemoveAsync(IReadOnlyList<JsonObject> probes)
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    foreach (var probe in probes)
                        if (guardedBindings.TryGetValue(probe, out var group) && guardedGroups.Contains(group))
                            return await RemoveUnderGateAsync(group).ConfigureAwait(false);
                    return default;
                }
                finally { _legacyGate.Release(); }
            }

            async Task<LegacyRuntimeSmokeTracepointCleanup> RemoveExactAsync(string id)
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    if (!TryGetSession(out _, out _, allowDraining: true))
                        return new(0, "Tracepoint cleanup no longer owns the original debug session.");
                    if (_legacyTracepoints.Find(point => point.Id == id) is not { } point) return default;
                    if (point.Caller != owner || _legacyGroups.Values.Any(group => group.Tracepoints.Contains(point)))
                        return new(0, "The tracepoint is not a direct point owned by this caller.");
                    return (await RemovePointUnderGateAsync(point, null, CancellationToken.None).ConfigureAwait(false)).Cleanup;
                }
                finally { _legacyGate.Release(); }
            }

            async Task<LegacyRuntimeSmokeTracepointCleanup> RemoveUnderGateAsync(LegacyInstrumentationGroup group)
            {
                if (uncertainRemovals.TryGetValue(group, out var failure)) return new(0, failure);
                var (cleanup, unknown) = await RemovePointUnderGateAsync(group.Tracepoints[0], group, CancellationToken.None).ConfigureAwait(false);
                if (cleanup.Removed != 0) guardedGroups.Remove(group);
                else if (unknown && cleanup.Failure is { } unconfirmed) uncertainRemovals.Add(group, unconfirmed);
                return cleanup;
            }

            async Task<(LegacyRuntimeSmokeTracepointCleanup Cleanup, bool Unknown)> RemovePointUnderGateAsync(
                LegacyTracepoint point, LegacyInstrumentationGroup? group, CancellationToken token)
            {
                if (!TryGetSession(out var session, out var slot, allowDraining: true)
                    || (group is not null && (!_legacyGroups.TryGetValue(group.Name, out var current) || !ReferenceEquals(group, current)))
                    || !_legacyTracepoints.Contains(point))
                    return (new(0, $"Tracepoint {point.Id} removal was not confirmed in its original debug session."), false);
                var (error, unknown) = await UpdateLegacySmokeTracepointAsync(session, slot, sessionId!, group, point,
                    remove: true, token).ConfigureAwait(false);
                if (unknown)
                    return (new(0, error ?? $"Tracepoint {point.Id} removal outcome is unknown. Do not retry automatically."), true);
                return error is null ? (new(1, null), false) : (new(0, $"Tracepoint {point.Id} cleanup failed. {error}"), false);
            }

            bool OwnsV1Point(LegacyTracepoint point) => v1Points!.Contains(point) && point.Caller == owner &&
                !_legacyGroups.Values.Any(group => group.Tracepoints.Contains(point));

            async Task<JsonObject> RunV1Async(LegacySmokeV1TraceStep step, CancellationToken token)
            {
                if (step is LegacySmokeV1TracepointStep observe)
                    return await ObserveAsync(null, guarded: false, after: false, token, observe).ConfigureAwait(false);

                await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    token.ThrowIfCancellationRequested();
                    bool idle = sessionId is null && _legacySessionGeneration == generation && _legacySessionId is null &&
                        !_legacyHasOwner && !_legacyStarting && !_legacySessionStopActive && !_legacyDrainingSmoke && !_legacyAttachClosing &&
                        _legacyBreakpointSessionId is null && LegacyIdleCleanupConfirmed();
                    if (_legacyStopping || !idle && !TryGetSession(out _, out _))
                        return Block("No current owned debug session.");
                    if (step is LegacySmokeV1TraceClearStep)
                    {
                        int cleared = 0, retained = _legacyTraceLog.Count;
                        for (int i = 0; i < retained; i++)
                        {
                            var entry = _legacyTraceLog.Dequeue();
                            if (entry.Caller == owner) cleared++;
                            else _legacyTraceLog.Enqueue(entry);
                        }
                        _legacyTraceDropCount += cleared;
                        return new JsonObject { ["status"] = "PASS", ["cleared"] = cleared };
                    }

                    var remove = (LegacySmokeV1TraceRemoveStep)step;
                    LegacyTracepoint[] matches = FindRemovalTargets(remove);
                    if (matches.Length == 0)
                        return new JsonObject { ["status"] = "PASS", ["removed"] = false, ["tracepoint_id"] = remove.Id };
                    if (matches.Length > 1) return Block("More than one tracepoint owns this location. Use an exact tracepoint ID.");
                    var point = matches[0];
                    if (!OwnsV1Point(point)) return Block("The tracepoint is not a direct point admitted for this caller.");
                    if (idle)
                    {
                        if (!IsLegacyTraceSourceConfirmed(point.File))
                            return Block("Breakpoint application is unconfirmed. Do not retry automatically.", "IMPASSE", unknown: true);
                        _legacyTracepoints.Remove(point);
                        _legacyTraceRevision++;
                        _legacyResources.SignalBreakpoints();
                    }
                    else
                    {
                        var (removed, unknown) = await RemovePointUnderGateAsync(point, null, token).ConfigureAwait(false);
                        if (removed.Failure is { } failure)
                        {
                            var unconfirmed = Block(failure, unknown ? "IMPASSE" : "BLOCKED", unknown);
                            unconfirmed["tracepoint_id"] = point.Id;
                            return unconfirmed;
                        }
                    }
                    return new JsonObject
                    {
                        ["status"] = "PASS", ["removed"] = true, ["tracepoint_id"] = point.Id,
                        ["file"] = point.File, ["line"] = point.Line, ["hit_count"] = point.HitCount,
                    };
                }
                finally { _legacyGate.Release(); }

                JsonObject Block(string reason, string status = "BLOCKED", bool unknown = false)
                {
                    var result = new JsonObject { ["status"] = status, ["operation"] = step.Name, ["reason"] = reason };
                    if (unknown) result["outcome_unknown"] = true;
                    return result;
                }
            }

            LegacyTracepoint[] FindRemovalTargets(LegacySmokeV1TraceRemoveStep remove)
            {
                if (_legacyTracepoints.Find(point => point.Id == remove.Id) is { } exact) return [exact];
                if (remove.Location is { } location && AtLocation(location) is { Length: > 0 } matches) return matches;
                int separator = remove.Id.LastIndexOf(':');
                return separator > 0 && int.TryParse(remove.Id.AsSpan(separator + 1), NumberStyles.Integer,
                    CultureInfo.InvariantCulture, out int line) && line > 0 ? AtLocation(new(remove.Id[..separator], line)) : [];
            }

            LegacyTracepoint[] AtLocation(LegacySmokeV1TraceLocation location)
            {
                if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(location.File, out var file, requireExistingFile: false))
                    return [];
                return WithLegacyBreakpointState(() =>
                {
                    var atLine = _legacyTracepoints.Where(point => point.Line == location.Line ||
                        point.DapLine == location.Line && LegacyTraceObservationCurrent(point)).ToArray();
                    var exact = atLine.Where(point => _legacyBreakpointPathComparer.Equals(point.File, file)).ToArray();
                    if (exact.Length != 0 || location.File.AsSpan().IndexOfAny('\\', '/', ':') >= 0) return exact;
                    var name = Path.GetFileName(file);
                    return atLine.Where(point => _legacyBreakpointPathComparer.Equals(Path.GetFileName(point.File), name)).ToArray();
                });
            }

            return (new((probe, guarded, after, token, media) => ObserveAsync(probe, guarded, after, token, media: media),
                ReadHit, RemoveAsync, RemoveExactAsync, CleanupAsync, MarkBeforeDispatchAsync), RunV1Async);
        }

        private async Task<(string? Failure, bool Unknown)> UpdateLegacySmokeTracepointAsync(NetCoreDbgSession session,
            SessionSlot slot, string sessionId, LegacyInstrumentationGroup? group, LegacyTracepoint point, bool remove,
            CancellationToken cancellationToken)
        {
            if (!_legacyBreakpointGate.Wait(0)) return ("A breakpoint update is already in progress.", false);
            _legacyBreakpointSessionId = sessionId;
            try
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (remove && !IsLegacyTraceSourceConfirmed(point.File))
                    return ($"Tracepoint {point.Id} cannot be removed while its source has an unconfirmed breakpoint update.", true);
                var lease = slot.TryAcquire();
                if (lease is null) return ("The original debug session no longer accepts breakpoint updates.", false);
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                if (!remove)
                {
                    // A new point stays in the group until DAP confirms it. Confirmed stop
                    // then retires any uncertain intent, even for an unguarded probe.
                    if (group is not null) _legacyGroups.Add(group.Name, group);
                    _legacyTracepoints.Add(point);
                    _legacyTraceManagerCreated = true;
                }
                _legacyTraceRevision++;
                var lines = remove
                    ? SnapshotLegacyBreakpointLines(point.File, group, point)
                    : SnapshotLegacyBreakpointLines(point.File);
                MarkLegacyBreakpointUnconfirmed(point.File);
                _legacyGroupUnconfirmedFiles.Add(point.File);
                DapBreakpointUpdateResult? update = null;
                var drain = false;
                _legacyGate.Release();
                try
                {
                    update = await session.ReplaceBreakpointsAsync(point.File, point.Line, remove, lines, operation.Token).ConfigureAwait(false);
                    drain = update.RequiresDrain;
                }
                catch (DapBreakpointCanceledException exception)
                {
                    drain = exception.RequiresDrain;
                    if (!drain) update = exception.ConfirmedResult ?? DapBreakpointUpdateResult.Unavailable;
                }
                catch (OperationCanceledException) when (operation.IsCancellationRequested)
                {
                    update = DapBreakpointUpdateResult.Unavailable;
                }
                catch (Exception) { drain = true; }
                finally
                {
                    lease.Dispose();
                    if (drain) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                }

                if (update is null || drain || _legacySessionId != sessionId || slot.IsClosing)
                    return (null, true);
                var expectedOutcome = remove ? DapBreakpointUpdateOutcome.Removed : DapBreakpointUpdateOutcome.Added;
                if (update.Outcome != expectedOutcome && update.Outcome is not (DapBreakpointUpdateOutcome.Refused
                    or DapBreakpointUpdateOutcome.Unsupported or DapBreakpointUpdateOutcome.LimitReached or DapBreakpointUpdateOutcome.Unavailable))
                    return (null, true);
                _legacyGroupUnconfirmedFiles.Remove(point.File);
                _legacyUnconfirmedBreakpointFiles.Remove(point.File);
                var applied = update.Outcome == expectedOutcome;
                if ((remove && applied) || (!remove && !applied))
                {
                    if (group is not null) _legacyGroups.Remove(group.Name);
                    _legacyTracepoints.Remove(point);
                }
                _legacyResources.SignalBreakpoints();
                WithLegacyBreakpointState(() => true);
                return applied
                    ? (null, false)
                    : ($"Debugger did not apply the tracepoint replacement ({update.Outcome}).", false);
            }
            finally
            {
                _legacyBreakpointSessionId = null;
                _legacyBreakpointGate.Release();
            }
        }

        private JsonObject ProjectLegacySmokeTracepoint(JsonObject result, JsonObject? probe, LegacyTracepoint point, bool after,
            LegacySmokeV1TracepointStep? legacy, long generation, string? owner, LegacySmokeMediaTransition? media,
            LegacySmokeDispatchTrace? dispatchTrace)
        {
            var scope = point.HitScope(generation, owner);
            bool selectedAfter = media is not null && after;
            var entries = _legacyTraceLog.Where(entry => entry.tracepoint_id == point.Id &&
                (legacy is not null || entry.SmokeScope == scope) &&
                (!selectedAfter || dispatchTrace?.Sequence is long sequence && entry.Sequence > sequence)).ToArray();
            var newestFirst = new List<JsonNode?>();
            int bytes = 2;
            for (int index = entries.Length - 1; index >= 0; index--)
            {
                var entry = entries[index];
                var encoded = JsonSerializer.SerializeToUtf8Bytes(media is null ? entry : entry with
                { value = LegacySmokeMediaRedactor.Replacement, expression = LegacySmokeMediaRedactor.Replacement });
                if (bytes + encoded.Length + 1 > MaximumSmokeTraceLogBytes) break;
                bytes += encoded.Length + 1;
                newestFirst.Add(JsonNode.Parse(encoded));
            }
            var logs = new JsonArray();
            for (int index = newestFirst.Count - 1; index >= 0; index--) logs.Add(newestFirst[index]);
            result["evidence_ref"] = $"tracepoint:{point.Id}";
            if (logs.Count < entries.Length) result["logs_truncated"] = true;
            result["status"] = "PASS";
            if (legacy is not null)
            {
                result.Remove("operation");
                result["tracepoint_id"] = point.Id;
                result["file"] = point.File;
                result["line"] = point.Line;
                result["expression"] = point.Expression;
                result["phase"] = legacy.TracePhase;
                result["hit_count"] = point.HitCount;
                result["logs"] = logs;
                return result;
            }
            var hits = point.SmokeHits.Scope == scope ? point.SmokeHits : default;
            long recorded = media is null ? hits.Recorded : selectedAfter ? entries.LongLength : 0;
            var value = new JsonObject { ["hit_count"] = recorded, ["logs"] = logs };
            result["value"] = value;
            var outcome = hits.Outcome;
            if (selectedAfter)
            {
                if (dispatchTrace is not { Sequence: not null } boundary || point.HitCount - boundary.Attempts != recorded
                    || logs.Count != entries.Length)
                {
                    result["status"] = "BLOCKED";
                    result["reason"] = "original tracepoint dispatch evidence is unavailable or incomplete";
                    return result;
                }
                outcome = LegacyRuntimeSmokeTraceHit.None;
                foreach (var entry in entries)
                {
                    if (entry.SmokeFailure == LegacyRuntimeSmokeTraceHit.None) continue;
                    outcome = entry.SmokeFailure;
                    if (outcome == LegacyRuntimeSmokeTraceHit.ExpressionFailed) break;
                }
                if (recorded == 1 && outcome == LegacyRuntimeSmokeTraceHit.None)
                    media!.ObserveTrace(probe!, new(entries[0].value, entries[0].thread_id));
            }
            else if (media is not null) outcome = LegacyRuntimeSmokeTraceHit.None;
            if (LegacyRuntimeSmokeTraceHitFailure.Describe(outcome) is { } failure)
            {
                result["status"] = "BLOCKED";
                result["classification"] = failure.Classification;
                result["reason"] = failure.Reason;
            }
            else if (after && outcome == LegacyRuntimeSmokeTraceHit.Pending)
            {
                result["status"] = "BLOCKED";
                result["reason"] = "tracepoint hit has no recorded evaluation result";
            }
            else if (probe!.TryGetPropertyValue("expected_hit_count", out var count))
            {
                long expected;
                bool numeric = count is JsonValue countValue && countValue.TryGetValue<string>(out var text)
                    ? long.TryParse(text, System.Globalization.NumberStyles.Integer, System.Globalization.CultureInfo.InvariantCulture, out expected)
                    : JsonIntegerInput.TryRead(count, out expected);
                if (!numeric)
                {
                    result["status"] = "FAIL";
                    result["reason"] = "invalid expected_hit_count";
                    return result;
                }
                var expectedValue = new JsonObject { ["hit_count"] = expected };
                var route = probe["expected_route"]?.GetValue<string>();
                if (!string.IsNullOrEmpty(route)) expectedValue["route"] = route;
                result["expected"] = expectedValue;
                if (after && expected > 0 && recorded == 0 && !string.IsNullOrEmpty(route))
                {
                    result["status"] = "BLOCKED";
                    result["classification"] = "NO_ROUTE_HIT";
                    result["reason"] = "expected tracepoint route was not hit";
                    result["next_step"] = "Verify handler routing before blaming the debugger.";
                }
                else if (after && recorded != expected)
                {
                    result["status"] = "FAIL";
                    result["reason"] = "tracepoint hit count did not match";
                }
            }
            else if (probe.TryGetPropertyValue("expected", out var expectedPayload) || probe.TryGetPropertyValue("expect", out expectedPayload))
            {
                result["expected"] = media is null ? expectedPayload?.DeepClone() : LegacySmokeMediaRedactor.Replacement;
                if (after)
                {
                    var actual = media is null ? value : new JsonObject
                    {
                        ["hit_count"] = recorded,
                        ["logs"] = JsonSerializer.SerializeToNode(entries),
                    };
                    bool matches = expectedPayload is JsonValue expectedNode && expectedNode.TryGetValue<string>(out var pattern)
                        && pattern.StartsWith("contains:", StringComparison.Ordinal)
                        ? LegacyRuntimeSmokeV2.PyString(actual).Contains(pattern[9..], StringComparison.Ordinal)
                        : JsonNode.DeepEquals(actual, expectedPayload);
                    if (!matches)
                    {
                        result["status"] = "FAIL";
                        result["reason"] = "expected value did not match";
                    }
                }
            }
            return result;
        }
    }
}
