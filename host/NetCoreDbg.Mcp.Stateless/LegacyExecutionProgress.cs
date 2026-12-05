using System.Diagnostics;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class LegacyExecutionProgress(McpServer server, ProgressToken token)
{
    private static readonly TimeSpan HeartbeatInterval = TimeSpan.FromSeconds(5);
    private readonly TaskCompletionSource _acknowledged = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly TaskCompletionSource _finishedWaiting = new(TaskCreationOptions.RunContinuationsAsynchronously);

    internal void Acknowledge() => _acknowledged.TrySetResult();
    internal void FinishWaiting() => _finishedWaiting.TrySetResult();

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
            var stop = Task.WhenAny(_finishedWaiting.Task, completion);
            using var timerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            while (!stop.IsCompleted && !cancellationToken.IsCancellationRequested)
            {
                var tick = Task.Delay(HeartbeatInterval, timerCancellation.Token);
                if (await Task.WhenAny(stop, tick).ConfigureAwait(false) != tick || stop.IsCompleted || tick.IsCanceled)
                {
                    timerCancellation.Cancel();
                    break;
                }
                var elapsed = Stopwatch.GetElapsedTime(started).TotalSeconds;
                await ReportAsync(30, FormattableString.Invariant($"Still waiting... ({elapsed:0}s)"), cancellationToken)
                    .ConfigureAwait(false);
            }
        }

        var result = await completion.ConfigureAwait(false);
        if (!_acknowledged.Task.IsCompletedSuccessfully || result.IsError == true || result.StructuredContent is not { } content)
            return result;
        var kind = content.GetProperty("kind").GetString();
        var terminal = kind switch
        {
            "continue_stopped" => "Program stopped: " + (content.GetProperty("reason").GetString() ?? "unknown"),
            "step_over_success" or "step_into_success" or "step_out_success" => "Program stopped: step",
            "continue_terminal" or "step_into_terminal" or "step_out_terminal" =>
                $"Program terminated (exit code: {(content.TryGetProperty("exitCode", out var exit) ? exit.GetRawText() : "None")})",
            "continue_timed_out" or "step_into_timed_out" or "step_out_timed_out" =>
                "Timed out waiting (30s) — program still running",
            _ => null,
        };
        if (terminal is not null)
            await ReportAsync(100, terminal, cancellationToken).ConfigureAwait(false);
        return result;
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
