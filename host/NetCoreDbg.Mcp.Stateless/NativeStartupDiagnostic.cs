using System.ComponentModel;
using System.Text.Json;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless;

// The legacy route reports a failed startup to stderr, so this diagnostic is built only
// from static host codes and exception types. No message, wire payload, environment
// value, path, user content or stack text can reach the destination through it.
internal static class NativeStartupDiagnostic
{
    internal static readonly object PhaseKey = new();
    internal static readonly object CategoryKey = new();

    internal const string PhaseProcessStartup = "process-startup";
    internal const string PhaseInitializeRequest = "initialize-request";
    internal const string PhaseInitializedEvent = "initialized-event";
    internal const string PhaseSetHotReload = "set-hot-reload";
    internal const string PhaseSetBreakpoints = "set-breakpoints";
    internal const string PhaseSetFunctionBreakpoints = "set-function-breakpoints";
    internal const string PhaseLaunchRequest = "launch-request";
    internal const string PhaseConfigurationDone = "configuration-done";
    internal const string PhaseLaunchResponse = "launch-response";
    internal const string PhaseStarted = "started";
    internal const string PhaseUnrecorded = "unrecorded";

    internal const string CategoryHostPreparation = "host-preparation";
    internal const string CategoryProcessStartup = "process-startup";
    internal const string CategoryRefused = "dap-refused";
    internal const string CategoryProtocolShape = "dap-protocol-shape";
    internal const string CategoryChannel = "channel-processing";
    internal const string CategoryTimedOut = "timeout-or-cancellation";
    internal const string CategoryHostState = "host-state";
    internal const string CategoryUnclassified = "unclassified";

    private const int MaximumInnerDepth = 8;

    // The refusal site and the category reader must agree on one construction, so a
    // refusal can never regress into the generic invalid-shape category unnoticed.
    internal static InvalidDataException Refusal(string command) =>
        new($"DAP request '{command}' failed or returned an invalid success flag.")
        {
            Data = { [CategoryKey] = CategoryRefused },
        };

    internal static string Describe(Exception failure) =>
        $"Debugger startup failed (phase: {Phase(failure)}; category: {Category(failure)}; error: {StartupRoot(failure).GetType().Name}).";

    internal static string Phase(Exception failure) =>
        StartupRoot(failure).Data[PhaseKey] as string ?? PhaseUnrecorded;

    internal static string Category(Exception failure)
    {
        var cause = StartupRoot(failure);
        // A failure that already knows its category is not re-derived from its type.
        if (cause.Data[CategoryKey] is string recorded) return recorded;
        var phase = Phase(failure);
        // No handshake step was recorded, so the failure belongs to host preparation
        // (provisioning, staging, environment) and cannot be attributed to DAP.
        if (phase == PhaseUnrecorded) return CategoryHostPreparation;
        return phase == PhaseProcessStartup
            ? CategoryBeforeProtocol(cause)
            : CategoryDuringHandshake(cause);
    }

    private static Exception StartupRoot(Exception failure)
    {
        if (failure is DapStartupCleanupException startupCleanup)
            return StartupRoot(startupCleanup.StartupFailure);
        if (failure is AggregateException aggregate && aggregate.InnerExceptions.Count > 0)
        {
            // A cleanup wrapper carries the startup failure beside the cleanup failure;
            // the phase marker identifies which one actually failed the startup.
            foreach (var inner in aggregate.InnerExceptions)
                if (inner.Data.Contains(PhaseKey)) return StartupRoot(inner);
            return StartupRoot(aggregate.InnerExceptions[0]);
        }
        return failure;
    }

    private static string CategoryBeforeProtocol(Exception cause) =>
        FromDeepest(cause, ClassifyProcessStartup);

    private static string CategoryDuringHandshake(Exception cause) =>
        FromDeepest(cause, ClassifyHandshake);

    // The innermost cause carries the mechanism; a wrapper such as the reader-failure
    // IOException only says that something downstream broke. Walk to the deepest cause
    // and classify outwards so a malformed frame is not reported as a dead channel.
    private static string FromDeepest(Exception cause, Func<Exception, string?> classify)
    {
        var chain = new List<Exception>(MaximumInnerDepth);
        for (var current = cause; current is not null && chain.Count < MaximumInnerDepth; current = current.InnerException)
            chain.Add(current);

        for (var index = chain.Count - 1; index >= 0; index--)
        {
            if (classify(chain[index]) is { } category) return category;
        }
        return CategoryUnclassified;
    }

    private static string? ClassifyProcessStartup(Exception cause) => cause switch
    {
        TimeoutException or OperationCanceledException => CategoryTimedOut,
        Win32Exception or IOException or ObjectDisposedException => CategoryProcessStartup,
        InvalidOperationException or PlatformNotSupportedException => CategoryProcessStartup,
        _ => null,
    };

    private static string? ClassifyHandshake(Exception cause) => cause switch
    {
        DapLaunchRefusedException => CategoryRefused,
        DapBreakpointsException breakpoints => breakpoints.IsRefused ? CategoryRefused : CategoryProtocolShape,
        DapBreakpointOptionsUnsupportedException => CategoryRefused,
        InvalidDataException or JsonException => CategoryProtocolShape,
        TimeoutException or OperationCanceledException => CategoryTimedOut,
        IOException or ObjectDisposedException => CategoryChannel,
        InvalidOperationException or Win32Exception or PlatformNotSupportedException => CategoryHostState,
        _ => null,
    };
}
