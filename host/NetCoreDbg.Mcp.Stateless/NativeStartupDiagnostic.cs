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
    private static readonly object HResultKey = new();
    private static readonly object ConfigurationWindowKey = new();
    private static readonly object LinuxLaunchKey = new();

    internal enum LinuxLaunchStage
    {
        NotEligible, UnsupportedArchitecture, MissingHelperDigest, UnsupportedLaunchPath, CheckProcScope,
        PinGuardian, PinAdapter, CheckStockAdapter, SelectRecipe, OpenRendezvous, CheckHelper,
        ArmRendezvous, AwaitPeer, CheckPeerCredentials, ReceivePidfd, ValidatePidfd,
        PinTarget, CheckHelperPeer, SendManifest, AwaitManifestReceipt, CommitExec, AwaitExecReceipt,
        ExecRejected, ExecChannelClosed, ConfirmProcessEvent,
    }

    internal sealed class LinuxLaunchTrace
    {
        private LinuxLaunchStage _stage;
        private string? _outcome;
        private bool _declined;

        internal void Advance(LinuxLaunchStage stage) => _stage = stage;
        internal void Decline() => _declined = true;
        internal void InterruptedByCleanup() => _outcome = "startup-cleanup-cancelled";
        internal void Fault(Exception error) => _outcome = error switch
        {
            OperationCanceledException => "cancelled",
            InvalidDataException => "invalid-data",
            System.Net.Sockets.SocketException => "socket",
            IOException => "io",
            UnauthorizedAccessException => "access",
            TypeLoadException or PlatformNotSupportedException => "platform",
            _ => "host-error",
        };

        internal void Record(Exception failure)
        {
            string? outcome = _declined ? (_outcome is null ? "declined" : $"declined: {_outcome}") : _outcome;
            failure.Data[LinuxLaunchKey] = outcome is null ? _stage.ToString() : $"{_stage} ({outcome})";
        }
    }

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

    internal const string CategoryHostSide = "host-side";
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
    internal static InvalidDataException Refusal(string command, uint? code)
    {
        var failure = new InvalidDataException($"DAP request '{command}' failed or returned an invalid success flag.");
        failure.Data[CategoryKey] = CategoryRefused;
        var phase = command switch
        {
            "initialize" => PhaseInitializeRequest,
            "configurationDone" => PhaseConfigurationDone,
            "setHotReload" => PhaseSetHotReload,
            _ => null,
        };
        if (phase is not null) failure.Data[PhaseKey] = phase;
        if (code.HasValue) failure.Data[HResultKey] = code.Value;
        return failure;
    }

    internal static DapLaunchRefusedException LaunchRefusal(uint? code)
    {
        var failure = new DapLaunchRefusedException();
        failure.Data[PhaseKey] = PhaseLaunchResponse;
        if (code.HasValue) failure.Data[HResultKey] = code.Value;
        return failure;
    }

    internal static uint? StockRefusalCode(string command, JsonElement message)
    {
        if (command is not ("initialize" or "configurationDone" or "setHotReload" or "launch") ||
            !message.TryGetProperty("message", out var text) || text.ValueKind != JsonValueKind.String) return null;
        var value = text.GetString().AsSpan();
        var prefix = $"Failed command '{command}' : 0x";
        return value.Length == prefix.Length + 8 && value.StartsWith(prefix, StringComparison.Ordinal) &&
            uint.TryParse(value[prefix.Length..], System.Globalization.NumberStyles.AllowHexSpecifier,
                System.Globalization.CultureInfo.InvariantCulture, out var code) ? code : null;
    }

    private sealed record ConfigurationWindow(TimeSpan RoundTrip, bool? ProcessEventSeen, bool? LaunchBefore, bool? LaunchAfter);

    internal static void RecordConfigurationWindow(Exception failure, TimeSpan roundTrip, bool? processEventSeen,
        bool? launchBefore, bool? launchAfter) =>
        failure.Data[ConfigurationWindowKey] = new ConfigurationWindow(roundTrip, processEventSeen, launchBefore, launchAfter);

    private static string LaunchReply(bool? accepted) => accepted switch
    {
        true => "accepted",
        false => "refused",
        null => "not decoded",
    };

    internal static string Describe(Exception failure)
    {
        var root = StartupRoot(failure);
        var code = root.Data[HResultKey] is uint value ? $"; HRESULT: 0x{value:X8}" : "";
        var window = root.Data[ConfigurationWindowKey] is ConfigurationWindow sample
            ? FormattableString.Invariant($"; configuration round trip: {sample.RoundTrip.TotalMilliseconds:F3} ms; DAP process event observed: {sample.ProcessEventSeen switch { true => "yes", false => "no", _ => "not recorded" }}; launch reply before configuration send / at refusal: {LaunchReply(sample.LaunchBefore)} / {LaunchReply(sample.LaunchAfter)}")
            : "";
        var linuxLaunch = root.Data[LinuxLaunchKey] is string trace ? $"; Linux launch: {trace}" : "";
        return $"Debugger startup failed (phase: {Phase(failure)}; category: {Category(failure)}; error: {root.GetType().Name}{code}{window}{linuxLaunch}).";
    }

    // The legacy route reported an adapter refusal as "Launch failed: …" or
    // "Configuration failed: …" followed by the adapter's own message. Only the exact
    // stock refusal template is safe to repeat; every other adapter text is replaced by
    // bounded wording that names the refused request, so no wire message is echoed.
    // A response whose success flag was not a boolean records no refusal category and
    // therefore never reaches this wording, and a startup cleanup wrapper keeps its own
    // report because its cleanup outcome is not settled. When the surrounding cleanup did
    // not confirm, the wording says so instead of claiming a settled outcome.
    internal static string? LegacyRefusal(Exception failure, bool cleanupConfirmed)
    {
        var refused = failure is DapLaunchRefusedException
            || (failure is InvalidDataException && Category(failure) == CategoryRefused);
        if (!refused) return null;
        string prefix;
        string command;
        switch (Phase(failure))
        {
            case PhaseLaunchResponse: prefix = "Launch failed:"; command = "launch"; break;
            case PhaseConfigurationDone: prefix = "Configuration failed:"; command = "configurationDone"; break;
            default: return null;
        }
        var detail = StartupRoot(failure).Data[HResultKey] is uint code
            ? $"Failed command '{command}' : 0x{code:x8}"
            : $"the debugger refused the {command} request during startup.";
        return cleanupConfirmed ? $"{prefix} {detail}" : $"{prefix} {detail} Cleanup of the failed session is unconfirmed.";
    }

    internal static string Phase(Exception failure) => Locate(failure).Phase ?? PhaseUnrecorded;

    internal static string Category(Exception failure)
    {
        var origin = Locate(failure);
        var cause = origin.Cause;
        // A failure that already knows its category is not re-derived from its type.
        if (cause.Data[CategoryKey] is string recorded) return recorded;
        var phase = origin.Phase ?? PhaseUnrecorded;
        // No handshake step was recorded, so the failure belongs to host-side work
        // (provisioning, staging, registration) and cannot be attributed to DAP.
        if (phase == PhaseUnrecorded) return CategoryHostSide;
        return phase == PhaseProcessStartup
            ? CategoryBeforeProtocol(cause)
            : CategoryDuringHandshake(cause);
    }

    // A cleanup wrapper is marked with the phase of the attempt that failed, while the
    // errors it aggregates are written by lower layers and carry no mark. The most precise
    // child mark therefore wins; an unmarked child inherits the wrapper's own phase rather
    // than collapsing to "unrecorded" and being reported as host-side work that never ran.
    private static StartupOrigin Locate(Exception failure)
    {
        if (failure is DapStartupCleanupException startupCleanup)
            return Locate(startupCleanup.StartupFailure).Inherit(failure);
        if (failure is AggregateException aggregate && aggregate.InnerExceptions.Count > 0)
        {
            // A cleanup wrapper carries the startup failure beside the cleanup failures;
            // a phase marker identifies which child actually failed the startup.
            foreach (var inner in aggregate.InnerExceptions)
                if (inner.Data.Contains(PhaseKey)) return Locate(inner).Inherit(failure);
            return Locate(aggregate.InnerExceptions[0]).Inherit(failure);
        }
        return new StartupOrigin(failure, failure.Data[PhaseKey] as string);
    }

    private readonly record struct StartupOrigin(Exception Cause, string? Phase)
    {
        internal StartupOrigin Inherit(Exception wrapper) =>
            Phase is null && wrapper.Data[PhaseKey] is string recorded
                ? this with { Phase = recorded }
                : this;
    }

    private static Exception StartupRoot(Exception failure) => Locate(failure).Cause;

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
