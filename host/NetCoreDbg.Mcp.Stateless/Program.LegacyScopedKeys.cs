using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private sealed class ScopedKeyLease(LegacyWpfScope scope, NativeSceneSessionBinding binding) : IDisposable
        {
            internal LegacyWpfScope Scope { get; } = scope;
            internal NativeSceneSessionBinding Binding { get; } = binding;
            internal NativeSceneSessionBinding.ScopedKeyRecipient? Recipient { get; set; }
            internal NativeKeySequence.Release Release { get; set; } = new(null);
            public void Dispose() => Recipient?.Dispose();
        }

        private ScopedKeyLease? _scopedKeyLease;

        private bool ScopedKeyExpiryRequiresTerminalReceiver(string sessionId, string? caller, string operation, out bool recover)
        {
            lock (_lifetimeGate)
            {
                recover = false;
                if (_scopedKeyLease is not { } lease || lease.Scope.SessionId != sessionId) return false;
                if (lease.Scope.Owner != caller) return true;
                recover = ReferenceEquals(_legacyWpfScope, lease.Scope) && operation == NativeForeground.Tool;
                return false;
            }
        }

        private void ClearScopedKeyLease(ScopedKeyLease lease)
        {
            _scopedKeyLease = null;
            lease.Dispose();
        }

        private NativeHeldModifiers.Retirement RetireScopedKeysUnderLifetimeGate(bool terminalOnly)
        {
            if (_scopedKeyLease is not { } lease) return default;
            if (!lease.Scope.TryEnter())
                return new(new("A scoped key operation is still in progress; cleanup cannot be confirmed.", true), null);
            try
            {
                var settled = lease.Binding.TryClearRetainedUiHelper();
                var terminal = settled && lease.Recipient?.Foreground.Gone() == true;
                if (terminalOnly && !terminal)
                    return new(new("The original scoped key receiver has not been proven gone.", true), null);
                var retired = lease.Release.Retire(settled, terminal);
                if (retired.Blocker is null) ClearScopedKeyLease(lease);
                return retired;
            }
            finally { lease.Scope.Exit(); }
        }

        private async Task<CallToolResult> CallScopedKeysAsync(JsonObject sequence, string state, LegacyWpfScope scope,
            NativeSceneSessionBinding binding, bool stealth, Func<bool> current, CancellationToken token)
        {
            var answer = await RunScopedKeysAsync(sequence, scope, binding, stealth, current, token).ConfigureAwait(false);
            return answer.Delivery == LegacySmokeUiDelivery.Unknown ? LegacyUncertainError(answer.Reason!, state) :
                answer.Data is { } data ? LegacyResponse(data, state) : LegacyError(answer.Reason!, state);
        }

        private async Task<LegacySmokeUiReply> RunScopedKeysAsync(JsonObject sequence, LegacyWpfScope scope,
            NativeSceneSessionBinding binding, bool stealth, Func<bool> current, CancellationToken token)
        {
            ScopedKeyLease lease;
            lock (_lifetimeGate)
            {
                if (!current()) return LegacySmokeUiReply.Refused("The selected window is no longer observable.");
                if (_scopedKeyLease is { } pending) return LegacySmokeUiReply.Unknown(pending.Release.Pending + " " + pending.Release.RecoveryGuidance);
                _scopedKeyLease = lease = new(scope, binding);
            }
            var reply = await binding.KeySequenceAsync(sequence, scope.WindowExplicitlySelected ? scope.Window : null,
                scope.InitialStateWindow, stealth, current, recipient => lease.Recipient = recipient, token).ConfigureAwait(false);
            var status = (string?)reply["status"];
            var cleanupUnconfirmed = (bool?)reply["cleanupUnconfirmed"] == true;
            lock (_lifetimeGate)
            {
                if (status == "complete" && lease.Recipient is { } receiver)
                    lease.Release = NativeKeySequence.ReadDebt(sequence, receiver.Window, receiver.Thread, reply);
                if (status is not ("complete" or "unknown") || lease.Release.Clean && !cleanupUnconfirmed)
                    ClearScopedKeyLease(lease);
            }
            if (status == "unknown" || status == "complete" && (!lease.Release.Known || cleanupUnconfirmed))
                return LegacySmokeUiReply.Unknown((string?)reply["message"] ?? NativeKeySequence.Uncertain +
                    (cleanupUnconfirmed ? " The scoped key helper cleanup could not be confirmed." : " The terminal release frame was invalid."));
            return NativeUiInvokeSession.TakeData(reply) is { } body ? new(status == "blocked" ? LegacySmokeUiDelivery.Refused : LegacySmokeUiDelivery.Completed, body) :
                LegacySmokeUiReply.Refused("Key sequence was not dispatched.", NativeKeySequence.NonDelivery((string?)reply["message"] ?? "Key sequence was not dispatched."));
        }

        private async Task RecoverScopedKeysAsync(ScopedKeyLease lease, JsonObject foreground, Func<bool> ownerCurrent)
        {
            if (lease.Recipient is not { } receiver) return;
            bool CanSend() => ownerCurrent() && receiver.Foreground.CanReceive();
            await lease.Release.RecoverAsync((bool?)foreground["activated"] == true, lease.Binding.TryClearRetainedUiHelper(),
                receiver.ConfirmRootAsync, CanSend, (name, scan, extended) => SignedKeyboardInput.SendStroke(new(scan, extended), true, name))
                .ConfigureAwait(false);
            lock (_lifetimeGate)
            {
                foreground["scoped_key_release"] = lease.Release.Report();
                if (lease.Release.Clean && lease.Binding.TryClearRetainedUiHelper()) ClearScopedKeyLease(lease);
                else foreground["scoped_key_cleanup_warning"] = lease.Release.Pending;
            }
        }
    }
}
