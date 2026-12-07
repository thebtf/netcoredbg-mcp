using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

/// <summary>
/// The launch phases the released server reports to a client that asked for progress, in the order
/// it reaches them (src/netcoredbg_mcp/session/manager.py, _launch_locked). A restart instead reports
/// its own start and completion messages.
/// </summary>
internal enum LegacyLaunchStage
{
    BuildStarting,
    BuildCompleted,
    DebuggerStarting,
    AdapterInitializing,
    BreakpointsSetting,
    ProgramLaunching,
    SessionStarted,
}

internal enum LegacyLaunchMode
{
    Start,
    Restart,
}

/// <summary>Where a launch reports, and which launch this token belongs to.</summary>
internal readonly record struct LegacyLaunchTarget(McpServer Server, ProgressToken Token, LegacyLaunchMode Mode);

internal readonly record struct LegacyLaunchUpdate(float Progress, string Message);

internal static class LegacyLaunchProgress
{
    private static readonly TimeSpan NotificationTimeout = TimeSpan.FromSeconds(2);

    internal static string RestartStartingMessage(bool rebuild) =>
        rebuild ? "Rebuilding and restarting..." : "Restarting without rebuild...";

    /// <summary>
    /// The update for a reached phase, or false when this launch does not report it. A restart's
    /// session launch runs without a progress callback in the released server, so it reports only
    /// its own two updates: the one sent before the stop, and the final one.
    /// </summary>
    internal static bool TryDescribe(LegacyLaunchMode mode, LegacyLaunchStage stage, out LegacyLaunchUpdate update)
    {
        update = stage switch
        {
            LegacyLaunchStage.BuildStarting => new LegacyLaunchUpdate(0, "Building project..."),
            LegacyLaunchStage.BuildCompleted => new LegacyLaunchUpdate(50, "Build complete, starting debugger..."),
            LegacyLaunchStage.DebuggerStarting => new LegacyLaunchUpdate(0, "Starting debugger..."),
            LegacyLaunchStage.AdapterInitializing => new LegacyLaunchUpdate(60, "Initializing debug adapter..."),
            LegacyLaunchStage.BreakpointsSetting => new LegacyLaunchUpdate(70, "Setting breakpoints..."),
            LegacyLaunchStage.ProgramLaunching => new LegacyLaunchUpdate(80, "Launching program..."),
            LegacyLaunchStage.SessionStarted => mode == LegacyLaunchMode.Restart
                ? new LegacyLaunchUpdate(100, "Debug session restarted")
                : new LegacyLaunchUpdate(100, "Debug session started"),
            _ => throw new ArgumentOutOfRangeException(nameof(stage)),
        };
        return mode == LegacyLaunchMode.Start || stage == LegacyLaunchStage.SessionStarted;
    }

    /// <summary>
    /// Reports one reached phase to the client that supplied the token. The released server bounds
    /// each notification write at two seconds and drops a late one; the launch result never depends
    /// on delivery, so only that transport bound is absorbed. A cancelled request still propagates.
    /// </summary>
    internal static async Task ReportAsync(LegacyLaunchTarget target, LegacyLaunchStage stage,
        CancellationToken cancellationToken)
    {
        if (!TryDescribe(target.Mode, stage, out var update))
        {
            return;
        }

        await ReportAsync(target, update, cancellationToken).ConfigureAwait(false);
    }

    internal static Task ReportAsync(LegacyLaunchTarget target, LegacyLaunchUpdate update, CancellationToken cancellationToken) =>
        ReportAsync(target.Server, target.Token, update, cancellationToken);

    internal static async Task ReportAsync(McpServer server, ProgressToken token, LegacyLaunchUpdate update,
        CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        using var bound = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        bound.CancelAfter(NotificationTimeout);
        try
        {
            await server.SendNotificationAsync(NotificationMethods.ProgressNotification,
                new ProgressNotificationParams
                {
                    ProgressToken = token,
                    Progress = new ProgressNotificationValue
                    {
                        Progress = update.Progress,
                        Total = 100,
                        Message = update.Message,
                    },
                }, cancellationToken: bound.Token).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
        {
            // The write exceeded the two-second transport bound; the request proceeds without it.
        }
        catch (Exception) when (!cancellationToken.IsCancellationRequested)
        {
            // A progress update is advisory: losing it does not change the operation outcome.
        }
    }
}
