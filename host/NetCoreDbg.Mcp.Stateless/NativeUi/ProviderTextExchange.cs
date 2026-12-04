using System.IO;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class ProviderTextExchange
{
    // Caller owns both streams and the helper lifetime. Admission serializes the final byte
    // with session retirement; no payload, reply or process-exit wait runs under that gate.
    internal static async Task<JsonObject> RunAsync(ProviderTextReservations.Entry entry, Stream input, Stream output,
        JsonObject selector, string text, Func<Action, CancellationToken, Task<bool>> admit, CancellationToken token)
    {
        if (ProviderTextWire.Refusal(selector, text) is { } refused) return ProviderTextWire.Blocked(refused);
        try
        {
            if (!await ProviderTextWire.ReadyAsync(output, token).ConfigureAwait(false))
                return ProviderTextWire.Blocked("provider_helper_unavailable");
            var id = Guid.NewGuid().ToString("N");
            var payload = ProviderTextWire.Encode(id, entry.Target.ProcessId, entry.Target.CreationFileTime, selector, text);
            await input.WriteAsync(payload, token).ConfigureAwait(false);
            await input.FlushAsync(token).ConfigureAwait(false);
            if (!await admit(() => { input.WriteByte((byte)'\n'); input.Dispose(); }, token).ConfigureAwait(false))
                return entry.Interrupted(token.IsCancellationRequested ? "provider_operation_cancelled" : "provider_session_changed");
            return await ProviderTextWire.ResponseAsync(output, id, token).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested)
        {
            return entry.Interrupted("provider_operation_cancelled");
        }
        catch (Exception error) when (error is IOException or ObjectDisposedException or UnauthorizedAccessException)
        {
            return entry.Interrupted("provider_helper_unavailable");
        }
    }
}
