using System.Buffers.Binary;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

// The action exchange over the same private pipe the invoke exchange uses: one prepare
// frame, then one commit frame that can only echo the element identity prepare resolved.
// Nothing here retries, and a lost reply after the commit write stays unknown.
internal sealed partial class NativeUiInvokeBridgeClient
{
    private const int MaximumActionFrameBytes = 8_192;

    /// <summary>
    /// Runs one authorized pattern action. The caller has already admitted the released
    /// arguments and the bound target; this method performs the two-frame exchange and
    /// answers with the helper's own status — <c>succeeded</c> plus the released payload,
    /// <c>blocked</c> plus the released selector payload, a pre-dispatch <c>refused</c>, or
    /// <c>unknown</c> for a provider call whose effect was not confirmed.
    /// </summary>
    internal async Task<JsonObject> SendActionAsync(
        string authorizationNonce,
        JsonObject request,
        Func<bool> authorizeDispatch,
        CancellationToken cancellationToken)
    {
        var fileDialog = NativeUiActionContract.ReadText(request, "action") == "file_dialog";
        if (Interlocked.Exchange(ref _started, 1) != 0 ||
            !NativeUiActionContract.IsPrepare(request) ||
            !IsRequestWithinBounds(request))
        {
            if (fileDialog) TraceFileDialogRefusal("transport-request");
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        }

        var dispatchStarted = false;
        var grid = NativeUiActionContract.IsGridActionRequest(request);
        var maximumBytes = grid ? NativeUiGridContract.MaximumActionResponseBytes : MaximumActionFrameBytes;
        try
        {
            ArgumentException.ThrowIfNullOrWhiteSpace(authorizationNonce);
            var correlationId = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            await _pipe.ConnectAsync(cancellationToken).ConfigureAwait(false);
            await WriteRequestAsync(authorizationNonce, correlationId, request, cancellationToken).ConfigureAwait(false);
            var prepared = await ReadActionResponseAsync(authorizationNonce, correlationId, cancellationToken, maximumBytes)
                .ConfigureAwait(false);
            TraceProviderRefusal(request, prepared, "prepare");
            var status = NativeUiActionContract.ReadStatus(prepared);
            if (status is "refused" or "blocked" || (status == "failed" && NativeUiActionContract.ReadMessage(prepared) is { Length: > 0 }))
                return prepared;
            var elementRuntimeId = NativeUiActionContract.ReadPreparedRuntimeId(prepared["elementRuntimeId"]);
            if (status != "ready" || elementRuntimeId.Length == 0)
                throw new InvalidDataException("The action helper did not prepare the requested element.");

            // Preparation cannot dispatch. Authorize the commit only after the potentially
            // slow UIA reads, and name the prepared element so the commit cannot be replayed
            // against a different one.
            cancellationToken.ThrowIfCancellationRequested();
            if (!authorizeDispatch())
            {
                if (fileDialog) TraceFileDialogRefusal("transport-commit-authorization");
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            }
            cancellationToken.ThrowIfCancellationRequested();
            dispatchStarted = true;
            await WriteRequestAsync(
                authorizationNonce,
                correlationId,
                new JsonObject
                {
                    ["operation"] = NativeUiActionContract.OperationCommit,
                    ["elementRuntimeId"] = new JsonArray(
                        elementRuntimeId.Select(value => (JsonNode)JsonValue.Create(value)!).ToArray()),
                },
                cancellationToken).ConfigureAwait(false);

            var response = await ReadActionResponseAsync(authorizationNonce, correlationId, cancellationToken, maximumBytes)
                .ConfigureAwait(false);
            TraceProviderRefusal(request, response, "commit");
            return NativeUiActionContract.ReadStatus(response) switch
            {
                "succeeded" when response["result"] is JsonObject => response,
                "refused" => response,
                "failed" when NativeUiActionContract.ReadMessage(response) is { Length: > 0 } => response,
                _ => Unknown(),
            };
        }
        catch (Exception error)
        {
            if (fileDialog && !dispatchStarted) TraceFileDialogRefusal("transport-prepare");
            if (grid && Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") == "1")
                Console.Error.WriteLine($"native-ui-grid: {(dispatchStarted ? "commit" : "prepare")} {error.GetType().Name}");
            // A partial commit write, cancellation, lost reply or provider exception can hide
            // a completed action; only a failure before the commit write is a refusal.
            return dispatchStarted ? Unknown() : Refused(NativeUiActionContract.RefusedTargetChanged);
        }
        finally
        {
            ClosePipe();
        }
    }

    internal async Task<JsonObject> SendGridGestureAsync(string nonce, JsonObject request, Func<bool> authorize,
        System.Diagnostics.Process helper, CancellationToken token)
    {
        if (Interlocked.Exchange(ref _started, 1) != 0 || !IsRequestWithinBounds(request))
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        var phase = GridGesturePhase.Prepare;
        JsonObject? visibility = null;
        try
        {
            var correlationId = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            await _pipe.ConnectAsync(token).ConfigureAwait(false);
            if (!ConnectedTo(helper)) return Refused(NativeUiActionContract.RefusedTargetChanged);
            await WriteRequestAsync(nonce, correlationId, request, token).ConfigureAwait(false);
            var reply = await Read().ConfigureAwait(false);
            JsonObject? reveal = null;
            if (NativeUiActionContract.ReadStatus(reply) == NativeUiGridContract.RevealReady)
            {
                reveal = Witness(reply, NativeUiGridContract.RevealWitness, reveal: true);
                RequireAuthority();
                phase = GridGesturePhase.Reveal;
                await Commit(NativeUiGridContract.RevealCommit, NativeUiGridContract.RevealWitness, reveal).ConfigureAwait(false);
                reply = await Read().ConfigureAwait(false);
            }
            if (NativeUiActionContract.ReadStatus(reply) != "ready")
            {
                if (phase == GridGesturePhase.Prepare && NativeUiActionContract.ReadStatus(reply) is "blocked" or "refused" or "failed") return reply;
                if (phase == GridGesturePhase.Reveal && reply["result"] is JsonObject { } report &&
                    report["action_skipped"]?.GetValue<bool>() == true &&
                    (NativeUiActionContract.ReadStatus(reply) == "blocked" && report["viewport_effect_unconfirmed"]?.GetValue<bool>() == false ||
                     NativeUiActionContract.ReadStatus(reply) == "unknown" && report["viewport_effect_unconfirmed"]?.GetValue<bool>() == true)) return reply;
                return Interrupted();
            }
            var row = Witness(reply, NativeUiGridContract.RowWitness, reveal: false);
            if (reveal is not null && new[] { "rootRuntimeId", "searchRootRuntimeId", "gridRuntimeId" }.Any(
                key => !JsonNode.DeepEquals(row[key], reveal[key]))) return Interrupted();
            if (request["selector"]?["ensure_visible"]?.GetValue<bool>() == true)
            {
                if (reply["ensure_visible_result"] is not JsonObject receipt || NativeUiActionContract.ReadStatus(receipt) != "PASS" ||
                    (reveal is null && receipt["already_visible"]?.GetValue<bool>() != true)) return Interrupted();
                visibility = receipt;
                if (reveal is not null) phase = GridGesturePhase.Revealed;
            }
            RequireAuthority();
            phase = GridGesturePhase.Pointer;
            await Commit(NativeUiActionContract.OperationCommit, NativeUiGridContract.RowWitness, row).ConfigureAwait(false);
            reply = await Read().ConfigureAwait(false);
            return reply["result"] is JsonObject result && (NativeUiActionContract.ReadStatus(reply) switch
            {
                "succeeded" => NativeUiGridContract.MatchesGestureResult(row, result) &&
                    JsonNode.DeepEquals(visibility, result["ensure_visible_result"]),
                "blocked" => result["action_skipped"]?.GetValue<bool>() == true &&
                    JsonNode.DeepEquals(visibility, result["ensure_visible_result"]),
                "unknown" => result["pointer_effect_unconfirmed"]?.GetValue<bool>() == true &&
                    JsonNode.DeepEquals(visibility, result["ensure_visible_result"]),
                _ => false,
            }) ? reply : Interrupted();

            Task<JsonObject> Read() => ReadActionResponseAsync(nonce, correlationId, token, NativeUiGridContract.MaximumActionResponseBytes);
            Task Commit(string operation, string key, JsonObject permit) => WriteRequestAsync(nonce, correlationId,
                new JsonObject { ["operation"] = operation, [key] = permit.DeepClone() }, token);
            void RequireAuthority()
            {
                token.ThrowIfCancellationRequested();
                if (!ConnectedTo(helper) || !authorize()) throw new InvalidOperationException("The original grid transaction is no longer current.");
                token.ThrowIfCancellationRequested();
            }
            JsonObject Witness(JsonObject frame, string key, bool reveal) => frame[key] is JsonObject permit &&
                NativeUiGridContract.ValidGestureWitness(permit, request, reveal) ? permit :
                throw new InvalidDataException("The Grid helper sent an invalid effect permit.");
        }
        catch (Exception)
        {
            return Interrupted();
        }
        finally { ClosePipe(); }

        JsonObject Interrupted()
        {
            if (phase == GridGesturePhase.Prepare) return Refused(NativeUiActionContract.RefusedTargetChanged);
            var report = new JsonObject
            {
                ["status"] = "FAIL", ["action_skipped"] = phase != GridGesturePhase.Pointer,
                ["viewport_effect_unconfirmed"] = phase == GridGesturePhase.Reveal,
                ["pointer_effect_unconfirmed"] = phase == GridGesturePhase.Pointer,
            };
            if (visibility is not null) report["ensure_visible_result"] = visibility.DeepClone();
            return new JsonObject { ["status"] = "unknown", ["result"] = report };
        }
    }

    private enum GridGesturePhase { Prepare, Reveal, Revealed, Pointer }

    private async Task<JsonObject> ReadActionResponseAsync(string nonce, string correlationId,
        CancellationToken cancellationToken, int maximumBytes)
    {
        var header = new byte[sizeof(int)];
        await _pipe.ReadExactlyAsync(header, cancellationToken).ConfigureAwait(false);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length < 1 || length > maximumBytes)
            throw new InvalidDataException("The action helper response frame is invalid.");
        var payload = new byte[length];
        await _pipe.ReadExactlyAsync(payload, cancellationToken).ConfigureAwait(false);
        if (DiscoveryResponseJson.Parse(payload) is not JsonObject envelope || envelope.Count != 3 ||
            !StringComparer.Ordinal.Equals(NativeUiActionContract.ReadText(envelope, "nonce"), nonce) ||
            !StringComparer.Ordinal.Equals(NativeUiActionContract.ReadText(envelope, "correlationId"), correlationId) ||
            envelope["response"] is not JsonObject response)
        {
            throw new InvalidDataException("The action response does not match the authorized request.");
        }

        return response;
    }

    internal static void TraceFileDialogRefusal(string status)
    {
        if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") != "1") return;
        try { Console.Error.WriteLine($"native-ui-file-dialog: {status}"); }
        catch (IOException) { }
    }

    private static void TraceProviderRefusal(JsonObject request, JsonObject reply, string phase)
    {
        if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") != "1") return;
        var action = NativeUiActionContract.ReadText(request, "action");
        var stage = NativeUiActionContract.ReadText(reply, "stage");
        if (action == "file_dialog" && NativeUiActionContract.ReadStatus(reply) is "refused" or "blocked" or "failed")
        {
            var reason = stage is "prepare-read" or "commit-read" or
                "file-dialog-prepare-owner" or "file-dialog-prepare-controls" or "file-dialog-prepare-empty-fields" or
                "file-dialog-competition-disabled" or "file-dialog-competition-owner-unreadable" or
                "file-dialog-competition-class-unreadable" or "file-dialog-competition-owned-modal" or
                "file-dialog-competition-child" or "file-dialog-competition-depth" or "file-dialog-competition-enumeration" or
                "file-dialog-controls-shape" or "file-dialog-controls-owner" or "file-dialog-controls-combo" or
                "file-dialog-controls-edit" or "file-dialog-controls-button" or "file-dialog-controls-submit-id" or
                "file-dialog-controls-submit-label" or "file-dialog-commit-owner" or
                "file-dialog-commit-controls" or "file-dialog-other-window" or "file-dialog-native-filename-edit" or
                "file-dialog-read" or "file-dialog-no-owned-modal" or "file-dialog-no-filename-combo" or
                "file-dialog-process" or "file-dialog-control-type" or "file-dialog-combo-id" or "file-dialog-tree-limit" or
                "file-dialog-no-writable-filename" or "file-dialog-no-requested-button" or "file-dialog-selected-window"
                ? stage : "unstaged";
            TraceFileDialogRefusal($"helper-{phase} {reason}");
        }
        if (action != "select_items" || NativeUiActionContract.ReadCode(reply) != NativeUiActionContract.RefusedSelectionUnreadable)
            return;
        if (stage is "resolve" or "prepare-read" or "commit-read" or "row-read" or "aggregate-read" or
            "row-container-pattern" or "row-container-provider-pid-unreadable" or
            "row-container-provider-other-process" or "row-container-provider-other-element" or
            "row-container-provider-absent" or "row-container-ancestor-unresolved" or
            "row-container-ancestor-outside-root" or "row-container-ancestor-missing-selection" or
            "row-container-ancestor-nested-selection")
            Console.Error.WriteLine($"native-ui-selection: {stage}");
    }

    private static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };

    private static JsonObject Unknown() => new() { ["status"] = "unknown" };
}
