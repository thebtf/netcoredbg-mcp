using System.Runtime.ExceptionServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class OutboundMcpFrameGate
{
    private const string TerminalProgressKey = "NetCoreDbg.Mcp.TerminalExecutionProgress";
    private readonly SemaphoreSlim _writer = new(1, 1);

    private sealed record TerminalProgress(ProgressNotificationParams Progress, bool ReleasedProtocol);

    internal static void StageTerminalProgress(MessageContext request, ProgressNotificationParams progress, bool releasedProtocol) =>
        request.Items[TerminalProgressKey] = new TerminalProgress(progress, releasedProtocol);

    private static TerminalProgress? GetTerminalProgress(MessageContext context) =>
        context.JsonRpcMessage.Context?.Items?.TryGetValue(TerminalProgressKey, out var value) == true
            ? (TerminalProgress?)value : null;

    internal static McpMessageHandler WrapRequest(McpMessageHandler next, CancellationToken shutdownToken) => async (context, cancellationToken) =>
    {
        try
        {
            await next(context, cancellationToken).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested && !shutdownToken.IsCancellationRequested &&
            GetTerminalProgress(context) is { ReleasedProtocol: true })
        {
            // The SDK checks the request token before running outgoing filters and suppresses raw cancellation.
            throw new McpProtocolException("Request cancelled", (McpErrorCode)0);
        }
    };

    internal McpMessageHandler Wrap(McpMessageHandler next) => async (context, cancellationToken) =>
    {
        await _writer.WaitAsync(cancellationToken).ConfigureAwait(false);
        var handedOff = false;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            // The SDK writes the JSON, newline, and flush separately; cancellation stops admission,
            // never those writes once a frame is admitted.
            if (context.JsonRpcMessage is JsonRpcResponse response && GetTerminalProgress(context) is { } terminal)
            {
                // The SDK carries the request context onto its serialized reply. Commit both frames here,
                // after that reply exists, and consume the marker before any write can start.
                response.Context!.Items!.Remove(TerminalProgressKey);
                if (response.Result is JsonObject result && result["isError"]?.GetValue<bool>() != true)
                {
                    var notification = new JsonRpcNotification
                    {
                        Method = NotificationMethods.ProgressNotification,
                        Params = JsonSerializer.SerializeToNode(terminal.Progress, McpJsonUtilities.DefaultOptions),
                        Context = response.Context,
                    };
                    await next(new MessageContext(context.Server, notification) { Services = context.Services }, CancellationToken.None)
                        .ConfigureAwait(false);
                }
                await next(context, CancellationToken.None).ConfigureAwait(false);
                return;
            }
            var send = next(context, CancellationToken.None);
            if (!send.IsCompleted && context.JsonRpcMessage is JsonRpcNotification
                { Method: NotificationMethods.ProgressNotification or LegacyBuildLog.LoggingMessageNotification })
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
