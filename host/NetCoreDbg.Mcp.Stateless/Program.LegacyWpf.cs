using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;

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
            internal bool WindowExplicitlySelected;
            internal NativeSceneSessionBinding.InitialStateRoot? InitialStateWindow;

            internal LegacyWpfSelection? Selection;
        }

        private sealed record LegacyWpfSelection(string AutomationId, JsonObject Target, JsonObject Element);

        private static bool IsLegacyDiscoveryTool(string name) => name is
            "ui_get_window_tree" or "ui_switch_window" or "ui_find_element" or "ui_query" or "ui_wait_for" or
            "ui_focus" or "ui_get_focused_element";

        private static CallToolResult WindowStateReply(string state, JsonObject? data, string? error = null)
        {
            var actions = state == "stopped" ? LegacyActions(state) : ReleasedActions(state);
            return data is not null ? Result(new { state, next_actions = actions, message = LegacyStateMessage(state), data }, false) :
                Result(new { error, state, next_actions = actions, message = $"Error: {error}. Try one of the suggested next_actions." }, false);
        }

        private static bool IsWindowStateTool(string name) => name is "ui_maximize_window" or "ui_minimize_window" or "ui_restore_window" or
            "ui_move_window" or "ui_resize_window" or "ui_close_window";

        private static bool ReadWindowTransform(string name, Dictionary<string, JsonElement> args, out (int First, int Second) geometry)
        {
            geometry = default;
            var move = name == "ui_move_window";
            if (!args.TryGetValue(move ? "x" : "width", out var a) || !JsonIntegerInput.TryRead(a, out var first) || first is < int.MinValue or > int.MaxValue ||
                !args.TryGetValue(move ? "y" : "height", out var b) || !JsonIntegerInput.TryRead(b, out var second) || second is < int.MinValue or > int.MaxValue) return false;
            geometry = ((int)first, (int)second);
            return true;
        }

        private static CallToolResult? InvalidResize(string name, Dictionary<string, JsonElement> args, string state)
        {
            if (name != "ui_resize_window" || !ReadWindowTransform(name, args, out var g)) return null;
            if (g.First <= 0) return WindowStateReply(state, null, $"width must be positive, got {g.First}");
            return g.Second <= 0 ? WindowStateReply(state, null, $"height must be positive, got {g.Second}") : null;
        }

        private static bool IsLegacyWpfTool(string name) => IsLegacyDiscoveryTool(name) || IsWindowStateTool(name) || name is "ui_click" or "ui_invoke" or "ui_take_screenshot" or "ui_set_focus" or "ui_bring_to_front" or NativeProviderScroll.Tool;

        private static bool ValidLegacyWpfArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (name == NativeProviderScroll.Tool) return NativeProviderScroll.TryReadArguments(args, out _);
            if (name == "ui_bring_to_front") return args.Count == 0;
            if (name is "ui_set_focus" or "ui_click") return args.All(p => p.Key is ("automation_id" or "name" or "control_type" or "root_id" or "xpath") &&
                p.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null);
            if (IsWindowStateTool(name))
            {
                var titled = args.TryGetValue("window_title", out var title);
                if (titled && title.ValueKind is not (JsonValueKind.String or JsonValueKind.Null)) return false;
                return name is "ui_move_window" or "ui_resize_window" ? args.Count == (titled ? 3 : 2) && ReadWindowTransform(name, args, out _) : args.Count == (titled ? 1 : 0);
            }
            if (name == "ui_invoke")
                return args.Count == 1 && args.TryGetValue("automation_id", out var id) && id.ValueKind == JsonValueKind.String &&
                    IsValidUiInvokeAutomationId(id.GetString()!);
            if (name == "ui_take_screenshot")
                return args.Keys.All(key => key is "format" or "max_width") && args.TryGetValue("format", out var format) &&
                    format.ValueKind == JsonValueKind.String && format.GetString() == "png" && TryReadLegacyWpfWidth(args, out _);
            if (name == "ui_query" && !args.ContainsKey("fields")) return false;
            if (name == "ui_get_focused_element") return args.Count == 0;
            if (name == "ui_focus" && (!args.TryGetValue("action", out var action) ||
                action.ValueKind != JsonValueKind.String)) return false;
            return args.All(pair => pair.Key switch
            {
                "action" => name == "ui_focus" && pair.Value.ValueKind == JsonValueKind.String,
                "name" or "automation_id" => name != "ui_get_window_tree" && pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
                "root_id" or "control_type" or "xpath" => name is ("ui_find_element" or "ui_query" or "ui_wait_for" or "ui_focus") &&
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
            return null;
        }

        /// <summary>
        /// The released <c>ui_focus</c> input order: session access, then the action, then
        /// the selector. Applied inside the owned-session path so an unknown action is never
        /// reported in place of the released "owned local launch" refusal.
        /// </summary>
        private static CallToolResult? FocusInputResult(Dictionary<string, JsonElement> args, string state)
        {
            var action = args.TryGetValue("action", out var raw) && raw.ValueKind == JsonValueKind.String
                ? raw.GetString() : null;
            if (action != FlaUIBridge.Commands.NativeUiFocusObservation.AcceptedAction)
                return LegacyResponse(FlaUIBridge.Commands.NativeUiFocusObservation.UnknownAction(action), state);
            var selector = new JsonObject();
            foreach (var key in FlaUIBridge.Commands.NativeUiFocusObservation.SelectorKeys)
                if (args.TryGetValue(key, out var value) && value.ValueKind == JsonValueKind.String &&
                    !string.IsNullOrEmpty(value.GetString()))
                    selector[key] = value.GetString();
            return selector.Count == 0
                ? LegacyResponse(FlaUIBridge.Commands.NativeUiFocusObservation.InvalidSelector(), state)
                : null;
        }

        /// <summary>
        /// The released <c>ui_focus</c> public envelope: the bounded assert answer with the
        /// caller's selector, or the released selector-blocked envelope when the backend
        /// could not resolve the selector. Both are rebuilt from the shared contract, so a
        /// backend object never decides which fields a client sees.
        /// </summary>
        private static JsonObject FocusResponse(JsonObject data, Dictionary<string, JsonElement> args)
        {
            var arguments = new JsonObject();
            foreach (var key in FlaUIBridge.Commands.NativeUiFocusObservation.SelectorKeys)
                if (args.TryGetValue(key, out var value) && value.ValueKind == JsonValueKind.String &&
                    !string.IsNullOrEmpty(value.GetString()))
                    arguments[key] = value.GetString();
            var selector = FlaUIBridge.Commands.NativeUiFocusObservation.Selector(arguments);
            var reason = data["reason"]?.GetValue<string>();
            return FlaUIBridge.Commands.NativeUiFocusObservation.IsSelectorMiss(reason)
                ? FlaUIBridge.Commands.NativeUiFocusObservation.SelectorMiss(selector, reason!)
                : FlaUIBridge.Commands.NativeUiFocusObservation.Bounded(data, selector);
        }

        private static async Task BindInitialWindowOnceAsync(LegacyWpfScope scope, NativeSceneSessionBinding binding, Func<bool> current, CancellationToken token)
        {
            // A request can arrive before the first HWND exists. Only a successful observation fixes the original root.
            scope.InitialStateWindow ??= await binding.BindInitialStateRootAsync(current, token).ConfigureAwait(false);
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
            if (name == "ui_focus" && FocusInputResult(args, state) is { } focusInvalid) return focusInvalid;
            await BindInitialWindowOnceAsync(scope, binding, current, token).ConfigureAwait(false);
            var waiting = name == "ui_wait_for";
            var seconds = waiting && args.TryGetValue("timeout", out var timeout) ? Math.Clamp(timeout.GetDouble(), 0.5, 30) : 5;
            arguments.Remove("timeout");
            var start = Stopwatch.GetTimestamp();
            string? lastError;
            do
            {
                // An implicit focus observation must neither inherit a discovery selection nor create one.
                var implicitFocus = name is "ui_focus" or "ui_get_focused_element" && !scope.WindowExplicitlySelected;
                var elapsed = Stopwatch.GetElapsedTime(start);
                var result = await binding.ObserveLegacyDiscoveryAsync(waiting ? "ui_find_element" : name, arguments,
                    implicitFocus ? null : scope.Window, scope.InitialStateWindow, current, token).ConfigureAwait(false);
                if (!current() || result["kind"]?.GetValue<string>() != "legacy_discovery")
                {
                    scope.Selection = null;
                    return LegacyError(result["message"]?.GetValue<string>() ?? "The selected window is no longer observable.", state);
                }
                if (result["data"] is JsonObject data)
                {
                    if (name == "ui_switch_window" || scope.Window is null && !implicitFocus)
                        scope.Window = result["window"]!.DeepClone().AsObject();
                    if (name == "ui_switch_window") scope.WindowExplicitlySelected = true;
                    if (waiting) return LegacyResponse(new { found = true, elapsed = Math.Round(elapsed.TotalSeconds, 2), element = data }, state);
                    if (name == "ui_find_element" && result["target"] is JsonObject target && data["found"]?.GetValue<bool>() == true &&
                        data["automationId"]?.GetValue<string>() is { } id && IsValidUiInvokeAutomationId(id))
                        scope.Selection = new(id, target, data);
                    if (name == "ui_focus")
                        return LegacyResponse(FocusResponse(data, args), state);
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
                if (name == "ui_bring_to_front")
                {
                    var reply = await binding.RequestForegroundAsync(Current, cancellation.Token).ConfigureAwait(false);
                    if ((string?)reply["status"] != "complete" || reply["data"] is not JsonObject data)
                        return WindowStateReply(state, null, (string?)reply["message"] ?? "Foreground activation could not be confirmed; do not automatically retry.");
                    if (reply["foregroundExecution"] is JsonObject trace)
                    {
                        trace["requestId"] = requestId.ToString();
                        Console.Error.WriteLine("NATIVE_FOREGROUND " + trace.ToJsonString());
                    }
                    if (!Current()) data["activated"] = false;
                    return WindowStateReply(state, data);
                }
                if (name == NativeProviderScroll.Tool)
                {
                    if (state == "stopped") return WindowStateReply(state, null, "The app is stopped at a breakpoint. Resume with continue_execution() first.");
                    if (!NativeProviderScroll.TryReadArguments(args, out var scroll)) return WindowStateReply(state, null, "Invalid scroll arguments.");
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var reply = await binding.ChangeControlAsync(name, scroll, scope.WindowExplicitlySelected ? scope.Window : null,
                        scope.InitialStateWindow, Current, cancellation.Token).ConfigureAwait(false);
                    if (!Current()) return WindowStateReply(state, null, "The session changed during the scroll request; do not automatically retry.");
                    return (string?)reply["status"] == "complete" && reply["data"] is JsonObject scrolled
                        ? WindowStateReply(state, scrolled)
                        : WindowStateReply(state, null, (string?)reply["message"] ?? NativeProviderScroll.Unconfirmed);
                }
                if (name == "ui_click")
                {
                    if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                    if (!args.TryGetValue("automation_id", out var rawId) || rawId.GetString() is not { } id || !IsValidUiInvokeAutomationId(id) ||
                        args.Any(p => p.Key != "automation_id" && !string.IsNullOrEmpty(p.Value.GetString())))
                        return LegacyError("This click route requires only an AutomationId and does not send physical pointer input.", state);
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var window = scope.WindowExplicitlySelected ? scope.Window : scope.InitialStateWindow?.Window;
                    if (window is null || !Current()) return LegacyError("The original window could not be verified for the click.", state);
                    var match = await binding.ObserveLegacyDiscoveryAsync("ui_find_element", new JsonObject { ["automation_id"] = id },
                        window, scope.InitialStateWindow, Current, cancellation.Token).ConfigureAwait(false);
                    if (match["target"] is not JsonObject target || (bool?)match["data"]?["found"] != true || (string?)match["data"]?["automationId"] != id ||
                        !JsonNode.DeepEquals(window, match["window"]) || !Current())
                        return LegacyError((string?)match["error"] ?? (string?)match["message"] ?? "No unique click target in the original window.", state);
                    var result = await binding.InvokeAsync(id, Current, cancellation.Token, target).ConfigureAwait(false);
                    if (!Current()) return LegacyError("The session changed during the click request; do not automatically retry.", state);
                    return (string?)result["kind"] == "ui_invoke_success"
                        ? LegacyResponse(new { clicked = true, automationId = id, method = "InvokePattern" }, state)
                        : LegacyError((string?)result["message"] ?? "The click outcome could not be confirmed; do not automatically retry.", state);
                }
                if (name == "ui_set_focus")
                {
                    var selector = new JsonObject();
                    foreach (var pair in args) if (pair.Value.GetString() is { Length: > 0 } value) selector[pair.Key] = value;
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var focusReply = await binding.ChangeControlAsync(name, selector, scope.WindowExplicitlySelected ? scope.Window : null,
                        scope.InitialStateWindow, Current, cancellation.Token).ConfigureAwait(false);
                    if (!Current()) return WindowStateReply(state, null, "The session changed during the control focus request; do not automatically retry.");
                    if ((string?)focusReply["status"] == "complete" && focusReply["data"] is JsonObject focused)
                    {
                        if (focusReply["focusExecution"] is JsonObject receipt)
                        {
                            receipt["requestId"] = requestId.ToString();
                            Console.Error.WriteLine("NATIVE_CONTROL_FOCUS " + receipt.ToJsonString());
                        }
                        // The released wrapper supplies this route identifier, not the provider. Native execution is recorded separately.
                        if ((bool?)focusReply["optionalBackend"] == true) focused["method"] = "pywinauto";
                        return WindowStateReply(state, focused);
                    }
                    return WindowStateReply(state, null, (string?)focusReply["message"] ?? "Control focus could not be confirmed; do not automatically retry.");
                }
                if (IsWindowStateTool(name))
                {
                    var title = args.TryGetValue("window_title", out var raw) ? raw.GetString() : null;
                    await BindInitialWindowOnceAsync(scope, binding, Current, cancellation.Token).ConfigureAwait(false);
                    var stateWindow = string.IsNullOrEmpty(title) && scope.WindowExplicitlySelected ? scope.Window : null;
                    (int First, int Second)? transform = name is "ui_resize_window" or "ui_move_window" && ReadWindowTransform(name, args, out var size) ? size : null;
                    var answer = await binding.ChangeWindowStateAsync(name, title, stateWindow, scope.InitialStateWindow, transform, Current, cancellation.Token).ConfigureAwait(false);
                    return (string?)answer["status"] == "complete" && answer["data"] is JsonObject body ? WindowStateReply(state, body) :
                        WindowStateReply(state, null, (string?)answer["message"] ?? "Window state change could not be confirmed; do not automatically retry.");
                }
                if (IsLegacyDiscoveryTool(name))
                    return await CallLegacyDiscoveryAsync(name, args, state, scope, binding, Current, cancellation.Token).ConfigureAwait(false);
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
