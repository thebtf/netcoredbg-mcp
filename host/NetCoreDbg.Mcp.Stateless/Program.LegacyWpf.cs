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
    private sealed partial class DebugSessionRegistry
    {
        private LegacyWpfScope? _legacyWpfScope;

        private sealed class LegacyWpfScope(string sessionId, string? owner)
        {
            internal string SessionId { get; } = sessionId;
            internal string? Owner { get; } = owner;
            internal int Busy;
            internal JsonObject? Window;
            internal LegacyWpfSelection? Selection;
            internal NativeUi.LegacyUiSnapshotStore Snapshots { get; } = new();
        }

        private sealed record LegacyWpfSelection(string AutomationId, JsonObject Target, JsonObject Element);

        private static bool IsLegacyDiscoveryTool(string name) => name is
            "ui_get_window_tree" or "ui_switch_window" or "ui_find_element" or "ui_query" or "ui_wait_for";

        private static bool IsLegacySnapshotTool(string name) => name is "ui_snapshot" or "ui_diff";

        private static bool IsLegacyWpfTool(string name) =>
            IsLegacyDiscoveryTool(name) || IsLegacySnapshotTool(name) || name is "ui_invoke" or "ui_take_screenshot";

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
                        "max_results" => TryReadOutputLineCount(pair.Value, out _),
                        _ => false,
                    });
            if (name == "ui_query" && !args.ContainsKey("fields")) return false;
            return args.All(pair => pair.Key switch
            {
                "name" or "automation_id" => name != "ui_get_window_tree" && pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "root_id" or "control_type" or "xpath" => name is ("ui_find_element" or "ui_query" or "ui_wait_for") &&
                    pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "max_depth" or "max_children" => name == "ui_get_window_tree" && TryReadOutputLineCount(pair.Value, out _),
                "max_results" => name == "ui_query" && TryReadOutputLineCount(pair.Value, out _),
                "fields" => name == "ui_query" && IsLegacyUiFields(pair.Value),
                "timeout" => name == "ui_wait_for" && pair.Value.ValueKind == JsonValueKind.Number &&
                    pair.Value.TryGetDouble(out var timeout) && double.IsFinite(timeout),
                _ => false,
            });
        }

        private static bool IsLegacyUiFields(JsonElement value) => value.ValueKind == JsonValueKind.Array &&
            value.EnumerateArray().All(static item => item.ValueKind == JsonValueKind.String);

        private static bool TryReadLegacyWpfWidth(Dictionary<string, JsonElement> args, out int width)
        {
            width = 1568;
            if (!args.TryGetValue("max_width", out var raw)) return true;
            if (!TryReadOutputLineCount(raw, out var exact) || exact is < 1 or > 1568) return false;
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
            if (args.TryGetValue("max_results", out var raw) && TryReadOutputLineCount(raw, out var integer))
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
            if (Encoding.UTF8.GetByteCount(JsonSerializer.Serialize(snapshot)) > MaximumSerializedInspectionBytes)
                return LegacyError("Inspection result exceeds 256 KiB.", state);
            return scope.Snapshots.Save(name, snapshot) switch
            {
                NativeUi.LegacyUiSnapshotSave.Saved => LegacyResponse(snapshot, state),
                NativeUi.LegacyUiSnapshotSave.Duplicate =>
                    LegacyResponse(NativeUi.LegacyUiSnapshotProjection.Duplicate(name, scope.Snapshots), state),
                _ => LegacyError("UI snapshot storage for this session is full; retire the session to capture more.", state),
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

        private NativeUi.LegacyUiSnapshotStore CurrentSnapshotStore(string? muxId) =>
            SnapshotStoreFor(Volatile.Read(ref _legacyWpfScope), _legacySessionId, muxId);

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
                if (args.TryGetValue(key, out var raw) && TryReadOutputLineCount(raw, out var integer))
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
            cancellation.CancelAfter(TimeSpan.FromSeconds(deadline));
            if (!_uiInvokeRequests.TryAdd(requestId, cancellation)) return LegacyError("Repeated active request ID.", state);
            bool Current() => ReferenceEquals(Volatile.Read(ref _legacyWpfScope), scope) &&
                _sessions.TryGetValue(scope.SessionId, out var current) && ReferenceEquals(current, session) &&
                _nativeSceneBindings.TryGetValue(scope.SessionId, out var active) && ReferenceEquals(active, binding) &&
                _slots.ContainsKey(scope.SessionId) && !cancellation.IsCancellationRequested;
            try
            {
                if (IsLegacyDiscoveryTool(name))
                    return await CallLegacyDiscoveryAsync(name, args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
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
