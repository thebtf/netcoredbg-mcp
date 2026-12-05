using System.Diagnostics;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class LegacyExecutionProgress(McpServer server, ProgressToken token) : IDisposable
{
    private static readonly TimeSpan HeartbeatInterval = TimeSpan.FromSeconds(5);
    private readonly TaskCompletionSource _acknowledged = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly CancellationTokenSource _finishedWaiting = new();

    internal void Acknowledge() => _acknowledged.TrySetResult();
    internal void FinishWaiting() => _finishedWaiting.Cancel();
    public void Dispose() => _finishedWaiting.Dispose();

    internal Task StartAsync(string tool, CancellationToken cancellationToken) =>
        ReportAsync(0, tool + "...", cancellationToken);

    internal async Task<CallToolResult> TrackAsync(ValueTask<CallToolResult> execution, CancellationToken cancellationToken)
    {
        var completion = execution.AsTask();
        await Task.WhenAny(_acknowledged.Task, completion).ConfigureAwait(false);
        if (_acknowledged.Task.IsCompletedSuccessfully)
        {
            var started = Stopwatch.GetTimestamp();
            await ReportAsync(30, "Waiting for stop event...", cancellationToken).ConfigureAwait(false);
            using var timerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, _finishedWaiting.Token);
            while (!completion.IsCompleted && !timerCancellation.IsCancellationRequested)
            {
                var tick = Task.Delay(HeartbeatInterval, timerCancellation.Token);
                if (await Task.WhenAny(completion, tick).ConfigureAwait(false) != tick || completion.IsCompleted || tick.IsCanceled)
                {
                    timerCancellation.Cancel();
                    break;
                }
                var elapsed = Stopwatch.GetElapsedTime(started).TotalSeconds;
                await ReportAsync(30, FormattableString.Invariant($"Still waiting... ({elapsed:0}s)"), timerCancellation.Token)
                    .ConfigureAwait(false);
            }
        }

        return await completion.ConfigureAwait(false);
    }

    internal void StageResult(MessageContext request, string state, string? reason, bool timedOut, int? exitCode,
        bool releasedProtocol)
    {
        if (!_acknowledged.Task.IsCompletedSuccessfully) return;
        var message = timedOut ? "Timed out waiting (30s) — program still running"
            : state == "terminated" ? $"Program terminated (exit code: {exitCode?.ToString() ?? "None"})"
            : "Program stopped: " + (reason ?? "unknown");
        OutboundMcpFrameGate.StageTerminalProgress(request, new ProgressNotificationParams
        {
            ProgressToken = token,
            Progress = new ProgressNotificationValue { Progress = 100, Total = 100, Message = message },
        }, releasedProtocol);
    }

    private async Task ReportAsync(float progress, string message, CancellationToken cancellationToken)
    {
        try
        {
            await LegacyLaunchProgress.ReportAsync(server, token, new LegacyLaunchUpdate(progress, message), cancellationToken)
                .ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { }
        catch (IOException) { }
    }
}
