using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private (LegacyWpfScope Scope, NativeHeldModifiers State, NativeSceneSessionBinding.HeldModifierRecipient Recipient)? _heldModifierLease;

        private NativeHeldModifiers.Retirement DrainHeldModifiersUnderLifetimeGate()
        {
            if (_heldModifierLease is not { } lease) return default;
            // The operation may already have dispatched. Keep the keys held until it and its helper settle.
            if (!lease.Scope.TryEnter())
                return new(new("A window operation is still in progress; no modifier release was attempted."), null);
            try
            {
                if (_nativeSceneBindings.TryGetValue(lease.Scope.SessionId, out var binding) && !binding.TryClearRetainedUiHelper())
                    return new(new("A previous window operation has unconfirmed cleanup; no modifier release was attempted.", true), null);
                var outcome = lease.State.Retire();
                if (outcome.Blocker is { } failure)
                    return new(new($"Release of held modifiers is incomplete: {failure.Message} Restore focus to the original window and release its modifiers before changing the session.", true), null);
                _heldModifierLease = null;
                return outcome;
            }
            finally { lease.Scope.Exit(); }
        }

        private bool HeldModifierOwnerBlocksExpiry(string sessionId, string? caller, string operation, out bool recover)
        {
            lock (_lifetimeGate)
            {
                recover = false;
                if (_heldModifierLease is not { } lease || lease.Scope.SessionId != sessionId) return false;
                if (lease.Scope.Owner != caller) return true;
                recover = ReferenceEquals(_legacyWpfScope, lease.Scope) && operation is ("ui_bring_to_front" or NativeHeldModifiers.Release);
                return false;
            }
        }

        private NativeSceneSessionBinding.HeldModifierRecipient? HeldRecipientForForeground(LegacyWpfScope scope)
        {
            lock (_lifetimeGate)
                return _heldModifierLease is { } lease && ReferenceEquals(lease.Scope, scope) ? lease.Recipient : null;
        }

        private static CallToolResult WithHeldModifierRetirementWarning(CallToolResult result, string? warning)
        {
            if (warning is null || result.StructuredContent is not { ValueKind: JsonValueKind.Object } structured) return result;
            var body = JsonNode.Parse(structured.GetRawText())!.AsObject();
            body["modifier_cleanup_warning"] = warning;
            body["message"] = body["message"] is JsonValue message && message.TryGetValue<string>(out var existing)
                ? existing + " " + warning : warning;
            return Result(body, result.IsError == true);
        }

        private bool HeldInputMatches(LegacyWpfScope scope)
        {
            lock (_lifetimeGate)
                return _heldModifierLease is not { } lease || ReferenceEquals(lease.Scope, scope) && lease.State.CanReceive();
        }

        private bool HasHeldInput(LegacyWpfScope scope)
        {
            lock (_lifetimeGate)
                return _heldModifierLease is { } lease && ReferenceEquals(lease.Scope, scope);
        }

        private static CallToolResult HeldModifierFailure(NativeHeldModifiers.Failure failure, string state) => failure.Uncertain
            ? LegacyUncertainError(failure.Message, state)
            : LegacyError(failure.Message, state);

        private static CallToolResult HeldModifierRetirementRefused(NativeHeldModifiers.Failure failure, string state) =>
            failure.Uncertain
                ? LegacyUncertainError(failure.Message + " Do not automatically retry.", state)
                : LegacyError(failure.Message, state);

        private async Task<CallToolResult> CallHeldModifiersAsync(string operation, ushort[]? requested, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, bool stealth, Func<bool> current, CancellationToken token)
        {
            if (!binding.ActionsUseConfiguredBridge && operation != NativeHeldModifiers.Read)
                return LegacyError($"FlaUI bridge required for {operation[3..]}. The pywinauto backend does not track persistent modifier state.", state);
            if (operation == NativeHeldModifiers.Hold && requested is { Length: > 0 })
            {
                if (stealth) return LegacyError("Persistent modifier input requires the original foreground window, with stealth disabled.", state);
                if (state == "stopped") return LegacyError("The app is stopped at a breakpoint. Resume with continue_execution() first.", state);
                await BindInitialWindowOnceAsync(scope, binding, current, token).ConfigureAwait(false);
            }
            lock (_lifetimeGate)
            {
                if (!current()) return LegacyError("The selected window is no longer observable.", state);
                var lease = _heldModifierLease;
                if (lease is { } active && !ReferenceEquals(active.Scope, scope))
                    return LegacyError("A prior input owner has unreleased modifiers.", state);
                if (operation == NativeHeldModifiers.Read || requested is { Length: 0 })
                    return LegacyResponse(lease?.State.Snapshot(operation) ?? NativeHeldModifiers.Empty(operation), state);
                if (operation == NativeHeldModifiers.Release)
                {
                    if (lease is null) return LegacyResponse(NativeHeldModifiers.Empty(operation), state);
                    if (!binding.TryClearRetainedUiHelper())
                        return LegacyUncertainError("A previous window operation has unconfirmed cleanup; no modifier release was attempted. Do not automatically retry.", state);
                }
                if (lease is null)
                {
                    var selected = scope.WindowExplicitlySelected ? scope.Window : null;
                    if (binding.BindHeldModifierRecipient(selected, scope.InitialStateWindow) is not { } recipient)
                        return LegacyError("The original keyboard recipient could not be confirmed in foreground.", state);
                    lease = (scope, NativeHeldModifiers.ForWindows(recipient.CanReceive, recipient.Gone), recipient);
                }
                var ledger = lease.Value.State;
                var failure = operation == NativeHeldModifiers.Hold ? ledger.Acquire(requested!, current) : ledger.ReleaseOwned(requested, current);
                _heldModifierLease = ledger.HasOwnedKeys ? lease : null;
                return failure is null ? LegacyResponse(ledger.Snapshot(operation), state) : HeldModifierFailure(failure, state);
            }
        }
    }
}
