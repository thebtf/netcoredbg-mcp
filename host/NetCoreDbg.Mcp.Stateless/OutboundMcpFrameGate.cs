using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class OutboundMcpFrameGate
{
    private readonly SemaphoreSlim _writer = new(1, 1);

    internal McpMessageHandler Wrap(McpMessageHandler next) => async (context, cancellationToken) =>
    {
        await _writer.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            // The SDK writes the JSON, newline, and flush separately. After admission a
            // per-request cancellation must not leave a prefix for the next message to append to.
            await next(context, CancellationToken.None).ConfigureAwait(false);
        }
        finally
        {
            _writer.Release();
        }
    };
}
