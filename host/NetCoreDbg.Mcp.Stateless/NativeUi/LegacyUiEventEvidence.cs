using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// Released polling event evidence: a bounded buffer records the difference between two
/// successive <c>ui_query</c> payloads from one stored selector. Nothing here reads a
/// window or installs a hook; the caller supplies each observation.
/// </summary>
internal sealed class LegacyUiEventBufferStore
{
    internal const int MaximumEvents = 20;
    internal static readonly string[] DefaultFields = ["focus", "selection", "text"];

    private const int MaximumReservedObservations = 512;
    private int _reservedObservations;
    private long _nextGeneration;
    private readonly Dictionary<string, LegacyUiEventBuffer> _buffers = new(StringComparer.Ordinal);
    private readonly object _gate = new();

    internal bool Contains(string bufferId)
    {
        lock (_gate)
            return _buffers.ContainsKey(bufferId);
    }

    /// <summary>Released <c>sorted(buffers)</c>.</summary>
    internal string[] Names()
    {
        lock (_gate)
            return [.. _buffers.Keys.OrderBy(static id => id, FlaUIBridge.Commands.LegacyQueryProjection.EvidenceOrder)];
    }

    /// <summary>Released duplicate refusal, built before any observation.</summary>
    internal static JsonObject Duplicate(string bufferId) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "event buffer already exists",
        ["buffer_id"] = bufferId,
    };

    internal static JsonObject UnknownAction(string action) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "unknown UI events action",
        ["action"] = action,
    };

    /// <summary>Released <c>_missing_buffer</c>; only a monitor carries its own id twice.</summary>
    internal JsonObject Missing(string bufferId, bool includeMonitorId = true)
    {
        var result = new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "event buffer not found",
            ["buffer_id"] = bufferId,
            ["available_buffers"] = JsonSerializer.SerializeToNode(Names()),
        };
        if (includeMonitorId)
            result["monitor_id"] = bufferId;
        return result;
    }

    /// <summary>
    /// Released <c>start</c>: the first successful observation becomes the baseline, so the
    /// buffer begins with no events and cursor zero.
    /// </summary>
    internal JsonObject Start(string bufferId, JsonObject selector, string[] fields, int maxEvents, JsonObject baseline)
    {
        lock (_gate)
        {
            if (_buffers.ContainsKey(bufferId))
                return Duplicate(bufferId);
            var limit = Math.Clamp(maxEvents, 1, MaximumEvents);
            var reservation = ObservationReservation(limit);
            if (reservation > MaximumReservedObservations - _reservedObservations)
                return new JsonObject
                {
                    ["status"] = "BLOCKED",
                    ["reason"] = "UI event buffer capacity reached",
                    ["buffer_id"] = bufferId,
                };
            _buffers.Add(bufferId, new LegacyUiEventBuffer(selector.DeepClone().AsObject(), [.. fields],
                limit, baseline.DeepClone().AsObject(), ++_nextGeneration));
            _reservedObservations += reservation;
        }

        return new JsonObject
        {
            ["status"] = "PASS",
            ["buffer_id"] = bufferId,
            ["source"] = "polling",
            ["fields"] = JsonSerializer.SerializeToNode(fields),
            ["event_count"] = 0,
            ["dropped_count"] = 0,
            ["cursor"] = 0,
            ["next_cursor"] = 0,
            ["oldest_cursor"] = 1,
            ["stale_cursor"] = false,
        };
    }

    /// <summary>Released <c>monitor_start</c>: the same start plus the id and the baseline size.</summary>
    internal JsonObject MonitorStart(string monitorId, JsonObject selector, string[] fields, int maxEvents,
        JsonObject baseline)
    {
        var started = Start(monitorId, selector, fields, maxEvents, baseline);
        if (started["status"]!.GetValue<string>() == "PASS")
        {
            started["monitor_id"] = monitorId;
            started["baseline_count"] = BaselineCount(baseline);
        }
        return started;
    }

    /// <summary>
    /// Released <c>read</c>: one observation is folded into the buffer, every retained event is
    /// returned without its internal sequence, and the observation becomes the new baseline.
    /// </summary>
    internal JsonObject? Read(string bufferId, JsonObject current)
    {
        lock (_gate)
        {
            if (!_buffers.TryGetValue(bufferId, out var buffer))
                return null;
            Append(buffer, current);
            var events = new JsonArray();
            foreach (var stored in buffer.Events)
            {
                var legacy = stored.DeepClone().AsObject();
                legacy.Remove("sequence");
                events.Add(legacy);
            }

            return new JsonObject
            {
                ["status"] = "PASS",
                ["buffer_id"] = bufferId,
                ["source"] = "polling",
                ["events"] = events,
                ["event_count"] = events.Count,
                ["dropped_count"] = buffer.DroppedCount,
                ["evidence_refs"] = new JsonArray(EvidenceRef(bufferId, "ui_events", events.Count, buffer.DroppedCount)),
            };
        }
    }

    /// <summary>Released <c>stop</c>: the buffer is removed and its counters are reported once.</summary>
    internal JsonObject? Stop(string bufferId)
    {
        lock (_gate)
        {
            if (!_buffers.Remove(bufferId, out var buffer))
                return null;
            _reservedObservations -= ObservationReservation(buffer.MaximumEvents);
            return new JsonObject
            {
                ["status"] = "PASS",
                ["buffer_id"] = bufferId,
                ["source"] = "polling",
                ["event_count"] = buffer.Events.Count,
                ["dropped_count"] = buffer.DroppedCount,
                ["next_cursor"] = buffer.NextSequence - 1,
                ["oldest_cursor"] = OldestCursor(buffer),
            };
        }
    }

    /// <summary>Released <c>monitor_poll</c>: fold one observation, then answer by cursor.</summary>
    internal JsonObject? MonitorPoll(string monitorId, JsonObject current, JsonNode? cursor) =>
        PollRegisteredMonitor(monitorId, null, current, cursor);

    internal JsonObject? PollRegisteredMonitor(string monitorId, long? generation, JsonObject current, JsonNode? cursor)
    {
        lock (_gate)
        {
            if (Find(monitorId, generation) is not { } buffer)
                return null;
            Append(buffer, current);
            return Events(buffer, monitorId, cursor);
        }
    }

    /// <summary>
    /// The request this buffer repeats: its stored selector and named fields at its own page
    /// limit, so each observation asks the same question the buffer was started with.
    /// </summary>
    internal JsonObject? QueryArguments(string bufferId) => QueryRegisteredMonitor(bufferId, null);

    internal JsonObject? QueryRegisteredMonitor(string bufferId, long? generation)
    {
        lock (_gate)
        {
            if (Find(bufferId, generation) is not { } buffer)
                return null;
            var arguments = buffer.Selector.DeepClone().AsObject();
            arguments["fields"] = JsonSerializer.SerializeToNode(buffer.Fields);
            arguments["max_results"] = buffer.MaximumEvents;
            return arguments;
        }
    }

    /// <summary>Released <c>monitor_events</c>: retained history above the cursor, no observation.</summary>
    internal JsonObject? MonitorEvents(string monitorId, JsonNode? cursor) => ReadRegisteredMonitor(monitorId, null, cursor);

    internal JsonObject? ReadRegisteredMonitor(string monitorId, long? generation, JsonNode? cursor)
    {
        lock (_gate)
            return Find(monitorId, generation) is { } buffer ? Events(buffer, monitorId, cursor) : null;
    }

    internal long? MonitorGeneration(string monitorId)
    {
        lock (_gate)
            return Find(monitorId, null)?.Generation;
    }

    private LegacyUiEventBuffer? Find(string id, long? generation) =>
        _buffers.TryGetValue(id, out var buffer) && (generation is null || generation == buffer.Generation) ? buffer : null;

    /// <summary>Released <c>_monitor_wait_timed_out</c>: a passing payload becomes a bounded block.</summary>
    internal static JsonObject WaitTimedOut(JsonObject result)
    {
        var blocked = result.DeepClone().AsObject();
        blocked["status"] = "BLOCKED";
        blocked["reason"] = "ui monitor wait timed out";
        blocked["next_step"] = "Poll again with ui_monitor_poll or increase timeout_ms.";
        return blocked;
    }

    /// <summary>Released <c>_baseline_count</c>: the observation size, or zero when unreported.</summary>
    private static int BaselineCount(JsonObject baseline) =>
        baseline["returned_count"] is JsonValue returned && returned.TryGetValue<int>(out var size) && size >= 0
            ? size
            : baseline["element_count"] is JsonValue total && total.TryGetValue<int>(out var reported) && reported >= 0
                ? reported
                : 0;

    // Each event can keep fields from both adjacent bounded observations, plus the active baseline.
    private static int ObservationReservation(int maxEvents) => 1 + 2 * maxEvents;

    private static int OldestCursor(LegacyUiEventBuffer buffer) =>
        buffer.Events.Count != 0 ? buffer.Events[0]["sequence"]!.GetValue<int>() : buffer.NextSequence;

    /// <summary>
    /// Released <c>_append_current_diff</c>: only named fields, matched by reported id, and
    /// overflow is counted before the oldest retained events are discarded.
    /// </summary>
    private static void Append(LegacyUiEventBuffer buffer, JsonObject current)
    {
        var diff = LegacyUiSnapshotProjection.Diff(buffer.Baseline, current, "before", "after", buffer.Fields);
        var events = new List<JsonObject>();
        foreach (var changed in (diff["changed"] as JsonArray)?.OfType<JsonObject>() ?? [])
            events.Add(new JsonObject
            {
                ["kind"] = "changed",
                ["element_id"] = changed["element_id"]?.DeepClone(),
                ["changes"] = changed["changes"]?.DeepClone(),
            });
        foreach (var added in (diff["added"] as JsonArray)?.OfType<JsonObject>() ?? [])
            events.Add(new JsonObject { ["kind"] = "added", ["element"] = added.DeepClone() });
        foreach (var removed in (diff["removed"] as JsonArray)?.OfType<JsonObject>() ?? [])
            events.Add(new JsonObject { ["kind"] = "removed", ["element"] = removed.DeepClone() });

        foreach (var record in events)
        {
            record["sequence"] = buffer.NextSequence;
            buffer.NextSequence++;
            buffer.Events.Add(record);
        }
        var overflow = Math.Max(0, buffer.Events.Count - buffer.MaximumEvents);
        if (overflow != 0)
        {
            buffer.Events.RemoveRange(0, overflow);
            buffer.DroppedCount += overflow;
        }

        // Released read/poll advance the baseline after folding, so the next observation
        // reports only what changed since this one.
        buffer.Baseline = current.DeepClone().AsObject();
    }

    private static JsonObject Events(LegacyUiEventBuffer buffer, string monitorId, JsonNode? cursor)
    {
        var afterCursor = 0L;
        if (cursor is not null && !JsonIntegerInput.TryRead(cursor, out afterCursor))
            throw new InvalidDataException("Invalid monitor cursor.");
        var events = new JsonArray();
        foreach (var stored in buffer.Events)
            if (stored["sequence"]!.GetValue<int>() > afterCursor)
                events.Add(stored.DeepClone());

        var oldest = OldestCursor(buffer);
        return new JsonObject
        {
            ["status"] = "PASS",
            ["monitor_id"] = monitorId,
            ["source"] = "polling",
            ["events"] = events,
            ["event_count"] = events.Count,
            ["retained_event_count"] = buffer.Events.Count,
            // The filter only needs an Int64 boundary; a client can still send and get back a larger integer.
            ["cursor"] = afterCursor is long.MaxValue or -long.MaxValue or long.MinValue ? cursor!.DeepClone()
                : afterCursor is >= int.MinValue and <= int.MaxValue ? JsonValue.Create((int)afterCursor) : JsonValue.Create(afterCursor),
            ["next_cursor"] = buffer.NextSequence - 1,
            ["oldest_cursor"] = oldest,
            ["dropped_count"] = buffer.DroppedCount,
            ["stale_cursor"] = buffer.Events.Count != 0 && afterCursor < oldest - 1,
            ["evidence_refs"] = new JsonArray(EvidenceRef(monitorId, "ui_monitor", events.Count, buffer.DroppedCount)),
        };
    }

    private static JsonObject EvidenceRef(string bufferId, string kind, int eventCount, int droppedCount) => new()
    {
        ["kind"] = kind,
        ["ref"] = kind + ":" + bufferId,
        ["summary"] = $"events={eventCount} dropped={droppedCount}",
    };
}

/// <summary>One started buffer: the stored selector, the named fields, and its baseline.</summary>
internal sealed class LegacyUiEventBuffer(JsonObject selector, string[] fields, int maximumEvents, JsonObject baseline, long generation)
{
    internal long Generation { get; } = generation;
    internal JsonObject Selector { get; } = selector;
    internal string[] Fields { get; } = fields;
    internal int MaximumEvents { get; } = maximumEvents;
    internal JsonObject Baseline { get; set; } = baseline;
    internal List<JsonObject> Events { get; } = [];
    internal int DroppedCount { get; set; }
    internal int NextSequence { get; set; } = 1;
}
