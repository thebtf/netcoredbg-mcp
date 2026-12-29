using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private readonly ProviderTextHost _providerText = new();

        private async Task CloseProviderTextAsync()
        {
            try { await _providerText.CloseAsync().ConfigureAwait(false); }
            catch (ProviderTextCleanupUnconfirmedException error) { throw new SessionCleanupUnconfirmedException(error); }
        }

        private static bool ValidTextArguments(Dictionary<string, JsonElement> args) => args.All(pair => pair.Key switch
        {
            "action" => pair.Value.ValueKind == JsonValueKind.String,
            "automation_id" or "name" or "control_type" or "root_id" or "xpath" or "text" or "replacement_mode" =>
                pair.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
            "selection_start" or "selection_end" => pair.Value.ValueKind == JsonValueKind.Null || JsonIntegerInput.TryRead(pair.Value, out _),
            _ => false
        });

        private static JsonObject TextSelector(Dictionary<string, JsonElement> args)
        {
            var selector = new JsonObject();
            foreach (var key in new[] { "automation_id", "name", "control_type", "root_id", "xpath" })
                if (args.TryGetValue(key, out var item) && item.GetString() is { Length: > 0 } value) selector[key] = value;
            return selector;
        }

        private static CallToolResult? InvalidTextRead(Dictionary<string, JsonElement> args, string state)
        {
            var action = args["action"].GetString();
            if (args.TryGetValue("replacement_mode", out var mode) && mode.ValueKind != JsonValueKind.Null)
                return WindowStateReply(state, ProviderTextWire.Blocked("replacement_mode_requires_set_text"));
            if (action is not ("read" or "get_state" or "state" or "assert_selection"))
                return WindowStateReply(state, new JsonObject
                {
                    ["status"] = "FAIL",
                    ["reason"] = "unknown text action",
                    ["action"] = action,
                    ["accepted_actions"] = new JsonArray("read", "get_state", "state", "assert_selection", "set_text"),
                    ["next_step"] = "Use ui_text(action=\"read\"|\"get_state\"|\"assert_selection\"|\"set_text\") for bounded TextBox evidence."
                });
            if (TextSelector(args).Count == 0) return WindowStateReply(state, new JsonObject { ["status"] = "FAIL", ["reason"] = "invalid selector" });
            if (action == "assert_selection" && (!args.TryGetValue("selection_start", out var a) || a.ValueKind == JsonValueKind.Null ||
                !args.TryGetValue("selection_end", out var b) || b.ValueKind == JsonValueKind.Null))
                return WindowStateReply(state, new JsonObject { ["status"] = "FAIL", ["reason"] = "selection_start and selection_end are required", ["action"] = action });
            return null;
        }

        private static string FieldFailureMessage(string tool, JsonObject selector, JsonObject failure)
        {
            var root = (string?)selector["root_id"];
            var id = (string?)selector["automation_id"];
            var name = (string?)selector["name"];
            var type = (string?)selector["control_type"];
            var code = (string)failure["failure"]!;
            if (code.StartsWith("fallback_", StringComparison.Ordinal))
            {
                if (code == "fallback_xpath") return "XPath search requires FlaUI backend. Use automationId/name/controlType for text extraction on pywinauto.";
                var criteria = code.StartsWith("fallback_root_", StringComparison.Ordinal)
                    ? NativeUiFallbackDiscovery.CriteriaText(root, null, null) : NativeUiFallbackDiscovery.CriteriaText(id, name, type);
                return code.EndsWith("ambiguous", StringComparison.Ordinal) ? NativeUiFallbackDiscovery.AmbiguousReason(criteria, (int)failure["matches"]!) : NativeUiFallbackDiscovery.NotFoundReason(criteria);
            }
            const string prefix = "FlaUI bridge error: Internal error: ";
            if (code == "primary_root_missing") return prefix + $"Root element not found: '{root}'. Use get_tree to verify the element exists or use set_active_window to target a top-level window by name.";
            if (code == "primary_root_ambiguous") return $"Ambiguous root '{root}': more than one element matches in the selected window.";
            if (code == "primary_invalid_type") return prefix + $"Unknown controlType: {type}";
            if (tool == NativeTextObservation.State) return prefix + "Element not found for the query selector.";
            var parts = new List<string>(4);
            if (id is not null) parts.Add($"automationId='{id}'");
            if ((string?)selector["xpath"] is { } xpath) parts.Add($"xpath='{xpath}'");
            if (name is not null) parts.Add($"name='{name}'");
            if (type is not null) parts.Add($"controlType='{type}'");
            return prefix + "Element not found. Search: " + (parts.Count == 0 ? "(no criteria)" : string.Join(", ", parts));
        }

        private async Task<CallToolResult> ReadTextAsync(Dictionary<string, JsonElement> args, string state, LegacyWpfScope scope,
            NativeScene.NativeSceneSessionBinding binding, NetCoreDbgSession session, Func<bool> current, CancellationToken token)
        {
            var selector = TextSelector(args);
            var action = args["action"].GetString();
            var tool = action == "read" ? NativeTextObservation.Extract : NativeTextObservation.State;
            if (!_slots.TryGetValue(scope.SessionId, out var slot) || slot.TryAcquire() is not { } lifetime)
                return LegacyError("The debug session is no longer active.", state);
            using (lifetime)
            using (var operation = CancellationTokenSource.CreateLinkedTokenSource(token, lifetime.AbortToken))
            {
                bool Live() => current() && !slot.IsClosing && !operation.IsCancellationRequested;
                JsonObject reply;
                if (slot.IsAttached)
                {
                    using var target = session.AcquireProviderTextTarget();
                    if (target is null) return LegacyError("The attached process identity is unavailable.", state);
                    reply = await binding.ObserveAttachedTextAsync(target, tool, selector, Live, operation.Token).ConfigureAwait(false);
                }
                else
                {
                    await BindInitialWindowOnceAsync(scope, binding, Live, operation.Token).ConfigureAwait(false);
                    reply = await binding.ObserveLegacyDiscoveryAsync(tool, selector, scope.WindowExplicitlySelected ? scope.Window : scope.TextWindow,
                        scope.InitialStateWindow, Live, operation.Token).ConfigureAwait(false);
                }
                if (!Live() || (string?)reply["kind"] != "legacy_discovery")
                    return LegacyError((string?)reply["message"] ?? "The selected window is no longer observable.", state);
                if (reply["data"] is JsonObject failure && NativeTextObservation.IsFieldFailure(failure))
                {
                    var error = FieldFailureMessage(tool, selector, failure);
                    if (tool == NativeTextObservation.State) return WindowStateReply(state, NativeTextObservation.QueryFailure(selector, error));
                    if (new[] { "not found", "not_found", "no element", "no such element", "no matching element", "unable to find" }.Any(s => error.Contains(s, StringComparison.OrdinalIgnoreCase)))
                        return WindowStateReply(state, new JsonObject
                        {
                            ["status"] = "BLOCKED",
                            ["reason"] = "selector not found",
                            ["requested"] = new JsonObject { ["selector"] = selector },
                            ["accepted"] = new JsonObject { ["selector_keys"] = new JsonArray("automation_id", "name", "control_type", "root_id", "xpath") },
                            ["next_step"] = "Inspect the fixture UI tree and update the selector.",
                            ["result"] = new JsonObject { ["status"] = "BLOCKED", ["reason"] = error }
                        });
                    return LegacyError(error, state);
                }
                if (reply["data"] is not JsonObject data || !NativeTextObservation.IsFieldReply(tool, data))
                    return LegacyError("The selected field observation is unavailable.", state);
                if (!scope.WindowExplicitlySelected) scope.TextWindow ??= reply["window"]!.DeepClone().AsObject();
                data["selector"] = selector;
                if (tool == NativeTextObservation.Extract) data["status"] = "PASS";
                if (action != "assert_selection") return WindowStateReply(state, data);
                JsonIntegerInput.TryRead(args["selection_start"], out var start);
                JsonIntegerInput.TryRead(args["selection_end"], out var end);
                return WindowStateReply(state, NativeTextObservation.AssertSelection(data, start, end));
            }
        }

        private async Task<JsonObject> ReplaceSmokeTextAsync(JsonObject selector, string text, long generation, string? id,
            SessionSlot? originalSlot, string? owner, RequestId requestId, CancellationToken token)
        {
            Task<CallToolResult> pending;
            await _legacyGate.WaitAsync(token).ConfigureAwait(false);
            try
            {
                if (id is null) return ProviderTextWire.Blocked("no_active_session");
                if (originalSlot is null || !SmokeUiSessionMatches(generation, id, owner) || Volatile.Read(ref _shutdownRequested))
                    return ProviderTextWire.Blocked("provider_session_changed");
                pending = BeginOwnedProvider(selector, text, owner, requestId, token, LegacySnapshot().State, originalSlot);
            }
            finally { _legacyGate.Release(); }

            var result = await pending.ConfigureAwait(false);
            return result.StructuredContent is { } body && body.TryGetProperty("data", out var data)
                ? JsonSerializer.SerializeToNode(data)!.AsObject()
                : ProviderTextWire.Blocked("provider_operation_unresolved");
        }

        // Enters with _legacyGate held. Return a task, not an awaited result: the caller releases
        // admission before the receiver starts; only the final one-byte grant needs it again.
        private Task<CallToolResult> BeginProviderWrite(Dictionary<string, JsonElement> args, string? owner, RequestId requestId,
            CancellationToken cancellationToken)
        {
            var state = LegacySnapshot().State;
            Task<CallToolResult> Reply(JsonObject result) => Task.FromResult(WindowStateReply(state, result));
            var selector = new JsonObject();
            foreach (var key in new[] { "automation_id", "name", "control_type", "root_id", "xpath" })
                if (args.TryGetValue(key, out var value) && value.GetString() is { } criterion) selector[key] = criterion;
            if (selector.Count == 0) return Reply(ProviderTextWire.Result("FAIL", "not_started", false, "invalid selector"));
            if (!args.TryGetValue("text", out var textArg) || textArg.GetString() is not { } text)
                return Reply(ProviderTextWire.Result("FAIL", "not_started", false, "text is required"));
            if (!args.TryGetValue("replacement_mode", out var mode) || mode.GetString() != "provider_value")
                return Reply(ProviderTextWire.Blocked("replacement_mode_required"));
            if (ProviderTextWire.Refusal(selector, text) is { } reason) return Reply(ProviderTextWire.Blocked(reason));
            return BeginOwnedProvider(selector, text, owner, requestId, cancellationToken, state);
        }

        private Task<CallToolResult> BeginOwnedProvider(JsonObject? selector, string? text, string? owner,
            RequestId requestId, CancellationToken cancellationToken, string state, SessionSlot? originalSlot = null)
        {
            var clipboard = selector is null;
            Task<CallToolResult> Reply(JsonObject data) => Task.FromResult(clipboard
                ? LegacyError((string?)data["reason"] == "no_active_session" ? "No debug session is active. Start debugging first." : "Process identity is unavailable.", state)
                : WindowStateReply(state, data));
            if (_legacySessionId is not { } id || _legacyAttachClosing || _legacyStarting || _legacyStopping)
                return Reply(ProviderTextWire.Blocked("no_active_session"));
            if (clipboard)
            {
                if (!_nativeSceneBindings.TryGetValue(id, out var binding)) return Reply(ProviderTextWire.Blocked("process_identity_unavailable"));
                if (_desktopUiAvailable)
                {
                    if (!binding.HasClipboardBackend) return Task.FromResult(LegacyError("FlaUI bridge required for Clipboard (STA threading)", state));
                    if (!binding.IsPackagedClipboardBackend) return Task.FromResult(LegacyError("The packaged clipboard provider is unavailable.", state));
                }
            }
            var session = _legacyAttachSession ?? _sessions.GetValueOrDefault(id);
            var slot = _legacyAttachSlot ?? _slots.GetValueOrDefault(id);
            if (originalSlot is not null && !ReferenceEquals(originalSlot, slot))
                return Reply(ProviderTextWire.Blocked("provider_session_changed"));
            if (session is null || slot is null || slot.TryAcquire() is not { } lifetime)
                return Reply(ProviderTextWire.Blocked("no_active_session"));
            if (!_desktopUiAvailable)
            {
                lifetime.Dispose();
                return Task.FromResult(DesktopUiUnavailable(state, clipboard ? null : ProviderTextWire.Blocked("desktop_ui_backend_unavailable")));
            }
            var target = clipboard ? session.AcquireProviderTextTarget() : session.AcquireProviderTextWriteTarget();
            if (target is null)
            {
                lifetime.Dispose();
                return Reply(ProviderTextWire.Blocked("process_identity_unavailable"));
            }
            if (_legacyWpfScope is not { } scope || scope.SessionId != id || scope.Owner != owner)
                Interlocked.Exchange(ref _legacyWpfScope, scope = new LegacyWpfScope(id, owner))?.Retire();
            var generation = _legacySessionGeneration;
            bool Current() => ReferenceEquals(Volatile.Read(ref _legacyWpfScope), scope) &&
                (originalSlot is null || SmokeUiSessionMatches(generation, id, owner) && ReferenceEquals(originalSlot, _slots.GetValueOrDefault(id)));
            async Task<bool> Admit(Func<bool> commit, CancellationToken token)
            {
                await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    return Current() && _legacyHasOwner && _legacyOwner == owner && _legacySessionId == id &&
                        generation == _legacySessionGeneration && !_legacyStarting && !_legacyStopping && !_legacyAttachClosing &&
                        !Volatile.Read(ref _shutdownRequested) && slot.TryGrantProviderWrite(commit);
                }
                finally { _legacyGate.Release(); }
            }
            return Receive();

            async Task<CallToolResult> Receive()
            {
                using (lifetime)
                using (var cancel = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lifetime.AbortToken))
                {
                    if (!_uiInvokeRequests.TryAdd(requestId, cancel))
                    {
                        target.Dispose();
                        return LegacyError("Repeated active request ID.", state);
                    }
                    try
                    {
                        if (!clipboard) return WindowStateReply(state, await _providerText.ReplaceAsync(target, selector!, text!, Admit, Current, cancel.Token).ConfigureAwait(false));
                        var reply = await _providerText.ClipboardAsync(target, text, Admit, Current, cancel.Token).ConfigureAwait(false);
                        if (reply["data"] is JsonObject data && Current() && !slot.IsClosing) return WindowStateReply(state, data);
                        return LegacyError(text is not null && (string?)reply["effect_state"] is "unknown" or "completed"
                            ? "Clipboard write may have completed; do not retry automatically." : "The clipboard operation could not be confirmed.", state);
                    }
                    finally { _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancel)); }
                }
            }
        }
    }
}
