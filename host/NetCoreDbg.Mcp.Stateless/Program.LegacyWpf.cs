using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private static bool IsLegacySnapshotTool(string name) => name is "ui_snapshot" or "ui_diff";

    private static bool IsLegacyEventTool(string name) => name is
        "ui_events" or "ui_monitor_start" or "ui_monitor_poll" or "ui_monitor_wait" or "ui_monitor_events";

    private sealed partial class DebugSessionRegistry
    {
        private LegacyWpfScope? _legacyWpfScope;

        private void RetireLegacyWpfScope() => Interlocked.Exchange(ref _legacyWpfScope, null)?.Snapshots.Dispose();

        private sealed class LegacyWpfScope(string sessionId, string? owner)
        {
            internal string SessionId { get; } = sessionId;
            internal string? Owner { get; } = owner;
            // Admissions are serialized by the registry gate; completions run outside it.
            // Negative means exclusive. Positive owners share the fixed window, never a UIA sample.
            private int _operations;
            internal SemaphoreSlim MonitorSample { get; } = new(1, 1);

            internal bool TryEnter(bool monitor)
            {
                if (!monitor) return Interlocked.CompareExchange(ref _operations, -1, 0) == 0;
                if (Volatile.Read(ref _operations) < 0) return false;
                Interlocked.Increment(ref _operations);
                return true;
            }

            internal void Exit(bool monitor)
            {
                if (monitor) Interlocked.Decrement(ref _operations);
                else Volatile.Write(ref _operations, 0);
            }
            internal JsonObject? Window;
            internal LegacyWpfSelection? Selection;
            internal NativeUi.LegacyUiSnapshotStore Snapshots { get; } = new();
            internal NativeUi.LegacyUiEventBufferStore Events { get; } = new();
        }

        private sealed record LegacyWpfSelection(string AutomationId, JsonObject Target, JsonObject Element);

        private static bool IsLegacyDiscoveryTool(string name) => name is
            "ui_get_window_tree" or "ui_switch_window" or "ui_find_element" or "ui_query" or "ui_wait_for";

        private static bool IsLegacyWpfTool(string name) =>
            IsLegacyDiscoveryTool(name) || IsLegacySnapshotTool(name) || IsLegacyEventTool(name) ||
            name is "ui_invoke" or "ui_take_screenshot";

        private static bool ValidLegacyWpfArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (name == "ui_invoke")
                return args.Count == 1 && args.TryGetValue("automation_id", out var id) && id.ValueKind == JsonValueKind.String &&
                    IsValidUiInvokeAutomationId(id.GetString()!);
            if (name == "ui_take_screenshot")
                return args.Keys.All(key => key is "format" or "max_width") && args.TryGetValue("format", out var format) &&
                    format.ValueKind == JsonValueKind.String && format.GetString() == "png" && TryReadLegacyWpfWidth(args, out _);
            if (name == "ui_diff")
                return args.Count == 3 && args.TryGetValue("before", out var before) && before.ValueKind == JsonValueKind.String &&
                    args.TryGetValue("after", out var after) && after.ValueKind == JsonValueKind.String &&
                    args.TryGetValue("fields", out var diffFields) && IsLegacyUiFields(diffFields);
            if (name == "ui_snapshot")
                return args.TryGetValue("snapshot", out var snapshot) && snapshot.ValueKind == JsonValueKind.String &&
                    args.TryGetValue("fields", out var snapshotFields) && IsLegacyUiFields(snapshotFields) &&
                    args.All(pair => pair.Key switch
                    {
                        "snapshot" => true,
                        "fields" => IsLegacyUiFields(pair.Value),
                        "automation_id" or "control_type" or "name" or "root_id" or "xpath" =>
                            pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                        "max_results" => JsonIntegerInput.TryRead(pair.Value, out _),
                        _ => false,
                    });
            if (name == "ui_query" && !args.ContainsKey("fields")) return false;
            if (IsLegacyEventTool(name)) return ValidLegacyEventArguments(name, args);
            return args.All(pair => pair.Key switch
            {
                "name" or "automation_id" => name != "ui_get_window_tree" && pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "root_id" or "control_type" or "xpath" => name is ("ui_find_element" or "ui_query" or "ui_wait_for") &&
                    pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "max_depth" or "max_children" => name == "ui_get_window_tree" && JsonIntegerInput.TryRead(pair.Value, out _),
                "max_results" => name == "ui_query" && JsonIntegerInput.TryRead(pair.Value, out _),
                "fields" => name == "ui_query" && IsLegacyUiFields(pair.Value),
                "timeout" => name == "ui_wait_for" && pair.Value.ValueKind == JsonValueKind.Number &&
                    pair.Value.TryGetDouble(out var timeout) && double.IsFinite(timeout),
                _ => false,
            });
        }

        private static bool IsLegacyUiFields(JsonElement value) => value.ValueKind == JsonValueKind.Array &&
            value.EnumerateArray().All(static item => item.ValueKind == JsonValueKind.String);

        /// <summary>
        /// The released argument shapes: a selector subset, an optional string-or-null field
        /// list, an integer page size, and for the two monitor readers just an integer cursor.
        /// </summary>
        private static bool ValidLegacyEventArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (name is "ui_monitor_poll" or "ui_monitor_events")
                return args.TryGetValue("monitor_id", out var polled) && IsNonEmptyString(polled) &&
                    args.All(pair => pair.Key switch
                    {
                        "monitor_id" => IsNonEmptyString(pair.Value),
                        "after_cursor" => JsonIntegerInput.TryRead(pair.Value, out _),
                        _ => false,
                    });
            if (name == "ui_monitor_wait")
                return args.TryGetValue("monitor_id", out var waited) && IsNonEmptyString(waited) &&
                    args.All(pair => pair.Key switch
                    {
                        "monitor_id" => IsNonEmptyString(pair.Value),
                        "after_cursor" or "timeout_ms" or "poll_interval_ms" => JsonIntegerInput.TryRead(pair.Value, out _),
                        _ => false,
                    });
            var identifier = name == "ui_monitor_start" ? "monitor_id" : "buffer_id";
            if (!args.TryGetValue(identifier, out var id) || !IsNonEmptyString(id)) return false;
            if (name == "ui_events" && (!args.TryGetValue("action", out var action) || !IsNonEmptyString(action))) return false;
            return args.All(pair => pair.Key switch
            {
                "monitor_id" or "buffer_id" => IsNonEmptyString(pair.Value),
                "action" => name == "ui_events" && pair.Value.ValueKind == JsonValueKind.String,
                "fields" => pair.Value.ValueKind == JsonValueKind.Null || IsLegacyUiFields(pair.Value),
                "automation_id" or "control_type" or "name" or "root_id" or "xpath" =>
                    pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "max_events" => JsonIntegerInput.TryRead(pair.Value, out _),
                _ => false,
            });
        }

        private static bool IsNonEmptyString(JsonElement value) =>
            value.ValueKind == JsonValueKind.String && value.GetString() is { Length: > 0 };

        private static bool TryReadLegacyWpfWidth(Dictionary<string, JsonElement> args, out int width)
        {
            width = 1568;
            if (!args.TryGetValue("max_width", out var raw)) return true;
            if (!JsonIntegerInput.TryRead(raw, out var exact) || exact is < 1 or > 1568) return false;
            width = (int)exact;
            return true;
        }

        /// <summary>
        /// Released order before any window work: unknown fields first, then the duplicate
        /// name, then a missing snapshot for a diff. Nothing here reads the bound window.
        /// </summary>
        private static JsonObject? LegacySnapshotRefusalData(string name, string? requested, JsonObject arguments,
            NativeUi.LegacyUiSnapshotStore snapshots)
        {
            if (FlaUIBridge.Commands.LegacyQueryProjection.InvalidFields(arguments) is { } invalid)
                return invalid;
            if (name == "ui_snapshot")
                return snapshots.Contains(requested!)
                    ? NativeUi.LegacyUiSnapshotProjection.Duplicate(requested!, snapshots)
                    : null;

            var before = arguments["before"]!.GetValue<string>();
            var after = arguments["after"]!.GetValue<string>();
            return snapshots.Contains(before) && snapshots.Contains(after)
                ? null
                : NativeUi.LegacyUiSnapshotProjection.Missing(before, after, snapshots);
        }

        private static CallToolResult? LegacySnapshotInputResult(string name, string? requested, JsonObject arguments,
            string state, NativeUi.LegacyUiSnapshotStore snapshots) =>
            LegacySnapshotRefusalData(name, requested, arguments, snapshots) is { } refusal
                ? LegacyResponse(refusal, state)
                : null;

        /// <summary>The released request object, with the page limit normalised like the discovery route.</summary>
        private static JsonObject LegacySnapshotArguments(Dictionary<string, JsonElement> args)
        {
            var arguments = JsonSerializer.SerializeToNode(args)!.AsObject();
            if (args.TryGetValue("max_results", out var raw) && JsonIntegerInput.TryRead(raw, out var integer))
                arguments["max_results"] = integer;
            return arguments;
        }

        /// <summary>
        /// One real <c>ui_query</c> observation, then a copy of its successful payload under the
        /// requested name. The name and the field list are settled before the bound window is read,
        /// and the published capture is re-checked against the same window authority.
        /// </summary>
        private static async Task<CallToolResult> CallLegacySnapshotAsync(JsonObject arguments, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var name = arguments["snapshot"]!.GetValue<string>();
            arguments.Remove("snapshot");
            if (LegacySnapshotInputResult("ui_snapshot", name, arguments, state, scope.Snapshots) is { } invalid)
                return invalid;
            var result = await binding.ObserveLegacyDiscoveryAsync("ui_query", arguments, scope.Window, current, token)
                .ConfigureAwait(false);
            if (!current() || result["kind"]?.GetValue<string>() != "legacy_discovery")
                return LegacyError(result["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
            if (result["data"] is not JsonObject data)
                return LegacyError(result["error"]?.GetValue<string>() ?? "No observation was returned.", state);
            if (data["status"]?.GetValue<string>() != "PASS") return LegacyResponse(data, state);
            if (scope.Window is null) scope.Window = result["window"]!.DeepClone().AsObject();
            if (!current()) return LegacyError("The selected window changed before the snapshot was published.", state);
            var snapshot = NativeUi.LegacyUiSnapshotProjection.Snapshot(data, name,
                NativeUi.LegacyUiSnapshotProjection.Selector(arguments));
            var bytes = JsonSerializer.SerializeToUtf8Bytes(snapshot);
            if (bytes.Length > MaximumSerializedInspectionBytes)
                return LegacyError("Inspection result exceeds 256 KiB.", state);
            var saved = scope.Snapshots.Save(name, bytes);
            if (saved == NativeUi.LegacyUiSnapshotSave.Retired || !current())
                return LegacyError("The selected window changed before the snapshot was published.", state);
            return saved switch
            {
                NativeUi.LegacyUiSnapshotSave.Saved => LegacyResponse(snapshot, state),
                NativeUi.LegacyUiSnapshotSave.Duplicate =>
                    LegacyResponse(NativeUi.LegacyUiSnapshotProjection.Duplicate(name, scope.Snapshots), state),
                _ => throw new InvalidOperationException("Unknown snapshot storage outcome."),
            };
        }

        private static CallToolResult LegacyUiDiff(JsonObject arguments, string state, NativeUi.LegacyUiSnapshotStore snapshots)
        {
            if (LegacySnapshotInputResult("ui_diff", null, arguments, state, snapshots) is { } refusal) return refusal;
            var before = arguments["before"]!.GetValue<string>();
            var after = arguments["after"]!.GetValue<string>();
            var left = snapshots.Get(before);
            var right = snapshots.Get(after);
            if (left is null || right is null)
                return LegacyResponse(NativeUi.LegacyUiSnapshotProjection.Missing(before, after, snapshots), state);
            return LegacyBoundedUtilityResponse(NativeUi.LegacyUiSnapshotProjection.Diff(left, right, before, after,
                NativeUi.LegacyUiSnapshotProjection.Fields(arguments)), state);
        }

        /// <summary>
        /// The captures this caller can see. A scope that belongs to another session or another
        /// owner is never read, and a retired session leaves no scope at all, so both snapshot
        /// tools answer from data alone and an empty store lists no available names.
        /// </summary>
        private static NativeUi.LegacyUiSnapshotStore SnapshotStoreFor(LegacyWpfScope? scope, string? sessionId, string? muxId) =>
            scope is not null && scope.SessionId == sessionId && scope.Owner == muxId
                ? scope.Snapshots
                : new NativeUi.LegacyUiSnapshotStore();

        /// <summary>Released buffer visibility: only the current session's own owner scope.</summary>
        private static NativeUi.LegacyUiEventBufferStore EventStoreFor(LegacyWpfScope? scope, string? sessionId, string? muxId) =>
            scope is not null && scope.SessionId == sessionId && scope.Owner == muxId
                ? scope.Events
                : new NativeUi.LegacyUiEventBufferStore();

        private NativeUi.LegacyUiEventBufferStore CurrentEventStore(string? muxId) =>
            EventStoreFor(Volatile.Read(ref _legacyWpfScope), _legacySessionId, muxId);

        /// <summary>
        /// Released event answers that never need a window: an unknown field list, an existing
        /// name, an unknown action, retained history, a stop, and any read or wait for a buffer
        /// that is not here. Null means the call needs a real observation.
        /// </summary>
        private static CallToolResult? LegacyEventInputResult(string name, JsonObject arguments, string state,
            NativeUi.LegacyUiEventBufferStore events)
        {
            if (name is "ui_events" or "ui_monitor_start")
            {
                if (LegacyEventFields(name, arguments) is { } invalid) return LegacyResponse(invalid, state);
                // Only a start claims the name; a read or stop of an existing buffer is decided
                // below, and the released stop removes it.
                var starting = name == "ui_monitor_start" || arguments["action"]!.GetValue<string>() == "start";
                var requested = arguments[name == "ui_events" ? "buffer_id" : "monitor_id"]!.GetValue<string>();
                if (starting && events.Contains(requested))
                    return LegacyResponse(NativeUi.LegacyUiEventBufferStore.Duplicate(requested), state);
                if (starting) return null;
            }

            if (LegacyEventWithoutWindow(name, arguments, state, events) is { } answered) return answered;

            var id = arguments[name == "ui_events" ? "buffer_id" : "monitor_id"]!.GetValue<string>();
            var known = events.Contains(id);
            if (name == "ui_monitor_wait")
            {
                var afterCursor = arguments["after_cursor"];
                if (!known) return LegacyResponse(events.Missing(id), state);
                // A wait answers at once when history already holds something above the cursor.
                if (events.MonitorEvents(id, afterCursor) is { } history && history["events"]!.AsArray().Count != 0)
                    return LegacyResponse(history, state);
                var timeout = Math.Max(0, LegacyEventInteger(arguments, "timeout_ms", 1000));
                return timeout == 0
                    ? LegacyResponse(NativeUi.LegacyUiEventBufferStore.WaitTimedOut(
                        events.MonitorEvents(id, afterCursor) ?? events.Missing(id)), state)
                    : null;
            }

            return known ? null : LegacyResponse(events.Missing(id, includeMonitorId: name != "ui_events"), state);
        }

        private NativeUi.LegacyUiSnapshotStore CurrentSnapshotStore(string? muxId) =>
            SnapshotStoreFor(Volatile.Read(ref _legacyWpfScope), _legacySessionId, muxId);

        /// <summary>
        /// The released field refusal for a buffer or monitor start, decided before any window
        /// is read. The requested list defaults to focus, selection and text.
        /// </summary>
        private static JsonObject? LegacyEventFields(string name, JsonObject arguments)
        {
            if (name != "ui_monitor_start" && !(name == "ui_events" && arguments["action"]?.GetValue<string>() == "start")) return null;
            var candidate = new JsonObject { ["fields"] = JsonSerializer.SerializeToNode(LegacyEventRequestedFields(arguments)) };
            return FlaUIBridge.Commands.LegacyQueryProjection.InvalidFields(candidate);
        }

        private static long LegacyEventInteger(JsonObject arguments, string key, long fallback) =>
            arguments[key] is not { } input ? fallback : JsonIntegerInput.TryRead(input, out var value) ? value
                : throw new InvalidDataException($"Invalid monitor integer: {key}.");

        private static int LegacyEventLimit(JsonObject arguments) => (int)Math.Clamp(
            LegacyEventInteger(arguments, "max_events", 20), 1, NativeUi.LegacyUiEventBufferStore.MaximumEvents);

        private static string[] LegacyEventRequestedFields(JsonObject arguments) =>
            arguments["fields"] is JsonArray { Count: > 0 } fields
                ? [.. fields.Select(static field => field?.GetValue<string>() ?? string.Empty)]
                : NativeUi.LegacyUiEventBufferStore.DefaultFields;

        /// <summary>The released start request: the selector, the requested fields and the page.</summary>
        private static JsonObject LegacyEventQuery(JsonObject arguments, int maximumEvents)
        {
            var query = NativeUi.LegacyUiSnapshotProjection.Selector(arguments);
            query["fields"] = JsonSerializer.SerializeToNode(LegacyEventRequestedFields(arguments));
            query["max_results"] = Math.Clamp(maximumEvents, 1, NativeUi.LegacyUiEventBufferStore.MaximumEvents);
            return query;
        }

        /// <summary>
        /// The released answers that need no window observation: history, stop, an unknown
        /// action, and a wait with nothing retained yet. A retired or foreign scope yields an
        /// empty store, so these still answer from data alone.
        /// </summary>
        private static CallToolResult? LegacyEventWithoutWindow(string name, JsonObject arguments,
            string state, NativeUi.LegacyUiEventBufferStore events)
        {
            if (name == "ui_monitor_events")
                return LegacyResponse(events.MonitorEvents(arguments["monitor_id"]!.GetValue<string>(),
                    arguments["after_cursor"]) ?? events.Missing(arguments["monitor_id"]!.GetValue<string>()), state);
            if (name != "ui_events") return null;

            var bufferId = arguments["buffer_id"]!.GetValue<string>();
            var action = arguments["action"]!.GetValue<string>();
            if (action == "stop")
                return LegacyResponse(events.Stop(bufferId) ?? events.Missing(bufferId, includeMonitorId: false), state);
            if (action is not ("start" or "read"))
                return LegacyResponse(NativeUi.LegacyUiEventBufferStore.UnknownAction(action), state);
            return null;
        }

        /// <summary>
        /// Every event tool answers from its own scope's buffers. A start or a read observes the
        /// stored selector once through the same owned <c>ui_query</c> route; a wait repeats that
        /// observation until an event appears or its own deadline passes.
        /// </summary>
        private async Task<CallToolResult> CallLegacyEventAsync(string name, Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var arguments = LegacySnapshotArguments(args);
            if (LegacyEventWithoutWindow(name, arguments, state, scope.Events) is { } answered) return answered;

            // The host answered an unknown field list, an existing name, a read of a buffer that
            // is not here, and a wait with nothing retained or no time left. What remains always
            // has its buffer, so one stored selector drives at most one observation here.
            var id = arguments[name == "ui_events" ? "buffer_id" : "monitor_id"]!.GetValue<string>();
            var afterCursor = arguments["after_cursor"];

            if (name == "ui_monitor_wait")
            {
                // Released: answer immediately when history already holds something above the cursor.
                if (scope.Events.MonitorEvents(id, afterCursor) is not { } history)
                    return LegacyResponse(scope.Events.Missing(id), state);
                if (history["status"]!.GetValue<string>() != "PASS" || history["events"]!.AsArray().Count != 0)
                    return LegacyResponse(history, state);

                var timeout = Math.Max(0, LegacyEventInteger(arguments, "timeout_ms", 1000));
                var interval = Math.Max(1, LegacyEventInteger(arguments, "poll_interval_ms", 100));
                using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
                var began = Stopwatch.GetTimestamp();
                if (timeout <= int.MaxValue) deadline.CancelAfter((int)timeout);
                try
                {
                    while (true)
                    {
                        var remaining = timeout - (long)Stopwatch.GetElapsedTime(began).TotalMilliseconds;
                        if (remaining <= 0) deadline.Cancel();
                        else if (timeout > int.MaxValue && remaining <= int.MaxValue) deadline.CancelAfter((int)remaining);
                        await scope.MonitorSample.WaitAsync(deadline.Token).ConfigureAwait(false);
                        try
                        {
                            if (!current()) return LegacyError("The selected window changed before the wait could confirm an event.", state);
                            if (scope.Events.QueryArguments(id) is not { } queryArgs)
                                return LegacyResponse(scope.Events.Missing(id), state);
                            var observed = await binding.ObserveLegacyDiscoveryAsync("ui_query", queryArgs, scope.Window, current, deadline.Token)
                                .ConfigureAwait(false);
                            deadline.Token.ThrowIfCancellationRequested();
                            if (!current() || observed["kind"]?.GetValue<string>() != "legacy_discovery")
                                return LegacyError(observed["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
                            if (observed["data"] is not JsonObject waitedData)
                                return LegacyError(observed["error"]?.GetValue<string>() ?? "No observation was returned.", state);
                            if (waitedData["status"]?.GetValue<string>() != "PASS") return LegacyResponse(waitedData, state);
                            scope.Window ??= observed["window"]!.DeepClone().AsObject();
                            if (scope.Events.MonitorPoll(id, waitedData, afterCursor) is not { } polled)
                                return LegacyResponse(scope.Events.Missing(id), state);
                            if (polled["events"]!.AsArray().Count != 0) return LegacyResponse(polled, state);
                        }
                        finally { scope.MonitorSample.Release(); }
                        remaining = timeout - (long)Stopwatch.GetElapsedTime(began).TotalMilliseconds;
                        for (var delay = Math.Min(interval, remaining); delay > 0;)
                        {
                            var chunk = (int)Math.Min(int.MaxValue, delay);
                            await Task.Delay(chunk, deadline.Token).ConfigureAwait(false);
                            delay -= chunk;
                        }
                    }
                }
                catch (OperationCanceledException) when (!token.IsCancellationRequested && deadline.IsCancellationRequested)
                {
                    if (!current()) return LegacyError("The selected window changed before the wait could confirm an event.", state);
                    var latest = scope.Events.MonitorEvents(id, afterCursor);
                    return LegacyResponse(latest is null ? scope.Events.Missing(id)
                        : latest["events"]!.AsArray().Count != 0 ? latest
                        : NativeUi.LegacyUiEventBufferStore.WaitTimedOut(latest), state);
                }
            }

            // A start has no stored buffer yet, so its own request is the query; a read or poll
            // repeats the selector the buffer was started with.
            var starting = name == "ui_monitor_start" ||
                (name == "ui_events" && arguments["action"]!.GetValue<string>() == "start");
            var query = starting
                ? LegacyEventQuery(arguments, LegacyEventLimit(arguments))
                : scope.Events.QueryArguments(id);
            if (query is null) return LegacyResponse(scope.Events.Missing(id, includeMonitorId: name != "ui_events"), state);
            var observation = await binding.ObserveLegacyDiscoveryAsync("ui_query", query, scope.Window, current, token)
                .ConfigureAwait(false);
            if (!current() || observation["kind"]?.GetValue<string>() != "legacy_discovery")
                return LegacyError(observation["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
            if (observation["data"] is not JsonObject data)
                return LegacyError(observation["error"]?.GetValue<string>() ?? "No observation was returned.", state);
            if (data["status"]?.GetValue<string>() != "PASS") return LegacyResponse(data, state);
            if (scope.Window is null) scope.Window = observation["window"]!.DeepClone().AsObject();

            if (starting)
            {
                var selector = NativeUi.LegacyUiSnapshotProjection.Selector(arguments);
                var fields = LegacyEventRequestedFields(arguments);
                var limit = LegacyEventLimit(arguments);
                return LegacyResponse(name == "ui_monitor_start"
                    ? scope.Events.MonitorStart(id, selector, fields, limit, data)
                    : scope.Events.Start(id, selector, fields, limit, data), state);
            }
            return name == "ui_monitor_poll"
                ? LegacyResponse(scope.Events.MonitorPoll(id, data, afterCursor) ?? scope.Events.Missing(id), state)
                : LegacyResponse(scope.Events.Read(id, data) ?? scope.Events.Missing(id, includeMonitorId: false), state);
        }

        private static CallToolResult? LegacyDiscoveryInputResult(string name, Dictionary<string, JsonElement> args, string state)
        {
            bool Has(string key) => args.TryGetValue(key, out var value) && !string.IsNullOrEmpty(value.GetString());
            if (name == "ui_switch_window" && !Has("name") && !Has("automation_id"))
                return LegacyError("ui_switch_window requires at least one of: name, automation_id", state);
            if (name == "ui_wait_for" && !Has("automation_id") && !Has("name") && !Has("control_type") && !Has("xpath"))
                return LegacyError("At least one search criterion must be provided.", state);
            if (name == "ui_query" && FlaUIBridge.Commands.LegacyQueryProjection.InvalidFields(JsonSerializer.SerializeToNode(args)!.AsObject()) is { } invalid)
                return LegacyResponse(invalid, state);
            return null;
        }

        private static async Task<CallToolResult> CallLegacyDiscoveryAsync(string name, Dictionary<string, JsonElement> args,
        string state, LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var arguments = JsonSerializer.SerializeToNode(args)!.AsObject();
            foreach (var key in new[] { "max_depth", "max_children", "max_results" })
                if (args.TryGetValue(key, out var raw) && JsonIntegerInput.TryRead(raw, out var integer))
                    arguments[key] = integer;
            if (name is "ui_switch_window" or "ui_find_element") scope.Selection = null;
            if (LegacyDiscoveryInputResult(name, args, state) is { } invalid) return invalid;
            var waiting = name == "ui_wait_for";
            var seconds = waiting && args.TryGetValue("timeout", out var timeout) ? Math.Clamp(timeout.GetDouble(), 0.5, 30) : 5;
            arguments.Remove("timeout");
            var start = Stopwatch.GetTimestamp();
            string? lastError;
            do
            {
                var elapsed = Stopwatch.GetElapsedTime(start);
                var result = await binding.ObserveLegacyDiscoveryAsync(waiting ? "ui_find_element" : name, arguments,
                    scope.Window, current, token).ConfigureAwait(false);
                if (!current() || result["kind"]?.GetValue<string>() != "legacy_discovery")
                {
                    scope.Selection = null;
                    return LegacyError(result["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
                }
                if (result["data"] is JsonObject data)
                {
                    if (scope.Window is null || name == "ui_switch_window") scope.Window = result["window"]!.DeepClone().AsObject();
                    if (waiting) return LegacyResponse(new { found = true, elapsed = Math.Round(elapsed.TotalSeconds, 2), element = data }, state);
                    if (name == "ui_find_element" && result["target"] is JsonObject target && data["found"]?.GetValue<bool>() == true &&
                        data["automationId"]?.GetValue<string>() is { } id && IsValidUiInvokeAutomationId(id))
                        scope.Selection = new(id, target, data);
                    return name == "ui_get_window_tree" ? LegacyTreeResponse(data, state) : LegacyResponse(data, state);
                }
                lastError = result["error"]?.GetValue<string>() ?? "No observation was returned.";
                if (!waiting) return LegacyError(lastError, state);
                if (result["errorType"]?.GetValue<string>() == "element_not_found") lastError = string.Empty;
                var remaining = TimeSpan.FromSeconds(seconds) - Stopwatch.GetElapsedTime(start);
                if (remaining <= TimeSpan.Zero) break;
                await Task.Delay(remaining.TotalMilliseconds <= 500 ? remaining : TimeSpan.FromMilliseconds(500), token).ConfigureAwait(false);
            } while (Stopwatch.GetElapsedTime(start).TotalSeconds < seconds);
            return LegacyError($"Element not found within {seconds.ToString("0.0################", CultureInfo.InvariantCulture)}s. Last error: {lastError}", state);
        }

        private async Task<CallToolResult> CallLegacyWpfAsync(string name, Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, NetCoreDbgSession session, RequestId requestId, CancellationToken cancellationToken)
        {
            using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            var deadline = name == "ui_wait_for" && args.TryGetValue("timeout", out var timeout)
                ? 15 + Math.Clamp(timeout.GetDouble(), 0.5, 30) : 15;
            if (name != "ui_monitor_wait") cancellation.CancelAfter(TimeSpan.FromSeconds(deadline));
            if (!_uiInvokeRequests.TryAdd(requestId, cancellation)) return LegacyError("Repeated active request ID.", state);
            bool Current() => ReferenceEquals(Volatile.Read(ref _legacyWpfScope), scope) &&
                _sessions.TryGetValue(scope.SessionId, out var current) && ReferenceEquals(current, session) &&
                _nativeSceneBindings.TryGetValue(scope.SessionId, out var active) && ReferenceEquals(active, binding) &&
                _slots.ContainsKey(scope.SessionId) && !cancellation.IsCancellationRequested;
            try
            {
                if (IsLegacyDiscoveryTool(name))
                    return await CallLegacyDiscoveryAsync(name, args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                if (name == "ui_monitor_poll")
                {
                    await scope.MonitorSample.WaitAsync(cancellation.Token).ConfigureAwait(false);
                    try
                    {
                        cancellation.Token.ThrowIfCancellationRequested();
                        if (!Current()) return LegacyError("The selected window is no longer observable.", state);
                        return await CallLegacyEventAsync(name, args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    }
                    finally { scope.MonitorSample.Release(); }
                }
                if (IsLegacyEventTool(name))
                    return await CallLegacyEventAsync(name, args, state, scope, binding, Current, cancellation.Token)
                        .ConfigureAwait(false);
                if (name == "ui_snapshot")
                    return await CallLegacySnapshotAsync(LegacySnapshotArguments(args), state, scope, binding, Current,
                        cancellation.Token).ConfigureAwait(false);
                if (scope.Selection is not { } selected || !Current())
                    return LegacyError("Find the element in the original window first.", state);
                if (name == "ui_invoke")
                {
                    if (selected.AutomationId != args["automation_id"].GetString())
                        return LegacyError("The selector differs from the observed element.", state);
                    var result = await binding.InvokeAsync(selected.AutomationId, Current, cancellation.Token, selected.Target,
                        observed: true).ConfigureAwait(false);
                    if (result["kind"]?.GetValue<string>() != "ui_invoke_observed_success")
                        return LegacyError(result["message"]?.GetValue<string>() ?? "Invocation could not be confirmed.", state);
                    var data = selected.Element.DeepClone().AsObject();
                    data["invoked"] = true;
                    data["method"] = "InvokePattern";
                    return LegacyResponse(data, state);
                }
                if (!TryReadLegacyWpfWidth(args, out var maxWidth)) return LegacyError("Invalid screenshot width.", state);
                var image = await binding.CaptureObservedWindowPngAsync(selected.Target, maxWidth, Current, cancellation.Token).ConfigureAwait(false);
                if (image is null || !Current()) return LegacyError("No PNG is available for the originally observed window.", state);
                var source = image["provenance"]!;
                var metadata = JsonSerializer.Serialize(new
                {
                    width = source["width"],
                    height = source["height"],
                    preview_width = source["width"],
                    format = "png",
                    evidence_grade = "preview_only",
                    state,
                    hwnd = source["hwnd"],
                    process_id = source["processId"],
                    sha256 = image["sha256"]
                });
                var resultImage = new CallToolResult
                {
                    ResultType = "complete",
                    Content = [
                    new ImageContentBlock { Data = Encoding.UTF8.GetBytes(image["pngBase64"]!.GetValue<string>()), MimeType = "image/png" },
                    new TextContentBlock { Text = metadata }]
                };
                return Current() ? resultImage : LegacyError("Window authority changed before image delivery.", state);
            }
            finally { _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancellation)); }
        }
    }
}
