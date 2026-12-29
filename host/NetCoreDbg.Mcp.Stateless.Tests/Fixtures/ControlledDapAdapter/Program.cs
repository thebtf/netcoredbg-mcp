using System.Buffers.Binary;
using System.Diagnostics;
using System.Globalization;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Encodings.Web;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Unicode;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

if (args is ["--controlled-dap-history-child"]) return;

if (args.Length > 0 && args[0] == "--controlled-build-observe")
{
    Console.OutputEncoding = Encoding.UTF8;
    Console.Write(JsonSerializer.Serialize(new { workingDirectory = Environment.CurrentDirectory, arguments = args[1..] }));
    Console.Error.Write("controlled stderr: λ");
    Environment.ExitCode = 37;
    return;
}

if (args.Length is 2 or 3 && args[0] == "--controlled-build-tree")
{
    var executable = Environment.ProcessPath ?? throw new InvalidOperationException("Fixture executable is unavailable.");
    var start = new ProcessStartInfo(executable) { UseShellExecute = false, CreateNoWindow = true };
    if (args.Length == 3 && args[2] == "--redirect-child-output")
    {
        start.RedirectStandardOutput = true;
        start.RedirectStandardError = true;
    }
    start.ArgumentList.Add("--controlled-dap-descendant");
    using var descendant = Process.Start(start) ?? throw new InvalidOperationException("Could not start controlled descendant.");
    using var root = Process.GetCurrentProcess();
    var observation = JsonSerializer.Serialize(new
    {
        rootId = root.Id,
        rootStart = root.StartTime.ToUniversalTime().Ticks,
        descendantId = descendant.Id,
        descendantStart = descendant.StartTime.ToUniversalTime().Ticks,
    });
    await File.WriteAllTextAsync(args[1] + ".tmp", observation);
    File.Move(args[1] + ".tmp", args[1]);
    await Task.Delay(Timeout.InfiniteTimeSpan);
    return;
}

if (args.Length == 1 && string.Equals(args[0], "--controlled-dap-descendant", StringComparison.Ordinal))
{
    if (Environment.GetEnvironmentVariable("CONTROLLED_DAP_INSPECT_ENV") == "1")
    {
        var transcript = Environment.GetEnvironmentVariable("CONTROLLED_DAP_TRANSCRIPT")
            ?? throw new InvalidOperationException("The controlled transcript path is required.");
        var observation = JsonSerializer.Serialize(new
        {
            removed = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_REMOVE"),
            unchanged = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_INHERITED"),
            overridden = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_VALUE"),
            added = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_NEW"),
            aliasesEqual = string.Equals(Environment.GetEnvironmentVariable("WINDIR"), Environment.GetEnvironmentVariable("SYSTEMROOT"), StringComparison.Ordinal),
        });
        var destination = transcript + ".environment-" + Environment.ProcessId;
        await File.WriteAllTextAsync(destination + ".tmp", observation);
        File.Move(destination + ".tmp", destination);
    }
    await Task.Delay(Timeout.InfiniteTimeSpan);
    return;
}

if (args.Length == 1 && string.Equals(args[0], "--controlled-dap-windowed-descendant", StringComparison.Ordinal))
{
    ControlledEvidenceWindow.Run();
    return;
}
if (args.Length > 0 && string.Equals(args[0], "--native-ui-invoke-pipe", StringComparison.Ordinal) &&
    Environment.GetEnvironmentVariable("CONTROLLED_UI_INVOKE_FAILURE_MODE") == "disconnect-after-commit")
{
    await ControlledUiInvokeFailure.RunAsync(args);
    return;
}

var options = AdapterOptions.Parse(args, Environment.GetEnvironmentVariable("CONTROLLED_DAP_OPTIONS"));
var transcriptPath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_TRANSCRIPT")
    ?? throw new InvalidOperationException("CONTROLLED_DAP_TRANSCRIPT is required.");
var adapter = new ControlledDapAdapter(options, transcriptPath, args);
await adapter.RunAsync(CancellationToken.None);

internal static class ControlledUiInvokeFailure
{
    private const int MaximumFrameBytes = 8_192;

    internal static async Task RunAsync(string[] arguments)
    {
        if (arguments.Length != 4 || string.IsNullOrWhiteSpace(arguments[1]) || string.IsNullOrWhiteSpace(arguments[2]) ||
            !int.TryParse(arguments[3], NumberStyles.None, CultureInfo.InvariantCulture, out var processId) || processId <= 0)
        {
            throw new InvalidDataException("The controlled invoke helper requires a pipe, nonce and bound process ID.");
        }
        var transcript = Environment.GetEnvironmentVariable("CONTROLLED_UI_INVOKE_TRANSCRIPT")
            ?? throw new InvalidOperationException("CONTROLLED_UI_INVOKE_TRANSCRIPT is required.");
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        await File.AppendAllTextAsync(transcript, "helper-start\n", deadline.Token);
        await using var pipe = new NamedPipeServerStream(
            arguments[1], PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await pipe.WaitForConnectionAsync(deadline.Token);

        var prepare = await ReadFrameAsync(pipe, deadline.Token);
        var correlationId = prepare["correlationId"]?.GetValue<string>();
        if (prepare.Count != 3 || prepare["nonce"]?.GetValue<string>() != arguments[2] || string.IsNullOrWhiteSpace(correlationId) ||
            prepare["request"] is not JsonObject request || request["operation"]?.GetValue<string>() != "prepare" ||
            request["processId"]?.GetValue<int>() != processId)
        {
            throw new InvalidDataException("The controlled invoke prepare frame is not bound to its launch.");
        }
        await File.AppendAllTextAsync(transcript, "prepare\n", deadline.Token);
        var ready = new JsonObject
        {
            ["nonce"] = arguments[2],
            ["correlationId"] = correlationId,
            ["response"] = new JsonObject { ["status"] = "ready" },
        };
        var payload = Encoding.UTF8.GetBytes(ready.ToJsonString());
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, payload.Length);
        await pipe.WriteAsync(header, deadline.Token);
        await pipe.WriteAsync(payload, deadline.Token);
        await pipe.FlushAsync(deadline.Token);

        var commit = await ReadFrameAsync(pipe, deadline.Token);
        if (commit.Count != 3 || commit["nonce"]?.GetValue<string>() != arguments[2] ||
            commit["correlationId"]?.GetValue<string>() != correlationId ||
            commit["request"] is not JsonObject invocation || invocation.Count != 1 ||
            invocation["operation"]?.GetValue<string>() != "invoke")
        {
            throw new InvalidDataException("The controlled invoke commit frame does not match its preparation.");
        }
        await File.AppendAllTextAsync(transcript, "invoke\n", deadline.Token);
        // Drop the post-dispatch reply without invoking anything or claiming success.
    }

    private static async Task<JsonObject> ReadFrameAsync(Stream stream, CancellationToken cancellationToken)
    {
        var header = new byte[sizeof(int)];
        await stream.ReadExactlyAsync(header, cancellationToken);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length is < 1 or > MaximumFrameBytes)
        {
            throw new InvalidDataException("The controlled invoke frame exceeds its bound.");
        }
        var payload = new byte[length];
        await stream.ReadExactlyAsync(payload, cancellationToken);
        return JsonNode.Parse(payload) as JsonObject
            ?? throw new InvalidDataException("The controlled invoke frame must be an object.");
    }
}

internal sealed record AdapterOptions(
    bool SupportsConfigurationDone,
    bool SupportsTerminate,
    bool IgnoreGracefulShutdown,
    bool SpawnDescendant,
    bool InitializedBeforeCorrectInitializeResponse,
    bool SuppressInitializedAfterInitializeResponse,
    bool SuppressLifecycleEvents,
    string StopReason,
    int ExitCode,
    bool BlockGracefulShutdown,
    bool HoldExitAfterDisconnectResponse,
    bool MalformedCapabilitiesEvent,
    bool SendMalformedDapFrameAfterStartup,
    bool DelayLaunchResponseForStartupTimeout,
    bool OmitInitializeResponseBody,
    bool EnableConfigurationDoneAfterInitialization,
    bool HoldConfigurationDoneCapabilityDeltaUntilRelease,
    bool EnableTerminateAfterInitialization,
    bool ExitAfterLaunchResponse,
    bool SpawnWindowedDescendant,
    bool PublishSecondWindowedDescendantAfterRelease,
    string ThreadsResponseMode,
    bool SupportsDelayedStackTraceLoading,
    bool OmitDelayedStackTraceLoading,
    string LifecycleMode,
    bool SuppressContinuedAfterStopped,
    string StackTraceResponseMode,
    string NextResponseMode,
    string SetBreakpointsResponseMode,
    string ScopesResponseMode,
    string VariablesResponseMode,
    string PauseResponseMode,
    int? PauseEventThreadId,
    bool? PauseAllThreadsStopped,
    bool? SupportsExceptionInfoRequest,
    string ExceptionInfoResponseMode,
    string ExceptionInfoCapabilityDelta,
    string ExceptionBreakpointFilters,
    string ExceptionFiltersCapabilityDelta,
    string SetExceptionBreakpointsResponseMode,
    bool? SupportsSetVariable,
    string SetVariableCapabilityDelta,
    int? ProcessEventId,
    bool? SupportsLoadedSourcesRequest,
    bool? SupportsStepTargets,
    string StepTargetsMode,
    string StepTargetsDelta)
{
    public static AdapterOptions Parse(string[] args, string? environmentOptions)
    {
        var supportsConfigurationDone = false;
        var supportsTerminate = false;
        var ignoreGracefulShutdown = false;
        var spawnDescendant = false;
        var initializedBeforeCorrectInitializeResponse = false;
        var suppressInitializedAfterInitializeResponse = false;
        var suppressLifecycleEvents = false;
        var stopReason = "entry";
        var exitCode = 23;
        var blockGracefulShutdown = false;
        var holdExitAfterDisconnectResponse = false;
        var malformedCapabilitiesEvent = false;
        var sendMalformedDapFrameAfterStartup = false;
        var delayLaunchResponseForStartupTimeout = false;
        var omitInitializeResponseBody = false;
        var enableConfigurationDoneAfterInitialization = false;
        var holdConfigurationDoneCapabilityDeltaUntilRelease = false;
        var enableTerminateAfterInitialization = false;
        var exitAfterLaunchResponse = false;
        var spawnWindowedDescendant = false;
        var publishSecondWindowedDescendantAfterRelease = false;
        var threadsResponseMode = "success";
        var supportsDelayedStackTraceLoading = false;
        var omitDelayedStackTraceLoading = false;
        var lifecycleMode = "default";
        var suppressContinuedAfterStopped = false;
        var stackTraceResponseMode = "success";
        var nextResponseMode = "success";
        var setBreakpointsResponseMode = "success";
        var scopesResponseMode = "success";
        var variablesResponseMode = "success";
        var pauseResponseMode = "ack-only";
        int? pauseEventThreadId = 1;
        bool? pauseAllThreadsStopped = true;
        bool? supportsExceptionInfoRequest = null;
        var exceptionInfoResponseMode = "success";
        var exceptionInfoCapabilityDelta = "none";
        var exceptionBreakpointFilters = "omit";
        var exceptionFiltersCapabilityDelta = "none";
        var setExceptionBreakpointsResponseMode = "absent-body";
        bool? supportsSetVariable = null;
        var setVariableCapabilityDelta = "none";
        int? processEventId = null;
        bool? supportsLoadedSourcesRequest = null;
        bool? supportsStepTargets = null;
        var stepTargetsMode = "success";
        var stepTargetsDelta = "none";

        foreach (var argument in args.Concat(SplitOptions(environmentOptions)))
        {
            switch (argument)
            {
                case "--interpreter=vscode":
                    break;
                case "--supports-configuration-done":
                    supportsConfigurationDone = true;
                    break;
                case "--supports-terminate":
                    supportsTerminate = true;
                    break;
                case "--ignore-graceful-shutdown":
                    ignoreGracefulShutdown = true;
                    break;
                case "--spawn-descendant":
                    spawnDescendant = true;
                    break;
                case "--spawn-windowed-descendant":
                    spawnDescendant = true;
                    spawnWindowedDescendant = true;
                    break;
                case "--publish-second-windowed-descendant-after-release":
                    publishSecondWindowedDescendantAfterRelease = true;
                    break;
                case "--initialized-before-correct-initialize-response":
                    initializedBeforeCorrectInitializeResponse = true;
                    break;
                case "--suppress-initialized-after-initialize-response":
                    suppressInitializedAfterInitializeResponse = true;
                    break;
                case "--suppress-lifecycle-events":
                    suppressLifecycleEvents = true;
                    break;
                case "--block-graceful-shutdown":
                    blockGracefulShutdown = true;
                    break;
                case "--hold-exit-after-disconnect-response":
                    holdExitAfterDisconnectResponse = true;
                    break;
                case "--malformed-capabilities-event":
                    malformedCapabilitiesEvent = true;
                    break;
                case "--send-malformed-dap-frame-after-startup":
                    sendMalformedDapFrameAfterStartup = true;
                    break;
                case "--delay-launch-response-for-startup-timeout":
                    delayLaunchResponseForStartupTimeout = true;
                    break;
                case "--omit-initialize-response-body":
                    omitInitializeResponseBody = true;
                    break;
                case "--enable-configuration-done-after-initialization":
                    enableConfigurationDoneAfterInitialization = true;
                    break;
                case "--hold-configuration-done-capabilities-delta-until-release":
                    holdConfigurationDoneCapabilityDeltaUntilRelease = true;
                    break;
                case "--enable-terminate-after-initialization":
                    enableTerminateAfterInitialization = true;
                    break;
                case "--exit-after-launch-response":
                    exitAfterLaunchResponse = true;
                    break;
                case var _ when argument.StartsWith("--stop-reason=", StringComparison.Ordinal):
                    stopReason = argument["--stop-reason=".Length..];
                    break;
                case var _ when argument.StartsWith("--exit-code=", StringComparison.Ordinal)
                    && int.TryParse(argument["--exit-code=".Length..], NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out var parsedExitCode):
                    exitCode = parsedExitCode;
                    break;
                case var _ when argument.StartsWith("--threads-response=", StringComparison.Ordinal):
                    threadsResponseMode = argument["--threads-response=".Length..];
                    break;
                case "--supports-delayed-stack-trace-loading":
                    supportsDelayedStackTraceLoading = true;
                    break;
                case "--omit-delayed-stack-trace-loading":
                    omitDelayedStackTraceLoading = true;
                    break;
                case var _ when argument.StartsWith("--lifecycle-mode=", StringComparison.Ordinal):
                    lifecycleMode = argument["--lifecycle-mode=".Length..];
                    break;
                case "--suppress-continued-after-stopped":
                    suppressContinuedAfterStopped = true;
                    break;
                case var _ when argument.StartsWith("--stack-trace-response=", StringComparison.Ordinal):
                    stackTraceResponseMode = argument["--stack-trace-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--next-response=", StringComparison.Ordinal):
                    nextResponseMode = argument["--next-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--set-breakpoints-response=", StringComparison.Ordinal):
                    setBreakpointsResponseMode = argument["--set-breakpoints-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--scopes-response=", StringComparison.Ordinal):
                    scopesResponseMode = argument["--scopes-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--variables-response=", StringComparison.Ordinal):
                    variablesResponseMode = argument["--variables-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--supports-set-variable=", StringComparison.Ordinal):
                    var setVariableSupport = argument["--supports-set-variable=".Length..];
                    supportsSetVariable = setVariableSupport == "omit" ? null : bool.Parse(setVariableSupport);
                    break;
                case var _ when argument.StartsWith("--set-variable-capability-delta=", StringComparison.Ordinal):
                    setVariableCapabilityDelta = argument["--set-variable-capability-delta=".Length..];
                    break;
                case var _ when argument.StartsWith("--process-event-id=", StringComparison.Ordinal):
                    processEventId = int.Parse(argument["--process-event-id=".Length..], CultureInfo.InvariantCulture);
                    break;
                case var _ when argument.StartsWith("--pause-response=", StringComparison.Ordinal):
                    pauseResponseMode = argument["--pause-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--pause-event-thread-id=", StringComparison.Ordinal):
                    var eventThread = argument["--pause-event-thread-id=".Length..];
                    pauseEventThreadId = eventThread == "omit" ? null : int.Parse(eventThread, CultureInfo.InvariantCulture);
                    break;
                case var _ when argument.StartsWith("--pause-all-threads-stopped=", StringComparison.Ordinal):
                    var allStopped = argument["--pause-all-threads-stopped=".Length..];
                    pauseAllThreadsStopped = allStopped == "omit" ? null : bool.Parse(allStopped);
                    break;
                case var _ when argument.StartsWith("--supports-exception-info=", StringComparison.Ordinal):
                    var exceptionSupport = argument["--supports-exception-info=".Length..];
                    supportsExceptionInfoRequest = exceptionSupport == "omit" ? null : bool.Parse(exceptionSupport);
                    break;
                case var _ when argument.StartsWith("--supports-loaded-sources=", StringComparison.Ordinal):
                    var loadedSourcesSupport = argument["--supports-loaded-sources=".Length..];
                    supportsLoadedSourcesRequest = loadedSourcesSupport == "omit" ? null : bool.Parse(loadedSourcesSupport);
                    break;
                case var _ when argument.StartsWith("--supports-step-targets=", StringComparison.Ordinal):
                    var stepTargetsSupport = argument["--supports-step-targets=".Length..];
                    supportsStepTargets = stepTargetsSupport == "omit" ? null : bool.Parse(stepTargetsSupport);
                    break;
                case var _ when argument.StartsWith("--step-targets-mode=", StringComparison.Ordinal):
                    stepTargetsMode = argument["--step-targets-mode=".Length..];
                    break;
                case var _ when argument.StartsWith("--step-targets-delta=", StringComparison.Ordinal):
                    stepTargetsDelta = argument["--step-targets-delta=".Length..];
                    break;
                case var _ when argument.StartsWith("--exception-info-response=", StringComparison.Ordinal):
                    exceptionInfoResponseMode = argument["--exception-info-response=".Length..];
                    break;
                case var _ when argument.StartsWith("--exception-info-capability-delta=", StringComparison.Ordinal):
                    exceptionInfoCapabilityDelta = argument["--exception-info-capability-delta=".Length..];
                    break;
                case var _ when argument.StartsWith("--exception-breakpoint-filters=", StringComparison.Ordinal):
                    exceptionBreakpointFilters = argument["--exception-breakpoint-filters=".Length..];
                    break;
                case var _ when argument.StartsWith("--exception-filters-capability-delta=", StringComparison.Ordinal):
                    exceptionFiltersCapabilityDelta = argument["--exception-filters-capability-delta=".Length..];
                    break;
                case var _ when argument.StartsWith("--set-exception-breakpoints-response=", StringComparison.Ordinal):
                    setExceptionBreakpointsResponseMode = argument["--set-exception-breakpoints-response=".Length..];
                    break;
                default:
                    throw new ArgumentException($"Unknown fixture option '{argument}'.", nameof(args));
            }
        }

        return new AdapterOptions(
            supportsConfigurationDone,
            supportsTerminate,
            ignoreGracefulShutdown,
            spawnDescendant,
            initializedBeforeCorrectInitializeResponse,
            suppressInitializedAfterInitializeResponse,
            suppressLifecycleEvents,
            stopReason,
            exitCode,
            blockGracefulShutdown,
            holdExitAfterDisconnectResponse,
            malformedCapabilitiesEvent,
            sendMalformedDapFrameAfterStartup,
            delayLaunchResponseForStartupTimeout,
            omitInitializeResponseBody,
            enableConfigurationDoneAfterInitialization,
            holdConfigurationDoneCapabilityDeltaUntilRelease,
            enableTerminateAfterInitialization,
            exitAfterLaunchResponse,
            spawnWindowedDescendant,
            publishSecondWindowedDescendantAfterRelease,
            threadsResponseMode,
            supportsDelayedStackTraceLoading,
            omitDelayedStackTraceLoading,
            lifecycleMode,
            suppressContinuedAfterStopped,
            stackTraceResponseMode,
            nextResponseMode,
            setBreakpointsResponseMode,
            scopesResponseMode,
            variablesResponseMode,
            pauseResponseMode,
            pauseEventThreadId,
            pauseAllThreadsStopped,
            supportsExceptionInfoRequest,
            exceptionInfoResponseMode,
            exceptionInfoCapabilityDelta,
            exceptionBreakpointFilters,
            exceptionFiltersCapabilityDelta,
            setExceptionBreakpointsResponseMode,
            supportsSetVariable,
            setVariableCapabilityDelta,
            processEventId,
            supportsLoadedSourcesRequest, supportsStepTargets, stepTargetsMode, stepTargetsDelta);
    }

    private static IEnumerable<string> SplitOptions(string? options) =>
        string.IsNullOrWhiteSpace(options)
            ? []
            : options.Split(';', StringSplitOptions.RemoveEmptyEntries).Select(static option =>
            {
                var argument = option.TrimStart();
                return argument.StartsWith("--stop-reason=", StringComparison.Ordinal) ? argument : argument.TrimEnd();
            });
}

internal static class ControlledEvidenceWindow
{
    private const uint WsOverlappedWindow = 0x00CF0000;
    private const uint WsVisible = 0x10000000;
    private const int SwShow = 5;

    public static void Run()
    {
        if (!OperatingSystem.IsWindows())
        {
            throw new PlatformNotSupportedException("Windowed controlled descendants require Windows.");
        }

        var window = CreateWindowEx(
            0,
            "STATIC",
            "Native Scene Controlled Evidence",
            WsOverlappedWindow | WsVisible,
            32,
            32,
            800,
            600,
            IntPtr.Zero,
            IntPtr.Zero,
            IntPtr.Zero,
            IntPtr.Zero);
        if (window == IntPtr.Zero)
        {
            throw new InvalidOperationException($"Could not create controlled evidence window: {Marshal.GetLastWin32Error()}.");
        }

        ShowWindow(window, SwShow);
        if (!UpdateWindow(window))
        {
            throw new InvalidOperationException($"Could not render controlled evidence window: {Marshal.GetLastWin32Error()}.");
        }

        while (GetMessage(out var message, IntPtr.Zero, 0, 0) > 0)
        {
            TranslateMessage(ref message);
            DispatchMessage(ref message);
        }
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateWindowEx(
        uint exStyle,
        string className,
        string windowName,
        uint style,
        int x,
        int y,
        int width,
        int height,
        IntPtr parent,
        IntPtr menu,
        IntPtr instance,
        IntPtr parameter);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr window, int command);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern bool UpdateWindow(IntPtr window);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern int GetMessage(out Message message, IntPtr window, uint minimumFilter, uint maximumFilter);

    [DllImport("user32.dll")]
    private static extern bool TranslateMessage(ref Message message);

    [DllImport("user32.dll")]
    private static extern IntPtr DispatchMessage(ref Message message);

    [StructLayout(LayoutKind.Sequential)]
    private struct Message
    {
        public IntPtr Window;
        public uint Value;
        public UIntPtr WParam;
        public IntPtr LParam;
        public uint Time;
        public Point Point;
        public uint Private;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Point
    {
        public int X;
        public int Y;
    }
}

internal sealed class ControlledDapAdapter
{
    private static readonly Encoding HeaderEncoding = Encoding.ASCII;
    private static readonly Encoding BodyEncoding = new UTF8Encoding(encoderShouldEmitUTF8Identifier: false);
    private static readonly JsonSerializerOptions MessageSerializerOptions = new() { Encoder = JavaScriptEncoder.Create(UnicodeRanges.All) };
    private static readonly byte[] MalformedDapFrame = HeaderEncoding.GetBytes("Content-Length: 1\r\n\r\n{");

    private readonly AdapterOptions _options;
    private readonly JsonElement _outputScript;
    private readonly SyntheticValueBuffer? _syntheticBuffer;
    private int _outputBatchIndex;
    private int _stepLocationReference = 42;
    private bool StepLocationReferences => _outputScript.ValueKind == JsonValueKind.Object
        && _outputScript.TryGetProperty("stepLocationReferences", out var enabled) && enabled.ValueKind == JsonValueKind.True;
    private readonly string _transcriptPath;
    private readonly Mutex _transcriptWriteMutex;
    private readonly string[] _processArguments;
    private readonly Stream _input = Console.OpenStandardInput();
    private readonly Stream _output = Console.OpenStandardOutput();
    private readonly SemaphoreSlim _writeGate = new(1, 1);
    private DapFrame? _pendingLaunch;
    private readonly Dictionary<string, string> _launchEnvironment = new(StringComparer.Ordinal);
    private readonly Queue<DapFrame> _deferredRequests = new();
    private readonly string? _gracefulReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_GRACEFUL_RELEASE");
    private readonly string? _configurationRefusalReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_CONFIGURATION_REFUSAL_RELEASE");
    private readonly string? _configurationDoneCapabilityDeltaReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_CONFIGURATION_DONE_CAPABILITY_DELTA_RELEASE");
    private readonly string? _secondWindowedDescendantReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_SECOND_WINDOWED_DESCENDANT_RELEASE");
    private readonly string? _threadsResponseReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_THREADS_RESPONSE_RELEASE");
    private readonly string? _stackTraceResponseReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_STACK_TRACE_RESPONSE_RELEASE");
    private readonly string? _nextResponseReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_NEXT_RESPONSE_RELEASE");
    private readonly string? _suspendedDescendantProcessEventReleasePath = Environment.GetEnvironmentVariable("CONTROLLED_DAP_SUSPENDED_DESCENDANT_PROCESS_EVENT_RELEASE");
    private SuspendedControlledProcess? _suspendedDescendant;
    private readonly bool _holdLaunchResponse = string.Equals(
        Environment.GetEnvironmentVariable("CONTROLLED_DAP_HOLD_LAUNCH_RESPONSE"), "1", StringComparison.Ordinal);
    private Process? _descendant;
    private Process? _secondDescendant;
    private Task? _lifecycleEvents;
    private readonly CancellationTokenSource _lifecycleEventsCancellation = new();
    private Task? _heldStackTraceResponse;
    private int? _heldStackTraceResponseSequence;
    private Task? _heldThreadsResponse;
    private Task? _heldNextResponse;
    private Task? _heldInspectionResponse;
    private Task? _heldBreakpointsResponse;
    private readonly List<Task> _heldPauseControls = [];
    private int _independentThreadsRequests;
    private bool _recordPauseWire;
    private bool _launchCompleted;
    private bool _launchAcknowledgedBeforeConfiguration;
    private int _runtimeBreakpointRequests;
    private int _exceptionFilterRequests;
    private bool _inspectionResponseHeld;
    private bool _inspectionStepped;
    private int _continueRequests;
    private int _legacyBreakpointFrameRequests;
    private static readonly TimeSpan InitializeGateWindow = TimeSpan.FromMilliseconds(75);
    private static readonly TimeSpan GracefulReleaseTimeout = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan ConfigurationDoneCapabilityDeltaReleaseTimeout = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan SecondWindowedDescendantReleaseTimeout = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan DescendantCleanupTimeout = TimeSpan.FromSeconds(1);
    private static readonly TimeSpan LifecycleEventsCompletionTimeout = TimeSpan.FromSeconds(1);
    private Task<DapFrame?>? _nextRequest;
    private int _outgoingSequence = 1;
    private bool _initializedEventSent;
    private int _nextBreakpointId = 1;
    private readonly Dictionary<(string File, int Line), int> _stableBreakpointIds = [];
    private readonly List<(int Id, int Line)> _initiallyUnverifiedBreakpoints = [];

    public ControlledDapAdapter(AdapterOptions options, string transcriptPath, string[] processArguments)
    {
        _options = options;
        _transcriptPath = transcriptPath;
        _recordPauseWire = options.PauseResponseMode != "ack-only"
            || options.NextResponseMode is "continue-ack-only" or "continue-hold-ack"
            || options.ThreadsResponseMode is "empty" or "first-zero" or "first-seven" or "first-unsorted"
                or "discovery-current-before-reply" or "hold-independent" or "hold-independent-distinct" or "hold-with-current-event"
                or "hold-independent-late-response-event" or "wrong-request-sequence" or "eof";
        _processArguments = processArguments;
        _transcriptWriteMutex = new Mutex(
            initiallyOwned: false,
            $"Local\\NetCoreDbgMcpControlledDap-{Convert.ToHexString(SHA256.HashData(Encoding.UTF8.GetBytes(transcriptPath)))}");
        var outputScript = Environment.GetEnvironmentVariable("CONTROLLED_DAP_OUTPUT_SCRIPT");
        if (!string.IsNullOrWhiteSpace(outputScript))
        {
            using var document = JsonDocument.Parse(outputScript);
            _outputScript = document.RootElement.Clone();
            if (_outputScript.ValueKind == JsonValueKind.Object
                && _outputScript.TryGetProperty("syntheticValueBuffer", out var buffer) && buffer.ValueKind == JsonValueKind.True)
                _syntheticBuffer = new SyntheticValueBuffer();
        }
    }

    public async Task RunAsync(CancellationToken cancellationToken)
    {
        using (var self = Process.GetCurrentProcess())
        {
            await RecordAsync(new
            {
                kind = "startup",
                arguments = JsonSerializer.Serialize(_processArguments),
                processId = Environment.ProcessId,
                processStartTimeUtcTicks = self.StartTime.ToUniversalTime().Ticks,
                linuxStartTicks = OperatingSystem.IsLinux() ? (long?)ControlledLinuxBirth.Read(self.Id) : null,
                simpleControlledTree = _options.SpawnDescendant && !_options.SpawnWindowedDescendant
                    && !_options.PublishSecondWindowedDescendantAfterRelease,
            }, cancellationToken);
        }

        if (Environment.GetEnvironmentVariable("CONTROLLED_DAP_OBSERVE_SHIM") == "1")
        {
            var executable = Environment.ProcessPath ?? throw new InvalidOperationException("Fixture executable is unavailable.");
            var shim = Path.Combine(Path.GetDirectoryName(executable)!, "dbgshim.dll");
            string? shimBytes = null;
            if (File.Exists(shim))
            {
                await using var input = new FileStream(shim, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
                using var output = new MemoryStream();
                await input.CopyToAsync(output, cancellationToken);
                shimBytes = Convert.ToBase64String(output.ToArray());
            }
            var observation = JsonSerializer.Serialize(new { executable, shimBytes });
            await RecordAsync(new { kind = "shim-observation", arguments = observation }, cancellationToken);
        }

        if (Environment.GetEnvironmentVariable("CONTROLLED_DAP_INSPECT_ENV") == "1")
        {
            var observed = JsonSerializer.Serialize(new
            {
                removed = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_REMOVE"),
                unchanged = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_INHERITED"),
                overridden = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_VALUE"),
                added = Environment.GetEnvironmentVariable("NCD_LAUNCH_TEST_NEW"),
            });
            await RecordAsync(new { kind = "environment-observation", arguments = observed }, cancellationToken);
        }

        try
        {
            while (await ReadNextFrameAsync(cancellationToken) is { } request)
            {
                try
                {
                    if (await HandleRequestAsync(request, cancellationToken))
                    {
                        return;
                    }
                }
                finally
                {
                    request.Document.Dispose();
                }
            }
        }
        finally
        {
            using var suspendedDescendantLifetime = _suspendedDescendant;
            _lifecycleEventsCancellation.Cancel();
            foreach (var heldControl in _heldPauseControls)
            {
                try
                {
                    await heldControl.ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // Teardown cancels independent pause, continue and discovery barriers.
                }
            }
            if (_heldThreadsResponse is { } heldThreadsResponse)
            {
                try
                {
                    await heldThreadsResponse.ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // Fixture teardown aborts an unreleased held response after cleanup commands were observed.
                }
            }
            if (_heldStackTraceResponse is { } heldStackTraceResponse)
            {
                try
                {
                    await heldStackTraceResponse.ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // Fixture teardown aborts an unreleased held response after cleanup commands were observed.
                }
            }
            if (_heldNextResponse is { } heldNextResponse)
            {
                try
                {
                    await heldNextResponse.ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // Fixture teardown aborts an unreleased held next response after cleanup commands were observed.
                }
            }
            if (_heldInspectionResponse is { } heldInspectionResponse)
            {
                try
                {
                    await heldInspectionResponse.ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // The existing stack-response release also gates inspection responses.
                }
            }

            if (_heldBreakpointsResponse is { } heldBreakpointsResponse)
            {
                try
                {
                    await heldBreakpointsResponse.ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // Teardown cancels an unreleased runtime breakpoint response.
                }
            }

            if (_lifecycleEvents is { } lifecycleEvents)
            {
                try
                {
                    await lifecycleEvents.WaitAsync(LifecycleEventsCompletionTimeout);
                }
                catch (OperationCanceledException) when (_lifecycleEventsCancellation.IsCancellationRequested)
                {
                    // Fixture teardown canceled the remaining synthetic lifecycle events.
                }
            }

            if (_secondDescendant is { HasExited: false })
            {
                _secondDescendant.Kill(entireProcessTree: true);
                using var secondDescendantCleanup = new CancellationTokenSource(DescendantCleanupTimeout);
                await _secondDescendant.WaitForExitAsync(secondDescendantCleanup.Token);
            }

            if (_suspendedDescendant is null && _descendant is { HasExited: false })
            {
                _descendant.Kill(entireProcessTree: true);
                using var descendantCleanup = new CancellationTokenSource(DescendantCleanupTimeout);
                await _descendant.WaitForExitAsync(descendantCleanup.Token);
            }

            _descendant?.Dispose();
            _secondDescendant?.Dispose();
            _lifecycleEventsCancellation.Dispose();
            _writeGate.Dispose();
            _transcriptWriteMutex.Dispose();
        }
    }

    private async Task<bool> HandleRequestAsync(DapFrame request, CancellationToken cancellationToken)
    {
        var root = request.Document.RootElement;
        var sequence = root.GetProperty("seq").GetInt32();
        var command = root.GetProperty("command").GetString()
            ?? throw new InvalidDataException("DAP request command is required.");
        var arguments = root.TryGetProperty("arguments", out var argumentsElement)
            ? argumentsElement.GetRawText()
            : "null";
        await RecordAsync(new
        {
            kind = "request",
            sequence,
            command,
            arguments,
            rawPayload = request.RawPayload,
            contentLength = request.ContentLength,
            payloadByteCount = request.PayloadByteCount,
        }, cancellationToken);

        if (_syntheticBuffer is { } buffer && command is ("readMemory" or "writeMemory" or "disassemble"))
        {
            var before = buffer.Bytes;
            var result = buffer.Run(command, root.GetProperty("arguments"));
            await RecordAsync(new { kind = "synthetic-buffer", sequence, command, before, after = buffer.Bytes, success = result.Success }, cancellationToken);
            await WriteResponseAsync(sequence, command, result.Body, cancellationToken, success: result.Success);
            return false;
        }

        switch (command)
        {
            case "initialize":
                if (!_options.EnableTerminateAfterInitialization)
                {
                    await WriteEventAsync(
                        "capabilities",
                        _options.MalformedCapabilitiesEvent
                            ? new { capabilities = new { supportsTerminateRequest = "true" } }
                            : new { capabilities = new { supportsTerminateRequest = true } },
                        cancellationToken);
                    await RecordAsync(new { kind = "capabilities-event" }, cancellationToken);
                }
                if (_options.ExceptionFiltersCapabilityDelta is "enable-before-initialize" or "disable-before-initialize")
                {
                    await WriteExceptionFiltersCapabilityAsync(_options.ExceptionFiltersCapabilityDelta == "enable-before-initialize", cancellationToken);
                }

                await WriteResponseAsync(sequence + 10_000, command, body: null, cancellationToken);
                await RecordAsync(new { kind = "unmatched-response", requestSequence = sequence + 10_000 }, cancellationToken);
                if (_options.InitializedBeforeCorrectInitializeResponse)
                {
                    await WriteEventAsync("initialized", body: null, cancellationToken);
                    _initializedEventSent = true;
                    await RecordAsync(new { kind = "early-initialized-event" }, cancellationToken);
                }

                await DeferGateRequestAsync("before-initialize-response", cancellationToken);
                var supportsConfigurationDone = _options.EnableConfigurationDoneAfterInitialization
                    ? false
                    : _options.SupportsConfigurationDone;
                var supportsTerminate = _options.EnableTerminateAfterInitialization
                    ? false
                    : _options.SupportsTerminate;
                var initializeCapabilities = new Dictionary<string, object?>
                {
                    ["supportsConfigurationDoneRequest"] = supportsConfigurationDone,
                    ["supportsTerminateRequest"] = supportsTerminate,
                };
                if (_options.VariablesResponseMode == "paging")
                    initializeCapabilities["supportsVariablePaging"] = true;
                if (_syntheticBuffer is not null)
                {
                    initializeCapabilities["supportsReadMemoryRequest"] = true;
                    initializeCapabilities["supportsWriteMemoryRequest"] = true;
                    initializeCapabilities["supportsDisassembleRequest"] = true;
                }
                if (!_options.OmitDelayedStackTraceLoading)
                {
                    initializeCapabilities["supportsDelayedStackTraceLoading"] = _options.SupportsDelayedStackTraceLoading;
                }
                if (_options.SupportsExceptionInfoRequest is { } exceptionInfoSupport)
                {
                    initializeCapabilities["supportsExceptionInfoRequest"] = exceptionInfoSupport;
                }
                if (_options.SupportsStepTargets is { } stepTargetsSupport)
                    initializeCapabilities["supportsStepInTargetsRequest"] = stepTargetsSupport;
                if (_options.SupportsLoadedSourcesRequest is { } loadedSourcesSupport)
                {
                    initializeCapabilities["supportsLoadedSourcesRequest"] = loadedSourcesSupport;
                }
                if (_options.SupportsSetVariable is { } setVariableSupport)
                {
                    initializeCapabilities["supportsSetVariable"] = setVariableSupport;
                }
                if (_options.ExceptionBreakpointFilters != "omit")
                {
                    initializeCapabilities["exceptionBreakpointFilters"] = ExceptionFilterDescriptors(_options.ExceptionBreakpointFilters == "supported");
                }
                if (_outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("breakpointCapabilities", out var breakpointCapabilities)
                    && breakpointCapabilities.ValueKind == JsonValueKind.Object)
                {
                    foreach (var capability in breakpointCapabilities.EnumerateObject())
                        initializeCapabilities[capability.Name] = capability.Value.Clone();
                }

                await WriteResponseAsync(sequence, command, initializeCapabilities, cancellationToken, omitBody: _options.OmitInitializeResponseBody);
                await RecordAsync(new
                {
                    kind = "initialize-response",
                    requestSequence = sequence,
                    bodyOmitted = _options.OmitInitializeResponseBody,
                    supportsConfigurationDoneRequest = supportsConfigurationDone,
                    supportsTerminateRequest = supportsTerminate,
                }, cancellationToken);
                if (_options.ExceptionFiltersCapabilityDelta is "enable-after-initialize" or "disable-after-initialize")
                {
                    await WriteExceptionFiltersCapabilityAsync(_options.ExceptionFiltersCapabilityDelta == "enable-after-initialize", cancellationToken);
                }
                if (_options.EnableConfigurationDoneAfterInitialization)
                {
                    await WaitForConfigurationDoneCapabilityDeltaReleaseAsync(cancellationToken);
                    await WriteEventAsync("capabilities", new { capabilities = new { supportsConfigurationDoneRequest = true } }, cancellationToken);
                    await RecordAsync(new { kind = "configuration-done-capabilities-delta-event", supportsConfigurationDoneRequest = true }, cancellationToken);
                }

                await ProcessDeferredRequestsAsync(cancellationToken);
                await DeferGateRequestAsync("before-initialized-event", cancellationToken);
                if (_options.EnableTerminateAfterInitialization)
                {
                    await WriteEventAsync("capabilities", new { capabilities = new { supportsTerminateRequest = true } }, cancellationToken);
                    await RecordAsync(new { kind = "capabilities-delta-event" }, cancellationToken);
                }

                if (!_options.SuppressInitializedAfterInitializeResponse)
                {
                    await WriteEventAsync("initialized", body: null, cancellationToken);
                    _initializedEventSent = true;
                    await RecordAsync(new { kind = "initialized-event" }, cancellationToken);
                }

                await ProcessDeferredRequestsAsync(cancellationToken);
                return false;
            case "launch":
                SetLaunchEnvironment(root);
                _pendingLaunch = request.Detach();
                await RecordAsync(new { kind = "launch-gated", sequence }, cancellationToken);
                if (_options.SupportsConfigurationDone && _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("acknowledgeLaunchBeforeConfiguration", out var earlyAcknowledgment)
                    && earlyAcknowledgment.ValueKind == JsonValueKind.True)
                {
                    await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                    _launchAcknowledgedBeforeConfiguration = true;
                    await RecordAsync(new { kind = "launch-ack-before-configuration", sequence }, cancellationToken);
                }
                if (!_options.SupportsConfigurationDone)
                {
                    await CompleteLaunchAsync(cancellationToken);
                }
                return false;
            case "attach":
                _pendingLaunch = request.Detach();
                await RecordAsync(new { kind = "attach-gated", sequence }, cancellationToken);
                if (!_options.SupportsConfigurationDone) await CompleteLaunchAsync(cancellationToken);
                return false;
            case "configurationDone":
                string? refusalMessage = null;
                var refuseConfiguration = _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("configurationDoneRefused", out var configurationRefused) && configurationRefused.GetBoolean();
                if (refuseConfiguration && _configurationRefusalReleasePath is { } configurationRelease)
                {
                    await RecordAsync(new { kind = "configuration-refusal-held", sequence }, cancellationToken);
                    using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                    timeout.CancelAfter(TimeSpan.FromSeconds(10));
                    while (!File.Exists(configurationRelease))
                        await Task.Delay(TimeSpan.FromMilliseconds(25), timeout.Token);
                    if (_outputScript.TryGetProperty("configurationRefusalReleaseCode", out var withCode) && withCode.GetBoolean())
                    {
                        var releaseCode = await File.ReadAllTextAsync(configurationRelease, timeout.Token);
                        if (releaseCode.Length != 8 || releaseCode.Any(ch => ch is not (>= '0' and <= '9' or >= 'a' and <= 'f')))
                            throw new InvalidDataException("The configuration refusal release code must be eight lowercase hex digits.");
                        refusalMessage = $"Failed command 'configurationDone' : 0x{releaseCode}";
                    }
                }
                if (refuseConfiguration && _outputScript.TryGetProperty("processBeforeRefusal", out var processBody))
                    await WriteEventAsync("process", processBody, cancellationToken);
                await WriteResponseAsync(sequence, command, body: null, cancellationToken, success: !refuseConfiguration,
                    message: refusalMessage);
                await RecordAsync(new { kind = "configuration-done", sequence }, cancellationToken);
                if (!refuseConfiguration) await CompleteLaunchAsync(cancellationToken);
                return false;
            case "terminate":
                if (!_options.IgnoreGracefulShutdown)
                {
                    var terminateMode = Environment.GetEnvironmentVariable("CONTROLLED_DAP_TERMINATE_MODE");
                    if (terminateMode is "terminal-before-ack" or "exited-before-ack")
                    {
                        var eventName = terminateMode == "exited-before-ack" ? "exited" : "terminated";
                        await WriteEventAsync(eventName, eventName == "exited" ? new { exitCode = 0 } : null, cancellationToken);
                        await RecordAsync(new { kind = "terminate-terminal-before-ack" }, cancellationToken);
                        _heldPauseControls.Add(CompleteHeldTerminateAcknowledgementAsync(sequence, _lifecycleEventsCancellation.Token));
                        return false;
                    }
                    await WaitForGracefulReleaseAsync(_options.BlockGracefulShutdown, cancellationToken);
                    await WriteResponseAsync(sequence, command, body: null, cancellationToken, success: terminateMode != "refuse");
                    if (terminateMode == "held-terminal")
                    {
                        await RecordAsync(new { kind = "terminate-acknowledged" }, cancellationToken);
                        _heldPauseControls.Add(CompleteHeldTerminateAsync(_lifecycleEventsCancellation.Token));
                    }
                }

                return false;
            case "disconnect":
                if (!_options.IgnoreGracefulShutdown)
                {
                    await WaitForGracefulReleaseAsync(_options.BlockGracefulShutdown, cancellationToken);
                    if (_outputScript.ValueKind == JsonValueKind.Object && _outputScript.TryGetProperty("disconnect", out var disconnectOutput))
                    {
                        if (disconnectOutput.TryGetProperty("waitForRelease", out var holdOutput) && holdOutput.GetBoolean())
                        {
                            await RecordAsync(new { kind = "output-disconnect-gated", sequence }, cancellationToken);
                            if (disconnectOutput.TryGetProperty("releaseGate", out var releaseGate)
                                && releaseGate.GetString() == "stackTrace")
                            {
                                await WaitForStackTraceResponseReleaseAsync(cancellationToken);
                            }
                            else
                            {
                                await WaitForThreadsResponseReleaseAsync(cancellationToken);
                            }
                        }

                        // The disconnect response is a reader-order barrier for these late output events.
                        await WriteOutputEntriesAsync(disconnectOutput.GetProperty("entries"), cancellationToken);
                        await RecordAsync(new { kind = "output-disconnect-written", sequence }, cancellationToken);
                    }
                    await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                    await RecordAsync(new { kind = "disconnect-response", sequence }, cancellationToken);
                    await WaitForGracefulReleaseAsync(_options.HoldExitAfterDisconnectResponse, cancellationToken);
                    return true;
                }

                return false;
            case "threads":
                if (_options.SetVariableCapabilityDelta is "enable-on-threads" or "disable-on-threads")
                {
                    var supported = _options.SetVariableCapabilityDelta == "enable-on-threads";
                    await WriteEventAsync("capabilities", new { capabilities = new { supportsSetVariable = supported } }, cancellationToken);
                    await RecordAsync(new { kind = "set-variable-capabilities-delta-event", supported }, cancellationToken);
                }
                if (_options.ExceptionInfoCapabilityDelta is "enable-on-threads" or "disable-on-threads")
                {
                    var supported = _options.ExceptionInfoCapabilityDelta == "enable-on-threads";
                    await WriteEventAsync("capabilities", new { capabilities = new { supportsExceptionInfoRequest = supported } }, cancellationToken);
                    await RecordAsync(new { kind = "exception-info-capabilities-delta-event", supported }, cancellationToken);
                }
                if (_options.StepTargetsDelta is "enable-on-threads" or "disable-on-threads")
                    await WriteEventAsync("capabilities", new { capabilities = new { supportsStepInTargetsRequest = _options.StepTargetsDelta == "enable-on-threads" } }, cancellationToken);
                if (_options.ExceptionFiltersCapabilityDelta is "enable-on-threads" or "disable-on-threads")
                {
                    await WriteExceptionFiltersCapabilityAsync(_options.ExceptionFiltersCapabilityDelta == "enable-on-threads", cancellationToken);
                }
                else if (_options.ExceptionFiltersCapabilityDelta == "unrelated-on-threads")
                {
                    await WriteEventAsync("capabilities", new { capabilities = new { supportsExceptionInfoRequest = true } }, cancellationToken);
                }
                return await HandleThreadsRequestAsync(sequence, cancellationToken);
            case "stackTrace":
                return await HandleStackTraceRequestAsync(sequence, cancellationToken);
            case "scopes":
            case "variables":
                await HandleInspectionRequestAsync(sequence, command, root, cancellationToken);
                return false;
            case "evaluate":
                await HandleEvaluateRequestAsync(sequence, root, cancellationToken);
                return false;
            case "setVariable":
                await HandleSetVariableRequestAsync(sequence, root, cancellationToken);
                return false;
            case "exceptionInfo":
                await HandleExceptionInfoRequestAsync(sequence, cancellationToken);
                return false;
            case "applyDeltas":
                var refuseDeltas = _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("applyDeltasRefused", out var deltaRefused)
                    && deltaRefused.ValueKind == JsonValueKind.True;
                if (refuseDeltas) await RecordAsync(new { kind = "apply-deltas-refused", sequence }, cancellationToken);
                await WriteResponseAsync(sequence, command, body: null, cancellationToken, success: !refuseDeltas);
                return false;
            case "writeMemory":
                var writeMode = _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("memoryWriteMode", out var writeModeElement)
                    ? writeModeElement.GetString() : null;
                var writeBody = new { bytesWritten = 2, offset = 7 };
                if (writeMode is "stale" or "held")
                {
                    if (writeMode == "stale")
                    {
                        await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                        await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "memory-write-restopped");
                    }
                    await RecordAsync(new { kind = "memory-write-response-gated", sequence }, cancellationToken);
                    _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, command, writeBody, _lifecycleEventsCancellation.Token);
                    return false;
                }
                await WriteResponseAsync(sequence, command, writeBody, cancellationToken, success: writeMode != "refused");
                return false;
            case "readMemory":
            case "disassemble":
            case "locations":
                if (command == "locations" && StepLocationReferences)
                {
                    var reference = root.GetProperty("arguments").GetProperty("locationReference").GetInt32();
                    var current = reference == _stepLocationReference;
                    await RecordAsync(new { kind = "inspection-location", sequence, reference, current }, cancellationToken);
                    object location = current
                        ? new { source = new { path = "C:/src/Program.cs", name = "Program.cs" }, line = 12 + reference - 42, column = 3, endLine = 13 + reference - 42, endColumn = 8 }
                        : new { message = "Variable location is no longer available" };
                    await WriteResponseAsync(sequence, command, location, cancellationToken, success: current);
                    return false;
                }
                var memoryMode = _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("memoryInspectionMode", out var memoryModeElement)
                    ? memoryModeElement.GetString() : null;
                object memoryBody = command switch
                {
                    "readMemory" => new { address = "0x1238", unreadableBytes = 2, data = "AQID" },
                    "disassemble" => new
                    {
                        instructions = new[]
                    {
                        new { address = "0x1234", instructionBytes = "55", instruction = memoryMode == "large" ? new string('x', 270_000) : "push rbp", symbol = "main", presentationHint = "normal" },
                        new { address = "0x1235", instructionBytes = "90", instruction = "nop", symbol = "next", presentationHint = "normal" },
                    }
                    },
                    _ => new { source = new { path = "C:/src/Program.cs", name = "Program.cs" }, line = 12, column = 3, endLine = 13, endColumn = 8 },
                };
                if (memoryMode == "invalid-read") memoryBody = new { address = "0x1234", data = "!!!" };
                else if (memoryMode == "invalid-disassemble") memoryBody = new { instructions = new object[] { false } };
                else if (memoryMode == "invalid-locations") memoryBody = new { source = new { path = "C:/src/Program.cs" }, line = new { bad = true }, column = -1 };
                else if (memoryMode == "wide-location") memoryBody = new { source = new { path = "C:/src/Program.cs" }, line = 1, column = 2_147_483_648L };
                else if (memoryMode == "wide-instruction") memoryBody = new { instructions = new[] { new { address = "0x1234", instruction = "nop", column = 2_147_483_648L } } };
                else if (memoryMode == "wide-unreadable") memoryBody = new { address = "0x1234", unreadableBytes = 2_147_483_648L, data = "" };
                if (memoryMode == "stale")
                {
                    await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                    await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "memory-inspection-restopped");
                    await RecordAsync(new { kind = "memory-inspection-response-gated", sequence }, cancellationToken);
                    _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, command, memoryBody, _lifecycleEventsCancellation.Token);
                    return false;
                }
                await WriteResponseAsync(sequence, command, memoryBody, cancellationToken);
                return false;
            case "stepInTargets":
                var targetsBody = new JsonObject { ["targets"] = new JsonArray(new JsonObject { ["id"] = 42, ["label"] = "Call", ["line"] = 3, ["column"] = 1 }) };
                if (_options.StepTargetsMode == "stale")
                {
                    await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                    await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "step-targets-restopped");
                    await RecordAsync(new { kind = "step-targets-response-gated", sequence }, cancellationToken);
                    _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, command, targetsBody, _lifecycleEventsCancellation.Token);
                    return false;
                }
                if (_options.StepTargetsMode == "malformed") targetsBody["targets"] = new JsonArray(new JsonObject { ["id"] = 1 });
                await WriteResponseAsync(sequence, command, targetsBody, cancellationToken, success: _options.StepTargetsMode != "refused");
                return false;
            case "loadedSources":
                var loadedSources = _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("loadedSources", out var sourceBody)
                    && sourceBody.ValueKind != JsonValueKind.Null
                    ? (object)sourceBody : new { sources = Array.Empty<object>() };
                if (_outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("loadedSourcesGeneratedLength", out var generatedLength)
                    && generatedLength.ValueKind == JsonValueKind.Number)
                {
                    loadedSources = new { sources = new[] { new { name = new string('x', generatedLength.GetInt32()) } } };
                }
                var loadedSourcesRefused = _outputScript.ValueKind == JsonValueKind.Object
                    && _outputScript.TryGetProperty("loadedSourcesRefused", out var refused) && refused.GetBoolean();
                if (_outputScript.ValueKind == JsonValueKind.Object && _outputScript.TryGetProperty("loadedSourcesBefore", out var beforeSources) && beforeSources.ValueKind == JsonValueKind.Array)
                    await WriteOutputEntriesAsync(beforeSources, cancellationToken);
                await WriteResponseAsync(sequence, command, loadedSources, cancellationToken, success: !loadedSourcesRefused);
                if (_outputScript.ValueKind == JsonValueKind.Object && _outputScript.TryGetProperty("loadedSourcesAfter", out var afterSources) && afterSources.ValueKind == JsonValueKind.Array)
                    await WriteOutputEntriesAsync(afterSources, cancellationToken);
                return false;
            case "next":
                return await HandleNextRequestAsync(sequence, root, cancellationToken);
            case "stepIn":
            case "stepOut":
                _recordPauseWire = true;
                return await HandleNextRequestAsync(sequence, root, cancellationToken, command);
            case "continue":
                return await HandleContinueRequestAsync(sequence, root, cancellationToken);
            case "pause":
                _recordPauseWire = true;
                return await HandlePauseRequestAsync(sequence, root, cancellationToken);
            case "setBreakpoints":
                await HandleSetBreakpointsRequestAsync(sequence, root, cancellationToken);
                return false;
            case "setFunctionBreakpoints":
                await HandleSetFunctionBreakpointsRequestAsync(sequence, root, cancellationToken);
                return false;
            case "setExceptionBreakpoints":
                return await HandleSetExceptionBreakpointsRequestAsync(sequence, root, cancellationToken);
            default:
                await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                return false;
        }
    }

    private static object[] ExceptionFilterDescriptors(bool supported) => supported
        ? [new { filter = "all", label = "All exceptions" }, new { filter = "user-unhandled", label = "User-unhandled exceptions" }]
        : [];

    private async Task WriteExceptionFiltersCapabilityAsync(bool supported, CancellationToken cancellationToken)
    {
        await WriteEventAsync("capabilities", new { capabilities = new { exceptionBreakpointFilters = ExceptionFilterDescriptors(supported) } }, cancellationToken);
        await RecordAsync(new { kind = "exception-filters-capabilities-delta-event", supported }, cancellationToken);
    }

    private async Task<bool> HandleSetExceptionBreakpointsRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        const string privatePayload = "private controlled exception filter payload";
        var ordinal = ++_exceptionFilterRequests;
        var mode = _options.SetExceptionBreakpointsResponseMode;
        var requested = root.GetProperty("arguments").GetProperty("filters").EnumerateArray().ToArray();
        var results = new JsonArray(requested.Select((_, index) => (JsonNode)new JsonObject
        {
            ["verified"] = index % 2 == 0,
            ["message"] = privatePayload,
            ["id"] = index + 100,
        }).ToArray());
        object? body = new JsonObject { ["breakpoints"] = results };
        switch (mode)
        {
            case "absent-body":
                await WriteResponseAsync(sequence, "setExceptionBreakpoints", null, cancellationToken, omitBody: true);
                return false;
            case "missing-breakpoints":
                body = new { message = privatePayload };
                break;
            case "verified":
                break;
            case "refused":
                await WriteResponseAsync(sequence, "setExceptionBreakpoints", new { message = privatePayload }, cancellationToken, success: false);
                return false;
            case "null-breakpoints":
                body = new JsonObject { ["breakpoints"] = null };
                break;
            case "non-object-body":
                body = new[] { privatePayload };
                break;
            case "non-array-breakpoints":
                body = new { breakpoints = privatePayload };
                break;
            case "missing-verified":
                results[0]!.AsObject().Remove("verified");
                break;
            case "non-boolean-verified":
                results[0]!["verified"] = "true";
                break;
            case "null-entry":
                results[0] = null;
                break;
            case "too-few-results":
                results.RemoveAt(results.Count - 1);
                break;
            case "too-many-results":
                results.Add(new JsonObject { ["verified"] = true });
                break;
            case "wrong-command":
                await WriteResponseAsync(sequence, "setBreakpoints", body, cancellationToken);
                return false;
            case "reader-failure":
                await WriteMalformedDapFrameAsync(cancellationToken);
                return false;
            case "eof":
                return true;
            case "timeout":
                await RecordAsync(new { kind = "exception-filters-response-timeout", sequence }, cancellationToken);
                return false;
            case "hold-first":
                if (ordinal != 1)
                {
                    break;
                }
                await RecordAsync(new { kind = "exception-filters-response-gated", sequence }, cancellationToken);
                _heldBreakpointsResponse = CompleteHeldBreakpointsResponseAsync(sequence, body, _lifecycleEventsCancellation.Token, "setExceptionBreakpoints");
                return false;
            default:
                throw new InvalidOperationException($"Unknown setExceptionBreakpoints response mode '{mode}'.");
        }
        await WriteResponseAsync(sequence, "setExceptionBreakpoints", body, cancellationToken);
        return false;
    }

    private async Task HandleSetFunctionBreakpointsRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        var requested = root.GetProperty("arguments").GetProperty("breakpoints").EnumerateArray().ToArray();
        var refusal = _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionBreakpointRefusal", out var mode) ? mode.GetString() : null;
        if (!_initializedEventSent || (refusal == "empty" && requested.Length == 0) ||
            (refusal == "nonempty" && requested.Length != 0))
        {
            await WriteResponseAsync(sequence, "setFunctionBreakpoints", new { message = "function breakpoints refused" }, cancellationToken, success: false);
            return;
        }
        if (!_launchCompleted && _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionStartupFailure", out var startupFailure))
        {
            if (startupFailure.GetString() == "timeout")
            {
                await RecordAsync(new { kind = "function-startup-response-withheld", sequence }, cancellationToken);
                return;
            }
            if (startupFailure.GetString() == "malformed")
            {
                await WriteResponseAsync(sequence, "setFunctionBreakpoints", new { breakpoints = "invalid" }, cancellationToken);
                return;
            }
        }

        var runtimeOnly = _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionSyncEventRuntimeOnly", out var runtimeEvent) && runtimeEvent.ValueKind == JsonValueKind.True;
        if ((!runtimeOnly || _launchCompleted) && _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionSyncSourceEvent", out var sourceEvent) && sourceEvent.ValueKind == JsonValueKind.Object)
            await WriteEventAsync("breakpoint", sourceEvent, cancellationToken);
        if (_launchCompleted && _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionSyncRefuseAfterEvent", out var refuseAfterEvent) && refuseAfterEvent.ValueKind == JsonValueKind.True)
        {
            await WriteResponseAsync(sequence, "setFunctionBreakpoints", new { message = "function breakpoints refused" }, cancellationToken, success: false);
            return;
        }


        var reuseSourceId = _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionSyncReuseSourceId", out var reuse) && reuse.ValueKind == JsonValueKind.True;
        var breakpoints = requested.Select((_, index) => new Dictionary<string, object?>
        {
            ["id"] = reuseSourceId && index == 0 ? 1 : _nextBreakpointId++,
            ["verified"] = index % 2 == 0,
        }).ToArray();
        if (_outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionBreakpointZeroLine", out var zeroLine) && zeroLine.ValueKind == JsonValueKind.True)
            foreach (var breakpoint in breakpoints) { breakpoint["line"] = 0; breakpoint["verified"] = false; }
        var body = new { breakpoints };
        if (_launchCompleted && _outputScript.ValueKind == JsonValueKind.Object &&
            _outputScript.TryGetProperty("functionSyncHold", out var hold) && hold.ValueKind == JsonValueKind.True)
        {
            await RecordAsync(new { kind = "function-breakpoints-response-gated", sequence }, cancellationToken);
            _heldBreakpointsResponse = CompleteHeldBreakpointsResponseAsync(sequence, body, _lifecycleEventsCancellation.Token, "setFunctionBreakpoints");
            return;
        }
        await WriteResponseAsync(sequence, "setFunctionBreakpoints", body, cancellationToken);
    }

    private async Task HandleSetBreakpointsRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        const string privatePayload = "private controlled breakpoint payload";
        if (!_initializedEventSent)
        {
            await WriteResponseAsync(sequence, "setBreakpoints", new { message = "setBreakpoints arrived before initialized" }, cancellationToken, success: false);
            return;
        }

        var runtimeOrdinal = _launchCompleted ? ++_runtimeBreakpointRequests : 0;
        var responseMode = _options.SetBreakpointsResponseMode switch
        {
            "hold-first-runtime" => "success",
            "mixed-remove" => "mixed",
            "mixed-missing-id" => "mixed",
            "crossed-lines" => "success",
            "same-effective-line" => "success",
            "stable-id" => "success",
            "refuse-first-runtime" => runtimeOrdinal == 1 ? "refused" : "success",
            "same-effective-line-refuse-first-runtime" => runtimeOrdinal == 1 ? "refused" : "success",
            "missing-verified-first-runtime" => runtimeOrdinal == 1 ? "missing-verified" : "success",
            "too-few-results-first-runtime" => runtimeOrdinal == 1 ? "too-few-results" : "success",
            "reader-failure-first-runtime" => runtimeOrdinal == 1 ? "reader-failure" : "success",
            _ => _options.SetBreakpointsResponseMode,
        };
        var requested = root.GetProperty("arguments").GetProperty("breakpoints").EnumerateArray();
        var breakpoints = requested.Select((entry, index) =>
        {
            var line = entry.GetProperty("line").GetInt32();
            int id;
            if (_options.SetBreakpointsResponseMode == "stable-id")
            {
                var file = root.GetProperty("arguments").GetProperty("source").GetProperty("path").GetString()!;
                var key = (file, line);
                if (!_stableBreakpointIds.TryGetValue(key, out id))
                {
                    id = _nextBreakpointId++;
                    _stableBreakpointIds.Add(key, id);
                }
            }
            else id = _nextBreakpointId++;
            var breakpoint = new Dictionary<string, object?>
            {
                ["id"] = id,
                ["verified"] = true,
                ["line"] = line,
                ["message"] = privatePayload,
            };
            if (responseMode == "mixed")
            {
                breakpoint["verified"] = index != 0;
                if (index == 0)
                {
                    breakpoint.Remove("line");
                    _initiallyUnverifiedBreakpoints.Add((id, line));
                }
                else
                {
                    breakpoint["line"] = checked(line + 1);
                }
            }
            if (_options.SetBreakpointsResponseMode == "mixed-missing-id")
            {
                if (index == 0) breakpoint.Remove("id");
                else if (index == 1)
                {
                    breakpoint["verified"] = false;
                    breakpoint.Remove("line");
                    _initiallyUnverifiedBreakpoints.Add((id, line));
                }
            }
            if (_options.SetBreakpointsResponseMode == "crossed-lines")
                breakpoint["line"] = index == 0 ? 3 : 2;
            if (_options.SetBreakpointsResponseMode is "same-effective-line" or "same-effective-line-refuse-first-runtime")
                breakpoint["line"] = 2;
            return breakpoint;
        }).ToList();

        object? body = new { breakpoints };
        var success = true;
        switch (responseMode)
        {
            case "success":
            case "mixed":
                break;
            case "refused":
                success = false;
                body = new { message = privatePayload };
                break;
            case "missing-verified":
                breakpoints[0].Remove("verified");
                break;
            case "too-few-results":
                breakpoints.RemoveAt(breakpoints.Count - 1);
                break;
            case "reader-failure":
                await WriteMalformedDapFrameAsync(cancellationToken);
                return;
            default:
                throw new InvalidOperationException($"Unknown setBreakpoints response mode '{_options.SetBreakpointsResponseMode}'.");
        }

        if (_options.SetBreakpointsResponseMode == "hold-first-runtime" && runtimeOrdinal == 1)
        {
            await RecordAsync(new { kind = "runtime-breakpoints-response-gated", sequence }, cancellationToken);
            _heldBreakpointsResponse = CompleteHeldBreakpointsResponseAsync(sequence, body, _lifecycleEventsCancellation.Token);
            return;
        }

        await WriteResponseAsync(sequence, "setBreakpoints", body, cancellationToken, success: success);
    }

    private async Task CompleteHeldBreakpointsResponseAsync(int sequence, object? body, CancellationToken cancellationToken, string command = "setBreakpoints")
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        await RecordAsync(new { kind = "runtime-breakpoints-response-releasing", sequence }, cancellationToken);
        await WriteResponseAsync(sequence, command, body, cancellationToken);
    }

    private async Task CompleteLaunchAsync(CancellationToken cancellationToken)
    {
        if (_pendingLaunch is not { } launch)
        {
            return;
        }

        _pendingLaunch = null;
        if (_options.SpawnDescendant && _descendant is null)
        {
            if (Environment.GetEnvironmentVariable("CONTROLLED_DAP_EXITED_LAUNCH_CHILD") == "1")
            {
                var executable = Environment.ProcessPath ?? throw new InvalidOperationException("Missing fixture apphost.");
                using var helper = Process.Start(new ProcessStartInfo(executable, "--controlled-dap-history-child")
                {
                    UseShellExecute = false,
                    CreateNoWindow = true,
                }) ?? throw new InvalidOperationException("Could not start fixture child.");
                await helper.WaitForExitAsync(cancellationToken);
                if (helper.ExitCode != 0) throw new InvalidOperationException("Fixture child failed.");
                await RecordAsync(new { kind = "history-child-exited", processId = helper.Id }, cancellationToken);
            }
            _descendant = StartDescendant(_options.SpawnWindowedDescendant);
            await RecordAsync(new
            {
                kind = "descendant",
                processId = _descendant.Id,
                processStartTimeUtcTicks = _descendant.StartTime.ToUniversalTime().Ticks,
                linuxStartTicks = OperatingSystem.IsLinux() ? (long?)ControlledLinuxBirth.Read(_descendant.Id) : null,
            }, cancellationToken);
        }

        if (_holdLaunchResponse)
        {
            await RecordAsync(new { kind = "launch-response-gated" }, cancellationToken);
            await WaitForThreadsResponseReleaseAsync(cancellationToken);
        }
        if (Environment.GetEnvironmentVariable("CONTROLLED_DAP_HOLD_RESTART_LAUNCH") == "1"
            && (await File.ReadAllTextAsync(_transcriptPath, cancellationToken)).Contains("\"kind\":\"launch-released\"", StringComparison.Ordinal))
        {
            await RecordAsync(new { kind = "restart-launch-response-gated" }, cancellationToken);
            await WaitForThreadsResponseReleaseAsync(cancellationToken);
        }

        if (_options.DelayLaunchResponseForStartupTimeout)
        {
            await Task.Delay(TimeSpan.FromMilliseconds(1100), cancellationToken);
        }

        foreach (var (id, line) in _initiallyUnverifiedBreakpoints)
        {
            await WriteEventAsync("breakpoint", new { reason = "changed", breakpoint = new { id, verified = true, line } }, cancellationToken);
            await RecordAsync(new { kind = "breakpoint-verified-event" }, cancellationToken);
            if (_options.SetBreakpointsResponseMode == "mixed-remove")
            {
                await WriteEventAsync("breakpoint", new { reason = "removed", breakpoint = new { id } }, cancellationToken);
                await RecordAsync(new { kind = "breakpoint-removed-event" }, cancellationToken);
            }
        }

        if (_outputScript.ValueKind == JsonValueKind.Object && _outputScript.TryGetProperty("launch", out var launchOutput))
        {
            await WriteOutputEntriesAsync(launchOutput, cancellationToken);
        }

        var startupCommand = launch.Document.RootElement.GetProperty("command").GetString()!;
        var launchRefused = _outputScript.ValueKind == JsonValueKind.Object
            && _outputScript.TryGetProperty(startupCommand == "attach" ? "attachRefused" : "launchRefused", out var refusal) && refusal.GetBoolean();
        _launchCompleted = !launchRefused;
        if (!_launchAcknowledgedBeforeConfiguration)
        {
            await WriteResponseAsync(launch.Document.RootElement.GetProperty("seq").GetInt32(), startupCommand, body: null, cancellationToken, success: !launchRefused);
        }
        _launchAcknowledgedBeforeConfiguration = false;
        await RecordAsync(new { kind = "launch-released" }, cancellationToken);
        if (_options.ExitAfterLaunchResponse)
        {
            await RecordAsync(new { kind = "unexpected-root-exit" }, cancellationToken);
            Environment.Exit(1);
        }

        if (_options.SendMalformedDapFrameAfterStartup)
        {
            await WriteMalformedDapFrameAsync(cancellationToken);
            await RecordAsync(new { kind = "malformed-dap-frame-sent" }, cancellationToken);
            await Task.Delay(Timeout.InfiniteTimeSpan, cancellationToken);
            return;
        }

        if (!launchRefused && !_options.SuppressLifecycleEvents)
        {
            _lifecycleEvents ??= EmitLifecycleEventsAsync(_lifecycleEventsCancellation.Token);
        }

        launch.Document.Dispose();
    }

    private async Task EmitLifecycleEventsAsync(CancellationToken cancellationToken)
    {
        if (_descendant is { } descendant)
        {
            if (_suspendedDescendant is not null)
            {
                await RecordAsync(new { kind = "suspended-descendant-process-event-gated", processId = descendant.Id }, cancellationToken);
                while (!File.Exists(_suspendedDescendantProcessEventReleasePath))
                {
                    await Task.Delay(TimeSpan.FromMilliseconds(25), cancellationToken);
                }
            }

            await WriteEventAsync(
                "process",
                new
                {
                    name = "controlled-dap-descendant",
                    systemProcessId = _options.ProcessEventId ?? descendant.Id,
                    isLocalProcess = true,
                    startMethod = "launch",
                },
                cancellationToken);
        }

        if (_options.PublishSecondWindowedDescendantAfterRelease)
        {
            await WaitForSecondWindowedDescendantReleaseAsync(cancellationToken);
            _secondDescendant = StartDescendant(windowed: true);
            await WriteEventAsync(
                "process",
                new
                {
                    name = "controlled-dap-second-windowed-descendant",
                    systemProcessId = _secondDescendant.Id,
                    isLocalProcess = true,
                    startMethod = "launch",
                },
                cancellationToken);
            await RecordAsync(
                new { kind = "second-windowed-descendant-published", processId = _secondDescendant.Id },
                cancellationToken);
        }

        if (_outputScript.ValueKind == JsonValueKind.Object
            && _outputScript.TryGetProperty("initialStopRelease", out var initialStopRelease))
        {
            var release = initialStopRelease.GetString()!;
            await RecordAsync(new { kind = "initial-stop-gated" }, cancellationToken);
            while (!File.Exists(release))
                await Task.Delay(TimeSpan.FromMilliseconds(25), cancellationToken);
        }

        switch (_options.LifecycleMode)
        {
            case "default":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: null, cancellationToken);
                if (_options.SuppressContinuedAfterStopped)
                {
                    return;
                }

                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteEventAsync("exited", new { exitCode = _options.ExitCode }, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteEventAsync("terminated", body: null, cancellationToken);
                return;
            case "all-stop-exited":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteEventAsync("exited", new { exitCode = _options.ExitCode }, cancellationToken);
                return;
            case "all-stop-terminated":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteEventAsync("terminated", body: null, cancellationToken);
                return;
            case "all-stop-zero":
                await WriteStoppedEventAsync(threadId: 0, allThreadsStopped: true, cancellationToken);
                return;
            case "all-stop":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                return;
            case "all-stop-held-continued":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await WaitForGracefulReleaseAsync(shouldWait: true, cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                return;
            case "all-stop-held-continued-restop":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await WaitForGracefulReleaseAsync(shouldWait: true, cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                await WriteStoppedEventAsync(threadId: 2, allThreadsStopped: true, cancellationToken, "admission-restopped-event", reason: "admission-restop");
                return;

            case "all-stop-threads-release-breakpoint-restop":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await WaitForThreadsResponseReleaseAsync(cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "breakpoint-restopped-event", "breakpoint");
                return;

            case "partial-stop":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: false, cancellationToken);
                return;
            case "partial-stop-replacement":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: false, cancellationToken);
                await WriteStoppedEventAsync(threadId: 2, allThreadsStopped: false, cancellationToken, "partial-stop-replacement");
                return;
            case "all-stop-missing-thread":
                await WriteStoppedEventAsync(threadId: null, allThreadsStopped: true, cancellationToken);
                return;
            case "partial-stop-missing-thread":
                await WriteStoppedEventAsync(threadId: null, allThreadsStopped: false, cancellationToken);
                return;
            case "all-stop-continued-omitted":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: null, cancellationToken);
                return;
            case "all-stop-continued-true":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                return;
            case "all-stop-continued-partial":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: false, cancellationToken);
                return;
            case "all-stop-continued-partial-missing-thread":
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken);
                await Task.Delay(TimeSpan.FromMilliseconds(75), cancellationToken);
                await WriteContinuedEventAsync(threadId: null, allThreadsContinued: false, cancellationToken);
                return;
            default:
                throw new InvalidOperationException($"Unknown lifecycle mode '{_options.LifecycleMode}'.");
        }
    }
    private async Task WriteStoppedEventAsync(
        int? threadId,
        bool? allThreadsStopped,
        CancellationToken cancellationToken,
        string? recordKind = null,
        string? reason = null)
    {
        var body = new Dictionary<string, object?> { ["reason"] = reason ?? _options.StopReason };
        if (threadId is { } target)
        {
            body["threadId"] = target;
        }

        if (allThreadsStopped is { } all)
        {
            body["allThreadsStopped"] = all;
        }

        await WriteEventAsync("stopped", body, cancellationToken);
        await RecordAsync(new { kind = recordKind ?? "stopped-event" }, cancellationToken);
    }

    private async Task WriteContinuedEventAsync(int? threadId, bool? allThreadsContinued, CancellationToken cancellationToken)
    {
        var body = new Dictionary<string, object?>();
        if (threadId is { } target)
        {
            body["threadId"] = target;
        }

        if (allThreadsContinued is { } all)
        {
            body["allThreadsContinued"] = all;
        }

        await WriteEventAsync("continued", body, cancellationToken);
        await RecordAsync(new { kind = "continued-event" }, cancellationToken);
    }

    private Process StartDescendant(bool windowed)
    {
        if (!string.IsNullOrWhiteSpace(_suspendedDescendantProcessEventReleasePath))
        {
            if (windowed || _suspendedDescendant is not null)
            {
                throw new InvalidOperationException("The suspended initial-module fixture owns exactly one non-windowed descendant.");
            }

            _suspendedDescendant = SuspendedControlledProcess.Start();
            return _suspendedDescendant.Process;
        }

        var configuredExecutable = windowed
            ? Environment.GetEnvironmentVariable("CONTROLLED_DAP_WINDOWED_DESCENDANT_EXECUTABLE")
            : null;
        var startInfo = new ProcessStartInfo
        {
            FileName = string.IsNullOrWhiteSpace(configuredExecutable)
                ? Environment.ProcessPath ?? throw new InvalidOperationException("Process path is unavailable.")
                : configuredExecutable,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        foreach (var (name, value) in _launchEnvironment)
        {
            startInfo.Environment[name] = value;
        }


        if (string.IsNullOrWhiteSpace(configuredExecutable))
        {
            startInfo.ArgumentList.Add(windowed ? "--controlled-dap-windowed-descendant" : "--controlled-dap-descendant");
        }
        else
        {
            foreach (var argument in ConfiguredWindowedDescendantArguments())
            {
                startInfo.ArgumentList.Add(argument);
            }
        }

        return Process.Start(startInfo)
            ?? throw new InvalidOperationException("Could not start controlled adapter descendant.");
    }

    private static IReadOnlyList<string> ConfiguredWindowedDescendantArguments()
    {
        var serialized = Environment.GetEnvironmentVariable("CONTROLLED_DAP_WINDOWED_DESCENDANT_ARGUMENTS");
        if (string.IsNullOrWhiteSpace(serialized))
        {
            return [];
        }

        try
        {
            var arguments = JsonSerializer.Deserialize<string[]>(serialized)
                ?? throw new InvalidOperationException("Configured windowed descendant arguments must be a JSON array.");
            if (arguments.Any(string.IsNullOrWhiteSpace))
            {
                throw new InvalidOperationException("Configured windowed descendant arguments must be non-empty.");
            }

            return arguments;
        }
        catch (JsonException exception)
        {
            throw new InvalidOperationException("Configured windowed descendant arguments must be valid JSON.", exception);
        }
    }
    private void SetLaunchEnvironment(JsonElement root)
    {
        _launchEnvironment.Clear();
        if (!root.TryGetProperty("arguments", out var arguments) ||
            arguments.ValueKind != JsonValueKind.Object ||
            !arguments.TryGetProperty("env", out var environment))
        {
            return;
        }

        if (environment.ValueKind != JsonValueKind.Object)
        {
            throw new InvalidDataException("DAP launch environment must be an object.");
        }

        foreach (var property in environment.EnumerateObject())
        {
            if (property.Name.Length == 0 ||
                property.Value.ValueKind != JsonValueKind.String ||
                property.Value.GetString() is not { } value)
            {
                throw new InvalidDataException("DAP launch environment contains an invalid variable.");
            }

            _launchEnvironment.Add(property.Name, value);
        }
    }


    private async Task<DapFrame?> ReadNextFrameAsync(CancellationToken cancellationToken)
    {
        var nextRequest = _nextRequest ??= ReadFrameAsync(cancellationToken);
        try
        {
            return await nextRequest;
        }
        finally
        {
            _nextRequest = null;
        }
    }

    private async Task DeferGateRequestAsync(string stage, CancellationToken cancellationToken)
    {
        var request = await ProbeInitializeGateAsync(stage, cancellationToken);
        if (request is not null)
        {
            _deferredRequests.Enqueue(request);
        }
    }

    private async Task ProcessDeferredRequestsAsync(CancellationToken cancellationToken)
    {
        while (_deferredRequests.TryDequeue(out var request))
        {
            try
            {
                if (await HandleRequestAsync(request, cancellationToken))
                {
                    return;
                }
            }
            finally
            {
                request.Document.Dispose();
            }
        }
    }

    private async Task<DapFrame?> ProbeInitializeGateAsync(string stage, CancellationToken cancellationToken)
    {
        var nextRequest = _nextRequest ??= ReadFrameAsync(cancellationToken);
        var timeout = Task.Delay(InitializeGateWindow, cancellationToken);
        if (await Task.WhenAny(nextRequest, timeout) != nextRequest)
        {
            cancellationToken.ThrowIfCancellationRequested();
            await RecordAsync(new { kind = "initialize-gate", stage, command = (string?)null }, cancellationToken);
            return null;
        }

        var request = await nextRequest;
        _nextRequest = null;
        var command = request?.Document.RootElement.GetProperty("command").GetString();
        await RecordAsync(new { kind = "initialize-gate", stage, command }, cancellationToken);
        return request;
    }

    private async Task WaitForGracefulReleaseAsync(bool shouldWait, CancellationToken cancellationToken)
    {
        if (!shouldWait)
        {
            return;
        }

        if (string.IsNullOrWhiteSpace(_gracefulReleasePath))
        {
            throw new InvalidOperationException("CONTROLLED_DAP_GRACEFUL_RELEASE is required when graceful shutdown is blocked.");
        }

        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(GracefulReleaseTimeout);
        while (!File.Exists(_gracefulReleasePath))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), timeout.Token);
        }
    }

    private async Task WaitForConfigurationDoneCapabilityDeltaReleaseAsync(CancellationToken cancellationToken)
    {
        if (!_options.HoldConfigurationDoneCapabilityDeltaUntilRelease)
        {
            return;
        }

        if (string.IsNullOrWhiteSpace(_configurationDoneCapabilityDeltaReleasePath))
        {
            throw new InvalidOperationException("CONTROLLED_DAP_CONFIGURATION_DONE_CAPABILITY_DELTA_RELEASE is required when the capability delta is held.");
        }

        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(ConfigurationDoneCapabilityDeltaReleaseTimeout);
        while (!File.Exists(_configurationDoneCapabilityDeltaReleasePath))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), timeout.Token);
        }
    }

    private async Task WaitForSecondWindowedDescendantReleaseAsync(CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(_secondWindowedDescendantReleasePath))
        {
            throw new InvalidOperationException("CONTROLLED_DAP_SECOND_WINDOWED_DESCENDANT_RELEASE is required when the second windowed descendant is held.");
        }

        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeout.CancelAfter(SecondWindowedDescendantReleaseTimeout);
        while (!File.Exists(_secondWindowedDescendantReleasePath))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), timeout.Token);
        }
    }

    private async Task WaitForThreadsResponseReleaseAsync(CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(_threadsResponseReleasePath))
        {
            throw new InvalidOperationException("CONTROLLED_DAP_THREADS_RESPONSE_RELEASE is required when the threads response is held.");
        }

        while (!File.Exists(_threadsResponseReleasePath))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), cancellationToken);
        }
    }
    private async Task WaitForStackTraceResponseReleaseAsync(CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(_stackTraceResponseReleasePath))
        {
            throw new InvalidOperationException("CONTROLLED_DAP_STACK_TRACE_RESPONSE_RELEASE is required when the stackTrace response is held.");
        }

        while (!File.Exists(_stackTraceResponseReleasePath))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), cancellationToken);
        }
    }

    private async Task CompleteHeldStackTraceResponseAsync(int sequence, CancellationToken cancellationToken, bool includeLocation = false)
    {
        await WaitForStackTraceResponseReleaseAsync(cancellationToken);
        var stackFrames = includeLocation ? StackFrames(1, "Inspection.StepMarker", "C:/markers/Inspected.cs", line: 42) : StackFrames(1, "frame");
        await WriteResponseAsync(sequence, "stackTrace", new { stackFrames }, cancellationToken);
    }

    private async Task CompleteHeldThreadsResponseAsync(int sequence, CancellationToken cancellationToken)
    {
        await WaitForThreadsResponseReleaseAsync(cancellationToken);
        await WriteResponseAsync(sequence, "threads", new { threads = Threads(1, "worker") }, cancellationToken);
    }
    private async Task WaitForNextResponseReleaseAsync(CancellationToken cancellationToken)
    {
        if (string.IsNullOrWhiteSpace(_nextResponseReleasePath))
        {
            throw new InvalidOperationException("CONTROLLED_DAP_NEXT_RESPONSE_RELEASE is required when the next response is held.");
        }

        while (!File.Exists(_nextResponseReleasePath))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), cancellationToken);
        }
    }

    private async Task CompleteHeldNextResponseAsync(int sequence, int threadId, CancellationToken cancellationToken, string command = "next")
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        await WriteResponseAsync(sequence, command, body: null, cancellationToken);
        await RecordAsync(new { kind = "held-next-ack", sequence }, cancellationToken);
        await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "step");
    }

    private async Task CompleteHeldNextStopAsync(int threadId, CancellationToken cancellationToken)
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "step");
    }

    private async Task CompleteHeldNextAcknowledgementAsync(int sequence, CancellationToken cancellationToken, string command = "next")
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        await WriteResponseAsync(sequence, command, body: null, cancellationToken);
        await RecordAsync(new { kind = "next-acknowledged", sequence }, cancellationToken);
    }

    private async Task<DapFrame?> ReadFrameAsync(CancellationToken cancellationToken)
    {
        var header = await ReadHeaderAsync(cancellationToken);
        if (header is null)
        {
            return null;
        }

        if (!header.StartsWith("Content-Length: ", StringComparison.Ordinal)
            || !int.TryParse(header.AsSpan("Content-Length: ".Length), NumberStyles.None, CultureInfo.InvariantCulture, out var contentLength)
            || contentLength < 0)
        {
            throw new InvalidDataException($"Invalid DAP header '{header}'.");
        }

        var payload = new byte[contentLength];
        await ReadExactlyAsync(_input, payload, cancellationToken);
        return new DapFrame(JsonDocument.Parse(payload), payload, BodyEncoding.GetString(payload), contentLength);
    }

    private async Task<string?> ReadHeaderAsync(CancellationToken cancellationToken)
    {
        using var header = new MemoryStream();
        while (true)
        {
            var value = await ReadByteAsync(_input, cancellationToken);
            if (value < 0)
            {
                return header.Length == 0 ? null : throw new EndOfStreamException("DAP header ended prematurely.");
            }

            header.WriteByte((byte)value);
            if (header.Length >= 4)
            {
                var buffer = header.GetBuffer();
                var length = checked((int)header.Length);
                if (buffer[length - 4] == '\r' && buffer[length - 3] == '\n'
                    && buffer[length - 2] == '\r' && buffer[length - 1] == '\n')
                {
                    return HeaderEncoding.GetString(buffer, 0, length - 4);
                }
            }
        }
    }
    private async Task CompleteHeldTerminateAsync(CancellationToken cancellationToken)
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        await WriteEventAsync("terminated", new { }, cancellationToken);
    }
    private async Task CompleteHeldTerminateAcknowledgementAsync(int sequence, CancellationToken cancellationToken)
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        await WriteResponseAsync(sequence, "terminate", body: null, cancellationToken);
    }


    private string PauseControlPath(string control) => _transcriptPath + "." + control + ".release";

    private static async Task WaitForControlReleaseAsync(string path, CancellationToken cancellationToken)
    {
        while (!File.Exists(path))
        {
            await Task.Delay(TimeSpan.FromMilliseconds(25), cancellationToken);
        }
    }

    private async Task<bool> HandlePauseRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        _ = ReadRequiredNextThreadId(root);
        switch (_options.PauseResponseMode)
        {
            case "ack-only":
            case "ack-body-absent":
            case "ack-body-null":
            case "ack-body-object":
            case "ack-body-array":
            case "ack-body-string":
            case "ack-body-boolean":
            case "ack-body-number":
                await WritePauseAcknowledgementAsync(sequence, cancellationToken);
                return false;
            case "hold":
                await HoldPauseAcknowledgementAsync(sequence, cancellationToken);
                return false;
            case "stopped-before-ack":
            case "stopped-continued-before-ack":
                await WritePauseStoppedEventAsync(sequence, cancellationToken);
                if (_options.PauseResponseMode == "stopped-continued-before-ack")
                {
                    await WriteContinuedEventAsync(_options.PauseEventThreadId, allThreadsContinued: true, cancellationToken);
                    await RecordAsync(new { kind = "pause-continued", sequence }, cancellationToken);
                }
                await HoldPauseAcknowledgementAsync(sequence, cancellationToken);
                return false;
            case "ack-before-stopped":
            case "ack-before-stopped-held":
            case "ack-before-breakpoint-held":
                await WritePauseAcknowledgementAsync(sequence, cancellationToken);
                await RecordAsync(new { kind = "pause-stop-gated", sequence }, cancellationToken);
                _heldPauseControls.Add(CompleteHeldPauseStopAsync(sequence, _lifecycleEventsCancellation.Token));
                return false;
            case "terminal-before-ack":
                await WriteEventAsync("exited", new { exitCode = _options.ExitCode }, cancellationToken);
                await RecordAsync(new { kind = "pause-terminal", sequence }, cancellationToken);
                await HoldPauseAcknowledgementAsync(sequence, cancellationToken);
                return false;
            case "negative":
                await WriteResponseAsync(sequence, "pause", new { message = "private controlled pause refusal" }, cancellationToken, success: false);
                return false;
            case "wrong-command":
                await WriteResponseAsync(sequence, "threads", body: null, cancellationToken);
                return false;
            case "wrong-command-continue":
                await WriteResponseAsync(sequence, "continue", body: null, cancellationToken);
                return false;
            case "wrong-correlation":
            case "wrong-request-sequence":
                await WriteResponseAsync(sequence == int.MaxValue ? int.MinValue : sequence + 1, "pause", body: null, cancellationToken);
                return false;
            case "malformed-success":
                await WriteMessageAsync(new
                {
                    seq = Interlocked.Increment(ref _outgoingSequence) - 1,
                    type = "response",
                    request_seq = sequence,
                    success = "true",
                    command = "pause",
                }, cancellationToken);
                return false;
            case "malformed":
            case "reader-failure":
                await WriteMalformedDapFrameAsync(cancellationToken);
                await RecordAsync(new { kind = "pause-malformed-response", sequence }, cancellationToken);
                return false;
            case "eof":
                await RecordAsync(new { kind = "pause-eof", sequence }, cancellationToken);
                return true;
            case "no-response":
            case "timeout":
                await RecordAsync(new { kind = "pause-response-timeout", sequence }, cancellationToken);
                return false;
            default:
                throw new InvalidOperationException($"Unknown pause response mode '{_options.PauseResponseMode}'.");
        }
    }

    private async Task WritePauseAcknowledgementAsync(int sequence, CancellationToken cancellationToken)
    {
        object? body = _options.PauseResponseMode switch
        {
            "ack-body-object" => new { detail = "private controlled pause body" },
            "ack-body-array" => new object?[] { "private controlled pause body", 17, null },
            "ack-body-string" => "private controlled pause body",
            "ack-body-boolean" => true,
            "ack-body-number" => 1.5,
            _ => null,
        };
        await WriteResponseAsync(sequence, "pause", body, cancellationToken,
            omitBody: _options.PauseResponseMode == "ack-body-absent");
        await RecordAsync(new { kind = "pause-acknowledged", sequence }, cancellationToken);
    }

    private async Task HoldPauseAcknowledgementAsync(int sequence, CancellationToken cancellationToken)
    {
        await RecordAsync(new { kind = "pause-response-gated", sequence }, cancellationToken);
        _heldPauseControls.Add(CompleteHeldPauseAcknowledgementAsync(sequence, _lifecycleEventsCancellation.Token));
    }

    private async Task CompleteHeldPauseAcknowledgementAsync(int sequence, CancellationToken cancellationToken)
    {
        await WaitForControlReleaseAsync(PauseControlPath("pause-response"), cancellationToken);
        await RecordAsync(new { kind = "pause-response-releasing", sequence }, cancellationToken);
        await WritePauseAcknowledgementAsync(sequence, cancellationToken);
    }

    private async Task WritePauseStoppedEventAsync(int sequence, CancellationToken cancellationToken)
    {
        await WriteStoppedEventAsync(_options.PauseEventThreadId, _options.PauseAllThreadsStopped, cancellationToken,
            reason: _options.PauseResponseMode == "ack-before-breakpoint-held" ? "breakpoint" : "pause");
        await RecordAsync(new { kind = "pause-stopped", sequence }, cancellationToken);
    }

    private async Task CompleteHeldPauseStopAsync(int sequence, CancellationToken cancellationToken)
    {
        await WaitForControlReleaseAsync(PauseControlPath("pause-stop"), cancellationToken);
        await RecordAsync(new { kind = "pause-stop-releasing", sequence }, cancellationToken);
        await WritePauseStoppedEventAsync(sequence, cancellationToken);
    }

    private async Task CompleteHeldContinueAcknowledgementAsync(int sequence, CancellationToken cancellationToken, int? stoppedThread = null)
    {
        await WaitForControlReleaseAsync(PauseControlPath("continue-response"), cancellationToken);
        await RecordAsync(new { kind = "continue-response-releasing", sequence }, cancellationToken);
        if (stoppedThread is { } thread)
            await WriteStoppedEventAsync(thread, allThreadsStopped: true, cancellationToken, reason: "breakpoint");
        await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
        await RecordAsync(new { kind = "continue-acknowledged", sequence }, cancellationToken);
    }

    private async Task CompleteIndependentThreadsResponseAsync(int sequence, int threadId, CancellationToken cancellationToken)
    {
        await WaitForControlReleaseAsync(PauseControlPath("threads-response-" + sequence.ToString(CultureInfo.InvariantCulture)), cancellationToken);
        await RecordAsync(new { kind = "threads-response-releasing", sequence }, cancellationToken);
        await WriteResponseAsync(sequence, "threads", new { threads = new[] { new { id = threadId, name = "worker" } } }, cancellationToken);
        await RecordAsync(new { kind = "threads-response-written", sequence }, cancellationToken);
        if (_options.ThreadsResponseMode == "hold-independent-late-response-event" && threadId == 7)
        {
            await WriteStoppedEventAsync(17, allThreadsStopped: false, cancellationToken,
                recordKind: "discovery-reply-barrier-written", reason: "discovery-reply-barrier");
        }
    }

    private async Task<bool> HandleContinueRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        var threadId = ReadRequiredNextThreadId(root);
        _continueRequests++;
        await RecordAsync(new { kind = "continue-request", sequence }, cancellationToken);
        if (_outputScript.ValueKind == JsonValueKind.Object && _outputScript.TryGetProperty("continue", out var continueOutput))
        {
            await WriteOutputBatchAsync(continueOutput, cancellationToken);
            if (continueOutput.TryGetProperty("eof", out var eof) && eof.GetBoolean())
            {
                // Return through normal fixture teardown: stdout closes without any terminal event or continue response.
                await RecordAsync(new { kind = "output-unexpected-eof", sequence }, cancellationToken);
                return true;
            }

            await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
            await RecordAsync(new { kind = "output-continue-acknowledged", sequence }, cancellationToken);
            return false;
        }

        switch (_options.NextResponseMode)
        {
            case "continue-trace-then-user-stop":
            case "continue-trace-twice":
                await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "breakpoint");
                return false;
            case "continue-ack-only":
                await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
                await RecordAsync(new { kind = "continue-acknowledged", sequence }, cancellationToken);
                return false;
            case "continue-hold-breakpoint":
                await RecordAsync(new { kind = "trace-stop-gated", sequence }, cancellationToken);
                _heldPauseControls.Add(CompleteHeldContinueAcknowledgementAsync(sequence, _lifecycleEventsCancellation.Token, threadId));
                return false;
            case "continue-breakpoint-hold-ack":
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken,
                    recordKind: "trace-stopped-before-ack", reason: "breakpoint");
                goto case "continue-hold-ack";
            case "continue-hold-ack":
                await RecordAsync(new { kind = "continue-response-gated", sequence }, cancellationToken);
                _heldPauseControls.Add(CompleteHeldContinueAcknowledgementAsync(sequence, _lifecycleEventsCancellation.Token));
                return false;
            case "continue-breakpoint-terminal":
            case "continue-optional-stop":
                await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
                if (_continueRequests == 1)
                {
                    await WriteStoppedEventAsync(
                        _options.NextResponseMode == "continue-optional-stop" ? null : 2,
                        _options.NextResponseMode == "continue-optional-stop" ? null : false,
                        cancellationToken, reason: _options.StopReason);
                }
                else
                {
                    await WriteEventAsync("exited", new { exitCode = 0 }, cancellationToken);
                }
                return false;
            case "continue-negative":
                await WriteResponseAsync(sequence, "continue", new { message = "private controlled continue refusal" }, cancellationToken, success: false);
                return false;
            case "continue-wrong-command":
                await WriteResponseAsync(sequence, "next", body: null, cancellationToken);
                return false;
            case "continue-eof":
                return true;
            case "continue-missing-reason":
                await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
                await WriteEventAsync("stopped", new { threadId, allThreadsStopped = true }, cancellationToken);
                return false;
            case "continue-terminal-before-ack":
                await WriteStoppedEventAsync(2, allThreadsStopped: true, cancellationToken, reason: "breakpoint");
                await WriteEventAsync("terminated", body: null, cancellationToken);
                await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
                await RecordAsync(new { kind = "continue-terminal-acknowledged", sequence }, cancellationToken);
                return false;
            case "continue-pre-ack":
            case "continue-pre-ack-replaced":
            case "continue-pre-ack-continued":
                await WriteStoppedEventAsync(2, allThreadsStopped: false, cancellationToken, reason: "breakpoint");
                if (_options.NextResponseMode == "continue-pre-ack-replaced")
                {
                    await WriteStoppedEventAsync(3, allThreadsStopped: true, cancellationToken, reason: "adapter-specific-stop");
                }
                else if (_options.NextResponseMode == "continue-pre-ack-continued")
                {
                    await WriteContinuedEventAsync(2, allThreadsContinued: true, cancellationToken);
                }
                await RecordAsync(new { kind = "continue-pre-ack-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldContinueAsync(sequence, threadId, _lifecycleEventsCancellation.Token);
                return false;
            case "continue-ack-held-stop":
                await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
                await RecordAsync(new { kind = "continue-acknowledged", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldContinueAsync(sequence, threadId, _lifecycleEventsCancellation.Token);
                return false;
            case "continue-hold":
            case "continue-stop-after-injected-ack":
                await RecordAsync(new { kind = "continue-ack-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldContinueAsync(sequence, threadId, _lifecycleEventsCancellation.Token);
                return false;
            default:
                throw new InvalidOperationException($"Unknown continue response mode '{_options.NextResponseMode}'.");
        }
    }

    private async Task CompleteHeldContinueAsync(int sequence, int threadId, CancellationToken cancellationToken)
    {
        await WaitForNextResponseReleaseAsync(cancellationToken);
        if (_options.NextResponseMode is not ("continue-ack-held-stop" or "continue-stop-after-injected-ack"))
        {
            await WriteResponseAsync(sequence, "continue", new { allThreadsContinued = true }, cancellationToken);
            await RecordAsync(new { kind = "continue-acknowledged", sequence }, cancellationToken);
        }
        if (_options.NextResponseMode == "continue-pre-ack-continued")
        {
            await RecordAsync(new { kind = "continue-later-stop-gated", sequence }, cancellationToken);
            await WaitForThreadsResponseReleaseAsync(cancellationToken);
        }
        if (_options.NextResponseMode is "continue-ack-held-stop" or "continue-hold" or "continue-pre-ack-continued" or "continue-stop-after-injected-ack")
        {
            _inspectionStepped = true;
            await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, "continue-later-stop", reason: "breakpoint");
        }
    }

    private async Task<bool> HandleNextRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken, string command = "next")
    {
        var threadId = ReadRequiredNextThreadId(root);
        var differentThreadId = threadId == int.MaxValue ? int.MinValue : threadId + 1;
        if (StepLocationReferences) _stepLocationReference++;
        _syntheticBuffer?.Advance();
        switch (_options.NextResponseMode)
        {
            case "success":
                _inspectionStepped = true;
                await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "step");
                return false;
            case "negative":
                await WriteResponseAsync(sequence, command, new { message = "controlled adapter next refusal" }, cancellationToken, success: false);
                return false;
            case "wrong-command":
                await WriteResponseAsync(sequence, command == "next" ? "threads" : "next", body: null, cancellationToken);
                return false;
            case "wrong-request-sequence":
                await WriteResponseAsync(sequence == int.MaxValue ? int.MinValue : sequence + 1, command, body: null, cancellationToken);
                return false;
            case "wrong-request-sequence-collides-with-stack-trace":
                if (_heldStackTraceResponseSequence is not { } heldStackTraceSequence)
                {
                    throw new InvalidOperationException("The collision response requires a held stackTrace request.");
                }

                await WriteResponseAsync(heldStackTraceSequence, command, body: null, cancellationToken);
                return false;
            case "malformed-success":
                await WriteMalformedNextSuccessResponseAsync(sequence, cancellationToken, command);
                return false;
            case "missing-response-sequence":
            case "wrong-type-response-sequence":
            case "zero-response-sequence":
            case "negative-response-sequence":
            case "overflow-response-sequence":
            case "underflow-response-sequence":
                await WriteMalformedNextSequenceResponseAsync(sequence, cancellationToken, command);
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "step");
                return false;
            case "missing-stop-sequence":
            case "wrong-type-stop-sequence":
            case "zero-stop-sequence":
            case "negative-stop-sequence":
            case "overflow-stop-sequence":
            case "underflow-stop-sequence":
                await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                await WriteMalformedNextStoppedSequenceEventAsync(threadId, cancellationToken);
                return false;
            case "reader-failure":
                await WriteMalformedDapFrameAsync(cancellationToken);
                return true;
            case "timeout":
                await RecordAsync(new { kind = "next-response-timeout", sequence }, cancellationToken);
                return false;
            case "hold-ack-no-stop":
                await RecordAsync(new { kind = "next-response-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldNextAcknowledgementAsync(sequence, _lifecycleEventsCancellation.Token, command);
                return false;
            case "hold":
                await RecordAsync(new { kind = "next-response-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldNextResponseAsync(sequence, threadId, _lifecycleEventsCancellation.Token, command);
                return false;
            case "hold-then-continued":
                await WriteContinuedEventAsync(threadId, allThreadsContinued: true, cancellationToken);
                await RecordAsync(new { kind = "next-response-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldNextResponseAsync(sequence, threadId, _lifecycleEventsCancellation.Token, command);
                return false;
            case "pre-ack-ignored-stops":
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "breakpoint");
                await WriteStoppedEventAsync(threadId: null, allThreadsStopped: true, cancellationToken, reason: "step");
                await WriteStoppedEventAsync(differentThreadId, allThreadsStopped: true, cancellationToken, reason: "step");
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "step");
                await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                await RecordAsync(new { kind = "next-final-stop-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldNextStopAsync(threadId, _lifecycleEventsCancellation.Token);
                return false;
            case "post-ack-ignored-stops":
                await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                await WriteStoppedEventAsync(threadId, allThreadsStopped: true, cancellationToken, reason: "breakpoint");
                await WriteStoppedEventAsync(threadId: null, allThreadsStopped: true, cancellationToken, reason: "step");
                await WriteStoppedEventAsync(differentThreadId, allThreadsStopped: true, cancellationToken, reason: "step");
                await RecordAsync(new { kind = "next-final-stop-gated", sequence }, cancellationToken);
                _heldNextResponse = CompleteHeldNextStopAsync(threadId, _lifecycleEventsCancellation.Token);
                return false;
            case "terminal-before-ack":
                await WriteEventAsync("exited", new { exitCode = _options.ExitCode }, cancellationToken);
                return false;
            case "terminal-after-ack":
                await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                await WriteEventAsync("terminated", body: null, cancellationToken);
                await RecordAsync(new { kind = "next-terminal-after-ack", sequence }, cancellationToken);
                return false;
            case "terminal-exit-zero":
            case "terminal-exit-negative":
                await WriteEventAsync("exited", new { exitCode = _options.NextResponseMode == "terminal-exit-zero" ? 0 : -1 }, cancellationToken);
                return false;
            case "exited-missing-sequence":
            case "exited-wrong-type-sequence":
            case "exited-zero-sequence":
            case "exited-negative-sequence":
            case "exited-overflow-sequence":
            case "exited-underflow-sequence":
            case "terminated-missing-sequence":
            case "terminated-wrong-type-sequence":
            case "terminated-zero-sequence":
            case "terminated-negative-sequence":
            case "terminated-overflow-sequence":
            case "terminated-underflow-sequence":
            case "exited-missing-exit-code":
            case "exited-wrong-type-exit-code":
            case "exited-overflow-exit-code":
                var terminal = _options.NextResponseMode.StartsWith("exited-", StringComparison.Ordinal) ? "exited" : "terminated";
                if (terminal == "terminated")
                {
                    await WriteResponseAsync(sequence, command, body: null, cancellationToken);
                }
                await WriteMalformedNextTerminalEventAsync(terminal, cancellationToken);
                return false;
            default:
                throw new InvalidOperationException($"Unknown next response mode '{_options.NextResponseMode}'.");
        }
    }

    private static int ReadRequiredNextThreadId(JsonElement root)
    {
        if (root.TryGetProperty("arguments", out var arguments)
            && arguments.ValueKind == JsonValueKind.Object
            && arguments.TryGetProperty("threadId", out var threadId)
            && threadId.TryGetInt32(out var value))
        {
            return value;
        }

        throw new InvalidDataException("DAP next requires an Int32 threadId.");
    }
    private async Task<bool> HandleThreadsRequestAsync(int sequence, CancellationToken cancellationToken)
    {
        if (_outputScript.ValueKind == JsonValueKind.Object && _outputScript.TryGetProperty("threads", out var batches))
        {
            var index = _outputBatchIndex++;
            if (index < batches.GetArrayLength())
            {
                var batch = batches[index];
                if (batch.TryGetProperty("waitForRelease", out var waitForRelease) && waitForRelease.GetBoolean())
                {
                    await RecordAsync(new { kind = "output-batch-gated", index }, cancellationToken);
                    _heldThreadsResponse = CompleteHeldOutputBatchAsync(sequence, batch, _lifecycleEventsCancellation.Token);
                    return false;
                }

                await WriteOutputBatchAsync(batch, cancellationToken);
            }
        }

        switch (_options.ThreadsResponseMode)
        {
            case "empty":
                await WriteResponseAsync(sequence, "threads", new { threads = Array.Empty<object>() }, cancellationToken);
                return false;
            case "first-zero":
                await WriteResponseAsync(sequence, "threads", new { threads = new[] { new { id = 0, name = "zero" }, new { id = 2, name = "worker" } } }, cancellationToken);
                return false;
            case "first-seven":
            case "first-unsorted":
            case "discovery-current-before-reply":
                if (_options.ThreadsResponseMode == "discovery-current-before-reply")
                {
                    await WriteStoppedEventAsync(9, allThreadsStopped: true, cancellationToken, recordKind: "discovery-current-event");
                }
                await WriteResponseAsync(sequence, "threads", new { threads = new[] { new { id = 7, name = "first" }, new { id = 2, name = "second" } } }, cancellationToken);
                return false;
            case "hold-independent":
            case "hold-independent-distinct":
            case "hold-independent-late-response-event":
                var ordinal = ++_independentThreadsRequests;
                if (_options.ThreadsResponseMode == "hold-independent-late-response-event" && ordinal > 2)
                {
                    await WriteResponseAsync(sequence, "threads", new { threads = new[] { new { id = 29, name = "worker" } } }, cancellationToken);
                    return false;
                }
                await RecordAsync(new { kind = "threads-response-gated", sequence, ordinal }, cancellationToken);
                _heldPauseControls.Add(CompleteIndependentThreadsResponseAsync(sequence, ordinal == 1 ? 7 : 29, _lifecycleEventsCancellation.Token));
                return false;
            case "hold-with-current-event":
                await WriteStoppedEventAsync(7, allThreadsStopped: true, cancellationToken, recordKind: "discovery-current-event");
                await RecordAsync(new { kind = "threads-response-gated", sequence }, cancellationToken);
                _heldThreadsResponse = CompleteHeldThreadsResponseAsync(sequence, _lifecycleEventsCancellation.Token);
                return false;
            case "success":
                await WriteResponseAsync(sequence, "threads", new { threads = Threads(2, "worker") }, cancellationToken);
                return false;
            case "refused":
                await WriteResponseAsync(sequence, "threads", new { message = "controlled adapter refusal" }, cancellationToken, success: false);
                return false;
            case "wrong-command":
                await WriteResponseAsync(sequence, "stackTrace", new { threads = Threads(1, "worker") }, cancellationToken);
                return false;
            case "wrong-request-sequence":
                await WriteResponseAsync(sequence == int.MaxValue ? int.MinValue : sequence + 1,
                    "threads", new { threads = Threads(1, "worker") }, cancellationToken);
                return false;
            case "eof":
                await RecordAsync(new { kind = "threads-eof", sequence }, cancellationToken);
                return true;
            case "malformed-body":
                await WriteResponseAsync(sequence, "threads", new
                {
                    threads = new[]
                    {
                        new Dictionary<string, object?>
                        {
                            ["id"] = "not-an-int32",
                            ["name"] = 17,
                        },
                    },
                }, cancellationToken);
                return false;
            case "max-threads":
                await WriteResponseAsync(sequence, "threads", new { threads = Threads(256, "t") }, cancellationToken);
                return false;
            case "too-many-threads":
                await WriteResponseAsync(sequence, "threads", new { threads = Threads(257, "t") }, cancellationToken);
                return false;
            case "max-name-bytes":
                await WriteResponseAsync(sequence, "threads", new { threads = Threads(1, new string('n', 1024)) }, cancellationToken);
                return false;
            case "too-many-name-bytes":
                await WriteResponseAsync(sequence, "threads", new { threads = Threads(1, new string('n', 1025)) }, cancellationToken);
                return false;
            case "structured-content-at-limit":
                await WriteResponseAsync(sequence, "threads", new { threads = ThreadsForStructuredContentBytes(262_144) }, cancellationToken);
                return false;
            case "structured-content-over-limit":
                await WriteResponseAsync(sequence, "threads", new { threads = ThreadsForStructuredContentBytes(262_145) }, cancellationToken);
                return false;
            case "timeout":
                await RecordAsync(new { kind = "threads-response-timeout", sequence }, cancellationToken);
                return false;
            case "hold":
                await RecordAsync(new { kind = "threads-response-gated", sequence }, cancellationToken);
                _heldThreadsResponse = CompleteHeldThreadsResponseAsync(sequence, _lifecycleEventsCancellation.Token);
                return false;
            case "reader-failure":
                await WriteMalformedDapFrameAsync(cancellationToken);
                return true;
            default:
                throw new InvalidOperationException($"Unknown threads response mode '{_options.ThreadsResponseMode}'.");
        }
    }
    private async Task WriteOutputEntriesAsync(JsonElement entries, CancellationToken cancellationToken)
    {
        foreach (var entry in entries.EnumerateArray())
        {
            if (entry.TryGetProperty("event", out var eventName))
            {
                var name = eventName.GetString() ?? throw new InvalidDataException("Scripted event name is required.");
                var count = entry.TryGetProperty("generatedCount", out var generatedCount) ? generatedCount.GetInt32() : 1;
                var offset = entry.TryGetProperty("generatedIdOffset", out var idOffset) ? idOffset.GetInt32() : 0;
                for (var index = 0; index < count; index++)
                {
                    var eventBody = JsonNode.Parse(entry.GetProperty("body").GetRawText());
                    if (name == "loadedSource" && entry.TryGetProperty("generatedCount", out _))
                        eventBody!["source"]!["sourceReference"] = offset + index;
                    if (entry.TryGetProperty("generatedTextLength", out var textLength))
                    {
                        // Expand bounded inventory cases here, not in the child-process environment block.
                        var character = entry.TryGetProperty("generatedTextCharacter", out var textCharacter)
                            ? textCharacter.GetString()![0] : 'x';
                        var text = new string(character, textLength.GetInt32());
                        if (name == "module")
                        {
                            eventBody!["module"]!["id"] = offset + index;
                            eventBody["module"]!["name"] = text;
                        }
                        else if (name == "progressStart")
                        {
                            eventBody!["progressId"] = $"generated-{offset + index}";
                            eventBody["title"] = text;
                        }
                        else if (name == "loadedSource")
                        {
                            eventBody!["source"]!["name"] = text;
                        }
                        else if (name == "stopped")
                        {
                            eventBody!["reason"] = text;
                        }
                        else
                        {
                            throw new InvalidDataException("Unsupported generated event.");
                        }
                    }

                    await WriteEventAsync(name, eventBody, cancellationToken);
                }

                continue;
            }

            var isRaw = entry.TryGetProperty("rawBody", out var rawBody);
            object body = entry;
            if (entry.TryGetProperty("prefixLength", out var prefixLength))
            {
                // Keep large boundary payloads out of the child-process environment block.
                var generated = new Dictionary<string, object?>
                {
                    ["output"] = new string('x', prefixLength.GetInt32()) + entry.GetProperty("output").GetString(),
                };
                if (entry.TryGetProperty("category", out var category))
                {
                    generated["category"] = category;
                }

                body = generated;
            }

            if (isRaw)
            {
                await WriteRawOutputEventAsync(rawBody.GetString() ?? throw new InvalidDataException("Raw output body must be a JSON string."), cancellationToken);
            }
            else
            {
                await WriteEventAsync("output", body, cancellationToken);
            }
        }
    }

    private async Task WriteOutputBatchAsync(JsonElement batch, CancellationToken cancellationToken)
    {
        await WriteOutputEntriesAsync(batch.GetProperty("entries"), cancellationToken);
        if (batch.TryGetProperty("terminal", out var terminal))
        {
            switch (terminal.GetString())
            {
                case "exited":
                    await WriteEventAsync("exited", new { exitCode = _options.ExitCode }, cancellationToken);
                    break;
                case "terminated":
                    await WriteEventAsync("terminated", body: null, cancellationToken);
                    break;
                default:
                    throw new InvalidOperationException("Output batch terminal must be exited or terminated.");
            }
        }
    }

    private async Task CompleteHeldOutputBatchAsync(int sequence, JsonElement batch, CancellationToken cancellationToken)
    {
        await WaitForThreadsResponseReleaseAsync(cancellationToken);
        await WriteOutputBatchAsync(batch, cancellationToken);
        await WriteResponseAsync(sequence, "threads", new { threads = Threads(2, "worker") }, cancellationToken);
    }


    private async Task HandleExceptionInfoRequestAsync(int sequence, CancellationToken cancellationToken)
    {
        const string privatePayload = "private controlled exception payload";
        var mode = _options.ExceptionInfoResponseMode;
        var body = new JsonObject
        {
            ["exceptionId"] = "System.InvalidOperationException",
            ["breakMode"] = "always",
            ["description"] = "Outer \"failure\"\nЖ",
            ["details"] = new JsonObject
            {
                ["message"] = "Outer failure",
                ["typeName"] = "InvalidOperationException",
                ["fullTypeName"] = "System.InvalidOperationException",
                ["evaluateName"] = "$exception",
                ["stackTrace"] = "at Controlled.Throw()\nat Controlled.Main()",
                ["formattedDescription"] = "<b>Outer failure</b>",
                ["source"] = "ControlledAssembly",
                ["innerException"] = new JsonArray(new JsonObject
                {
                    ["message"] = "Inner failure",
                    ["typeName"] = "ArgumentException",
                    ["fullTypeName"] = "System.ArgumentException",
                    ["formattedDescription"] = "<i>Inner failure</i>",
                    ["source"] = "ControlledInnerAssembly",
                    ["innerException"] = new JsonArray(new JsonObject { ["message"] = "Root cause" }),
                }),
            },
            ["adapterExtension"] = new JsonObject { ["code"] = 17, ["tags"] = new JsonArray("controlled", "nested") },
        };
        if (mode.StartsWith("sized:", StringComparison.Ordinal))
        {
            var size = int.Parse(mode["sized:".Length..], CultureInfo.InvariantCulture);
            if (size is < 0 or > 262_144)
            {
                throw new InvalidOperationException("The controlled exception size exceeds its bound.");
            }
            body = new JsonObject
            {
                ["exceptionId"] = "ControlledException",
                ["breakMode"] = "always",
                ["description"] = new string('x', size) + "\"\nЖ",
            };
        }
        else
        {
            switch (mode)
            {
                case "success":
                    break;
                case "break-never":
                case "break-unhandled":
                case "break-userUnhandled":
                    body["breakMode"] = mode["break-".Length..];
                    break;
                case "minimal":
                    body = new JsonObject { ["exceptionId"] = "ControlledException", ["breakMode"] = "never" };
                    break;
                case "refused":
                    await WriteResponseAsync(sequence, "exceptionInfo", new { message = privatePayload, details = privatePayload }, cancellationToken, success: false);
                    return;
                case "non-object-body":
                    await WriteResponseAsync(sequence, "exceptionInfo", new[] { privatePayload }, cancellationToken);
                    return;
                case "missing-id":
                    body.Remove("exceptionId");
                    break;
                case "non-string-id":
                    body["exceptionId"] = 17;
                    break;
                case "missing-break-mode":
                    body.Remove("breakMode");
                    break;
                case "invalid-break-mode":
                    body["breakMode"] = "sometimes";
                    break;
                case "non-string-description":
                    body["description"] = 17;
                    break;
                case "null-description":
                    body["description"] = null;
                    break;
                case "non-object-details":
                    body["details"] = new JsonArray(privatePayload);
                    break;
                case "null-details":
                    body["details"] = null;
                    break;
                case "oversized":
                    body["description"] = privatePayload + new string('x', 262_145);
                    break;
                case "wrong-command":
                    await WriteResponseAsync(sequence, "stackTrace", body, cancellationToken);
                    return;
                case "timeout":
                    await RecordAsync(new { kind = "exception-info-response-timeout", sequence }, cancellationToken);
                    return;
                case "hold-then-continued":
                case "hold-then-continued-restop":
                case "hold-then-capability-revoked":
                    if (mode == "hold-then-capability-revoked")
                    {
                        await WriteEventAsync("capabilities", new { capabilities = new { supportsExceptionInfoRequest = false } }, cancellationToken);
                    }
                    else
                    {
                        await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                        if (mode == "hold-then-continued-restop")
                        {
                            await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "exception-info-restopped-event");
                        }
                    }
                    if (mode != "hold-then-capability-revoked")
                    {
                        body["description"] = privatePayload;
                    }
                    await RecordAsync(new { kind = "exception-info-response-gated", sequence }, cancellationToken);
                    _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, "exceptionInfo", body, _lifecycleEventsCancellation.Token);
                    return;
                default:
                    throw new InvalidOperationException($"Unknown exception-info response mode '{mode}'.");
            }
        }

        await WriteResponseAsync(sequence, "exceptionInfo", body, cancellationToken);
    }

    private async Task HandleEvaluateRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        const string privatePayload = "private controlled evaluation payload";
        var expression = root.GetProperty("arguments").GetProperty("expression").GetString();
        const string sizePrefix = "fixture:sized:";
        if (expression is not null && expression.StartsWith(sizePrefix, StringComparison.Ordinal)
            && int.TryParse(expression.AsSpan(sizePrefix.Length), out var size) && size is >= 0 and <= 262_144)
        {
            await WriteResponseAsync(sequence, "evaluate",
                new { result = new string('x', size) + "\"\nЖ", type = "string", variablesReference = 0 }, cancellationToken);
            return;
        }
        object body;
        switch (expression)
        {
            case string path when _outputScript.ValueKind == JsonValueKind.Object
                && _outputScript.TryGetProperty("nestedExceptions", out var causes)
                && path.StartsWith("$exception.InnerException", StringComparison.Ordinal):
                var depth = path.Split(".InnerException", StringSplitOptions.None).Length - 1;
                var result = path.EndsWith(".GetType().FullName", StringComparison.Ordinal) ? "System.Exception"
                    : path.EndsWith(".Message", StringComparison.Ordinal) ? $"cause {depth}"
                    : depth <= causes.GetInt32() ? "{System.Exception}" : "null";
                body = new { result, variablesReference = 0 };
                break;
            case "$exception.InnerException":
                if (_options.VariablesResponseMode == "context-evaluation-invalidated")
                {
                    await WriteEventAsync("invalidated", new { areas = new[] { "variables" }, threadId = 1 }, cancellationToken);
                }
                body = new { result = "null", variablesReference = 0 };
                break;
            case "6 * 7":
            case " \t6 * 7\r\n":
                body = new { result = "42", type = "int", variablesReference = 0, evaluateName = privatePayload };
                break;
            case "tupleVar":
                body = new { result = "(\"test\", 123)", type = "(string, int)", variablesReference = 1002, namedVariables = 2, memoryReference = privatePayload };
                break;
            case "fixture:missing-type":
                body = new { result = "untyped", variablesReference = 0 };
                break;
            case "fixture:null-type":
                body = new { result = "untyped", type = (string?)null, variablesReference = 0 };
                break;
            case "fixture:empty-result":
                body = new { result = string.Empty, type = "string", variablesReference = 0 };
                break;
            case "traceExpressionFailure":
            case "fixture:negative":
                await WriteResponseAsync(sequence, "evaluate", new { message = privatePayload, result = privatePayload }, cancellationToken, success: false);
                await RecordAsync(new { kind = "evaluate-response-written", sequence }, cancellationToken);
                return;
            case "fixture:missing-result":
                body = new { type = privatePayload, variablesReference = 0 };
                break;
            case "fixture:non-string-result":
                body = new { result = 42, type = privatePayload, variablesReference = 0 };
                break;
            case "fixture:non-string-type":
                body = new { result = privatePayload, type = 17, variablesReference = 0 };
                break;
            case "fixture:missing-reference":
                body = new { result = privatePayload, type = "int" };
                break;
            case "fixture:negative-reference":
                body = new { result = privatePayload, variablesReference = -1 };
                break;
            case "fixture:fractional-reference":
                body = new { result = privatePayload, variablesReference = 1.5 };
                break;
            case "fixture:oversized-result":
                body = new { result = privatePayload + new string('x', 262_145), type = "string", variablesReference = 0 };
                break;
            case "fixture:wrong-command":
                await WriteResponseAsync(sequence, "variables", new { result = privatePayload, variablesReference = 0 }, cancellationToken);
                return;
            case "fixture:timeout":
                await RecordAsync(new { kind = "evaluate-response-timeout", sequence }, cancellationToken);
                return;
            case "traceConditionHeldThenTrue":
                if (_continueRequests > 1)
                {
                    body = new { result = "true", type = "bool", variablesReference = 0 };
                    break;
                }
                await RecordAsync(new { kind = "evaluate-response-gated", sequence }, cancellationToken);
                _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, "evaluate",
                    new { result = "false", type = "bool", variablesReference = 0 }, _lifecycleEventsCancellation.Token);
                return;
            case "traceExpressionHeld":
            case "fixture:hold":
            case "fixture:hold-then-invalidated":
            case "fixture:hold-then-continued-restop":
            case "fixture:trace-restop":
                if (expression == "fixture:hold-then-invalidated")
                {
                    await WriteEventAsync("invalidated", new { areas = new[] { "variables" }, threadId = 1 }, cancellationToken);
                }
                else if (expression is "fixture:hold-then-continued-restop" or "fixture:trace-restop")
                {
                    await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                    await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "evaluate-restopped-event",
                        reason: expression == "fixture:trace-restop" ? "pause" : null);
                }
                await RecordAsync(new { kind = "evaluate-response-gated", sequence }, cancellationToken);
                _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, "evaluate",
                    new { result = privatePayload, type = "int", variablesReference = 1002 }, _lifecycleEventsCancellation.Token);
                return;
            default:
                throw new InvalidOperationException("Unknown controlled evaluation expression.");
        }

        await WriteResponseAsync(sequence, "evaluate", body, cancellationToken);
    }

    private async Task HandleSetVariableRequestAsync(int sequence, JsonElement root, CancellationToken cancellationToken)
    {
        var name = root.GetProperty("arguments").GetProperty("name").GetString();
        const string privatePayload = "private controlled mutation payload";
        switch (name)
        {
            case "fixture:negative":
                await WriteResponseAsync(sequence, "setVariable", new { message = privatePayload }, cancellationToken, success: false);
                return;
            case "fixture:malformed":
                await WriteResponseAsync(sequence, "setVariable", new { value = privatePayload, variablesReference = -1 }, cancellationToken);
                return;
            case "fixture:invalid-seq":
                await WriteMessageAsync(new
                {
                    seq = "invalid",
                    type = "response",
                    request_seq = sequence,
                    command = "setVariable",
                    success = true,
                    body = new { value = privatePayload }
                }, cancellationToken);
                return;
            case "fixture:missing-seq":
                await WriteMessageAsync(new
                {
                    type = "response",
                    request_seq = sequence,
                    command = "setVariable",
                    success = true,
                    body = new { value = privatePayload }
                }, cancellationToken);
                return;
            case "fixture:oversized":
                await WriteResponseAsync(sequence, "setVariable", new { value = new string('x', 1_000_000) }, cancellationToken);
                return;
            case "fixture:wrong-command":
                await WriteResponseAsync(sequence, "variables", new { value = privatePayload }, cancellationToken);
                return;
            case "fixture:timeout":
                return;
            case "fixture:hold-invalidated":
                await WriteEventAsync("invalidated", new { areas = new[] { "variables" }, threadId = 1 }, cancellationToken);
                goto case "fixture:hold";
            case "fixture:hold":
                await RecordAsync(new { kind = "set-variable-response-gated", sequence }, cancellationToken);
                _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, "setVariable",
                    new { value = "updated", type = "tuple", variablesReference = 1002 }, _lifecycleEventsCancellation.Token);
                return;
            case "fixture:optional":
                await WriteResponseAsync(sequence, "setVariable", new { value = "untyped" }, cancellationToken);
                return;
            default:
                await WriteResponseAsync(sequence, "setVariable", new { value = "updated", type = "tuple", variablesReference = 1002 }, cancellationToken);
                return;
        }
    }

    private async Task HandleInspectionRequestAsync(int sequence, string command, JsonElement root, CancellationToken cancellationToken)
    {
        const string privatePayload = "private controlled inspection payload";
        var mode = command == "scopes" ? _options.ScopesResponseMode : _options.VariablesResponseMode;
        object[] entries = command == "scopes"
            ? [
                new { name = "Locals", variablesReference = 1001, expensive = false, presentationHint = "locals" },
                new { name = "Registers", variablesReference = 1003, expensive = true, presentationHint = "registers" },
            ]
            : root.GetProperty("arguments").GetProperty("variablesReference").GetInt32() == 1002
                ? [
                    new { name = "Item1", value = "\"test\"", type = "string", variablesReference = 0 },
                    new { name = "Item2", value = "123", type = "int", variablesReference = 0 },
                ]
                : [
                    new { name = "intVar", value = _inspectionStepped ? "43" : "42", type = "int", variablesReference = 0 },
                    new { name = "tupleVar", value = "(\"test\", 123)", variablesReference = 1002, evaluateName = "private tuple expression" },
                    new { name = "longValue", value = new string('v', 16_385), variablesReference = 0 },
                ];
        if (command == "variables" && root.GetProperty("arguments").GetProperty("variablesReference").GetInt32() == 1010)
            entries = [new { name = "self", value = "cycle", type = "Node", variablesReference = 1010 }];
        if (command == "variables" && mode == "paging")
        {
            var arguments = root.GetProperty("arguments");
            object[] named = [
                new { name = "Title", value = "fixture", variablesReference = 0 },
                new { name = "Count", value = "4", variablesReference = 0 },
            ];
            object[] indexed = Enumerable.Range(0, 4)
                .Select(static index => (object)new { name = $"[{index}]", value = index.ToString(CultureInfo.InvariantCulture), variablesReference = 0 }).ToArray();
            entries = (arguments.TryGetProperty("filter", out var filter) ? filter.GetString() : null) switch
            {
                "named" => named,
                "indexed" => indexed,
                _ => [.. named, .. indexed],
            };
            var start = arguments.TryGetProperty("start", out var startElement) ? startElement.GetInt32() : 0;
            var count = arguments.TryGetProperty("count", out var countElement) ? countElement.GetInt32() : 0;
            entries = count == 0 ? entries.Skip(start).ToArray() : entries.Skip(start).Take(count).ToArray();
        }

        if (command == "variables" && mode == "large-context")
        {
            entries = [new { name = "largeValue", value = new string('v', 150_000), variablesReference = 0 }];
        }
        const string contextSizePrefix = "context-escaped:";
        if (command == "variables" && mode.StartsWith(contextSizePrefix, StringComparison.Ordinal)
            && int.TryParse(mode.AsSpan(contextSizePrefix.Length), out var escapedBytes) && escapedBytes is >= 0 and <= 262_145)
        {
            const string sample = "v\"😀\n";
            var sampleBytes = Encoding.UTF8.GetByteCount(JsonSerializer.Serialize(sample)) - 2;
            entries = [new { name = "boundary", value = string.Concat(Enumerable.Repeat(sample, escapedBytes / sampleBytes)) + new string('v', escapedBytes % sampleBytes), variablesReference = 0 }];
            mode = "success";
        }

        if (mode == "refused")
        {
            await WriteResponseAsync(sequence, command, new { message = privatePayload }, cancellationToken, success: false);
            return;
        }

        if (mode == "malformed-tail")
        {
            entries = [entries[0], new { name = privatePayload, value = privatePayload, variablesReference = "not-an-integer" }];
        }
        else if (mode is not ("success" or "paging" or "hold" or "hold-then-invalidated" or "large-context"))
        {
            throw new InvalidOperationException($"Unknown inspection response mode '{mode}'.");
        }

        if (command == "variables" && StepLocationReferences)
        {
            var reference = _stepLocationReference;
            entries = [new { name = "linked", value = "current", variablesReference = 0, valueLocationReference = reference }];
            await RecordAsync(new { kind = "inspection-location-issued", sequence, reference }, cancellationToken);
        }
        var body = new Dictionary<string, object?> { [command] = entries };
        if ((mode is "hold" or "hold-then-invalidated") && !_inspectionResponseHeld)
        {
            _inspectionResponseHeld = true;
            if (mode == "hold-then-invalidated")
            {
                await WriteEventAsync("invalidated", new { areas = new[] { "variables" }, threadId = 1 }, cancellationToken);
            }
            await RecordAsync(new { kind = "inspection-response-gated", command }, cancellationToken);
            _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, command, body, _lifecycleEventsCancellation.Token);
            return;
        }

        await WriteResponseAsync(sequence, command, body, cancellationToken);
    }

    private async Task CompleteHeldInspectionResponseAsync(int sequence, string command, object body, CancellationToken cancellationToken)
    {
        await WaitForStackTraceResponseReleaseAsync(cancellationToken);
        await WriteResponseAsync(sequence, command, body, cancellationToken);
        if (command == "evaluate") await RecordAsync(new { kind = "evaluate-response-written", sequence }, cancellationToken);
    }

    private async Task<bool> HandleStackTraceRequestAsync(int sequence, CancellationToken cancellationToken)
    {
        switch (_options.StackTraceResponseMode)
        {
            case "legacy-breakpoint-frame-hold-first-hit":
            case "legacy-breakpoint-frame":
                var breakpointSource = Environment.GetEnvironmentVariable("CONTROLLED_DAP_BREAKPOINT_SOURCE")
                    ?? throw new InvalidOperationException("CONTROLLED_DAP_BREAKPOINT_SOURCE is required.");
                var breakpointFrames = StackFrames(1, "frame", breakpointSource);
                breakpointFrames[0]["line"] = _options.NextResponseMode == "continue-trace-then-user-stop"
                    && _continueRequests > 1 ? 3 : 2;
                if (_options.StackTraceResponseMode == "legacy-breakpoint-frame-hold-first-hit"
                    && _continueRequests == 1 && ++_legacyBreakpointFrameRequests == 1)
                {
                    await RecordAsync(new { kind = "hit-stack-held", sequence }, cancellationToken);
                    _heldInspectionResponse = CompleteHeldInspectionResponseAsync(sequence, "stackTrace",
                        new { stackFrames = breakpointFrames }, _lifecycleEventsCancellation.Token);
                    return false;
                }
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = breakpointFrames }, cancellationToken);
                if (_options.LifecycleMode == "all-stop-threads-release-breakpoint-restop")
                {
                    var ordinal = ++_legacyBreakpointFrameRequests;
                    if (ordinal <= 2)
                        await RecordAsync(new { kind = ordinal == 1 ? "first-breakpoint-frame-response" : "second-breakpoint-frame-response", sequence }, cancellationToken);
                }
                return false;
            case "success":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(2, "frame") }, cancellationToken);
                return false;
            case "success-with-total-frames":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(2, "frame"), totalFrames = 2U }, cancellationToken);
                return false;
            case "full-stack-with-total-frames":
                var fullStack = StackFrames(256, "frame");
                fullStack.Reverse();
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = fullStack, totalFrames = 256U }, cancellationToken);
                return false;
            case "empty-name-source-reference":
                await WriteResponseAsync(sequence, "stackTrace", new
                {
                    stackFrames = new[]
                    {
                        new Dictionary<string, object?> { ["id"] = 1, ["name"] = string.Empty, ["line"] = 7UL, ["column"] = 11UL },
                        new Dictionary<string, object?> { ["id"] = 2, ["name"] = "source-reference-only", ["source"] = new { sourceReference = 97 }, ["line"] = 0UL, ["column"] = 0UL },
                    },
                    totalFrames = 2U,
                }, cancellationToken);
                return false;
            case "refused":
                await WriteResponseAsync(sequence, "stackTrace", new { message = "controlled adapter stack trace refusal" }, cancellationToken, success: false);
                return false;
            case "wrong-command":
                await WriteResponseAsync(sequence, "threads", new { stackFrames = StackFrames(1, "frame") }, cancellationToken);
                return false;
            case "malformed-body":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = new[] { new Dictionary<string, object?> { ["id"] = "not-an-int32", ["name"] = 17 } } }, cancellationToken);
                return false;
            case "malformed-trailing-frame":
                var malformedStack = StackFrames(2, "frame");
                malformedStack[1]["column"] = -1;
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = malformedStack }, cancellationToken);
                return false;
            case "too-many-frames":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(257, "frame") }, cancellationToken);
                return false;
            case "max-name-bytes":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(1, new string('n', 1024)) }, cancellationToken);
                return false;
            case "too-many-name-bytes":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(1, new string('n', 1025)) }, cancellationToken);
                return false;
            case "max-path-bytes":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(1, "frame", new string('p', 4096)) }, cancellationToken);
                return false;
            case "too-many-path-bytes":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFrames(1, "frame", new string('p', 4097)) }, cancellationToken);
                return false;
            case "structured-content-at-limit":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFramesForStructuredContentBytes(262_144) }, cancellationToken);
                return false;
            case "structured-content-over-limit":
                await WriteResponseAsync(sequence, "stackTrace", new { stackFrames = StackFramesForStructuredContentBytes(262_145) }, cancellationToken);
                return false;
            case "timeout":
                await RecordAsync(new { kind = "stack-trace-response-timeout", sequence }, cancellationToken);
                return false;
            case "safe-line-column":
                await WriteResponseAsync(sequence, "stackTrace", new
                {
                    stackFrames = new[] { new Dictionary<string, object?> { ["id"] = 1, ["name"] = "frame", ["source"] = new { path = "C:/safe.cs" }, ["line"] = 9_007_199_254_740_991L, ["column"] = 9_007_199_254_740_991L } },
                }, cancellationToken);
                return false;
            case "line-above-safe":
                await WriteResponseAsync(sequence, "stackTrace", new
                {
                    stackFrames = new[] { new Dictionary<string, object?> { ["id"] = 1, ["name"] = "frame", ["line"] = 9_007_199_254_740_992L, ["column"] = 0 } },
                }, cancellationToken);
                return false;
            case "column-negative":
                await WriteResponseAsync(sequence, "stackTrace", new
                {
                    stackFrames = new[] { new Dictionary<string, object?> { ["id"] = 1, ["name"] = "frame", ["line"] = 0, ["column"] = -1 } },
                }, cancellationToken);
                return false;
            case "line-non-integral":
                await WriteResponseAsync(sequence, "stackTrace", new
                {
                    stackFrames = new[] { new Dictionary<string, object?> { ["id"] = 1, ["name"] = "frame", ["line"] = 1.5, ["column"] = 0 } },
                }, cancellationToken);
                return false;
            case "hold":
                _heldStackTraceResponseSequence = sequence;
                await RecordAsync(new { kind = "stack-trace-response-gated", sequence }, cancellationToken);
                _heldStackTraceResponse = CompleteHeldStackTraceResponseAsync(sequence, _lifecycleEventsCancellation.Token);
                return false;
            case "hold-then-continued-omitted":
                await RecordAsync(new { kind = "stack-trace-response-gated", sequence }, cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: null, cancellationToken);
                _heldStackTraceResponse = CompleteHeldStackTraceResponseAsync(sequence, _lifecycleEventsCancellation.Token);
                return false;
            case "hold-location":
            case "hold-location-then-restop":
                await RecordAsync(new { kind = "stack-trace-response-gated", sequence }, cancellationToken);
                if (_options.StackTraceResponseMode == "hold-location-then-restop")
                {
                    await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                    await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "restopped-event", reason: "step");
                }
                _heldStackTraceResponse = CompleteHeldStackTraceResponseAsync(sequence, _lifecycleEventsCancellation.Token, includeLocation: true);
                return false;
            case "hold-then-continued-restop":
                await RecordAsync(new { kind = "stack-trace-response-gated", sequence }, cancellationToken);
                await WriteContinuedEventAsync(threadId: 1, allThreadsContinued: true, cancellationToken);
                await WriteStoppedEventAsync(threadId: 1, allThreadsStopped: true, cancellationToken, "restopped-event");
                _heldStackTraceResponse = CompleteHeldStackTraceResponseAsync(sequence, _lifecycleEventsCancellation.Token);
                return false;
            case "reader-failure":
                await WriteMalformedDapFrameAsync(cancellationToken);
                return true;
            default:
                throw new InvalidOperationException($"Unknown stack trace response mode '{_options.StackTraceResponseMode}'.");
        }
    }

    private static List<Dictionary<string, object?>> StackFrames(int count, string name, string? path = null, ulong line = 0)
    {
        var frames = new List<Dictionary<string, object?>>(count);
        for (var id = 1; id <= count; id++)
        {
            var frame = new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = name,
                ["line"] = line,
                ["column"] = 0UL,
            };
            if (path is not null)
            {
                frame["source"] = new Dictionary<string, object?> { ["path"] = path };
            }

            frames.Add(frame);
        }

        return frames;
    }

    private static List<Dictionary<string, object?>> StackFramesForStructuredContentBytes(int targetBytes)
    {
        var frames = StackFrames(256, string.Empty);
        var remaining = targetBytes - StackTraceStructuredContentByteCount(frames);
        for (var index = 0; remaining > 0 && index < frames.Count; index++)
        {
            var nameBytes = Math.Min(remaining, 1024);
            frames[index]["name"] = new string('b', nameBytes);
            remaining -= nameBytes;
        }

        if (remaining != 0 || StackTraceStructuredContentByteCount(frames) != targetBytes)
        {
            throw new InvalidOperationException($"Could not create a {targetBytes}-byte normalized structured-content stack-frame list.");
        }

        return frames;
    }

    private static int StackTraceStructuredContentByteCount(IReadOnlyList<Dictionary<string, object?>> frames) =>
        JsonSerializer.SerializeToUtf8Bytes(new
        {
            kind = "call_stack_success",
            frames = frames.Select(static frame => new
            {
                id = frame["id"],
                name = frame["name"],
                source = (string?)null,
                line = frame["line"],
                column = frame["column"],
            }),
        }).Length;

    private static List<Dictionary<string, object?>> Threads(int count, string name)
    {
        var threads = new List<Dictionary<string, object?>>(count);
        for (var id = 1; id <= count; id++)
        {
            threads.Add(new Dictionary<string, object?>
            {
                ["id"] = id,
                ["name"] = name,
            });
        }

        return threads;
    }

    private static List<Dictionary<string, object?>> ThreadsForStructuredContentBytes(int targetBytes)
    {
        var threads = Threads(256, string.Empty);
        var remaining = targetBytes - StructuredContentByteCount(threads);
        for (var index = 0; remaining > 0 && index < threads.Count; index++)
        {
            var nameBytes = Math.Min(remaining, 1024);
            threads[index]["name"] = new string('b', nameBytes);
            remaining -= nameBytes;
        }

        if (remaining != 0 || StructuredContentByteCount(threads) != targetBytes)
        {
            throw new InvalidOperationException($"Could not create a {targetBytes}-byte normalized structured-content thread list.");
        }

        return threads;
    }

    private static int StructuredContentByteCount(IReadOnlyList<Dictionary<string, object?>> threads) =>
        JsonSerializer.SerializeToUtf8Bytes(new { kind = "threads_success", threads }).Length;

    private async Task WriteResponseAsync(
        int requestSequence,
        string command,
        object? body,
        CancellationToken cancellationToken,
        bool omitBody = false,
        bool success = true,
        string? message = null)
    {
        if (message is not null)
        {
            await WriteMessageAsync(new
            {
                seq = Interlocked.Increment(ref _outgoingSequence) - 1,
                type = "response",
                request_seq = requestSequence,
                success,
                command,
                message,
                body,
            }, cancellationToken);
            return;
        }

        if (omitBody)
        {
            await WriteMessageAsync(new
            {
                seq = Interlocked.Increment(ref _outgoingSequence) - 1,
                type = "response",
                request_seq = requestSequence,
                success,
                command,
            }, cancellationToken);
            return;
        }

        await WriteMessageAsync(new
        {
            seq = Interlocked.Increment(ref _outgoingSequence) - 1,
            type = "response",
            request_seq = requestSequence,
            success,
            command,
            body,
        }, cancellationToken);
    }
    private Task WriteMalformedNextSuccessResponseAsync(int requestSequence, CancellationToken cancellationToken, string command = "next") =>
        WriteMessageAsync(new
        {
            seq = _outgoingSequence++,
            type = "response",
            request_seq = requestSequence,
            success = "true",
            command,
            body = (object?)null,
        }, cancellationToken);

    private Task WriteMalformedNextSequenceResponseAsync(int requestSequence, CancellationToken cancellationToken, string command = "next")
    {
        var response = new Dictionary<string, object?>
        {
            ["type"] = "response",
            ["request_seq"] = requestSequence,
            ["success"] = true,
            ["command"] = command,
            ["body"] = new { message = "controlled private next acknowledgement" },
        };
        _outgoingSequence++;
        if (_options.NextResponseMode != "missing-response-sequence")
        {
            response["seq"] = _options.NextResponseMode switch
            {
                "wrong-type-response-sequence" => (object)"not-an-int32",
                "zero-response-sequence" => 0,
                "negative-response-sequence" => -1,
                "overflow-response-sequence" => (long)int.MaxValue + 1,
                "underflow-response-sequence" => (long)int.MinValue - 1,
                _ => throw new InvalidOperationException("Unknown malformed next response sequence mode."),
            };
        }
        return WriteMessageAsync(response, cancellationToken);
    }


    private async Task WriteMalformedNextStoppedSequenceEventAsync(int threadId, CancellationToken cancellationToken)
    {
        var message = new Dictionary<string, object?>
        {
            ["type"] = "event",
            ["event"] = "stopped",
            ["body"] = new { reason = "step", threadId, allThreadsStopped = true },
        };
        _outgoingSequence++;
        if (_options.NextResponseMode != "missing-stop-sequence")
        {
            message["seq"] = _options.NextResponseMode switch
            {
                "wrong-type-stop-sequence" => (object)"not-an-int32",
                "zero-stop-sequence" => 0,
                "negative-stop-sequence" => -1,
                "overflow-stop-sequence" => (long)int.MaxValue + 1,
                "underflow-stop-sequence" => (long)int.MinValue - 1,
                _ => throw new InvalidOperationException("Unknown malformed next stopped-event sequence mode."),
            };
        }
        await WriteMessageAsync(message, cancellationToken);
        await RecordAsync(new { kind = "event", @event = "stopped" }, cancellationToken);
    }

    private async Task WriteMalformedNextTerminalEventAsync(string terminal, CancellationToken cancellationToken)
    {
        var body = terminal == "exited" ? new Dictionary<string, object?> { ["exitCode"] = _options.ExitCode } : null;
        var message = new Dictionary<string, object?>
        {
            ["seq"] = _outgoingSequence++,
            ["type"] = "event",
            ["event"] = terminal,
            ["body"] = body,
        };
        switch (_options.NextResponseMode[(terminal.Length + 1)..])
        {
            case "missing-sequence":
                message.Remove("seq");
                break;
            case "wrong-type-sequence":
                message["seq"] = "not-an-int32";
                break;
            case "zero-sequence":
                message["seq"] = 0;
                break;
            case "negative-sequence":
                message["seq"] = -1;
                break;
            case "overflow-sequence":
                message["seq"] = (long)int.MaxValue + 1;
                break;
            case "underflow-sequence":
                message["seq"] = (long)int.MinValue - 1;
                break;
            case "missing-exit-code":
                body!.Remove("exitCode");
                break;
            case "wrong-type-exit-code":
                body!["exitCode"] = "not-an-int32";
                break;
            case "overflow-exit-code":
                body!["exitCode"] = (long)int.MaxValue + 1;
                break;
            default:
                throw new InvalidOperationException("Unknown malformed next terminal-event mode.");
        }
        await WriteMessageAsync(message, cancellationToken);
        await RecordAsync(new { kind = "event", @event = terminal }, cancellationToken);
    }

    private async Task WriteEventAsync(string eventName, object? body, CancellationToken cancellationToken)
    {
        await WriteMessageAsync(new
        {
            seq = Interlocked.Increment(ref _outgoingSequence) - 1,
            type = "event",
            @event = eventName,
            body,
        }, cancellationToken);
        await RecordAsync(new { kind = "event", @event = eventName }, cancellationToken);
    }

    private async Task WriteRawOutputEventAsync(string rawBody, CancellationToken cancellationToken)
    {
        var sequence = _outgoingSequence++;
        // rawBody contains literal JSON escape bytes. Never deserialize/reserialize its string values.
        var message = "{\"seq\":" + sequence.ToString(CultureInfo.InvariantCulture)
            + ",\"type\":\"event\",\"event\":\"output\",\"body\":" + rawBody + "}";
        var payload = BodyEncoding.GetBytes(message);
        await WritePayloadAsync(payload, cancellationToken);
        await RecordAsync(new { kind = "event", @event = "output" }, cancellationToken);
    }

    private Task WriteMessageAsync(object message, CancellationToken cancellationToken) =>
        WritePayloadAsync(JsonSerializer.SerializeToUtf8Bytes(message, MessageSerializerOptions), cancellationToken);

    private async Task WritePayloadAsync(byte[] payload, CancellationToken cancellationToken)
    {
        var header = HeaderEncoding.GetBytes($"Content-Length: {payload.Length}\r\n\r\n");
        await _writeGate.WaitAsync(cancellationToken);
        try
        {
            await _output.WriteAsync(header, cancellationToken);
            await _output.WriteAsync(payload, cancellationToken);
            await _output.FlushAsync(cancellationToken);
            if (_recordPauseWire || _configurationRefusalReleasePath is not null)
            {
                using var message = JsonDocument.Parse(payload);
                var root = message.RootElement;
                var isResponse = root.GetProperty("type").GetString() == "response";
                var sequenceProperty = isResponse ? "request_seq" : "seq";
                int? sequence = root.TryGetProperty(sequenceProperty, out var sequenceElement)
                    && sequenceElement.TryGetInt32(out var parsedSequence) ? parsedSequence : null;
                await RecordAsync(new
                {
                    kind = isResponse ? "response" : "wire-event",
                    sequence,
                    command = isResponse ? root.GetProperty("command").GetString() : null,
                    rawPayload = BodyEncoding.GetString(payload),
                }, cancellationToken);
            }
        }
        finally
        {
            _writeGate.Release();
        }
    }

    private async Task WriteMalformedDapFrameAsync(CancellationToken cancellationToken)
    {
        await _writeGate.WaitAsync(cancellationToken);
        try
        {
            await _output.WriteAsync(MalformedDapFrame, cancellationToken);
            await _output.FlushAsync(cancellationToken);
        }
        finally
        {
            _writeGate.Release();
        }
    }

    private Task RecordAsync(object item, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var line = JsonSerializer.Serialize(item) + Environment.NewLine;
        try
        {
            _transcriptWriteMutex.WaitOne();
        }
        catch (AbandonedMutexException)
        {
            // The previous adapter exited while recording; this adapter now owns the mutex.
        }

        try
        {
            File.AppendAllText(_transcriptPath, line, BodyEncoding);
        }
        finally
        {
            _transcriptWriteMutex.ReleaseMutex();
        }

        return Task.CompletedTask;
    }

    private static async Task<int> ReadByteAsync(Stream stream, CancellationToken cancellationToken)
    {
        var buffer = new byte[1];
        var read = await stream.ReadAsync(buffer, cancellationToken);
        return read == 0 ? -1 : buffer[0];
    }

    private static async Task ReadExactlyAsync(Stream stream, byte[] buffer, CancellationToken cancellationToken)
    {
        var offset = 0;
        while (offset < buffer.Length)
        {
            var read = await stream.ReadAsync(buffer.AsMemory(offset), cancellationToken);
            if (read == 0)
            {
                throw new EndOfStreamException("DAP frame ended prematurely.");
            }

            offset += read;
        }
    }

    private sealed class DapFrame(JsonDocument document, byte[] rawPayloadBytes, string rawPayload, int contentLength)
    {
        public JsonDocument Document { get; private set; } = document;
        public byte[] RawPayloadBytes { get; } = rawPayloadBytes;
        public string RawPayload { get; } = rawPayload;
        public int ContentLength { get; } = contentLength;
        public int PayloadByteCount => RawPayloadBytes.Length;

        public DapFrame Detach()
        {
            var frame = new DapFrame(Document, RawPayloadBytes, RawPayload, ContentLength);
            Document = JsonDocument.Parse("null");
            return frame;
        }
    }
}
