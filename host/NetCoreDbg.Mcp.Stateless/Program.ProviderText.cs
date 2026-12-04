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
            if (_legacySessionId is not { } id || _legacyAttachClosing || _legacyStarting || _legacyStopping)
                return Reply(ProviderTextWire.Blocked("no_active_session"));
            var session = _legacyAttachSession ?? _sessions.GetValueOrDefault(id);
            var slot = _legacyAttachSlot ?? _slots.GetValueOrDefault(id);
            if (session is null || slot is null || slot.TryAcquire() is not { } lifetime)
                return Reply(ProviderTextWire.Blocked("no_active_session"));
            var target = session.AcquireProviderTextTarget();
            if (target is null)
            {
                lifetime.Dispose();
                return Reply(ProviderTextWire.Blocked("process_identity_unavailable"));
            }
            if (_legacyWpfScope is not { } scope || scope.SessionId != id || scope.Owner != owner)
                Volatile.Write(ref _legacyWpfScope, scope = new LegacyWpfScope(id, owner));
            var generation = _legacySessionGeneration;
            bool Current() => ReferenceEquals(Volatile.Read(ref _legacyWpfScope), scope);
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
                        var reply = await _providerText.ReplaceAsync(target, selector, text, Admit, Current, cancel.Token).ConfigureAwait(false);
                        return WindowStateReply(state, reply);
                    }
                    finally { _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancel)); }
                }
            }
        }
    }
}
