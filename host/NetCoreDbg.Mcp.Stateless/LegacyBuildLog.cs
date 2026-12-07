using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;

namespace NetCoreDbg.Mcp.Stateless;

/// <summary>
/// Streams a pre-build's output to the client that asked for the launch, the way
/// src/netcoredbg_mcp/tools/debug.py:214-243 does: stdout as an info message, stderr as a warning,
/// the first 500 lines, then one truncation notice, and nothing at all once a write fails or times out.
/// </summary>
internal sealed class LegacyBuildLog
{
    internal const int MaximumLines = 500;
    internal const string LoggingMessageNotification = "notifications/message";
    private static readonly TimeSpan NotificationTimeout = TimeSpan.FromSeconds(2);

    private readonly McpServer? _server;
    private readonly bool _honorLegacyLogLevel;
    private readonly Func<string, string, CancellationToken, Task>? _send;
    private readonly object _gate = new();
    private int _lines;
    private bool _stopped;

    internal LegacyBuildLog(McpServer server, bool honorLegacyLogLevel)
    {
        _server = server;
        _honorLegacyLogLevel = honorLegacyLogLevel;
    }

    /// <summary>Injects the notification write so the line rules need no live session.</summary>
    internal LegacyBuildLog(Func<string, string, CancellationToken, Task> send) => _send = send;

    /// <summary>
    /// Reports one observed build line. A failed, late or cancelled write silences the rest: the
    /// launch's own cancellation is observed by the build command wait, so reporting must never be
    /// what tears the stream reader down while its output still has to drain.
    /// </summary>
    internal async Task ObserveAsync(string line, bool stderr, CancellationToken cancellationToken)
    {
        string level;
        string message;
        lock (_gate)
        {
            if (_stopped) return;
            var ordinal = ++_lines;
            if (ordinal <= MaximumLines)
            {
                level = stderr ? "warning" : "info";
                message = line;
            }
            else if (ordinal == MaximumLines + 1)
            {
                // The released server reports its truncation notice as an info message too.
                level = "info";
                message = $"... ({ordinal}+ build lines, showing first {MaximumLines})";
            }
            else
            {
                return;
            }
        }

        if (await TrySendAsync(level, message, cancellationToken).ConfigureAwait(false)) return;
        lock (_gate) _stopped = true;
    }

    private async Task<bool> TrySendAsync(string level, string message, CancellationToken cancellationToken)
    {
        if (cancellationToken.IsCancellationRequested) return false;
        var server = _server;
#pragma warning disable MCP9005 // Only initialize-era requests use logging/setLevel.
        if (_honorLegacyLogLevel && server?.LoggingLevel is { } minimum
            && minimum > (level == "warning" ? LoggingLevel.Warning : LoggingLevel.Info))
            return true;
#pragma warning restore MCP9005

        using var bound = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        bound.CancelAfter(NotificationTimeout);
        try
        {
            var write = server is not null
                ? server.SendNotificationAsync(LoggingMessageNotification,
                    new JsonObject { ["level"] = level, ["data"] = message }, cancellationToken: bound.Token)
                : _send!(level, message, bound.Token);
            await write.ConfigureAwait(false);
            return true;
        }
        catch (Exception)
        {
            // The released server drops a failed or late write and suppresses the rest. The build
            // outcome never depends on delivery, so every failure here is the same silence.
            return false;
        }
    }
}
