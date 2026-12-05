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
    private const int MaximumGridActionFrameBytes = 64 * 1024;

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
        if (Interlocked.Exchange(ref _started, 1) != 0 ||
            !NativeUiActionContract.IsPrepare(request) ||
            !IsRequestWithinBounds(request))
        {
            return Refused(NativeUiActionContract.RefusedInvalidArguments);
        }

        var dispatchStarted = false;
        var grid = NativeUiActionContract.ReadText(request, "action") is "grid_ensure_visible" or "grid_select_row" or "grid_select_range";
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(_timeout);
        try
        {
            ArgumentException.ThrowIfNullOrWhiteSpace(authorizationNonce);
            var correlationId = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            await _pipe.ConnectAsync(deadline.Token).ConfigureAwait(false);
            await WriteRequestAsync(authorizationNonce, correlationId, request, deadline.Token).ConfigureAwait(false);
            var prepared = await ReadActionResponseAsync(authorizationNonce, correlationId, deadline.Token)
                .ConfigureAwait(false);
            TraceProviderRefusal(request, prepared);
            var status = NativeUiActionContract.ReadStatus(prepared);
            if (status is "refused" or "blocked" || (status == "failed" && NativeUiActionContract.ReadMessage(prepared) is { Length: > 0 }))
                return prepared;
            var elementRuntimeId = NativeUiActionContract.ReadPreparedRuntimeId(prepared["elementRuntimeId"]);
            if (status != "ready" || elementRuntimeId.Length == 0)
                throw new InvalidDataException("The action helper did not prepare the requested element.");

            // Preparation cannot dispatch. Authorize the commit only after the potentially
            // slow UIA reads, and name the prepared element so the commit cannot be replayed
            // against a different one.
            deadline.Token.ThrowIfCancellationRequested();
            if (!authorizeDispatch())
                return Refused(NativeUiActionContract.RefusedTargetChanged);
            deadline.Token.ThrowIfCancellationRequested();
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
                deadline.Token).ConfigureAwait(false);

            var response = await ReadActionResponseAsync(authorizationNonce, correlationId, deadline.Token,
                    grid ? MaximumGridActionFrameBytes : MaximumActionFrameBytes).ConfigureAwait(false);
            TraceProviderRefusal(request, response);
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

    private async Task<JsonObject> ReadActionResponseAsync(string nonce, string correlationId,
        CancellationToken cancellationToken, int maximumBytes = MaximumActionFrameBytes)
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

    private static void TraceProviderRefusal(JsonObject request, JsonObject reply)
    {
        if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") != "1") return;
        var action = NativeUiActionContract.ReadText(request, "action");
        var stage = NativeUiActionContract.ReadText(reply, "stage");
        if (action == "file_dialog" && stage is ("file-dialog-prepare-owner" or "file-dialog-prepare-controls" or
            "file-dialog-commit-owner" or "file-dialog-other-window" or "file-dialog-commit-controls" or
            "file-dialog-no-owned-modal" or "file-dialog-no-filename-combo" or "file-dialog-no-writable-filename" or
            "file-dialog-no-requested-button"))
            Console.Error.WriteLine($"native-ui-file-dialog: {stage}");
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
