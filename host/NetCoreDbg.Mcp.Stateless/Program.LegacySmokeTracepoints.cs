using System.Text;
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

        private LegacyRuntimeSmokeTracepointScope CreateLegacySmokeTracepointScope(long generation, string? sessionId, string? owner)
        {
            var guardedGroups = new List<LegacyInstrumentationGroup>();
            var guardedBindings = new Dictionary<JsonObject, LegacyInstrumentationGroup>(ReferenceEqualityComparer.Instance);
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

            bool HasHit(string id)
            {
                if (!_legacyGate.Wait(0)) return false;
                try
                {
                    if (_legacyStopping || !TryGetSession(out var session, out _)) return false;
                    var point = _legacyTracepoints.Find(point => point.Id == id);
                    if (point is null || point.LastOwnedHit != (generation, owner) || !IsLegacyTraceSourceConfirmed(point.File))
                        return false;
                    var group = _legacyGroups.Values.FirstOrDefault(group => group.Tracepoints.Contains(point));
                    if (group is null ? point.Caller != owner : !guardedGroups.Contains(group)) return false;
                    var physical = SnapshotLegacyBreakpointLines(point.File).FirstOrDefault(line => line.Line == point.Line);
                    return session.HasVerifiedLegacyBreakpoint(point.File, point.Line, physical.Incarnation);
                }
                finally { _legacyGate.Release(); }
            }

            async Task<JsonObject> ObserveAsync(JsonObject probe, bool guarded, bool after, CancellationToken cancellationToken)
            {
                const string kind = "debug.tracepoint";
                var name = probe["name"]?.GetValue<string>();
                var result = new JsonObject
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
                if (probe["file"] is not JsonValue pathNode || !pathNode.TryGetValue<string>(out var path)
                    || path.Length is 0 or > 4096 || !JsonIntegerInput.TryRead(probe["line"], out var rawLine)
                    || rawLine is < 1 or > int.MaxValue)
                    return Block("Tracepoint source or line is unavailable.");
                var line = (int)rawLine;
                var expression = probe["expression"]!.GetValue<string>();
                if (Encoding.UTF8.GetByteCount(expression) > 4096)
                    return Block("Tracepoint expression exceeds the retained size limit.");
                cancellationToken.ThrowIfCancellationRequested();
                if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(path, out var file, requireExistingFile: true)
                    || Encoding.UTF8.GetByteCount(file) > 4096)
                    return Block("Tracepoint source is unavailable.");

                await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                try
                {
                    if (!TryGetSession(out var session, out var slot))
                        return Block("No current owned debug session.");
                    if (guarded && !guardedSources.TryAdd(path, file)
                        && !_legacyBreakpointPathComparer.Equals(guardedSources[path], file))
                        return Block("The guarded tracepoint source changed between observations.");
                    if (!IsLegacyTraceSourceConfirmed(file))
                        return Block("Breakpoint application is unconfirmed. Stop the session before changing this source.");

                    var matching = WithLegacyBreakpointState(() => _legacyTracepoints.Where(point =>
                        _legacyBreakpointPathComparer.Equals(point.File, file)
                        && (point.Line == line || (guarded && LegacyTraceObservationCurrent(point) && point.DapLine == line))).ToArray());
                    if (guarded && matching.Any(point => !guardedGroups.Any(group => group.Tracepoints.Contains(point))))
                        return Block("The guarded location already has a caller-owned tracepoint.");
                    if (matching.Any(point => point.Expression != expression))
                    {
                        result["classification"] = "TRACEPOINT_POLICY_CONFLICT";
                        return Block("existing tracepoint expression conflicts with requested expression");
                    }
                    if (matching.Length > 1)
                        return Block("More than one tracepoint owns this location.");
                    var point = matching.SingleOrDefault();
                    if (!guarded && point is not null && guardedGroups.Any(group => group.Tracepoints.Contains(point)))
                        return Block("The tracepoint is owned by this case's guard.");
                    if (point is null)
                    {
                        if (!LegacyOwnersCompatible(file, line, addTrace: true))
                            return Block("Tracepoint conflicts with an existing breakpoint predicate.");
                        var direct = FindLegacyBreakpoint(file, line);
                        if (direct >= 0 && (!string.IsNullOrEmpty(_legacyBreakpoints[direct].Condition)
                            || !string.IsNullOrEmpty(_legacyBreakpoints[direct].HitCondition)))
                            return Block("Tracepoint would change an existing breakpoint predicate.");
                        if (LegacyOwnedBreakpointCount() >= MaximumBreakpointCount || _legacyGroups.Count >= MaximumBreakpointCount)
                            return Block("Breakpoint limit reached.");
                        var incarnation = ++_legacyBreakpointIncarnation;
                        var identity = LegacyPhysicalIdentity(file, line) ?? incarnation;
                        point = new LegacyTracepoint($"tp-{++_legacyTraceCounter}", file, line, expression, incarnation, identity);
                        var group = new LegacyInstrumentationGroup(LegacySmokeTraceGroupPrefix + point.Id);
                        group.Tracepoints.Add(point);
                        var (failure, unknown) = await UpdateLegacySmokeTracepointAsync(session, slot, sessionId!, group, point,
                            remove: false, cancellationToken).ConfigureAwait(false);
                        if (!unknown && failure is not null) return Block(failure);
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
                            point.Caller = owner;
                            _legacyGroups.Remove(group.Name);
                        }
                    }
                    if (guarded && guardedGroups.Find(group => group.Tracepoints.Contains(point)) is { } binding)
                        guardedBindings.TryAdd(probe, binding);
                    if (!WithLegacyBreakpointState(() => LegacyTraceObservationCurrent(point)))
                        return Block("The debugger did not verify this tracepoint.");
                    if (guarded && point.DapLine is int boundLine && _legacyTracepoints.Any(other => !ReferenceEquals(other, point)
                        && _legacyBreakpointPathComparer.Equals(other.File, file) && LegacyTraceObservationCurrent(other)
                        && (other.DapLine ?? other.Line) == boundLine))
                        return Block("The debugger bound the guarded tracepoint to a location already owned by another tracepoint.");
                    return ProjectLegacySmokeTracepoint(result, probe, point, after);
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
                    foreach (var group in guardedGroups)
                    {
                        var observed = await RemoveUnderGateAsync(group).ConfigureAwait(false);
                        removed += observed.Removed;
                        failure ??= observed.Failure;
                    }
                    guardedGroups.Clear();
                    guardedBindings.Clear();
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
                        if (guardedBindings.TryGetValue(probe, out var group) && guardedGroups.Remove(group))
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
                    return await RemovePointUnderGateAsync(point, null).ConfigureAwait(false);
                }
                finally { _legacyGate.Release(); }
            }

            Task<LegacyRuntimeSmokeTracepointCleanup> RemoveUnderGateAsync(LegacyInstrumentationGroup group) =>
                RemovePointUnderGateAsync(group.Tracepoints[0], group);

            async Task<LegacyRuntimeSmokeTracepointCleanup> RemovePointUnderGateAsync(LegacyTracepoint point, LegacyInstrumentationGroup? group)
            {
                if (!TryGetSession(out var session, out var slot, allowDraining: true)
                    || (group is not null && (!_legacyGroups.TryGetValue(group.Name, out var current) || !ReferenceEquals(group, current)))
                    || !_legacyTracepoints.Contains(point))
                    return new(0, $"Tracepoint {point.Id} removal was not confirmed in its original debug session.");
                if (!IsLegacyTraceSourceConfirmed(point.File))
                    return new(0, $"Tracepoint {point.Id} cannot be removed while its source has an unconfirmed breakpoint update.");
                var (error, unknown) = await UpdateLegacySmokeTracepointAsync(session, slot, sessionId!, group, point,
                    remove: true, CancellationToken.None).ConfigureAwait(false);
                if (unknown || !TryGetSession(out _, out _, allowDraining: true))
                    return new(0, $"Tracepoint {point.Id} removal outcome is unknown. Do not retry automatically.");
                return error is null ? new(1, null) : new(0, $"Tracepoint {point.Id} cleanup failed. {error}");
            }

            return new LegacyRuntimeSmokeTracepointScope(ObserveAsync, HasHit, RemoveAsync, RemoveExactAsync, CleanupAsync);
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

        private JsonObject ProjectLegacySmokeTracepoint(JsonObject result, JsonObject probe, LegacyTracepoint point, bool after)
        {
            var entries = _legacyTraceLog.Where(entry => entry.tracepoint_id == point.Id).ToArray();
            var newestFirst = new List<JsonNode?>();
            int bytes = 2;
            for (int index = entries.Length - 1; index >= 0; index--)
            {
                var encoded = JsonSerializer.SerializeToUtf8Bytes(entries[index]);
                if (bytes + encoded.Length + 1 > MaximumSmokeTraceLogBytes) break;
                bytes += encoded.Length + 1;
                newestFirst.Add(JsonNode.Parse(encoded));
            }
            var logs = new JsonArray();
            for (int index = newestFirst.Count - 1; index >= 0; index--) logs.Add(newestFirst[index]);
            var value = new JsonObject { ["hit_count"] = point.HitCount, ["logs"] = logs };
            result["value"] = value;
            result["evidence_ref"] = $"tracepoint:{point.Id}";
            if (logs.Count < entries.Length) result["logs_truncated"] = true;
            result["status"] = "PASS";
            if (entries.Any(entry => entry.value.StartsWith("<error:", StringComparison.Ordinal) || entry.value == "<timeout>"))
            {
                result["status"] = "BLOCKED";
                result["classification"] = "TRACEPOINT_EXPRESSION_ERROR";
                result["reason"] = "tracepoint expression evaluation failed";
            }
            else if (entries.Any(entry => entry.value == "<rate limited>"))
            {
                result["status"] = "BLOCKED";
                result["classification"] = "TRACEPOINT_RATE_LIMITED";
                result["reason"] = "tracepoint rate limit prevented reliable route evidence";
            }
            else if (probe.TryGetPropertyValue("expected_hit_count", out var count))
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
                if (after && expected > 0 && point.HitCount == 0 && !string.IsNullOrEmpty(route))
                {
                    result["status"] = "BLOCKED";
                    result["classification"] = "NO_ROUTE_HIT";
                    result["reason"] = "expected tracepoint route was not hit";
                    result["next_step"] = "Verify handler routing before blaming the debugger.";
                }
                else if (after && point.HitCount != expected)
                {
                    result["status"] = "FAIL";
                    result["reason"] = "tracepoint hit count did not match";
                }
            }
            else if (probe.TryGetPropertyValue("expected", out var expectedPayload) || probe.TryGetPropertyValue("expect", out expectedPayload))
            {
                result["expected"] = expectedPayload?.DeepClone();
                if (after && !JsonNode.DeepEquals(value, expectedPayload))
                {
                    result["status"] = "FAIL";
                    result["reason"] = "expected value did not match";
                }
            }
            return result;
        }
    }
}
