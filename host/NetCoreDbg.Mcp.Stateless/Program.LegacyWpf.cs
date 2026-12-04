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
            internal JsonObject? Selection;
            internal JsonObject? NamedObservation;
            internal int[]? ObservedElement;
            internal bool FindRequested;
        }

        private static bool IsLegacyDiscoveryTool(string name) => name == "ui_wait_for" || FlaUIBridge.Commands.NativeUiReadContract.Supports(name);

        private static bool IsLegacyWpfTool(string name) =>
            IsLegacyDiscoveryTool(name) || IsLegacyActionTool(name) || name is "ui_invoke" or "ui_take_screenshot";

        private static bool ValidLegacyWpfArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (IsLegacyActionTool(name))
                return ValidLegacyActionArguments(name, args);
            if (name == "ui_invoke")
                return FlaUIBridge.Commands.NativeUiActionContract.TryReadSelector(FlaUIBridge.Commands.UiActionKind.Invoke,
                    JsonSerializer.SerializeToNode(args)!.AsObject(), out _);
            if (name == "ui_take_screenshot")
                return args.Keys.All(key => key is "format" or "max_width") && args.TryGetValue("format", out var format) &&
                    format.ValueKind == JsonValueKind.String && format.GetString() == "png" && TryReadLegacyWpfWidth(args, out _);
            if (name == "ui_query" && !args.ContainsKey("fields")) return false;
            if (name is FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty or
                FlaUIBridge.Commands.NativeUiPropertyContract.ToolText)
                return ValidReadArguments(name, args);
            if (name == FlaUIBridge.Commands.NativeUiSelectionContract.ToolSelectedItem)
                return ValidSelectedItemArguments(args);
            return args.All(pair => pair.Key switch
            {
                "name" or "automation_id" => name != "ui_get_window_tree" && pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "root_id" or "control_type" or "xpath" => name is ("ui_find_element" or "ui_query" or "ui_wait_for") &&
                    pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "max_depth" or "max_children" => name == "ui_get_window_tree" && JsonIntegerInput.TryRead(pair.Value, out _),
                "max_results" => name == "ui_query" && JsonIntegerInput.TryRead(pair.Value, out _),
                "fields" => name == "ui_query" && pair.Value.ValueKind == JsonValueKind.Array &&
                    pair.Value.EnumerateArray().All(value => value.ValueKind == JsonValueKind.String),
                "timeout" => name == "ui_wait_for" && pair.Value.ValueKind == JsonValueKind.Number &&
                    pair.Value.TryGetDouble(out var timeout) && double.IsFinite(timeout),
                _ => false,
            });
        }

        /// <summary>
        /// The released argument surface of the two read tools. <c>ui_property</c> takes
        /// the read action and a property name; <c>ui_read_text</c> takes only the
        /// selector, so a <c>control_type</c> it does not publish is refused here rather
        /// than silently dropped.
        /// </summary>
        private static bool ValidReadArguments(string name, Dictionary<string, JsonElement> args)
        {
            foreach (var (key, value) in args)
            {
                if (!FlaUIBridge.Commands.NativeUiPropertyContract.Publishes(name, key) ||
                    value.ValueKind is not (JsonValueKind.String or JsonValueKind.Null))
                    return false;
            }

            return name != FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty ||
                args.TryGetValue("action", out var action) && action.ValueKind == JsonValueKind.String;
        }

        /// <summary>
        /// The released <c>ui_get_selected_item</c> surface: an AutomationId, an optional
        /// scoping root and an optional XPath. It takes no <c>name</c> and no
        /// <c>control_type</c>, so those are refused here rather than dropped.
        /// </summary>
        private static bool ValidSelectedItemArguments(Dictionary<string, JsonElement> args)
        {
            foreach (var (key, value) in args)
            {
                if (!FlaUIBridge.Commands.NativeUiSelectionContract.Publishes(key) ||
                    value.ValueKind is not (JsonValueKind.String or JsonValueKind.Null))
                    return false;
            }

            return args.TryGetValue("automation_id", out var automationId) &&
                automationId.ValueKind == JsonValueKind.String &&
                !string.IsNullOrEmpty(automationId.GetString());
        }

        private static bool TryReadLegacyWpfWidth(Dictionary<string, JsonElement> args, out int width)
        {
            width = 1568;
            if (!args.TryGetValue("max_width", out var raw)) return true;
            if (!JsonIntegerInput.TryRead(raw, out var exact) || exact is < 1 or > 1568) return false;
            width = (int)exact;
            return true;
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
            // The released property read refuses these three inputs before it touches a
            // backend, so they are data payloads for both routes and never clear a
            // selection. The text read has no such refusal: its backend raises, and the
            // raised text is the profile's own.
            if (name == FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty &&
                FlaUIBridge.Commands.NativeUiPropertyContract.PropertyInputPayload(
                    JsonSerializer.SerializeToNode(args)!.AsObject()) is { } invalidProperty)
                return LegacyResponse(invalidProperty, state);
            return null;
        }

        private static async Task<CallToolResult> CallLegacyDiscoveryAsync(string name, Dictionary<string, JsonElement> args,
            string state, LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var arguments = JsonSerializer.SerializeToNode(args)!.AsObject();
            foreach (var key in new[] { "max_depth", "max_children", "max_results" })
                if (args.TryGetValue(key, out var raw) && JsonIntegerInput.TryRead(raw, out var integer))
                    arguments[key] = integer;
            if (name is "ui_switch_window" or "ui_find_element")
            {
                scope.Selection = null;
                scope.ObservedElement = null;
                scope.NamedObservation = null;
                scope.FindRequested = false;
            }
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
                    if (name == "ui_find_element")
                    {
                        // The observation is a constraint only. An action must still resolve its own selector and commit.
                        scope.FindRequested = data["found"]?.GetValue<bool>() != false;
                        scope.NamedObservation = result["namedObservation"] as JsonObject;
                        if (result["observedElement"] is JsonArray ids)
                            scope.ObservedElement = FlaUIBridge.Commands.NativeUiActionContract.ReadPreparedRuntimeId(ids);
                    }
                    if (name == "ui_find_element" && result["target"] is JsonObject target && data["found"]?.GetValue<bool>() == true &&
                        data["automationId"]?.GetValue<string>() is { } id && IsValidUiInvokeAutomationId(id))
                        scope.Selection = target;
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

        private static async Task<CallToolResult> InvokeLegacySelectorAsync(Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            var selectors = JsonSerializer.SerializeToNode(args)!.AsObject();
            if (!FlaUIBridge.Commands.NativeUiActionContract.TryReadSelector(FlaUIBridge.Commands.UiActionKind.Invoke, selectors, out var request) ||
                !FlaUIBridge.Commands.NativeUiActionContract.HasCriterion(request))
                return LegacyError("At least one search criterion must be provided.", state);
            if (scope.FindRequested && scope.Selection is null && scope.NamedObservation is null && scope.ObservedElement is not { Length: > 0 })
                return LegacyError("The previous find did not establish a current invokable element.", state);
            if (!binding.ActionsUseConfiguredBridge)
            {
                if (scope.Selection is not null || scope.NamedObservation is not null) return LegacyError("The observed provider is unavailable.", state);
                if (!string.IsNullOrEmpty(request.XPath)) return LegacyError(
                    "XPath search requires FlaUI backend. Use automationId/name/controlType for invoke on pywinauto.", state);
                var fallback = await binding.ActAsync(request.Kind, request, current, token, scope.Window, scope.ObservedElement).ConfigureAwait(false);
                if (fallback["code"]?.GetValue<string>() == "UI_INVOKE_CLEANUP_UNCONFIRMED")
                    return LegacyUncertainError(fallback["message"]!.GetValue<string>(), state);
                return FlaUIBridge.Commands.NativeUiActionContract.ReadStatus(fallback) switch
                {
                    "succeeded" when fallback["result"] is JsonObject data && current() => LegacyResponse(data.DeepClone(), state),
                    "succeeded" or "unknown" => LegacyUncertainError("InvokePattern may have run; do not automatically retry. Inspect the application state.", state),
                    "blocked" when fallback["result"] is JsonObject blocked => LegacyResponse(FlaUIBridge.Commands.NativeUiActionContract.BlockedEnvelope(request, blocked), state),
                    "failed" => LegacyError(RaisedText(fallback, false), state),
                    _ => LegacyError(RefusalText(fallback), state),
                };
            }

            if (scope.ObservedElement is not null) return LegacyError("The observed provider is unavailable.", state);
            selectors["_uniqueForInvoke"] = true;
            var found = await binding.ObserveLegacyDiscoveryAsync("ui_find_element", selectors, scope.Window, current, token).ConfigureAwait(false);
            selectors.Remove("_uniqueForInvoke");
            var named = found["namedObservation"] as JsonObject;
            var target = named ?? found["target"] as JsonObject;
            if (!current() || found["kind"]?.GetValue<string>() != "legacy_discovery" ||
                target is null || found["data"] is not JsonObject element || element["found"]?.GetValue<bool>() != true ||
                element["automationId"]?.GetValue<string>() is not { } id || (named is null ? !IsValidUiInvokeAutomationId(id) :
                    id != "" || selectors["automation_id"] is not null || selectors["xpath"] is not null ||
                    string.IsNullOrWhiteSpace(request.Name) || request.Name != element["name"]?.GetValue<string>()) ||
                (!string.IsNullOrEmpty(request.AutomationId) && id != request.AutomationId))
                return LegacyError(found["error"]?.GetValue<string>() ?? found["message"]?.GetValue<string>() ??
                    "The selector does not identify a unique invokable element in the original window.", state);
            if ((scope.Selection ?? scope.NamedObservation) is { } pinned &&
                ((named is null) != (scope.NamedObservation is null) || !JsonNode.DeepEquals(target, pinned)))
                return LegacyError("The invocation target changed since the previous find.", state);
            var result = await binding.InvokeAsync(id, current, token, target, observed: true, legacyNamedSelector: string.IsNullOrWhiteSpace(request.Name) ? null : selectors).ConfigureAwait(false);
            if (result["kind"]?.GetValue<string>() != "ui_invoke_observed_success")
            {
                var message = result["message"]?.GetValue<string>() ?? "Invocation could not be confirmed.";
                return result["outcome"]?.GetValue<string>() is "unknown" or "invoked"
                    ? LegacyUncertainError(message, state) : LegacyError(message, state);
            }
            var payload = new JsonObject();
            foreach (var key in new[] { "found", "automationId", "name", "controlType", "className", "rect" })
                payload[key] = element[key]?.DeepClone();
            payload["invoked"] = true;
            payload["method"] = "InvokePattern";
            return LegacyResponse(payload, state);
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
                if (IsLegacyActionTool(name))
                {
                    // The action route needs no prior find: each action publishes its own
                    // selector and binds the element it resolves, once.
                    var bridgeRoute = binding.ActionsUseConfiguredBridge;
                    if (LegacyActionInputResult(name, args, state, bridgeRoute) is { } invalid)
                        return invalid;
                    return await CallLegacyActionAsync(name, args, state, binding, Current, bridgeRoute, scope.Window,
                        cancellation.Token).ConfigureAwait(false);
                }
                if (IsLegacyDiscoveryTool(name))
                    return await CallLegacyDiscoveryAsync(name, args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                if (name == "ui_invoke")
                    return await InvokeLegacySelectorAsync(args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                if (scope.Selection is not { } selected || !Current())
                    return LegacyError("Find the element in the original window first.", state);
                if (!TryReadLegacyWpfWidth(args, out var maxWidth)) return LegacyError("Invalid screenshot width.", state);
                var image = await binding.CaptureObservedWindowPngAsync(selected, maxWidth, Current, cancellation.Token).ConfigureAwait(false);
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
