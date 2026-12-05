using System.Runtime.ExceptionServices;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class OutboundMcpFrameGate
{
    private readonly SemaphoreSlim _writer = new(1, 1);

    internal McpMessageHandler Wrap(McpMessageHandler next) => async (context, cancellationToken) =>
    {
        await _writer.WaitAsync(cancellationToken).ConfigureAwait(false);
        var handedOff = false;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            // The SDK writes the JSON, newline, and flush separately; cancellation stops admission,
            // never those writes once a frame is admitted.
            var send = next(context, CancellationToken.None);
            if (!send.IsCompleted && context.JsonRpcMessage is JsonRpcNotification { Method: NotificationMethods.ProgressNotification })
            {
                handedOff = true;
                var failure = await FinishAndReleaseAsync(send).WaitAsync(cancellationToken).ConfigureAwait(false);
                failure?.Throw();
            }
            else
            {
                await send.ConfigureAwait(false);
            }
        }
        finally
        {
            if (!handedOff) _writer.Release();
        }
    };

    private async Task<ExceptionDispatchInfo?> FinishAndReleaseAsync(Task send)
    {
        try
        {
            await send.ConfigureAwait(false);
            return null;
        }
        catch (Exception failure)
        {
            // An advisory caller can stop waiting. The detached write still owns the frame and
            // its exception is observed even if no caller remains.
            return ExceptionDispatchInfo.Capture(failure);
        }
        finally
        {
            _writer.Release();
        }
    }
}
