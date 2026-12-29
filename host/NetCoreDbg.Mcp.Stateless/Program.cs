using System.Diagnostics;
using System.Collections.Concurrent;
using System.Runtime.CompilerServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using System.Text.Json.Serialization;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Hosting;
using Microsoft.Extensions.Logging;
using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using NetCoreDbg.Mcp.CodeSearch.Core;
using NetCoreDbg.Mcp.Host;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private const string UnixProcessGroupProxy = "--unix-process-group-proxy";
    private static readonly TimeSpan CacheLifetime = TimeSpan.FromMinutes(5);

    private static async Task Main(string[] arguments)
    {
        if (!OperatingSystem.IsWindows()
            && arguments.Length == 3
            && string.Equals(arguments[0], "--unix-build-group-anchor", StringComparison.Ordinal))
        {
            await DapBuildUnixRunner.RunAnchorAsync(arguments).ConfigureAwait(false);
            return;
        }

        if (!OperatingSystem.IsWindows()
            && arguments.Length >= 5
            && string.Equals(arguments[0], "--unix-build-command-proxy", StringComparison.Ordinal))
        {
            await DapBuildUnixRunner.RunGuardianAsync(arguments).ConfigureAwait(false);
            return;
        }

        if (!OperatingSystem.IsWindows()
            && arguments.Length == (OperatingSystem.IsLinux() ? 4 : 3)
            && string.Equals(arguments[0], UnixProcessGroupProxy, StringComparison.Ordinal)
            && !string.IsNullOrWhiteSpace(arguments[1])
            && !string.IsNullOrWhiteSpace(arguments[2]))
        {
            await RunUnixProcessGroupProxyAsync(arguments[1], arguments[2],
                OperatingSystem.IsLinux() ? arguments[3] : null).ConfigureAwait(false);
            return;
        }
        if (LinuxFileObservationWire.Supported
            && arguments.Length == 1
            && string.Equals(arguments[0], LinuxFileObservationWire.WorkerArgument, StringComparison.Ordinal))
        {
            await LinuxFileObservationWire.RunAsync().ConfigureAwait(false);
            return;
        }

        var legacyCompat = arguments.Contains("--legacy-compat", StringComparer.Ordinal);
        NativeLegacyLogging? diagnostics;
        try
        {
            diagnostics = legacyCompat ? new NativeLegacyLogging(Environment.GetEnvironmentVariable("LOG_LEVEL"),
                Environment.GetEnvironmentVariable("LOG_FILE"), Console.Error) : null;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException)
        {
            await Console.Error.WriteLineAsync("Cannot open LOG_FILE for appending.").ConfigureAwait(false);
            Environment.ExitCode = 1;
            return;
        }
        using var loggingLifetime = diagnostics;
        if (await NativeCommandLine.HandleAsync(arguments).ConfigureAwait(false))
            return;


        try
        {
            // Validate the existing limits before serving requests, without adding a dependency to the Unix proxy.
            RuntimeHelpers.RunClassConstructor(typeof(DapOutputBuffer).TypeHandle);
        }
        catch (TypeInitializationException exception) when (exception.InnerException is FormatException)
        {
            await Console.Error.WriteLineAsync(exception.InnerException.Message).ConfigureAwait(false);
            Environment.ExitCode = 1;
            return;
        }

        var debuggerPath = Environment.GetEnvironmentVariable("NETCOREDBG_PATH");
        var sessions = new DebugSessionRegistry(
            legacyCompat ? LegacyDebuggerDiscovery.Resolve(debuggerPath) : debuggerPath,
            Environment.GetEnvironmentVariable("FLAUI_BRIDGE_PATH"),
            Environment.GetEnvironmentVariable("NETCOREDBG_MCP_ARTIFACT_ROOT"))
        {
            ProjectRootResolver = ProjectRootResolver.FromHostArguments(arguments, Environment.CurrentDirectory),
            LegacyCompat = legacyCompat,
            LegacyTraceDiagnostics = diagnostics?.CreateLogger("NetCoreDbg.Mcp.LegacyTrace"),
        };
        var host = BuildHost(sessions, diagnostics);
        await host.RunAsync().ConfigureAwait(false);
    }

    private static IHost BuildHost(DebugSessionRegistry sessions, ILoggerProvider? legacyLogging)
    {
        var builder = global::Microsoft.Extensions.Hosting.Host.CreateApplicationBuilder();
        builder.Logging.ClearProviders();
        if (legacyLogging is null)
            builder.Logging.AddConsole(options => options.LogToStandardErrorThreshold = LogLevel.Trace);
        else
            builder.Logging.SetMinimumLevel(LogLevel.Trace).AddProvider(legacyLogging);
        builder.Services.AddSingleton(sessions);
        builder.Services.AddHostedService(_ => new SessionDisposer(sessions));
        var projectSearch = new NativeCodeSearch(sessions.ProjectRootResolver, sessions.ShutdownToken, useModernResultEnvelope: true);

        var mcp = builder.Services.AddMcpServer(options =>
            {
                // Negotiate initialize-era clients and per-request modern clients independently.
                options.ProtocolVersion = null;
                options.ServerInfo = new Implementation { Name = "netcoredbg-mcp-stateless", Version = "1.0.0" };
                options.Capabilities = new ServerCapabilities
                {
                    Tools = new ToolsCapability { ListChanged = false },
                    Resources = sessions.LegacyCompat ? new ResourcesCapability { Subscribe = true, ListChanged = false } : null,
                    Experimental = sessions.LegacyCompat
                        ? new Dictionary<string, object> { ["x-mux"] = JsonSerializer.SerializeToElement(new { sharing = "isolated" }) }
                        : null,
                };
            })
            .WithStdioServerTransport()
            .WithListToolsHandler((context, cancellationToken) =>
                ValueTask.FromResult(sessions.LegacyCompat ? ToolCatalog.LegacyList() : ToolCatalog.List()))
            .WithCallToolHandler(async (context, cancellationToken) =>
            {
                if (sessions.LegacyCompat)
                {
                    var name = context.Params.Name;
                    var version = context.JsonRpcRequest.Context?.ProtocolVersion ?? context.Server.NegotiatedProtocolVersion;
                    var releasedProtocol = ToolCatalog.IsReleasedEncoding(version);
                    CallToolResult? legacy = null;
                    try
                    {
                        var search = NativeCodeSearch.IsNativeTool(name) || name == "search_source";
                        var invalid = releasedProtocol ? ToolCatalog.CheckReleasedInput(name, context.Params.Arguments) : null;
                        legacy = invalid ?? (search
                            ? await sessions.CallLegacySearchAsync(projectSearch, context, cancellationToken).ConfigureAwait(false)
                            : await sessions.CallLegacyAsync(context, cancellationToken).ConfigureAwait(false));
                        if (releasedProtocol) cancellationToken.ThrowIfCancellationRequested();
                        return ToolCatalog.EncodeLegacyResult(name, legacy, version);
                    }
                    catch (OperationCanceledException) when (releasedProtocol && cancellationToken.IsCancellationRequested &&
                        !sessions.ShutdownToken.IsCancellationRequested)
                    {
                        // Signal cancellation before the SDK attempts an ordinary result using the cancelled token.
                        throw new McpProtocolException(LegacyCancellationMessage(legacy), (McpErrorCode)0);
                    }
                }
                if (!NativeCodeSearch.IsNativeTool(context.Params.Name))
                    return await sessions.CallAsync(context, cancellationToken).ConfigureAwait(false);

                var result = await projectSearch.CallAsync(context, cancellationToken).ConfigureAwait(false);
                result.ResultType = "complete";
                return result;
            })
            .WithMessageFilters(filters =>
            {
                if (sessions.LegacyCompat)
                {
                    var outbound = new OutboundMcpFrameGate();
                    filters.AddIncomingFilter(next => OutboundMcpFrameGate.WrapRequest(next, sessions.ShutdownToken));
                    filters.AddOutgoingFilter(outbound.Wrap);
                }
                filters.AddIncomingFilter(next => async (context, cancellationToken) =>
                {
                    if (context.JsonRpcMessage is JsonRpcNotification
                        {
                            Method: NotificationMethods.CancelledNotification,
                            Params: JsonObject parameters,
                        }
                        && TryReadCancelledRequestId(parameters["requestId"], out var requestId))
                    {
                        if (sessions.LegacyCompat)
                        {
                            // Cancel the MCP-owned token before waking any narrower server-side operation.
                            await next(context, cancellationToken).ConfigureAwait(false);
                            sessions.CancelStepOver(requestId);
                            sessions.CancelUiInvoke(requestId);
                            return;
                        }
                        sessions.CancelStepOver(requestId);
                        sessions.CancelUiInvoke(requestId);
                    }

                    if (sessions.LegacyCompat && context.JsonRpcMessage is JsonRpcRequest { Method: "tools/call", Params: JsonObject invocation }
                        && invocation["name"] is JsonValue smokeTool && smokeTool.TryGetValue<string>(out var smokeName)
                        && smokeName is "run_runtime_smoke" or "runtime_smoke_validate_plan" or "runtime_smoke_run_plan" or "runtime_smoke_start" or "runtime_smoke_validate_probe" or "runtime_smoke_run_probe"
                        && invocation["arguments"] is JsonObject smokeArguments
                        && !LegacySmokeJson.InputFitsWire(smokeArguments))
                        throw new McpProtocolException("Runtime smoke input contains an unpaired Unicode surrogate.", McpErrorCode.InvalidParams);

                    if (context.JsonRpcMessage is JsonRpcRequest { Method: "tools/call", Params: JsonObject call } toolRequest
                        && call["name"] is JsonValue toolName && toolName.TryGetValue<string>(out var name)
                        && call["arguments"] is { } rawArguments)
                    {
                        var invalidFields = sessions.LegacyCompat && rawArguments is JsonObject legacyFields
                            && !ToolCatalog.TryBindLegacyIntegers(name, legacyFields);
                        var mutation = name is "configure_exceptions" or "set_variable";
                        if ((invalidFields && !mutation) ||
                            (sessions.LegacyCompat && ToolCatalog.ProjectsLegacyArguments(name) && rawArguments is not JsonObject))
                        {
                            await context.Server.SendMessageAsync(new JsonRpcError
                            {
                                Id = toolRequest.Id,
                                Error = new JsonRpcErrorDetail { Code = (int)McpErrorCode.InvalidParams, Message = "Invalid request parameters" },
                            }, cancellationToken).ConfigureAwait(false);
                            return;
                        }
                        if ((mutation || name is "pause_execution" or "quick_evaluate" or "get_modules" or "get_progress" or "get_loaded_sources" or "search_output" or "get_stop_context" or "get_exception_context")
                            && (invalidFields || rawArguments is not JsonObject objectArguments
                                || (mutation && !CanDeserializeMutationArguments(name, objectArguments, sessions.LegacyCompat))))
                        {
                            // A null legacy argument object means defaults; retain an invalid marker instead of executing them.
                            call["arguments"] = sessions.LegacyCompat ? new JsonObject { ["__invalid_legacy_arguments"] = true } : null;
                        }
                    }

                    if (!sessions.LegacyCompat || context.JsonRpcMessage is not JsonRpcRequest request ||
                        RequiredSelector(request.Method) is not { } selector ||
                        !ToolCatalog.IsReleasedEncoding(request.Context?.ProtocolVersion ?? context.Server.NegotiatedProtocolVersion))
                    {
                        await next(context, cancellationToken).ConfigureAwait(false);
                        return;
                    }

                    if (request.Params is not JsonObject fields || fields[selector]?.GetValueKind() != JsonValueKind.String ||
                        (request.Method == RequestMethods.PromptsGet && fields["arguments"] is not null and not JsonObject))
                    {
                        await context.Server.SendMessageAsync(InvalidRequestParameters(request.Id), cancellationToken).ConfigureAwait(false);
                        return;
                    }

                    try
                    {
                        await next(context, cancellationToken).ConfigureAwait(false);
                    }
                    catch (NativePrompts.InvalidPromptArgumentsException) when (request.Method == RequestMethods.PromptsGet)
                    {
                        await context.Server.SendMessageAsync(InvalidRequestParameters(request.Id), cancellationToken).ConfigureAwait(false);
                    }
                });
                filters.AddOutgoingFilter(next => async (context, cancellationToken) =>
                {
                    if (context.JsonRpcMessage is JsonRpcResponse { Result: JsonObject result }
                        && result.ContainsKey("supportedVersions")
                        && result.ContainsKey("capabilities"))
                    {
                        result["ttlMs"] = (long)CacheLifetime.TotalMilliseconds;
                        result["cacheScope"] = "public";
                    }

                    await next(context, cancellationToken).ConfigureAwait(false);
                });
            });

        if (sessions.LegacyCompat)
        {
            mcp.WithListPromptsHandler((_, _) => ValueTask.FromResult(NativePrompts.ListLegacyPrompts()))
                .WithGetPromptHandler((context, _) => ValueTask.FromResult(NativePrompts.GetLegacyPrompt(context.Params)));

            mcp.WithListResourcesHandler((_, _) => ValueTask.FromResult(new ListResourcesResult
            {
                Resources = [
                    new Resource
                    {
                        Name = "debug_output_resource", Uri = "debug://output", MimeType = "text/plain",
                        Description = "Debug console output (plain text).\n\n        Contains: stdout/stderr from debugged process.\n        Updates when: new output arrives.\n        ",
                    },
                    new Resource
                    {
                        Name = "debug_threads_resource", Uri = "debug://threads", MimeType = "application/json",
                        Description = "Current threads in the debugged process (JSON).\n\n        Contains: thread id and name for each active thread.\n        Updates when: process stops (breakpoint, step, pause).\n        ",
                    },
                    new Resource
                    {
                        Name = "debug_breakpoints_resource", Uri = "debug://breakpoints", MimeType = "application/json",
                        Description = "All active breakpoints (JSON).\n\n        Contains: file paths with line numbers, conditions, verified status.\n        Updates when: breakpoints added/removed/verified.\n        ",
                    },
                    new Resource
                    {
                        Name = "debug_state_resource", Uri = "debug://state", MimeType = "application/json",
                        Description = "Current debug session state (JSON).\n\n        Contains: status, stop_reason, threads, process info.\n        Updates when: session starts/stops, breakpoint hit, step completes.\n        ",
                    },
                ],
            }))
            .WithReadResourceHandler((context, cancellationToken) => sessions.ReadLegacyResourceAsync(context.Params.Uri, cancellationToken))
            .WithSubscribeToResourcesHandler((context, cancellationToken) => sessions.SubscribeLegacyResourceAsync(context.Server, context.Params.Uri, true, cancellationToken))
            .WithUnsubscribeFromResourcesHandler((context, cancellationToken) => sessions.SubscribeLegacyResourceAsync(context.Server, context.Params.Uri, false, cancellationToken));
        }

        return builder.Build();
    }

    private static string? RequiredSelector(string method) => method switch
    {
        RequestMethods.ToolsCall or RequestMethods.PromptsGet => "name",
        RequestMethods.ResourcesRead or RequestMethods.ResourcesSubscribe or RequestMethods.ResourcesUnsubscribe => "uri",
        _ => null,
    };

    // The SDK exception formatter only projects object-valued diagnostic data.
    private static JsonRpcError InvalidRequestParameters(RequestId id) => new()
    {
        Id = id,
        Error = new JsonRpcErrorDetail
        {
            Code = (int)McpErrorCode.InvalidParams,
            Message = "Invalid request parameters",
            Data = string.Empty,
        },
    };

    private static bool CanDeserializeMutationArguments(string tool, JsonObject arguments, bool legacyCompat)
    {
        try
        {
            foreach (var (name, value) in arguments)
            {
                if (name == "debugSessionId" || (tool == "set_variable" && name is ("inspectionContextId" or "name" or "value")))
                {
                    if (value is not JsonValue text || !text.TryGetValue<string>(out _)) return false;
                }
                else if (tool == "set_variable" && name == "variablesReference")
                {
                    if (value is not JsonValue reference || !reference.TryGetValue<int>(out _)) return false;
                }
                else if (legacyCompat && tool == "set_variable" && name == "variables_reference")
                {
                    if (value is not JsonValue reference || reference.GetValueKind() != JsonValueKind.Number) return false;
                }
                else if (tool == "configure_exceptions" && name == "filters")
                {
                    if (value is null) continue;
                    if (value is not JsonArray filters) return false;
                    foreach (var filter in filters)
                    {
                        if (filter is not JsonValue text || !text.TryGetValue<string>(out _)) return false;
                    }
                }
                else
                {
                    return false;
                }
            }
            return true;
        }
        catch (Exception exception) when (exception is ArgumentException or InvalidOperationException)
        {
            return false;
        }
    }

    private static bool TryReadCancelledRequestId(JsonNode? value, out RequestId requestId)
    {
        if (value is JsonValue stringValue && stringValue.TryGetValue<string>(out var stringId))
        {
            requestId = new RequestId(stringId);
            return true;
        }

        if (value is JsonValue numericValue && numericValue.TryGetValue<long>(out var numericId))
        {
            requestId = new RequestId(numericId);
            return true;
        }

        requestId = default;
        return false;
    }

    private static async Task RunUnixProcessGroupProxyAsync(
        string debuggerPath, string terminationControlHandle, string? adapterOutputHandle)
    {
        UnixProcessGroup.BecomeOwnProcessGroup();
        using var terminationControl = new System.IO.Pipes.AnonymousPipeClientStream(
            System.IO.Pipes.PipeDirection.In,
            terminationControlHandle);
        using var debugger = StartUnixGroupDebugger(debuggerPath, adapterOutputHandle);
        var debuggerExit = debugger.WaitForExitAsync();
        var terminationControlBuffer = new byte[1];
        var terminationRequested = terminationControl.ReadAsync(terminationControlBuffer).AsTask();
        if (await Task.WhenAny(debuggerExit, terminationRequested).ConfigureAwait(false) == terminationRequested)
        {
            if (await terminationRequested.ConfigureAwait(false) != 0)
            {
                await debuggerExit.ConfigureAwait(false);
            }

            UnixProcessGroup.TerminateOwnProcessGroup();
            return;
        }

        await debuggerExit.ConfigureAwait(false);
        await terminationRequested.ConfigureAwait(false);
        UnixProcessGroup.TerminateOwnProcessGroup();
    }

    private static Process StartUnixGroupDebugger(string debuggerPath, string? adapterOutputHandle)
    {
        var start = new ProcessStartInfo
        {
            FileName = debuggerPath,
            UseShellExecute = false,
            CreateNoWindow = true,
            ArgumentList = { "--interpreter=vscode" },
        };
        if (adapterOutputHandle is not null)
            UnixProcessGroup.AdoptAdapterStandardOutput(adapterOutputHandle);
        try
        {
            return Process.Start(start) ?? throw new InvalidOperationException($"Could not start debugger '{debuggerPath}'.");
        }
        finally
        {
            if (adapterOutputHandle is not null) UnixProcessGroup.ReleaseInheritedStandardOutput();
        }
    }

    private sealed partial class DebugSessionRegistry : IAsyncDisposable
    {
        private const string StartDebug = "start_debug";
        private const string AttachDebug = "attach_debug";
        private const string GetDebugState = "get_debug_state";
        private const string DebuggeeActivity = "debuggee_activity";
        private const string StopDebug = "stop_debug";
        private const string CleanupProcesses = "cleanup_processes";
        private const string RestartDebug = "restart_debug";
        private const string TerminateDebug = "terminate_debug";
        private const string GetThreads = "get_threads";
        private const string GetCallStack = "get_call_stack";
        private const string GetScopes = "get_scopes";
        private const string GetStepInTargets = "get_step_in_targets";
        private const string GetVariables = "get_variables";
        private const string EvaluateExpression = "evaluate_expression";
        private const string QuickEvaluate = "quick_evaluate";
        private const string SetVariable = "set_variable";
        private const string ApplyCodeChange = "apply_code_change";
        private const string GetExceptionInfo = "get_exception_info";
        private const string GetStopContext = "get_stop_context";
        private const string GetExceptionContext = "get_exception_context";
        private const string GetModules = "get_modules";
        private const string GetProgress = "get_progress";
        private const string GetLoadedSources = "get_loaded_sources";
        private const string ReadMemory = "read_memory";
        private const string WriteMemory = "write_memory";
        private const string Disassemble = "disassemble";
        private const string GetLocations = "get_locations";
        private const string GetOutput = "get_output";
        private const string GetOutputTail = "get_output_tail";
        private const string GetBuildDiagnostics = "get_build_diagnostics";
        private const string VerifyDebugFreshness = "verify_debug_freshness";
        private const string InspectLaunchCompatibility = "inspect_debug_launch_compatibility";
        private const string RuntimeSmokeValidatePlan = "runtime_smoke_validate_plan";
        private const string RunRuntimeSmoke = "run_runtime_smoke";
        private const string SearchOutput = "search_output";
        private const string StepOver = "step_over";
        private const string StepInto = "step_into";
        private const string StepOut = "step_out";
        private const string ContinueExecution = "continue_execution";
        private const string PauseExecution = "pause_execution";
        private const string AddBreakpoint = "add_breakpoint";
        private const string RemoveBreakpoint = "remove_breakpoint";
        private const string AddFunctionBreakpoint = "add_function_breakpoint";
        private const string RemoveFunctionBreakpoint = "remove_function_breakpoint";
        private const string ListBreakpoints = "list_breakpoints";
        private const string ClearBreakpoints = "clear_breakpoints";
        private const string HygienePreflight = "debug_hygiene_preflight";
        private const string AddTracepoint = "add_tracepoint";
        private const string RemoveTracepoint = "remove_tracepoint";
        private const string GroupCreate = "instrumentation_group_create";
        private const string GroupInspect = "instrumentation_group_inspect";
        private const string GroupClear = "instrumentation_group_clear";
        private const string GetTraceLog = "get_trace_log";
        private const string ClearTraceLog = "clear_trace_log";
        private const string MarkTraceCursor = "mark_trace_cursor";
        private const string GetTraceDelta = "get_trace_delta";
        private const string ConfigureExceptions = "configure_exceptions";
        private const string UiInvoke = "ui_invoke";
        private const string UiInvokeObserved = "ui_invoke_observed";
        private const string UiGetWindowTree = "ui_get_window_tree";
        private const string InputRequestId = "start_debug_program";
        private static readonly TimeSpan InitializeTimeout = TimeSpan.FromSeconds(10);
        private static readonly TimeSpan RequestTimeout = TimeSpan.FromSeconds(30);
        private static readonly TimeSpan StopTimeout = TimeSpan.FromSeconds(1);
        private const int MaximumSerializedThreadsBytes = 256 * 1024;
        private const int MaximumSerializedInspectionBytes = 256 * 1024;
        private const int MaximumBreakpointCount = 256;
        private readonly Dictionary<string, UtilitySnapshot> _utilitySnapshots = new(StringComparer.Ordinal);
        private readonly Queue<string> _utilitySnapshotOrder = new();
        private sealed record UtilitySnapshot(string Name, double Timestamp, string Frame, Dictionary<string, (string Value, string Type)> Variables);

        private readonly ConcurrentDictionary<string, NetCoreDbgSession> _sessions = new(StringComparer.Ordinal);
        private readonly ConcurrentDictionary<string, SessionSlot> _slots = new(StringComparer.Ordinal);
        private readonly object _lifetimeGate = new();
        private readonly Dictionary<string, OutputLifetime> _outputs = new(StringComparer.Ordinal);
        private readonly Dictionary<string, (SessionSlot Slot, OutputLifetime Output, NetCoreDbgSession Session)> _ownedSlots = new(StringComparer.Ordinal);
        private int _starts;
        private TaskCompletionSource<bool>? _startsDrained;
        private Exception? _startCleanupFailure;
        private readonly record struct CleanupAuthority(bool IsLegacy, string? MuxId);
        private sealed class PendingStartupResource(Func<Task> release)
        {
            private readonly SemaphoreSlim _gate = new(1, 1);
            private bool _cleaned;
            internal async Task CleanupAsync()
            {
                await _gate.WaitAsync().ConfigureAwait(false);
                try
                {
                    if (_cleaned) return;
                    await release().ConfigureAwait(false);
                    _cleaned = true;
                }
                finally { _gate.Release(); }
            }
        }
        private readonly List<PendingStartupResource> _failedStartupResources = [];
        private readonly Dictionary<PendingStartupResource, CleanupAuthority> _failedStartupResourceAuthorities = [];
        private readonly List<NetCoreDbgSession.FailedConstructedLaunchOwner> _failedConstructedOwners = [];
        private readonly Dictionary<NetCoreDbgSession.FailedConstructedLaunchOwner, CleanupAuthority> _failedConstructedAuthorities = [];
        private readonly List<NetCoreDbgSession> _failedStartOwners = [];
        private readonly Dictionary<NetCoreDbgSession, CleanupAuthority> _failedStartAuthorities = [];
        private readonly Dictionary<NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchOwner, CleanupAuthority> _failedLaunchAuthorities = [];
        private readonly List<NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchOwner> _failedLaunchOwners = [];
        private bool HasUnconfirmedStartCleanup => _startCleanupFailure is not null || _failedStartOwners.Count != 0 || _failedLaunchOwners.Count != 0 || _failedStartupResources.Count != 0 || _failedConstructedOwners.Count != 0;
        private readonly CancellationTokenSource _startShutdown = new();
        private readonly CancellationTokenSource _provisionShutdown = new();
        private List<(CancellationToken Token, CancellationTokenRegistration Registration)>? _startShutdownRegistrations;
        private bool _startShutdownDisposed;
        private Task? _shutdownTask;
        private bool _shutdownRequested;
        private bool _buildActive;
        private bool _buildCleanupUnconfirmed;
        private LegacyBuildSnapshot? _legacyBuildSnapshot;
        private string? _legacyBuildUnavailable;
        private readonly ConcurrentDictionary<RequestId, CancellationTokenSource> _stepOverRequests = new();
        private readonly ConcurrentDictionary<RequestId, CancellationTokenSource> _uiInvokeRequests = new();
        private readonly ConcurrentDictionary<string, NativeSceneSessionBinding> _nativeSceneBindings = new(StringComparer.Ordinal);
        private readonly string? _debuggerPath;
        private readonly Func<CancellationToken, Task<string?>> _legacyDebuggerProvisioner;
        private readonly Action<string> _provisionDiagnostic = static message => Console.Error.WriteLine(message);
        private readonly string? _bridgePath;
        private readonly string? _artifactRoot;
        private readonly Func<NetCoreDbgSession, bool> _isUsable;
        private readonly Func<NetCoreDbgSession, ValueTask> _dispose;
        private readonly Action? _failedStartCleanupCompleted;
        private readonly Action<object>? _jobObservationForTest;
        private readonly Action<object>? _beforeAttachInitializeForTest;
        private readonly Action<object>? _beforePublishForTest;
        private readonly Action? _beforeLaunchMetadataForTest;
        private readonly TimeProvider _launchMetadataClock = TimeProvider.System;
        private int _legacyLaunchMetadataRunning;
        private readonly Action<string, IntPtr, IntPtr>? _launchPhaseForTest;
        private readonly Func<IntPtr, IntPtr, bool>? _launchTerminateForTest;
        private readonly Func<IntPtr, uint, uint>? _launchWaitForTest;
        internal bool LegacyCompat { get; init; }
        internal ILogger? LegacyTraceDiagnostics { get; init; }
        private readonly SemaphoreSlim _legacyGate = new(1, 1);
        private readonly LegacyOutputEvidence _legacyOutputEvidence = new();
        private readonly LegacyRuntimeSmokeFacade _legacySmoke = new();
        private readonly SemaphoreSlim _legacyLifecycle = new(1, 1);
        private readonly SemaphoreSlim _legacyBreakpointGate = new(1, 1);
        // Identity survives option changes; incarnation fences observations from earlier revisions.
        private readonly List<(string File, int Line, long Incarnation, long Identity, string? Condition, string? HitCondition)> _legacyBreakpoints = [];
        private sealed class LegacyGroupBreakpoint(string file, int line, string? condition, string? hitCondition, long incarnation, long identity)
        {
            internal string File { get; } = file;
            internal int Line { get; } = line;
            internal string? Condition { get; } = condition;
            internal string? HitCondition { get; } = hitCondition;
            internal long Incarnation { get; } = incarnation;
            internal long Identity { get; } = identity;
            internal long ObservedIncarnation { get; set; }
            internal bool Verified { get; set; }
            internal int? DapLine { get; set; }
            internal int? Id { get; set; }
        }
        private sealed class LegacyInstrumentationGroup(string name)
        {
            internal string Name { get; } = name;
            internal List<LegacyGroupBreakpoint> Breakpoints { get; } = [];
            internal List<LegacyTracepoint> Tracepoints { get; } = [];
        }
        private readonly Dictionary<string, LegacyInstrumentationGroup> _legacyGroups = new(StringComparer.Ordinal);
        private sealed class LegacyTracepoint(string id, string file, int line, string expression, long incarnation, long identity)
        {
            internal string Id { get; } = id;
            internal string File { get; } = file;
            internal int Line { get; } = line;
            internal string Expression { get; } = expression;
            internal long Incarnation { get; } = incarnation;
            internal long Identity { get; } = identity;
            internal long ObservedIncarnation { get; private set; }
            internal int? DapLine { get; private set; }
            internal int? BreakpointId { get; private set; }
            internal bool Verified { get; private set; }
            internal long BindingVersion { get; private set; }
            internal bool Armed { get; private set; } = true;
            internal long HitCount { get; set; }
            internal string? Caller { get; set; }
            internal LegacySmokeTraceHits SmokeHits { get; set; }
            internal double LastHit { get; set; } = double.NegativeInfinity;

            internal void Disarm()
            {
                Armed = false;
                ResetObservation();
            }

            internal void ResetObservation() => SetObservation(0, false, null, null);

            internal void SetObservation(long incarnation, bool verified, int? dapLine, int? breakpointId)
            {
                if ((ObservedIncarnation, Verified, DapLine, BreakpointId) != (incarnation, verified, dapLine, breakpointId))
                    BindingVersion++;
                (ObservedIncarnation, Verified, DapLine, BreakpointId) = (incarnation, verified, dapLine, breakpointId);
            }

            internal LegacyTraceHitScope HitScope(long generation, string? owner) =>
                new(generation, owner, ObservedIncarnation, BindingVersion);
        }
        private readonly record struct LegacyTraceHitScope(long Generation, string? ExecutionOwner, long PhysicalIncarnation, long BindingVersion);

        private readonly record struct LegacySmokeTraceHits(LegacyTraceHitScope? Scope, long Pending,
            long Recorded, LegacyRuntimeSmokeTraceHit Failure)
        {
            internal LegacyRuntimeSmokeTraceHit Outcome => Failure != LegacyRuntimeSmokeTraceHit.None ? Failure
                : Pending != 0 ? LegacyRuntimeSmokeTraceHit.Pending
                : Recorded != 0 ? LegacyRuntimeSmokeTraceHit.Recorded : LegacyRuntimeSmokeTraceHit.None;
        }

        private enum LegacyTraceAttemptState { Pending, Recorded, Abandoned, Unknown }

        private sealed class LegacyTraceAttempt(LegacyTracepoint point, LegacyTraceHitScope? scope)
        {
            internal LegacyTracepoint Point { get; } = point;
            internal LegacyTraceHitScope? Scope { get; } = scope;
            internal string? Value { get; set; }
            internal LegacyRuntimeSmokeTraceHit Failure { get; set; }
            internal LegacyTraceAttemptState State { get; private set; }

            internal void Finish(LegacyTraceAttemptState state)
            {
                if (State != LegacyTraceAttemptState.Pending) return;
                State = state;
                if (Scope is null || state == LegacyTraceAttemptState.Unknown || Point.SmokeHits.Scope != Scope) return;
                var hits = Point.SmokeHits;
                Point.SmokeHits = state == LegacyTraceAttemptState.Recorded
                    ? hits with { Pending = hits.Pending - 1, Recorded = hits.Recorded + 1,
                        Failure = hits.Failure == LegacyRuntimeSmokeTraceHit.ExpressionFailed || Failure == LegacyRuntimeSmokeTraceHit.None
                            ? hits.Failure : Failure }
                    : hits with { Pending = hits.Pending - 1 };
            }
        }

        private sealed record LegacyTraceEntry(string file, int line, string expression, string value, int thread_id, string tracepoint_id)
        {
            public double timestamp { get; private set; }
            internal string? Caller { get; init; }
            internal LegacyTraceHitScope? SmokeScope { get; init; }
            internal LegacyRuntimeSmokeTraceHit SmokeFailure { get; init; }
            internal long DebuggerGeneration { get; init; }
            internal long Sequence { get; init; }

            internal void MarkPublished() => timestamp = (double)Stopwatch.GetTimestamp() / Stopwatch.Frequency;
        }
        private readonly List<LegacyTracepoint> _legacyTracepoints = [];
        private readonly Queue<LegacyTraceEntry> _legacyTraceLog = new();
        private long _legacyTraceCounter;
        private long _legacyTraceAppendCount;
        private long _legacyTraceDropCount;
        private bool _legacyTraceManagerCreated;
        private long _legacyTraceRevision;
        private string? _legacyTraceLastContext;
        private bool _legacyTracePauseVeto;
        private long _legacyTracePauseRevision;
        private TaskCompletionSource<bool>? _legacyTraceResumePending;
        private readonly List<LegacyFunctionBreakpoint> _legacyFunctionBreakpoints = [];
        private long _legacyBreakpointIncarnation;
        private readonly Dictionary<long, LegacyBreakpointObservation> _legacyBreakpointObservations = [];
        private bool _legacyBreakpointObservationsIncomplete;
        private NetCoreDbgSession? _legacyBreakpointObserverSession;
        private readonly StringComparer _legacyBreakpointPathComparer = OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal;
        private readonly HashSet<string> _legacyUnconfirmedBreakpointFiles = new(OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal);
        private readonly HashSet<string> _legacyGroupUnconfirmedFiles = new(OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal);
        private bool _legacyUnconfirmedBreakpointOverflow;
        private string? _legacyBreakpointSessionId;
        private long _legacySessionGeneration;
        private bool _legacyStarting;
        private bool _legacySessionStopActive;
        private bool _legacyDrainingSmoke;
        private (Func<Task> BeforeV1Cleanup, Action DrainPending)? _legacySmokeTestSynchronization = null;
        private bool _legacyStopping => _legacySessionStopActive || _legacyDrainingSmoke;
        private bool _legacyHasOwner;
        private int _legacyCompositeEvaluations;
        private string? _legacySessionId;
        private NetCoreDbgSession? _legacyAttachSession;
        private SessionSlot? _legacyAttachSlot;
        private bool _legacyAttachClosing;
        private Dictionary<string, JsonElement>? _legacyLaunchConfig;
        private LegacyResolvedLaunch? _legacyResolvedLaunch;
        private sealed record LegacyResolvedLaunch(string ProjectRoot, string Program, DapLaunchProfileResult Profile, string? AppType, string? Warning);
        private string? _legacyOwner;
        private long _legacyOwnerActivity;
        private string? _legacyInspectionSessionId;
        private string? _legacyInspectionContextId;
        private string? _legacyInspectionMuxId;
        private int? _legacyCurrentFrameId;
        private int? _legacyInspectionThreadId;
        private long _legacyInspectionRevision;
        private long _legacyInitialInspectionRevision;
        private readonly LegacyResourceOwner _legacyResources = new();

        private sealed class LegacyResourceOwner
        {
            private readonly object _gate = new();
            private readonly SemaphoreSlim _sendGate = new(1, 1);
            private readonly HashSet<string> _subscriptions = new(StringComparer.Ordinal);
            private McpServer? _server;
            private Generation? _current;
            private int _carry;
            private bool _dispatching;
            private bool _closed;
            private bool _breakpointBatch;

            internal sealed class Generation(LegacyResourceOwner owner)
            {
                internal int Pending;
                internal bool Published;
                internal int InFlight;
                internal string? SessionId;
                internal void Observe(string eventName) => owner.Signal(this, eventName == "state" ? 8 : eventName == "output" ? 1 : eventName == "breakpoint" ? 4 : 2);
            }

            internal Generation Begin()
            {
                lock (_gate)
                {
                    if (_current is { } previous) _carry |= previous.Pending | previous.InFlight;
                    var generation = new Generation(this);
                    _current = generation;
                    return generation;
                }
            }

            internal void Discard(Generation generation)
            {
                lock (_gate)
                {
                    if (_closed || !ReferenceEquals(_current, generation)) return;
                    var idle = new Generation(this) { Published = true, Pending = _carry };
                    _carry = 0;
                    _current = idle;
                    Schedule();
                }
            }

            internal void Publish(Generation generation, string? sessionId = null)
            {
                lock (_gate)
                {
                    if (!ReferenceEquals(_current, generation) || _closed) return;
                    generation.SessionId = sessionId;
                    generation.Pending |= _carry;
                    _carry = 0;
                    generation.Published = true;
                    if (_subscriptions.Contains("debug://threads")) generation.Pending |= 2;
                    if (_subscriptions.Contains("debug://state")) generation.Pending |= 8;
                    Schedule();
                }
            }

            internal void PublishIdleReset()
            {
                var idle = Begin();
                idle.Observe("output");
                Publish(idle);
            }

            internal void SignalSession(string sessionId, string name)
            {
                lock (_gate)
                {
                    if (_current is { Published: true } current && StringComparer.Ordinal.Equals(current.SessionId, sessionId))
                        SignalLocked(current, name == "state" ? 8 : name == "output" ? 1 : name == "breakpoint" ? 4 : 2);
                }
            }

            internal void BeginBreakpointBatch()
            {
                lock (_gate) _breakpointBatch = true;
            }

            internal void EndBreakpointBatch()
            {
                lock (_gate)
                {
                    _breakpointBatch = false;
                    if (!_closed && _current is { Published: true } current && (current.Pending & 4) != 0)
                        Schedule();
                }
            }

            private int DispatchablePending(Generation generation) =>
                _breakpointBatch ? generation.Pending & ~4 : generation.Pending;

            internal void SignalBreakpoints()
            {
                lock (_gate)
                {
                    if (_closed) return;
                    _current ??= new Generation(this) { Published = true };
                    SignalLocked(_current, 4);
                }
            }

            private void Signal(Generation generation, int bits)
            {
                lock (_gate) SignalLocked(generation, bits);
            }

            private void SignalLocked(Generation generation, int bits)
            {
                if (_closed || !ReferenceEquals(_current, generation)) return;
                var uri = bits == 1 ? "debug://output" : bits == 2 ? "debug://threads" : bits == 4 ? "debug://breakpoints" : "debug://state";
                if (!_subscriptions.Contains(uri)) return;
                generation.Pending |= bits;
                if (generation.Published && DispatchablePending(generation) != 0) Schedule();
            }

            private void Schedule()
            {
                if (_dispatching) return;
                _dispatching = true;
                _ = Task.Run(DispatchAsync);
            }

            private async Task DispatchAsync()
            {
                while (true)
                {
                    await _sendGate.WaitAsync().ConfigureAwait(false);
                    try
                    {
                        McpServer? server;
                        string? uri;
                        Generation generation;
                        int bit;
                        lock (_gate)
                        {
                            var current = _current;
                            var pending = !_closed && current is { Published: true } ? DispatchablePending(current) : 0;
                            if (current is null || pending == 0)
                            {
                                _dispatching = false;
                                return;
                            }
                            generation = current;
                            bit = (pending & 1) != 0 ? 1 : (pending & 2) != 0 ? 2 : (pending & 4) != 0 ? 4 : 8;
                            generation.Pending &= ~bit;
                            uri = bit == 1 ? "debug://output" : bit == 2 ? "debug://threads" : bit == 4 ? "debug://breakpoints" : "debug://state";
                            server = _subscriptions.Contains(uri) ? _server : null;
                            generation.InFlight = server is null ? 0 : bit;
                        }
                        if (server is not null)
                        {
                            try
                            {
                                await server.SendNotificationAsync(NotificationMethods.ResourceUpdatedNotification, new ResourceUpdatedNotificationParams { Uri = uri }, cancellationToken: CancellationToken.None).ConfigureAwait(false);
                            }
                            catch (Exception) { }
                            finally { lock (_gate) generation.InFlight = 0; }
                        }
                    }
                    finally { _sendGate.Release(); }
                }
            }

            internal async ValueTask<EmptyResult> SubscribeAsync(McpServer server, string uri, bool subscribe, CancellationToken cancellationToken)
            {
                if (uri is not ("debug://output" or "debug://threads" or "debug://breakpoints" or "debug://state"))
                {
                    if (!subscribe) return new EmptyResult(); // Removing a subscription that never existed is idempotent.
                    throw new McpProtocolException($"Unknown resource: {uri}", McpErrorCode.InvalidParams);
                }
                if (!await _sendGate.WaitAsync(TimeSpan.FromSeconds(2), cancellationToken).ConfigureAwait(false))
                    throw new McpProtocolException("Resource notification delivery is busy.", McpErrorCode.InvalidRequest);
                try
                {
                    lock (_gate)
                    {
                        if (_closed)
                            throw new McpProtocolException("Resource connection unavailable.", McpErrorCode.InvalidRequest);
                        _server = server;
                        if (subscribe) _subscriptions.Add(uri);
                        else
                        {
                            _subscriptions.Remove(uri);
                            var bit = uri == "debug://output" ? 1 : uri == "debug://threads" ? 2 : uri == "debug://breakpoints" ? 4 : 8;
                            _carry &= ~bit;
                            if (_current is { } current) current.Pending &= ~bit;
                        }
                    }
                    return new EmptyResult();
                }
                finally { _sendGate.Release(); }
            }

            internal Generation? Retire()
            {
                Generation? previous;
                lock (_gate)
                {
                    previous = _current;
                    if (previous is not null) _carry |= previous.Pending | previous.InFlight;
                    _current = null;
                }
                return previous;
            }

            internal void Restore(Generation? generation)
            {
                if (generation is null) return;
                lock (_gate)
                {
                    if (_closed || _current is not null) return;
                    generation.Pending |= _carry;
                    _carry = 0;
                    _current = generation;
                    SignalLocked(generation, 1);
                    if (generation.Published && generation.Pending != 0) Schedule();
                    SignalLocked(generation, 2);
                    SignalLocked(generation, 8);
                }
            }

            internal Task CloseAsync()
            {
                lock (_gate) { _closed = true; _current = null; _carry = 0; _subscriptions.Clear(); _server = null; }
                return Task.CompletedTask;
            }
        }

        internal ValueTask<EmptyResult> SubscribeLegacyResourceAsync(McpServer server, string uri, bool subscribe, CancellationToken cancellationToken) =>
            _legacyResources.SubscribeAsync(server, uri, subscribe, cancellationToken);

        internal Task CloseLegacyResourcesAsync() => _legacyResources.CloseAsync();

        internal async ValueTask<ReadResourceResult> ReadLegacyResourceAsync(string uri, CancellationToken cancellationToken)
        {
            if (uri is not ("debug://output" or "debug://threads" or "debug://breakpoints" or "debug://state"))
                throw new McpProtocolException($"Unknown resource: {uri}", McpErrorCode.InvalidParams);
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            string? sessionId;
            try
            {
                if (uri == "debug://state")
                {
                    var text = SerializeLegacyResourceState();
                    return new ReadResourceResult { Contents = [new TextResourceContents { Uri = uri, MimeType = "application/json", Text = text }] };
                }
                if (uri == "debug://breakpoints")
                {
                    var snapshot = WithLegacyBreakpointState(() =>
                    {
                        if (!LegacyBreakpointObservationsComplete())
                            throw new McpProtocolException("Breakpoint observations are unavailable; requested breakpoints are retained.", McpErrorCode.InvalidRequest);
                        return LegacyBreakpointSnapshot(null, includeHits: false);
                    });
                    return new ReadResourceResult { Contents = [new TextResourceContents { Uri = uri, MimeType = "application/json", Text = JsonSerializer.Serialize(snapshot) }] };
                }
                sessionId = _legacySessionId;
                if (sessionId is null)
                {
                    // The installed legacy server returns code 0 for this idle resource read (not an invalid request).
                    if (uri == "debug://threads") throw new McpProtocolException("Error reading resource debug://threads: DAP client not running", (McpErrorCode)0);
                    return new ReadResourceResult { Contents = [new TextResourceContents { Uri = uri, MimeType = "text/plain", Text = string.Empty }] };
                }
            }
            finally { _legacyGate.Release(); }
            var request = LegacyRequest(uri == "debug://output" ? GetOutput : GetThreads, sessionId, null);
            var result = uri == "debug://output"
                ? await GetOutputAsync(request, cancellationToken).ConfigureAwait(false)
                : await GetThreadsAsync(request, cancellationToken).ConfigureAwait(false);
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            try
            {
                if (_legacySessionId != sessionId || _legacyStopping)
                    throw new McpProtocolException("Debug session changed before resource read completed.", McpErrorCode.InvalidRequest);
                if (result.IsError == true || result.StructuredContent is not { } content)
                    throw new McpProtocolException("Resource read failed.", McpErrorCode.InvalidRequest);
                var text = uri == "debug://output" ? content.GetProperty("output").GetString()! : content.GetProperty("threads").GetRawText();
                return new ReadResourceResult { Contents = [new TextResourceContents { Uri = uri, MimeType = uri == "debug://output" ? "text/plain" : "application/json", Text = text }] };
            }
            finally { _legacyGate.Release(); }
        }

        private (object Data, string State) CreateLegacyResourceState()
        {
            if (_legacyStarting || _legacyStopping)
                throw new McpProtocolException("Debug session transition is in progress.", McpErrorCode.InvalidRequest);
            var idle = _legacySessionId is null;
            lock (_lifetimeGate)
            {
                if (HasUnconfirmedStartCleanup)
                    throw new McpProtocolException("Debug session cleanup is unconfirmed.", McpErrorCode.InvalidRequest);
            }
            NetCoreDbgSession? session = null;
            if (!idle && (!_sessions.TryGetValue(_legacySessionId!, out session) || !_isUsable(session)))
                throw new McpProtocolException("Debug session state is unavailable.", McpErrorCode.InvalidRequest);

            var state = idle ? default : session!.GetLegacyResourceState();
            if (!idle && !state.Complete)
                throw new McpProtocolException("Loaded source state is incomplete.", McpErrorCode.InvalidRequest);
            if (!idle && !state.DetailsComplete)
                throw new McpProtocolException("Debug event details are incomplete.", McpErrorCode.InvalidRequest);
            JsonNode modules = new JsonArray();
            var progress = new JsonObject();
            if (!idle)
            {
                var moduleSnapshot = session!.GetRuntimeInventory(true, MaximumSerializedInspectionBytes);
                var progressSnapshot = session.GetRuntimeInventory(false, MaximumSerializedInspectionBytes);
                if (moduleSnapshot.Status != DapRuntimeInventoryStatus.Success || progressSnapshot.Status != DapRuntimeInventoryStatus.Success)
                    throw new McpProtocolException("Runtime inventory state is unavailable or too large.", McpErrorCode.InvalidRequest);
                modules = JsonNode.Parse(moduleSnapshot.SerializedContent!)!["modules"]!.DeepClone();
                foreach (var entry in JsonNode.Parse(progressSnapshot.SerializedContent!)!["progress"]!.AsArray())
                {
                    var item = entry!.DeepClone().AsObject();
                    var id = item["progressId"]!.GetValue<string>();
                    item["progress_id"] = id;
                    item["started_at"] = item["startedAt"]!.DeepClone();
                    progress[id] = item;
                }
            }
            var lifecycle = idle ? (State: "idle", ThreadId: (int?)null, Reason: (string?)null, ExitCode: (int?)null)
                : ProjectLegacyState(state.State);
            var execution = lifecycle.State == "stopped" ? lifecycle.Reason switch
            {
                "breakpoint" or "function breakpoint" or "data breakpoint" or "entry" => "stopped-at-breakpoint",
                "exception" => "stopped-at-exception",
                "step" => "stepping",
                "pause" => "stopped-at-pause",
                _ => "stopped-other",
            } : lifecycle.State;
            var frame = !idle && _legacyInspectionSessionId == _legacySessionId && _legacyInspectionContextId is { } context
                && session!.CaptureInspectionState(context) is not null ? _legacyCurrentFrameId : state.ExecutionFrameId;
            var threads = idle ? Array.Empty<DapThread>() : state.Threads ?? Array.Empty<DapThread>();
            var debuggeePid = idle ? null : state.ProcessId;
            var debuggeeAlive = LegacyAliveness(lifecycle.State, debuggeePid);
            var payload = new
            {
                state = lifecycle.State,
                execState = execution,
                currentThreadId = lifecycle.ThreadId,
                stopReason = lifecycle.Reason,
                threads,
                threadCount = threads.Length,
                currentFrameId = frame,
                exitCode = lifecycle.ExitCode,
                exceptionInfo = idle ? null : state.ExceptionInfo,
                processId = idle ? null : state.ProcessId,
                processName = idle ? null : state.ProcessName,
                debuggeePid,
                debuggeeAlive,
                lastResumeAt = idle ? null : state.LastResumeAt,
                lastStopAt = idle ? null : state.LastStopAt,
                modules,
                loadedSources = idle ? new Dictionary<string, DapLoadedSource>() : state.Sources,
                activeProgress = progress,
                stopDescription = idle ? null : state.Description,
                stopText = idle ? null : state.Text,
                lastInvalidation = idle ? null : state.Invalidation,
                lastMemoryEvent = idle ? null : state.MemoryEvent,
            };
            return (payload, lifecycle.State);
        }

        private string SerializeLegacyResourceState()
        {
            var serialized = JsonSerializer.Serialize(CreateLegacyResourceState().Data);
            if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                throw new McpProtocolException("Debug state resource is too large.", McpErrorCode.InvalidRequest);
            return serialized;
        }

        internal async ValueTask<CallToolResult> CallLegacySearchAsync(
            NativeCodeSearch search, RequestContext<CallToolRequestParams> context, CancellationToken cancellationToken)
        {
            var result = await search.CallAsync(context, cancellationToken).ConfigureAwait(false);
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            try
            {
                var state = LegacySnapshot().State;
                string[] actions = ["find_code_symbol", "find_code_references", "get_source_context", "search_source"];
                var content = result.StructuredContent!.Value;
                if (result.IsError == true)
                {
                    var error = content.GetProperty("error").GetString()!;
                    return Result(new { error, state, next_actions = actions, message = $"Error: {error}. Try one of the suggested next_actions." }, false);
                }
                var message = LegacyStateMessage(state);
                return Result(new { state, next_actions = actions, message, data = content.GetProperty("data") }, false);
            }
            finally { _legacyGate.Release(); }
        }

        internal async ValueTask<CallToolResult> CallLegacyAsync(RequestContext<CallToolRequestParams> context, CancellationToken cancellationToken)
        {
            string? scopedExpiryWarning = null;
            var result = await CallLegacyCoreAsync(context, cancellationToken, warning => scopedExpiryWarning = warning).ConfigureAwait(false);
            if (scopedExpiryWarning is null) return result;
            if (result.StructuredContent is { ValueKind: JsonValueKind.Object } structured)
                return structured.TryGetProperty("modifier_cleanup_warning", out _) ? result : WithHeldModifierRetirementWarning(result, scopedExpiryWarning);
            result.Content = [.. result.Content, new TextContentBlock { Text = scopedExpiryWarning }];
            return result;
        }

        private async ValueTask<CallToolResult> CallLegacyCoreAsync(RequestContext<CallToolRequestParams> context,
            CancellationToken cancellationToken, Action<string?> recordScopedExpiryWarning)
        {
            var name = context.Params.Name;
            var providerWrite = name == "ui_text" && context.Params.Arguments is { } input &&
                input.TryGetValue("action", out var textAction) && textAction.ValueKind == JsonValueKind.String && textAction.GetString() == "set_text";
            if (name is not (StartDebug or AttachDebug or GetDebugState or GetThreads or GetCallStack or StepOver or StepInto or StepOut
                or PauseExecution or ContinueExecution or StopDebug or CleanupProcesses or RestartDebug or TerminateDebug or GetOutput or GetOutputTail or GetBuildDiagnostics or SearchOutput or DebuggeeActivity or VerifyDebugFreshness or "output_checkpoint" or "output_assert_since"
                or AddBreakpoint or RemoveBreakpoint or AddFunctionBreakpoint or RemoveFunctionBreakpoint or ListBreakpoints or ClearBreakpoints or HygienePreflight or AddTracepoint or RemoveTracepoint or GroupCreate or GroupInspect or GroupClear or GetTraceLog or ClearTraceLog or MarkTraceCursor or GetTraceDelta or GetScopes or GetVariables or EvaluateExpression or QuickEvaluate
                or SetVariable or ApplyCodeChange or ConfigureExceptions or GetExceptionInfo or GetStopContext or GetExceptionContext or GetModules or GetProgress or GetLoadedSources or GetStepInTargets or ReadMemory or WriteMemory or Disassemble or GetLocations or InspectLaunchCompatibility or RuntimeSmokeValidatePlan or RunRuntimeSmoke
                or "create_snapshot" or "list_snapshots" or "diff_snapshots" or "analyze_collection" or "summarize_object") && !IsLegacyWpfTool(name) && !LegacyRuntimeSmokeFacade.IsTool(name))
                return UnknownTool(name);
            var arguments = ToolCatalog.LegacyArguments(name, context.Params.Arguments);
            string? encRoot = null;
            string? encFile = null;
            List<LegacyEncEdit>? encEdits = null;
            if (name == ApplyCodeChange)
            {
                if (!TryReadLegacyEncArguments(arguments, out encFile, out encEdits))
                    return LegacyError("Invalid source file or edits.");
                encRoot = await ProjectRootResolver.ResolveAsync(context.Server, cancellationToken,
                    requestProtocolVersion: context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                if (encRoot is null) return LegacyError("Project root is unavailable.");
            }
            var cleanupRequested = name == CleanupProcesses;
            var cleanupForce = false;
            LegacyCleanupSnapshot? cleanupObservations = null;
            if (cleanupRequested)
            {
                if (arguments.Keys.Any(static key => key != "force") ||
                    (arguments.TryGetValue("force", out var force) && force.ValueKind is not (JsonValueKind.True or JsonValueKind.False)))
                    return LegacyError("Unsupported or invalid argument.", "unknown");
                cleanupForce = arguments.TryGetValue("force", out force) && force.ValueKind == JsonValueKind.True;
                if (cleanupForce) { name = StopDebug; arguments.Clear(); }
            }
            string? breakpointFile = null;
            var breakpointSourceValid = false;
            long breakpointGeneration = 0;
            if (name is StartDebug or AttachDebug)
            {
                await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                try
                {
                    if (_legacyBreakpointSessionId is not null)
                        return LegacyError("A breakpoint update is still settling.");
                }
                finally { _legacyGate.Release(); }
            }
            if (name is AddBreakpoint or RemoveBreakpoint or AddFunctionBreakpoint or RemoveFunctionBreakpoint or ListBreakpoints or ClearBreakpoints or HygienePreflight or AddTracepoint or RemoveTracepoint)
            {
                await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                try
                {
                    if (_legacyStarting) return LegacyError("A debug session is starting.");
                    if (_legacyStopping) return LegacyError("A debug session is stopping.");
                    if (_legacySessionId is null && _legacyBreakpointSessionId is not null)
                        return LegacyError("A breakpoint update is still settling.");
                    breakpointGeneration = _legacySessionGeneration;
                }
                finally { _legacyGate.Release(); }
                if (arguments.TryGetValue("file", out var source) && source.ValueKind == JsonValueKind.String
                    && !string.IsNullOrWhiteSpace(source.GetString()))
                    breakpointSourceValid = NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(source.GetString()!, out breakpointFile, requireExistingFile: name is AddBreakpoint or AddTracepoint);
                else if (name is (ListBreakpoints or ClearBreakpoints or HygienePreflight) && (!arguments.ContainsKey("file") || source.ValueKind == JsonValueKind.Null || (source.ValueKind == JsonValueKind.String && source.GetString() == string.Empty)))
                    breakpointSourceValid = true;
                cancellationToken.ThrowIfCancellationRequested();
            }
            string? hygieneValidationError = null;
            if (name == HygienePreflight && arguments.TryGetValue("file", out var hygieneFile)
                && hygieneFile.ValueKind == JsonValueKind.String && !string.IsNullOrEmpty(hygieneFile.GetString()))
            {
                var root = await ProjectRootResolver.ResolveAsync(context.Server, cancellationToken,
                    requestProtocolVersion: context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                (breakpointFile, hygieneValidationError) = LegacyHygieneFile(hygieneFile.GetString()!, root);
                breakpointSourceValid = hygieneValidationError is null;
            }
            var lifecycleHeld = false;
            // The token belongs to this request only: a start or restart reports through it and no
            // other call does. A request without a token allocates nothing and sends nothing.
            LegacyLaunchTarget? progressTarget = null;
            if (LegacyCompat && name is StartDebug or RestartDebug && context.Params.ProgressToken is { } progressToken)
                progressTarget = new LegacyLaunchTarget(context.Server, progressToken,
                    name == RestartDebug ? LegacyLaunchMode.Restart : LegacyLaunchMode.Start);
            var gateHeld = false;
            var breakpointHeld = false;
            var breakpointBatchHeld = false;
            var compositeEvaluationHeld = false;
            var smokeDrainPending = false;
            TaskCompletionSource<bool>? traceResumePending = null;
            var traceResumeRevision = 0L;
            try
            {
                if (name is StartDebug or AttachDebug or StopDebug or RestartDebug or TerminateDebug)
                {
                    await _legacyLifecycle.WaitAsync(cancellationToken).ConfigureAwait(false);
                    lifecycleHeld = true;
                }
                await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                gateHeld = true;
                if (HasInvalidLegacyArguments(name, arguments))
                    return LegacyError("Unsupported or invalid argument.");
                LegacyDebugFreshness.Arguments? freshnessArguments = null;
                if (name == VerifyDebugFreshness && !LegacyDebugFreshness.TryParse(arguments, out freshnessArguments))
                    return LegacyError("Unsupported or invalid argument.");
                if (name is (AddBreakpoint or RemoveBreakpoint or AddFunctionBreakpoint or RemoveFunctionBreakpoint or ListBreakpoints or ClearBreakpoints or HygienePreflight or AddTracepoint or RemoveTracepoint) && breakpointGeneration != _legacySessionGeneration)
                    return LegacyError("Debug session changed before breakpoint admission.", "unknown");
                if (_legacyBreakpointSessionId is not null
                    && (name is StartDebug or AttachDebug or RestartDebug || (name is (AddBreakpoint or RemoveBreakpoint or AddFunctionBreakpoint or RemoveFunctionBreakpoint or ClearBreakpoints or HygienePreflight or AddTracepoint or RemoveTracepoint) && _legacySessionId is null)))
                    return LegacyError("A breakpoint update is still settling.");
                var consumesOutput = name == GetOutput && arguments.TryGetValue("clear", out var clearOption)
                    && clearOption.ValueKind == JsonValueKind.True
                    && (!arguments.TryGetValue("category", out var categoryOption) || categoryOption.ValueKind == JsonValueKind.Null
                        || (categoryOption.ValueKind == JsonValueKind.String && categoryOption.GetString() == string.Empty));
                var compositeMayEvaluate = name == GetExceptionContext
                    && (!arguments.TryGetValue("max_inner_exceptions", out var innerDepth)
                        || !JsonIntegerInput.TryRead(innerDepth, out var depth) || depth != 0);
                var mutation = name is StartDebug or AttachDebug or StopDebug or RestartDebug or TerminateDebug or StepOver or StepInto or StepOut or PauseExecution
                    or ContinueExecution or AddBreakpoint or RemoveBreakpoint or AddFunctionBreakpoint or RemoveFunctionBreakpoint or ClearBreakpoints or HygienePreflight or AddTracepoint or RemoveTracepoint or GroupCreate or GroupInspect or GroupClear or ClearTraceLog or EvaluateExpression or QuickEvaluate or SetVariable or ApplyCodeChange or WriteMemory or ConfigureExceptions or GetStepInTargets
                    or "create_snapshot" or "analyze_collection" or "summarize_object" or "output_checkpoint" or "output_assert_since" or RunRuntimeSmoke || IsLegacyWpfTool(name) || LegacyRuntimeSmokeFacade.RequiresOwner(name) || consumesOutput || compositeMayEvaluate;
                var raw = context.JsonRpcRequest.Params as JsonObject;
                var mux = raw?["_meta"]?["muxSessionId"];
                if (mux is not null && (mux is not JsonValue muxValue || !muxValue.TryGetValue<string>(out _)))
                    return LegacyError("Invalid muxSessionId.");
                var muxId = mux?.GetValue<string>();
                string? modifierCleanupWarning = null;
                CallToolResult WithModifierWarning(CallToolResult result) => WithHeldModifierRetirementWarning(result, modifierCleanupWarning);
                if (name is StopDebug or TerminateDebug) cancellationToken.ThrowIfCancellationRequested();
                if (name is (StartDebug or AttachDebug) && _legacySessionId is not null)
                    return LegacyError("A debug session is already active; stop it before starting another.");
                if (mutation && (_legacyStarting || _legacyStopping) &&
                    name != "runtime_smoke_stop" && !LegacyRuntimeSmokeFacade.IsReadOnly(name))
                    return LegacyError(_legacyStarting ? "A debug session is starting." : "A debug session is stopping.");
                if ((mutation || (name is (DebuggeeActivity or VerifyDebugFreshness) && muxId is not null)) && name is not (StartDebug or AttachDebug) && _legacySessionId is not null)
                {
                    var timeout = 60.0;
                    var configured = Environment.GetEnvironmentVariable("NETCOREDBG_SESSION_TIMEOUT");
                    if (configured is not null && (!double.TryParse(configured, System.Globalization.NumberStyles.Float,
                        System.Globalization.CultureInfo.InvariantCulture, out timeout) || !double.IsFinite(timeout) || timeout < 0))
                        return LegacyError("Invalid NETCOREDBG_SESSION_TIMEOUT.");
                    bool launchCleanupClosing;
                    lock (_lifetimeGate)
                        launchCleanupClosing = _legacySessionId is { } ownedSession
                            && _ownedSlots.TryGetValue(ownedSession, out var ownership) && ownership.Slot.IsClosing;
                    var recoveringHeldModifiers = false;
                    if (!launchCleanupClosing && !_legacyAttachClosing && !(_legacyAttachSlot?.IsClosing ?? false) && _legacyHasOwner && _legacyOwner is not null && _legacyBreakpointSessionId != _legacySessionId
                        && _legacyCompositeEvaluations == 0 && Stopwatch.GetElapsedTime(_legacyOwnerActivity).TotalSeconds > timeout
                        && !_legacySmoke.HasOwnedDebuggerCleanup(_legacyOwner)
                        && _legacySessionId is { } expiredId)
                    {
                        var foreignScopedKeys = ScopedKeyExpiryRequiresTerminalReceiver(expiredId, muxId, name, out var recoveringScopedKeys);
                        if (HeldModifierOwnerBlocksExpiry(expiredId, muxId, name, out recoveringHeldModifiers))
                            return LegacyError("Debug session is owned by another agent.");
                        recoveringHeldModifiers |= recoveringScopedKeys;
                        if (!recoveringHeldModifiers && (!_nativeSceneBindings.TryGetValue(expiredId, out var expiredBinding) || expiredBinding.TryClearRetainedUiHelper()))
                        {
                            var expiredModifiers = RetireLegacyWpfScopeCore(out modifierCleanupWarning, terminalScopedOnly: foreignScopedKeys);
                            if (foreignScopedKeys) recordScopedExpiryWarning(modifierCleanupWarning);
                            if (expiredModifiers is not null)
                                return foreignScopedKeys ? LegacyError("Debug session is owned by another agent.")
                                    : HeldModifierRetirementRefused(expiredModifiers, LegacySnapshot().State);
                            if (_slots.TryGetValue(expiredId, out var expiredSlot))
                                _ = expiredSlot.RevokeStealthRestore();
                            _legacyHasOwner = false;
                            _legacyOwner = null;
                        }
                    }
                    if (_legacyHasOwner && _legacyOwner != muxId && !(name is (DebuggeeActivity or VerifyDebugFreshness) && _legacyOwner is null))
                        return LegacyError("Debug session is owned by another agent.");
                    if (name != VerifyDebugFreshness && !LegacyRuntimeSmokeFacade.IsReadOnly(name))
                    {
                        _legacyHasOwner = true;
                        _legacyOwner = muxId;
                    }
                    if (!recoveringHeldModifiers && muxId is not null && _legacyHasOwner && _legacyOwner == muxId)
                        _legacyOwnerActivity = Stopwatch.GetTimestamp();
                }
                if (name is StartDebug or StopDebug or TerminateDebug or AttachDebug)
                {
                    if (RetireLegacyWpfScope(out var warning) is { } retiringModifiers)
                        return HeldModifierRetirementRefused(retiringModifiers, LegacySnapshot().State);
                    modifierCleanupWarning ??= warning;
                }
                if (providerWrite || name is "ui_clipboard_read" or "ui_clipboard_write")
                {
                    var response = providerWrite ? BeginProviderWrite(arguments, muxId, context.JsonRpcRequest.Id, cancellationToken) :
                        BeginOwnedProvider(null, name == "ui_clipboard_write" ? arguments["text"].GetString() : null,
                            muxId, context.JsonRpcRequest.Id, cancellationToken, LegacySnapshot().State);
                    _legacyGate.Release();
                    gateHeld = false;
                    return await response.ConfigureAwait(false);
                }
                if (IsLegacyWpfTool(name))
                {
                    var state = LegacySnapshot().State;
                    if (name == NativePhysicalClick.HoverTool)
                    {
                        if (_legacySessionId is { } hoverId && _slots.TryGetValue(hoverId, out var hoverSlot) &&
                            !hoverSlot.IsClosing && hoverSlot.LegacyStealthEffective)
                            return LegacyError(NativePhysicalClick.HoverStealth, state);
                        if (!NativePhysicalClick.TryHoverTimeout(arguments, out _))
                            return LegacyError("timeout_ms must be an integer from 1 to 30000", state);
                    }
                    JsonObject? gridRead = null;
                    if (name == FlaUIBridge.Commands.NativeUiGridContract.ToolGrid &&
                        AdmitLegacyGrid(arguments, state, out gridRead) is { } invalidGrid) return invalidGrid;
                    if (name == "ui_text" && InvalidTextRead(arguments, state) is { } invalidText) return invalidText;
                    if (name == "ui_text" && _legacySessionId is null) return LegacyError("No debug session is active. Start debugging first.", state);
                    if (name == "ui_diff")
                    {
                        // The released diff reads only this session's saved captures: it never opens
                        // or reads a window, so it answers the same with no launch, before start and
                        // after stop. Only the current owner's scope is visible.
                        return LegacyUiDiff(LegacySnapshotArguments(arguments), state, CurrentSnapshotStore(muxId));
                    }
                    if (IsLegacyEventTool(name) &&
                        LegacyEventInputResult(name, LegacySnapshotArguments(arguments), state, CurrentEventStore(muxId)) is { } pureEvent)
                        return pureEvent;
                    if (InvalidResize(name, arguments, state) is { } invalidSize) return invalidSize;
                    if (name == "ui_send_system_event" && ThemeInputError(arguments, state) is { } invalidTheme) return invalidTheme;
                    JsonObject? scopedKeys = null;
                    if (name == NativeKeySequence.Tool && !NativeKeySequence.TryRead(arguments, out scopedKeys, out var invalidKeys))
                        return LegacyResponse(invalidKeys, state);
                    ushort[]? heldModifiers = null;
                    if (NativeHeldModifiers.IsTool(name) && NativeHeldModifiers.Parse(name, arguments, out heldModifiers) is { } invalidModifiers)
                        return HeldModifierFailure(invalidModifiers, state);
                    if (state == "idle" && _legacySessionId is null && _legacyAttachSession is null)
                    {
                        const string noSession = "No debug session is active. Start debugging first.";
                        if (name is FlaUIBridge.Commands.NativeUiPropertyContract.ToolText or FlaUIBridge.Commands.NativeUiSelectionContract.ToolSelectedItem or
                            FlaUIBridge.Commands.NativeUiGridContract.ToolGrid or NativeKeySequence.Tool ||
                            NativePhysicalClick.IsTool(name) || NativeTextKeys.IsTool(name) || NativeHeldModifiers.IsTool(name))
                            return LegacyError(noSession, state);
                        if (IsWindowStateTool(name) || name is "ui_set_focus" or "ui_bring_to_front" or "ui_send_system_event" or NativeProviderScroll.Tool)
                            return WindowStateReply(state, null, noSession);
                    }
                    if ((_legacyAttachSession is not null && name != "ui_text") || _legacySessionId is not { } id ||
                        !_nativeSceneBindings.TryGetValue(id, out var binding) || !_sessions.TryGetValue(id, out var debug) ||
                        !_slots.TryGetValue(id, out var wpfSlot))
                    {
                        // A bad field list or an existing name is answered from data alone; only a
                        // real capture needs a current owned target.
                        if (LegacyDiscoveryInputResult(name, arguments, state) is { } refused) return refused;
                        if (name == "ui_snapshot" && LegacySnapshotInputResult(name, arguments["snapshot"].GetString(),
                            LegacySnapshotArguments(arguments), state, CurrentSnapshotStore(muxId)) is { } snapshotRefusal)
                            return snapshotRefusal;
                        return LegacyError("An owned local launch is required.", state);
                    }
                    LegacyWpfScope scope;
                    var monitorRead = name is "ui_monitor_wait" or "ui_monitor_poll";
                    if (name == "ui_bring_to_front") cancellationToken.ThrowIfCancellationRequested();
                    lock (_lifetimeGate)
                    {
                        if (_shutdownRequested) return LegacyError("The debug session is shutting down.", state);
                        if (GetLegacyWpfScope(id, muxId, out scope) is { } replacedModifiers)
                            return HeldModifierRetirementRefused(replacedModifiers, state);
                        if (!monitorRead && !scope.TryEnter())
                            return LegacyError("Another window operation is in progress.", state);
                    }
                    if (gridRead is not null && FlaUIBridge.Commands.NativeUiGridContract.TryGetWriteKind(gridRead, out _))
                    {
                        _legacyCompositeEvaluations++;
                        compositeEvaluationHeld = true;
                    }
                    _legacyGate.Release();
                    gateHeld = false;
                    try
                    {
                        return await CallLegacyWpfAsync(name, arguments, state, scope, binding, debug, wpfSlot,
                            context.JsonRpcRequest.Id, cancellationToken, gridRead, scopedKeys, heldModifiers).ConfigureAwait(false);
                    }
                    finally { if (!monitorRead) scope.Exit(); }
                }
                if (_legacyAttachClosing && mutation && name != StopDebug)
                    return LegacyUncertainError("Attach cleanup is unconfirmed; only owner stop can re-enter it.", "unknown");
                if (name == StopDebug)
                {
                    if (cancellationToken.IsCancellationRequested && modifierCleanupWarning is not null)
                        return WithModifierWarning(LegacyError("Debugger stop was cancelled before dispatch."));
                    cancellationToken.ThrowIfCancellationRequested();
                    if (_legacySessionId is { } stoppingId && _slots.TryGetValue(stoppingId, out var stoppingSlot))
                        _ = stoppingSlot.RevokeStealthRestore();
                    var (smokeStop, requiresDebuggerDrain) = await DrainLegacySmokeUnderGateAsync(muxId).ConfigureAwait(false);
                    if (_legacySessionStopActive || (bool?)smokeStop?["graceful_stop_unconfirmed"] == true)
                        return WithModifierWarning(LegacyUncertainError("Runtime smoke debugger stop is unconfirmed. Do not repeat it automatically.", "unknown"));
                    smokeDrainPending = smokeStop?["final"]?.GetValue<bool>() == false;
                    if (smokeDrainPending && requiresDebuggerDrain)
                        return WithModifierWarning(LegacyError("The runtime smoke is still draining; debugger stop was not attempted."));
                }
                if (cleanupRequested)
                {
                    if (_legacyStarting || _legacyStopping) return WithModifierWarning(LegacyError("A debug session transition is in progress."));
                    cleanupObservations = CaptureLegacyProcessEntries();
                    if (!cleanupForce) return LegacyProcessStatus(cleanupObservations);
                }
                if (_legacyAttachSession is not null && name == RestartDebug)
                    return LegacyError("An attached session cannot be restarted as a launch.");
                if (name == HygienePreflight)
                {
                    foreach (var flag in new[] { "clear_breakpoints", "clear_trace_log", "clear_exception_filters" })
                        if (arguments.TryGetValue(flag, out var value) && value.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                            return LegacyError("Unsupported or invalid argument.");
                    var clearPoints = !arguments.TryGetValue("clear_breakpoints", out var clearPointsValue) || clearPointsValue.ValueKind == JsonValueKind.True;
                    var clearLog = !arguments.TryGetValue("clear_trace_log", out var clearLogValue) || clearLogValue.ValueKind == JsonValueKind.True;
                    var clearFilters = arguments.TryGetValue("clear_exception_filters", out var clearFiltersValue) && clearFiltersValue.ValueKind == JsonValueKind.True;
                    var validationError = hygieneValidationError ?? (breakpointSourceValid ? null : "Invalid file scope.");
                    var data = await RunLegacyHygieneUnderGateAsync(breakpointFile, validationError, clearPoints, clearLog, clearFilters,
                        context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false);
                    var state = LegacySnapshot().State;
                    return Result(new
                    {
                        state,
                        next_actions = ExtendLegacyActions(state, [HygienePreflight]),
                        message = (string?)data["status"] == "PASS" ? "Hygiene preflight passed." : "Hygiene preflight failed.",
                        data
                    }, false);
                }
                if (name is MarkTraceCursor or GetTraceDelta)
                    return LegacyTraceCursorOperation(name, arguments);
                if (name == GetTraceLog)
                {
                    double? since = null;
                    if (arguments.TryGetValue("since", out var sinceValue) && sinceValue.ValueKind != JsonValueKind.Null)
                    {
                        if (sinceValue.ValueKind != JsonValueKind.Number || !sinceValue.TryGetDouble(out var number) || !double.IsFinite(number))
                            return LegacyError("Invalid trace timestamp.");
                        since = number;
                    }
                    if (!TryReadOptionalLegacyBreakpointOption(arguments, "tracepoint_id", out var traceFilter))
                        return LegacyError("Invalid tracepoint ID.");
                    var entries = _legacyTraceLog.Where(entry => (since is null || entry.timestamp >= since)
                        && (traceFilter is null || entry.tracepoint_id == traceFilter)).ToArray();
                    return LegacyBoundedUtilityResponse(new { entries, total = entries.Length, truncated = _legacyTraceLog.Count >= 1000 }, LegacySnapshot().State);
                }
                if (name == ClearTraceLog)
                {
                    return LegacyResponse(new { cleared = ClearLegacyTraceLogUnderGate() });
                }
                if (name is GroupCreate or GroupInspect or GroupClear)
                {
                    if (!arguments.TryGetValue("name", out var groupNameValue) || groupNameValue.ValueKind != JsonValueKind.String
                        || groupNameValue.GetString() is not { } groupName)
                        return LegacyGroupFailure(string.Empty, "invalid group name");
                    if (name == GroupCreate && !ValidLegacyGroupName(groupName))
                        return LegacyGroupFailure(groupName, "invalid group name");
                    if (name == GroupCreate && _legacyGroups.ContainsKey(groupName))
                        return LegacyGroupFailure(groupName, "group already exists");
                    if (name != GroupCreate && (groupName.StartsWith(LegacySmokeTraceGroupPrefix, StringComparison.Ordinal) || !_legacyGroups.ContainsKey(groupName)))
                        return LegacyGroupFailure(groupName, "group not found");
                    if (name == GroupInspect)
                        return WithLegacyBreakpointState(() => LegacyGroupResponse(_legacyGroups[groupName], inspect: true));
                    if (LegacyGroupLifecycleSettling()) return LegacyError("A breakpoint or lifecycle operation is still settling.");
                    LegacyInstrumentationGroup group;
                    if (name == GroupCreate)
                    {
                        if (!TryCreateLegacyGroup(groupName, arguments, out group))
                            return LegacyGroupFailure(groupName, "invalid or empty instrumentation group");
                        foreach (var point in group.Tracepoints) point.Caller = muxId;
                    }
                    else group = _legacyGroups[groupName];
                    return await ApplyLegacyGroupUnderGateAsync(group, name == GroupClear, context.JsonRpcRequest.Id, cancellationToken)
                        .ConfigureAwait(false);
                }
                if (name is AddTracepoint or RemoveTracepoint)
                {
                    LegacyTracepoint point;
                    if (name == AddTracepoint)
                    {
                        if (breakpointSourceValid && IsLegacyGroupSourceQuarantined(breakpointFile!))
                            return LegacyUncertainError("Breakpoint application is unconfirmed; stop the session before changing this source.", "unknown");
                        if (!breakpointSourceValid || !arguments.TryGetValue("line", out var traceLine)
                            || !JsonIntegerInput.TryRead(traceLine, out var lineNumber) || lineNumber is < 1 or > int.MaxValue
                            || !arguments.TryGetValue("expression", out var expression) || expression.ValueKind != JsonValueKind.String
                            || expression.GetString() is not { } expressionText || Encoding.UTF8.GetByteCount(expressionText) > 4096)
                            return LegacyError("Invalid tracepoint source, line or expression.");
                        if (LegacyOwnedBreakpointCount() >= MaximumBreakpointCount)
                            return LegacyError("Breakpoint limit reached.");
                        var incarnation = ++_legacyBreakpointIncarnation;
                        var identity = LegacyPhysicalBinding(breakpointFile!, (int)lineNumber)?.Identity ?? incarnation;
                        point = new LegacyTracepoint($"tp-{++_legacyTraceCounter}", breakpointFile!, (int)lineNumber, expressionText, incarnation, identity)
                        { Caller = muxId };
                    }
                    else
                    {
                        if (!arguments.TryGetValue("tracepoint_id", out var idValue) || idValue.ValueKind != JsonValueKind.String
                            || _legacyTracepoints.FirstOrDefault(item => item.Id == idValue.GetString()) is not { } existing)
                            return LegacyError("Tracepoint not found.");
                        if (IsLegacyGroupTracepoint(existing))
                            return LegacyError("Tracepoint belongs to an instrumentation group.");
                        point = existing;
                        if (!point.Armed)
                        {
                            cancellationToken.ThrowIfCancellationRequested();
                            _legacyTracepoints.Remove(point);
                            return LegacyResponse(new { removed = point.Id, was_active = true, hit_count = point.HitCount });
                        }
                    }
                    if (IsLegacyGroupSourceQuarantined(point.File))
                        return LegacyUncertainError("Breakpoint application is unconfirmed; stop the session before changing this source.", "unknown");
                    if (_legacySessionId is not null)
                    {
                        if (!_legacyBreakpointGate.Wait(0)) return LegacyError("A breakpoint update is already in progress.");
                        breakpointHeld = true;
                        _legacyBreakpointSessionId = _legacySessionId;
                        _legacyResources.BeginBreakpointBatch();
                        breakpointBatchHeld = true;
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    LegacyRequestedLine[]? requested = null;
                    if (name == RemoveTracepoint && _legacySessionId is { } removalSession)
                    {
                        requested = SnapshotLegacyBreakpointLines(point.File, excludingPoint: point);
                        if (_sessions.TryGetValue(removalSession, out var adapter) && !adapter.SupportsLegacyBreakpointOptions(requested))
                            return LegacyError("DAP breakpoint options are unsupported.");
                    }
                    _legacyTraceRevision++;
                    if (name == AddTracepoint)
                    {
                        _legacyTraceManagerCreated = true;
                        _legacyTracepoints.Add(point);
                    }
                    else
                    {
                        _legacyTracepoints.Remove(point);
                        ResetLegacyObservationFailureIfEmpty();
                    }
                    _legacyResources.SignalBreakpoints();
                    if (_legacySessionId is { } traceSession)
                    {
                        requested ??= SnapshotLegacyBreakpointLines(point.File);
                        MarkLegacyBreakpointUnconfirmed(point.File);
                        var traceRequest = LegacyRequest(name == AddTracepoint ? AddBreakpoint : RemoveBreakpoint, traceSession, new Dictionary<string, JsonElement>
                        {
                            ["file"] = JsonSerializer.SerializeToElement(point.File),
                            ["line"] = JsonSerializer.SerializeToElement(point.Line),
                        });
                        _legacyGate.Release();
                        gateHeld = false;
                        var update = await UpdateBreakpointAsync(traceRequest, context.JsonRpcRequest.Id, cancellationToken, name == RemoveTracepoint, requested).ConfigureAwait(false);
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                        if (_legacySessionId != traceSession || update.IsError == true)
                            return LegacyUncertainError("Tracepoint intent was retained; live breakpoint application is unconfirmed. Do not retry automatically.", "unknown");
                        _legacyUnconfirmedBreakpointFiles.Remove(point.File);
                        WithLegacyBreakpointState(() => true);
                    }
                    return name == AddTracepoint
                        ? LegacyResponse(new { id = point.Id, file = point.File, line = point.Line, dap_line = point.DapLine, expression = point.Expression, breakpoint_verified = point.Verified })
                        : LegacyResponse(new { removed = point.Id, was_active = true, hit_count = point.HitCount });
                }
                if (name is AddFunctionBreakpoint or RemoveFunctionBreakpoint)
                {
                    if (!arguments.TryGetValue("function_name", out var functionValue) || functionValue.ValueKind != JsonValueKind.String
                        || !TryReadOptionalLegacyBreakpointOption(arguments, "condition", out var condition)
                        || !TryReadOptionalLegacyBreakpointOption(arguments, "hit_condition", out var hitCondition))
                        return LegacyError("Invalid function breakpoint.");
                    var function = functionValue.GetString()!;
                    var index = _legacyFunctionBreakpoints.FindIndex(item => item.Name == function);
                    var previousFunction = index >= 0 ? _legacyFunctionBreakpoints[index] : null;
                    if (name == RemoveFunctionBreakpoint && index < 0) return LegacyResponse(new { removed = false, function });
                    if (name == AddFunctionBreakpoint && index < 0 && LegacyOwnedBreakpointCount() >= MaximumBreakpointCount)
                        return LegacyError("Breakpoint limit reached.");
                    if (name == AddFunctionBreakpoint && !LegacyFunctionOptionsFit(index, function, condition, hitCondition))
                        return LegacyError("Breakpoint options exceed the retained state limit.");
                    if (_legacySessionId is not null && (_legacyBreakpointObserverSession is null || !_legacyBreakpointObserverSession.SupportsFunctionBreakpoints))
                    {
                        if (name == AddFunctionBreakpoint) return LegacyError("DAP adapter does not support function breakpoints.");
                    }
                    if (_legacySessionId is not null)
                    {
                        if (!_legacyBreakpointGate.Wait(0)) return LegacyError("A breakpoint update is already in progress.");
                        breakpointHeld = true;
                        _legacyBreakpointSessionId = _legacySessionId;
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    _legacyTraceRevision++;
                    if (name == RemoveFunctionBreakpoint) _legacyFunctionBreakpoints.RemoveAt(index);
                    else
                    {
                        var point = new LegacyFunctionBreakpoint(function, condition, hitCondition, Incarnation: ++_legacyBreakpointIncarnation);
                        if (index < 0) _legacyFunctionBreakpoints.Add(point); else _legacyFunctionBreakpoints[index] = point;
                    }
                    if (_legacySessionId is not { } functionSession)
                        return name == AddFunctionBreakpoint ? LegacyResponse(new { function, condition, verified = false }) : LegacyResponse(new { removed = true, function });
                    var requestedFunctions = _legacyFunctionBreakpoints.ToArray();
                    _legacyGate.Release();
                    gateHeld = false;
                    var functionResult = await UpdateFunctionBreakpointsAsync(functionSession, requestedFunctions, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (functionResult is { Outcome: DapBreakpointUpdateOutcome.Refused })
                    {
                        if (name == RemoveFunctionBreakpoint) return LegacyResponse(new { removed = true, function });
                        if (previousFunction is null) _legacyFunctionBreakpoints.RemoveAll(item => item.Name == function);
                        else _legacyFunctionBreakpoints[index] = previousFunction;
                        return LegacyError("The debugger refused function breakpoints.");
                    }
                    if (functionResult is { Outcome: DapBreakpointUpdateOutcome.Unsupported })
                    {
                        if (name == RemoveFunctionBreakpoint) return LegacyResponse(new { removed = true, function });
                        if (previousFunction is null) _legacyFunctionBreakpoints.RemoveAll(item => item.Name == function);
                        else _legacyFunctionBreakpoints[index] = previousFunction;
                        return LegacyError("DAP adapter does not support function breakpoints.");
                    }
                    if (_legacySessionId != functionSession || functionResult is not { Outcome: DapBreakpointUpdateOutcome.Added })
                        return LegacyUncertainError("Function breakpoint outcome is unknown. Do not retry automatically.", "unknown");
                    ReconcileLegacyFunctionBreakpoints();
                    var verified = _legacyFunctionBreakpoints.FirstOrDefault(item => item.Name == function)?.Verified ?? false;
                    return name == AddFunctionBreakpoint ? LegacyResponse(new { function, condition, verified }) : LegacyResponse(new { removed = true, function });
                }
                if (name is ListBreakpoints or ClearBreakpoints)
                {
                    if (!breakpointSourceValid) return LegacyError("Breakpoint source unavailable.");
                    if (name == ListBreakpoints)
                    {
                        return WithLegacyBreakpointState(() =>
                        {
                            if (!LegacyBreakpointObservationsComplete())
                                return LegacyError("Breakpoint observations are unavailable; requested breakpoints are retained.");
                            if (_legacyBreakpointObserverSession is { } active && !active.LegacyHitCountsComplete)
                                return LegacyError(active.LegacyHitCountsUnavailable ? "Breakpoint hit counts are unavailable." : "Breakpoint hit counts are pending or unavailable.");
                            return LegacyResponse(LegacyBreakpointSnapshot(breakpointFile, includeHits: true));
                        });
                    }
                    bool InScope(string file) => breakpointFile is null || _legacyBreakpointPathComparer.Equals(file, breakpointFile);
                    if (_legacyUnconfirmedBreakpointOverflow || _legacyUnconfirmedBreakpointFiles.Any(InScope) || _legacyGroupUnconfirmedFiles.Any(InScope))
                        return LegacyUncertainError("Breakpoint application is unconfirmed; stop the session before clearing this source.", "unknown");
                    (string File, LegacyRequestedLine[] Lines)[] clearFiles = [];
                    var confirmedFiles = new List<string>();
                    var removedCount = 0;
                    LegacyFunctionBreakpoint[] removedFunctions = [];
                    var admission = WithLegacyBreakpointState<CallToolResult?>(() =>
                    {
                        var directTraces = _legacyTracepoints.Where(point => point.Armed && InScope(point.File)
                            && !IsLegacyGroupTracepoint(point)).ToArray();
                        var sources = _legacyBreakpoints.Where(point => InScope(point.File)).Select(static point => (point.File, point.Line))
                            .Concat(directTraces.Select(static point => (point.File, point.Line)))
                            .GroupBy(static point => point.File, _legacyBreakpointPathComparer)
                            .Select(static source => (File: source.Key, Count: source.Select(static point => point.Line).Distinct().Count()))
                            .ToArray();
                        removedCount = sources.Sum(static source => source.Count);
                        if (breakpointFile is null)
                        {
                            ReconcileLegacyFunctionBreakpoints();
                            removedFunctions = _legacyFunctionBreakpoints.ToArray();
                            removedCount += removedFunctions.Length;
                        }
                        if (removedCount == 0) return LegacyResponse(new { removed = 0 });
                        if (_legacySessionId is not null)
                        {
                            if (!_legacyBreakpointGate.Wait(0)) return LegacyError("A breakpoint update is already in progress.");
                            breakpointHeld = true;
                            _legacyBreakpointSessionId = _legacySessionId;
                            _legacyResources.BeginBreakpointBatch();
                            breakpointBatchHeld = true;
                        }
                        cancellationToken.ThrowIfCancellationRequested();
                        if (_legacySessionId is { } clearSession)
                        {
                            clearFiles = sources.Select(source => (source.File, SnapshotLegacyBreakpointLines(source.File,
                                excludeUserBreakpoints: true, excludeDirectTraces: true))).ToArray();
                            if (_sessions.TryGetValue(clearSession, out var adapter)
                                && !adapter.SupportsLegacyBreakpointOptions(clearFiles.SelectMany(static item => item.Lines)))
                                return LegacyError("DAP breakpoint options are unsupported.");
                        }
                        _legacyTraceRevision++;
                        for (var index = _legacyBreakpoints.Count - 1; index >= 0; index--)
                        {
                            var breakpoint = _legacyBreakpoints[index];
                            if (!InScope(breakpoint.File)) continue;
                            _legacyBreakpointObservations.Remove(breakpoint.Incarnation);
                            _legacyBreakpoints.RemoveAt(index);
                        }
                        foreach (var point in directTraces) point.Disarm();
                        foreach (var (file, _) in clearFiles) MarkLegacyBreakpointUnconfirmed(file);
                        if (breakpointFile is null && _legacySessionId is null) _legacyFunctionBreakpoints.Clear();
                        ResetLegacyObservationFailureIfEmpty();
                        if (sources.Length != 0) _legacyResources.SignalBreakpoints();
                        return null;
                    });
                    if (admission is not null) return admission;
                    if (_legacySessionId is not { } clearingSession) return LegacyResponse(new { removed = removedCount });
                    _legacyGate.Release();
                    gateHeld = false;
                    CallToolResult? failure = null;
                    foreach (var (file, lines) in clearFiles)
                    {
                        var clearRequest = LegacyRequest(RemoveBreakpoint, clearingSession, new Dictionary<string, JsonElement>
                        {
                            ["file"] = JsonSerializer.SerializeToElement(file),
                            ["line"] = JsonSerializer.SerializeToElement(1),
                        });
                        var clearResult = await UpdateBreakpointAsync(clearRequest, context.JsonRpcRequest.Id, cancellationToken, remove: true, lines).ConfigureAwait(false);
                        if (clearResult.IsError == true) { failure = clearResult; break; }
                        confirmedFiles.Add(file);
                    }
                    DapBreakpointUpdateResult? functionClear = null;
                    var functionClearRequired = false;
                    if (failure is null && removedFunctions.Length > 0)
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                        if (_legacySessionId != clearingSession)
                            return LegacyUncertainError("Clear outcome is unknown. Do not retry automatically.", "unknown");
                        cancellationToken.ThrowIfCancellationRequested();
                        _legacyFunctionBreakpoints.Clear();
                        functionClearRequired = _legacyBreakpointObserverSession is { SupportsFunctionBreakpoints: true };
                        _legacyGate.Release();
                        gateHeld = false;
                        if (functionClearRequired)
                            functionClear = await UpdateFunctionBreakpointsAsync(clearingSession, [], context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false);
                    }
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (_legacySessionId == clearingSession)
                        foreach (var file in confirmedFiles) _legacyUnconfirmedBreakpointFiles.Remove(file);
                    if (functionClear is { Outcome: DapBreakpointUpdateOutcome.Refused })
                    {
                        _legacyFunctionBreakpoints.AddRange(removedFunctions);
                        return LegacyError("The debugger refused the function breakpoint clear; function entries were restored.");
                    }
                    if (_legacySessionId != clearingSession)
                        return LegacyUncertainError("Clear intent was retained; live application is unknown. Do not retry automatically.", "unknown");
                    if (failure is not null)
                    {
                        if (failure.StructuredContent is { } clearContent && clearContent.TryGetProperty("error", out var code) && code.GetString() == "DAP_SET_BREAKPOINTS_REFUSED")
                            return LegacyError("Clear intent was retained; the debugger rejected a file set. Remaining files were not sent; a later explicit update or start may reapply intent.");
                        return LegacyUncertainError("Clear intent was retained; live application is unknown and remaining files were not sent. Do not retry automatically.", "unknown");
                    }
                    if (functionClearRequired && functionClear is not { Outcome: DapBreakpointUpdateOutcome.Added or DapBreakpointUpdateOutcome.Unsupported })
                        return LegacyUncertainError("Function breakpoint clear outcome is unknown. Do not retry automatically.", "unknown");
                    return LegacyResponse(new { removed = removedCount });
                }
                var breakpointLine = 0;
                LegacyRequestedLine[]? breakpointLines = null;
                var breakpointRemoved = false;
                string? breakpointCondition = null;
                string? breakpointHitCondition = null;
                if (name is AddBreakpoint or RemoveBreakpoint)
                {
                    if (!TryReadOptionalLegacyBreakpointOption(arguments, "condition", out breakpointCondition)
                        || !TryReadOptionalLegacyBreakpointOption(arguments, "hit_condition", out breakpointHitCondition))
                        return LegacyError("Invalid breakpoint condition.");
                    if (!arguments.TryGetValue("line", out var line) || !JsonIntegerInput.TryRead(line, out var lineNumber)
                        || lineNumber is < 1 or > int.MaxValue)
                        return LegacyError("Invalid breakpoint line.");
                    if (!breakpointSourceValid) return LegacyError("Breakpoint source unavailable.");
                    breakpointLine = (int)lineNumber;
                    if (IsLegacyGroupSourceQuarantined(breakpointFile!))
                        return LegacyUncertainError("Breakpoint application is unconfirmed; stop the session before changing this source.", "unknown");
                    arguments.Remove("condition");
                    arguments.Remove("hit_condition");
                    arguments["file"] = JsonSerializer.SerializeToElement(breakpointFile);
                    arguments["line"] = JsonSerializer.SerializeToElement(breakpointLine);
                    var admission = WithLegacyBreakpointState<CallToolResult?>(() =>
                    {
                        var index = FindLegacyBreakpoint(breakpointFile!, breakpointLine);
                        if (name == AddBreakpoint && index < 0 && LegacyOwnedBreakpointCount() >= MaximumBreakpointCount)
                            return LegacyError("Breakpoint limit reached.");
                        if (name == AddBreakpoint && !LegacyBreakpointOptionsFit(index, breakpointCondition, breakpointHitCondition))
                            return LegacyError("Breakpoint options exceed the retained state limit.");
                        if (_legacySessionId is null)
                        {
                            if (name == AddBreakpoint)
                            {
                                _legacyTraceRevision++;
                                ApplyLegacyBreakpoint(breakpointFile!, breakpointLine, false, breakpointCondition, breakpointHitCondition);
                                _legacyResources.SignalBreakpoints();
                                return LegacyResponse(new { file = breakpointFile, line = breakpointLine, condition = breakpointCondition, verified = false });
                            }
                            if (index >= 0) _legacyTraceRevision++;
                            var removed = ApplyLegacyBreakpoint(breakpointFile!, breakpointLine, true);
                            if (removed) _legacyResources.SignalBreakpoints();
                            return LegacyResponse(new { removed });
                        }
                        if (!_legacyBreakpointGate.Wait(0)) return LegacyError("A breakpoint update is already in progress.");
                        breakpointHeld = true;
                        _legacyBreakpointSessionId = _legacySessionId;
                        _legacyResources.BeginBreakpointBatch();
                        breakpointBatchHeld = true;
                        cancellationToken.ThrowIfCancellationRequested();
                        if (index >= 0 && _legacyGroups.Count != 0 && _sessions.TryGetValue(_legacySessionId, out var adapter))
                        {
                            var survivors = SnapshotLegacyBreakpointLines(breakpointFile!, excludeUserBreakpoints: true);
                            if (!adapter.SupportsLegacyBreakpointOptions(survivors.Where(candidate => candidate.Line == breakpointLine
                                && (name == RemoveBreakpoint || SameLegacyBreakpointOptions(candidate, breakpointCondition, breakpointHitCondition)))))
                                return LegacyError("DAP breakpoint options are unsupported.");
                        }
                        if (name == AddBreakpoint || index >= 0) _legacyTraceRevision++;
                        breakpointRemoved = ApplyLegacyBreakpoint(breakpointFile!, breakpointLine, name == RemoveBreakpoint, breakpointCondition, breakpointHitCondition);
                        if (name == AddBreakpoint || breakpointRemoved) _legacyResources.SignalBreakpoints();
                        if (name == RemoveBreakpoint && !breakpointRemoved) return LegacyResponse(new { removed = false });
                        MarkLegacyBreakpointUnconfirmed(breakpointFile!);
                        breakpointLines = SnapshotLegacyBreakpointLines(breakpointFile!);
                        return null;
                    });
                    if (admission is not null) return admission;
                }
                var restarting = name == RestartDebug;
                LegacyLaunchUpdate? restartAnnouncement = null;
                if (restarting)
                {
                    if (arguments.TryGetValue("rebuild", out var rebuildValue) && rebuildValue.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                        return LegacyError("Invalid rebuild.");
                    var rebuild = !arguments.TryGetValue("rebuild", out rebuildValue) || rebuildValue.ValueKind == JsonValueKind.True;
                    if (_legacyLaunchConfig is null) return LegacyError("No previous launch configuration for restart");
                    if (rebuild && (!_legacyLaunchConfig.TryGetValue("build_project", out var project)
                        || project.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(project.GetString())))
                        return LegacyError("Cannot rebuild on restart: no build_project in saved configuration");
                    if (progressTarget is { } restartTarget)
                        restartAnnouncement = new LegacyLaunchUpdate(0, LegacyLaunchProgress.RestartStartingMessage(rebuild));
                    cancellationToken.ThrowIfCancellationRequested();
                    if (_legacySessionId is { } restartingId && _slots.TryGetValue(restartingId, out var restartingSlot))
                        _ = restartingSlot.RevokeStealthRestore();
                    var (smokeStop, _) = await DrainLegacySmokeUnderGateAsync(muxId, restartAnnouncement, progressTarget, cancellationToken).ConfigureAwait(false);
                    if (_legacySessionStopActive || (bool?)smokeStop?["graceful_stop_unconfirmed"] == true)
                        return LegacyUncertainError("Runtime smoke debugger stop is unconfirmed. Do not repeat it automatically.", "unknown");
                    if (smokeStop?["final"]?.GetValue<bool>() == false)
                        return LegacyError("Runtime smoke is still draining; restart was not attempted.");
                    var restartArguments = new Dictionary<string, JsonElement>(_legacyLaunchConfig, StringComparer.Ordinal);
                    if (rebuild) restartArguments["pre_build"] = JsonSerializer.SerializeToElement(true);
                    if (_legacySessionId is { } previous)
                    {
                        cancellationToken.ThrowIfCancellationRequested();
                        if (RetireLegacyWpfScope(out var warning) is { } restartingModifiers)
                            return HeldModifierRetirementRefused(restartingModifiers, LegacySnapshot().State);
                        modifierCleanupWarning ??= warning;
                        if (_sessions.TryGetValue(previous, out var restartSession)) restartSession.VetoQuickPause();
                        _legacySessionGeneration++;
                        _legacySessionStopActive = true;
                        _legacyInspectionSessionId = null;
                        _legacyInspectionContextId = null;
                        _legacyInspectionMuxId = null;
                        _legacyCurrentFrameId = null;
                        _legacyInspectionRevision++;
                        var breakpointSession = _legacyBreakpointObserverSession;
                        _legacyGate.Release();
                        gateHeld = false;
                        CallToolResult stopped;
                        LegacyResourceOwner.Generation? retired = null;
                        try
                        {
                            retired = _legacyResources.Retire();
                            stopped = await StopAsync(LegacyRequest(StopDebug, previous, null), CancellationToken.None).ConfigureAwait(false);
                        }
                        finally
                        {
                            await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                            gateHeld = true;
                            _legacySessionStopActive = false;
                        }
                        if (stopped.IsError == true) { _legacyResources.Restore(retired); return WithModifierWarning(LegacyNativeError(stopped)); }
                        _legacyOutputEvidence.Clear();
                        if (breakpointSession is not null)
                            breakpointSession.WithLegacyBreakpointLock(() =>
                            {
                                ReconcileLegacyBreakpointObservations(breakpointSession);
                                _legacyBreakpointObservationsIncomplete = LegacyHasSourceBreakpoints() && !breakpointSession.LegacyBreakpointEventsComplete;
                                return true;
                            });
                        ClearLegacyGroupsAfterConfirmedStop();
                        foreach (var key in _legacyBreakpointObservations.Keys.ToArray())
                            _legacyBreakpointObservations[key] = _legacyBreakpointObservations[key] with { HitCount = 0 };
                        _legacySessionId = null;
                        _legacyBreakpointObserverSession = null;
                        _legacyHasOwner = false;
                        _legacyOwner = null;
                        _legacyResources.PublishIdleReset();
                    }
                    arguments = restartArguments;
                    name = StartDebug;
                }
                if (name == AttachDebug)
                {
                    if (!NetCoreDbgSession.SupportsAttach) return LegacyError("Safe process-bound attach is unavailable on this platform.");
                    if (!arguments.TryGetValue("process_id", out var requestedPid) || requestedPid.ValueKind != JsonValueKind.Number
                        || !requestedPid.TryGetInt32(out var processId) || processId <= 0) return LegacyError("Invalid process_id.");
                    if (string.IsNullOrWhiteSpace(_debuggerPath)) return LegacyError("Debugger is unavailable.");
                    var files = _legacyBreakpoints.Select(static point => point.File)
                        .Concat(_legacyGroups.Values.SelectMany(static group => group.Breakpoints.Select(static point => point.File)))
                        .Concat(_legacyTracepoints.Where(static point => point.Armed).Select(static point => point.File)).Distinct(_legacyBreakpointPathComparer);
                    var requested = files.SelectMany(file => SnapshotLegacyBreakpointLines(file).Select(line => (File: file, Line: line))).ToArray();
                    var points = requested.Select((point, index) => new DapSourceBreakpoint(index, point.File, point.Line.Line,
                        point.Line.Incarnation, point.Line.Condition, point.Line.HitCondition, point.Line.Identity)).ToArray();
                    if (!TryNormalizeBreakpointSources(points)) return LegacyError("Breakpoint source unavailable.");
                    var functions = _legacyFunctionBreakpoints.ToArray();
                    var attachToken = CreateToken();
                    lock (_lifetimeGate)
                    {
                        if (_shutdownRequested || _buildActive || _buildCleanupUnconfirmed || HasUnconfirmedStartCleanup)
                            return LegacyUncertainError("Debug session cleanup is unconfirmed.", LegacySnapshot().State);
                        _starts++;
                    }
                    _legacyHasOwner = true;
                    _legacyOwner = muxId;
                    _legacyOwnerActivity = Stopwatch.GetTimestamp();
                    _legacySessionGeneration++;
                    var attachGeneration = _legacySessionGeneration;
                    _legacyTraceLastContext = null;
                    _legacyTracePauseVeto = false;
                    for (var index = 0; index < _legacyFunctionBreakpoints.Count; index++)
                        _legacyFunctionBreakpoints[index] = _legacyFunctionBreakpoints[index] with { Verified = false };
                    foreach (var point in _legacyTracepoints) point.ResetObservation();
                    foreach (var point in _legacyGroups.Values.SelectMany(static group => group.Breakpoints))
                    { point.Verified = false; point.DapLine = null; point.Id = null; point.ObservedIncarnation = 0; }
                    _legacyStarting = true;
                    _legacyGate.Release();
                    gateHeld = false;
                    NetCoreDbgSession? attached = null;
                    NativeSceneSessionBinding? attachBinding = null;
                    SessionSlot? attachSlot = null;
                    SessionSlot.SessionLease? attachLease = null;
                    LegacyResourceOwner.Generation? attachResources = null;
                    var attachRegistered = false;
                    var attachSucceeded = false;
                    string? attachDiagnostic = null;
                    try
                    {
                        using var startupCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, _startShutdown.Token);
                        attachResources = _legacyResources.Begin();
                        attached = await NetCoreDbgSession.PrepareAttachAsync(_debuggerPath, processId, InitializeTimeout, RequestTimeout,
                            StopTimeout, startupCancellation.Token, eventName =>
                            {
                                attachResources!.Observe(eventName);
                                if (eventName == "stopped") ScheduleLegacyTrace(attachGeneration);
                            }, _jobObservationForTest, _beforeAttachInitializeForTest,
                            LegacyTraceDiagnostics?.IsEnabled(LogLevel.Debug) == true
                                ? message => LegacyTraceDiagnostics.Log(LogLevel.Debug, default, message, null, static (text, _) => text)
                                : null).ConfigureAwait(false);
                        attachBinding = new NativeSceneSessionBinding(attachToken, _bridgePath, _artifactRoot, _supportsNativeSceneCapture);
                        attachBinding.AttachSession(attached);
                        var attachOutput = new OutputLifetime(attached.OutputBuffer, attached);
                        attachSlot = new SessionSlot(StopTimeout, attached.StopForOwnerAsync,
                            () => DisposeSlotResourcesAsync(attached!, attachBinding!),
                            () => RemoveSlot(attachToken, attached!, attachBinding!, attachSlot!, attachOutput),
                            attached.RetirePassiveAttachAsync, attached.CloseAttachAdmission);
                        lock (_lifetimeGate)
                        {
                            if (_shutdownRequested) throw new InvalidOperationException("The debug-session registry is shutting down.");
                            if (_outputs.ContainsKey(attachToken) || _ownedSlots.ContainsKey(attachToken))
                                throw new InvalidOperationException("The debug-session token is already registered.");
                            _outputs.Add(attachToken, attachOutput);
                            _ownedSlots.Add(attachToken, (attachSlot, attachOutput, attached));
                            attachRegistered = true;
                            attachLease = attachSlot.TryAcquire() ?? throw new InvalidOperationException("The attach owner is closing.");
                        }
                        startupCancellation.CancelAfter(RequestTimeout);
                        await attached.AttachPreparedAsync(points, functions, startupCancellation.Token).ConfigureAwait(false);
                        startupCancellation.Token.ThrowIfCancellationRequested();
                        lock (_lifetimeGate)
                        {
                            if (_shutdownRequested || attached.IsRetirementRequested || !_isUsable(attached))
                                throw new InvalidOperationException("The attach session cannot be published.");
                            if (!_sessions.TryAdd(attachToken, attached) || !_slots.TryAdd(attachToken, attachSlot)
                                || !_nativeSceneBindings.TryAdd(attachToken, attachBinding))
                            {
                                _sessions.TryRemove(new KeyValuePair<string, NetCoreDbgSession>(attachToken, attached));
                                _slots.TryRemove(new KeyValuePair<string, SessionSlot>(attachToken, attachSlot));
                                _nativeSceneBindings.TryRemove(new KeyValuePair<string, NativeSceneSessionBinding>(attachToken, attachBinding));
                                throw new InvalidOperationException("The debug-session token is already registered.");
                            }
                            attached.RetirementRequested += retiring => OnRetirementRequested(attachToken, retiring);
                            if (attached.IsRetirementRequested || !_isUsable(attached))
                                throw new InvalidOperationException("The attach session retired before publication.");
                            attachSucceeded = true;
                        }
                    }
                    catch (Exception exception)
                    {
                        if (OperatingSystem.IsMacOS()) attachDiagnostic = NativeStartupDiagnostic.Describe(exception);
                        if (exception is DapStartupCleanupException startupCleanup) RecordStartupCleanupException(startupCleanup, new CleanupAuthority(true, muxId));
                        else _ = TryRetainAttachStartupResource(exception, new CleanupAuthority(true, muxId));
                    }
                    finally
                    {
                        attachLease?.Dispose();
                        if (!attachSucceeded)
                        {
                            if (attachRegistered)
                            {
                                lock (_lifetimeGate)
                                {
                                    _sessions.TryRemove(new KeyValuePair<string, NetCoreDbgSession>(attachToken, attached!));
                                    _slots.TryRemove(new KeyValuePair<string, SessionSlot>(attachToken, attachSlot!));
                                    _nativeSceneBindings.TryRemove(new KeyValuePair<string, NativeSceneSessionBinding>(attachToken, attachBinding!));
                                }
                                _ = attachSlot!.CloseAndDrainAsync();
                            }
                            else
                            {
                                try { await DisposeUnpublishedResourcesAsync(attached, attachBinding, CancellationToken.None, new CleanupAuthority(true, muxId)).ConfigureAwait(false); }
                                catch (Exception cleanupFailure) when (cleanupFailure is SessionCleanupUnconfirmedException) { }
                                catch (Exception cleanupFailure) { RecordStartCleanupFailure(cleanupFailure); }
                            }
                        }
                        lock (_lifetimeGate) if (--_starts == 0) _startsDrained?.TrySetResult(true);
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                        _legacyStarting = false;
                    }
                    if (attachSucceeded)
                    {
                        lock (_lifetimeGate)
                        {
                            if (_shutdownRequested || cancellationToken.IsCancellationRequested || attachSlot!.IsClosing)
                            {
                                attachSucceeded = false;
                                _sessions.TryRemove(new KeyValuePair<string, NetCoreDbgSession>(attachToken, attached!));
                                _slots.TryRemove(new KeyValuePair<string, SessionSlot>(attachToken, attachSlot!));
                                _nativeSceneBindings.TryRemove(new KeyValuePair<string, NativeSceneSessionBinding>(attachToken, attachBinding!));
                                _ = attachSlot!.CloseAndDrainAsync();
                            }
                        }
                    }
                    if (attachRegistered)
                    {
                        _legacySessionId = attachToken;
                        _legacyInitialInspectionRevision = _legacyInspectionRevision;
                        _legacyAttachSession = attached;
                        _legacyAttachSlot = attachSlot;
                        _legacyAttachClosing = !attachSucceeded;
                    }
                    if (!attachSucceeded)
                    {
                        if (attachResources is not null) _legacyResources.Discard(attachResources);
                        if (!attachRegistered) { _legacyHasOwner = false; _legacyOwner = null; }
                        const string attachUnknown = "Attach outcome and cleanup are unconfirmed; do not retry automatically.";
                        const string attachRefused = "Attach preparation failed.";
                        if (attachDiagnostic is not null)
                            return attachRegistered ? LegacyUncertainError(attachUnknown, "unknown", new { diagnostic = attachDiagnostic }) :
                                LegacyError(attachRefused, "unknown", new { diagnostic = attachDiagnostic });
                        return attachRegistered ? LegacyUncertainError(attachUnknown, "unknown") : LegacyError(attachRefused, "unknown");
                    }
                    _legacyBreakpointObserverSession = attached;
                    ReconcileLegacyFunctionBreakpoints();
                    _legacyBreakpointObservationsIncomplete = false;
                    _legacyUnconfirmedBreakpointFiles.Clear();
                    _legacyUnconfirmedBreakpointOverflow = false;
                    _legacyResources.Publish(attachResources!, attachToken);
                    ScheduleLegacyTrace(attachGeneration);
                    var attachState = LegacySnapshot().State;
                    return Result(new
                    {
                        state = attachState,
                        next_actions = LegacyActions(attachState),
                        message = LegacyStateMessage(attachState),
                        data = new { success = true, processId },
                        warning = "ATTACH MODE HAS LIMITED FUNCTIONALITY. Stack traces may be incomplete due to netcoredbg limitation. For reliable debugging, use start_debug instead."
                    }, false);
                }
                if (name == StartDebug)
                    return WithHeldModifierRetirementWarning(await StartLegacyUnderGateAsync(context, arguments, muxId, restarting,
                        cancellationToken, progress: progressTarget).ConfigureAwait(false), modifierCleanupWarning);
                if (name == GetBuildDiagnostics)
                {
                    if (arguments.TryGetValue("include_warnings", out var include) && include.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                        return LegacyError("Invalid include_warnings.");
                    LegacyBuildSnapshot? buildSnapshot;
                    string? unavailable;
                    lock (_lifetimeGate) { buildSnapshot = _legacyBuildSnapshot; unavailable = _legacyBuildUnavailable; }
                    if (buildSnapshot is null) return LegacyResponse(new { message = unavailable ?? "No build has been performed yet." });
                    var includeWarnings = !arguments.TryGetValue("include_warnings", out include) || include.ValueKind == JsonValueKind.True;
                    var capturedGeneration = _legacySessionGeneration;
                    var capturedState = LegacySnapshot().State;
                    _legacyGate.Release();
                    gateHeld = false;
                    var parsed = await Task.Run(() => LegacyBuildResponse(buildSnapshot, capturedState, GetBuildDiagnostics,
                        includeWarnings, cancellationToken), cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                    gateHeld = true;
                    lock (_lifetimeGate)
                        if (!ReferenceEquals(buildSnapshot, _legacyBuildSnapshot))
                            return LegacyError("Build result changed before diagnostics completed.");
                    if (capturedGeneration != _legacySessionGeneration || capturedState != LegacySnapshot().State)
                        return LegacyError("Debug session changed before diagnostics completed.");
                    cancellationToken.ThrowIfCancellationRequested();
                    return parsed;
                }
                if (LegacyRuntimeSmokeFacade.IsTool(name))
                {
                    JsonObject data;
                    if (name is RuntimeSmokeValidatePlan or "runtime_smoke_validate_probe" or "runtime_smoke_run_probe" or "runtime_smoke_run_plan" or "runtime_smoke_start")
                    {
                        var generation = _legacySessionGeneration;
                        _legacyGate.Release();
                        gateHeld = false;
                        var prepared = await Task.Run(() => _legacySmoke.PrepareAsync(name, arguments,
                            token => ProjectRootResolver.ResolveAsync(context.Server, token, context.Params.InputResponses,
                                context.JsonRpcRequest.Context?.ProtocolVersion), cancellationToken), cancellationToken).ConfigureAwait(false);
                        await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                        gateHeld = true;
                        var readOnly = name is RuntimeSmokeValidatePlan or "runtime_smoke_validate_probe";
                        if (!readOnly &&
                            (generation != _legacySessionGeneration || _legacyStarting || _legacyStopping || (_legacyHasOwner && _legacyOwner != muxId)))
                            return LegacyError("Debug session changed before runtime smoke admission.");
                        if (readOnly) data = prepared.Data;
                        else
                        {
                            if (_legacySessionId is not null && LegacyRuntimeSmokeFileRunner.UsesOwnedLaunch(prepared.Plan))
                                return LegacyError("Runtime smoke baseline launch requires an idle debugger.");
                            var (effect, observer) = CreateLegacySmokeBindings(prepared.Plan, generation, _legacySessionId, muxId, prepared.ProjectRoot, context.JsonRpcRequest.Id);
                            Func<JsonObject, CancellationToken, Task<JsonObject>>? runner = observer is null && effect is null ? null :
                                (plan, token) => LegacyRuntimeSmokeFileRunner.RunAsync(plan, token, observer, effect);
                            data = _legacySmoke.Start(name, prepared, muxId, runner, effect);
                        }
                        LegacyRuntimeSmokeAgentGuidance.ApplyAdmission(name, arguments, data);
                    }
                    else if (name == "runtime_smoke_cleanup_contract")
                        data = _legacySmoke.CleanupContract(muxId, _legacyGroups.Count == 0 && _legacyBreakpointSessionId is null ? _legacyOutputEvidence.Clear : null);
                    else if (name is "runtime_smoke_evidence_bundle" or "runtime_smoke_tail_events" or "runtime_smoke_mark_event_cursor" or "runtime_smoke_get_event_delta")
                    {
                        var sources = name is "runtime_smoke_mark_event_cursor" or "runtime_smoke_get_event_delta"
                            ? CaptureLegacySmokeCursorSources() : default;
                        data = _legacySmoke.Observe(name, arguments, muxId, sources.Output, sources.Trace);
                    }
                    else
                    {
                        if (!arguments.TryGetValue("run_id", out var runIdValue) || runIdValue.ValueKind != JsonValueKind.String ||
                            string.IsNullOrEmpty(runIdValue.GetString()) || runIdValue.GetString()!.Length > 128)
                            return LegacyError("A valid run_id is required.");
                        var runId = runIdValue.GetString()!;
                        if (name == "runtime_smoke_get_result") data = _legacySmoke.GetResult(runId, muxId);
                        else
                        {
                            _legacyGate.Release();
                            gateHeld = false;
                            data = name == "runtime_smoke_wait_for_result"
                                ? await _legacySmoke.WaitAsync(runId, muxId, arguments, cancellationToken).ConfigureAwait(false)
                                : await _legacySmoke.StopAsync(runId, muxId, cancellationToken).ConfigureAwait(false);
                            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                            gateHeld = true;
                        }
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    var state = LegacySnapshot().State;
                    var next = data["next_actions"] is JsonArray proposed
                        ? proposed.Select(static item => item!.GetValue<string>()).ToArray()
                        : (name is "runtime_smoke_run_plan" or "runtime_smoke_run_probe") && data["status"]?.GetValue<string>() == "RUNNING"
                            ? ["runtime_smoke_evidence_bundle", "runtime_smoke_wait_for_result",
                                "runtime_smoke_tail_events", "runtime_smoke_get_result", "runtime_smoke_stop"]
                        : name == RuntimeSmokeValidatePlan
                            ? data["can_run"]?.GetValue<bool>() != true
                                ? new[] { RuntimeSmokeValidatePlan }
                                : data["plan_source"]?["kind"]?.GetValue<string>() == "file"
                                    ? new[] { "runtime_smoke_run_plan" }
                                    : new[] { "runtime_smoke_run_plan", "runtime_smoke_start", "run_runtime_smoke" }
                        : name == "runtime_smoke_run_plan" && data["run_id"] is null
                            ? new[] { "runtime_smoke_validate_plan", "runtime_smoke_run_plan" }
                        : name == "runtime_smoke_validate_probe" && data["can_run"]?.GetValue<bool>() == true
                            ? new[] { "runtime_smoke_run_probe", "runtime_smoke_validate_plan" }
                            : data["run_id"] is not null
                                ? new[] { "runtime_smoke_wait_for_result", "runtime_smoke_get_result", "runtime_smoke_stop" }
                                : new[] { "runtime_smoke_validate_probe", "runtime_smoke_validate_plan" };
                    if (name is "runtime_smoke_wait_for_result" or "runtime_smoke_evidence_bundle" or "runtime_smoke_get_event_delta")
                    {
                        _legacyGate.Release();
                        gateHeld = false;
                        _legacySmoke.AttachEvidencePack(data, muxId);
                    }
                    var response = Result(new { state, next_actions = ExtendLegacyActions(state, next), message = "Native runtime smoke result.", data }, false);
                    return response.StructuredContent is { } body && Encoding.UTF8.GetByteCount(body.GetRawText()) <= MaximumSerializedInspectionBytes
                        ? response : LegacyError("Runtime smoke result exceeds 256 KiB.", state);
                }
                if (name == RunRuntimeSmoke)
                {
                    if (arguments.TryGetValue("plan", out var value) && value.ValueKind is not (JsonValueKind.Null or JsonValueKind.Object))
                        return LegacyError("Unsupported or invalid argument.");
                    JsonObject data;
                    if (value.ValueKind != JsonValueKind.Object)
                    {
                        data = LegacyRuntimeSmokeValidation.ValidateNative(null);
                        data["validation_errors"] = new JsonArray("provide an inline runtime smoke plan object in plan");
                        data["accepted_input"] = new JsonObject { ["plan"] = "inline JSON object" };
                    }
                    else
                    {
                        var plan = JsonNode.Parse(value.GetRawText());
                        var generation = _legacySessionGeneration;
                        var sessionIdAtAdmission = _legacySessionId;
                        string? projectRoot = null;
                        var needsLaunch = LegacyRuntimeSmokeFileRunner.UsesOwnedLaunch(plan);
                        if (LegacyRuntimeSmokeFileRunner.RequiresProjectRoot(plan) &&
                            (bool?)LegacyRuntimeSmokeFileRunner.Validate(plan)["can_run"] == true)
                        {
                            if (needsLaunch && sessionIdAtAdmission is not null)
                                return LegacyError("Runtime smoke baseline launch requires an idle debugger.");
                            _legacyGate.Release();
                            gateHeld = false;
                            projectRoot = await ProjectRootResolver.ResolveAsync(context.Server, cancellationToken,
                                context.Params.InputResponses, context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                            gateHeld = true;
                            if (generation != _legacySessionGeneration || sessionIdAtAdmission != _legacySessionId || _legacyStarting ||
                                _legacyStopping || _legacyAttachClosing || (_legacyHasOwner && _legacyOwner != muxId))
                                return LegacyError("Debug session changed before runtime smoke admission.");
                        }
                        var (effect, observer) = CreateLegacySmokeBindings(plan, generation, sessionIdAtAdmission, muxId, projectRoot, context.JsonRpcRequest.Id);
                        var run = _legacySmoke.RunDirectAsync(plan, observer, muxId, effect, cancellationToken);
                        _legacyGate.Release();
                        gateHeld = false;
                        try
                        {
                            data = await run.ConfigureAwait(false);
                        }
                        catch (LegacyJsonPathException ex) when (ex.Kind == LegacyJsonPathErrorKind.Evaluation)
                        {
                            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                            gateHeld = true;
                            return LegacySmokeApplicationError(ex.Message, LegacySnapshot().State);
                        }
                        await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                        gateHeld = true;
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    var state = LegacySnapshot().State;
                    var next = ExtendLegacyActions(state, [VerifyDebugFreshness, HygienePreflight, RuntimeSmokeValidatePlan]);
                    var response = Result(new { state, next_actions = next, message = "Native runtime smoke result.", data }, false);
                    return response.StructuredContent is { } body && Encoding.UTF8.GetByteCount(body.GetRawText()) <= MaximumSerializedInspectionBytes
                        ? response : LegacyError("Runtime smoke result exceeds 256 KiB.", state);
                }
                if (name == InspectLaunchCompatibility)
                {
                    if (!arguments.TryGetValue("program", out var requestedProgram) || requestedProgram.ValueKind != JsonValueKind.String
                        || string.IsNullOrWhiteSpace(requestedProgram.GetString())) return LegacyError("A program is required.");
                    var programPath = requestedProgram.GetString()!;
                    _legacyGate.Release();
                    gateHeld = false;
                    var root = await ProjectRootResolver.ResolveAsync(context.Server, cancellationToken,
                        context.Params.InputResponses, context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                    object? data = null;
                    string? error = null;
                    if (root is null) error = "Resolved project root is required for launch inspection.";
                    else
                    {
                        try { data = await Task.Run(() => LegacyLaunchCompatibility.Inspect(root, programPath, ResolveLegacyDebuggerPath()), cancellationToken).ConfigureAwait(false); }
                        catch (Exception exception) when (exception is ArgumentException or NotSupportedException or PathTooLongException or IOException or UnauthorizedAccessException)
                        { error = exception.Message; }
                    }
                    await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                    gateHeld = true;
                    if (error is not null) return LegacyError(error);
                    cancellationToken.ThrowIfCancellationRequested();
                    return LegacyBoundedUtilityResponse(data!, LegacySnapshot().State);
                }
                if (name == VerifyDebugFreshness)
                {
                    if (_legacyStarting || _legacyStopping || _legacyAttachClosing) return LegacyError("A debug session transition is in progress.");
                    var freshnessGeneration = _legacySessionGeneration;
                    var freshnessSessionId = _legacySessionId;
                    var projectPath = freshnessSessionId is not null && _legacyAttachSession is null ? _legacyResolvedLaunch?.ProjectRoot : null;
                    _legacyGate.Release();
                    gateHeld = false;
                    if (projectPath is null)
                        projectPath = await ProjectRootResolver.ResolveAsync(context.Server, cancellationToken,
                            context.Params.InputResponses, context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                    gateHeld = true;
                    var (data, error) = await VerifyLegacyFreshnessUnderGateAsync(freshnessArguments!, projectPath, freshnessGeneration,
                        freshnessSessionId, muxId, FreshnessUse.Direct, cancellationToken).ConfigureAwait(false);
                    if (error is not null) return LegacyError(error.Reason);
                    cancellationToken.ThrowIfCancellationRequested();
                    return LegacyBoundedUtilityResponse(data!, LegacySnapshot().State);
                }
                if (name == GetDebugState)
                {
                    var snapshot = LegacySnapshot();
                    string? warning = null;
                    if (!_legacyStarting && !_legacyStopping && !_legacyAttachClosing)
                    {
                        try
                        {
                            var full = CreateLegacyResourceState();
                            var serialized = JsonSerializer.Serialize(new
                            {
                                state = full.State,
                                next_actions = LegacyActions(full.State),
                                message = LegacyStateMessage(full.State),
                                data = full.Data,
                            });
                            if (Encoding.UTF8.GetByteCount(serialized) <= MaximumSerializedInspectionBytes)
                                return SerializedResult(serialized, false);
                            warning = "Full debug state exceeds the native response limit; only execution state is returned.";
                        }
                        catch (McpProtocolException exception)
                        {
                            if (snapshot.State == "idle") return LegacyError(exception.Message, "unknown");
                            warning = "Full debug state is unavailable; only execution state is returned.";
                        }
                    }
                    else
                    {
                        warning = "Full debug state is unavailable during a session transition; only execution state is returned.";
                    }

                    snapshot = LegacySnapshot();
                    var partial = new
                    {
                        state = snapshot.State,
                        execState = snapshot.State == "stopped" ? snapshot.Reason switch
                        {
                            "breakpoint" or "function breakpoint" or "data breakpoint" or "entry" => "stopped-at-breakpoint",
                            "exception" => "stopped-at-exception",
                            "step" => "stepping",
                            "pause" => "stopped-at-pause",
                            _ => "stopped-other",
                        } : snapshot.State,
                        currentThreadId = snapshot.ThreadId,
                        stopReason = snapshot.Reason,
                        exitCode = snapshot.ExitCode
                    };
                    return Result(new
                    {
                        state = snapshot.State,
                        next_actions = LegacyActions(snapshot.State),
                        message = LegacyStateMessage(snapshot.State),
                        data = partial,
                        warning,
                    }, false);
                }
                if (name == DebuggeeActivity)
                {
                    long windowMs = 1000;
                    if (arguments.TryGetValue("window_ms", out var window) &&
                        (window.ValueKind != JsonValueKind.Number || !window.TryGetInt64(out windowMs) || windowMs is < 1 or > 30000))
                        return LegacyError("window_ms must be an integer from 1 to 30000");
                    if (_legacyStarting || _legacyStopping || _legacySessionId is not { } activityId ||
                        !_sessions.TryGetValue(activityId, out var activitySession))
                        return LegacyError("debuggee_activity requires state RUNNING");
                    var before = activitySession.CaptureLegacyActivity();
                    if (ProjectLegacyState(before.State).State != "running" || !_isUsable(activitySession))
                        return LegacyError("debuggee_activity requires state RUNNING");
                    var generation = _legacySessionGeneration;
                    var traceBefore = _legacyTraceAppendCount;
                    _legacyGate.Release();
                    gateHeld = false;
                    await Task.Delay((int)windowMs, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                    gateHeld = true;
                    cancellationToken.ThrowIfCancellationRequested();
                    var after = activitySession.CaptureLegacyActivity();
                    var end = ProjectLegacyState(after.State);
                    if (_legacySessionGeneration != generation || _legacySessionId != activityId || _legacyStarting || _legacyStopping ||
                        end.State is not ("running" or "stopped" or "terminated") ||
                        (end.State != "terminated" && (!_sessions.TryGetValue(activityId, out var currentActivity) ||
                            !ReferenceEquals(currentActivity, activitySession) || !_isUsable(activitySession))) ||
                        (end.State == "terminated" && LegacySnapshot(activityId).State != "terminated"))
                        return LegacyError("debug session changed during activity window");
                    var continued = after.Continued - before.Continued;
                    var stopped = after.Stopped - before.Stopped;
                    var steps = after.StepStops - before.StepStops;
                    var output = after.Output - before.Output;
                    var added = after.ModuleNew - before.ModuleNew;
                    var changed = after.ModuleChanged - before.ModuleChanged;
                    var removed = after.ModuleRemoved - before.ModuleRemoved;
                    var traceEntries = _legacyTraceAppendCount - traceBefore;
                    var signals = new List<string>();
                    if (continued > 0) signals.Add("continuedEvents");
                    if (stopped > 0) signals.Add("stoppedEvents");
                    if (steps > 0) signals.Add("stepStops");
                    if (output > 0) signals.Add("outputEvents");
                    if (added > 0) signals.Add("moduleEvents.new");
                    if (changed > 0) signals.Add("moduleEvents.changed");
                    if (removed > 0) signals.Add("moduleEvents.removed");
                    if (traceEntries > 0) signals.Add("traceEntries");
                    static object ActivityState(DapSessionState state, int? pid)
                    {
                        var projected = ProjectLegacyState(state);
                        var execution = projected.State == "stopped" ? projected.Reason switch
                        {
                            "breakpoint" or "function breakpoint" or "data breakpoint" or "entry" => "stopped-at-breakpoint",
                            "exception" => "stopped-at-exception",
                            "step" => "stepping",
                            "pause" => "stopped-at-pause",
                            _ => "stopped-other"
                        } : projected.State;
                        return new { state = projected.State, execState = execution, stopReason = projected.Reason, debuggeePid = pid };
                    }
                    return LegacyResponse(new
                    {
                        windowMs,
                        startedAt = before.CapturedAt,
                        endedAt = after.CapturedAt,
                        elapsedMs = (after.CapturedAt - before.CapturedAt) * 1000,
                        start = ActivityState(before.State, before.ProcessId),
                        end = ActivityState(after.State, after.ProcessId),
                        deltas = new
                        {
                            continuedEvents = continued,
                            stoppedEvents = stopped,
                            stepStops = steps,
                            outputEvents = output,
                            moduleEvents = new { total = added + changed + removed, @new = added, changed, removed },
                            traceEntries
                        },
                        observedActivity = signals.Count != 0,
                        activitySignals = signals,
                        instructionsExecuted = new { available = false, reason = "The current NetCoreDbg/DAP capability surface exposes no executed-instruction counter." }
                    }, end.State);
                }
                if (name is SearchOutput or "output_checkpoint" or "output_assert_since")
                {
                    if (_legacyStarting || _legacyStopping) return LegacyError("A debug session transition is in progress.");
                    DapOutputBuffer? buffer = null;
                    if (_legacySessionId is { } outputSession)
                    {
                        lock (_lifetimeGate)
                        {
                            if (!_outputs.TryGetValue(outputSession, out var lifetime)) return LegacyError("Output is unavailable.");
                            buffer = lifetime.Buffer;
                        }
                    }
                    else if (name is "output_checkpoint" or "output_assert_since")
                    {
                        lock (_lifetimeGate)
                        {
                            if (HasUnconfirmedStartCleanup || _buildCleanupUnconfirmed || _starts != 0 || _ownedSlots.Count != 0)
                                return LegacyUncertainError("Debug session cleanup is unconfirmed.", LegacySnapshot().State);
                        }
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    return LegacyOutputOperation(name, arguments, buffer, cancellationToken);
                }
                if (_legacySessionId is null && name is (GetOutput or GetOutputTail))
                {
                    var idleArguments = LegacyRequest(name, "idle", arguments).Arguments;
                    if (name == GetOutput)
                        return TryReadOutputArguments(idleArguments, out _, out _, out _)
                            ? LegacyResponse(new { output = string.Empty }) : LegacyError("Unsupported or invalid argument.");
                    return TryReadOutputTailArguments(idleArguments, out _, out _, out _)
                        ? LegacyResponse(new { total_lines = 0, returned_lines = 0, output = string.Empty })
                        : LegacyError("Unsupported or invalid argument.");
                }
                if (name is "list_snapshots" or "diff_snapshots")
                    return LegacyStoredSnapshots(name, arguments);
                if (name is "create_snapshot" or "analyze_collection" or "summarize_object")
                {
                    if (name == "create_snapshot" && arguments.TryGetValue("name", out var snapshotName)
                        && snapshotName.ValueKind == JsonValueKind.String && snapshotName.GetString() is { } requestedName
                        && _utilitySnapshots.ContainsKey(requestedName)) return LegacyError(DuplicateSnapshotError(requestedName));
                    if (_legacySessionId is not { } utilitySession || !_sessions.TryGetValue(utilitySession, out var utilityOwner)
                        || !_slots.TryGetValue(utilitySession, out var utilitySlot)) return LegacyError("No active debug session.");
                    var captured = utilityOwner.CaptureStoppedContext();
                    if (captured is null) return LegacyError("No current stopped context.");
                    if (name != "create_snapshot" && (_legacyInspectionSessionId != utilitySession
                        || !StringComparer.Ordinal.Equals(_legacyInspectionMuxId, muxId)
                        || !StringComparer.Ordinal.Equals(_legacyInspectionContextId, captured.Value.Context)))
                        return LegacyError("Call get_call_stack for the current stopped context first.");
                    var revision = _legacyInspectionRevision;
                    _legacyCompositeEvaluations++;
                    compositeEvaluationHeld = true;
                    _legacyGate.Release();
                    gateHeld = false;
                    var utility = await ReadLegacyUtilityAsync(name, arguments, utilityOwner, utilitySlot, captured.Value.State.CurrentThreadId!.Value,
                        captured.Value.Context, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    cancellationToken.ThrowIfCancellationRequested();
                    if (_legacySessionId != utilitySession || revision != _legacyInspectionRevision
                        || !_sessions.TryGetValue(utilitySession, out var currentUtility) || !ReferenceEquals(currentUtility, utilityOwner))
                        return LegacyError("Stopped inspection context changed before the operation completed.", "unknown");
                    return utilityOwner.WithLegacyBreakpointLock(() =>
                    {
                        if (!utilityOwner.IsStoppedContextCurrent(captured.Value.State.CurrentThreadId!.Value, captured.Value.Context))
                            return LegacyError("Stopped inspection context changed before the operation completed.", "unknown");
                        if (utility.Error is not null) return LegacyError(utility.Error, "stopped");
                        var response = LegacyBoundedUtilityResponse(utility.Data!, "stopped");
                        if (response.StructuredContent is { } failure && failure.TryGetProperty("error", out _)) return response;
                        if (utility.Snapshot is { } snapshot)
                        {
                            if (_utilitySnapshots.ContainsKey(snapshot.Name)) return LegacyError(DuplicateSnapshotError(snapshot.Name), "stopped");
                            if (!TryUtilityLimits(out var maxSnapshots, out _)) return LegacyError("Invalid snapshot limits.", "stopped");
                            while (_utilitySnapshots.Count >= maxSnapshots) _utilitySnapshots.Remove(_utilitySnapshotOrder.Dequeue());
                            _utilitySnapshots.Add(snapshot.Name, snapshot);
                            _utilitySnapshotOrder.Enqueue(snapshot.Name);
                        }
                        return response;
                    });
                }
                if (cleanupForce && _legacySessionId is null)
                {
                    KeyValuePair<string, (SessionSlot Slot, OutputLifetime Output, NetCoreDbgSession Session)>[] orphaned;
                    NetCoreDbgSession[] failedStarts;
                    NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchOwner[] failedLaunches;
                    NetCoreDbgSession.FailedConstructedLaunchOwner[] failedConstructed;
                    PendingStartupResource[] failedStages;
                    bool foreignRetained;
                    lock (_lifetimeGate)
                    {
                        orphaned = _ownedSlots.ToArray();
                        failedStarts = _failedStartOwners.ToArray();
                        failedLaunches = _failedLaunchOwners.ToArray();
                        failedConstructed = _failedConstructedOwners.ToArray();
                        failedStages = _failedStartupResources.ToArray();
                        foreignRetained = _failedStartAuthorities.Values.Concat(_failedLaunchAuthorities.Values)
                            .Concat(_failedConstructedAuthorities.Values).Concat(_failedStartupResourceAuthorities.Values)
                            .Any(authority => !authority.IsLegacy || !StringComparer.Ordinal.Equals(authority.MuxId, muxId));
                    }
                    if (foreignRetained || (orphaned.Length > 0 && (!_legacyHasOwner || _legacyOwner != muxId)))
                        return WithModifierWarning(LegacyCleanupResult(cleanupObservations!, false, "Cleanup owner is unavailable or belongs to another agent."));
                    _legacySessionStopActive = true;
                    _legacyGate.Release();
                    gateHeld = false;
                    try
                    {
                        foreach (var entry in orphaned)
                        {
                            var close = entry.Value.Slot.CloseAndDrainAsync();
                            _ = CompleteRetirementAsync(entry.Key, entry.Value.Session, entry.Value.Slot, entry.Value.Output, close);
                            await Task.WhenAny(close, Task.Delay(StopTimeout)).ConfigureAwait(false);
                            if (close.IsFaulted) _ = close.Exception;
                        }
                        foreach (var owner in failedStarts)
                        {
                            try
                            {
                                await owner.StopForOwnerAsync(CancellationToken.None).ConfigureAwait(false);
                                lock (_lifetimeGate) { _failedStartOwners.Remove(owner); _failedStartAuthorities.Remove(owner); }
                            }
                            catch (Exception) { }
                        }
                        foreach (var owner in failedLaunches)
                        {
                            try
                            {
                                await Task.Run(owner.Cleanup).ConfigureAwait(false);
                                lock (_lifetimeGate) { _failedLaunchOwners.Remove(owner); _failedLaunchAuthorities.Remove(owner); }
                            }
                            catch (Exception) { }
                        }
                        foreach (var owner in failedConstructed)
                        {
                            try
                            {
                                await owner.CleanupAsync().ConfigureAwait(false);
                                lock (_lifetimeGate) { _failedConstructedOwners.Remove(owner); _failedConstructedAuthorities.Remove(owner); }
                            }
                            catch (Exception) { }
                        }
                        foreach (var owner in failedStages)
                        {
                            try
                            {
                                await owner.CleanupAsync().ConfigureAwait(false);
                                lock (_lifetimeGate) { _failedStartupResources.Remove(owner); _failedStartupResourceAuthorities.Remove(owner); }
                            }
                            catch (Exception) { }
                        }
                    }
                    finally
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                        _legacySessionStopActive = false;
                    }
                    return WithModifierWarning(smokeDrainPending
                        ? LegacyCleanupResult(cleanupObservations!, false, "Debugger cleanup finished; runtime smoke is still draining.")
                        : LegacyCleanupResult(cleanupObservations!, true));
                }
                if (name == StopDebug && _legacySessionId is null)
                {
                    if (_legacyBreakpointSessionId is not null)
                        return WithModifierWarning(LegacyError("A breakpoint update is still settling."));
                    if (!LegacyIdleCleanupConfirmed())
                        return WithModifierWarning(LegacyUncertainError("Debug session cleanup is unconfirmed.", LegacySnapshot().State));
                    if (cancellationToken.IsCancellationRequested && modifierCleanupWarning is not null)
                        return WithModifierWarning(LegacyError("Debugger stop was cancelled before dispatch."));
                    cancellationToken.ThrowIfCancellationRequested();
                    _legacyOutputEvidence.Clear();
                    ClearLegacyGroupsAfterConfirmedStop();
                    if (smokeDrainPending)
                        return WithModifierWarning(LegacyError("Debugger is idle; runtime smoke is still draining.", "idle"));
                    _legacyResources.PublishIdleReset();
                    return WithModifierWarning(LegacyResponse(new { success = true }));
                }
                if (_legacySessionId is null && name is (GetModules or GetProgress or GetThreads or GetLoadedSources))
                {
                    if (_legacyStarting || _legacyStopping || _legacyAttachClosing)
                        return LegacyError("Debug session transition is in progress.");
                    lock (_lifetimeGate)
                    {
                        if (HasUnconfirmedStartCleanup)
                            return LegacyUncertainError("Debug session cleanup is unconfirmed.", "unknown");
                    }
                    if (name == GetThreads) return WithModifierWarning(LegacyError("DAP client not running", "idle"));
                    if (name == GetLoadedSources) return WithModifierWarning(LegacyError(
                        "Adapter does not support loadedSources. This feature requires supportsLoadedSourcesRequest: true at initialize. Current netcoredbg builds usually do not advertise it.", "idle"));
                    return name == GetModules
                        ? LegacyResponse(new { modules = Array.Empty<object>(), count = 0 }, "idle")
                        : LegacyResponse(new { progress = Array.Empty<object>(), count = 0 }, "idle");
                }
                if (_legacySessionId is not { } sessionId) return WithModifierWarning(LegacyError("No active debug session."));
                if (name == QuickEvaluate)
                {
                    if (!arguments.TryGetValue("expression", out var expression) || expression.ValueKind != JsonValueKind.String
                        || expression.GetString() is not { } text || Encoding.UTF8.GetByteCount(text) > MaximumSerializedInspectionBytes)
                        return LegacyError("Invalid expression.");
                    int? frameId = null;
                    if (arguments.TryGetValue("frame_id", out var frame) && frame.ValueKind != JsonValueKind.Null)
                    {
                        if (!JsonIntegerInput.TryRead(frame, out var number) || number is < int.MinValue or > int.MaxValue)
                            return LegacyError("Invalid frame_id.");
                        frameId = (int)number;
                    }
                    if (!_sessions.TryGetValue(sessionId, out var quickSession) || !_slots.TryGetValue(sessionId, out var quickSlot))
                        return LegacyError("No active debug session.");
                    if (LegacySnapshot(sessionId).State != "running") return LegacyError("Program is not running; use evaluate_expression instead.");
                    if (_legacyTracePauseVeto) return LegacyError("A previous pause may still stop the program; use explicit execution control.");
                    var quickLease = quickSlot.TryAcquire();
                    if (quickLease is null) return LegacyError("No active debug session.");
                    using var quickCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
                    _stepOverRequests.TryAdd(context.JsonRpcRequest.Id, quickCancellation);
                    var quickPauseRevision = BeginLegacyQuickEvaluation();
                    compositeEvaluationHeld = true;
                    var close = false;
                    (DapEvaluateResult? Value, string? Error, bool Drain, bool Uncertain) evaluated;
                    try
                    {
                        using var operation = CancellationTokenSource.CreateLinkedTokenSource(quickCancellation.Token, quickLease.AbortToken);
                        var quickOperation = quickSession.QuickEvaluateAsync(text, frameId, operation.Token);
                        _legacyGate.Release();
                        gateHeld = false;
                        evaluated = await quickOperation.ConfigureAwait(false);
                        close = evaluated.Drain;
                    }
                    catch (Exception exception)
                    {
                        close = quickSession.RequiresInspectionDrain() || exception is DapPauseCanceledException { RequiresDrain: true }
                            or DapContinueCanceledException { RequiresDrain: true } || exception is not OperationCanceledException;
                        if (exception is OperationCanceledException && quickCancellation.IsCancellationRequested) throw;
                        evaluated = (null, "Quick evaluation failed or its outcome is unknown; do not retry automatically.", close, true);
                    }
                    finally
                    {
                        _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(context.JsonRpcRequest.Id, quickCancellation));
                        quickLease.Dispose();
                        if (close) await DrainAfterUncertainOperationAsync(quickSlot).ConfigureAwait(false);
                    }
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (_legacySessionId != sessionId || !_sessions.TryGetValue(sessionId, out var currentQuick) || !ReferenceEquals(currentQuick, quickSession))
                        return LegacyUncertainError("Quick evaluation outcome is unknown; do not retry automatically.", "unknown");
                    if (quickPauseRevision == _legacyTracePauseRevision
                        && (evaluated.Error is null || evaluated.Error == NetCoreDbgSession.QuickEvaluationFailedAfterResume))
                        _legacyTracePauseVeto = false;
                    if (evaluated.Error is not null) return LegacyError(evaluated.Error);
                    var value = evaluated.Value!;
                    return LegacyBoundedUtilityResponse(new { result = value.Result, type = value.Type ?? "", variablesReference = value.VariablesReference }, LegacySnapshot(sessionId).State);
                }
                var terminateFallback = false;
                if (name == TerminateDebug)
                {
                    if (!_sessions.TryGetValue(sessionId, out var terminatingSession) || !_slots.TryGetValue(sessionId, out var terminatingSlot))
                        return WithModifierWarning(LegacyError("No active debug session."));
                    if (terminatingSlot.IsAttached)
                        return WithModifierWarning(LegacyError("Cannot terminate an externally owned process. Use stop_debug for passive detach."));
                    using var lease = terminatingSlot.TryAcquire();
                    if (lease is null) return WithModifierWarning(LegacyError("No active debug session."));
                    cancellationToken.ThrowIfCancellationRequested();
                    var restore = terminatingSlot.RevokeStealthRestore();
                    _legacySessionStopActive = true;
                    _legacyGate.Release();
                    gateHeld = false;
                    string outcome;
                    try
                    {
                        using var linked = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                        await restore.ConfigureAwait(false);
                        outcome = await terminatingSession.TerminateLegacyAsync(linked.Token).ConfigureAwait(false);
                    }
                    finally
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                        _legacySessionStopActive = false;
                    }
                    if (_legacySessionId != sessionId)
                        return WithModifierWarning(LegacyUncertainError("Terminate outcome is unknown; do not retry automatically.", "unknown"));
                    if (outcome == "unsupported")
                    {
                        lease.Dispose();
                        terminateFallback = true;
                        name = StopDebug;
                    }
                    else
                    {
                        _legacyInspectionSessionId = null;
                        _legacyInspectionContextId = null;
                        _legacyInspectionMuxId = null;
                        _legacyCurrentFrameId = null;
                        _legacyInspectionRevision++;
                        var observed = outcome == "terminated" ? "terminated" : LegacySnapshot(sessionId).State;
                        if (outcome == "unknown")
                            return WithModifierWarning(LegacyUncertainError("Terminate outcome is unknown; do not retry automatically.", observed));
                        var message = outcome == "timeout" ? "Terminate sent but program did not exit within 10s." : "Program terminated gracefully.";
                        return WithModifierWarning(LegacyResponseWithMessage(new { state = observed }, observed, message));
                    }
                }
                if (name == StopDebug && _legacyAttachSession is not null && _legacyAttachSlot is { } attachedSlot)
                {
                    var passiveSession = _legacyAttachSession;
                    _legacyAttachClosing = true;
                    _legacySessionGeneration++;
                    _legacyInspectionSessionId = null;
                    _legacyInspectionContextId = null;
                    _legacyInspectionMuxId = null;
                    _legacyCurrentFrameId = null;
                    _legacyInspectionRevision++;
                    var retiredAttachResources = _legacyResources.Retire();
                    var close = attachedSlot.CloseAndDrainAsync();
                    _legacyGate.Release();
                    gateHeld = false;
                    try { await Task.WhenAny(close, Task.Delay(StopTimeout)).ConfigureAwait(false); }
                    finally
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                    }
                    if (close.IsCompletedSuccessfully && _legacySessionId == sessionId)
                    {
                        lock (_lifetimeGate) _outputs.Remove(sessionId);
                        _legacyOutputEvidence.Clear();
                        if (_legacyBreakpointObserverSession is { } breakpointSession)
                            breakpointSession.WithLegacyBreakpointLock(() =>
                            {
                                ReconcileLegacyBreakpointObservations(breakpointSession);
                                _legacyBreakpointObservationsIncomplete = LegacyHasSourceBreakpoints() && !breakpointSession.LegacyBreakpointEventsComplete;
                                return true;
                            });
                        ClearLegacyGroupsAfterConfirmedStop();
                        foreach (var key in _legacyBreakpointObservations.Keys.ToArray())
                            _legacyBreakpointObservations[key] = _legacyBreakpointObservations[key] with { HitCount = 0 };
                        _legacySessionId = null;
                        _legacyAttachSession = null;
                        _legacyAttachSlot = null;
                        _legacyAttachClosing = false;
                        _legacyBreakpointObserverSession = null;
                        _legacyHasOwner = false;
                        _legacyOwner = null;
                        _legacyResources.PublishIdleReset();
                        if (passiveSession.PassiveAdapterStopped && !smokeDrainPending)
                            return WithModifierWarning(cleanupForce ? LegacyCleanupResult(cleanupObservations!, true,
                                    "Debugger adapter stopped; CLR detach is unconfirmed.", "idle") :
                                LegacyResponseWithMessage(new { success = true }, "idle", "Debugger adapter stopped; CLR detach is unconfirmed."));
                        return WithModifierWarning(cleanupForce
                            ? LegacyCleanupResult(cleanupObservations!, false, "CLR detach is unconfirmed; adapter cleanup completed without proving detach." + (smokeDrainPending ? " Runtime smoke is still draining." : ""), "unknown")
                            : LegacyUncertainError("CLR detach is unconfirmed; adapter cleanup completed without proving detach." + (smokeDrainPending ? " Runtime smoke is still draining." : ""), "unknown"));
                    }
                    else if (close.IsFaulted) _ = close.Exception;
                    _legacyResources.Restore(retiredAttachResources);
                    return WithModifierWarning(cleanupForce
                        ? LegacyCleanupResult(cleanupObservations!, false, "CLR detach is unconfirmed; the attach owner is retained until safe cleanup." + (smokeDrainPending ? " Runtime smoke is still draining." : ""), "unknown")
                        : LegacyUncertainError("CLR detach is unconfirmed; the attach owner is retained until safe cleanup." + (smokeDrainPending ? " Runtime smoke is still draining." : ""), "unknown"));
                }
                var targetedStep = false;
                if (name == StepInto && arguments.Remove("target_id", out var target) && target.ValueKind != JsonValueKind.Null)
                {
                    if (!JsonIntegerInput.TryRead(target, out var targetNumber) || targetNumber is < int.MinValue or > int.MaxValue)
                        return LegacyError("Invalid target_id.");
                    if (arguments.TryGetValue("thread_id", out var targetThread) && targetThread.ValueKind != JsonValueKind.Null)
                    {
                        if (!JsonIntegerInput.TryRead(targetThread, out var targetThreadNumber) || targetThreadNumber is < int.MinValue or > int.MaxValue)
                            return LegacyError("Invalid thread_id.");
                        if (targetThreadNumber == 0) arguments["thread_id"] = JsonSerializer.SerializeToElement<int?>(null);
                    }
                    if (_legacyInspectionSessionId != sessionId || _legacyInspectionContextId is null || _legacyCurrentFrameId is null
                        || !StringComparer.Ordinal.Equals(_legacyInspectionMuxId, muxId))
                        return LegacyError("Call get_call_stack for the current stopped context first.");
                    arguments["target_id"] = JsonSerializer.SerializeToElement((int)targetNumber);
                    arguments["inspectionContextId"] = JsonSerializer.SerializeToElement(_legacyInspectionContextId);
                    targetedStep = true;
                }
                if (name == PauseExecution && arguments.Remove("thread_id", out var pauseThread))
                {
                    if (pauseThread.ValueKind == JsonValueKind.Null)
                        arguments["threadId"] = pauseThread;
                    else if (JsonIntegerInput.TryRead(pauseThread, out var threadNumber) && threadNumber is >= int.MinValue and <= int.MaxValue)
                        arguments["threadId"] = JsonSerializer.SerializeToElement((int)threadNumber);
                    else return LegacyError("Invalid thread_id.");
                }
                if (name == PauseExecution)
                {
                    if (_sessions.TryGetValue(sessionId, out var pauseSession)) pauseSession.VetoQuickPause();
                    _legacyTracePauseVeto = true;
                    _legacyTraceRevision++;
                    _legacyTracePauseRevision++;
                }
                if (name == GetExceptionInfo && arguments.TryGetValue("thread_id", out var exceptionThread)
                    && JsonIntegerInput.TryRead(exceptionThread, out var exceptionThreadNumber) && exceptionThreadNumber == 0)
                    arguments["thread_id"] = JsonSerializer.SerializeToElement<int?>(null);
                if (name == GetExceptionContext && !arguments.ContainsKey("max_inner_exceptions"))
                    arguments["max_inner_exceptions"] = JsonSerializer.SerializeToElement(5);
                var stackRevision = _legacyInspectionRevision;
                if (name is GetCallStack or StepOver or StepInto or StepOut or PauseExecution or ContinueExecution or StopDebug)
                {
                    _legacyInspectionSessionId = null;
                    _legacyInspectionContextId = null;
                    _legacyInspectionMuxId = null;
                    _legacyCurrentFrameId = null;
                    stackRevision = ++_legacyInspectionRevision;
                }
                if (name == GetCallStack)
                    arguments["includeInspectionContext"] = JsonSerializer.SerializeToElement(true);
                if (name == GetScopes && _legacyInspectionRevision == _legacyInitialInspectionRevision
                    && (!_legacyHasOwner || StringComparer.Ordinal.Equals(_legacyOwner, muxId))
                    && (!arguments.TryGetValue("frame_id", out var initialFrame) || initialFrame.ValueKind == JsonValueKind.Null
                        || JsonIntegerInput.TryRead(initialFrame, out var frameIndex) && frameIndex == 0)
                    && _sessions.TryGetValue(sessionId, out var initialSession)
                    && initialSession.CaptureStoppedContext() is { } initialStop)
                {
                    var stackRequest = LegacyRequest(GetCallStack, sessionId, new(StringComparer.Ordinal)
                    {
                        ["levels"] = JsonSerializer.SerializeToElement(1),
                        ["includeInspectionContext"] = JsonSerializer.SerializeToElement(true),
                    });
                    _legacyGate.Release();
                    gateHeld = false;
                    var firstStack = await GetCallStackAsync(stackRequest, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    cancellationToken.ThrowIfCancellationRequested();
                    if (_legacySessionId != sessionId || stackRevision != _legacyInspectionRevision
                        || _legacyHasOwner && !StringComparer.Ordinal.Equals(_legacyOwner, muxId)
                        || !_sessions.TryGetValue(sessionId, out var activeSession) || !ReferenceEquals(activeSession, initialSession)
                        || !initialSession.IsStoppedContextCurrent(initialStop.State.CurrentThreadId!.Value, initialStop.Context))
                        return LegacyInspectionChanged(name);
                    if (firstStack.IsError == true || firstStack.StructuredContent is not { } stackBody)
                        return LegacyNativeError(firstStack);
                    if (stackBody.GetProperty("inspectionContextId").GetString() != initialStop.Context)
                        return LegacyInspectionChanged(name);
                    var topFrames = stackBody.GetProperty("frames");
                    if (topFrames.GetArrayLength() == 0) return LegacyError("No current stack frame.");
                    stackRevision = ++_legacyInspectionRevision;
                    SelectLegacyFrame(sessionId, muxId, initialStop.Context, topFrames[0], initialStop.State.CurrentThreadId);
                }
                if (name is GetScopes or GetVariables or EvaluateExpression or SetVariable or GetStepInTargets)
                {
                    if (_legacyInspectionSessionId != sessionId || _legacyInspectionContextId is null || _legacyCurrentFrameId is null
                        || !StringComparer.Ordinal.Equals(_legacyInspectionMuxId, muxId))
                        return LegacyError("Call get_call_stack for the current stopped context first.");
                    if (name is GetVariables or SetVariable)
                    {
                        if (!arguments.Remove("variables_reference", out var reference)
                            || !JsonIntegerInput.TryRead(reference, out var referenceNumber)
                            || referenceNumber is < 1 or > int.MaxValue)
                            return LegacyError("A valid variables_reference is required.");
                        arguments["variablesReference"] = JsonSerializer.SerializeToElement((int)referenceNumber);
                    }
                    else
                    {
                        var selectedFrame = _legacyCurrentFrameId.Value;
                        if (arguments.Remove("frame_id", out var frame) && frame.ValueKind != JsonValueKind.Null)
                        {
                            if (!JsonIntegerInput.TryRead(frame, out var frameNumber) || frameNumber is < int.MinValue or > int.MaxValue)
                                return LegacyError("Invalid frame_id.");
                            if (frameNumber != 0) selectedFrame = (int)frameNumber;
                        }
                        arguments["frameId"] = JsonSerializer.SerializeToElement(selectedFrame);
                    }
                    arguments["inspectionContextId"] = JsonSerializer.SerializeToElement(_legacyInspectionContextId);
                    if (name == SetVariable)
                    {
                        _legacyInspectionSessionId = null;
                        _legacyInspectionContextId = null;
                        _legacyInspectionMuxId = null;
                        _legacyCurrentFrameId = null;
                        stackRevision = ++_legacyInspectionRevision;
                    }
                }
                if (name == ApplyCodeChange)
                {
                    _legacyInspectionSessionId = null;
                    _legacyInspectionContextId = null;
                    _legacyInspectionMuxId = null;
                    _legacyCurrentFrameId = null;
                    _legacyInspectionRevision++;
                }
                var inspectionContext = name is GetScopes or GetVariables or EvaluateExpression or GetStepInTargets ? _legacyInspectionContextId : null;
                NetCoreDbgSession? inspectionSession = null;
                if (name is GetCallStack or GetScopes or GetVariables or EvaluateExpression or SetVariable or GetExceptionInfo
                    or GetStepInTargets or GetModules or GetProgress or GetLoadedSources or GetStopContext or GetExceptionContext || targetedStep)
                {
                    if (!_sessions.TryGetValue(sessionId, out inspectionSession))
                        return LegacyError("No active debug session.");
                }
                var exceptionContext = name is GetExceptionInfo or GetStopContext or GetExceptionContext ? inspectionSession!.CaptureStoppedContext() : null;
                if (name is (GetExceptionInfo or GetStopContext or GetExceptionContext) && exceptionContext is null)
                    return LegacyError("No current stopped context.");
                var request = LegacyRequest(name, sessionId, arguments);
                if (name == StopDebug)
                {
                    if (cancellationToken.IsCancellationRequested && modifierCleanupWarning is not null)
                        return WithModifierWarning(LegacyError("Debugger stop was cancelled before dispatch."));
                    cancellationToken.ThrowIfCancellationRequested();
                    var stopped = await StopLegacyLaunchUnderGateAsync(sessionId, request).ConfigureAwait(false);
                    if (stopped.IsError == true)
                    {
                        if (cleanupForce)
                        {
                            var error = stopped.StructuredContent is { } failure && failure.TryGetProperty("error", out var value)
                                ? value.GetString() : "Debug session cleanup is unconfirmed.";
                            return WithModifierWarning(LegacyCleanupResult(cleanupObservations!, false, error));
                        }
                        return WithModifierWarning(LegacyNativeError(stopped));
                    }
                    if (smokeDrainPending)
                        return WithModifierWarning(cleanupForce
                            ? LegacyCleanupResult(cleanupObservations!, false, "Debugger stopped; runtime smoke is still draining.", "idle")
                            : LegacyError("Debugger stopped; runtime smoke is still draining.", "idle"));
                    if (cleanupForce) return WithModifierWarning(LegacyCleanupResult(cleanupObservations!, true));
                    return WithModifierWarning(terminateFallback
                        ? LegacyResponseWithMessage(new { state = "idle" }, "idle", "Adapter does not support terminate; used disconnect instead.")
                        : LegacyResponse(new { success = true }));
                }
                if (compositeMayEvaluate || name is WriteMemory or ApplyCodeChange)
                {
                    _legacyCompositeEvaluations++;
                    compositeEvaluationHeld = true;
                }
                if (_legacyTracePauseVeto && name is (ContinueExecution or StepOver or StepInto or StepOut))
                {
                    if (_legacyTraceResumePending is not null) return LegacyError("An execution request is still settling.");
                    traceResumePending = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                    _legacyTraceResumePending = traceResumePending;
                    _legacyTraceRevision++;
                    traceResumeRevision = _legacyTracePauseRevision;
                }
                LegacyTraceExecution? legacyExecution = name == ContinueExecution ? new(_legacySessionGeneration, muxId) : null;
                _legacyGate.Release();
                gateHeld = false;
                if (name == ApplyCodeChange)
                {
                    var enc = await LegacyApplyCodeChangeAsync(sessionId, encRoot!, encFile!, encEdits!, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (!StringComparer.Ordinal.Equals(_legacySessionId, sessionId))
                        return LegacyUncertainError("The debug session changed; the source or runtime may have changed. Do not retry automatically.", "unknown");
                    var state = LegacySnapshot(sessionId).State;
                    if (!enc.Success)
                        return LegacyError(enc.Error + (enc.BackupPath is null ? "" : $" Original backup: {enc.BackupPath}"), state);
                    return LegacyResponseWithMessage(new
                    {
                        success = true,
                        file = enc.File,
                        module = enc.Module,
                        deltas = new { metadata_path = enc.MetadataPath, il_path = enc.IlPath, pdb_path = enc.PdbPath },
                        apply = enc.Apply ?? JsonSerializer.SerializeToElement(new { }),
                        backup_path = enc.BackupPath,
                    }, state, "Code change applied. Select a fresh stack before inspection.");
                }
                if (name is ReadMemory or WriteMemory or Disassemble or GetLocations)
                {
                    var memory = name == WriteMemory
                        ? await LegacyWriteMemoryAsync(sessionId, arguments, cancellationToken).ConfigureAwait(false)
                        : await LegacyMemoryInspectionAsync(name, sessionId, arguments, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (!StringComparer.Ordinal.Equals(_legacySessionId, sessionId)) return LegacyInspectionChanged(name);
                    var state = LegacySnapshot(sessionId).State;
                    if (memory.Context is not null && (!_sessions.TryGetValue(sessionId, out var current) ||
                        !ReferenceEquals(current, memory.Session) || current.CaptureInspectionState(memory.Context) is null))
                        return LegacyInspectionChanged(name);
                    if (memory.Error is not null) return LegacyError(memory.Error, state);
                    return name == WriteMemory
                        ? LegacyResponseWithMessage(memory.Data!, state, "Memory write completed. Debuggee state may have changed.")
                        : LegacyBoundedUtilityResponse(memory.Data!, state);
                }
                var isExecution = name is StepOver or StepInto or StepOut or ContinueExecution;
                using var executionProgress = isExecution && LegacyCompat && context.Params.ProgressToken is { } executionToken
                    ? new LegacyExecutionProgress(context.Server, executionToken) : null;
                var legacyStop = isExecution ? new LegacyExecutionObservation { Progress = executionProgress } : null;
                if (executionProgress is not null)
                    await executionProgress.StartAsync(name, cancellationToken).ConfigureAwait(false);
                Action? onAcknowledged = executionProgress is null ? null : executionProgress.Acknowledge;
                var execution = name switch
                {
                    StepOver => StepAsync(request, context.JsonRpcRequest.Id, DapStepKind.Over, cancellationToken, legacyStop, onAcknowledged),
                    StepInto => StepAsync(request, context.JsonRpcRequest.Id, DapStepKind.Into, cancellationToken, legacyStop, onAcknowledged),
                    StepOut => StepAsync(request, context.JsonRpcRequest.Id, DapStepKind.Out, cancellationToken, legacyStop, onAcknowledged),
                    ContinueExecution => ContinueAsync(request, context.JsonRpcRequest.Id, cancellationToken, legacyStop,
                        traceResumePending, traceResumeRevision, onAcknowledged, legacyExecution),
                    _ => default,
                };
                var result = legacyStop is not null
                    ? executionProgress is null ? await execution.ConfigureAwait(false)
                        : await executionProgress.TrackAsync(execution, cancellationToken).ConfigureAwait(false)
                    : name switch
                    {
                        GetThreads => await GetThreadsAsync(request, cancellationToken).ConfigureAwait(false),
                        GetCallStack => await GetCallStackAsync(request, cancellationToken).ConfigureAwait(false),
                        PauseExecution => await PauseAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                        GetOutput => await GetOutputAsync(request, cancellationToken).ConfigureAwait(false),
                        GetOutputTail => await GetOutputAsync(request, cancellationToken, tail: true).ConfigureAwait(false),
                        GetScopes => await GetScopesAsync(request, cancellationToken).ConfigureAwait(false),
                        GetVariables => await GetVariablesAsync(request, cancellationToken, legacy: true).ConfigureAwait(false),
                        EvaluateExpression => await EvaluateExpressionAsync(request, cancellationToken).ConfigureAwait(false),
                        SetVariable => await SetVariableAsync(request, cancellationToken).ConfigureAwait(false),
                        ConfigureExceptions => await ConfigureExceptionsAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                        GetExceptionInfo => await GetExceptionInfoAsync(request, cancellationToken).ConfigureAwait(false),
                        GetStopContext => await GetCompositeContextAsync(request, false, cancellationToken, legacy: true, expectedContext: exceptionContext!.Value.Context).ConfigureAwait(false),
                        GetExceptionContext => await GetCompositeContextAsync(request, true, cancellationToken, legacy: true, expectedContext: exceptionContext!.Value.Context).ConfigureAwait(false),
                        GetModules => await GetRuntimeInventoryAsync(request, modules: true, cancellationToken).ConfigureAwait(false),
                        GetProgress => await GetRuntimeInventoryAsync(request, modules: false, cancellationToken).ConfigureAwait(false),
                        GetLoadedSources => await GetLoadedSourcesAsync(request, cancellationToken).ConfigureAwait(false),
                        GetStepInTargets => await GetStepInTargetsAsync(request, cancellationToken).ConfigureAwait(false),
                        AddBreakpoint => await UpdateBreakpointAsync(request, context.JsonRpcRequest.Id, cancellationToken, remove: false, breakpointLines).ConfigureAwait(false),
                        RemoveBreakpoint => await UpdateBreakpointAsync(request, context.JsonRpcRequest.Id, cancellationToken, remove: true, breakpointLines).ConfigureAwait(false),
                        _ => throw new InvalidOperationException(),
                    };
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                gateHeld = true;
                if (!string.Equals(_legacySessionId, sessionId, StringComparison.Ordinal))
                    return name is GetCallStack or GetScopes or GetVariables or EvaluateExpression or SetVariable or GetExceptionInfo or GetStopContext or GetExceptionContext or GetStepInTargets
                        ? LegacyInspectionChanged(compositeMayEvaluate ? EvaluateExpression : name)
                        : LegacyUncertainError(consumesOutput ? "Output may have been cleared; do not retry automatically."
                            : name == ConfigureExceptions ? "Exception filters may have changed; do not retry automatically."
                            : targetedStep ? "Step outcome is unknown; it may have executed. Do not retry automatically."
                            : name is (AddBreakpoint or RemoveBreakpoint) ? "Requested breakpoint intent was retained; application to the live debugger is unknown. Do not retry automatically."
                            : "Debug session changed before operation completed.", "unknown");
                if (name is (AddBreakpoint or RemoveBreakpoint) && result.IsError != true
                    && result.StructuredContent is { } breakpointContent && breakpointContent.TryGetProperty("kind", out var breakpointKind)
                    && breakpointKind.GetString() is ("breakpoint_added" or "breakpoint_removed"))
                    _legacyUnconfirmedBreakpointFiles.Remove(breakpointFile!);
                if (traceResumePending is not null && ReferenceEquals(_legacyTraceResumePending, traceResumePending))
                {
                    if (result.IsError != true && result.StructuredContent is { } resumeContent
                        && resumeContent.TryGetProperty("kind", out var resumeKind)
                        && (resumeKind.GetString() is "continue_stopped" or "continue_terminal" or "step_over_success"
                            or "step_into_success" or "step_out_success" or "step_into_terminal" or "step_out_terminal"
                            || (resumeKind.GetString() == "continue_timed_out" && resumeContent.TryGetProperty("acknowledged", out var acknowledged)
                                && acknowledged.ValueKind == JsonValueKind.True))
                        && traceResumeRevision == _legacyTracePauseRevision)
                        _legacyTracePauseVeto = false;
                    _legacyTraceResumePending = null;
                    traceResumePending.TrySetResult(true);
                    traceResumePending = null;
                }
                var observedState = LegacySnapshot(sessionId).State;
                if (name is GetScopes or GetVariables or EvaluateExpression or GetStepInTargets)
                {
                    var capturedState = stackRevision == _legacyInspectionRevision && inspectionSession is not null
                        && _sessions.TryGetValue(sessionId, out var currentSession) && ReferenceEquals(currentSession, inspectionSession)
                        && inspectionContext is not null ? inspectionSession.CaptureInspectionState(inspectionContext) : null;
                    if (capturedState is null) return LegacyInspectionChanged(name);
                    observedState = ProjectLegacyState(capturedState).State;
                }
                if (result.IsError == true || result.StructuredContent is not { } content)
                {
                    if (compositeMayEvaluate && result.StructuredContent is { } compositeFailure
                        && compositeFailure.TryGetProperty("error", out var compositeCode)
                        && compositeCode.GetString() is "DEBUG_CONTEXT_EVALUATION_UNKNOWN" or "DEBUG_CONTEXT_STALE")
                        return LegacyUncertainError("Evaluation outcome is unknown; it may have executed. Do not retry automatically.", "unknown");
                    if (compositeMayEvaluate && result.StructuredContent is { } evaluationFailure
                        && evaluationFailure.TryGetProperty("error", out var evaluationCode)
                        && evaluationCode.GetString() == "DEBUG_CONTEXT_EVALUATION_FAILED")
                        return LegacyUncertainError("Evaluation failed and may have executed. Do not retry automatically.", observedState);
                    if (name is AddBreakpoint or RemoveBreakpoint)
                    {
                        if (result.StructuredContent is { } breakpointFailure
                            && breakpointFailure.TryGetProperty("error", out var breakpointCode)
                            && breakpointCode.GetString() == "DAP_SET_BREAKPOINTS_REFUSED")
                            return LegacyError("Requested breakpoint intent was retained; the live debugger rejected the file set. A later explicit add/remove for this file or explicit start can reapply it.", observedState);
                        if (result.StructuredContent is { } unsupported
                            && unsupported.TryGetProperty("error", out var unsupportedCode)
                            && unsupportedCode.GetString() == "DAP_BREAKPOINT_OPTIONS_UNSUPPORTED")
                            return LegacyError("Requested breakpoint intent was retained; the debugger does not advertise support for the requested condition.", observedState);
                        return LegacyUncertainError("Requested breakpoint intent was retained; application to the live debugger is unknown. Do not retry automatically.", "unknown");
                    }
                    if (name == SetVariable && result.StructuredContent is { } failure
                        && failure.TryGetProperty("error", out var failureCode)
                        && failureCode.GetString() == "DAP_SET_VARIABLE_OUTCOME_UNKNOWN")
                        return LegacyInspectionChanged(name);
                    if (name == ConfigureExceptions && result.StructuredContent is { } filterFailure
                        && filterFailure.TryGetProperty("error", out var filterCode)
                        && filterCode.GetString() == "DAP_EXCEPTION_FILTERS_PROTOCOL_ERROR")
                        return LegacyUncertainError("Exception filters may have changed; do not retry automatically.", "unknown");
                    if (targetedStep && result.StructuredContent is { } stepFailure
                        && stepFailure.TryGetProperty("error", out var stepCode)
                        && stepCode.GetString() == "DAP_STEP_INTO_PROTOCOL_ERROR")
                        return LegacyUncertainError("Step outcome is unknown; it may have executed. Do not retry automatically.", "unknown");
                    return LegacyNativeError(result, observedState);
                }
                var kind = content.GetProperty("kind").GetString();
                if (name is GetModules or GetProgress or GetLoadedSources)
                {
                    if (inspectionSession is null || !_sessions.TryGetValue(sessionId, out var currentSession)
                        || !ReferenceEquals(currentSession, inspectionSession))
                        return LegacyError("Debug session changed before operation completed.", "unknown");
                    if (name == GetModules && kind == "modules_success")
                        return LegacyResponse(new { modules = content.GetProperty("modules"), count = content.GetProperty("count") }, observedState);
                    if (name == GetProgress && kind == "progress_success")
                    {
                        var mapped = LegacyResponse(new
                        {
                            progress = content.GetProperty("progress").EnumerateArray().Select(static item => new
                            {
                                progressId = item.GetProperty("progressId"),
                                progress_id = item.GetProperty("progressId"),
                                title = item.GetProperty("title"),
                                message = item.GetProperty("message"),
                                percentage = item.GetProperty("percentage"),
                                cancellable = item.GetProperty("cancellable"),
                                startedAt = item.GetProperty("startedAt"),
                                started_at = item.GetProperty("startedAt"),
                            }).ToArray(),
                            count = content.GetProperty("count")
                        }, observedState);
                        return mapped.StructuredContent is { } mappedContent
                            && Encoding.UTF8.GetByteCount(mappedContent.GetRawText()) <= MaximumSerializedInspectionBytes
                            ? mapped : LegacyError("RUNTIME_INVENTORY_TOO_LARGE", observedState);
                    }
                    if (name == GetLoadedSources && kind == "loaded_sources_success")
                        return LegacyResponse(new { sources = content.GetProperty("sources"), count = content.GetProperty("count") }, observedState);
                }
                if (name == GetStepInTargets && kind == "step_in_targets_success")
                    return LegacyResponse(new
                    {
                        targets = content.GetProperty("targets").EnumerateArray().Select(static item => new
                        {
                            id = item.GetProperty("id"),
                            label = item.GetProperty("label"),
                        }).ToArray()
                    }, observedState);
                if (targetedStep && (stackRevision != _legacyInspectionRevision
                    || (kind == "step_into_success" && (inspectionSession is null
                        || !_sessions.TryGetValue(sessionId, out var stepSession) || !ReferenceEquals(stepSession, inspectionSession)))))
                    return LegacyUncertainError("Step outcome is unknown; it may have executed. Do not retry automatically.", "unknown");
                if (name == GetThreads && kind == "threads_success") return LegacyResponse(content.GetProperty("threads"), observedState);
                if (name == GetCallStack && kind == "call_stack_success")
                {
                    if (stackRevision != _legacyInspectionRevision
                        || !content.TryGetProperty("inspectionContextId", out var inspection)
                        || inspection.ValueKind != JsonValueKind.String || inspection.GetString() is not { } stackContext
                        || inspectionSession is null || !_sessions.TryGetValue(sessionId, out var currentSession)
                        || !ReferenceEquals(currentSession, inspectionSession)
                        || inspectionSession.CaptureInspectionState(stackContext) is not { } stackState)
                        return LegacyInspectionChanged(name);
                    observedState = ProjectLegacyState(stackState).State;
                    var frames = content.GetProperty("frames");
                    if (frames.GetArrayLength() > 0)
                    {
                        SelectLegacyFrame(sessionId, muxId, stackContext, frames[0],
                            arguments.TryGetValue("thread_id", out var stackThread) && JsonIntegerInput.TryRead(stackThread, out var threadNumber)
                                ? (int)threadNumber : stackState.CurrentThreadId);
                    }
                    return content.TryGetProperty("source_context", out var sourceContext)
                        ? LegacyResponse(new { frames, source_context = sourceContext }, observedState)
                        : LegacyResponse(new { frames }, observedState);
                }
                if (name == GetScopes && kind == "scopes_success")
                    return LegacyResponse(content.GetProperty("scopes").EnumerateArray().Select(static scope => new
                    {
                        name = scope.GetProperty("name").GetString(),
                        variablesReference = scope.GetProperty("variablesReference").GetInt32(),
                    }).ToArray(), observedState);
                if (name == GetVariables && kind == "variables_success") return LegacyResponse(content.GetProperty("variables"), observedState);
                if (name == EvaluateExpression && kind == "evaluate_success")
                    return LegacyResponse(new { result = content.GetProperty("result"), type = content.GetProperty("type"), variablesReference = content.GetProperty("variablesReference") }, observedState);
                if (name == SetVariable && kind == "set_variable_success")
                {
                    if (stackRevision != _legacyInspectionRevision || inspectionSession is null
                        || !_sessions.TryGetValue(sessionId, out var currentSession) || !ReferenceEquals(currentSession, inspectionSession)
                        || !content.TryGetProperty("inspectionContextId", out var updatedContext)
                        || updatedContext.ValueKind != JsonValueKind.String || updatedContext.GetString() is not { } contextId
                        || inspectionSession.CaptureInspectionState(contextId) is not { } updatedState)
                        return LegacyInspectionChanged(name);
                    return LegacyResponse(new { value = content.GetProperty("value"), type = content.GetProperty("type"), variablesReference = content.GetProperty("variablesReference") }, ProjectLegacyState(updatedState).State);
                }
                if (name == ConfigureExceptions && kind == "exception_filters_acknowledged")
                    return LegacyResponse(new { filters = content.GetProperty("filters"), configured = true }, observedState);
                if (name == GetExceptionInfo && kind == "exception_info_success")
                {
                    if (stackRevision != _legacyInspectionRevision || inspectionSession is null || exceptionContext is not { } captured
                        || !_sessions.TryGetValue(sessionId, out var currentSession) || !ReferenceEquals(currentSession, inspectionSession)
                        || captured.State.CurrentThreadId is not { } stoppedThread
                        || !inspectionSession.IsStoppedContextCurrent(stoppedThread, captured.Context))
                        return LegacyInspectionChanged(name);
                    return LegacyResponse(content.GetProperty("exception"), ProjectLegacyState(captured.State).State);
                }
                if (name is GetStopContext or GetExceptionContext)
                {
                    if (inspectionSession is null || exceptionContext is not { } captured || stackRevision != _legacyInspectionRevision
                        || !_sessions.TryGetValue(sessionId, out var currentSession) || !ReferenceEquals(currentSession, inspectionSession)
                        || captured.State.CurrentThreadId is not { } stoppedThread
                        || !inspectionSession.IsStoppedContextCurrent(stoppedThread, captured.Context)
                        || content.GetProperty("inspectionContextId").GetString() != captured.Context)
                        return compositeMayEvaluate ? LegacyInspectionChanged(EvaluateExpression) : LegacyInspectionChanged(name);
                    long? hitCount = null;
                    if (name == GetStopContext && content.GetProperty("frames") is { } frameList && frameList.GetArrayLength() > 0)
                    {
                        var first = frameList[0];
                        if (first.GetProperty("source").ValueKind == JsonValueKind.String && first.GetProperty("line").TryGetInt32(out var line) && line > 0)
                        {
                            var path = first.GetProperty("source").GetString()!;
                            if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(path, out var source, requireExistingFile: false))
                                return LegacyError("Breakpoint hit count source is unavailable.", "stopped");
                            hitCount = WithLegacyBreakpointState<long?>(() =>
                            {
                                if (!LegacyBreakpointObservationsComplete() || !inspectionSession.LegacyHitCountsComplete) return null;
                                var requested = _legacyBreakpoints.FirstOrDefault(item => _legacyBreakpointPathComparer.Equals(item.File, source)
                                    && (_legacyBreakpointObservations.TryGetValue(item.Incarnation, out var observation) ? (observation.DapLine ?? item.Line) : item.Line) == line);
                                return inspectionSession.GetLegacyHitCount(source, requested.File is null ? line : requested.Line);
                            });
                            if (hitCount is null) return LegacyError("Breakpoint hit counts are pending or unavailable.", "stopped");
                        }
                    }
                    var mapped = LegacyCompositeResult(content, name == GetExceptionContext, hitCount);
                    if (!inspectionSession.IsStoppedContextCurrent(stoppedThread, captured.Context))
                        return compositeMayEvaluate ? LegacyInspectionChanged(EvaluateExpression) : LegacyInspectionChanged(name);
                    return mapped;
                }
                if (name == AddBreakpoint && kind == "breakpoint_added")
                {
                    return LegacyResponse(new { file = content.GetProperty("file"), line = content.GetProperty("line"), condition = breakpointCondition, verified = content.GetProperty("verified") }, observedState);
                }
                if (name == RemoveBreakpoint && kind == "breakpoint_removed")
                {
                    return LegacyResponse(new { removed = breakpointRemoved }, observedState);
                }
                if (name == GetOutput && kind == "output_success")
                    return LegacyResponse(new { output = content.GetProperty("output") }, observedState);
                if (name == GetOutputTail && kind == "output_tail_success")
                    return LegacyResponse(new { total_lines = content.GetProperty("totalLines"), returned_lines = content.GetProperty("returnedLines"), output = content.GetProperty("output") }, observedState);
                if (name == PauseExecution && kind == "pause_acknowledged")
                    return LegacyResponse(new { success = true, threadId = content.GetProperty("threadId") }, observedState);
                var motion = (name, kind) switch
                {
                    (StepInto, "step_into_success") or (StepOut, "step_out_success") or (StepOver, "step_over_success") =>
                        LegacyStoppedExecution(sessionId, legacyStop!, "step", content.GetProperty("threadId").GetInt32()),
                    (ContinueExecution, "continue_stopped") => LegacyStoppedExecution(sessionId, legacyStop!,
                        content.GetProperty("reason").GetString(), content.TryGetProperty("threadId", out var thread) ? thread.GetInt32() : null),
                    (StepInto, "step_into_terminal") or (StepOut, "step_out_terminal") or (ContinueExecution, "continue_terminal") =>
                        LegacyExecution("terminated", null, null, false, content.TryGetProperty("exitCode", out var exit) ? exit.GetInt32() : null),
                    (StepInto, "step_into_timed_out") or (StepOut, "step_out_timed_out") =>
                        LegacyExecution("unknown", null, content.GetProperty("threadId").GetInt32(), true, null),
                    _ => null,
                };
                if (name == ContinueExecution && kind == "continue_timed_out")
                {
                    var observed = LegacySnapshot(sessionId);
                    var timedOut = ProjectLegacyTimedOutExecution(
                        observed.State, observed.Reason, observed.ThreadId, observed.ExitCode);
                    motion = LegacyExecution(timedOut.State, timedOut.Reason, timedOut.ThreadId, true,
                        timedOut.ExitCode, message: timedOut.Message);
                }
                if (motion is not null)
                {
                    var terminalResult = motion is { state: "running", timed_out: true }
                        ? Result(new
                        {
                            motion.state, motion.reason, motion.thread_id, motion.timed_out, motion.message,
                            next_actions = new[] { "get_output", "pause_execution", "get_debug_state", "stop_debug" },
                            description = "", text = "",
                        }, false)
                        : Result(motion, false);
                    executionProgress?.StageResult(context, motion.state, motion.reason, motion.timed_out, motion.exit_code,
                        ToolCatalog.IsReleasedEncoding(context.JsonRpcRequest.Context?.ProtocolVersion ?? context.Server.NegotiatedProtocolVersion));
                    return terminalResult;
                }
                return LegacyError($"Native operation outcome: {kind ?? "unknown"}.", observedState);
            }
            finally
            {
                if (traceResumePending is not null)
                {
                    if (!gateHeld)
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                    }
                    if (ReferenceEquals(_legacyTraceResumePending, traceResumePending)) _legacyTraceResumePending = null;
                    traceResumePending.TrySetResult(false);
                }
                if (compositeEvaluationHeld)
                {
                    if (!gateHeld)
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                    }
                    _legacyCompositeEvaluations--;
                    if (_legacyOwner is not null) _legacyOwnerActivity = Stopwatch.GetTimestamp();
                }
                if (breakpointHeld)
                {
                    if (!gateHeld)
                    {
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                    }
                    _legacyBreakpointSessionId = null;
                    if (breakpointBatchHeld) _legacyResources.EndBreakpointBatch();
                    _legacyBreakpointGate.Release();
                }
                if (gateHeld) _legacyGate.Release();
                if (lifecycleHeld) _legacyLifecycle.Release();
            }
        }

        private bool ApplyLegacyBreakpoint(string file, int line, bool remove, string? condition = null, string? hitCondition = null)
        {
            var index = FindLegacyBreakpoint(file, line);
            if (remove)
            {
                if (index >= 0)
                {
                    _legacyBreakpointObservations.Remove(_legacyBreakpoints[index].Incarnation);
                    _legacyBreakpoints.RemoveAt(index);
                    ResetLegacyObservationFailureIfEmpty();
                }
                return index >= 0;
            }
            if (index < 0)
            {
                var incarnation = ++_legacyBreakpointIncarnation;
                var sharedIdentity = LegacyPhysicalBinding(file, line)?.Identity ?? incarnation;
                _legacyBreakpoints.Add((file, line, incarnation, sharedIdentity, condition, hitCondition));
            }
            else
            {
                var existing = _legacyBreakpoints[index];
                if (existing.Condition != condition || existing.HitCondition != hitCondition)
                {
                    _legacyBreakpointObservations.Remove(existing.Incarnation);
                    _legacyBreakpoints[index] = (existing.File, existing.Line, ++_legacyBreakpointIncarnation, existing.Identity, condition, hitCondition);
                }
            }
            return false;
        }

        private void ScheduleLegacyTrace(long generation) => _ = Task.Run(() => ProcessLegacyTraceAsync(generation));

        private bool IsLegacyTraceCurrent(long generation, string sessionId, NetCoreDbgSession session, int threadId, string context) =>
            _legacySessionGeneration == generation && !_legacyStarting && !_legacyStopping
            && _legacySessionId == sessionId && ReferenceEquals(_legacyBreakpointObserverSession, session)
            && session.IsStoppedContextCurrent(threadId, context);

        private async Task<DapEvaluateResult?> EvaluateLegacyTraceAsync(long generation, string sessionId, NetCoreDbgSession session,
            int threadId, string context, int frameId, string expression, long revision, long observationRevision, CancellationToken cancellationToken)
        {
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            Task<DapEvaluateResult> evaluation;
            try
            {
                if (!IsLegacyTraceCurrent(generation, sessionId, session, threadId, context) || revision != _legacyTraceRevision
                    || !_legacyBreakpointGate.Wait(0)) return null;
                try
                {
                    var admitted = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                    evaluation = session.EvaluateTracepointAsync(context, frameId, expression, admitted, observationRevision, cancellationToken);
                    await admitted.Task.ConfigureAwait(false);
                }
                finally { _legacyBreakpointGate.Release(); }
            }
            finally { _legacyGate.Release(); }
            return await evaluation.ConfigureAwait(false);
        }

        private async Task<(DapContinueResult? Next, bool Unknown)> ProcessLegacyTraceAsync(long generation,
            DapExecutionStop? requestedStop = null, CancellationToken traceToken = default, LegacyTraceExecution? execution = null)
        {
            NetCoreDbgSession? session = null;
            SessionSlot? slot = null;
            SessionSlot.SessionLease? lease = null;
            string? sessionId = null;
            string? context = null;
            var threadId = 0;
            var revision = 0L;
            var counted = false;
            var close = false;
            LegacyTraceStopEvidence? stopEvidence = null;
            LegacyTraceAttempt[]? attempts = null;
            var callerClassifies = requestedStop is not null;
            var diagnostic = LegacyTraceDiagnostics?.IsEnabled(LogLevel.Debug) == true
                ? LegacyTraceDiagnostics : null;
            var stage = "admit";
            var stageStarted = diagnostic is null ? 0L : Stopwatch.GetTimestamp();
            void TraceProgress(string next, string? failure = null)
            {
                if (diagnostic is null) return;
                var elapsed = (long)Stopwatch.GetElapsedTime(stageStarted).TotalMilliseconds;
                diagnostic.Log(LogLevel.Debug, default, (stage, elapsed, failure), null,
                    static (value, _) => $"Stage {value.stage}: {value.elapsed} ms{(value.failure is null ? string.Empty : $"; {value.failure}")}");
                stage = next;
                stageStarted = Stopwatch.GetTimestamp();
            }
            try
            {
                while (true)
                {
                    Task? pendingResume;
                    await _legacyGate.WaitAsync(traceToken).ConfigureAwait(false);
                    try
                    {
                        pendingResume = callerClassifies ? null : _legacyTraceResumePending?.Task;
                        if (pendingResume is null)
                        {
                            if (_legacySessionGeneration != generation || _legacyStarting || _legacyStopping || !_legacyTracepoints.Any(static point => point.Armed)
                                || _legacySessionId is not { } id || _legacyBreakpointObserverSession is not { } current
                                || !_slots.TryGetValue(id, out slot) || current.CaptureLegacyTraceStop(requestedStop) is not { } stopped
                                || stopped.State.StopReason != "breakpoint" || stopped.State.CurrentThreadId is not { } thread
                                || _legacyTraceLastContext == stopped.Context) return default;
                            if (!callerClassifies && (lease = slot.TryAcquire()) is null) return default;
                            session = current;
                            sessionId = id;
                            threadId = thread;
                            context = stopped.Context;
                            revision = _legacyTraceRevision;
                            stopEvidence = stopped.Evidence;
                            if (!callerClassifies) execution = stopEvidence?.Execution;
                            _legacyTraceLastContext = context;
                            _legacyCompositeEvaluations++;
                            counted = true;
                            break;
                        }
                    }
                    finally { _legacyGate.Release(); }
                    await pendingResume.ConfigureAwait(false);
                }

                var operation = lease?.AbortToken ?? traceToken;
                TraceProgress("execution-settlement");
                await session.WaitForExecutionSettlementAsync().WaitAsync(operation).ConfigureAwait(false);
                TraceProgress("breakpoint-attribution");
                await session.WaitForLegacyHitObservationAsync().WaitAsync(operation).ConfigureAwait(false);
                if (!session.IsStoppedContextCurrent(threadId, context)) return default;
                TraceProgress("stack");
                var stack = await session.GetLegacyCallStackAsync(threadId, 1, operation).ConfigureAwait(false);
                TraceProgress("classify");
                if (stack.IsRefused || stack.Frames.Count == 0 || stack.InspectionContextId != context
                    || stack.Frames[0].Source is not { } source || stack.Frames[0].Line is < 1 or > int.MaxValue
                    || !NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(source, out var file, requireExistingFile: false)) return default;
                var frame = stack.Frames[0];
                LegacyTracepoint[] points;
                string? condition = null;
                var observationRevision = 0L;
                var mayContinue = true;
                await _legacyGate.WaitAsync(operation).ConfigureAwait(false);
                try
                {
                    if (!IsLegacyTraceCurrent(generation, sessionId, session, threadId, context) || revision != _legacyTraceRevision) return default;
                    if (!IsLegacyTraceSourceConfirmed(file)) return default;
                    points = WithLegacyBreakpointState(() =>
                    {
                        observationRevision = session.LegacyBreakpointRevision;
                        return _legacyTracepoints.Where(point => LegacyTraceObservationCurrent(point) && _legacyBreakpointPathComparer.Equals(point.File, file)
                            && (point.DapLine ?? point.Line) == frame.Line).ToArray();
                    });
                    mayContinue = !_legacyTracePauseVeto && stopEvidence?.BreakpointRevision == observationRevision;
                    if (points.Length == 0) return default;
                    var physicalLine = points[0].Line;
                    if (points.Any(point => point.Line != physicalLine) || !session.LegacyBreakpointEventsComplete
                        || _legacyFunctionBreakpoints.Count != 0) return default;
                    foreach (var point in _legacyTracepoints)
                        if (point.Armed && _legacyBreakpointPathComparer.Equals(point.File, file)
                            && (!LegacyTraceObservationCurrent(point) || ((point.DapLine ?? point.Line) == frame.Line && point.Line != physicalLine))) return default;
                    foreach (var groupPoint in _legacyGroups.Values.SelectMany(static group => group.Breakpoints))
                    {
                        var sameFile = _legacyBreakpointPathComparer.Equals(groupPoint.File, file);
                        if (!sameFile && !_legacyBreakpointPathComparer.Equals(Path.GetFileName(groupPoint.File), Path.GetFileName(file))) continue;
                        if (!groupPoint.Verified) return default;
                        if ((groupPoint.DapLine ?? groupPoint.Line) != frame.Line) continue;
                        if (!sameFile || groupPoint.Line != physicalLine) return default;
                        mayContinue = false;
                    }
                    foreach (var user in _legacyBreakpoints)
                    {
                        var sameFile = _legacyBreakpointPathComparer.Equals(user.File, file);
                        if (!sameFile && !_legacyBreakpointPathComparer.Equals(Path.GetFileName(user.File), Path.GetFileName(file))) continue;
                        if (!_legacyBreakpointObservations.TryGetValue(user.Incarnation, out var observed) || !observed.Verified)
                            return default;
                        if ((observed.DapLine ?? user.Line) != frame.Line) continue;
                        if (!sameFile || user.Line != physicalLine) return default;
                        if (string.IsNullOrEmpty(user.Condition) || !string.IsNullOrEmpty(user.HitCondition))
                            mayContinue = false;
                        else condition = user.Condition;
                    }
                    LegacyBreakpointObservation? hitBinding = null;
                    if (execution is { } admitted && stopEvidence is { } evidence && evidence.Execution == admitted)
                    {
                        foreach (var binding in evidence.Breakpoints)
                        {
                            if (binding.Removed || !_legacyBreakpointPathComparer.Equals(binding.File, file)
                                || (binding.DapLine ?? binding.Line) != frame.Line) continue;
                            if (hitBinding is not null) { hitBinding = null; break; }
                            hitBinding = binding;
                        }
                    }
                    attempts = new LegacyTraceAttempt[points.Length];
                    for (int index = 0; index < points.Length; index++)
                    {
                        var point = points[index];
                        point.HitCount++;
                        LegacyTraceHitScope? scope = hitBinding is { Verified: true, Id: not null } hit && execution is { } origin
                            && hit.Line == point.Line && hit.Incarnation == point.ObservedIncarnation
                            && hit.Id == point.BreakpointId && hit.DapLine == point.DapLine && point.Caller == origin.Owner
                            ? point.HitScope(origin.Generation, origin.Owner) : null;
                        attempts[index] = new LegacyTraceAttempt(point, scope);
                        if (scope is null) continue;
                        var hits = point.SmokeHits.Scope == scope ? point.SmokeHits : new LegacySmokeTraceHits(scope, 0, 0, default);
                        point.SmokeHits = hits with { Pending = hits.Pending + 1 };
                    }
                }
                finally { _legacyGate.Release(); }

                if (mayContinue && condition is not null)
                {
                    TraceProgress("condition");
                    var result = await EvaluateLegacyTraceAsync(generation, sessionId, session, threadId, context, frame.Id, condition, revision, observationRevision, operation).ConfigureAwait(false);
                    TraceProgress("classified-condition", result?.Outcome == DapEvaluateOutcome.OutcomeUnknown ? "outcome-unknown" : null);
                    if (result?.Outcome == DapEvaluateOutcome.OutcomeUnknown)
                    {
                        close = true;
                        return (null, true);
                    }
                    mayContinue = result is { Outcome: DapEvaluateOutcome.Success, Type: "bool", Result: "false" };
                }

                foreach (var attempt in attempts)
                {
                    var point = attempt.Point;
                    var now = (double)Stopwatch.GetTimestamp() / Stopwatch.Frequency;
                    var failure = LegacyRuntimeSmokeTraceHit.None;
                    string value;
                    if (now - point.LastHit < 0.1)
                    {
                        value = "<rate limited>";
                        failure = LegacyRuntimeSmokeTraceHit.RateLimited;
                    }
                    else
                    {
                        TraceProgress("expression");
                        var result = await EvaluateLegacyTraceAsync(generation, sessionId, session, threadId, context, frame.Id, point.Expression, revision, observationRevision, operation).ConfigureAwait(false);
                        TraceProgress("evaluated-expression", result?.Outcome == DapEvaluateOutcome.OutcomeUnknown ? "outcome-unknown" : null);
                        if (result is null || result.Outcome == DapEvaluateOutcome.Refused) { mayContinue = false; break; }
                        if (result.Outcome == DapEvaluateOutcome.OutcomeUnknown) { close = true; return (null, true); }
                        point.LastHit = now;
                        if (result.Outcome != DapEvaluateOutcome.Success)
                        {
                            mayContinue = false;
                            value = "<error: evaluation failed>";
                            failure = LegacyRuntimeSmokeTraceHit.ExpressionFailed;
                        }
                        else value = result.Result ?? string.Empty;
                        if (Encoding.UTF8.GetByteCount(value) > 16 * 1024) value = "<result exceeds limit>";
                    }
                    attempt.Value = value;
                    attempt.Failure = failure;
                }

                await _legacyGate.WaitAsync(operation).ConfigureAwait(false);
                Task<DapContinueResult>? continuation = null;
                try
                {
                    if (!IsLegacyTraceCurrent(generation, sessionId, session, threadId, context)) return default;
                    if (revision != _legacyTraceRevision || _legacyTracePauseVeto) mayContinue = false;
                    if (mayContinue && _legacyBreakpointGate.Wait(0))
                    {
                        try
                        {
                            var admitted = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                            TraceProgress("trace-only-resume");
                            continuation = session.ContinueTracepointAsync(threadId, context, admitted, observationRevision,
                                operation, execution, callerClassifies);
                            await admitted.Task.ConfigureAwait(false);
                        }
                        finally { _legacyBreakpointGate.Release(); }
                    }
                    WithLegacyBreakpointState(() =>
                    {
                        foreach (var attempt in attempts)
                        {
                            var point = attempt.Point;
                            if (!point.Armed || attempt.Value is not { } value) continue;
                            var originalBinding = attempt.Scope is { } scope && _legacyTracepoints.Contains(point)
                                && point.HitScope(generation, scope.ExecutionOwner) == scope
                                && IsLegacyTraceSourceConfirmed(point.File) && LegacyTraceObservationCurrent(point)
                                && session.LegacyBreakpointEventsComplete;
                            var entry = new LegacyTraceEntry(point.File, point.Line, point.Expression, value, threadId, point.Id)
                                { Caller = point.Caller, SmokeScope = originalBinding ? attempt.Scope : null,
                                    SmokeFailure = attempt.Failure, DebuggerGeneration = generation, Sequence = _legacyTraceAppendCount + 1 };
                            if (_legacyTraceLog.Count == 1000) { _legacyTraceLog.Dequeue(); _legacyTraceDropCount++; }
                            _legacyTraceLog.Enqueue(entry);
                            _legacyTraceAppendCount++;
                            // Readers hold the registry gate, so this timestamp bounds the completed append.
                            attempt.Finish(originalBinding ? LegacyTraceAttemptState.Recorded : LegacyTraceAttemptState.Abandoned);
                            entry.MarkPublished();
                        }
                        return true;
                    });
                }
                finally { _legacyGate.Release(); }
                if (continuation is not null)
                {
                    var result = await continuation.ConfigureAwait(false);
                    TraceProgress("resumed", result.RequiresDrain ? "drain-required" : null);
                    close = result.RequiresDrain;
                    return (result, false);
                }
                return default;
            }
            catch (Exception exception)
            {
                TraceProgress("failed", exception.GetBaseException().GetType().Name);
                close |= session?.RequiresInspectionDrain() == true || exception is DapContinueCanceledException { RequiresDrain: true }
                    || exception is not OperationCanceledException;
                if (callerClassifies && exception is OperationCanceledException && traceToken.IsCancellationRequested) throw;
                return (null, close);
            }
            finally
            {
                if (counted)
                {
                    await _legacyGate.WaitAsync().ConfigureAwait(false);
                    try
                    {
                        if (attempts is not null)
                            foreach (var attempt in attempts)
                                attempt.Finish(close ? LegacyTraceAttemptState.Unknown : LegacyTraceAttemptState.Abandoned);
                        _legacyCompositeEvaluations--;
                    }
                    finally { _legacyGate.Release(); }
                }
                lease?.Dispose();
                if (!callerClassifies && close && slot is not null)
                {
                    diagnostic?.Log(LogLevel.Debug, default, session?.RequiresInspectionDrain() == true, null,
                        static (inspection, _) => inspection ? "Retiring after uncertain inspection." : "Retiring after uncertain trace.");
                    await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
                }
            }
        }

        private T WithLegacyBreakpointState<T>(Func<T> action)
        {
            if (_legacyBreakpointObserverSession is not { } session) return action();
            return session.WithLegacyBreakpointLock(() =>
            {
                ReconcileLegacyBreakpointObservations(session);
                return action();
            });
        }

        private bool LegacyHasSourceBreakpoints() => _legacyBreakpoints.Count != 0
            || _legacyGroups.Values.Any(static group => group.Breakpoints.Count != 0)
            || _legacyTracepoints.Any(static point => point.Armed);

        private bool LegacyBreakpointObservationsComplete() => !LegacyHasSourceBreakpoints()
            || (_legacyBreakpointObserverSession is { } session ? session.LegacyBreakpointEventsComplete : !_legacyBreakpointObservationsIncomplete);

        private void ResetLegacyObservationFailureIfEmpty()
        {
            if (_legacyBreakpointObservationsIncomplete && !LegacyHasSourceBreakpoints()) _legacyBreakpointObservationsIncomplete = false;
        }

        private void ReconcileLegacyBreakpointObservations(NetCoreDbgSession session)
        {
            foreach (var observation in session.CaptureLegacyBreakpoints())
            {
                if (LegacyPhysicalBinding(observation.File, observation.Line)?.Incarnation != observation.Incarnation) continue;
                var shared = false;
                foreach (var point in _legacyTracepoints)
                {
                    if (!point.Armed || point.Line != observation.Line || !_legacyBreakpointPathComparer.Equals(point.File, observation.File)) continue;
                    shared = true;
                    point.SetObservation(observation.Incarnation, observation.Verified && !observation.Removed, observation.DapLine, observation.Id);
                }
                foreach (var point in _legacyGroups.Values.SelectMany(static group => group.Breakpoints))
                {
                    if (point.Line != observation.Line || !_legacyBreakpointPathComparer.Equals(point.File, observation.File)) continue;
                    shared = true;
                    point.ObservedIncarnation = observation.Incarnation;
                    point.Verified = observation.Verified && !observation.Removed;
                    point.DapLine = observation.DapLine;
                    point.Id = observation.Id;
                }
                var index = FindLegacyBreakpoint(observation.File, observation.Line);
                if (index < 0 || _legacyBreakpoints[index].Incarnation != observation.Incarnation) continue;
                if (observation.Removed)
                {
                    if (!shared && !_legacyUnconfirmedBreakpointOverflow && !_legacyUnconfirmedBreakpointFiles.Contains(observation.File))
                        _legacyBreakpoints.RemoveAt(index);
                    _legacyBreakpointObservations.Remove(observation.Incarnation);
                }
                else _legacyBreakpointObservations[observation.Incarnation] = observation;
            }
            ResetLegacyObservationFailureIfEmpty();
        }
        private void ReconcileLegacyFunctionBreakpoints()
        {
            if (_legacyBreakpointObserverSession is not { } session) return;
            foreach (var observed in session.CaptureLegacyFunctionBreakpoints())
            {
                var index = _legacyFunctionBreakpoints.FindIndex(item => item.Incarnation == observed.Incarnation);
                if (index >= 0) _legacyFunctionBreakpoints[index] = observed;
            }
        }


        private bool IsLegacyGroupTracepoint(LegacyTracepoint point)
        {
            foreach (var group in _legacyGroups.Values)
                if (group.Tracepoints.Contains(point)) return true;
            return false;
        }

        private static bool SameLegacyBreakpointOptions(LegacyRequestedLine request, string? condition, string? hitCondition) =>
            (request.Condition ?? string.Empty) == (condition ?? string.Empty)
            && (request.HitCondition ?? string.Empty) == (hitCondition ?? string.Empty);

        private sealed class LegacyBreakpointSite(string file, LegacyRequestedLine request, int? dapLine, bool verified, bool userOwned = false)
        {
            internal string File { get; } = file;
            internal LegacyRequestedLine Request { get; private set; } = request;
            internal int? DapLine { get; } = dapLine;
            internal bool Verified { get; } = verified;
            internal string? UserCondition => userOwned ? ListedCondition : null;
            internal string? ListedCondition { get; private set; } = request.Condition;
            internal bool ConditionAmbiguous { get; private set; }

            internal void AddGroupOwner(LegacyGroupBreakpoint point)
            {
                if (!userOwned && point.Incarnation < Request.Incarnation)
                    Request = Request with { Incarnation = point.Incarnation };
                if (!userOwned && ListedCondition != point.Condition)
                {
                    ListedCondition = null;
                    ConditionAmbiguous = true;
                }
                if (!SameLegacyBreakpointOptions(Request, point.Condition, point.HitCondition))
                    MakeUnconditional();
            }

            internal void MakeUnconditional() => Request = Request with { Condition = null, HitCondition = null };
        }

        private IEnumerable<LegacyBreakpointSite> LegacySourceLocations(string? file, LegacyInstrumentationGroup? excluding = null,
            LegacyTracepoint? excludingPoint = null, LegacyInstrumentationGroup? adding = null,
            bool excludeUserBreakpoints = false, bool excludeDirectTraces = false)
        {
            var sites = new Dictionary<long, LegacyBreakpointSite>();
            bool InScope(string path) => file is null || _legacyBreakpointPathComparer.Equals(file, path);

            IEnumerable<LegacyInstrumentationGroup> groups = _legacyGroups.Values;
            IEnumerable<LegacyTracepoint> traces = _legacyTracepoints;
            if (adding is not null)
            {
                groups = groups.Concat([adding]);
                traces = traces.Concat(adding.Tracepoints);
            }
            if (!excludeUserBreakpoints)
            {
                foreach (var point in _legacyBreakpoints)
                {
                    if (!InScope(point.File)) continue;
                    _legacyBreakpointObservations.TryGetValue(point.Incarnation, out var observed);
                    var request = new LegacyRequestedLine(point.Line, point.Incarnation, point.Condition, point.HitCondition, point.Identity);
                    sites.Add(point.Identity, new(point.File, request, observed?.DapLine, observed?.Verified ?? false, userOwned: true));
                }
            }
            foreach (var group in groups)
            {
                if (ReferenceEquals(group, excluding)) continue;
                foreach (var point in group.Breakpoints)
                {
                    if (!InScope(point.File)) continue;
                    if (sites.TryGetValue(point.Identity, out var site)) site.AddGroupOwner(point);
                    else
                    {
                        var request = new LegacyRequestedLine(point.Line, point.Incarnation, point.Condition, point.HitCondition, point.Identity);
                        sites.Add(point.Identity, new(point.File, request, point.DapLine, point.Verified));
                    }
                }
            }
            foreach (var point in traces)
            {
                if (!point.Armed || !InScope(point.File) || ReferenceEquals(point, excludingPoint) || excluding?.Tracepoints.Contains(point) == true) continue;
                if (excludeDirectTraces && !IsLegacyGroupTracepoint(point)) continue;
                if (sites.TryGetValue(point.Identity, out var site)) site.MakeUnconditional();
                else
                {
                    var request = new LegacyRequestedLine(point.Line, point.Incarnation, Identity: point.Identity);
                    sites.Add(point.Identity, new(point.File, request, point.DapLine, point.Verified));
                }
            }
            return sites.Values.OrderBy(static site => site.Request.Identity);
        }

        private Dictionary<string, List<object>> LegacyBreakpointSnapshot(string? file, bool includeHits)
        {
            var result = new Dictionary<string, List<object>>(_legacyBreakpointPathComparer);
            if (file is not null) result[file] = [];
            foreach (var site in LegacySourceLocations(file))
            {
                var path = site.File;
                var line = site.Request.Line;
                if (!result.TryGetValue(path, out var entries))
                {
                    // The released breakpoint resource publishes registry keys, lowercased on Windows.
                    var key = !includeHits && OperatingSystem.IsWindows() ? path.ToLowerInvariant() : path;
                    result[key] = entries = [];
                }
                if (!includeHits)
                {
                    entries.Add(new { line, dap_line = site.DapLine, condition = site.UserCondition, verified = site.Verified });
                    continue;
                }
                var hit_count = _legacyBreakpointObserverSession?.GetLegacyHitCount(path, line) ?? 0;
                entries.Add(site.ConditionAmbiguous
                    ? new { line, dap_line = site.DapLine, condition = site.ListedCondition, verified = site.Verified, hit_count, condition_ambiguous = true }
                    : new { line, dap_line = site.DapLine, condition = site.ListedCondition, verified = site.Verified, hit_count });
            }
            if (includeHits && file is null && _legacyFunctionBreakpoints.Count > 0)
            {
                ReconcileLegacyFunctionBreakpoints();
                result["__function_breakpoints__"] = _legacyFunctionBreakpoints.Select(static point => (object)new { function = point.Name, condition = point.Condition, hit_condition = point.HitCondition, verified = point.Verified }).ToList();
            }
            return result;
        }

        private bool LegacyTraceObservationCurrent(LegacyTracepoint point)
        {
            if (!point.Armed || !point.Verified) return false;
            return point.ObservedIncarnation == LegacyPhysicalBinding(point.File, point.Line)?.Incarnation;
        }

        private void MarkLegacyBreakpointUnconfirmed(string file)
        {
            if (_legacyUnconfirmedBreakpointFiles.Count >= MaximumBreakpointCount && !_legacyUnconfirmedBreakpointFiles.Contains(file))
                _legacyUnconfirmedBreakpointOverflow = true;
            else _legacyUnconfirmedBreakpointFiles.Add(file);
        }

        private bool IsLegacyGroupSourceQuarantined(string file) => _legacyGroupUnconfirmedFiles.Contains(file);

        private bool IsLegacyGroupMutationSourceConfirmed(string file)
        {
            if (_legacyUnconfirmedBreakpointOverflow || IsLegacyGroupSourceQuarantined(file)) return false;
            foreach (var pending in _legacyUnconfirmedBreakpointFiles)
            {
                if (_legacyGroupUnconfirmedFiles.Contains(pending)) continue;
                if (_legacyBreakpointPathComparer.Equals(pending, file)
                    || _legacyBreakpointPathComparer.Equals(Path.GetFileName(pending), Path.GetFileName(file))) return false;
            }
            return true;
        }

        private bool IsLegacyTraceSourceConfirmed(string file)
        {
            if (_legacyUnconfirmedBreakpointOverflow) return false;
            foreach (var pending in _legacyGroupUnconfirmedFiles)
                if (_legacyBreakpointPathComparer.Equals(pending, file)
                    || _legacyBreakpointPathComparer.Equals(Path.GetFileName(pending), Path.GetFileName(file))) return false;
            foreach (var pending in _legacyUnconfirmedBreakpointFiles)
                if (_legacyBreakpointPathComparer.Equals(pending, file)
                    || _legacyBreakpointPathComparer.Equals(Path.GetFileName(pending), Path.GetFileName(file))) return false;
            return true;
        }

        private void ClearLegacyGroupsAfterConfirmedStop()
        {
            if (_legacyGroups.Count != 0)
            {
                foreach (var group in _legacyGroups.Values)
                    foreach (var point in group.Tracepoints) _legacyTracepoints.Remove(point);
                _legacyGroups.Clear();
                _legacyTraceRevision++;
                _legacyResources.SignalBreakpoints();
            }
            ResetLegacyObservationFailureIfEmpty();
            _legacyGroupUnconfirmedFiles.Clear();
            _legacyUnconfirmedBreakpointFiles.Clear();
            _legacyUnconfirmedBreakpointOverflow = false;
        }

        private (long Identity, long Incarnation)? LegacyPhysicalBinding(string file, int line)
        {
            var direct = FindLegacyBreakpoint(file, line);
            if (direct >= 0) return (_legacyBreakpoints[direct].Identity, _legacyBreakpoints[direct].Incarnation);
            LegacyGroupBreakpoint? first = null;
            foreach (var group in _legacyGroups.Values)
                foreach (var point in group.Breakpoints)
                    if (point.Line == line && _legacyBreakpointPathComparer.Equals(point.File, file)
                        && (first is null || point.Incarnation < first.Incarnation))
                        first = point;
            if (first is not null) return (first.Identity, first.Incarnation);
            foreach (var point in _legacyTracepoints)
                if (point.Armed && point.Line == line && _legacyBreakpointPathComparer.Equals(point.File, file))
                    return (point.Identity, point.Incarnation);
            return null;
        }

        private LegacyRequestedLine[] SnapshotLegacyBreakpointLines(string file, LegacyInstrumentationGroup? excluding = null,
            LegacyTracepoint? excludingPoint = null, LegacyInstrumentationGroup? adding = null,
            bool excludeUserBreakpoints = false, bool excludeDirectTraces = false) =>
            LegacySourceLocations(file, excluding, excludingPoint, adding, excludeUserBreakpoints, excludeDirectTraces)
                .Select(static site => site.Request).ToArray();

        private int LegacyOwnedBreakpointCount() => _legacyBreakpoints.Count + _legacyTracepoints.Count
            + _legacyFunctionBreakpoints.Count + _legacyGroups.Values.Sum(static group => group.Breakpoints.Count);

        private static bool ValidLegacyGroupName(string name) => name.Length is > 0 and <= 64
            && name.All(static c => c is >= 'A' and <= 'Z' or >= 'a' and <= 'z' or >= '0' and <= '9' or '_' or '-' or '.');

        private bool TryCreateLegacyGroup(string name, Dictionary<string, JsonElement> arguments, out LegacyInstrumentationGroup group)
        {
            group = new LegacyInstrumentationGroup(name);
            var specs = new List<(bool Trace, string File, int Line, string? Condition, string? HitCondition, string? Expression)>();
            foreach (var (key, trace) in new[] { ("breakpoints", false), ("tracepoints", true) })
            {
                if (!arguments.TryGetValue(key, out var items) || items.ValueKind == JsonValueKind.Null) continue;
                if (items.ValueKind != JsonValueKind.Array) return false;
                foreach (var item in items.EnumerateArray())
                {
                    if (item.ValueKind != JsonValueKind.Object || specs.Count >= MaximumBreakpointCount) return false;
                    var fields = new Dictionary<string, JsonElement>(StringComparer.Ordinal);
                    foreach (var field in item.EnumerateObject())
                        if (!fields.TryAdd(field.Name, field.Value)) return false;
                    if (fields.Keys.Any(field => field is not ("file" or "line" or "condition" or "hit_condition" or "expression"))
                        || !fields.TryGetValue("file", out var fileValue) || fileValue.ValueKind != JsonValueKind.String
                        || string.IsNullOrWhiteSpace(fileValue.GetString())
                        || !NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(fileValue.GetString()!, out var file, requireExistingFile: true)
                        || !fields.TryGetValue("line", out var lineValue) || !JsonIntegerInput.TryRead(lineValue, out var line)
                        || line is < 1 or > int.MaxValue
                        || !TryReadOptionalLegacyBreakpointOption(fields, "condition", out var condition)
                        || !TryReadOptionalLegacyBreakpointOption(fields, "hit_condition", out var hitCondition)) return false;
                    string? expression = null;
                    if (trace && (!fields.TryGetValue("expression", out var value) || value.ValueKind != JsonValueKind.String
                        || (expression = value.GetString()) is null || Encoding.UTF8.GetByteCount(expression) > 4096)) return false;
                    if (!trace && fields.ContainsKey("expression")) return false;
                    if (trace && (condition is not null || hitCondition is not null)) return false;
                    if (Encoding.UTF8.GetByteCount(condition ?? string.Empty) + Encoding.UTF8.GetByteCount(hitCondition ?? string.Empty) > 4096) return false;
                    specs.Add((trace, file, (int)line, condition, hitCondition, expression));
                }
            }
            if (specs.Count == 0 || _legacyGroups.Count >= MaximumBreakpointCount
                || specs.Count + _legacyBreakpoints.Count + _legacyTracepoints.Count + _legacyFunctionBreakpoints.Count
                    + _legacyGroups.Values.Sum(static value => value.Breakpoints.Count) > MaximumBreakpointCount) return false;
            foreach (var spec in specs)
            {
                var incarnation = ++_legacyBreakpointIncarnation;
                var identity = LegacyPhysicalBinding(spec.File, spec.Line)?.Identity
                    ?? group.Breakpoints.FirstOrDefault(point => point.Line == spec.Line && _legacyBreakpointPathComparer.Equals(point.File, spec.File))?.Identity
                    ?? group.Tracepoints.FirstOrDefault(point => point.Line == spec.Line && _legacyBreakpointPathComparer.Equals(point.File, spec.File))?.Identity
                    ?? incarnation;
                if (spec.Trace)
                    group.Tracepoints.Add(new LegacyTracepoint($"tp-{++_legacyTraceCounter}", spec.File, spec.Line, spec.Expression!, incarnation, identity));
                else
                    group.Breakpoints.Add(new LegacyGroupBreakpoint(spec.File, spec.Line, spec.Condition, spec.HitCondition, incarnation, identity));
            }
            return true;
        }

        private bool LegacyGroupLifecycleSettling(bool ownedTeardown = false) =>
            _legacyStarting || _legacySessionStopActive || (_legacyDrainingSmoke && !ownedTeardown) ||
            _legacySessionId is null && _legacyBreakpointSessionId is not null;

        private async Task<CallToolResult> ApplyLegacyGroupUnderGateAsync(LegacyInstrumentationGroup group, bool clear,
            RequestId requestId, CancellationToken cancellationToken)
        {
            var files = group.Breakpoints.Select(static point => point.File)
                .Concat(group.Tracepoints.Select(static point => point.File)).Distinct(_legacyBreakpointPathComparer).ToArray();
            if (files.Any(file => !IsLegacyGroupMutationSourceConfirmed(file)))
                return LegacyUncertainError("Breakpoint application is unconfirmed; stop the session before changing this group.", "unknown");
            var groupSession = _legacySessionId;
            if (groupSession is not null && !_legacyBreakpointGate.Wait(0))
                return LegacyError("A breakpoint update is already in progress.");
            bool gateHeld = true;
            try
            {
                cancellationToken.ThrowIfCancellationRequested();
                (string File, LegacyRequestedLine[] Lines)[] replacements = [];
                if (groupSession is not null)
                {
                    replacements = files.Select(file => (File: file, Lines: SnapshotLegacyBreakpointLines(file,
                        excluding: clear ? group : null, adding: clear ? null : group))).ToArray();
                    if (_sessions.TryGetValue(groupSession, out var session)
                        && !session.SupportsLegacyBreakpointOptions(replacements.SelectMany(static item => item.Lines)))
                        return LegacyGroupFailure(group.Name, "DAP breakpoint options are unsupported.");
                    _legacyBreakpointSessionId = groupSession;
                }
                _legacyTraceRevision++;
                if (!clear)
                {
                    _legacyGroups.Add(group.Name, group);
                    _legacyTracepoints.AddRange(group.Tracepoints);
                    if (group.Tracepoints.Count != 0) _legacyTraceManagerCreated = true;
                }
                if (groupSession is not null)
                {
                    foreach (var file in files)
                    {
                        MarkLegacyBreakpointUnconfirmed(file);
                        _legacyGroupUnconfirmedFiles.Add(file);
                    }
                    _legacyGate.Release();
                    gateHeld = false;
                    bool failed = false;
                    foreach (var replacement in replacements)
                    {
                        var request = LegacyRequest(clear ? RemoveBreakpoint : AddBreakpoint, groupSession, new Dictionary<string, JsonElement>
                        {
                            ["file"] = JsonSerializer.SerializeToElement(replacement.File),
                            ["line"] = JsonSerializer.SerializeToElement(clear ? 1 : replacement.Lines[0].Line),
                        });
                        var update = await UpdateBreakpointAsync(request, requestId, cancellationToken, remove: clear, replacement.Lines)
                            .ConfigureAwait(false);
                        if (update.IsError == true) { failed = true; break; }
                    }
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (_legacySessionId != groupSession || failed)
                        return LegacyUncertainError("Group retained; breakpoint application is unconfirmed. Do not retry automatically.", "unknown");
                    foreach (var file in files)
                    {
                        _legacyGroupUnconfirmedFiles.Remove(file);
                        _legacyUnconfirmedBreakpointFiles.Remove(file);
                    }
                }
                if (clear)
                {
                    _legacyGroups.Remove(group.Name);
                    foreach (var point in group.Tracepoints) _legacyTracepoints.Remove(point);
                    ResetLegacyObservationFailureIfEmpty();
                }
                _legacyResources.SignalBreakpoints();
                return clear ? LegacyGroupCleared(group) : WithLegacyBreakpointState(() => LegacyGroupResponse(group, inspect: false));
            }
            finally
            {
                if (!gateHeld) await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                if (groupSession is not null)
                {
                    _legacyBreakpointSessionId = null;
                    _legacyBreakpointGate.Release();
                }
            }
        }

        private async Task<JsonObject> ClearLegacySmokeGroupUnderGateAsync(string name, RequestId requestId, CancellationToken cancellationToken,
            bool ownedTeardown = false)
        {
            if (name.StartsWith(LegacySmokeTraceGroupPrefix, StringComparison.Ordinal) || !_legacyGroups.TryGetValue(name, out var group))
                return new JsonObject { ["status"] = "FAIL", ["reason"] = "instrumentation group not found", ["group"] = name };
            if (LegacyGroupLifecycleSettling(ownedTeardown))
                return new JsonObject { ["status"] = "FAIL", ["reason"] = "A breakpoint or lifecycle operation is still settling.", ["group"] = name };
            var reply = await ApplyLegacyGroupUnderGateAsync(group, clear: true, requestId, cancellationToken).ConfigureAwait(false);
            if (reply.StructuredContent is { } body)
            {
                if (body.TryGetProperty("error", out var error) && error.ValueKind == JsonValueKind.String)
                    return new JsonObject { ["status"] = "FAIL", ["reason"] = error.GetString(), ["group"] = name };
                if (body.TryGetProperty("data", out var data) && data.ValueKind == JsonValueKind.Object)
                    return JsonNode.Parse(data.GetRawText())!.AsObject();
            }
            return new JsonObject { ["status"] = "FAIL", ["reason"] = "Instrumentation group cleanup outcome is unconfirmed.", ["group"] = name };
        }

        private CallToolResult LegacyGroupEnvelope(object data, params string[] actions)
        {
            var state = LegacySnapshot().State;
            var result = Result(new
            {
                state,
                next_actions = ExtendLegacyActions(state, actions),
                message = LegacyStateMessage(state),
                data
            }, false);
            return result.StructuredContent is { } body && Encoding.UTF8.GetByteCount(body.GetRawText()) <= MaximumSerializedInspectionBytes
                ? result : LegacyError("Instrumentation evidence exceeds 256 KiB.", state);
        }

        private CallToolResult LegacyGroupFailure(string name, string reason) =>
            LegacyGroupEnvelope(new { status = "FAIL", reason, group = name }, GroupCreate);

        private CallToolResult LegacyGroupResponse(LegacyInstrumentationGroup group, bool inspect)
        {
            var breakpoints = group.Breakpoints.Select(point => new
            {
                kind = "breakpoint",
                file = point.File,
                line = point.Line,
                condition = point.Condition,
                hit_condition = point.HitCondition,
                verified = point.Verified,
                id = point.Id,
                dap_line = point.DapLine,
                hit_count = _legacyBreakpointObserverSession?.GetLegacyHitCount(point.File, point.Line) ?? 0,
            }).ToArray();
            var tracepoints = group.Tracepoints.Select(point =>
            {
                var entries = _legacyTraceLog.Where(entry => entry.tracepoint_id == point.Id).ToArray();
                return new
                {
                    kind = "tracepoint",
                    id = point.Id,
                    file = point.File,
                    line = point.Line,
                    expression = point.Expression,
                    breakpoint_id = point.BreakpointId,
                    dap_line = point.DapLine,
                    hit_count = point.HitCount,
                    log_count = entries.Length,
                    logs = entries.Take(20).Select(static entry => new
                    { entry.line, entry.expression, entry.value, entry.tracepoint_id }).ToArray()
                };
            }).ToArray();
            var summary = new
            {
                group = group.Name,
                breakpoint_count = breakpoints.Length,
                tracepoint_count = tracepoints.Length,
                hit_count = breakpoints.Sum(static point => point.hit_count),
                trace_log_count = tracepoints.Sum(static point => point.log_count)
            };
            var applicationConfirmed = group.Breakpoints.Select(static point => point.File)
                .Concat(group.Tracepoints.Select(static point => point.File)).All(IsLegacyGroupMutationSourceConfirmed);
            var hitCountsComplete = group.Breakpoints.Count == 0 || (_legacySessionId is null
                ? !_legacyBreakpointObservationsIncomplete
                : _legacyBreakpointObserverSession is { } observer && observer.LegacyHitCountsComplete && LegacyBreakpointObservationsComplete());
            var complete = applicationConfirmed && (!inspect || hitCountsComplete);
            return LegacyGroupEnvelope(new
            {
                status = complete ? "PASS" : "FAIL",
                reason = !applicationConfirmed ? "instrumentation application is unconfirmed" : !complete ? "breakpoint hit counts are unconfirmed" : inspect ? "instrumentation group inspected" : "instrumentation group created",
                group = group.Name,
                breakpoints,
                tracepoints,
                application = !applicationConfirmed ? "unknown" : _legacySessionId is null ? "deferred" : "acknowledged",
                hit_counts_complete = hitCountsComplete,
                summary,
                evidence_refs = new[] { new { kind = "instrumentation_group", @ref = $"group:{group.Name}", summary = "instrumentation group" } }
            },
                GroupInspect, GroupClear);
        }

        private CallToolResult LegacyGroupCleared(LegacyInstrumentationGroup group) => LegacyGroupEnvelope(new
        {
            status = "PASS",
            reason = "instrumentation group cleared",
            group = group.Name,
            removed = new { breakpoints = group.Breakpoints.Count, tracepoints = group.Tracepoints.Count },
            summary = new { group = group.Name, breakpoint_count = 0, tracepoint_count = 0, hit_count = 0, trace_log_count = 0 },
            evidence_refs = new[] { new { kind = "instrumentation_group", @ref = $"group:{group.Name}", summary = "instrumentation group" } },
        }, GroupCreate);

        private bool LegacyFunctionOptionsFit(int replacementIndex, string name, string? condition, string? hitCondition)
        {
            long bytes = JsonSerializer.SerializeToUtf8Bytes(name).Length + JsonSerializer.SerializeToUtf8Bytes(condition).Length
                + JsonSerializer.SerializeToUtf8Bytes(hitCondition).Length;
            for (var index = 0; index < _legacyFunctionBreakpoints.Count; index++)
            {
                if (index == replacementIndex) continue;
                var point = _legacyFunctionBreakpoints[index];
                bytes += JsonSerializer.SerializeToUtf8Bytes(point.Name).Length + JsonSerializer.SerializeToUtf8Bytes(point.Condition).Length
                    + JsonSerializer.SerializeToUtf8Bytes(point.HitCondition).Length;
                if (bytes > MaximumSerializedInspectionBytes - 4096) return false;
            }
            return bytes <= MaximumSerializedInspectionBytes - 4096;
        }

        private bool LegacyBreakpointOptionsFit(int replacementIndex, string? condition, string? hitCondition)
        {
            long bytes = JsonSerializer.SerializeToUtf8Bytes(condition).Length + JsonSerializer.SerializeToUtf8Bytes(hitCondition).Length;
            for (var index = 0; index < _legacyBreakpoints.Count; index++)
            {
                if (index == replacementIndex) continue;
                var breakpoint = _legacyBreakpoints[index];
                bytes += JsonSerializer.SerializeToUtf8Bytes(breakpoint.Condition).Length + JsonSerializer.SerializeToUtf8Bytes(breakpoint.HitCondition).Length;
                if (bytes > MaximumSerializedInspectionBytes - 4096) return false;
            }
            return bytes <= MaximumSerializedInspectionBytes - 4096;
        }

        private static bool TryReadOptionalLegacyBreakpointOption(Dictionary<string, JsonElement> arguments, string name, out string? value)
        {
            value = null;
            if (!arguments.TryGetValue(name, out var element) || element.ValueKind == JsonValueKind.Null) return true;
            if (element.ValueKind != JsonValueKind.String) return false;
            value = element.GetString();
            return true;
        }

        private int FindLegacyBreakpoint(string file, int line)
        {
            for (var index = 0; index < _legacyBreakpoints.Count; index++)
            {
                var breakpoint = _legacyBreakpoints[index];
                if (breakpoint.Line == line && _legacyBreakpointPathComparer.Equals(breakpoint.File, file)) return index;
            }
            return -1;
        }

        private CallToolResult LegacyTraceCursorOperation(string name, Dictionary<string, JsonElement> arguments)
        {
            if (!TryReadOptionalLegacyBreakpointOption(arguments, "tracepoint_id", out var overrideFilter))
                return LegacyError("Invalid tracepoint ID.");
            var all = _legacyTraceLog.ToArray();
            if (name == MarkTraceCursor)
            {
                var filtered = overrideFilter is null ? all : all.Where(entry => entry.tracepoint_id == overrideFilter).ToArray();
                object cursor = _legacyTraceManagerCreated ? BuildLegacyTraceCursor(filtered, overrideFilter, all)
                    : new { after_timestamp = (double?)null, tracepoint_id = overrideFilter, buffer_start_timestamp = (double?)null, buffer_size = 0 };
                if (JsonSerializer.SerializeToUtf8Bytes(cursor).Length > 16 * 1024) return LegacyError("Trace cursor exceeds 16 KiB.");
                return LegacyBoundedUtilityResponse(new { cursor, buffer_size = filtered.Length, tracepoint_id = overrideFilter }, LegacySnapshot().State);
            }

            if (!arguments.TryGetValue("cursor", out var original)
                || original.ValueKind is not (JsonValueKind.Object or JsonValueKind.Number or JsonValueKind.Null)
                || (original.ValueKind == JsonValueKind.Object && Encoding.UTF8.GetByteCount(original.GetRawText()) > 16 * 1024))
                return LegacyError("Invalid trace cursor.");
            long? limit = null;
            if (arguments.TryGetValue("limit", out var limitValue) && limitValue.ValueKind != JsonValueKind.Null)
            {
                if (!JsonIntegerInput.TryRead(limitValue, out var count)) return LegacyError("Invalid trace limit.");
                limit = count;
            }
            if (!_legacyTraceManagerCreated)
            {
                object next;
                if (original.ValueKind == JsonValueKind.Object)
                {
                    var copied = JsonNode.Parse(original.GetRawText())!.AsObject();
                    if (overrideFilter is not null) copied["tracepoint_id"] = overrideFilter;
                    next = copied;
                }
                else next = new { after_timestamp = original, tracepoint_id = overrideFilter, buffer_start_timestamp = (double?)null, buffer_size = 0 };
                if (JsonSerializer.SerializeToUtf8Bytes(next).Length > 16 * 1024) return LegacyError("Trace cursor exceeds 16 KiB.");
                return LegacyBoundedUtilityResponse(new
                {
                    entries = Array.Empty<LegacyTraceEntry>(),
                    available = 0,
                    total = 0,
                    limit,
                    limited = false,
                    truncated = false,
                    stale = false,
                    dropped_count = 0,
                    cursor = original,
                    next_cursor = next
                }, LegacySnapshot().State);
            }

            double? after = null;
            long ordinal = 0;
            long dropGeneration = 0;
            string? cursorFilter = null;
            var markedEmpty = false;
            var useGlobal = false;
            if (original.ValueKind == JsonValueKind.Number)
            {
                if (!original.TryGetDouble(out var timestamp) || !double.IsFinite(timestamp)) return LegacyError("Invalid trace cursor.");
                after = timestamp;
            }
            else if (original.ValueKind == JsonValueKind.Object)
            {
                if (original.TryGetProperty("tracepoint_id", out var filterValue) && filterValue.ValueKind != JsonValueKind.Null)
                {
                    if (filterValue.ValueKind != JsonValueKind.String) return LegacyError("Invalid trace cursor.");
                    cursorFilter = filterValue.GetString();
                }
                useGlobal = overrideFilter is not null && cursorFilter != overrideFilter;
                var timeKey = useGlobal && original.TryGetProperty("global_after_timestamp", out _) ? "global_after_timestamp" : "after_timestamp";
                var ordinalKey = useGlobal && original.TryGetProperty("global_after_ordinal", out _) ? "global_after_ordinal" : "after_ordinal";
                if (!TryReadTraceTimestamp(original, timeKey, out after)
                    || !TryReadTraceInteger(original, ordinalKey, out ordinal)
                    || !TryReadTraceInteger(original, "drop_generation", out dropGeneration)) return LegacyError("Invalid trace cursor.");
                markedEmpty = (!original.TryGetProperty("after_timestamp", out var originalTime) || originalTime.ValueKind == JsonValueKind.Null)
                    && (!original.TryGetProperty("buffer_start_timestamp", out var start) || start.ValueKind == JsonValueKind.Null)
                    && original.TryGetProperty("buffer_size", out var size) && size.ValueKind == JsonValueKind.Number
                    && size.TryGetInt64(out var sizeValue) && sizeValue == 0;
            }

            var filter = overrideFilter ?? cursorFilter;
            if (useGlobal && after is { } globalTime && ordinal > 0)
            {
                long globalSeen = 0;
                long filteredSeen = 0;
                foreach (var entry in all)
                {
                    if (entry.timestamp != globalTime) continue;
                    globalSeen++;
                    if (entry.tracepoint_id == filter) filteredSeen++;
                    if (globalSeen >= ordinal) break;
                }
                ordinal = filteredSeen;
            }
            var retained = filter is null ? all : all.Where(entry => entry.tracepoint_id == filter).ToArray();
            var oldest = retained.Length == 0 ? (double?)null : retained[0].timestamp;
            bool stale;
            if (after is { } boundary)
            {
                if (oldest is null || oldest > boundary)
                    stale = original.ValueKind == JsonValueKind.Object ? _legacyTraceDropCount > dropGeneration : true;
                else
                    stale = oldest == boundary && ((original.ValueKind == JsonValueKind.Object && _legacyTraceDropCount > dropGeneration)
                        || retained.LongCount(entry => entry.timestamp == boundary) < ordinal);
            }
            else stale = original.ValueKind == JsonValueKind.Object && markedEmpty && _legacyTraceDropCount > dropGeneration;

            var availableEntries = new List<LegacyTraceEntry>(retained.Length);
            long sameTimestamp = 0;
            foreach (var entry in retained)
            {
                if (after is null || entry.timestamp > after || (entry.timestamp == after && ++sameTimestamp > ordinal))
                    availableEntries.Add(entry);
            }
            var available = availableEntries.Count;
            var pageCount = limit is null ? available : (int)Math.Min(available, Math.Max(limit.Value, 0));
            var page = availableEntries.Take(pageCount).ToArray();
            object nextCursor;
            if (limit is <= 0 && available > 0)
            {
                if (after is { } unadvanced)
                    nextCursor = BuildLegacyTraceBoundary(unadvanced, ordinal, filter, retained);
                else if (original.ValueKind == JsonValueKind.Object)
                {
                    if (!TryReadTraceInteger(original, "after_ordinal", out var originalOrdinal)) return LegacyError("Invalid trace cursor.");
                    var copied = JsonNode.Parse(original.GetRawText())!.AsObject();
                    copied["after_ordinal"] = originalOrdinal;
                    copied["tracepoint_id"] = filter;
                    nextCursor = copied;
                }
                else nextCursor = BuildLegacyTraceCursor([], filter);
            }
            else if (page.Length > 0)
            {
                var last = page[^1];
                long boundaryOrdinal = 0;
                foreach (var entry in retained)
                {
                    if (entry.timestamp == last.timestamp) boundaryOrdinal++;
                    if (ReferenceEquals(entry, last)) break;
                }
                nextCursor = BuildLegacyTraceBoundary(last.timestamp, boundaryOrdinal, filter, retained);
            }
            else if (after is { } unchanged) nextCursor = BuildLegacyTraceBoundary(unchanged, ordinal, filter, retained);
            else nextCursor = BuildLegacyTraceCursor(retained, filter);
            if (JsonSerializer.SerializeToUtf8Bytes(nextCursor).Length > 16 * 1024) return LegacyError("Trace cursor exceeds 16 KiB.");


            return LegacyBoundedUtilityResponse(new
            {
                entries = page,
                available,
                total = page.Length,
                limit,
                limited = limit is not null && available > Math.Max(limit.Value, 0),
                truncated = all.Length >= 1000,
                stale,
                dropped_count = stale ? (long?)null : 0,
                cursor = original,
                next_cursor = nextCursor
            }, LegacySnapshot().State);
        }

        private static bool TryReadTraceTimestamp(JsonElement cursor, string key, out double? result)
        {
            result = null;
            if (!cursor.TryGetProperty(key, out var value) || value.ValueKind == JsonValueKind.Null) return true;
            if (value.ValueKind != JsonValueKind.Number || !value.TryGetDouble(out var number) || !double.IsFinite(number)) return false;
            result = number;
            return true;
        }

        private static bool TryReadTraceInteger(JsonElement cursor, string key, out long result)
        {
            result = 0;
            return !cursor.TryGetProperty(key, out var value) || value.ValueKind == JsonValueKind.Null || JsonIntegerInput.TryRead(value, out result);
        }

        private Dictionary<string, object?> BuildLegacyTraceCursor(LegacyTraceEntry[] entries, string? filter, LegacyTraceEntry[]? global = null)
        {
            global ??= entries;
            var last = entries.Length == 0 ? null : entries[^1];
            var globalLast = global.Length == 0 ? null : global[^1];
            return new Dictionary<string, object?>
            {
                ["after_timestamp"] = last?.timestamp,
                ["after_ordinal"] = last is null ? 0 : entries.Count(entry => entry.timestamp == last.timestamp),
                ["global_after_timestamp"] = globalLast?.timestamp,
                ["global_after_ordinal"] = globalLast is null ? 0 : global.Count(entry => entry.timestamp == globalLast.timestamp),
                ["tracepoint_id"] = filter,
                ["buffer_start_timestamp"] = entries.Length == 0 ? null : entries[0].timestamp,
                ["buffer_size"] = entries.Length,
                ["append_generation"] = _legacyTraceAppendCount,
                ["drop_generation"] = _legacyTraceDropCount,
            };
        }

        private Dictionary<string, object?> BuildLegacyTraceBoundary(double timestamp, long ordinal, string? filter, LegacyTraceEntry[] retained) => new()
        {
            ["after_timestamp"] = timestamp,
            ["after_ordinal"] = ordinal,
            ["tracepoint_id"] = filter,
            ["buffer_start_timestamp"] = retained.Length == 0 ? null : retained[0].timestamp,
            ["buffer_size"] = retained.Length,
            ["append_generation"] = _legacyTraceAppendCount,
            ["drop_generation"] = _legacyTraceDropCount,
        };

        private CallToolResult LegacyOutputOperation(string name, Dictionary<string, JsonElement> arguments, DapOutputBuffer? buffer, CancellationToken cancellationToken)
        {
            static bool ReadPatterns(Dictionary<string, JsonElement> args, string key, out string[] patterns)
            {
                patterns = [];
                if (!args.TryGetValue(key, out var value) || value.ValueKind == JsonValueKind.Null) return true;
                if (value.ValueKind != JsonValueKind.Array || value.GetArrayLength() > 256) return false;
                var items = new List<string>();
                foreach (var item in value.EnumerateArray())
                {
                    if (item.ValueKind != JsonValueKind.String) return false;
                    items.Add(item.GetString()!);
                }
                patterns = items.ToArray();
                return true;
            }

            if (name == SearchOutput)
            {
                if (!arguments.TryGetValue("pattern", out var pattern) || pattern.ValueKind != JsonValueKind.String)
                    return LegacyError("Unsupported or invalid argument.");
                long contextLines = 2;
                if (arguments.TryGetValue("context_lines", out var context) && !JsonIntegerInput.TryRead(context, out contextLines))
                    return LegacyError("Unsupported or invalid argument.");
                string? category = null;
                if (arguments.TryGetValue("category", out var categoryValue))
                {
                    if (categoryValue.ValueKind is not (JsonValueKind.Null or JsonValueKind.String)) return LegacyError("Unsupported or invalid argument.");
                    category = categoryValue.GetString();
                }
                var result = DapOutputSearch.Search(buffer?.Snapshot(false, category) ?? string.Empty, pattern.GetString()!, contextLines, cancellationToken, echoPattern: false);
                if (result.Status == DapOutputSearchStatus.InvalidPattern) return Result(new { success = false, error = $"Invalid regex: {result.PatternError}" }, false);
                if (result.Status != DapOutputSearchStatus.Success) return LegacyError(result.Status == DapOutputSearchStatus.Timeout ? "OUTPUT_SEARCH_TIMEOUT" : "OUTPUT_SEARCH_TOO_LARGE");
                using var document = JsonDocument.Parse(result.SerializedContent!);
                var root = document.RootElement;
                var matches = root.GetProperty("matches").EnumerateArray().Select(static item => new
                {
                    line_number = item.GetProperty("lineNumber").GetInt32(),
                    match = item.GetProperty("match").GetString(),
                    context = item.GetProperty("context").EnumerateArray().Select(static line => line.GetString()).ToArray()
                }).ToArray();
                var search = new { pattern = pattern.GetString(), match_count = root.GetProperty("matchCount").GetInt32(), matches };
                return LegacySearchResponse(search);
            }
            var key = name == "output_checkpoint" ? "name" : "checkpoint";
            if (!arguments.TryGetValue(key, out var checkpoint) || checkpoint.ValueKind != JsonValueKind.String)
                return LegacyError("Unsupported or invalid argument.");
            if (name == "output_checkpoint") return LegacyEvidenceResponse(_legacyOutputEvidence.Checkpoint(checkpoint.GetString()!, buffer), checkpoint: true);
            if (!ReadPatterns(arguments, "required", out var required) || !ReadPatterns(arguments, "forbidden", out var forbidden))
                return LegacyError("Unsupported or invalid argument.");
            var regex = true;
            if (arguments.TryGetValue("regex", out var regexValue))
            {
                if (regexValue.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return LegacyError("Unsupported or invalid argument.");
                regex = regexValue.GetBoolean();
            }
            long maxMatches = 20;
            if (arguments.TryGetValue("max_matches", out var maxValue) && !JsonIntegerInput.TryRead(maxValue, out maxMatches))
                return LegacyError("Unsupported or invalid argument.");
            try
            {
                // A declared count above the stored one is accepted; the stored count, the 256 KiB
                // evidence budget and assertion truth still bound what is materialized.
                var data = _legacyOutputEvidence.Assert(checkpoint.GetString()!, required, forbidden, regex,
                    maxMatches, buffer, cancellationToken);
                return LegacyEvidenceResponse(data, checkpoint: false);
            }
            catch (InvalidOperationException ex) { return LegacyError(ex.Message); }
        }

        private static CallToolResult LegacyBuildResponse(LegacyBuildSnapshot snapshot, string state, string tool,
            bool includeWarnings, CancellationToken cancellationToken)
        {
            var stage = snapshot.Stage == "restore" ? "Restore" : "Build";
            string Failure(int? count) => count is int n
                ? $"{stage} failed: {n} errors"
                : $"{stage} failed: diagnostic counts are unavailable.";
            try
            {
                if (tool == RestartDebug)
                    return LegacyError(Failure(snapshot.CountErrors(cancellationToken)), state);

                var report = snapshot.Read(includeWarnings, MaximumSerializedInspectionBytes, cancellationToken);
                cancellationToken.ThrowIfCancellationRequested();
                var diagnosticsOnly = tool == GetBuildDiagnostics;
                if (report.Data is not { } data)
                    return LegacyError(diagnosticsOnly ? LegacyBuildSnapshot.SizeLimit : Failure(report.Errors), state);

                string serialized;
                if (diagnosticsOnly)
                    serialized = JsonSerializer.Serialize(new { state, next_actions = LegacyActions(state), message = report.Message, data });
                else
                {
                    var error = Failure(report.Errors);
                    serialized = JsonSerializer.Serialize(new
                    {
                        error, state, next_actions = LegacyActions(state),
                        message = $"Error: {error}. Try one of the suggested next_actions.", data,
                    });
                }
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                    return LegacyError(diagnosticsOnly ? LegacyBuildSnapshot.SizeLimit : Failure(report.Errors), state);
                cancellationToken.ThrowIfCancellationRequested();
                return SerializedResult(serialized, false);
            }
            catch (LegacyBuildDiagnosticsException exception)
            {
                return LegacyError(tool == GetBuildDiagnostics ? exception.Message : Failure(null), state);
            }
        }

        private async Task<CallToolResult> StartLegacyUnderGateAsync(
            RequestContext<CallToolRequestParams>? context, Dictionary<string, JsonElement> arguments,
            string? muxId, bool restarting, CancellationToken cancellationToken,
            string? resolvedProjectRoot = null, Action<long, string>? onPublished = null, LegacyLaunchTarget? progress = null)
        {
            if (!arguments.TryGetValue("program", out var program) || program.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(program.GetString()))
                return LegacyError("A program is required.");
            if (arguments.TryGetValue("stealth_mode", out var stealth) && stealth.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                return LegacyError("Invalid stealth_mode.");
            var requestedStealth = stealth.ValueKind == JsonValueKind.True;
            if (arguments.TryGetValue("pre_build", out var preBuild) && preBuild.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                return LegacyError("Invalid pre_build.");
            if (arguments.TryGetValue("stop_at_entry", out var stopAtEntry) && stopAtEntry.ValueKind is not (JsonValueKind.True or JsonValueKind.False))
                return LegacyError("Invalid stop_at_entry.");
            if (!arguments.ContainsKey("pre_build")) arguments["pre_build"] = JsonSerializer.SerializeToElement(true);
            if (!arguments.ContainsKey("stop_at_entry")) arguments["stop_at_entry"] = JsonSerializer.SerializeToElement(false);
            if (arguments["pre_build"].ValueKind == JsonValueKind.True)
            {
                lock (_lifetimeGate)
                {
                    _legacyBuildSnapshot = null;
                    _legacyBuildUnavailable = "The latest build attempt has not completed.";
                }
            }
            var launchConfig = new Dictionary<string, JsonElement>(arguments, StringComparer.Ordinal);
            arguments.Remove("stealth_mode");
            using var foreground = requestedStealth && OperatingSystem.IsWindows() ? new NativeForeground.LaunchSnapshot() : null;
            arguments["justMyCode"] = JsonSerializer.SerializeToElement(false);
            var startupFiles = _legacyBreakpoints.Select(static point => point.File).Concat(_legacyGroups.Values.SelectMany(static group => group.Breakpoints.Select(static point => point.File))).Concat(_legacyTracepoints.Where(static point => point.Armed).Select(static point => point.File)).Distinct(_legacyBreakpointPathComparer);
            var startupBreakpoints = startupFiles.SelectMany(file => SnapshotLegacyBreakpointLines(file).Select(line => (File: file, Line: line))).ToArray();
            arguments["breakpoints"] = JsonSerializer.SerializeToElement(startupBreakpoints.Select(static point => new { file = point.File, line = point.Line.Line }).ToArray());
            for (var index = 0; index < _legacyFunctionBreakpoints.Count; index++)
                _legacyFunctionBreakpoints[index] = _legacyFunctionBreakpoints[index] with { Verified = false };
            var breakpointOptions = startupBreakpoints.Select(static point => point.Line).ToArray();
            _legacyHasOwner = true;
            _legacyOwner = muxId;
            _legacyOwnerActivity = Stopwatch.GetTimestamp();
            _legacySessionGeneration++;
            var traceGeneration = _legacySessionGeneration;
            _legacyTraceLastContext = null;
            _legacyTracePauseVeto = false;
            foreach (var point in _legacyTracepoints) point.ResetObservation();
            foreach (var point in _legacyGroups.Values.SelectMany(static group => group.Breakpoints))
            { point.Verified = false; point.DapLine = null; point.Id = null; point.ObservedIncarnation = 0; }
            _legacyStarting = true;
            _legacyGate.Release();
            CallToolResult started;
            CallToolResult? buildFailure = null;
            var startCompleted = false;
            var adapterStartAttempted = false;
            LegacyResourceOwner.Generation? generation = null;
            LegacyResolvedLaunch? resolvedLaunch = null;
            try
            {
                cancellationToken.ThrowIfCancellationRequested();
                generation = _legacyResources.Begin();
                started = await StartAsync(context, cancellationToken, arguments, eventName =>
                {
                    generation.Observe(eventName);
                    if (eventName == "stopped") ScheduleLegacyTrace(traceGeneration);
                }, breakpointOptions, _legacyFunctionBreakpoints.ToArray(), restarting ? _legacyResolvedLaunch : null, value => resolvedLaunch = value,
                    () => adapterStartAttempted = true, new CleanupAuthority(true, muxId), progress: progress,
                    buildReporter: !restarting && arguments["pre_build"].ValueKind == JsonValueKind.True ? context?.Server : null,
                    requestedStealth: requestedStealth, captureForeground: foreground is null ? null : foreground.Capture,
                    resolvedProjectRoot: resolvedProjectRoot,
                    launchTraceExecution: new LegacyTraceExecution(traceGeneration, muxId)).ConfigureAwait(false);
                if (started.IsError == true && started.StructuredContent is { } result && result.TryGetProperty("kind", out var kind))
                {
                    if (kind.ValueEquals("start_debug_build_failed"))
                    {
                        LegacyBuildSnapshot snapshot;
                        lock (_lifetimeGate) snapshot = _legacyBuildSnapshot!;
                        buildFailure = LegacyBuildResponse(snapshot, "idle", restarting ? RestartDebug : StartDebug,
                            includeWarnings: false, cancellationToken);
                    }
                    else if (arguments["pre_build"].ValueKind == JsonValueKind.True &&
                        (kind.ValueEquals("start_debug_build_project_required") || kind.ValueEquals("start_debug_build_project_missing")))
                    {
                        lock (_lifetimeGate) _legacyBuildUnavailable = null;
                    }
                }
                startCompleted = true;
            }
            finally
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                _legacyStarting = false;
                lock (_lifetimeGate)
                    if (_legacyBuildSnapshot is null && _legacyBuildUnavailable == "The latest build attempt has not completed.")
                        _legacyBuildUnavailable = "No build result is available for the latest attempt.";
                if (!startCompleted && adapterStartAttempted) _legacyOutputEvidence.InvalidateForUnpublishedStart();
                if (!startCompleted && generation is not null) _legacyResources.Discard(generation);
                if (!startCompleted) { _legacyHasOwner = false; _legacyOwner = null; }
            }
            if (started.IsError == true || started.StructuredContent is not { } startContent
                || !startContent.TryGetProperty("debugSessionId", out var tokenElement)
                || tokenElement.GetString() is not { } token)
            {
                if (adapterStartAttempted) _legacyOutputEvidence.InvalidateForUnpublishedStart();
                _legacyResources.Discard(generation!);
                _legacyHasOwner = false;
                _legacyOwner = null;
                return buildFailure ?? LegacyNativeError(started);
            }
            _legacySessionId = token;
            _legacyInitialInspectionRevision = _legacyInspectionRevision;
            lock (_lifetimeGate)
                if (_outputs.TryGetValue(token, out var legacyOutput)) _legacyBreakpointObserverSession = legacyOutput.LegacySession;
            ReconcileLegacyFunctionBreakpoints();
            var published = false;
            var launchRequestId = context?.JsonRpcRequest.Id.ToString() ?? string.Empty;
            lock (_lifetimeGate)
            {
                if (!_shutdownRequested && !cancellationToken.IsCancellationRequested &&
                    _slots.TryGetValue(token, out var publishedSlot) && _sessions.TryGetValue(token, out var publishedSession))
                {
                    bool WhileCurrent(Func<bool> action)
                    {
                        lock (_lifetimeGate)
                        {
                            return !_shutdownRequested && !cancellationToken.IsCancellationRequested &&
                                Volatile.Read(ref _legacyHasOwner) && Volatile.Read(ref _legacyOwner) == muxId &&
                                Volatile.Read(ref _legacySessionId) == token && Interlocked.Read(ref _legacySessionGeneration) == traceGeneration &&
                                _slots.TryGetValue(token, out var liveSlot) && ReferenceEquals(liveSlot, publishedSlot) &&
                                _sessions.TryGetValue(token, out var liveSession) && ReferenceEquals(liveSession, publishedSession) &&
                                publishedSlot.TryRestoreStealthForeground(action);
                        }
                    }
                    published = publishedSlot.TryPublishLegacyLaunch(() =>
                    {
                        _legacyBreakpointObservationsIncomplete = false;
                        _legacyUnconfirmedBreakpointFiles.Clear();
                        _legacyUnconfirmedBreakpointOverflow = false;
                        _legacyResources.Publish(generation!, token);
                        _legacyLaunchConfig = launchConfig;
                        _legacyResolvedLaunch = resolvedLaunch;
                    }, foreground is null ? null : CreateRestore);

                    Func<CancellationToken, Task>? CreateRestore()
                    {
                        if (foreground?.Take() is not { } pin) return null;
                        var publishedAt = Stopwatch.GetTimestamp();
                        return async stop =>
                        {
                            void Terminal(NetCoreDbgSession _) => publishedSlot.RevokeStealthRestore();
                            publishedSession.NativeUiInvokeAuthorityRevoked += Terminal;
                            try { await pin.RestoreAsync(publishedSession, WhileCurrent, launchRequestId, token, publishedAt, stop).ConfigureAwait(false); }
                            finally { publishedSession.NativeUiInvokeAuthorityRevoked -= Terminal; }
                        };
                    }
                }
            }
            if (!published)
            {
                _legacyOutputEvidence.InvalidateForUnpublishedStart();
                _legacyResources.Discard(generation!);
                _legacySessionStopActive = true;
                _legacyGate.Release();
                CallToolResult cleanup;
                try { cleanup = await StopAsync(LegacyRequest(StopDebug, token, null), CancellationToken.None).ConfigureAwait(false); }
                finally
                {
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    _legacySessionStopActive = false;
                }
                if (cleanup.IsError != true)
                {
                    _legacySessionId = null;
                    _legacyBreakpointObserverSession = null;
                    _legacyHasOwner = false;
                    _legacyOwner = null;
                }
                cancellationToken.ThrowIfCancellationRequested();
                return LegacyError("The debug session closed before launch was published.");
            }
            onPublished?.Invoke(traceGeneration, token);
            ScheduleLegacyTrace(traceGeneration);
            var appType = resolvedLaunch!.AppType;
            var launchState = LegacySnapshot().State;
            if (restarting)
                return LegacyResponseWithMessage(
                    LegacyLaunchSummary.BuildRestartData(resolvedLaunch.Program, appType, resolvedLaunch.Warning),
                    launchState, LegacyLaunchSummary.RestartMessage(appType));
            return LegacyResponseWithMessage(
                LegacyLaunchSummary.BuildLaunchData(resolvedLaunch.Program, appType, resolvedLaunch.Warning,
                    resolvedLaunch.Profile.Metadata),
                launchState,
                LegacyLaunchSummary.StartMessage(appType) ?? LegacyStateMessage(launchState));
        }

        private (LegacySmokeOutputSource? Output, LegacySmokeTraceSource? Trace) CaptureLegacySmokeCursorSources()
        {
            if (_legacySessionId is not { } id || _legacyStarting || _legacyStopping || _legacyAttachClosing) return default;
            var origin = new LegacySmokeDebuggerOrigin(_legacySessionGeneration, id);
            LegacySmokeOutputSource? output;
            lock (_lifetimeGate)
                output = _outputs.TryGetValue(id, out var lifetime) ? new(origin, lifetime.Buffer) : null;
            return (output, new LegacySmokeTraceSource(origin, ReadLegacySmokeTracePage));
        }

        private (JsonObject Cursor, JsonObject? Delta) ReadLegacySmokeTracePage(LegacySmokeTraceCursor? cursor, int limit)
        {
            long after = cursor?.AfterSequence ?? _legacyTraceAppendCount, nextSequence = after;
            long firstNew = 0, ordinal = 0, boundaryOrdinal = 0;
            int count = 0, available = 0;
            double? start = null, latest = null, boundary = null;
            var entries = cursor is not null ? new JsonArray() : null;
            foreach (var entry in _legacyTraceLog)
            {
                if (entry.DebuggerGeneration != _legacySessionGeneration) continue;
                count++;
                start ??= entry.timestamp;
                ordinal = latest == entry.timestamp ? ordinal + 1 : 1;
                latest = entry.timestamp;
                if (entry.Sequence <= after)
                {
                    boundary = entry.timestamp;
                    boundaryOrdinal = ordinal;
                    continue;
                }
                available++;
                if (firstNew == 0) firstNew = entry.Sequence;
                if (entries is null || entries.Count == limit) continue;
                var row = new JsonObject
                {
                    ["timestamp"] = entry.timestamp, ["line"] = entry.line, ["thread_id"] = entry.thread_id,
                };
                LegacyRuntimeSmokeFileRunner.PutCompactText(row, "file", entry.file);
                LegacyRuntimeSmokeFileRunner.PutCompactText(row, "expression", entry.expression);
                LegacyRuntimeSmokeFileRunner.PutCompactText(row, "value", entry.value);
                LegacyRuntimeSmokeFileRunner.PutCompactText(row, "tracepoint_id", entry.tracepoint_id);
                entries.Add(row);
                boundary = entry.timestamp;
                boundaryOrdinal = ordinal;
                nextSequence = entry.Sequence;
            }
            if (boundary is null && cursor is { } startCursor)
            {
                TryReadTraceTimestamp(startCursor.Token, "after_timestamp", out boundary);
                TryReadTraceInteger(startCursor.Token, "after_ordinal", out boundaryOrdinal);
            }
            var continuation = new JsonObject
            {
                ["after_sequence"] = nextSequence, ["after_timestamp"] = boundary, ["after_ordinal"] = boundaryOrdinal,
                ["global_after_timestamp"] = boundary, ["global_after_ordinal"] = boundaryOrdinal, ["tracepoint_id"] = null,
                ["buffer_start_timestamp"] = start, ["buffer_size"] = count,
                ["append_generation"] = _legacyTraceAppendCount, ["drop_generation"] = _legacyTraceDropCount,
            };
            if (entries is null) return (continuation, null);
            long dropped = after >= _legacyTraceAppendCount ? 0 : (firstNew == 0 ? _legacyTraceAppendCount : firstNew - 1) - after;
            return (continuation, new JsonObject
            {
                ["entries"] = entries, ["available"] = available, ["limit"] = limit, ["limited"] = available > limit,
                ["stale_cursor"] = dropped > 0 || after > _legacyTraceAppendCount,
                ["dropped_count"] = dropped, ["truncated"] = count >= 1000,
            });
        }

        private (LegacyRuntimeSmokeEffect? Effect, Func<JsonObject, CancellationToken, Task<JsonObject>>? Observer) CreateLegacySmokeBindings(
            JsonNode? plan, long generation, string? sessionId, string? owner, string? projectRoot, RequestId requestId)
        {
            var v1 = LegacyRuntimeSmokeV1.IsPlan(plan);
            var uiAuthority = new SmokeUiAuthority();
            Task<LegacySmokeUiReply> BindUi(LegacySmokeUiWork work, CancellationToken token) =>
                BindLegacySmokeUiAsync(generation, sessionId, owner, uiAuthority, work, token);
            async Task<string?> DisconnectUi()
            {
                var result = await DisconnectLegacySmokeUiAsync(generation, sessionId, owner, uiAuthority).ConfigureAwait(false);
                return (string?)result?["status"] == "FAIL" ? (string?)result["reason"] : null;
            }
            Task<JsonObject?> DisconnectV1Ui() => DisconnectLegacySmokeUiAsync(generation, sessionId, owner, uiAuthority, v1: true);
            var hasHygiene = LegacyRuntimeSmokeFileRunner.UsesBaselineHygiene(plan);
            var fixtureProjectRoot = LegacyRuntimeSmokeFileRunner.UsesFixtureRestore(plan) ? projectRoot : null;
            if (!v1 && !LegacyRuntimeSmokeFileRunner.UsesBaselineLaunch(plan))
            {
                var current = CreateLegacySmokeEffect(plan, generation, sessionId, owner, hasHygiene ? RunHygiene : null,
                    fixtureProjectRoot, projectRoot, BindUi, DisconnectUi);
                return (current, CreateLegacySmokeObserver(plan, generation, sessionId, owner, current, projectRoot));
            }

            var hasTracepoints = !v1 && LegacyRuntimeSmokeFileRunner.UsesTracepoint(plan);
            var v1Slot = v1 && sessionId is not null ? _slots.GetValueOrDefault(sessionId) : null;
            var v1Points = LegacyRuntimeSmokeV1.UsesTrace(plan) ? AdmitLegacySmokeV1Tracepoints(owner) : null;
            var runV1Trace = v1Points is null ? null : CreateLegacySmokeTracepointScope(generation, sessionId, owner, v1Points).RunV1;
            var (v1Stops, v1UsesTeardownDebugger) = LegacyRuntimeSmokeV1.DescribeDebuggerDrain(plan);
            var cleanup = v1 || LegacyRuntimeSmokeFileRunner.UsesPlanCleanup(plan) || LegacyRuntimeSmokeFileRunner.UsesCaseDebugCleanup(plan)
                ? CreateLegacySmokeCleanupScope(generation, sessionId, owner, sequential: v1, requestId, v1 ? V1Stopped : null,
                    v1 ? DisconnectV1Ui : null) : default;
            LegacyRuntimeSmokeTracepointScope? tracepoints = null;
            Func<JsonObject, CancellationToken, Task<JsonObject>>? observer = null;
            var effect = new LegacyRuntimeSmokeEffect
            {
                CursorOrigin = sessionId is null ? null : new(generation, sessionId),
                MediaRedactor = LegacyRuntimeSmokeFileRunner.UsesMedia(plan) ? new() : null,
                Ui = BindUi,
                DisconnectUi = v1 ? null : DisconnectUi,
                V1DisconnectUi = v1 ? DisconnectV1Ui : null,
                V1ProviderText = v1 ? (selector, text, token) => ReplaceSmokeTextAsync(selector, text, generation, sessionId,
                    v1Slot, owner, requestId, token) : null,
                V1 = v1 ? new(projectRoot, RunV1Step, (teardown, fixtures) =>
                {
                    v1Slot = null;
                    return cleanup.Scope.FinishV1!(teardown, fixtures);
                }) : null,
                BaselineLaunch = v1 ? null : (launch, runEffect, token) => Launch(launch.Deserialize<Dictionary<string, JsonElement>>()!, runEffect, token),
                BaselineHygiene = hasHygiene ? RunHygiene : null,
                FixtureProjectRoot = fixtureProjectRoot,
                DiagnosticProjectRoot = projectRoot,
                V1UsesTeardownDebugger = v1UsesTeardownDebugger,
                PlanCleanup = cleanup.Scope is not null && (!v1 || v1Stops)
                    ? new(() => cleanup.Scope.Stop(), () => cleanup.Scope.ObserveRegistry(), () => cleanup.Scope.ClearTraceLog()) : null,
                Tracepoints = hasTracepoints ? new((probe, guarded, after, token, media) => tracepoints!.Observe(probe, guarded, after, token, media),
                    id => tracepoints?.ReadHit(id) ?? LegacyRuntimeSmokeTraceHit.None, probes => tracepoints!.Remove(probes),
                    id => tracepoints?.RemoveExact(id) ?? Task.FromResult(new LegacyRuntimeSmokeTracepointCleanup(0, "The plan has no original debug session for tracepoint cleanup.")),
                    () => tracepoints!.Cleanup(), (media, token) => tracepoints!.MarkBeforeDispatch(media, token)) : null,
                ProcessMetric = v1 ? null : (pid, token) => CaptureLegacySmokeProcessMetricAsync(generation, sessionId, owner, pid, token),
            };
            return (effect, v1 ? null : Observe);

            async Task<JsonObject> RunV1Step(LegacySmokeV1Step step, LegacyRuntimeSmokeEffect runEffect, CancellationToken token)
            {
                if (step is LegacySmokeV1OutputStep output)
                    return await RunLegacySmokeV1OutputAsync(output, generation, sessionId, owner, token).ConfigureAwait(false);
                if (step is LegacySmokeV1HygieneStep hygiene)
                    return await RunHygiene(hygiene.Hygiene, token).ConfigureAwait(false);
                if (step is LegacySmokeV1GroupClearStep clear)
                {
                    await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                    try
                    {
                        if (!MatchesSmokeSession())
                            return new JsonObject { ["status"] = "FAIL", ["reason"] = "Debug session changed before instrumentation cleanup.", ["group"] = clear.Group };
                        return await ClearLegacySmokeGroupUnderGateAsync(clear.Group, requestId, token).ConfigureAwait(false);
                    }
                    finally { _legacyGate.Release(); }
                }
                if (step is LegacySmokeV1FreshnessStep freshness)
                {
                    await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                    try
                    {
                        var root = sessionId is not null && _legacyAttachSession is null ? _legacyResolvedLaunch?.ProjectRoot ?? projectRoot : projectRoot;
                        var (verified, failure) = await VerifyLegacyFreshnessUnderGateAsync(freshness.Arguments, root, generation, sessionId,
                            owner, FreshnessUse.Plan, token).ConfigureAwait(false);
                        return failure is null ? JsonSerializer.SerializeToNode(verified)!.AsObject()
                            : new JsonObject { ["status"] = "FAIL", ["reason"] = failure.Reason };
                    }
                    finally { _legacyGate.Release(); }
                }
                if (step is LegacySmokeV1StopStep)
                {
                    var stopError = await cleanup.StopV1!(token).ConfigureAwait(false);
                    return stopError is null
                        ? new JsonObject { ["status"] = "PASS", ["mode"] = "graceful", ["result"] = new JsonObject { ["success"] = true } }
                        : new JsonObject { ["status"] = "FAIL", ["mode"] = "graceful", ["reason"] = stopError };
                }
                if (step is LegacySmokeV1RegistryCountStep)
                    return await cleanup.CountV1!(token).ConfigureAwait(false);
                if (step is LegacySmokeV1EvaluateStep evaluation)
                    return await ObserveLegacySmokeEvaluationAsync(evaluation.Expression, null, generation, sessionId, owner,
                        runEffect, token, evaluation).ConfigureAwait(false);
                if (step is LegacySmokeV1TraceStep trace)
                    return await runV1Trace!(trace, token).ConfigureAwait(false);
                var launch = (LegacySmokeV1LaunchStep)step;
                var (data, error) = await Launch(launch.Arguments, runEffect, token).ConfigureAwait(false);
                return error is null
                    ? new JsonObject { ["status"] = "PASS", ["reason"] = "launch completed", ["result"] = data }
                    : new JsonObject { ["status"] = "BLOCKED", ["reason"] = error, ["operation"] = "launch" };
            }

            async Task<JsonObject> RunHygiene(LegacySmokeHygiene hygiene, CancellationToken token)
            {
                (string? file, string? scopeError) = hygiene.File is { } requested ? LegacyHygieneFile(requested, projectRoot) : (null, null);
                await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    if (!MatchesSmokeSession())
                        return new JsonObject { ["status"] = "FAIL", ["reason"] = "Debug session changed before runtime smoke hygiene." };
                    var result = await RunLegacyHygieneUnderGateAsync(file, scopeError, hygiene.ClearBreakpoints, hygiene.ClearTraceLog,
                        hygiene.ClearExceptionFilters, requestId, token).ConfigureAwait(false);
                    return JsonSerializer.SerializeToNode(result)!.AsObject();
                }
                finally { _legacyGate.Release(); }
            }

            bool MatchesSmokeSession() => generation == _legacySessionGeneration && sessionId == _legacySessionId &&
                !_legacyStarting && !_legacyStopping && !_legacyAttachClosing && (sessionId is null || _legacyHasOwner && _legacyOwner == owner);

            Task<JsonObject> Observe(JsonObject probe, CancellationToken token)
            {
                observer ??= CreateLegacySmokeObserver(plan, generation, sessionId, owner, effect, projectRoot)!;
                return observer(probe, token);
            }

            async Task<(JsonObject? Data, string? Error)> Launch(Dictionary<string, JsonElement> arguments,
                LegacyRuntimeSmokeEffect runEffect, CancellationToken token)
            {
                if (projectRoot is null) return (null, "Resolved project root is required for runtime smoke launch.");
                arguments.TryAdd("pre_build", JsonSerializer.SerializeToElement(false));
                if (arguments.TryGetValue("build_configuration", out var configuration) &&
                    configuration.ValueKind == JsonValueKind.String && configuration.GetString() == string.Empty)
                    arguments.Remove("build_configuration");
                await _legacyLifecycle.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                    try
                    {
                        if (generation != _legacySessionGeneration || _legacySessionId is not null || _legacyHasOwner ||
                            _legacyStarting || _legacyStopping || _legacyAttachClosing || _legacyBreakpointSessionId is not null || !LegacyIdleCleanupConfirmed())
                            return (null, "Runtime smoke baseline launch no longer has an idle debugger.");
                        if (RetireLegacyWpfScope() is { } oldModifiers)
                            return (null, oldModifiers.Message);
                        CallToolResult started;
                        try
                        {
                            started = await StartLegacyUnderGateAsync(null, arguments, owner, restarting: false, token, projectRoot,
                                    (publishedGeneration, publishedSessionId) => Publish(runEffect, publishedGeneration, publishedSessionId))
                                .ConfigureAwait(false);
                        }
                        finally
                        {
                            if (sessionId is null && generation != _legacySessionGeneration)
                            {
                                runEffect.BaselineCleanupUnconfirmed = _legacySessionId is not null || !LegacyIdleCleanupConfirmed();
                                if (cleanup.Scope is not null && !runEffect.BaselineCleanupUnconfirmed)
                                    cleanup = CreateLegacySmokeCleanupScope(_legacySessionGeneration, null, owner, sequential: v1, requestId);
                            }
                        }
                        if (started.StructuredContent is not { } body)
                            return (null, "Runtime smoke launch did not return an observed result.");
                        if (body.TryGetProperty("error", out var error)) return (null, error.GetString());
                        var data = body.GetProperty("data");
                        if (v1) return (JsonNode.Parse(data.GetRawText())!.AsObject(), null);
                        var projection = new JsonObject { ["success"] = data.GetProperty("success").GetBoolean(), ["program"] = data.GetProperty("program").GetString() };
                        if (data.TryGetProperty("warning", out var warning)) projection["warning"] = warning.GetString();
                        return (projection, null);
                    }
                    finally { _legacyGate.Release(); }
                }
                finally { _legacyLifecycle.Release(); }
            }

            void V1Stopped(long idleGeneration)
            {
                generation = idleGeneration;
                sessionId = null;
                v1Slot = null;
            }

            void Publish(LegacyRuntimeSmokeEffect runEffect, long publishedGeneration, string publishedSessionId)
            {
                generation = publishedGeneration;
                sessionId = publishedSessionId;
                uiAuthority = new SmokeUiAuthority { PlanLaunch = true };
                runEffect.PublishLaunch(new(publishedGeneration, publishedSessionId), _legacyTraceAppendCount);
                if (cleanup.Scope is not null) cleanup = CreateLegacySmokeCleanupScope(generation, sessionId, owner, sequential: v1, requestId,
                    v1 ? V1Stopped : null, v1 ? DisconnectV1Ui : null);
                if (v1)
                {
                    v1Slot = _slots.GetValueOrDefault(publishedSessionId);
                    if (v1Points is not null)
                        runV1Trace = CreateLegacySmokeTracepointScope(generation, sessionId, owner, v1Points).RunV1;
                    return;
                }
                if (hasTracepoints) tracepoints = CreateLegacySmokeTracepointScope(generation, sessionId, owner).V2;
                lock (_lifetimeGate)
                    if (_outputs.TryGetValue(publishedSessionId, out var output))
                        _legacyOutputEvidence.Checkpoint("default", output.Buffer);
            }
        }

        private LegacyRuntimeSmokeEffect CreateLegacySmokeEffect(JsonNode? plan, long generation, string? sessionId, string? owner,
            Func<LegacySmokeHygiene, CancellationToken, Task<JsonObject>>? hygiene, string? fixtureProjectRoot, string? projectRoot,
            LegacySmokeUiBinding bindUi, Func<Task<string?>> disconnectUi)
        {
            var tracepoints = LegacyRuntimeSmokeFileRunner.UsesTracepoint(plan);
            var processMetrics = sessionId is not null;
            var planCleanup = LegacyRuntimeSmokeFileRunner.UsesPlanCleanup(plan) || LegacyRuntimeSmokeFileRunner.UsesCaseDebugCleanup(plan);
            return new LegacyRuntimeSmokeEffect
            {
                CursorOrigin = sessionId is null ? null : new(generation, sessionId),
                Ui = bindUi,
                MediaRedactor = LegacyRuntimeSmokeFileRunner.UsesMedia(plan) ? new() : null,
                DiagnosticProjectRoot = projectRoot,
                DisconnectUi = disconnectUi,
                BaselineHygiene = hygiene,
                FixtureProjectRoot = fixtureProjectRoot,
                PlanCleanup = planCleanup ? CreateLegacySmokeCleanupScope(generation, sessionId, owner).Scope : null,
                Tracepoints = tracepoints ? CreateLegacySmokeTracepointScope(generation, sessionId, owner).V2 : null,
                ProcessMetric = processMetrics ? (pid, token) => CaptureLegacySmokeProcessMetricAsync(generation, sessionId, owner, pid, token) : null,
            };
        }

        private static (string? File, string? Error) LegacyHygieneFile(string requested, string? root)
        {
            if (root is null || !NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(root, out var normalizedRoot, requireExistingFile: false))
                return (null, "Project root unavailable.");
            string candidate;
            try { candidate = Path.GetFullPath(requested, normalizedRoot); }
            catch (Exception exception) when (exception is ArgumentException or NotSupportedException or PathTooLongException)
            { return (null, "Invalid file scope."); }
            if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(candidate, out var file, requireExistingFile: false))
                return (null, "Invalid file scope.");
            var prefix = Path.EndsInDirectorySeparator(normalizedRoot) ? normalizedRoot : normalizedRoot + Path.DirectorySeparatorChar;
            var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
            return file.StartsWith(prefix, comparison) ? (file, null) : (null, "Path outside project root.");
        }

        private async Task<Dictionary<string, object?>> RunLegacyHygieneUnderGateAsync(string? breakpointFile, string? validationError,
            bool clearPoints, bool clearLog, bool clearFilters, RequestId requestId, CancellationToken cancellationToken)
        {
            var session = _legacySessionId;
            bool gateHeld = true, breakpointHeld = false;
            try
            {
                var errors = new List<object>();
                var remaining = new List<object>();
                var clearedPoints = 0;
                var clearedLog = 0;
                var clearedFilters = 0;
                var clearedTraces = 0;
                Dictionary<string, object?> HygieneResult(string status, string reason, string? validationError = null)
                {
                    var data = new Dictionary<string, object?>
                    {
                        ["status"] = status,
                        ["reason"] = reason,
                        ["cleared"] = new { breakpoints = clearedPoints, trace_log_entries = clearedLog, exception_filters = clearedFilters },
                        ["remaining_breakpoints"] = remaining,
                        ["cleanup_errors"] = errors,
                    };
                    if (validationError is not null) data["validation_error"] = validationError;
                    if (clearedTraces != 0) data["tracepoints_removed"] = clearedTraces;
                    return data;
                }
                if (validationError is not null) return HygieneResult("FAIL", "invalid file scope", validationError);
                if (clearLog) clearedLog = ClearLegacyTraceLogUnderGate();
                bool InScope(string file) => breakpointFile is null || _legacyBreakpointPathComparer.Equals(file, breakpointFile);
                var stoppedOnFailure = false;
                if (clearPoints)
                {
                    if (session is not null)
                    {
                        if (!_legacyBreakpointGate.Wait(0))
                            errors.Add(new { operation = "clear_breakpoints", error = "A breakpoint update is already in progress." });
                        else { breakpointHeld = true; _legacyBreakpointSessionId = session; }
                        stoppedOnFailure = !breakpointHeld;
                    }
                    async Task<bool> ApplyFileAsync(string file, string operation)
                    {
                        if (session is null) return true;
                        var lines = SnapshotLegacyBreakpointLines(file);
                        MarkLegacyBreakpointUnconfirmed(file);
                        var replacementRequest = LegacyRequest(RemoveBreakpoint, session, new Dictionary<string, JsonElement>
                        {
                            ["file"] = JsonSerializer.SerializeToElement(file),
                            ["line"] = JsonSerializer.SerializeToElement(1),
                        });
                        _legacyGate.Release();
                        gateHeld = false;
                        var update = await UpdateBreakpointAsync(replacementRequest, requestId, cancellationToken, remove: true, lines).ConfigureAwait(false);
                        await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                        gateHeld = true;
                        if (_legacySessionId != session || update.IsError == true)
                        {
                            errors.Add(new { operation, error = "Breakpoint application was refused or is unconfirmed; do not retry automatically." });
                            return false;
                        }
                        _legacyUnconfirmedBreakpointFiles.Remove(file);
                        return true;
                    }
                    var directTraces = _legacyTracepoints.Where(point => InScope(point.File)
                        && !IsLegacyGroupTracepoint(point)).ToArray();
                    var files = _legacyBreakpoints.Where(point => InScope(point.File)).Select(static point => point.File).Distinct(_legacyBreakpointPathComparer);
                    if (breakpointHeld && session is not null && _sessions.TryGetValue(session, out var adapter))
                    {
                        // Hygiene removes traces before user breakpoints, so either stage can expose a predicate.
                        var traceFiles = directTraces.Where(static point => point.Armed).Select(static point => point.File)
                            .Distinct(_legacyBreakpointPathComparer);
                        if (!adapter.SupportsLegacyBreakpointOptions(traceFiles.Where(IsLegacyTraceSourceConfirmed)
                            .SelectMany(file => SnapshotLegacyBreakpointLines(file, excludeDirectTraces: true))))
                        {
                            errors.Add(new { operation = "clear_tracepoints", error = "DAP breakpoint options are unsupported." });
                            stoppedOnFailure = true;
                        }
                        else if (_legacyGroups.Count != 0 && !adapter.SupportsLegacyBreakpointOptions(files.Where(IsLegacyTraceSourceConfirmed)
                            .SelectMany(file => SnapshotLegacyBreakpointLines(file, excludeUserBreakpoints: true, excludeDirectTraces: true))))
                        {
                            errors.Add(new { operation = "clear_breakpoints", error = "DAP breakpoint options are unsupported." });
                            stoppedOnFailure = true;
                        }
                    }
                    foreach (var point in directTraces)
                    {
                        if (stoppedOnFailure) break;
                        if (!point.Armed)
                        {
                            _legacyTracepoints.Remove(point);
                            clearedTraces++;
                            continue;
                        }
                        if (!IsLegacyTraceSourceConfirmed(point.File))
                        {
                            errors.Add(new { operation = "clear_tracepoints", error = "Breakpoint application is unconfirmed; do not retry automatically." });
                            stoppedOnFailure = true;
                            break;
                        }
                        _legacyTraceRevision++;
                        _legacyTracepoints.Remove(point);
                        _legacyResources.SignalBreakpoints();
                        if (!await ApplyFileAsync(point.File, "clear_tracepoints").ConfigureAwait(false)) { stoppedOnFailure = true; break; }
                        clearedTraces++;
                        if (LegacyPhysicalBinding(point.File, point.Line) is null) clearedPoints++;
                    }
                    foreach (var file in files.ToArray())
                    {
                        if (stoppedOnFailure) break;
                        if (!IsLegacyTraceSourceConfirmed(file))
                        {
                            errors.Add(new { operation = "clear_breakpoints", error = "Breakpoint application is unconfirmed; do not retry automatically." });
                            stoppedOnFailure = true;
                            break;
                        }
                        var removed = WithLegacyBreakpointState(() =>
                        {
                            var matches = _legacyBreakpoints.Where(point => _legacyBreakpointPathComparer.Equals(point.File, file)).ToArray();
                            foreach (var point in matches) { _legacyBreakpointObservations.Remove(point.Incarnation); _legacyBreakpoints.Remove(point); }
                            if (matches.Length != 0) { _legacyTraceRevision++; _legacyResources.SignalBreakpoints(); }
                            return matches.Count(point => LegacyPhysicalBinding(file, point.Line) is null);
                        });
                        if (!await ApplyFileAsync(file, "clear_breakpoints").ConfigureAwait(false)) { stoppedOnFailure = true; break; }
                        clearedPoints += removed;
                    }
                    ResetLegacyObservationFailureIfEmpty();
                    if (!stoppedOnFailure && breakpointFile is null && _legacyFunctionBreakpoints.Count != 0)
                    {
                        ReconcileLegacyFunctionBreakpoints();
                        var functions = _legacyFunctionBreakpoints.ToArray();
                        _legacyFunctionBreakpoints.Clear();
                        if (session is not null && _legacyBreakpointObserverSession is { SupportsFunctionBreakpoints: true })
                        {
                            _legacyGate.Release(); gateHeld = false;
                            var update = await UpdateFunctionBreakpointsAsync(session, [], requestId, cancellationToken).ConfigureAwait(false);
                            await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false); gateHeld = true;
                            if (_legacySessionId != session || update is not { Outcome: DapBreakpointUpdateOutcome.Added or DapBreakpointUpdateOutcome.Unsupported })
                            {
                                _legacyFunctionBreakpoints.AddRange(functions);
                                errors.Add(new { operation = "clear_breakpoints", error = "Function breakpoint application was refused or is unconfirmed; do not retry automatically." });
                                stoppedOnFailure = true;
                            }
                        }
                        if (!stoppedOnFailure) clearedPoints += functions.Length;
                    }
                }
                if (clearFilters && session is not null && _legacySessionId == session)
                {
                    var filterRequest = LegacyRequest(ConfigureExceptions, session, new Dictionary<string, JsonElement> { ["filters"] = JsonSerializer.SerializeToElement(Array.Empty<string>()) });
                    _legacyGate.Release(); gateHeld = false;
                    var update = await ConfigureExceptionsAsync(filterRequest, requestId, cancellationToken).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false); gateHeld = true;
                    if (_legacySessionId != session || update.IsError == true)
                        errors.Add(new { operation = "clear_exception_filters", error = "Exception filter clear failed or is unconfirmed; do not retry automatically." });
                    else clearedFilters = 1;
                }
                if (_legacyUnconfirmedBreakpointOverflow || _legacyUnconfirmedBreakpointFiles.Any(InScope) || _legacyGroupUnconfirmedFiles.Any(InScope))
                    errors.Add(new { operation = "clear_breakpoints", error = "Breakpoint application is unconfirmed; do not retry automatically." });
                WithLegacyBreakpointState(() =>
                {
                    foreach (var site in LegacySourceLocations(breakpointFile))
                        remaining.Add(new { file = site.File, line = site.Request.Line, dap_line = site.DapLine, condition = site.UserCondition, verified = site.Verified });
                    if (breakpointFile is null)
                    {
                        ReconcileLegacyFunctionBreakpoints();
                        foreach (var point in _legacyFunctionBreakpoints)
                            remaining.Add(new { function = point.Name, condition = point.Condition, hit_condition = point.HitCondition, verified = point.Verified });
                    }
                    return true;
                });
                if (remaining.Count != 0) return HygieneResult("FAIL", "targeted breakpoints remain after hygiene preflight");
                if (errors.Count != 0) return HygieneResult("FAIL", "hygiene cleanup failed");
                return HygieneResult("PASS", "no targeted breakpoints remain after hygiene preflight");
            }
            finally
            {
                if (!gateHeld) await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                if (breakpointHeld)
                {
                    _legacyBreakpointSessionId = null;
                    _legacyBreakpointGate.Release();
                }
            }
        }

        private enum FreshnessUse { Direct, Plan, Diagnostic }
        private sealed record FreshnessFailure(string Kind, string Reason);

        private async Task<(object? Data, FreshnessFailure? Error)> VerifyLegacyFreshnessUnderGateAsync(LegacyDebugFreshness.Arguments arguments,
            string? projectPath, long generation, string? sessionId, string? owner, FreshnessUse use, CancellationToken token)
        {
            var scopeError = ScopeError();
            if (scopeError is not null) return (null, scopeError);
            NetCoreDbgSession? session = null;
            if (sessionId is not null && (!_sessions.TryGetValue(sessionId, out session) || !_isUsable(session)))
                return (null, new("session_unavailable", "Debug session state is unavailable."));
            var snapshot = session?.GetLegacyResourceState();
            bool diagnostic = use == FreshnessUse.Diagnostic;
            if (!diagnostic && (snapshot is { Complete: false } or { DetailsComplete: false }))
                return (null, new("session_incomplete", "Debug session evidence is incomplete."));
            var inventory = session?.GetRuntimeInventory(true, MaximumSerializedInspectionBytes,
                retainModuleKeys: diagnostic && arguments.Modules.Length != 0);
            if (!diagnostic && inventory is { Status: not DapRuntimeInventoryStatus.Success })
                return (null, new("inventory_unavailable", "Runtime inventory state is unavailable or too large."));
            var moduleContent = inventory is null ? "{\"modules\":[]}" : inventory.Value.SerializedContent;
            _legacyGate.Release();
            object? data = null;
            FreshnessFailure? error = null;
            try
            {
                data = await Task.Run(() =>
                {
                    using var moduleDocument = moduleContent is null ? null : JsonDocument.Parse(moduleContent);
                    return LegacyDebugFreshness.Verify(arguments, projectPath, snapshot?.ProcessId, snapshot?.ProcessName,
                        snapshot?.Sources, moduleDocument?.RootElement.GetProperty("modules") ?? default, inventory?.ModuleKeys);
                }, token).ConfigureAwait(false);
            }
            catch (Exception exception) when (exception is ArgumentException or NotSupportedException or PathTooLongException or IOException or UnauthorizedAccessException)
            {
                error = new("invalid_path", "Invalid or unavailable freshness path.");
            }
            finally { await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false); }
            token.ThrowIfCancellationRequested();
            if (sessionId is not null && (!_sessions.TryGetValue(sessionId, out var current) || !ReferenceEquals(current, session)))
                return (null, Changed());
            return (data, ScopeError() ?? error);

            static FreshnessFailure Changed() => new("session_changed", "Debug session changed before freshness observation.");

            FreshnessFailure? ScopeError()
            {
                if (generation != _legacySessionGeneration || sessionId != _legacySessionId || _legacyStarting || _legacyStopping || _legacyAttachClosing)
                    return Changed();
                bool ownerMismatch = use != FreshnessUse.Direct && sessionId is not null ? !_legacyHasOwner || _legacyOwner != owner
                    : owner is not null && _legacyHasOwner && _legacyOwner is not null && _legacyOwner != owner;
                return ownerMismatch ? new("session_changed", "Debug session is owned by another agent.") : null;
            }
        }

        private async Task<JsonObject> RunLegacySmokeV1OutputAsync(LegacySmokeV1OutputStep step, long generation, string? sessionId,
            string? owner, CancellationToken token)
        {
            await _legacyGate.WaitAsync(token).ConfigureAwait(false);
            try
            {
                if (_legacySessionGeneration != generation || _legacySessionId != sessionId || _legacyStarting ||
                    _legacyStopping || _legacyAttachClosing || (sessionId is not null && (!_legacyHasOwner || _legacyOwner != owner)))
                    return Failure("Debug session changed before runtime smoke output.");
                DapOutputBuffer? buffer = null;
                if (sessionId is null)
                {
                    if (!LegacyIdleCleanupConfirmed()) return Failure("Debug session cleanup is unconfirmed.");
                }
                else
                {
                    lock (_lifetimeGate)
                    {
                        if (!_outputs.TryGetValue(sessionId, out var output)) return Failure("Debug output is unavailable.");
                        buffer = output.Buffer;
                    }
                }
                token.ThrowIfCancellationRequested();
                object data;
                if (step.Name == "output_checkpoint") data = _legacyOutputEvidence.Checkpoint(step.Checkpoint, buffer);
                else
                {
                    try { data = _legacyOutputEvidence.Assert(step.Checkpoint, step.Required, step.Forbidden, step.Regex, step.MaxMatches, buffer, token); }
                    catch (InvalidOperationException exception) { return Failure(exception.Message); }
                }
                return JsonSerializer.SerializeToNode(data)!.AsObject();
            }
            finally { _legacyGate.Release(); }

            JsonObject Failure(string reason) => new() { ["status"] = "FAIL", ["reason"] = reason, ["checkpoint"] = step.Checkpoint };
        }

        private int ClearLegacyTraceLogUnderGate()
        {
            int cleared = _legacyTraceLog.Count;
            _legacyTraceDropCount += cleared;
            _legacyTraceLog.Clear();
            return cleared;
        }

        private (LegacyRuntimeSmokeCleanupScope Scope, Func<CancellationToken, Task<string?>>? StopV1, Func<CancellationToken, Task<JsonObject>>? CountV1)
            CreateLegacySmokeCleanupScope(long generation, string? sessionId, string? owner, bool sequential = false,
                RequestId requestId = default, Action<long>? v1Stopped = null, Func<Task<JsonObject?>>? v1DisconnectUi = null)
        {
            const string uncertain = "Debug session cleanup is unconfirmed.";
            const string changed = "Debug session changed before runtime smoke cleanup.";
            string? stopFailure = null;
            bool stoppedOriginal = false;

            bool HasScope() => generation == _legacySessionGeneration && sessionId == _legacySessionId &&
                !_legacyStarting && !_legacySessionStopActive && !_legacyAttachClosing &&
                (sessionId is null || _legacyHasOwner && _legacyOwner == owner);

            async Task<string?> Stop(CancellationToken token)
            {
                await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    token.ThrowIfCancellationRequested();
                    return await StopUnderGate(v1Stopped).ConfigureAwait(false);
                }
                finally { _legacyGate.Release(); }
            }

            async Task<string?> StopUnderGate(Action<long>? publishIdle = null)
            {
                if (stopFailure is not null) return stopFailure;
                if (!HasScope()) return changed;
                if (_legacyBreakpointSessionId is not null) return "A breakpoint update is still settling.";
                if (sessionId is null)
                {
                    if (!LegacyIdleCleanupConfirmed()) return uncertain;
                    _legacyOutputEvidence.Clear();
                    ClearLegacyGroupsAfterConfirmedStop();
                    return null;
                }
                if (_legacyAttachSession is not null) return "CLR detach is unconfirmed; use the explicit attached-session stop.";
                if (RetireLegacyWpfScope(out var modifierWarning) is { } stoppingModifiers)
                    return stoppingModifiers.Message;
                if (_slots.TryGetValue(sessionId, out var slot)) _ = slot.RevokeStealthRestore();
                CallToolResult stopped;
                try
                {
                    stopped = await StopLegacyLaunchUnderGateAsync(sessionId, LegacyRequest(StopDebug, sessionId, null)).ConfigureAwait(false);
                }
                catch (Exception) when (sequential)
                {
                    return stopFailure = modifierWarning is null ? uncertain : $"{uncertain} {modifierWarning}";
                }
                generation = _legacySessionGeneration;
                if (stopped.IsError == true)
                {
                    var error = stopped.StructuredContent is { } failure && failure.TryGetProperty("error", out var code)
                        ? code.GetString() ?? uncertain : uncertain;
                    if (modifierWarning is not null) error += " " + modifierWarning;
                    if (sequential) stopFailure = error;
                    return error;
                }
                stoppedOriginal = true;
                sessionId = null;
                publishIdle?.Invoke(generation);
                if (sequential) stopFailure = modifierWarning;
                return modifierWarning;
            }

            async Task<LegacySmokeV1CleanupObservation> FinishV1(LegacySmokeV1Teardown teardown, LegacyFixtureRestoreExecution? fixtures)
            {
                if (_legacySmokeTestSynchronization is { } synchronization)
                    await synchronization.BeforeV1Cleanup().ConfigureAwait(false);
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    string? scopeError = !HasScope() ? changed : sessionId is null && !LegacyIdleCleanupConfirmed() ? uncertain : null;
                    if (scopeError is not null)
                        return new(stopFailure ?? (teardown.Stop ? scopeError : null), teardown.Reset ? scopeError : null, scopeError, null, null, null);

                    JsonObject[]? groupClears = null;
                    if (teardown.Groups is { } groups)
                    {
                        groupClears = new JsonObject[groups.Length];
                        for (int index = 0; index < groups.Length; index++)
                            groupClears[index] = HasScope()
                                ? await ClearLegacySmokeGroupUnderGateAsync(groups[index], requestId, CancellationToken.None, ownedTeardown: true).ConfigureAwait(false)
                                : new JsonObject { ["status"] = "FAIL", ["reason"] = changed, ["group"] = groups[index] };
                    }
                    var groupsBefore = _legacyGroups.Keys.Order(StringComparer.Ordinal).ToArray();
                    JsonObject? disconnected = null;
                    if (teardown.Stop && v1DisconnectUi is not null)
                    {
                        _legacyGate.Release();
                        try { disconnected = await v1DisconnectUi().ConfigureAwait(false); }
                        catch (Exception error) { disconnected = new JsonObject { ["status"] = "FAIL", ["reason"] = error.Message }; }
                        finally { await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false); }
                    }
                    var stopError = teardown.Stop ? await StopUnderGate().ConfigureAwait(false) : stopFailure;
                    LegacyFixtureRestoreOutcome[]? restored = null;
                    if (fixtures is not null && teardown.Restores is { } requests)
                    {
                        _legacyGate.Release();
                        try { restored = await fixtures.RestoreCleanupAsync(requests).ConfigureAwait(false); }
                        finally { await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false); }
                        if (!HasScope())
                            return new(stopError, null, changed, groupsBefore, null, null) { GroupClears = groupClears, Restores = restored, UiDisconnect = disconnected };
                    }
                    JsonObject? hygiene = null;
                    if (teardown.Hygiene)
                    {
                        if (stopError is null)
                        {
                            var result = await RunLegacyHygieneUnderGateAsync(null, null, clearPoints: true, clearLog: true,
                                clearFilters: false, requestId, CancellationToken.None).ConfigureAwait(false);
                            hygiene = JsonSerializer.SerializeToNode(result)!.AsObject();
                        }
                        else hygiene = new JsonObject { ["status"] = "FAIL", ["reason"] = stopError };
                    }
                    string? resetError = null;
                    if (teardown.Reset)
                    {
                        if (stopError is not null || _legacyBreakpointSessionId is not null || _legacyGroups.Count != 0)
                            resetError = "Runtime smoke reset could not safely clear the retained debugger state.";
                        else _legacyOutputEvidence.Clear();
                    }
                    return new(stopError, resetError, null, groupsBefore,
                        _legacyGroups.Keys.Order(StringComparer.Ordinal).ToArray(), _legacyOutputEvidence.CheckpointNames()) { Hygiene = hygiene, GroupClears = groupClears, Restores = restored, UiDisconnect = disconnected };
                }
                finally { _legacyGate.Release(); }
            }

            async Task<(int? Count, string? Error)> ObserveRegistry()
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    var (observations, owners, error) = ObserveRegistryUnderGate();
                    if (error is not null) return (null, error);
                    int alive = observations!.Count(static process => process.Alive == true);
                    return alive == 0 && owners != 0 ? (null, uncertain) : (alive, null);
                }
                finally { _legacyGate.Release(); }
            }
            async Task<JsonObject> Count(CancellationToken token)
            {
                await _legacyGate.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    token.ThrowIfCancellationRequested();
                    // A completed retirement proves zero for the original owner, even if a successor is admitted.
                    var (observations, owners, error) = stoppedOriginal ? (Array.Empty<LegacyObservedProcess>(), 0, (string?)null)
                        : ObserveRegistryUnderGate();
                    if (error is not null) return new JsonObject { ["status"] = "BLOCKED", ["reason"] = error };
                    var alive = observations!.Where(process => process.Alive == true).Select(process =>
                        new LegacyProcessEntry(process.Pid, process.Role, process.Program, sessionId, process.RegisteredAt, true)).ToArray();
                    bool retained = alive.Length == 0 && owners != 0;
                    var result = new JsonObject
                    {
                        ["status"] = retained ? "FAIL" : "PASS", ["count"] = alive.Length,
                        ["alive"] = JsonSerializer.SerializeToNode(alive), ["remaining_owners"] = owners,
                    };
                    if (retained) result["reason"] = "No live observations, but trusted process owners remain registered";
                    return result;
                }
                finally { _legacyGate.Release(); }
            }

            (LegacyObservedProcess[]? Observations, int Owners, string? Error) ObserveRegistryUnderGate()
            {
                if (!HasScope()) return (null, 0, changed);
                if (sessionId is null)
                    return LegacyIdleCleanupConfirmed() ? ([], 0, null) : (null, 0, uncertain);
                NetCoreDbgSession session;
                lock (_lifetimeGate)
                {
                    if (_shutdownRequested || HasUnconfirmedStartCleanup || _buildCleanupUnconfirmed || _buildActive || _starts != 0 ||
                        !_ownedSlots.TryGetValue(sessionId, out var owned)) return (null, 0, uncertain);
                    session = owned.Session;
                }
                var observations = session.CaptureLegacyProcessObservations(out var complete);
                if (!complete || observations.Any(static process => process.Alive is null)) return (null, 0, uncertain);
                lock (_lifetimeGate)
                    return (observations, _ownedSlots.ContainsKey(sessionId) ? 1 : 0, null);
            }

            async Task<string?> ClearOwnedTraceLog()
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    if (!HasScope()) return changed;
                    if (sessionId is null && !LegacyIdleCleanupConfirmed()) return uncertain;
                    ClearLegacyTraceLogUnderGate();
                    return null;
                }
                finally { _legacyGate.Release(); }
            }

            var scope = new LegacyRuntimeSmokeCleanupScope(() => Stop(CancellationToken.None), ObserveRegistry, ClearOwnedTraceLog)
            {
                FinishV1 = sequential ? FinishV1 : null,
            };
            return (scope, sequential ? Stop : null, sequential ? Count : null);
        }

        private async ValueTask<(int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)?> CaptureLegacySmokeProcessMetricAsync(
            long generation, string? sessionId, string? owner, int? pid, CancellationToken cancellationToken)
        {
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            try
            {
                if (sessionId is null || _legacySessionGeneration != generation || _legacySessionId != sessionId || !_legacyHasOwner
                    || _legacyOwner != owner || _legacyStarting || _legacyStopping || _legacyAttachClosing
                    || !_sessions.TryGetValue(sessionId, out var session) || !_slots.TryGetValue(sessionId, out var slot)
                    || slot.IsClosing) return null;
                return OperatingSystem.IsWindows()
                    ? session.CaptureWindowsSmokeProcessMetric(pid)
                    : session.CaptureLinuxSmokeProcessMetric(pid);
            }
            finally { _legacyGate.Release(); }
        }

        private Func<JsonObject, CancellationToken, Task<JsonObject>>? CreateLegacySmokeObserver(
            JsonNode? plan, long generation, string? sessionId, string? owner, LegacyRuntimeSmokeEffect? effect, string? diagnosticProject)
        {
            if (!LegacyRuntimeSmokeFileRunner.UsesOutput(plan) && !LegacyRuntimeSmokeFileRunner.UsesEvaluation(plan)
                && !LegacyRuntimeSmokeFileRunner.UsesAppDiagnostics(plan)) return null;
            return (probe, token) => (string?)probe["kind"] switch
            {
                "app_diagnostics" when effect?.Media is { } media && LegacySmokeMediaTransition.Label(probe) is not null =>
                    LegacySmokeAppDiagnostics.ObserveAsync(probe, diagnosticProject,
                        (expected, observationToken) => ObserveLegacyDiagnosticFreshnessAsync(expected, diagnosticProject, generation, sessionId, owner, observationToken),
                        token, effect.DiagnosticLaunch, effect.DiagnosticAcquisitionProgress,
                        media.AfterPhase ? media.DiagnosticBoundary(probe) : LegacySmokeAppDiagnostics.MediaBoundary.BeforeAction,
                        (raw, admitted) => media.ObserveDiagnostic(probe, raw, admitted && media.AfterPhase)),
                "app_diagnostics" => LegacySmokeAppDiagnostics.ObserveAsync(probe, diagnosticProject,
                    (expected, observationToken) => ObserveLegacyDiagnosticFreshnessAsync(expected, diagnosticProject, generation, sessionId, owner, observationToken),
                    token, effect?.DiagnosticLaunch, effect?.DiagnosticAcquisitionProgress,
                    fileObservation: effect?.DiagnosticFileObservation),
                "debug.evaluate" when effect?.Media is not null && LegacySmokeMediaTransition.Label(probe) is not null =>
                    ObserveLegacySmokeMediaEvaluationAsync(probe, generation, sessionId, owner, effect, token),
                "debug.evaluate" when effect is not null => ObserveLegacySmokeEvaluationAsync(probe["expression"]!.GetValue<string>(),
                    probe["name"]?.GetValue<string>(), generation, sessionId, owner, effect, token,
                    explicitThread: (int?)probe["thread_id"], explicitFrame: (string?)probe["frame_name"]),
                _ => ObserveLegacySmokeOutputAsync(probe, generation, sessionId, owner, token),
            };
        }

        private async Task<JsonObject> ObserveLegacyDiagnosticFreshnessAsync(LegacyDebugFreshness.Arguments expected,
            string? diagnosticProject, long generation, string? sessionId, string? owner, CancellationToken token)
        {
            static JsonObject Unavailable(string status, string kind, string reason) => new()
            {
                ["status"] = status,
                ["reason"] = status == "WARN" ? "debug freshness evidence incomplete" : "debug freshness mismatch",
                ["warnings"] = status == "WARN" ? new JsonArray(new JsonObject { ["kind"] = kind, ["reason"] = reason }) : new JsonArray(),
                ["mismatches"] = status == "FAIL" ? new JsonArray(new JsonObject { ["kind"] = kind, ["reason"] = reason }) : new JsonArray(),
            };

            await _legacyGate.WaitAsync(token).ConfigureAwait(false);
            try
            {
                var project = sessionId is not null && _legacyAttachSession is null
                    ? _legacyResolvedLaunch?.ProjectRoot ?? diagnosticProject : diagnosticProject;
                var (data, failure) = await VerifyLegacyFreshnessUnderGateAsync(expected, project, generation, sessionId,
                    owner, FreshnessUse.Diagnostic, token).ConfigureAwait(false);
                if (failure?.Kind == "session_unavailable" || failure is null && sessionId is null && expected.HasSessionExpectations)
                    return Unavailable("WARN", "session_unavailable", "app diagnostics freshness expectations declared but no session is available");
                if (failure is not null)
                    return Unavailable("FAIL", failure.Kind, failure.Kind == "session_changed"
                        ? "The original diagnostic session is no longer available." : failure.Reason);
                return JsonSerializer.SerializeToNode(data)!.AsObject();
            }
            finally { _legacyGate.Release(); }
        }

        private async Task<JsonObject> ObserveLegacySmokeOutputAsync(JsonObject probe, long generation,
            string? sessionId, string? owner, CancellationToken cancellationToken)
        {
            var name = probe["name"]?.GetValue<string>();
            var kind = probe["kind"]!.GetValue<string>();
            var observed = new JsonObject
            {
                ["name"] = string.IsNullOrEmpty(name) ? kind : name,
                ["kind"] = kind,
                ["status"] = "FAIL",
            };
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            try
            {
                if (_legacySessionGeneration != generation || _legacySessionId != sessionId || _legacyStarting || _legacyStopping || _legacyAttachClosing ||
                    (sessionId is not null && _legacyHasOwner && _legacyOwner != owner))
                {
                    observed["reason"] = "debug session changed before output observation";
                    return observed;
                }
                DapOutputBuffer? buffer = null;
                lock (_lifetimeGate)
                {
                    if (sessionId is not null)
                    {
                        if (!_outputs.TryGetValue(sessionId, out var lifetime))
                        {
                            observed["reason"] = "output is unavailable";
                            return observed;
                        }
                        buffer = lifetime.Buffer;
                    }
                    else if (HasUnconfirmedStartCleanup || _buildCleanupUnconfirmed || _starts != 0 || _ownedSlots.Count != 0)
                    {
                        observed["reason"] = "debug session cleanup is unconfirmed";
                        return observed;
                    }
                }
                var checkpoint = probe["checkpoint"]?.GetValue<string>();
                if (string.IsNullOrEmpty(checkpoint)) checkpoint = "default";
                if (kind == "output.field")
                {
                    JsonObject fieldResult;
                    try
                    {
                        fieldResult = _legacyOutputEvidence.Field(checkpoint,
                            probe["source"]?.GetValue<string>() ?? string.Empty,
                            probe["reason"]?.GetValue<string>() ?? string.Empty,
                            probe["field"]?.GetValue<string>() ?? string.Empty, buffer, cancellationToken);
                    }
                    catch (InvalidOperationException exception)
                    {
                        observed["reason"] = exception.Message;
                        return observed;
                    }
                    foreach (var item in fieldResult) observed[item.Key] = item.Value?.DeepClone();
                    return observed;
                }
                var required = probe["required"] is JsonArray requiredItems ? requiredItems.Select(item => item!.GetValue<string>()).ToArray() : [];
                var forbidden = probe["forbidden"] is JsonArray forbiddenItems ? forbiddenItems.Select(item => item!.GetValue<string>()).ToArray() : [];
                var maxMatches = 20L;
                if (probe.TryGetPropertyValue("max_matches", out var maxValue) && !JsonIntegerInput.TryRead(maxValue, out maxMatches))
                    throw new InvalidOperationException("The validated output.since probe has no integral max_matches.");
                JsonObject result;
                try
                {
                    result = JsonSerializer.SerializeToNode(_legacyOutputEvidence.Assert(checkpoint, required, forbidden, probe["regex"]?.GetValue<bool>() ?? true, maxMatches, buffer, cancellationToken))!.AsObject();
                }
                catch (InvalidOperationException exception)
                {
                    observed["reason"] = exception.Message;
                    return observed;
                }
                var status = result["status"]?.GetValue<string>() ?? "FAIL";
                observed["status"] = status;
                observed["value"] = new JsonObject
                {
                    ["matched_line_count"] = (result["matches"] as JsonArray)?.Count ?? 0,
                    ["missing_required"] = result["missing_required"]?.DeepClone() ?? new JsonArray(),
                    ["forbidden_matches"] = result["forbidden_matches"]?.DeepClone() ?? new JsonArray(),
                };
                if (status != "PASS") observed["reason"] = result["reason"]?.DeepClone() ?? JsonValue.Create("output assertion failed");
                if (result["evidence_refs"] is JsonArray { Count: > 0 } refs && refs[0]?["ref"] is JsonValue evidence && evidence.TryGetValue<string>(out var reference))
                    observed["evidence_ref"] = reference;
                return observed;
            }
            finally { _legacyGate.Release(); }
        }


        private async Task<JsonObject> ObserveLegacySmokeEvaluationAsync(string expression, string? name, long generation,
            string? sessionId, string? owner, LegacyRuntimeSmokeEffect effect, CancellationToken cancellationToken,
            LegacySmokeV1EvaluateStep? legacyStep = null, LegacySmokeMediaEvaluation? media = null, int? explicitThread = null, string? explicitFrame = null)
        {
            var requestedThread = media?.ThreadId ?? legacyStep?.ThreadId ?? explicitThread;
            var requestedFrame = media?.FrameName ?? legacyStep?.FrameName ?? explicitFrame;
            bool requiresOwner = legacyStep is not null || media is not null || explicitThread is not null;
            var observed = new JsonObject { ["status"] = "BLOCKED", ["value"] = null };
            if (legacyStep is null)
            {
                observed["name"] = !string.IsNullOrEmpty(name) ? name : expression.Length > 0 ? expression : "debug.evaluate";
                observed["kind"] = "debug.evaluate";
            }
            await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
            var gateHeld = true;
            var compositeHeld = false;
            try
            {
                if (_legacySessionGeneration != generation || _legacySessionId != sessionId || sessionId is null ||
                    _legacyStarting || _legacyStopping || _legacyAttachClosing || (_legacyHasOwner && _legacyOwner != owner) ||
                    (requiresOwner && (!_legacyHasOwner || _legacySessionStopActive)))
                {
                    observed["reason"] = "No current owned debug session.";
                    return observed;
                }
                if (LegacySnapshot(sessionId).State == "running")
                {
                    if (media is { HasIdentity: true } && media.CompositeExpression != expression)
                    {
                        observed["reason"] = "Running media identity requires the probe expression to be the declared composite.";
                        return observed;
                    }
                    if (_legacyTracePauseVeto || !_sessions.TryGetValue(sessionId, out var runningSession) ||
                        !_slots.TryGetValue(sessionId, out var slot) || slot.TryAcquire() is not { } lease)
                    {
                        observed["reason"] = "No running debug session is available for evaluation.";
                        return observed;
                    }

                    var pauseRevision = BeginLegacyQuickEvaluation();
                    compositeHeld = true;
                    _legacyGate.Release();
                    gateHeld = false;
                    var close = false;
                    DapQuickEvaluationResult evaluated;
                    try
                    {
                        using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                        evaluated = await runningSession.QuickEvaluateForSmokeAsync(expression, requestedThread, requestedFrame,
                            operation.Token, effect.MarkEvaluationDispatched).ConfigureAwait(false);
                        close = evaluated.Drain;
                    }
                    catch (Exception exception)
                    {
                        close = runningSession.RequiresInspectionDrain() || exception is DapPauseCanceledException { RequiresDrain: true }
                            or DapContinueCanceledException { RequiresDrain: true } || exception is not OperationCanceledException;
                        if (exception is OperationCanceledException && cancellationToken.IsCancellationRequested) throw;
                        evaluated = new(null, "Quick evaluation failed or its outcome is unknown; do not retry automatically.", close, true);
                    }
                    finally
                    {
                        lease.Dispose();
                        if (close) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
                    }

                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (evaluated.Uncertain || _legacySessionGeneration != generation || _legacySessionId != sessionId ||
                        _legacyStarting || _legacyStopping || _legacyAttachClosing || (_legacyHasOwner && _legacyOwner != owner) ||
                        (requiresOwner && (!_legacyHasOwner || _legacySessionStopActive)) ||
                        !_sessions.TryGetValue(sessionId, out var currentRunning) || !ReferenceEquals(currentRunning, runningSession))
                    {
                        observed["status"] = "IMPASSE";
                        observed["reason"] = legacyStep?.ThreadId is not null && !effect.EvaluationUnresolved
                            ? evaluated.Error ?? "Debug session changed during thread selection. Do not retry automatically."
                            : "Evaluation outcome is unknown; it may have executed. Do not retry automatically.";
                        observed["outcome_unknown"] = true;
                        return observed;
                    }
                    if (pauseRevision == _legacyTracePauseRevision && evaluated.PauseSettled)
                        _legacyTracePauseVeto = false;
                    if (evaluated.Error is { } error)
                    {
                        if (legacyStep?.ThreadId is not null && effect.EvaluationUnresolved)
                        {
                            observed["status"] = "IMPASSE";
                            observed["reason"] = "Evaluation failed and may have executed. Do not retry automatically.";
                            observed["outcome_unknown"] = true;
                        }
                        else
                        {
                            if (media is not null && error == NetCoreDbgSession.QuickEvaluationFailedAfterResume)
                                effect.MarkEvaluationResolved();
                            observed["reason"] = error;
                        }
                        return observed;
                    }
                    var quickValue = evaluated.Value!;
                    if (media is not null)
                    {
                        effect.MarkEvaluationResolved();
                        media.Record(expression, quickValue.Result!, evaluated.ThreadId, evaluated.FrameId);
                        media.Assess(observed, quickValue.Result!, effect.Media?.AfterPhase == true);
                        return observed;
                    }
                    return Success(quickValue.Result!, quickValue.Type, quickValue.VariablesReference,
                        legacyStep?.ThreadId is null ? null : evaluated.ThreadId, evaluated.FrameId);
                }
                if (!_sessions.TryGetValue(sessionId, out var session))
                {
                    observed["reason"] = "No current owned debug session.";
                    return observed;
                }
                var revision = _legacyInspectionRevision;
                int? observedThread = null;
                string context;
                int frame;
                if (media is not null || explicitThread is not null || (requestedThread is not null && requestedFrame is not null))
                {
                    if (session.CaptureStoppedContext() is not { } stopped ||
                        !_slots.TryGetValue(sessionId, out var slot) || slot.TryAcquire() is not { } lease)
                    {
                        observed["reason"] = "No current stopped stack is available for evaluation.";
                        return observed;
                    }
                    context = stopped.Context;
                    int thread = requestedThread ?? stopped.State.CurrentThreadId!.Value;
                    _legacyCompositeEvaluations++;
                    compositeHeld = true;
                    _legacyGate.Release();
                    gateHeld = false;
                    DapCallStackResult stack;
                    var close = false;
                    try
                    {
                        using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                        if (requestedThread is not null)
                        {
                            var threads = await session.GetThreadsAsync(operation.Token).ConfigureAwait(false);
                            if (threads.IsRefused || !threads.Threads.Any(candidate => candidate.Id == thread))
                            {
                                observed["reason"] = $"Thread {thread} was not observed by the adapter.";
                                return observed;
                            }
                        }
                        if (session.CaptureInspectionState(context) is null)
                        {
                            observed["reason"] = "The stopped context changed before frame selection.";
                            return observed;
                        }
                        stack = await session.GetLegacyCallStackAsync(thread,
                            requestedFrame is null ? 1 : DapCallStackResult.NamedEvaluationFrameLimit, operation.Token).ConfigureAwait(false);
                    }
                    catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
                    {
                        throw;
                    }
                    catch (Exception)
                    {
                        close = true;
                        observed["reason"] = "The adapter did not return a usable stopped stack.";
                        return observed;
                    }
                    finally
                    {
                        lease.Dispose();
                        if (close) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
                    }
                    await _legacyGate.WaitAsync(cancellationToken).ConfigureAwait(false);
                    gateHeld = true;
                    if (!CurrentStoppedSession(context) || stack.IsRefused || stack.InspectionContextId != context)
                    {
                        observed["reason"] = "The requested thread has no current stopped stack or the context changed before frame selection.";
                        return observed;
                    }
                    var (selectedFrame, selectionError) = requestedFrame is { } frameName
                        ? stack.ResolveNamedEvaluationFrame(frameName, thread)
                        : stack.Frames.Count > 0 ? ((int?)stack.Frames[0].Id, null) : (null, "No current stopped frame.");
                    if (selectedFrame is not { } selected)
                    {
                        observed["reason"] = selectionError;
                        return observed;
                    }
                    frame = selected;
                    observedThread = thread;
                }
                else
                {
                    if (_legacyInspectionSessionId != sessionId || _legacyInspectionContextId is null || _legacyCurrentFrameId is null ||
                        !StringComparer.Ordinal.Equals(_legacyInspectionMuxId, owner))
                    {
                        observed["reason"] = "Call get_call_stack for the current stopped context first.";
                        return observed;
                    }
                    context = _legacyInspectionContextId;
                    frame = _legacyCurrentFrameId.Value;
                    if (legacyStep?.ThreadId is { } requested && requested != _legacyInspectionThreadId)
                    {
                        observed["reason"] = "The requested thread does not match the current stopped stack.";
                        return observed;
                    }
                    if (session.CaptureInspectionState(context) is null)
                    {
                        observed["reason"] = "No current stopped frame.";
                        return observed;
                    }
                }
                if (!compositeHeld)
                {
                    _legacyCompositeEvaluations++;
                    compositeHeld = true;
                }
                var remainingExpressions = media?.RemainingExpressions();
                string? primaryResult = null;
                for (int index = 0; index <= (remainingExpressions?.Length ?? 0); index++)
                {
                    string readExpression = index == 0 ? expression : remainingExpressions![index - 1];
                    var request = LegacyRequest(EvaluateExpression, sessionId, new Dictionary<string, JsonElement>
                    {
                        ["inspectionContextId"] = JsonSerializer.SerializeToElement(context),
                        ["frameId"] = JsonSerializer.SerializeToElement(frame),
                        ["expression"] = JsonSerializer.SerializeToElement(readExpression),
                    });
                    _legacyGate.Release();
                    gateHeld = false;
                    var result = await EvaluateExpressionCoreAsync(request, cancellationToken, effect).ConfigureAwait(false);
                    await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                    gateHeld = true;
                    if (!CurrentStoppedSession(context) || (observedThread is null &&
                        (_legacyInspectionSessionId != sessionId || _legacyInspectionContextId != context || _legacyCurrentFrameId != frame ||
                         !StringComparer.Ordinal.Equals(_legacyInspectionMuxId, owner))))
                    {
                        if (observedThread is not null && !effect.EvaluationUnresolved)
                        {
                            observed["reason"] = "The stopped context changed before evaluation dispatch.";
                            return observed;
                        }
                        observed["status"] = "IMPASSE";
                        observed["reason"] = "Evaluation outcome is unknown; it may have executed. Do not retry automatically.";
                        observed["outcome_unknown"] = true;
                        return observed;
                    }
                    if (result.StructuredContent is not { } content || content.ValueKind != JsonValueKind.Object)
                    {
                        observed["status"] = "IMPASSE";
                        observed["reason"] = "Evaluation outcome is unknown; it may have executed. Do not retry automatically.";
                        observed["outcome_unknown"] = true;
                        return observed;
                    }
                    if (result.IsError == true)
                    {
                        var code = content.TryGetProperty("error", out var error) && error.ValueKind == JsonValueKind.String ? error.GetString() : null;
                        if (code == "DAP_EVALUATE_REFUSED") observed["reason"] = "Evaluation was refused before dispatch.";
                        else if (code == "DAP_EVALUATE_FAILED")
                        {
                            if (requiresOwner) effect.MarkEvaluationResolved();
                            observed["status"] = "IMPASSE";
                            observed["reason"] = "Evaluation failed and may have executed. Do not retry automatically.";
                            observed["outcome_unknown"] = true;
                        }
                        else
                        {
                            observed["status"] = "IMPASSE";
                            observed["reason"] = "Evaluation outcome is unknown; it may have executed. Do not retry automatically.";
                            observed["outcome_unknown"] = true;
                        }
                        return observed;
                    }
                    if (!content.TryGetProperty("kind", out var kind) || kind.GetString() != "evaluate_success" ||
                        !content.TryGetProperty("result", out var value) || value.ValueKind != JsonValueKind.String)
                    {
                        observed["status"] = "IMPASSE";
                        observed["reason"] = "Evaluation outcome is unknown; it may have executed. Do not retry automatically.";
                        observed["outcome_unknown"] = true;
                        return observed;
                    }
                    string rawValue = value.GetString()!;
                    if (media is null)
                        return Success(rawValue, content.GetProperty("type").GetString(),
                            content.GetProperty("variablesReference").GetInt32(), observedThread, frame);

                    effect.MarkEvaluationResolved();
                    media.Record(readExpression, rawValue, observedThread, frame);
                    if (index == 0) primaryResult = rawValue;
                }
                media!.Assess(observed, primaryResult!, effect.Media?.AfterPhase == true);
                return observed;

                bool CurrentStoppedSession(string inspectionContext) =>
                    _legacySessionGeneration == generation && _legacySessionId == sessionId && !_legacyStarting && !_legacyStopping &&
                    !_legacyAttachClosing && (!_legacyHasOwner || _legacyOwner == owner) && _legacyInspectionRevision == revision &&
                    (!requiresOwner || _legacyHasOwner && !_legacySessionStopActive) &&
                    _sessions.TryGetValue(sessionId, out var current) && ReferenceEquals(current, session) &&
                    session.CaptureInspectionState(inspectionContext) is not null;
            }
            finally
            {
                if (!gateHeld) await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                if (compositeHeld)
                {
                    _legacyCompositeEvaluations--;
                    if (_legacySessionId == sessionId && _legacyOwner is not null && _legacyOwner == owner)
                        _legacyOwnerActivity = Stopwatch.GetTimestamp();
                }
                _legacyGate.Release();
            }

            JsonObject Success(string result, string? type, int variablesReference, int? threadId, int? frameId)
            {
                observed["status"] = "PASS";
                observed["value"] = result;
                if (legacyStep is not null)
                {
                    effect.MarkEvaluationResolved();
                    observed["type"] = type;
                    var value = new JsonObject { ["result"] = result, ["type"] = type, ["variablesReference"] = variablesReference };
                    if (threadId is > 0)
                    {
                        value["thread_id"] = threadId.Value;
                        observed["thread_id"] = threadId.Value;
                        if (frameId is { } selectedFrame) value["frame_id"] = selectedFrame;
                        if (frameId is > 0) observed["frame_id"] = frameId.Value;
                    }
                    observed["result"] = value;
                }
                return observed;
            }
        }

        private long BeginLegacyQuickEvaluation()
        {
            _legacyInspectionSessionId = null;
            _legacyInspectionContextId = null;
            _legacyInspectionMuxId = null;
            _legacyCurrentFrameId = null;
            _legacyInspectionRevision++;
            _legacyTracePauseVeto = true;
            _legacyTraceRevision++;
            _legacyCompositeEvaluations++;
            return ++_legacyTracePauseRevision;
        }

        private static bool TryReadLegacyEncArguments(Dictionary<string, JsonElement> arguments,
            out string? file, out List<LegacyEncEdit>? edits)
        {
            file = null;
            edits = null;
            if (!arguments.TryGetValue("file", out var source) || source.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(file = source.GetString())
                || !arguments.TryGetValue("edits", out var values) || values.ValueKind != JsonValueKind.Array)
                return false;
            var parsed = new List<LegacyEncEdit>();
            foreach (var value in values.EnumerateArray())
            {
                if (value.ValueKind != JsonValueKind.Object
                    || !value.TryGetProperty("start_line", out var start) || start.ValueKind != JsonValueKind.Number || !start.TryGetInt32(out var first)
                    || !value.TryGetProperty("end_line", out var end) || end.ValueKind != JsonValueKind.Number || !end.TryGetInt32(out var last)
                    || !value.TryGetProperty("new_text", out var text) || text.ValueKind != JsonValueKind.String)
                    return false;
                parsed.Add(new LegacyEncEdit(first, last, text.GetString()!));
            }
            edits = parsed;
            return true;
        }

        private async Task<LegacyEncResult> LegacyApplyCodeChangeAsync(string sessionId, string root,
            string file, IReadOnlyList<LegacyEncEdit> edits, CancellationToken cancellationToken)
        {
            if (!_sessions.TryGetValue(sessionId, out var session) || !_slots.TryGetValue(sessionId, out var slot))
                return new(false, "No active debug session.");
            var lease = slot.TryAcquire();
            if (lease is null) return new(false, "No active debug session.");
            var close = false;
            try
            {
                if (!_isUsable(session)) { close = true; return new(false, "No active debug session."); }
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.ApplyLegacyCodeChangeAsync(root, file, edits, operation.Token).ConfigureAwait(false);
                close = result.RequiresDrain;
                return result;
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                close = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                close = true;
                return new(false, "Code change outcome is unknown; do not retry automatically.", OutcomeUnknown: true, RequiresDrain: true);
            }
            finally
            {
                lease.Dispose();
                if (close)
                {
                    var cleanup = slot.CloseAndDrainAsync();
                    if (slot.IsAttached)
                    {
                        _ = cleanup.ContinueWith(static task => { _ = task.Exception; }, CancellationToken.None,
                            TaskContinuationOptions.OnlyOnFaulted | TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
                        await Task.WhenAny(cleanup, Task.Delay(StopTimeout)).ConfigureAwait(false);
                        if (cleanup.IsFaulted) _ = cleanup.Exception;
                    }
                    else { try { await cleanup.ConfigureAwait(false); } catch (Exception) { } }
                }
            }
        }

        private static bool HasInvalidLegacyArguments(string name, Dictionary<string, JsonElement> arguments)
        {
            if (IsLegacyWpfTool(name)) return !ValidLegacyWpfArguments(name, arguments);
            if (LegacyRuntimeSmokeFacade.IsTool(name)) return !LegacyRuntimeSmokeFacade.ValidArguments(name, arguments);
            if (ToolCatalog.ProjectsLegacyArguments(name)) return false;
            foreach (var key in arguments.Keys)
            {
                var invalid = name switch
                {
                    StartDebug => key is not ("program" or "cwd" or "args" or "env" or "launch_profile" or "stop_at_entry" or "pre_build" or "build_project" or "build_configuration" or "stealth_mode"),
                    InspectLaunchCompatibility => key != "program",
                    RunRuntimeSmoke => key != "plan",
                    AttachDebug => key != "process_id",
                    CleanupProcesses => key != "force",
                    RestartDebug => key != "rebuild",
                    AddBreakpoint => key is not ("file" or "line" or "condition" or "hit_condition"),
                    RemoveBreakpoint => key is not ("file" or "line"),
                    AddFunctionBreakpoint => key is not ("function_name" or "condition" or "hit_condition"),
                    RemoveFunctionBreakpoint => key != "function_name",
                    AddTracepoint => key is not ("file" or "line" or "expression"),
                    RemoveTracepoint => key != "tracepoint_id",
                    GroupCreate => key is not ("name" or "breakpoints" or "tracepoints"),
                    GroupInspect or GroupClear => key != "name",
                    GetTraceLog => key is not ("since" or "tracepoint_id"),
                    ClearTraceLog => true,
                    MarkTraceCursor => key != "tracepoint_id",
                    GetTraceDelta => key is not ("cursor" or "limit" or "tracepoint_id"),
                    ListBreakpoints or ClearBreakpoints => key != "file",
                    HygienePreflight => key is not ("file" or "clear_breakpoints" or "clear_trace_log" or "clear_exception_filters"),
                    GetStepInTargets => key != "frame_id",
                    QuickEvaluate => key is not ("expression" or "frame_id"),
                    ReadMemory => key is not ("memory_reference" or "offset" or "count"),
                    WriteMemory => key is not ("memory_reference" or "data" or "offset" or "allow_partial"),
                    Disassemble => key is not ("memory_reference" or "offset" or "instruction_offset" or "instruction_count" or "resolve_symbols"),
                    GetLocations => key != "location_reference",
                    SetVariable => key is not ("variables_reference" or "name" or "value"),
                    ApplyCodeChange => key is not ("file" or "edits"),
                    ConfigureExceptions => key != "filters",
                    GetExceptionInfo => key != "thread_id",
                    GetStopContext => key is not ("include_variables" or "include_output_tail"),
                    GetExceptionContext => key is not ("max_frames" or "include_variables_for_frames" or "max_inner_exceptions"),
                    "create_snapshot" => key != "name",
                    "diff_snapshots" => key is not ("name1" or "name2"),
                    "analyze_collection" => key is not ("variables_reference" or "sample_size"),
                    "summarize_object" => key is not ("variables_reference" or "max_depth" or "max_properties"),
                    StepOver or StepOut or PauseExecution or ContinueExecution => key != "thread_id",
                    StepInto => key is not ("thread_id" or "target_id"),
                    GetOutput => key is not ("clear" or "category"),
                    DebuggeeActivity => key != "window_ms",
                    SearchOutput => key is not ("pattern" or "context_lines" or "category"),
                    "output_checkpoint" => key != "name",
                    "output_assert_since" => key is not ("checkpoint" or "required" or "forbidden" or "regex" or "max_matches"),
                    VerifyDebugFreshness => key is not ("expected_process_id" or "expected_process_name" or "expected_workspace" or "expected_sources" or "expected_modules" or "expected_artifacts" or "require_active_process"),
                    _ => true,
                };
                if (invalid) return true;
            }
            return false;
        }

        private sealed record UtilityResult(object? Data = null, UtilitySnapshot? Snapshot = null, string? Error = null);

        private static bool TryUtilityLimits(out int snapshots, out int variables)
        {
            static bool Read(string key, int fallback, int maximum, out int value)
            {
                var text = Environment.GetEnvironmentVariable(key);
                value = fallback;
                return text is null || (int.TryParse(text, System.Globalization.NumberStyles.Integer,
                    System.Globalization.CultureInfo.InvariantCulture, out value) && value > 0 && value <= maximum);
            }
            var valid = Read("NETCOREDBG_MAX_SNAPSHOTS", 20, 1024, out snapshots);
            return Read("NETCOREDBG_MAX_VARS_PER_SNAPSHOT", 200, 256, out variables) && valid;
        }

        private static CallToolResult LegacyBoundedUtilityResponse(object data, string state)
        {
            var result = LegacyResponse(data, state);
            return result.StructuredContent is { } body && Encoding.UTF8.GetByteCount(body.GetRawText()) <= MaximumSerializedInspectionBytes
                ? result : LegacyError("Inspection result exceeds 256 KiB.", state);
        }

        // search_output echoes the caller's bounded pattern, so its declared total bound exceeds the
        // 256 KiB generated-evidence bound that LegacyBoundedUtilityResponse enforces.
        private CallToolResult LegacySearchResponse(object data)
        {
            var state = LegacySnapshot().State;
            var result = LegacyResponse(data, state);
            return result.StructuredContent is { } body && Encoding.UTF8.GetByteCount(body.GetRawText()) <= DapOutputSearch.LegacyMaximumResponseBytes
                ? result : LegacyError("OUTPUT_SEARCH_TOO_LARGE", state);
        }

        private async Task<(object? Data, string? Error, string? Context, NetCoreDbgSession? Session)> LegacyWriteMemoryAsync(
            string sessionId, Dictionary<string, JsonElement> arguments, CancellationToken cancellationToken)
        {
            if (!arguments.TryGetValue("memory_reference", out var reference) || reference.ValueKind != JsonValueKind.String
                || string.IsNullOrEmpty(reference.GetString()) || Encoding.UTF8.GetByteCount(reference.GetString()!) > MaximumSerializedInspectionBytes)
                return (null, "memory_reference is required and must fit the inspection limit.", null, null);
            if (!arguments.TryGetValue("data", out var encoded) || encoded.ValueKind != JsonValueKind.String
                || encoded.GetString() is not { } data || data.Length > MaximumSerializedInspectionBytes || !IsStrictWriteBase64(data))
                return (null, "data must be valid base64 and fit the inspection limit.", null, null);
            var offset = 0;
            if (arguments.TryGetValue("offset", out var suppliedOffset)
                && (suppliedOffset.ValueKind != JsonValueKind.Number || !suppliedOffset.TryGetInt32(out offset)))
                return (null, "Invalid offset.", null, null);
            var allowPartial = false;
            if (arguments.TryGetValue("allow_partial", out var partial))
            {
                if (partial.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return (null, "Invalid allow_partial.", null, null);
                allowPartial = partial.GetBoolean();
            }
            if (!_sessions.TryGetValue(sessionId, out var session) || !_slots.TryGetValue(sessionId, out var slot))
                return (null, "No active debug session.", null, null);
            var lease = slot.TryAcquire();
            if (lease is null) return (null, "No active debug session.", null, null);
            var close = false;
            try
            {
                if (!_isUsable(session)) { close = true; return (null, "No active debug session.", null, session); }
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.WriteMemoryAsync(new { memoryReference = reference.GetString(), data, offset, allowPartial }, operation.Token).ConfigureAwait(false);
                if (result.Status == "unsupported") return (null, "Adapter does not support writeMemory. This feature requires supportsWriteMemoryRequest: true.", null, session);
                if (result.Status == "unavailable") return (null, "No confirmed running or stopped debug session.", null, session);
                if (result.Status == "unknown") { close = session.RequiresInspectionDrain(); return (null, "Memory write outcome is unknown; it may have executed. Do not retry automatically.", null, session); }
                if (result.Status == "refused") return (null, "Adapter reported writeMemory failure; memory may have changed. Do not retry automatically.", result.Context, session);
                var body = result.Body;
                if (body.ValueKind is not (JsonValueKind.Object or JsonValueKind.Undefined or JsonValueKind.Null))
                    throw new InvalidDataException("Invalid writeMemory response.");
                long bytesWritten = 0, resultOffset = offset;
                if (body.ValueKind == JsonValueKind.Object)
                {
                    if (body.TryGetProperty("bytesWritten", out var bytes) && (bytes.ValueKind != JsonValueKind.Number || !bytes.TryGetInt64(out bytesWritten) || bytesWritten < 0 || bytesWritten > NetCoreDbgSession.MaximumSafeDapInteger))
                        throw new InvalidDataException("Invalid writeMemory bytesWritten.");
                    if (body.TryGetProperty("offset", out var returnedOffset) && (returnedOffset.ValueKind != JsonValueKind.Number || !returnedOffset.TryGetInt64(out resultOffset) || resultOffset < -NetCoreDbgSession.MaximumSafeDapInteger || resultOffset > NetCoreDbgSession.MaximumSafeDapInteger))
                        throw new InvalidDataException("Invalid writeMemory offset.");
                }
                return (new { bytes_written = bytesWritten, offset = resultOffset }, null, result.Context, session);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                close = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                close = true;
                return (null, "Memory write outcome is unknown; it may have executed. Do not retry automatically.", null, session);
            }
            finally
            {
                lease.Dispose();
                if (close) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private static bool IsStrictWriteBase64(string text)
        {
            var symbols = 0;
            var padding = 0;
            foreach (var character in text)
            {
                if (character == '=') { padding++; continue; }
                if (padding != 0 || !(character is >= 'A' and <= 'Z' or >= 'a' and <= 'z' or >= '0' and <= '9' or '+' or '/')) return false;
                symbols++;
            }
            if (symbols == 0) return padding == 0;
            return (symbols % 4) switch { 0 => padding == 0, 2 => padding == 2, 3 => padding == 1, _ => false };
        }

        private async Task<(object? Data, string? Error, string? Context, NetCoreDbgSession? Session)> LegacyMemoryInspectionAsync(
            string name, string sessionId, Dictionary<string, JsonElement> arguments, CancellationToken cancellationToken)
        {
            static bool Number(Dictionary<string, JsonElement> values, string key, int fallback, out int value)
            {
                value = fallback;
                return !values.TryGetValue(key, out var element) || (element.ValueKind == JsonValueKind.Number && element.TryGetInt32(out value));
            }
            var memoryReference = "";
            if (name != GetLocations && (!arguments.TryGetValue("memory_reference", out var reference) ||
                reference.ValueKind != JsonValueKind.String || string.IsNullOrEmpty(memoryReference = reference.GetString()!) ||
                Encoding.UTF8.GetByteCount(memoryReference) > MaximumSerializedInspectionBytes))
                return (null, "memory_reference is required and must fit the inspection limit.", null, null);
            if (!Number(arguments, "offset", 0, out var offset) || !Number(arguments, "count", 0, out var count) ||
                !Number(arguments, "instruction_offset", 0, out var instructionOffset) ||
                !Number(arguments, "instruction_count", 64, out var instructionCount) ||
                !Number(arguments, "location_reference", 0, out var locationReference) ||
                (name == ReadMemory && count < 0) || (name == Disassemble && instructionCount <= 0) ||
                (name == GetLocations && locationReference <= 0))
                return (null, "Invalid memory inspection argument.", null, null);
            var resolveSymbols = true;
            if (arguments.TryGetValue("resolve_symbols", out var resolve))
            {
                if (resolve.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return (null, "Invalid resolve_symbols.", null, null);
                resolveSymbols = resolve.GetBoolean();
            }
            if (!_sessions.TryGetValue(sessionId, out var session) || !_slots.TryGetValue(sessionId, out var slot))
                return (null, "No active debug session.", null, null);
            var lease = slot.TryAcquire();
            if (lease is null) return (null, "No active debug session.", null, null);
            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session)) { closeAfterLease = true; return (null, "No active debug session.", null, null); }
                var command = name == ReadMemory ? "readMemory" : name == Disassemble ? "disassemble" : "locations";
                var inspectionCommand = name == ReadMemory ? MemoryInspectionCommand.ReadMemory
                    : name == Disassemble ? MemoryInspectionCommand.Disassemble : MemoryInspectionCommand.Locations;
                object dapArguments = name switch
                {
                    ReadMemory => new { memoryReference, offset, count },
                    Disassemble => new { memoryReference, offset, instructionOffset, instructionCount, resolveSymbols },
                    _ => new { locationReference },
                };
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.ReadMemoryInspectionAsync(inspectionCommand, dapArguments, name == ReadMemory && count == 0, operation.Token).ConfigureAwait(false);
                if (result.Status == "unsupported")
                {
                    var capability = name == ReadMemory ? "supportsReadMemoryRequest" : name == Disassemble ? "supportsDisassembleRequest" : "supportsLocationsRequest";
                    return (null, $"Adapter does not support {command}. This feature requires {capability}: true.", null, session);
                }
                if (result.Status == "stale") return (null, "Inspection context changed before the operation completed.", null, session);
                if (result.Status == "refused") return (null, $"Adapter refused {command}.", null, session);
                if (result.Status == "empty") return (new { address = "", unreadable_bytes = 0, data = "" }, null, result.Context, session);
                var body = result.Body;
                object data;
                if (name == ReadMemory)
                {
                    var address = body.TryGetProperty("address", out var a) ? a.GetString() : "";
                    var unreadable = body.TryGetProperty("unreadableBytes", out var u) ? u.GetInt64() : 0;
                    var bytes = body.TryGetProperty("data", out var d) ? d.GetString() : "";
                    if (address is null || bytes is null || unreadable < 0 || unreadable > NetCoreDbgSession.MaximumSafeDapInteger || !IsValidMemoryBase64(bytes)) throw new InvalidDataException("Invalid readMemory response.");
                    data = new { address, unreadable_bytes = unreadable, data = bytes };
                }
                else if (name == Disassemble)
                {
                    var instructions = body.TryGetProperty("instructions", out var i) ? i : JsonSerializer.SerializeToElement(Array.Empty<object>());
                    if (instructions.ValueKind != JsonValueKind.Array || instructions.GetArrayLength() > instructionCount) throw new InvalidDataException("Invalid disassemble response.");
                    foreach (var instruction in instructions.EnumerateArray()) ValidateDisassembledInstruction(instruction);
                    data = new { instructions };
                }
                else
                {
                    JsonElement? Field(string key) => body.TryGetProperty(key, out var value) ? value : null;
                    var source = Field("source") ?? JsonSerializer.SerializeToElement(new { });
                    if (Field("source") is not null) ValidateMemorySource(source, requireLocation: true);
                    ValidateMemoryCoordinates(body);
                    data = new { source, line = Field("line"), column = Field("column"), end_line = Field("endLine"), end_column = Field("endColumn"), endLine = Field("endLine"), endColumn = Field("endColumn") };
                }
                return (data, null, result.Context, session);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return (null, "Memory inspection failed or returned an invalid or oversized response.", null, session);
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private static readonly string[] MemoryPositionFields = ["line", "column", "endLine", "endColumn"];
        private static readonly string[] MemoryInstructionStringFields = ["instructionBytes", "symbol", "presentationHint"];
        private static readonly string[] MemorySourceStringFields = ["name", "path", "origin", "presentationHint"];

        private static bool IsValidMemoryBase64(string text)
        {
            var symbols = 0;
            var padding = 0;
            foreach (var character in text)
            {
                if (character is ' ' or '\t' or '\r' or '\n') continue;
                symbols++;
                if (character == '=') { if (++padding > 2) return false; continue; }
                if (padding != 0 || !(character is >= 'A' and <= 'Z' or >= 'a' and <= 'z' or >= '0' and <= '9' or '+' or '/'))
                    return false;
            }
            return symbols % 4 == 0 && (padding == 0 || symbols >= 4);
        }

        private static void ValidateMemoryCoordinates(JsonElement value)
        {
            foreach (var field in MemoryPositionFields)
            {
                if (value.TryGetProperty(field, out var position) &&
                    (position.ValueKind != JsonValueKind.Number || !position.TryGetInt64(out var number) || number < 1 || number > NetCoreDbgSession.MaximumSafeDapInteger))
                    throw new InvalidDataException("Invalid DAP source position.");
            }
        }

        private static void ValidateDisassembledInstruction(JsonElement instruction)
        {
            if (instruction.ValueKind != JsonValueKind.Object ||
                !instruction.TryGetProperty("address", out var address) || address.ValueKind != JsonValueKind.String ||
                !instruction.TryGetProperty("instruction", out var text) || text.ValueKind != JsonValueKind.String)
                throw new InvalidDataException("Invalid DAP instruction.");
            foreach (var field in MemoryInstructionStringFields)
                if (instruction.TryGetProperty(field, out var value) && value.ValueKind != JsonValueKind.String)
                    throw new InvalidDataException("Invalid DAP instruction field.");
            if (instruction.TryGetProperty("presentationHint", out var hint) && hint.GetString() is not ("normal" or "invalid"))
                throw new InvalidDataException("Invalid DAP instruction hint.");
            if (instruction.TryGetProperty("location", out var location)) ValidateMemorySource(location, requireLocation: false);
            ValidateMemoryCoordinates(instruction);
        }

        private static void ValidateMemorySource(JsonElement source, bool requireLocation)
        {
            if (source.ValueKind != JsonValueKind.Object) throw new InvalidDataException("Invalid DAP source.");
            foreach (var field in MemorySourceStringFields)
                if (source.TryGetProperty(field, out var value) && value.ValueKind != JsonValueKind.String)
                    throw new InvalidDataException("Invalid DAP source field.");
            if (source.TryGetProperty("presentationHint", out var hint) && hint.GetString() is not ("normal" or "emphasize" or "deemphasize"))
                throw new InvalidDataException("Invalid DAP source hint.");
            var hasReference = false;
            if (source.TryGetProperty("sourceReference", out var reference))
            {
                if (reference.ValueKind != JsonValueKind.Number || !reference.TryGetInt32(out var number) || number < 0)
                    throw new InvalidDataException("Invalid DAP source reference.");
                hasReference = number > 0;
            }
            if (requireLocation && !hasReference && (!source.TryGetProperty("path", out var path) || string.IsNullOrEmpty(path.GetString())))
                throw new InvalidDataException("DAP location source has no path or reference.");
            if (source.TryGetProperty("sources", out var sources))
            {
                if (sources.ValueKind != JsonValueKind.Array) throw new InvalidDataException("Invalid DAP related sources.");
                foreach (var related in sources.EnumerateArray()) ValidateMemorySource(related, requireLocation: false);
            }
            if (source.TryGetProperty("checksums", out var checksums))
            {
                if (checksums.ValueKind != JsonValueKind.Array) throw new InvalidDataException("Invalid DAP source checksums.");
                foreach (var checksum in checksums.EnumerateArray())
                {
                    if (checksum.ValueKind != JsonValueKind.Object || !checksum.TryGetProperty("algorithm", out var algorithm) ||
                        algorithm.ValueKind != JsonValueKind.String || algorithm.GetString() is not ("MD5" or "SHA1" or "SHA256" or "timestamp") ||
                        !checksum.TryGetProperty("checksum", out var content) || content.ValueKind != JsonValueKind.String)
                        throw new InvalidDataException("Invalid DAP source checksum.");
                    foreach (var digit in content.GetString()!)
                        if (digit is not (>= '0' and <= '9' or >= 'a' and <= 'f' or >= 'A' and <= 'F'))
                            throw new InvalidDataException("Invalid DAP source checksum value.");
                }
            }
        }

        // LegacyError echoes the text twice. A JSON-escaped UTF-16 unit can occupy six bytes.
        private static string DuplicateSnapshotError(string name) => name.Length <= MaximumSerializedInspectionBytes / 16
            ? $"Snapshot '{name}' already exists." : "Snapshot already exists.";

        private CallToolResult LegacyStoredSnapshots(string name, Dictionary<string, JsonElement> arguments)
        {
            if (name == "list_snapshots")
            {
                if (_utilitySnapshotOrder.Sum(static key => (long)key.Length) > MaximumSerializedInspectionBytes)
                    return LegacyError("Inspection result exceeds 256 KiB.");
                return LegacyBoundedUtilityResponse(new
                {
                    snapshots = _utilitySnapshotOrder.Select(key => _utilitySnapshots[key]).Select(static snapshot => new
                    { name = snapshot.Name, timestamp = snapshot.Timestamp, frame = snapshot.Frame, variable_count = snapshot.Variables.Count }).ToArray()
                }, LegacySnapshot().State);
            }
            if (!arguments.TryGetValue("name1", out var first) || first.ValueKind != JsonValueKind.String
                || !arguments.TryGetValue("name2", out var second) || second.ValueKind != JsonValueKind.String)
                return LegacyError("Snapshot names are required.");
            var one = first.GetString()!; var two = second.GetString()!;
            if (!_utilitySnapshots.TryGetValue(one, out var left) || !_utilitySnapshots.TryGetValue(two, out var right))
                return LegacyError("Snapshot not found.");
            var added = new List<object>(); var removed = new List<object>(); var changed = new List<object>(); var unchanged = 0;
            foreach (var key in left.Variables.Keys.Union(right.Variables.Keys).OrderBy(static item => item, StringComparer.Ordinal))
            {
                var hasLeft = left.Variables.TryGetValue(key, out var oldValue);
                var hasRight = right.Variables.TryGetValue(key, out var newValue);
                if (!hasLeft) added.Add(new { name = key, value = newValue.Value, type = newValue.Type });
                else if (!hasRight) removed.Add(new { name = key, value = oldValue.Value, type = oldValue.Type });
                else if (oldValue != newValue) changed.Add(new { name = key, old_value = oldValue.Value, new_value = newValue.Value, type = newValue.Type });
                else unchanged++;
            }
            return LegacyBoundedUtilityResponse(new { snapshot1 = one, snapshot2 = two, added, removed, changed, unchanged_count = unchanged }, LegacySnapshot().State);
        }

        private static bool UtilityNumber(Dictionary<string, JsonElement> arguments, string key, long fallback, out long value)
        {
            value = fallback;
            return !arguments.TryGetValue(key, out var input) || JsonIntegerInput.TryRead(input, out value);
        }

        private async Task<UtilityResult> ReadLegacyUtilityAsync(string tool, Dictionary<string, JsonElement> arguments,
            NetCoreDbgSession session, SessionSlot slot, int thread, string context, CancellationToken cancellationToken)
        {
            var lease = slot.TryAcquire();
            if (lease is null) return new(Error: "No active debug session.");
            var close = false;
            try
            {
                if (!_isUsable(session)) { close = true; return new(Error: "No active debug session."); }
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var token = operation.Token;
                var bytes = 0;
                async Task<IReadOnlyList<DapVariable>> ReadVariables(int reference)
                {
                    var result = await session.GetVariablesAsync(context, reference, null, null, token).ConfigureAwait(false);
                    if (result.IsRefused) throw new ArgumentException("Stopped inspection context is unavailable.");
                    foreach (var variable in result.Variables)
                    {
                        bytes = checked(bytes + Encoding.UTF8.GetByteCount(variable.Name) + Encoding.UTF8.GetByteCount(variable.Value)
                            + (variable.Type is null ? 0 : Encoding.UTF8.GetByteCount(variable.Type)) + 64);
                        if (bytes > MaximumSerializedInspectionBytes) throw new ArgumentException("Inspection work budget exceeded.");
                    }
                    return result.Variables;
                }
                if (tool == "create_snapshot")
                {
                    if (!arguments.TryGetValue("name", out var nameValue) || nameValue.ValueKind != JsonValueKind.String
                        || nameValue.GetString() is not { } name) return new(Error: "Invalid snapshot name.");
                    if (name.Length > MaximumSerializedInspectionBytes) return new(Error: "Inspection result exceeds 256 KiB.");
                    bytes = Encoding.UTF8.GetByteCount(name);
                    if (bytes > MaximumSerializedInspectionBytes) return new(Error: "Inspection work budget exceeded.");
                    if (!TryUtilityLimits(out _, out var maxVariables)) return new(Error: "Invalid snapshot limits.");
                    var stack = await session.GetLegacyCallStackAsync(thread, 1, token).ConfigureAwait(false);
                    if (stack.IsRefused || stack.InspectionContextId != context || stack.Frames.Count == 0)
                        return new(Error: "No current stack frame.");
                    var scopes = await session.GetScopesAsync(context, stack.Frames[0].Id, token).ConfigureAwait(false);
                    if (scopes.IsRefused) return new(Error: "Stopped inspection context is unavailable.");
                    var values = new Dictionary<string, (string Value, string Type)>(StringComparer.Ordinal);
                    foreach (var scope in scopes.Scopes)
                    {
                        if (scope.VariablesReference <= 0) continue;
                        foreach (var variable in await ReadVariables(scope.VariablesReference).ConfigureAwait(false))
                        {
                            if (!values.ContainsKey(variable.Name) && values.Count >= maxVariables)
                                return new(Error: "Snapshot variable limit exceeded.");
                            values[variable.Name] = (variable.Value, variable.Type ?? "");
                        }
                    }
                    var timestamp = Stopwatch.GetTimestamp() / (double)Stopwatch.Frequency;
                    var snapshot = new UtilitySnapshot(name, timestamp, stack.Frames[0].Name, values);
                    return new(new { name, frame = snapshot.Frame, variable_count = values.Count, timestamp }, snapshot);
                }
                if (!UtilityNumber(arguments, "variables_reference", 0, out var referenceId) || referenceId is < 1 or > int.MaxValue)
                    return new(Error: "A valid variables_reference is required.");
                int reference = (int)referenceId;
                if (tool == "analyze_collection")
                {
                    if (!UtilityNumber(arguments, "sample_size", 5, out var requested)) return new(Error: "Invalid sample_size.");
                    if (requested <= 0) return new(Error: "sample_size must be greater than 0.");
                    var items = await ReadVariables(reference).ConfigureAwait(false);
                    if (items.Count == 0) return new(Error: "No items found. Variable may not be a collection or reference is expired.");
                    int sample = (int)Math.Min(requested, items.Count);
                    object Project(DapVariable item) => new { name = item.Name, value = item.Value, type = item.Type ?? "" };
                    var result = new Dictionary<string, object?>
                    {
                        ["count"] = items.Count,
                        ["element_type"] = items[0].Type ?? "unknown",
                        ["null_count"] = items.Count(static item => item.Value is "null" or "Nothing" or "None" or ""),
                        ["first_items"] = items.Take(sample).Select(Project).ToArray(),
                        ["last_items"] = items.Count > sample ? items.TakeLast(sample).Select(Project).ToArray() : Array.Empty<object>(),
                        ["duplicate_count"] = items.Count - items.Select(static item => item.Value).Distinct(StringComparer.Ordinal).Count()
                    };
                    var numeric = new List<double>();
                    foreach (var item in items)
                        if (double.TryParse(item.Value, System.Globalization.NumberStyles.Float, System.Globalization.CultureInfo.InvariantCulture, out var number))
                        {
                            if (!double.IsFinite(number)) return new(Error: "Non-finite numeric values are unsupported.");
                            numeric.Add(number);
                        }
                    if (numeric.Count > 0)
                    {
                        var sum = numeric.Sum();
                        if (!double.IsFinite(sum)) return new(Error: "Numeric total is out of range.");
                        result["min"] = numeric.Min(); result["max"] = numeric.Max(); result["sum"] = sum; result["average"] = sum / numeric.Count;
                    }
                    return new(result);
                }
                if (!UtilityNumber(arguments, "max_depth", 2, out var requestedDepth)
                    || !UtilityNumber(arguments, "max_properties", 50, out var limit)) return new(Error: "Invalid object summary limits.");
                int depth = (int)Math.Clamp(requestedDepth, 1, 5);
                var properties = new List<object>(); var ancestors = new HashSet<int>(); var requests = 0;
                async Task Walk(int referenceId, string prefix, int level)
                {
                    if (level > depth || properties.Count >= limit) return;
                    if (!ancestors.Add(referenceId)) { Add(prefix.Length == 0 ? "<root>" : prefix, "<circular ref>", ""); return; }
                    if (++requests > 256) throw new ArgumentException("Object traversal limit exceeded.");
                    try
                    {
                        foreach (var variable in await ReadVariables(referenceId).ConfigureAwait(false))
                        {
                            if (properties.Count >= limit) break;
                            var path = prefix.Length == 0 ? variable.Name : prefix + "." + variable.Name;
                            Add(path, variable.Value, variable.Type ?? "");
                            if (variable.VariablesReference > 0 && level < depth)
                                await Walk(variable.VariablesReference, path, level + 1).ConfigureAwait(false);
                        }
                    }
                    finally { ancestors.Remove(referenceId); }
                }
                void Add(string path, string value, string type)
                {
                    if (properties.Count == 256) throw new ArgumentException("Object property limit exceeded.");
                    properties.Add(new { path, value, type });
                }
                await Walk(reference, "", 0).ConfigureAwait(false);
                return new(new { properties, total_properties = properties.Count, truncated = properties.Count >= limit, depth_reached = depth });
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested) { close = session.RequiresInspectionDrain(); throw; }
            catch (ArgumentException exception) { return new(Error: exception.Message); }
            catch (Exception) { close = true; return new(Error: "Inspection failed or context became unavailable."); }
            finally
            {
                lease.Dispose();
                if (close) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private void SelectLegacyFrame(string sessionId, string? muxId, string context, JsonElement frame, int? threadId)
        {
            _legacyInspectionSessionId = sessionId;
            _legacyInspectionContextId = context;
            _legacyInspectionMuxId = muxId;
            _legacyCurrentFrameId = frame.GetProperty("id").GetInt32();
            _legacyInspectionThreadId = threadId;
            _legacyResources.SignalSession(sessionId, "state");
        }

        private static CallToolRequestParams LegacyRequest(string name, string sessionId, Dictionary<string, JsonElement>? arguments)
        {
            arguments ??= new Dictionary<string, JsonElement>(StringComparer.Ordinal);
            arguments["debugSessionId"] = JsonSerializer.SerializeToElement(sessionId);
            return new CallToolRequestParams { Name = name, Arguments = arguments };
        }

        private (string State, int? ThreadId, string? Reason, int? ExitCode) LegacySnapshot()
        {
            if (_legacyAttachClosing) return ("unknown", null, null, null);
            if (_legacySessionId is null) return (_legacyStarting ? "initializing" : "idle", null, null, null);
            return LegacySnapshot(_legacySessionId);
        }

        private (string State, int? ThreadId, string? Reason, int? ExitCode) LegacySnapshot(string sessionId)
        {
            if (_legacySessionId == sessionId && (_legacyAttachClosing || (_legacyAttachSlot?.IsClosing ?? false)))
                return ("unknown", null, null, null);
            if (_sessions.TryGetValue(sessionId, out var session)) return ProjectLegacyState(session.LegacyState);
            lock (_lifetimeGate)
            {
                if (_outputs.TryGetValue(sessionId, out var output))
                {
                    var cleanup = output.Cleanup.Task;
                    if (cleanup.IsFaulted || cleanup.IsCanceled) return ("unknown", null, null, null);
                    var state = cleanup.IsCompletedSuccessfully ? cleanup.Result : output.RetirementState;
                    if (state?.Event is "exited" or "terminated") return ProjectLegacyState(state);
                }
            }
            return ("unknown", null, null, null);
        }

        /// <summary>
        /// Whether the public state may claim the debuggee is alive, from this session's own
        /// retained state only - never from a fresh process inspection.
        ///
        /// The released wheel (src/netcoredbg_mcp/session/state.py, SessionState.to_dict)
        /// reports alive whenever it holds a debuggee PID and the session is neither idle nor
        /// terminated, and null only while the execution outcome is itself unknown. An idle
        /// or terminated session is dead. Projecting null for a live PID is a defect, not a
        /// variant: a caller cannot tell a running console from an unknown one.
        /// </summary>
        internal static bool? LegacyAliveness(string state, int? debuggeePid) => state switch
        {
            "unknown" => null,
            "idle" or "terminated" => false,
            _ => debuggeePid is not null,
        };

        /// <summary>
        /// The public reply for a resume whose bounded wait ended without a stop.
        ///
        /// The wait's own addressee thread is stale once execution resumed, so it is not
        /// echoed back. What the caller may rely on is the state this session actually
        /// reached, read from the same retained snapshot every other reply uses. A running
        /// program is reported running; an unknown state is reported only when the session
        /// itself could not say, and never optimistically as running.
        /// </summary>
        internal static (string State, string? Reason, int? ThreadId, int? ExitCode, string Message)
            ProjectLegacyTimedOutExecution(string observedState, string? observedReason, int? observedThreadId, int? observedExitCode) =>
            observedState switch
            {
                "running" => ("running", null, null, null,
                    "Program is still running after timeout. Breakpoint may not have been reached."),
                "stopped" => ("stopped", observedReason, observedThreadId, observedExitCode,
                    "Program stopped after timeout."),
                "terminated" => ("terminated", null, null, observedExitCode,
                    "Program terminated after timeout."),
                _ => ("unknown", null, null, null,
                    "The execution wait timed out; current state is unknown."),
            };

        private static (string State, int? ThreadId, string? Reason, int? ExitCode) ProjectLegacyState(DapSessionState state)
        {
            if (state.Event == "stopped" && state.CurrentThreadId is null)
                return ("unknown", null, null, state.ExitCode);
            return (state.Event switch
            {
                "stopped" when state.CurrentThreadId is not null => "stopped",
                "continued" => "running",
                "terminated" or "exited" => "terminated",
                _ => "unknown"
            }, state.CurrentThreadId, state.StopReason, state.ExitCode);
        }

        private static readonly string[] StoppedConsoleActions =
        [
            .. ReleasedActions("stopped").Where(static action => !action.StartsWith("ui_", StringComparison.Ordinal)),
            "get_debug_state", "get_threads", "get_output", "get_output_tail", "search_output",
        ];

        private static string[] LegacyActions(string state) => state switch
        {
            "idle" when !NetCoreDbgSession.SupportsAttach => ["start_debug", "get_progress"],
            "stopped" => StoppedConsoleActions,
            "unknown" => ["get_debug_state", "get_output", "get_output_tail", "stop_debug"],
            _ => ReleasedActions(state),
        };

        private static string[] ExtendLegacyActions(string state, string[] additions) =>
            LegacyActions(state).Concat(additions).Distinct(StringComparer.Ordinal).ToArray();

        private static string LegacyStateMessage(string state) => state switch
        {
            "idle" => "No active debug session.",
            "initializing" => "Debug session is initializing.",
            "running" => "Program is RUNNING. Variable references from previous stops are INVALID. Do NOT call get_variables — wait for the program to stop.",
            "stopped" => "A debuggee thread is stopped; UI may be unresponsive. Inspect the call stack before reading variables.",
            "terminated" => "Program has terminated. Check output for errors, then stop the session.",
            _ => "Debug state is unconfirmed. Do not retry uncertain actions automatically.",
        };

        private static CallToolResult LegacyCompositeResult(JsonElement content, bool exception, long? hitCount)
        {
            static object[] Variables(JsonElement locals) => locals.EnumerateArray().Select(static value => (object)new
            {
                name = value.GetProperty("name"),
                value = value.GetProperty("value"),
                type = value.GetProperty("type")
            }).ToArray();
            var frames = content.GetProperty("frames");
            object data;
            if (exception)
            {
                var mappedFrames = new List<Dictionary<string, object?>>();
                var scopes = content.GetProperty("scopeVariables");
                var index = 0;
                foreach (var frame in frames.EnumerateArray())
                {
                    var mapped = new Dictionary<string, object?>
                    {
                        ["index"] = index,
                        ["id"] = frame.GetProperty("id"),
                        ["name"] = frame.GetProperty("name"),
                        ["source"] = frame.GetProperty("source"),
                        ["line"] = frame.GetProperty("line"),
                        ["column"] = frame.GetProperty("column")
                    };
                    if (scopes[index].ValueKind == JsonValueKind.Object)
                    {
                        var variables = new Dictionary<string, object>();
                        foreach (var scope in scopes[index].EnumerateObject())
                            variables[scope.Name] = Variables(scope.Value);
                        mapped["variables"] = variables;
                    }
                    mappedFrames.Add(mapped);
                    index++;
                }
                data = new
                {
                    threadId = content.GetProperty("threadId"),
                    exception = content.GetProperty("exception"),
                    frames = mappedFrames,
                    totalFrames = mappedFrames.Count,
                    innerExceptions = content.GetProperty("innerExceptions")
                };
            }
            else
            {
                var mapped = new Dictionary<string, object?>
                {
                    ["state"] = "stopped",
                    ["reason"] = content.GetProperty("reason"),
                    ["threadId"] = content.GetProperty("threadId"),
                    ["description"] = content.TryGetProperty("description", out var description) ? description : null,
                    ["text"] = content.TryGetProperty("text", out var text) ? text : null,
                    ["frames"] = frames.EnumerateArray().Select(static frame => new
                    {
                        id = frame.GetProperty("id"),
                        name = frame.GetProperty("name"),
                        source = frame.GetProperty("source"),
                        line = frame.GetProperty("line")
                    }).ToArray()
                };
                if (hitCount is { } count) mapped["hitCount"] = count;
                if (content.TryGetProperty("locals", out var locals)) mapped["locals"] = Variables(locals);
                if (content.TryGetProperty("recentOutput", out var output)) mapped["recentOutput"] = output;
                if (content.TryGetProperty("exception", out var info)) mapped["exception"] = info;
                data = mapped;
            }
            var result = LegacyResponse(data, "stopped");
            return result.StructuredContent is { } resultContent && Encoding.UTF8.GetByteCount(resultContent.GetRawText()) <= MaximumSerializedInspectionBytes
                ? result : LegacyError("DEBUG_CONTEXT_TOO_LARGE", "stopped");
        }

        private CallToolResult LegacyEvidenceResponse(object data, bool checkpoint)
        {
            var state = LegacySnapshot().State;
            var invalidName = checkpoint && JsonSerializer.SerializeToElement(data).GetProperty("reason").GetString() == "invalid output checkpoint name";
            var extra = checkpoint ? new[] { invalidName ? "output_checkpoint" : "output_assert_since" }
                : new[] { "output_checkpoint", "instrumentation_group_inspect" };
            var result = Result(new
            {
                state,
                next_actions = ExtendLegacyActions(state, extra),
                message = LegacyStateMessage(state),
                data
            }, false);
            return result.StructuredContent is { } body && Encoding.UTF8.GetByteCount(body.GetRawText()) <= MaximumSerializedInspectionBytes
                ? result : LegacyError("Output evidence result exceeds 256 KiB.", state);
        }

        private async Task<(JsonObject? Result, bool RequiresDebuggerDrain)> DrainLegacySmokeUnderGateAsync(string? owner,
            LegacyLaunchUpdate? restartAnnouncement = null, LegacyLaunchTarget? progress = null,
            CancellationToken cancellationToken = default)
        {
            _legacyDrainingSmoke = true;
            _legacyGate.Release();
            try
            {
                if (restartAnnouncement is { } announcement && progress is { } target)
                    await LegacyLaunchProgress.ReportAsync(target, announcement, cancellationToken).ConfigureAwait(false);
                cancellationToken.ThrowIfCancellationRequested();
                var drain = _legacySmoke.StopActiveAsync(owner, CancellationToken.None);
                if (!drain.IsCompleted && _legacySmokeTestSynchronization is { } synchronization)
                    synchronization.DrainPending();
                return await drain.ConfigureAwait(false);
            }
            finally
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                _legacyDrainingSmoke = false;
            }
        }

        private async Task<CallToolResult> StopLegacyLaunchUnderGateAsync(string sessionId, CallToolRequestParams request)
        {
            if (_sessions.TryGetValue(sessionId, out var stopSession)) stopSession.VetoQuickPause();
            _legacySessionGeneration++;
            _legacySessionStopActive = true;

            var breakpointSession = _legacyBreakpointObserverSession;
            _legacyGate.Release();
            CallToolResult stopped;
            LegacyResourceOwner.Generation? retired = null;
            try
            {
                retired = _legacyResources.Retire();
                stopped = await StopAsync(request, CancellationToken.None).ConfigureAwait(false);
            }
            finally
            {
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                _legacySessionStopActive = false;
            }
            if (stopped.IsError == true)
            {
                _legacyResources.Restore(retired);
                return stopped;
            }
            _legacyOutputEvidence.Clear();
            if (breakpointSession is not null)
                breakpointSession.WithLegacyBreakpointLock(() =>
                {
                    ReconcileLegacyBreakpointObservations(breakpointSession);
                    _legacyBreakpointObservationsIncomplete = LegacyHasSourceBreakpoints() && !breakpointSession.LegacyBreakpointEventsComplete;
                    return true;
                });
            ClearLegacyGroupsAfterConfirmedStop();
            foreach (var key in _legacyBreakpointObservations.Keys.ToArray())
                _legacyBreakpointObservations[key] = _legacyBreakpointObservations[key] with { HitCount = 0 };
            _legacySessionId = null;
            _legacyBreakpointObserverSession = null;
            _legacyHasOwner = false;
            _legacyOwner = null;
            _legacyResources.PublishIdleReset();
            return stopped;
        }

        private bool LegacyIdleCleanupConfirmed()
        {
            lock (_lifetimeGate)
                return !_shutdownRequested && !HasUnconfirmedStartCleanup && !_buildCleanupUnconfirmed && !_buildActive &&
                    _starts == 0 && _ownedSlots.Count == 0 && _outputs.Count == 0 && _sessions.IsEmpty && _slots.IsEmpty;
        }

        private sealed record LegacyProcessEntry(int pid, string role, string? program, string? session_id, double registered_at, bool? alive);
        private sealed record LegacyCleanupSnapshot(LegacyProcessEntry[] Processes, (NetCoreDbgSession Session, int ForcedBefore)[] Owners, bool ObservationsComplete);

        private LegacyCleanupSnapshot CaptureLegacyProcessEntries()
        {
            KeyValuePair<string, (SessionSlot Slot, OutputLifetime Output, NetCoreDbgSession Session)>[] owners;
            bool complete;
            lock (_lifetimeGate)
            {
                owners = _ownedSlots.ToArray();
                complete = _failedStartOwners.Count == 0 && _failedLaunchOwners.Count == 0 && _failedConstructedOwners.Count == 0 && _failedStartupResources.Count == 0;
            }
            var entries = new Dictionary<int, LegacyProcessEntry>();
            var capturedOwners = new (NetCoreDbgSession Session, int ForcedBefore)[owners.Length];
            var budget = 0;
            for (var index = 0; index < owners.Length; index++)
            {
                var owner = owners[index];
                var observations = owner.Value.Session.CaptureLegacyProcessObservations(out var ownerComplete);
                complete &= ownerComplete;
                foreach (var process in observations)
                {
                    var bytes = 256 + 6 * Encoding.UTF8.GetByteCount(process.Program ?? string.Empty);
                    if ((!entries.ContainsKey(process.Pid) && entries.Count == 256) || budget + bytes > 192 * 1024)
                    {
                        complete = false;
                        break;
                    }
                    budget += bytes;
                    entries[process.Pid] = new(process.Pid, process.Role, process.Program, owner.Key, process.RegisteredAt, process.Alive);
                }
                capturedOwners[index] = (owner.Value.Session, owner.Value.Session.LegacyForcedRootTerminations);
            }
            return new(entries.Values.ToArray(), capturedOwners, complete);
        }

        private CallToolResult LegacyProcessStatus(LegacyCleanupSnapshot snapshot)
        {
            var processes = snapshot.Processes;
            var data = new
            {
                action = "status",
                processes,
                total = processes.Length,
                alive = processes.Count(static process => process.alive == true),
                alive_unknown = processes.Count(static process => process.alive is null),
                observations_complete = snapshot.ObservationsComplete
            };
            if (snapshot.ObservationsComplete) return LegacyResponse(data);
            const string error = "Process observations are incomplete.";
            var state = LegacySnapshot().State;
            return LegacyError(error, state, data);
        }

        private CallToolResult LegacyCleanupResult(LegacyCleanupSnapshot snapshot, bool success, string? reason = null, string? stateOverride = null)
        {
            int remaining;
            bool unavailable;
            lock (_lifetimeGate)
            {
                remaining = _ownedSlots.Count + _failedStartOwners.Count + _failedLaunchOwners.Count + _failedConstructedOwners.Count + _failedStartupResources.Count;
                unavailable = _shutdownRequested || HasUnconfirmedStartCleanup || _buildCleanupUnconfirmed || _buildActive || _starts != 0;
            }
            var complete = success && remaining == 0 && !unavailable;
            var terminated = 0;
            foreach (var owner in snapshot.Owners)
                terminated += Math.Max(0, owner.Session.LegacyForcedRootTerminations - owner.ForcedBefore);
            var error = reason ?? "Owner cleanup incomplete; unfinished owners remain registered or cleanup is unconfirmed.";
            var data = new
            {
                action = "cleanup",
                terminated,
                processes = snapshot.Processes,
                observations_complete = snapshot.ObservationsComplete,
                complete,
                remaining_owners = remaining,
                errors = complete ? Array.Empty<string>() : new[] { error },
                tree_terminated = (int?)null,
                tree_drained = (bool?)null
            };
            var state = stateOverride ?? LegacySnapshot().State;
            return complete
                ? LegacyResponseWithMessage(data, state, reason ?? "Cleanup complete; the count includes only confirmed forced roots.")
                : LegacyUncertainError(error, state, data);
        }

        private CallToolResult LegacyResponse(object data) => LegacyResponse(data, LegacySnapshot().State);

        private static CallToolResult LegacyResponse(object data, string state) =>
            Result(new { state, next_actions = LegacyActions(state), message = LegacyStateMessage(state), data }, false);

        private static CallToolResult LegacyResponseWithMessage(object data, string state, string message) =>
            Result(new { state, next_actions = LegacyActions(state), message, data }, false);

        private static string[] ReleasedActions(string state) => state switch
        {
            "idle" => ["start_debug", "attach_debug", "get_progress"],
            "initializing" => ["get_debug_state", "get_progress", "stop_debug"],
            "configured" => ["get_debug_state", "get_progress", "stop_debug", "add_breakpoint", "add_function_breakpoint", "get_loaded_sources"],
            "running" => ["pause_execution", "get_output", "get_output_tail", "search_output", "get_debug_state", "debuggee_activity", "get_progress", "stop_debug", "add_breakpoint", "add_function_breakpoint", "get_loaded_sources"],
            "stopped" => ["get_call_stack", "get_scopes", "get_variables", "evaluate_expression", "get_exception_info", "step_over", "step_into", "step_out", "continue_execution", "add_breakpoint", "add_function_breakpoint", "remove_breakpoint", "clear_breakpoints", "list_breakpoints", "set_variable", "get_progress", "read_memory", "write_memory", "stop_debug", "get_loaded_sources", "disassemble", "get_locations", "ui_get_window_tree", "ui_find_element", "ui_click", "ui_send_keys", "ui_send_keys_focused", "ui_set_focus", "apply_code_change"],
            "applying_changes" => ["get_debug_state"],
            "terminated" => ["get_output", "get_output_tail", "search_output", "get_progress", "get_loaded_sources", "stop_debug"],
            _ => ["get_debug_state", "stop_debug"],
        };

        private static CallToolResult LegacySmokeApplicationError(string error, string state)
        {
            var payload = new { error, state, next_actions = ReleasedActions(state), message = $"Error: {error}. Try one of the suggested next_actions." };
            return new CallToolResult
            {
                IsError = false,
                ResultType = "complete",
                Content = [new TextContentBlock { Text = JsonSerializer.Serialize(payload) }]
            };
        }
        /// <summary>
        /// The released public shape for a legacy window tree: one text block holding the
        /// complete data envelope, and no structured content. A tree writes an object and a
        /// children array per level, so the advertised <c>max_depth=32</c> nests past the
        /// serializer default of 64; the bounded depth covers the response only and no
        /// request, byte, node or depth bound changes.
        /// </summary>
        private static CallToolResult LegacyTreeResponse(JsonObject data, string state) => new()
        {
            ResultType = "complete",
            IsError = false,
            Content =
            [
                new TextContentBlock
                {
                    Text = FlaUIBridge.Commands.DiscoveryResponseJson.Serialize(new
                    {
                        state,
                        next_actions = LegacyActions(state),
                        message = LegacyStateMessage(state),
                        data,
                    }),
                },
            ],
        };

        private CallToolResult LegacyError(string error) => LegacyError(error, LegacySnapshot().State);

        /// <summary>
        /// The released public error envelope: <c>error</c>, <c>state</c>, the state's
        /// hints and the message form the release builds in
        /// <c>netcoredbg_mcp/response.py:build_error_response</c>, including its recovery
        /// sentence. A safety-specific refusal that must not invite a retry uses
        /// <see cref="LegacyUncertainError"/> instead of this default.
        /// </summary>
        private static CallToolResult LegacyError(string error, string state) =>
            Result(new
            {
                error,
                state,
                next_actions = LegacyActions(state),
                message = $"Error: {error}. Try one of the suggested next_actions.",
            }, false);

        /// <summary>
        /// An error whose outcome is unknown keeps the bare message, so its own "do not
        /// retry automatically" guidance is the last thing the caller reads and no generic
        /// recovery sentence is appended after it.
        /// </summary>
        private static CallToolResult LegacyUncertainError(string error, string state) =>
            Result(new { error, state, next_actions = LegacyActions(state), message = $"Error: {error}" }, false);

        private static CallToolResult LegacyError(string error, string state, object data) =>
            Result(new
            {
                error,
                state,
                next_actions = LegacyActions(state),
                message = $"Error: {error}. Try one of the suggested next_actions.",
                data,
            }, false);

        /// <summary>An uncertain outcome that also carries the observations it made.</summary>
        private static CallToolResult LegacyUncertainError(string error, string state, object data) =>
            Result(new { error, state, next_actions = LegacyActions(state), message = $"Error: {error}", data }, false);

        private static CallToolResult LegacyInspectionChanged(string tool) =>
            tool is EvaluateExpression or SetVariable or WriteMemory
                ? LegacyUncertainError($"{(tool == WriteMemory ? "Memory write" : tool == SetVariable ? "Variable mutation" : "Evaluation")} outcome is unknown; it may have executed. Do not retry automatically.", "unknown")
                : LegacyError("Stopped inspection context changed before the operation completed.", "unknown");

        private CallToolResult LegacyNativeError(CallToolResult result) => LegacyNativeError(result, LegacySnapshot().State);

        private static CallToolResult LegacyNativeError(CallToolResult result, string state)
        {
            var error = result.StructuredContent is { } content && content.TryGetProperty("error", out var value)
                ? value.GetString() : "Native operation did not complete successfully.";
            if (error == "DEBUGGER_PROVISION_PUBLISHED_CLEANUP_UNCONFIRMED"
                && result.StructuredContent is { } published && published.TryGetProperty("data", out var data))
                return LegacyUncertainError(error, state, data);
            if (error == "START_DEBUG_LAUNCH_PROFILE_INVALID" && result.StructuredContent is { } launch
                && launch.TryGetProperty("detail", out var detail))
                return Result(new { error, state, next_actions = LegacyActions(state), message = detail.GetString() }, false);
            return LegacyError(error ?? "Native operation did not complete successfully.", state);
        }

        private static LegacyExecutionContent LegacyExecution(string state, string? reason, int? threadId, bool timedOut, int? exitCode,
            string? message = null) =>
            new(state, reason, threadId, timedOut, exitCode,
                message ?? (timedOut ? "The execution wait timed out; current state is unknown." : "Execution event observed."),
                LegacyActions(state));

        private LegacyExecutionContent LegacyStoppedExecution(string sessionId, LegacyExecutionObservation observation, string? reason, int? threadId)
        {
            var result = LegacyExecution("stopped", reason, threadId, false, null);
            if (!_sessions.TryGetValue(sessionId, out var current) || !ReferenceEquals(current, observation.Session)
                || current.GetLegacyStopDetails(observation.Stop) is not { } details) return result;
            return result with
            {
                location = observation.Location,
                description = details.Description ?? "",
                text = details.Text ?? "",
                exception_info = details.ExceptionInfo,
            };
        }

        private sealed record LegacyExecutionContent(string state, string? reason, int? thread_id, bool timed_out,
            int? exit_code, string message, string[] next_actions,
            string description = "", string text = "",
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] LegacyExecutionLocation? location = null,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] JsonElement? exception_info = null);

        private sealed record LegacyExecutionLocation(string? file, long line, string function,
            IReadOnlyList<FrameSourceLine>? source_context);

        private static IReadOnlyList<FrameSourceLine>? ReadLegacyFrameSource(PinnedFrameSourceRoot? root, DapStackFrame frame,
            CancellationToken deadline, CancellationToken caller)
        {
            try { return root?.TryRead(frame.Source, frame.Line, deadline); }
            catch (OperationCanceledException) when (!caller.IsCancellationRequested) { return null; }
        }

        private sealed class LegacyExecutionObservation
        {
            public LegacyExecutionProgress? Progress { get; init; }
            public NetCoreDbgSession? Session { get; private set; }
            public DapExecutionStop Stop { get; private set; }
            public LegacyExecutionLocation? Location { get; private set; }

            public async Task ReadAsync(NetCoreDbgSession session, DapExecutionStop stop, PinnedFrameSourceRoot? root,
                CancellationToken operationToken, CancellationToken callerToken)
            {
                using var deadline = CancellationTokenSource.CreateLinkedTokenSource(operationToken);
                deadline.CancelAfter(TimeSpan.FromSeconds(2));
                Session = session;
                Stop = stop;
                try
                {
                    var frame = await session.GetExecutionFrameAsync(stop, deadline.Token).ConfigureAwait(false);
                    if (frame is not null)
                    {
                        Location = new LegacyExecutionLocation(frame.Source, frame.Line, frame.Name,
                            ReadLegacyFrameSource(root, frame, deadline.Token, callerToken));
                    }
                }
                catch (OperationCanceledException) when (!callerToken.IsCancellationRequested) { }
                catch (Exception exception) when (exception is IOException or InvalidDataException or TimeoutException) { }

                if (stop.ThreadId is not { } threadId || session.State.StopReason != "exception") return;
                try
                {
                    await session.GetExceptionInfoForOptionalThreadAsync(threadId, deadline.Token, stop).ConfigureAwait(false);
                }
                catch (OperationCanceledException) when (!callerToken.IsCancellationRequested) { }
                catch (Exception exception) when (exception is IOException or InvalidDataException or TimeoutException) { }
            }
        }

        private ProjectRootResolver? _projectRootResolver;
        internal ProjectRootResolver ProjectRootResolver
        {
            get => _projectRootResolver ??= NetCoreDbg.Mcp.Host.ProjectRootResolver.FromHostArguments([], Environment.CurrentDirectory);
            init => _projectRootResolver = value;
        }
        internal CancellationToken ShutdownToken => _startShutdown.Token;
        private readonly bool _supportsNativeSceneCapture = !StringComparer.OrdinalIgnoreCase.Equals(
            Environment.GetEnvironmentVariable("NETCOREDBG_MCP_NATIVE_SCENE_CAPTURE"),
            "unsupported");

        internal DebugSessionRegistry(string? debuggerPath)
            : this(
                debuggerPath,
                Environment.GetEnvironmentVariable("FLAUI_BRIDGE_PATH"),
                Environment.GetEnvironmentVariable("NETCOREDBG_MCP_ARTIFACT_ROOT"))
        {
        }

        private DebugSessionRegistry(string? debuggerPath, Func<CancellationToken, Task<string?>> provisioner)
            : this(debuggerPath)
        {
            _legacyDebuggerProvisioner = provisioner;
        }

        private DebugSessionRegistry(string? debuggerPath, Func<CancellationToken, Task<string?>> provisioner, Action<string> diagnostic)
            : this(debuggerPath, provisioner)
        {
            _provisionDiagnostic = diagnostic;
        }

        internal DebugSessionRegistry(string? debuggerPath, string? bridgePath, string? artifactRoot)
            : this(debuggerPath, bridgePath, artifactRoot, static session => session.IsUsable)
        {
        }

        private DebugSessionRegistry(string? debuggerPath, Action? failedStartCleanupCompleted)
            : this(debuggerPath, bridgePath: null, artifactRoot: null,
                static session => session.IsUsable, static session => session.DisposeAsync(), failedStartCleanupCompleted)
        {
        }

        private DebugSessionRegistry(string? debuggerPath, Action? failedStartCleanupCompleted, Action<object>? jobObservationForTest)
            : this(debuggerPath, failedStartCleanupCompleted)
        {
            _jobObservationForTest = jobObservationForTest;
        }

        private DebugSessionRegistry(string? debuggerPath, Action? failedStartCleanupCompleted, Action<object>? jobObservationForTest,
            Action<object>? beforeAttachInitializeForTest, Action<object>? beforePublishForTest)
            : this(debuggerPath, failedStartCleanupCompleted, jobObservationForTest)
        {
            _beforeAttachInitializeForTest = beforeAttachInitializeForTest;
            _beforePublishForTest = beforePublishForTest;
        }

        private DebugSessionRegistry(string? debuggerPath, Action beforeLaunchMetadataForTest, TimeProvider launchMetadataClock)
            : this(debuggerPath)
        {
            _beforeLaunchMetadataForTest = beforeLaunchMetadataForTest;
            _launchMetadataClock = launchMetadataClock;
        }

        private DebugSessionRegistry(string? debuggerPath, Action<string, IntPtr, IntPtr> launchPhaseForTest,
            Func<IntPtr, IntPtr, bool> launchTerminateForTest, Func<IntPtr, uint, uint>? launchWaitForTest) : this(debuggerPath)
        {
            _launchPhaseForTest = launchPhaseForTest;
            _launchTerminateForTest = launchTerminateForTest;
            _launchWaitForTest = launchWaitForTest;
        }

        private DebugSessionRegistry(string? debuggerPath, Func<NetCoreDbgSession, bool> isUsable)
            : this(debuggerPath, bridgePath: null, artifactRoot: null, isUsable)
        {
        }

        private DebugSessionRegistry(
            string? debuggerPath,
            Func<NetCoreDbgSession, bool> isUsable,
            Func<NetCoreDbgSession, ValueTask> dispose)
            : this(debuggerPath, bridgePath: null, artifactRoot: null, isUsable, dispose)
        {
        }

        private DebugSessionRegistry(
            string? debuggerPath,
            string? bridgePath,
            string? artifactRoot,
            Func<NetCoreDbgSession, bool> isUsable)
            : this(debuggerPath, bridgePath, artifactRoot, isUsable, static session => session.DisposeAsync())
        {
        }

        private DebugSessionRegistry(
            string? debuggerPath,
            string? bridgePath,
            string? artifactRoot,
            Func<NetCoreDbgSession, bool> isUsable,
            Func<NetCoreDbgSession, ValueTask> dispose)
            : this(debuggerPath, bridgePath, artifactRoot, isUsable, dispose, failedStartCleanupCompleted: null)
        {
        }

        private DebugSessionRegistry(
            string? debuggerPath,
            string? bridgePath,
            string? artifactRoot,
            Func<NetCoreDbgSession, bool> isUsable,
            Func<NetCoreDbgSession, ValueTask> dispose,
            Action? failedStartCleanupCompleted)
        {
            _debuggerPath = debuggerPath;
            _legacyDebuggerProvisioner = NativeDebuggerInstaller.ProvisionAsync;
            _bridgePath = bridgePath;
            _artifactRoot = artifactRoot;
            _isUsable = isUsable;
            _dispose = dispose;
            _failedStartCleanupCompleted = failedStartCleanupCompleted;
        }

        private string? ResolveLegacyDebuggerPath() => _debuggerPath ?? LegacyDebuggerDiscovery.Resolve(null);

        private void ReportProvisioningDiagnostic(string message)
        {
            try { _provisionDiagnostic(message); }
            catch (Exception exception) when (exception is IOException or ObjectDisposedException)
            {
                // The diagnostic destination is not a cleanup resource: a failed write says
                // nothing about the debugger or staging directory and must not make every
                // later start report DEBUG_SESSION_CLEANUP_UNCONFIRMED.
            }
        }

        internal async ValueTask<CallToolResult> CallAsync(
            RequestContext<CallToolRequestParams> context,
            CancellationToken cancellationToken)
        {
            var request = context.Params;
            return request.Name switch
            {
                StartDebug => await StartAsync(context, cancellationToken).ConfigureAwait(false),
                GetDebugState => await GetStateAsync(request, cancellationToken).ConfigureAwait(false),
                StopDebug => await StopAsync(request, cancellationToken).ConfigureAwait(false),
                GetThreads => await GetThreadsAsync(request, cancellationToken).ConfigureAwait(false),
                GetCallStack => await GetCallStackAsync(request, cancellationToken).ConfigureAwait(false),
                GetScopes => await GetScopesAsync(request, cancellationToken).ConfigureAwait(false),
                GetStepInTargets => await GetStepInTargetsAsync(request, cancellationToken).ConfigureAwait(false),
                GetVariables => await GetVariablesAsync(request, cancellationToken).ConfigureAwait(false),
                EvaluateExpression => await EvaluateExpressionAsync(request, cancellationToken).ConfigureAwait(false),
                SetVariable => await SetVariableAsync(request, cancellationToken).ConfigureAwait(false),
                GetExceptionInfo => await GetExceptionInfoAsync(request, cancellationToken).ConfigureAwait(false),
                GetStopContext => await GetCompositeContextAsync(request, false, cancellationToken).ConfigureAwait(false),
                GetExceptionContext => await GetCompositeContextAsync(request, true, cancellationToken).ConfigureAwait(false),
                GetModules => await GetRuntimeInventoryAsync(request, modules: true, cancellationToken).ConfigureAwait(false),
                GetProgress => await GetRuntimeInventoryAsync(request, modules: false, cancellationToken).ConfigureAwait(false),
                GetLoadedSources => await GetLoadedSourcesAsync(request, cancellationToken).ConfigureAwait(false),
                GetOutput => await GetOutputAsync(request, cancellationToken).ConfigureAwait(false),
                GetOutputTail => await GetOutputAsync(request, cancellationToken, tail: true).ConfigureAwait(false),
                SearchOutput => await SearchOutputAsync(request, cancellationToken).ConfigureAwait(false),
                StepOver => await StepOverAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                StepInto => await StepIntoAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                StepOut => await StepOutAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                ContinueExecution => await ContinueAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                PauseExecution => await PauseAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                AddBreakpoint => await AddBreakpointAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                RemoveBreakpoint => await RemoveBreakpointAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                ConfigureExceptions => await ConfigureExceptionsAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                UiInvoke => await UiInvokeAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                UiInvokeObserved => await UiInvokeObservedAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                UiGetWindowTree => await UiGetWindowTreeAsync(request, context.JsonRpcRequest.Id, cancellationToken).ConfigureAwait(false),
                _ when IsNativeSceneTool(request.Name) => await NativeSceneToolDispatcher.DispatchAsync(
                    request.Name,
                    request.Arguments,
                    ResolveNativeSceneBindingAsync,
                    cancellationToken).ConfigureAwait(false),
                _ => UnknownTool(request.Name),
            };
        }

        private async Task<(string? AppType, string? Warning)> CollectLegacyLaunchMetadataAsync(
            string program, string debuggerPath, CancellationToken cancellationToken)
        {
            cancellationToken.ThrowIfCancellationRequested();
            if (Interlocked.CompareExchange(ref _legacyLaunchMetadataRunning, 1, 0) != 0) return default;

            var timeout = TimeSpan.FromMilliseconds(500);
            var startedAt = _launchMetadataClock.GetTimestamp();
            using var deadline = new CancellationTokenSource(timeout, _launchMetadataClock);
            using var wait = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, deadline.Token);
            var workToken = wait.Token;
            var work = Task.Run(() =>
            {
                try
                {
                    if (workToken.IsCancellationRequested) return default;
                    _beforeLaunchMetadataForTest?.Invoke();
                    return LegacyLaunchSummary.ReadMetadata(program, debuggerPath, workToken);
                }
                finally
                {
                    // A timeout only abandons the wait. The synchronous read still owns the slot.
                    Volatile.Write(ref _legacyLaunchMetadataRunning, 0);
                }
            });
            try
            {
                var result = await work.WaitAsync(workToken).ConfigureAwait(false);
                cancellationToken.ThrowIfCancellationRequested();
                return deadline.IsCancellationRequested || _launchMetadataClock.GetElapsedTime(startedAt) >= timeout
                    ? default : result;
            }
            catch (OperationCanceledException) when (deadline.IsCancellationRequested)
            {
                cancellationToken.ThrowIfCancellationRequested();
                return default;
            }
        }

        private async ValueTask<CallToolResult> StartAsync(
            RequestContext<CallToolRequestParams>? context,
            CancellationToken cancellationToken, IDictionary<string, JsonElement>? argumentsOverride = null, Action<string>? resourceObserver = null, LegacyRequestedLine[]? breakpointOptions = null,
            LegacyFunctionBreakpoint[]? functionBreakpoints = null, LegacyResolvedLaunch? resolvedLaunch = null, Action<LegacyResolvedLaunch>? captureResolvedLaunch = null,
            Action? adapterStartAttempted = null, CleanupAuthority cleanupAuthority = default,
            LegacyLaunchTarget? progress = null, McpServer? buildReporter = null,
            bool requestedStealth = false, Action? captureForeground = null, string? resolvedProjectRoot = null,
            LegacyTraceExecution? launchTraceExecution = null)
        {
            var arguments = argumentsOverride ?? context?.Params.Arguments;
            if (!TryReadProgram(arguments, out var program, out var hasProgram)
                || !TryReadBreakpoints(arguments, out var breakpoints)
                || !TryReadLaunchOptions(arguments, out var launchOptions)
                || !TryReadLaunchProfileArguments(arguments, out var projectRoot, out var profileName)
                || !TryReadPreBuildArguments(arguments, legacy: argumentsOverride is not null, out var preBuild))
            {
                return InvalidArguments(StartDebug);
            }
            projectRoot ??= resolvedProjectRoot;
            if (resolvedLaunch is not null)
            {
                projectRoot = resolvedLaunch.ProjectRoot;
                program = resolvedLaunch.Program;
                hasProgram = true;
            }
            if (breakpointOptions is not null)
            {
                if (breakpointOptions.Length != breakpoints.Length) return InvalidArguments(StartDebug);
                for (var index = 0; index < breakpoints.Length; index++)
                    breakpoints[index] = breakpoints[index] with { Incarnation = breakpointOptions[index].Incarnation, Identity = breakpointOptions[index].Identity, Condition = breakpointOptions[index].Condition, HitCondition = breakpointOptions[index].HitCondition };
            }

            if (preBuild.Enabled && preBuild.Project is null)
                return Error("start_debug_build_project_required", argumentsOverride is null
                    ? "START_DEBUG_BUILD_PROJECT_REQUIRED"
                    : "pre_build=True requires build_project path to .csproj file. Either provide build_project or set pre_build=False.");

            if (!preBuild.Enabled && launchOptions?.WorkingDirectory is { } workingDirectory && !Directory.Exists(workingDirectory))
            {
                return Error("start_debug_cwd_unavailable", "START_DEBUG_CWD_UNAVAILABLE");
            }

            if (!hasProgram)
            {
                if (context is null) return Error("start_debug_input_unavailable", "START_DEBUG_PROGRAM_REQUIRED");
                program = ReadElicitedProgram(context.Params.InputResponses, out var hasElicitedResponse);
                if (program is null)
                {
                    if (hasElicitedResponse || !context.Server.IsMrtrSupported || context.Server.ClientCapabilities?.Elicitation?.Form is null)
                    {
                        return Error("start_debug_input_unavailable", "START_DEBUG_PROGRAM_REQUIRED");
                    }

                    var inputRequests = new Dictionary<string, InputRequest>
                    {
                        [InputRequestId] = InputRequest.ForElicitation(new ElicitRequestParams
                        {
                            Mode = "form",
                            Message = "Provide the program to debug.",
                            RequestedSchema = new ElicitRequestParams.RequestSchema
                            {
                                Properties = new Dictionary<string, ElicitRequestParams.PrimitiveSchemaDefinition>
                                {
                                    ["program"] = new ElicitRequestParams.StringSchema
                                    {
                                        Description = "Path to the program to debug.",
                                        MinLength = 1,
                                    },
                                },
                                Required = ["program"],
                            },
                        }),
                    };
                    if (projectRoot is null && global::NetCoreDbg.Mcp.Host.ProjectRootResolver.SupportsClientRoots(context.Server)
                        && global::NetCoreDbg.Mcp.Host.ProjectRootResolver.UsesNativeMrtr(context.Server, context.JsonRpcRequest.Context?.ProtocolVersion))
                    {
                        try
                        {
                            // Request roots again even if this attempt supplied them: SDK clients replace
                            // inputResponses on retry, so both inputs must travel in the same round trip.
                            _ = await ProjectRootResolver.ResolveAsync(context.Server, cancellationToken,
                                requestProtocolVersion: context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                        }
                        catch (InputRequiredException rootsRequired)
                        {
                            if (rootsRequired.Result.InputRequests is { } rootsRequests)
                                foreach (var (key, request) in rootsRequests) inputRequests.Add(key, request);
                        }
                    }
                    cancellationToken.ThrowIfCancellationRequested();
                    throw new InputRequiredException(inputRequests);
                }
            }

            if (preBuild.Enabled && !DapBuildCoordinator.TryNormalizeProgram(program!, out program))
                return InvalidArguments(StartDebug);
            if (preBuild.Enabled && launchOptions?.WorkingDirectory is { } futureWorkingDirectory &&
                !DapBuildCoordinator.IsValidDirectoryPath(futureWorkingDirectory))
                return Error("start_debug_cwd_unavailable", "START_DEBUG_CWD_UNAVAILABLE");


            if (!TryNormalizeBreakpointSources(breakpoints))
            {
                return Error("start_debug_source_unavailable", "START_DEBUG_SOURCE_UNAVAILABLE");
            }

            if (projectRoot is not null)
            {
                try { projectRoot = Path.GetFullPath(projectRoot); }
                catch (Exception exception) when (exception is ArgumentException or NotSupportedException or PathTooLongException)
                {
                    return Error("start_debug_project_unavailable", "START_DEBUG_PROJECT_UNAVAILABLE");
                }
                if (!Directory.Exists(projectRoot))
                    return Error("start_debug_project_unavailable", "START_DEBUG_PROJECT_UNAVAILABLE");
            }

            var debuggerPath = LegacyCompat ? ResolveLegacyDebuggerPath() : _debuggerPath;
            if (string.IsNullOrWhiteSpace(debuggerPath) && (!LegacyCompat || debuggerPath is not null))
            {
                return Error("debug_session_not_found", "DEBUG_SESSION_NOT_FOUND");
            }

            lock (_lifetimeGate)
            {
                if (_shutdownRequested)
                {
                    return NotFound();
                }
                if (HasUnconfirmedStartCleanup)
                    return Error("debug_session_cleanup_unconfirmed", "DEBUG_SESSION_CLEANUP_UNCONFIRMED");
                if (_buildCleanupUnconfirmed)
                    return Error("start_debug_build_cleanup_unconfirmed", "START_DEBUG_BUILD_CLEANUP_UNCONFIRMED");
                if (_buildActive || (preBuild.Enabled && (_starts != 0 || _ownedSlots.Count != 0)))
                    return Error("start_debug_build_busy", "START_DEBUG_BUILD_BUSY");
                if (preBuild.Enabled) _buildActive = true;

                _starts++;
            }

            NetCoreDbgSession? session = null;
            PinnedFrameSourceRoot? frameSource = null;
            NativeShimStage? shimStage = null;
            NativeSceneSessionBinding? binding = null;
            SessionSlot? registeredSlot = null;
            string? registeredToken = null;
            CancellationTokenSource? startupCancellation = null;
            try
            {
                startupCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, _startShutdown.Token);
                startupCancellation.Token.ThrowIfCancellationRequested();
                if (projectRoot is null)
                {
                    if (context is null) return Error("start_debug_project_unavailable", "START_DEBUG_PROJECT_UNAVAILABLE");
                    projectRoot = await ProjectRootResolver.ResolveAsync(context.Server, startupCancellation.Token,
                        context.Params.InputResponses, context.JsonRpcRequest.Context?.ProtocolVersion).ConfigureAwait(false);
                    if (projectRoot is null)
                        return Error("start_debug_project_unavailable", "START_DEBUG_PROJECT_UNAVAILABLE");
                }
                if (LegacyCompat) frameSource = PinnedFrameSourceRoot.TryOpen(projectRoot, allowOverlay: true);
                DapLaunchProfileResult profile;
                if (resolvedLaunch is not null) profile = resolvedLaunch.Profile;
                else
                {
                    try
                    {
                        profile = await DapLaunchProfile.ResolveAsync(projectRoot, profileName, launchOptions?.Environment, startupCancellation.Token).ConfigureAwait(false);
                    }
                    catch (DapLaunchProfileException failure)
                    {
                        if (LegacyCompat && failure.Detail is { } detail)
                            return Result(new { kind = "start_debug_launch_profile_invalid", error = "START_DEBUG_LAUNCH_PROFILE_INVALID", detail }, true);
                        return Error("start_debug_launch_profile_invalid", "START_DEBUG_LAUNCH_PROFILE_INVALID");
                    }
                }

                startupCancellation.Token.ThrowIfCancellationRequested();
                captureForeground?.Invoke();
                if (argumentsOverride is not null && !preBuild.Enabled)
                {
                    try { program = LegacyLaunchCompatibility.ResolveProgram(Environment.CurrentDirectory, program!, out _); }
                    catch (Exception exception) when (exception is ArgumentException or NotSupportedException or IOException or UnauthorizedAccessException)
                    { return Error("start_debug_program_unavailable", "START_DEBUG_PROGRAM_UNAVAILABLE"); }
                }
                DapBuildPlan? plan = null;
                var suppliedProject = argumentsOverride is not null && resolvedLaunch is null && preBuild.Project is not null;
                if ((preBuild.Enabled || suppliedProject) &&
                    !DapBuildCoordinator.TryCreatePlan(projectRoot, preBuild.Project, preBuild.Configuration, out plan, out var missingProject))
                {
                    if (missingProject && argumentsOverride is not null)
                        return Error("start_debug_build_project_missing", $"Path does not exist: {preBuild.Project}");
                    if (preBuild.Enabled)
                        return Error("start_debug_build_project_invalid", "START_DEBUG_BUILD_PROJECT_INVALID");
                }
                if (preBuild.Enabled)
                {
                    if (progress is { } buildTarget)
                        await LegacyLaunchProgress.ReportAsync(buildTarget, LegacyLaunchStage.BuildStarting, startupCancellation.Token).ConfigureAwait(false);
                    DapBuildResult build;
                    string? buildStage = null;
                    var buildTimer = Stopwatch.StartNew();
                    var buildLog = buildReporter is null ? null : new LegacyBuildLog(buildReporter,
                        ToolCatalog.IsReleasedEncoding(context?.JsonRpcRequest.Context?.ProtocolVersion ?? buildReporter.NegotiatedProtocolVersion));
                    void CaptureInterruptedBuild(string interruption)
                    {
                        if (argumentsOverride is null || buildStage is null) return;
                        lock (_lifetimeGate)
                            _legacyBuildSnapshot = new LegacyBuildSnapshot(plan!, null, buildStage, interruption, buildTimer.Elapsed.TotalMilliseconds);
                    }
                    try
                    {
                        build = await DapBuildCoordinator.BuildAsync(plan!, startupCancellation.Token, stage => { buildStage = stage; buildTimer.Restart(); },
                            buildLog is null ? null : (line, stderr) => buildLog.ObserveAsync(line, stderr, startupCancellation.Token)).ConfigureAwait(false);
                        if (argumentsOverride is not null)
                            lock (_lifetimeGate) _legacyBuildSnapshot = new LegacyBuildSnapshot(plan!, build, build.Stage, null, build.DurationMs);
                    }
                    catch (OperationCanceledException)
                    {
                        CaptureInterruptedBuild("cancelled");
                        throw;
                    }
                    catch (Exception exception) when (exception is DapBuildCleanupException or AggregateException)
                    {
                        lock (_lifetimeGate) { _buildCleanupUnconfirmed = true; }
                        if (cancellationToken.IsCancellationRequested) throw;
                        return Error("start_debug_build_cleanup_unconfirmed", "START_DEBUG_BUILD_CLEANUP_UNCONFIRMED");
                    }
                    catch (TimeoutException)
                    {
                        CaptureInterruptedBuild("timeout");
                        return Error("start_debug_build_timeout", "START_DEBUG_BUILD_TIMEOUT");
                    }
                    catch (FileNotFoundException)
                    {
                        return Error("start_debug_dotnet_unavailable", "START_DEBUG_DOTNET_UNAVAILABLE");
                    }
                    catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or InvalidOperationException or System.ComponentModel.Win32Exception or ArgumentException)
                    {
                        return Error("start_debug_build_start_failed", "START_DEBUG_BUILD_START_FAILED");
                    }
                    if (build.Command.ExitCode != 0) return BuildFailure(build);
                    if (!DapBuildCoordinator.TryResolveBuiltProgram(program!, out program))
                        return Error("start_debug_program_unavailable", "START_DEBUG_PROGRAM_UNAVAILABLE");
                    if (launchOptions?.WorkingDirectory is { } builtWorkingDirectory && !Directory.Exists(builtWorkingDirectory))
                        return Error("start_debug_cwd_unavailable", "START_DEBUG_CWD_UNAVAILABLE");
                    if (progress is { } buildDoneTarget)
                        await LegacyLaunchProgress.ReportAsync(buildDoneTarget, LegacyLaunchStage.BuildCompleted, startupCancellation.Token).ConfigureAwait(false);
                }


                var legacyDefaultCwd = cleanupAuthority.IsLegacy && launchOptions?.WorkingDirectory is null
                    ? Path.GetDirectoryName(program!) : null;
                if (legacyDefaultCwd is not null || profile.Environment is not null)
                {
                    launchOptions = launchOptions is null
                        ? new DapLaunchOptions(legacyDefaultCwd, null, null, null, profile.Environment)
                        : launchOptions with
                        {
                            WorkingDirectory = legacyDefaultCwd ?? launchOptions.WorkingDirectory,
                            Environment = profile.Environment ?? launchOptions.Environment,
                        };
                }
                if (launchOptions?.Environment is { } environment
                    && environment.TryGetValue("PATH", out var pathOverride) && pathOverride is null
                    && program!.EndsWith(".dll", StringComparison.OrdinalIgnoreCase))
                {
                    var dotnetHost = DapLaunchEnvironment.FindExecutable("dotnet");
                    if (dotnetHost is null)
                        return Error("start_debug_dotnet_unavailable", "START_DEBUG_DOTNET_UNAVAILABLE");
                    launchOptions = launchOptions with { DotnetHostPath = dotnetHost };
                }
                if (debuggerPath is null)
                {
                    using var provisionCancellation = CancellationTokenSource.CreateLinkedTokenSource(startupCancellation.Token, _provisionShutdown.Token);
                    try
                    {
                        debuggerPath = await _legacyDebuggerProvisioner(provisionCancellation.Token).ConfigureAwait(false);
                    }
                    catch (NativeDebuggerInstalledCleanupException exception)
                    {
                        RecordStartCleanupFailure(exception);
                        ReportProvisioningDiagnostic($"Debugger was installed at {JsonSerializer.Serialize(exception.ExecutablePath)}; cleanup is unconfirmed at {JsonSerializer.Serialize(exception.StagingPath)}.");
                        if (cancellationToken.IsCancellationRequested) throw;
                        return Result(new
                        {
                            kind = "debugger_provision_published_cleanup_unconfirmed",
                            error = "DEBUGGER_PROVISION_PUBLISHED_CLEANUP_UNCONFIRMED",
                            data = new { debuggerPath = exception.ExecutablePath, stagingPath = exception.StagingPath },
                        }, isError: true);
                    }
                    catch (AggregateException exception)
                    {
                        RecordStartCleanupFailure(exception);
                        var stage = exception.Data["StagingPath"] as string;
                        ReportProvisioningDiagnostic(stage is null
                            ? "Debugger provisioning cleanup is unconfirmed; staging path unavailable."
                            : $"Debugger provisioning cleanup is unconfirmed; inspect staging path {JsonSerializer.Serialize(stage)}.");
                        if (cancellationToken.IsCancellationRequested) throw;
                        return Error("debugger_provision_cleanup_unconfirmed", "DEBUGGER_PROVISION_CLEANUP_UNCONFIRMED");
                    }
                    catch (OperationCanceledException) when (provisionCancellation.IsCancellationRequested)
                    {
                        throw;
                    }
                    catch (Exception exception) when (NativeSetup.IsReportableFailure(exception) || exception is InvalidOperationException)
                    {
                        return Error("debugger_provision_failed", "DEBUGGER_PROVISION_FAILED");
                    }
                    if (!string.IsNullOrWhiteSpace(debuggerPath))
                        ReportProvisioningDiagnostic($"Debugger provisioning returned {JsonSerializer.Serialize(debuggerPath)}; a managed installation may have been published.");
                    provisionCancellation.Token.ThrowIfCancellationRequested();
                    if (string.IsNullOrWhiteSpace(debuggerPath))
                        return Error("debugger_provision_failed", "DEBUGGER_PROVISION_FAILED");
                }
                if (cleanupAuthority.IsLegacy && OperatingSystem.IsWindows())
                {
                    shimStage = NativeShimStage.Prepare(debuggerPath, program!, startupCancellation.Token);
                    if (shimStage is not null)
                        ReportProvisioningDiagnostic($"Debugger shim stage is owned at {JsonSerializer.Serialize(shimStage.RootPath)} until debugger cleanup is confirmed.");
                }
                var launchDebuggerPath = shimStage?.ExecutablePath ?? debuggerPath;
                if (cleanupAuthority.IsLegacy && IntelNet8Debugger.IsPackaged)
                {
                    try
                    {
                        if (IntelNet8Debugger.Select(debuggerPath, program!, launchOptions?.Environment, startupCancellation.Token) is { } companion)
                        {
                            launchDebuggerPath = companion;
                            ReportProvisioningDiagnostic("Using the packaged Intel debugger for the target's .NET 8 framework request.");
                        }
                    }
                    catch (InvalidDataException)
                    {
                        return Error("debugger_package_invalid", "DEBUGGER_PACKAGE_INVALID");
                    }
                }
                var launchMetadata = captureResolvedLaunch is null ? default :
                    await CollectLegacyLaunchMetadataAsync(program!, launchDebuggerPath, startupCancellation.Token).ConfigureAwait(false);
                var token = CreateToken();
                binding = new NativeSceneSessionBinding(token, _bridgePath, _artifactRoot, _supportsNativeSceneCapture);
                if (captureResolvedLaunch is not null) startupCancellation.Token.ThrowIfCancellationRequested();
                adapterStartAttempted?.Invoke();
                if (progress is { } debuggerTarget && !preBuild.Enabled)
                    await LegacyLaunchProgress.ReportAsync(debuggerTarget, LegacyLaunchStage.DebuggerStarting, startupCancellation.Token).ConfigureAwait(false);
                session = await NetCoreDbgSession.StartAsync(
                    launchDebuggerPath,
                    program!,
                    InitializeTimeout,
                    RequestTimeout,
                    StopTimeout,
                    binding.ProbeLaunchEnvironment,
                    breakpoints,
                    _failedStartCleanupCompleted,
                    launchOptions,
                    startupCancellation.Token, resourceObserver, functionBreakpoints, _jobObservationForTest,
                    _launchPhaseForTest, _launchTerminateForTest, _launchWaitForTest, shimStage,
                    progress is { } observed ? (stage, stageToken) =>
                        LegacyLaunchProgress.ReportAsync(observed, stage, stageToken) : null,
                    launchExecution: launchTraceExecution).ConfigureAwait(false);
                shimStage = null;
                _beforePublishForTest?.Invoke(session);
                binding.AttachSession(session);
                var output = new OutputLifetime(session.OutputBuffer, LegacyCompat ? session : null);
                var ownedFrameSource = frameSource;
                SessionSlot? slot = null;
                slot = new SessionSlot(
                    StopTimeout,
                    session.StopForOwnerAsync,
                    () => DisposeSlotResourcesAsync(session, binding, ownedFrameSource),
                    () => RemoveSlot(token, session, binding, slot!, output))
                { FrameSource = ownedFrameSource, RequestedStealth = requestedStealth };
                lock (_lifetimeGate)
                {
                    if (_shutdownRequested)
                    {
                        throw new InvalidOperationException("The debug-session registry is shutting down.");
                    }

                    if (_outputs.ContainsKey(token) || _ownedSlots.ContainsKey(token)
                        || !_sessions.TryAdd(token, session)
                        || !_slots.TryAdd(token, slot)
                        || !_nativeSceneBindings.TryAdd(token, binding))
                    {
                        _slots.TryRemove(new KeyValuePair<string, SessionSlot>(token, slot));
                        _sessions.TryRemove(new KeyValuePair<string, NetCoreDbgSession>(token, session));
                        _nativeSceneBindings.TryRemove(new KeyValuePair<string, NativeSceneSessionBinding>(token, binding));
                        throw new InvalidOperationException("The debug-session token is already registered.");
                    }

                    _outputs.Add(token, output);
                    _ownedSlots.Add(token, (slot, output, session));
                    registeredSlot = slot;
                    registeredToken = token;
                    frameSource = null;
                    session.RetirementRequested += retiringSession => OnRetirementRequested(token, retiringSession);
                }

                if (session.IsRetirementRequested || !_isUsable(session))
                {
                    OnRetirementRequested(token, session);
                }
                captureResolvedLaunch?.Invoke(new LegacyResolvedLaunch(projectRoot, program!, profile, launchMetadata.AppType, launchMetadata.Warning));

                if (progress is { } startedTarget && _isUsable(session) && !session.IsRetirementRequested)
                    await LegacyLaunchProgress.ReportAsync(startedTarget, LegacyLaunchStage.SessionStarted, cancellationToken).ConfigureAwait(false);

                var metadata = profile.Metadata;
                return Result(new StartDebugSuccessContent(
                    "start_debug_success", token, LifecycleState(session.State),
                    breakpoints.Length == 0 ? null : session.InitialBreakpoints,
                    metadata is null ? null : new LaunchEnvironmentContent(metadata.Source, metadata.Profile,
                        metadata.Path, metadata.VariableNames, metadata.AppliedCount)), isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                if (registeredSlot is not null)
                {
                    lock (_lifetimeGate)
                    {
                        _outputs.Remove(registeredToken!);
                    }

                    try
                    {
                        await registeredSlot.CloseAndDrainAsync().ConfigureAwait(false);
                    }
                    catch (Exception cleanupFailure)
                    {
                        if (cleanupFailure is not SessionCleanupUnconfirmedException) RecordStartCleanupFailure(cleanupFailure);
                    }
                }
                else
                {
                    await DisposeUnpublishedResourcesAsync(session, binding, startupCancellation?.Token ?? cancellationToken, cleanupAuthority).ConfigureAwait(false);
                }

                throw;
            }
            catch (InputRequiredException)
            {
                throw;
            }
            catch (Exception exception)
            {
                var cleanupComplete = true;
                if (LegacyCompat)
                    ReportProvisioningDiagnostic(NativeStartupDiagnostic.Describe(exception));
                if (exception is NativeShimStageCleanupException stageFailure)
                {
                    RetainShimStage(stageFailure.Stage, cleanupAuthority);
                    cleanupComplete = false;
                }
                else if (exception is DapStartupCleanupException startupCleanup)
                {
                    if (startupCleanup.RetainedSession is not null) shimStage = null;
                    RecordStartupCleanupException(startupCleanup, cleanupAuthority);
                    // The typed failure exists precisely because the cleanup did not settle;
                    // disposing a session that was never assigned cannot confirm otherwise.
                    cleanupComplete = false;
                }
                else if (exception is NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchJobCleanupException launchJobCleanup)
                {
                    RecordStartCleanupFailure(launchJobCleanup.CleanupFailure);
                    cleanupComplete = false;
                }
                else if (exception is NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchCleanupException failedLaunch)
                {
                    if (shimStage is not null) { failedLaunch.Owner.AttachStage(shimStage); shimStage = null; }
                    RecordFailedLaunchCleanup(failedLaunch, cleanupAuthority);
                    cleanupComplete = false;
                }
                else if (exception is NetCoreDbgSession.FailedConstructedLaunchCleanupException failedConstructed)
                {
                    shimStage = null;
                    lock (_lifetimeGate)
                    {
                        _failedConstructedOwners.Add(failedConstructed.Owner);
                        _failedConstructedAuthorities.Add(failedConstructed.Owner, cleanupAuthority);
                    }
                    cleanupComplete = false;
                }

                if (registeredSlot is not null)
                {
                    lock (_lifetimeGate)
                    {
                        _outputs.Remove(registeredToken!);
                    }

                    try
                    {
                        await registeredSlot.CloseAndDrainAsync().ConfigureAwait(false);
                    }
                    catch (Exception cleanupFailure)
                    {
                        if (cleanupFailure is not SessionCleanupUnconfirmedException) RecordStartCleanupFailure(cleanupFailure);
                        cleanupComplete = false;
                    }
                }
                else
                {
                    try
                    {
                        await DisposeUnpublishedResourcesAsync(session, binding, startupCancellation?.Token ?? cancellationToken, cleanupAuthority).ConfigureAwait(false);
                    }
                    catch (Exception)
                    {
                        cleanupComplete = false;
                    }
                }

                if (cancellationToken.IsCancellationRequested)
                {
                    throw;
                }

                if (!SettleRemainingShimStage()) cleanupComplete = false;
                if (LegacyCompat && NativeStartupDiagnostic.LegacyRefusal(exception, cleanupComplete) is { } refusal)
                    return Error("start_debug_dap_refused", refusal);
                // The start was attempted and failed. Without confirmed cleanup the host still
                // owns resources, so "no such session" would be a false statement about what
                // happened; the cleanup outcome is reported instead.
                if (!cleanupComplete)
                    return Error("debug_session_cleanup_unconfirmed", "DEBUG_SESSION_CLEANUP_UNCONFIRMED");
                return exception is DapLaunchRefusedException
                    ? Error("dap_launch_refused", "DAP_LAUNCH_REFUSED")
                    : exception is DapBreakpointOptionsUnsupportedException
                    ? Error("dap_breakpoint_options_unsupported", "DAP_BREAKPOINT_OPTIONS_UNSUPPORTED")
                    : exception is DapBreakpointsException breakpointFailure
                    ? breakpointFailure.IsRefused
                        ? Error("dap_breakpoints_refused", "DAP_BREAKPOINTS_REFUSED")
                        : Error("dap_breakpoints_protocol_error", "DAP_BREAKPOINTS_PROTOCOL_ERROR")
                    : Error("debug_session_not_found", "DEBUG_SESSION_NOT_FOUND");
            }
            finally
            {
                try
                {
                    frameSource?.Dispose();
                    SettleRemainingShimStage();
                    startupCancellation?.Dispose();
                }
                finally
                {
                    lock (_lifetimeGate)
                    {
                        if (preBuild.Enabled) _buildActive = false;
                        if (--_starts == 0)
                        {
                            _startsDrained?.TrySetResult(true);
                        }
                    }
                }
            }

            bool SettleRemainingShimStage()
            {
                if (shimStage is not { } stage) return true;
                shimStage = null;
                try { stage.Cleanup(); return true; }
                catch (Exception) { RetainShimStage(stage, cleanupAuthority); return false; }
            }
        }

        private async ValueTask<CallToolResult> GetStateAsync(
            CallToolRequestParams request,
            CancellationToken cancellationToken)
        {
            if (!TryReadSessionId(request.Arguments, out var sessionId, out var hasSessionId))
            {
                return InvalidArguments(GetDebugState);
            }

            if (!hasSessionId)
            {
                return NotFound();
            }

            if (!_sessions.TryGetValue(sessionId!, out var session))
            {
                await RemoveNativeSceneBindingAsync(sessionId!).ConfigureAwait(false);
                return NotFound();
            }

            var isUsable = _isUsable(session);
            if (!isUsable)
            {
                if (_slots.TryGetValue(sessionId!, out var slot))
                    await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
                else if (TryRemoveUnownedSession(sessionId!, session))
                {
                    await RemoveNativeSceneBindingAsync(sessionId!).ConfigureAwait(false);
                    await DisposeRemovedSessionAsync(session).ConfigureAwait(false);
                }

                return NotFound();
            }

            var snapshot = session.GetStateWithSources();
            var serialized = JsonSerializer.Serialize(new
            {
                kind = "debug_state_success",
                debugSessionId = sessionId!,
                state = new DebugStateContent(snapshot.State.Event, snapshot.State.StopReason, snapshot.State.ExitCode,
                    snapshot.State.CurrentThreadId, snapshot.Sources, snapshot.Complete),
            });
            return Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes
                ? Error("debug_state_too_large", "DEBUG_STATE_TOO_LARGE")
                : SerializedResult(serialized, isError: false);
        }

        private ValueTask<CallToolResult> GetOutputAsync(
            CallToolRequestParams request,
            CancellationToken cancellationToken,
            bool tail = false)
        {
            var clear = false;
            var lines = 50L;
            string sessionId;
            string? category;
            var valid = tail
                ? TryReadOutputTailArguments(request.Arguments, out sessionId, out lines, out category)
                : TryReadOutputArguments(request.Arguments, out sessionId, out clear, out category);
            if (!valid)
            {
                return new(InvalidArguments(tail ? GetOutputTail : GetOutput));
            }

            OutputLifetime output;
            lock (_lifetimeGate)
            {
                if (!_outputs.TryGetValue(sessionId, out output!))
                {
                    return new(NotFound());
                }
            }

            // Admission ends at explicit release, not native retirement. The admitted
            // buffer reference needs no native lease and cannot delay debugger cleanup.
            cancellationToken.ThrowIfCancellationRequested();
            if (tail)
            {
                var result = output.Buffer.Tail(lines, category);
                return new(SerializedResult(JsonSerializer.Serialize(new
                {
                    kind = "output_tail_success",
                    totalLines = result.TotalLines,
                    returnedLines = result.ReturnedLines,
                    output = result.Output,
                }), isError: false));
            }

            var snapshot = output.Buffer.Snapshot(clear, category);
            if (LegacyCompat && clear && string.IsNullOrEmpty(category) && snapshot.Length != 0)
                _legacyResources.SignalSession(sessionId, "output");
            return new(SerializedResult(JsonSerializer.Serialize(new { kind = "output_success", output = snapshot }), isError: false));
        }

        private ValueTask<CallToolResult> SearchOutputAsync(CallToolRequestParams request, CancellationToken cancellationToken)
        {
            if (!TryReadOutputSearchArguments(request.Arguments, out var sessionId, out var pattern, out var contextLines, out var category))
            {
                return new(InvalidArguments(SearchOutput));
            }

            OutputLifetime output;
            lock (_lifetimeGate)
            {
                if (!_outputs.TryGetValue(sessionId, out output!))
                {
                    return new(NotFound());
                }
            }

            cancellationToken.ThrowIfCancellationRequested();
            var snapshot = output.Buffer.Snapshot(clear: false, category);
            var result = DapOutputSearch.Search(snapshot, pattern, contextLines, cancellationToken);
            return new(result.Status switch
            {
                DapOutputSearchStatus.Success => SerializedResult(result.SerializedContent!, isError: false),
                DapOutputSearchStatus.InvalidPattern => Error("output_search_invalid_pattern", "OUTPUT_SEARCH_INVALID_PATTERN"),
                DapOutputSearchStatus.Timeout => Error("output_search_timeout", "OUTPUT_SEARCH_TIMEOUT"),
                DapOutputSearchStatus.TooLarge => Error("output_search_too_large", "OUTPUT_SEARCH_TOO_LARGE"),
                _ => throw new InvalidOperationException("Unexpected output search status."),
            });
        }

        private async ValueTask<CallToolResult> GetRuntimeInventoryAsync(
            CallToolRequestParams request,
            bool modules,
            CancellationToken cancellationToken)
        {
            var tool = modules ? GetModules : GetProgress;
            if (!TryReadSessionId(request.Arguments, out var sessionId, out var hasSessionId) || !hasSessionId)
            {
                return InvalidArguments(tool);
            }
            if (!_sessions.TryGetValue(sessionId!, out var session) || !_slots.TryGetValue(sessionId!, out var slot))
            {
                return NotFound();
            }
            var lease = slot.TryAcquire();
            if (lease is null) return NotFound();

            var closeAfterLease = false;
            try
            {
                cancellationToken.ThrowIfCancellationRequested();
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }
                if (lease.AbortToken.IsCancellationRequested) return NotFound();

                var snapshot = session.GetRuntimeInventory(modules, MaximumSerializedInspectionBytes);
                return snapshot.Status switch
                {
                    DapRuntimeInventoryStatus.Success => SerializedResult(snapshot.SerializedContent!, isError: false),
                    DapRuntimeInventoryStatus.Incomplete => Result(new
                    {
                        kind = "runtime_inventory_incomplete",
                        error = "RUNTIME_INVENTORY_INCOMPLETE",
                        tool,
                    }, isError: true),
                    DapRuntimeInventoryStatus.TooLarge => Result(new
                    {
                        kind = "runtime_inventory_too_large",
                        error = "RUNTIME_INVENTORY_TOO_LARGE",
                        tool,
                    }, isError: true),
                    _ => throw new InvalidOperationException("Unknown runtime inventory status."),
                };
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async ValueTask<CallToolResult> GetLoadedSourcesAsync(CallToolRequestParams request, CancellationToken cancellationToken)
        {
            if (!TryReadSessionId(request.Arguments, out var sessionId, out var hasSessionId) || !hasSessionId)
            {
                return InvalidArguments(GetLoadedSources);
            }
            if (!_sessions.TryGetValue(sessionId!, out var session) || !_slots.TryGetValue(sessionId!, out var slot))
            {
                return NotFound();
            }
            var lease = slot.TryAcquire();
            if (lease is null) return NotFound();

            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.GetLoadedSourcesAsync(operation.Token).ConfigureAwait(false);
                if (result.Outcome == DapLoadedSourcesOutcome.Unsupported)
                    return Error("dap_loaded_sources_unsupported", "DAP_LOADED_SOURCES_UNSUPPORTED");
                if (result.Outcome == DapLoadedSourcesOutcome.Refused)
                    return Error("dap_loaded_sources_refused", "DAP_LOADED_SOURCES_REFUSED");
                if (result.Outcome != DapLoadedSourcesOutcome.Success || result.Sources is null)
                    throw new InvalidOperationException("Unexpected loadedSources outcome.");

                var serialized = JsonSerializer.Serialize(new { kind = "loaded_sources_success", sources = result.Sources, count = result.Sources.Count });
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                {
                    closeAfterLease = true;
                    return Error("dap_loaded_sources_protocol_error", "DAP_LOADED_SOURCES_PROTOCOL_ERROR");
                }
                return SerializedResult(serialized, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.HasIncompleteWrite;
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_loaded_sources_protocol_error", "DAP_LOADED_SOURCES_PROTOCOL_ERROR");
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async ValueTask<CallToolResult> GetThreadsAsync(
            CallToolRequestParams request,
            CancellationToken cancellationToken)
        {
            if (!TryReadSessionId(request.Arguments, out var sessionId, out var hasSessionId) || !hasSessionId)
            {
                return InvalidArguments(GetThreads);
            }

            if (!_sessions.TryGetValue(sessionId!, out var session)
                || !_slots.TryGetValue(sessionId!, out var slot))
            {
                await RemoveNativeSceneBindingAsync(sessionId!).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var threads = await session.GetThreadsAsync(operation.Token).ConfigureAwait(false);
                if (threads.IsRefused)
                {
                    return Error("dap_threads_refused", "DAP_THREADS_REFUSED");
                }

                var serialized = JsonSerializer.Serialize(new ThreadsSuccessContent("threads_success", threads.Threads));
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedThreadsBytes)
                {
                    closeAfterLease = true;
                    return Error("dap_threads_protocol_error", "DAP_THREADS_PROTOCOL_ERROR");
                }

                return SerializedResult(serialized, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_threads_protocol_error", "DAP_THREADS_PROTOCOL_ERROR");
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }
        private async ValueTask<CallToolResult> GetCallStackAsync(
            CallToolRequestParams request,
            CancellationToken cancellationToken)
        {
            if (!TryReadCallStackArguments(request.Arguments, LegacyCompat, out var arguments))
            {
                return InvalidArguments(GetCallStack);
            }

            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var callStack = LegacyCompat
                    ? await session.GetLegacyCallStackAsync(arguments.ThreadId, arguments.Levels, operation.Token, arguments.StartFrame).ConfigureAwait(false)
                    : await session.GetCallStackForOptionalThreadAsync(arguments.ThreadId, arguments.StartFrame, arguments.Levels,
                        arguments.IncludeInspectionContext, operation.Token).ConfigureAwait(false);
                if (callStack.IsRefused)
                {
                    return Error("dap_stack_trace_refused", "DAP_STACK_TRACE_REFUSED");
                }

                IReadOnlyList<FrameSourceLine>? sourceContext = null;
                if (LegacyCompat && slot.FrameSource is { } sourceRoot && callStack.Frames.Count != 0
                    && callStack.Frames[0] is { Source.Length: > 0, Line: > 0 } top)
                {
                    using var deadline = CancellationTokenSource.CreateLinkedTokenSource(operation.Token);
                    deadline.CancelAfter(TimeSpan.FromSeconds(2));
                    sourceContext = ReadLegacyFrameSource(sourceRoot, top, deadline.Token, cancellationToken);
                }
                var result = new CallStackSuccessContent("call_stack_success", callStack.Frames, callStack.TotalFrames,
                    callStack.InspectionContextId, sourceContext);
                var serialized = JsonSerializer.Serialize(result);
                if (sourceContext is not null && Encoding.UTF8.GetByteCount(serialized) > DapCallStackResult.MaximumSerializedBytes)
                    serialized = JsonSerializer.Serialize(result with { source_context = null });
                if (Encoding.UTF8.GetByteCount(serialized) > DapCallStackResult.MaximumSerializedBytes)
                {
                    closeAfterLease = true;
                    return Error("dap_stack_trace_protocol_error", "DAP_STACK_TRACE_PROTOCOL_ERROR");
                }

                return SerializedResult(serialized, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_stack_trace_protocol_error", "DAP_STACK_TRACE_PROTOCOL_ERROR");
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async ValueTask<CallToolResult> GetCompositeContextAsync(CallToolRequestParams request, bool exceptionContext, CancellationToken cancellationToken, bool legacy = false, string? expectedContext = null)
        {
            var tool = exceptionContext ? GetExceptionContext : GetStopContext;
            if (!TryReadCompositeArguments(request.Arguments, exceptionContext, legacy, out var args))
                return InvalidArguments(tool);
            if (!_sessions.TryGetValue(args.SessionId, out var session) || !_slots.TryGetValue(args.SessionId, out var slot))
                return NotFound();
            var lease = slot.TryAcquire();
            if (lease is null) return NotFound();
            var closeAfterLease = false;
            var evaluating = false;
            try
            {
                if (!_isUsable(session)) { closeAfterLease = true; return NotFound(); }
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var captured = session.CaptureStoppedContext();
                if (captured is null) return Error("debug_context_unavailable", "DEBUG_CONTEXT_UNAVAILABLE");
                if (expectedContext is not null && !StringComparer.Ordinal.Equals(captured.Value.Context, expectedContext))
                    return Error("debug_context_stale", "DEBUG_CONTEXT_STALE");
                var (state, context, description, text) = captured.Value;
                var threadId = state.CurrentThreadId!.Value;
                CallToolResult InspectionRefusal() => session.IsStoppedContextCurrent(threadId, context)
                    ? Error("debug_context_refused", "DEBUG_CONTEXT_REFUSED")
                    : Error("debug_context_stale", "DEBUG_CONTEXT_STALE");
                if (exceptionContext && state.StopReason != "exception")
                    return Error("debug_context_not_exception", "DEBUG_CONTEXT_NOT_EXCEPTION");
                var frameData = new List<object>();
                var inner = new List<object>();
                var scopeVariables = new List<object?>();
                var content = new Dictionary<string, object?>
                {
                    ["kind"] = exceptionContext ? "exception_context_success" : "stop_context_success",
                    ["state"] = "stopped",
                    ["reason"] = state.StopReason,
                    ["threadId"] = threadId,
                    ["inspectionContextId"] = context,
                    ["frames"] = frameData,
                };
                if (description is not null) content["description"] = description;
                if (text is not null) content["text"] = text;
                if (exceptionContext) content["innerExceptions"] = inner;
                else
                {
                    if (args.VariableFrames > 0) content["locals"] = Array.Empty<DapVariable>();
                    if (args.OutputEntries > 0) content["recentOutput"] = new List<object>();
                }
                if (state.StopReason == "exception") content["exception"] = new Dictionary<string, object?>();
                using var budget = new CompositeByteCounter(content);
                if (legacy && exceptionContext) { budget.AddProperty("scopeVariables", scopeVariables); content["scopeVariables"] = scopeVariables; }
                if (!exceptionContext && args.OutputEntries > 0)
                {
                    var output = (List<object>)content["recentOutput"]!;
                    foreach (var entry in session.OutputBuffer.RecentEntries(args.OutputEntries))
                    {
                        if (entry.Text.AsSpan().TrimEnd().Length > MaximumSerializedInspectionBytes)
                            throw new CompositeTooLargeException();
                        var item = new Dictionary<string, object?> { ["text"] = entry.Text.TrimEnd(), ["category"] = entry.Category };
                        budget.Append(item, output.Count == 0);
                        output.Add(item);
                    }
                }
                var stack = legacy
                    ? await session.GetLegacyCallStackAsync(threadId, (uint)args.MaxFrames, operation.Token).ConfigureAwait(false)
                    : await session.GetCallStackAsync(threadId, 0, (uint)args.MaxFrames, true, operation.Token).ConfigureAwait(false);
                if (stack.IsRefused) return InspectionRefusal();
                if (stack.InspectionContextId != context) return Error("debug_context_stale", "DEBUG_CONTEXT_STALE");
                var frames = stack.Frames;
                var frameCount = args.MaxFrames == 0 ? frames.Count : Math.Min(args.MaxFrames, frames.Count);
                if (exceptionContext)
                {
                    budget.AddProperty("totalFrames", stack.TotalFrames);
                    content["totalFrames"] = stack.TotalFrames;
                }
                for (var index = 0; index < frameCount; index++)
                {
                    var frame = frames[index];
                    object item = exceptionContext
                        ? new Dictionary<string, object?>
                        {
                            ["index"] = index,
                            ["id"] = frame.Id,
                            ["name"] = frame.Name,
                            ["source"] = frame.Source,
                            ["line"] = frame.Line,
                            ["column"] = frame.Column,
                            ["locals"] = index < args.VariableFrames && !legacy ? Array.Empty<DapVariable>() : null
                        }
                        : frame;
                    budget.Append(item, frameData.Count == 0);
                    frameData.Add(item);
                    if (legacy && exceptionContext) { budget.Append(null, scopeVariables.Count == 0); scopeVariables.Add(null); }
                }
                for (var index = 0; index < frameCount; index++)
                {
                    IReadOnlyList<DapVariable>? variables = null;
                    if (index < args.VariableFrames)
                    {
                        var scopes = await session.GetScopesAsync(context, frames[index].Id, operation.Token).ConfigureAwait(false);
                        if (scopes.IsRefused) return InspectionRefusal();
                        if (legacy && exceptionContext)
                        {
                            var groups = new Dictionary<string, object?>(StringComparer.Ordinal);
                            var sizes = new Dictionary<string, int>(StringComparer.Ordinal);
                            budget.Replace(4, groups);
                            scopeVariables[index] = groups;
                            foreach (var groupScope in scopes.Scopes)
                            {
                                if (groupScope.VariablesReference <= 0) continue;
                                var result = await session.GetVariablesAsync(context, groupScope.VariablesReference, 0, 20, operation.Token).ConfigureAwait(false);
                                if (result.IsRefused) return InspectionRefusal();
                                var values = result.Variables.Count > 20 ? result.Variables.Take(20).ToArray() : result.Variables;
                                sizes[groupScope.Name] = sizes.TryGetValue(groupScope.Name, out var previousSize)
                                    ? budget.Replace(previousSize, values)
                                    : budget.AddProperty(groupScope.Name, values, groups.Count == 0);
                                groups[groupScope.Name] = values;
                            }
                            continue;
                        }
                        var scope = scopes.Scopes.FirstOrDefault(static item => item.VariablesReference > 0);
                        if (scope is null) variables = Array.Empty<DapVariable>();
                        else
                        {
                            var result = await session.GetVariablesAsync(context, scope.VariablesReference, 0, legacy && !exceptionContext ? 15 : 20, operation.Token).ConfigureAwait(false);
                            if (result.IsRefused) return InspectionRefusal();
                            variables = legacy && !exceptionContext && result.Variables.Count > 15 ? result.Variables.Take(15).ToArray() : result.Variables;
                        }
                    }
                    if (index < args.VariableFrames)
                    {
                        var observed = variables ?? Array.Empty<DapVariable>();
                        budget.Replace(2, observed);
                        if (!exceptionContext) content["locals"] = observed;
                        else ((Dictionary<string, object?>)frameData[index])["locals"] = observed;
                    }
                }
                if (state.StopReason == "exception")
                {
                    var info = await session.GetExceptionInfoAsync(threadId, operation.Token).ConfigureAwait(false);
                    if (info.Outcome == DapExceptionInfoOutcome.Unsupported)
                        return Error("dap_exception_info_unsupported", "DAP_EXCEPTION_INFO_UNSUPPORTED");
                    if (info.Outcome != DapExceptionInfoOutcome.Success) return InspectionRefusal();
                    budget.Replace(2, info.Body);
                    content["exception"] = info.Body;
                }
                if (exceptionContext && args.InnerExceptions > 0 && frameCount == 0)
                    return Error("debug_context_unavailable", "DEBUG_CONTEXT_UNAVAILABLE");
                if (exceptionContext && args.InnerExceptions > 0 && frameCount > 0)
                {
                    var prefix = "$exception.InnerException";
                    var remainingExpressionBytes = MaximumSerializedInspectionBytes;
                    for (var depth = 1L; depth <= args.InnerExceptions; depth++)
                    {
                        // Bound cumulative DAP work as the ASCII member path grows with depth.
                        remainingExpressionBytes -= 3 * prefix.Length + ".GetType().FullName".Length + ".Message".Length;
                        if (remainingExpressionBytes < 0) throw new CompositeTooLargeException();
                        evaluating = true;
                        var current = await session.EvaluateExpressionAsync(context, frames[0].Id, prefix, operation.Token).ConfigureAwait(false);
                        if (current.Outcome != DapEvaluateOutcome.Success)
                        {
                            closeAfterLease = current.Outcome == DapEvaluateOutcome.OutcomeUnknown;
                            return closeAfterLease ? Error("debug_context_evaluation_unknown", "DEBUG_CONTEXT_EVALUATION_UNKNOWN")
                                : Error("debug_context_evaluation_failed", "DEBUG_CONTEXT_EVALUATION_FAILED");
                        }
                        if (string.Equals(current.Result, "null", StringComparison.Ordinal)) break;
                        var type = await session.EvaluateExpressionAsync(context, frames[0].Id, prefix + ".GetType().FullName", operation.Token).ConfigureAwait(false);
                        if (type.Outcome != DapEvaluateOutcome.Success)
                        {
                            closeAfterLease = type.Outcome == DapEvaluateOutcome.OutcomeUnknown;
                            return closeAfterLease ? Error("debug_context_evaluation_unknown", "DEBUG_CONTEXT_EVALUATION_UNKNOWN")
                                : Error("debug_context_evaluation_failed", "DEBUG_CONTEXT_EVALUATION_FAILED");
                        }
                        var innerEntry = new Dictionary<string, object?> { ["depth"] = depth, ["type"] = type.Result, ["message"] = string.Empty };
                        budget.Append(innerEntry, inner.Count == 0);
                        inner.Add(innerEntry);
                        var message = await session.EvaluateExpressionAsync(context, frames[0].Id, prefix + ".Message", operation.Token).ConfigureAwait(false);
                        if (message.Outcome != DapEvaluateOutcome.Success)
                        {
                            closeAfterLease = message.Outcome == DapEvaluateOutcome.OutcomeUnknown;
                            return closeAfterLease ? Error("debug_context_evaluation_unknown", "DEBUG_CONTEXT_EVALUATION_UNKNOWN")
                                : Error("debug_context_evaluation_failed", "DEBUG_CONTEXT_EVALUATION_FAILED");
                        }
                        budget.Replace(2, message.Result);
                        innerEntry["message"] = message.Result;
                        prefix += ".InnerException";
                    }
                    evaluating = false;
                }
                var serialized = JsonSerializer.Serialize(content);
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                    return Error("debug_context_too_large", "DEBUG_CONTEXT_TOO_LARGE");
                if (!session.IsStoppedContextCurrent(threadId, context))
                    return Error("debug_context_stale", "DEBUG_CONTEXT_STALE");
                return SerializedResult(serialized, false);
            }
            catch (CompositeTooLargeException)
            {
                return Error("debug_context_too_large", "DEBUG_CONTEXT_TOO_LARGE");
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return evaluating ? Error("debug_context_evaluation_unknown", "DEBUG_CONTEXT_EVALUATION_UNKNOWN")
                    : Error("debug_context_protocol_error", "DEBUG_CONTEXT_PROTOCOL_ERROR");
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private sealed class CompositeTooLargeException : Exception { }

        // Incrementally account for added or replaced JSON values; existing values are never revisited.
        // Utf8JsonWriter uses the same default encoder as the final serializer, in bounded chunks.
        private sealed class CompositeByteCounter : IDisposable
        {
            private readonly System.Buffers.ArrayBufferWriter<byte> _scratch = new(4096);
            private readonly Utf8JsonWriter _writer;
            private int _bytes;
            private int _limit;
            private int _total;

            internal CompositeByteCounter(Dictionary<string, object?> content)
            {
                _writer = new Utf8JsonWriter(_scratch);
                _limit = MaximumSerializedInspectionBytes;
                try
                {
                    Value(content);
                    _total = _bytes;
                }
                catch
                {
                    _writer.Dispose();
                    throw;
                }
            }

            internal void Append(object? value, bool first)
            {
                _bytes = 0;
                _limit = MaximumSerializedInspectionBytes - _total;
                if (!first) Add(1);
                Value(value);
                _total += _bytes;
            }

            internal int AddProperty(string name, object? value, bool first = false)
            {
                _bytes = 0;
                _limit = MaximumSerializedInspectionBytes - _total;
                if (!first) Add(1);
                String(name);
                Add(1);
                var valueStart = _bytes;
                Value(value);
                _total += _bytes;
                return _bytes - valueStart;
            }

            internal int Replace(int previousSize, object? value)
            {
                _bytes = 0;
                _limit = MaximumSerializedInspectionBytes - _total + previousSize;
                Value(value);
                _total += _bytes - previousSize;
                return _bytes;
            }

            public void Dispose() => _writer.Dispose();

            private void Add(int count)
            {
                if (count > _limit - _bytes) throw new CompositeTooLargeException();
                _bytes += count;
            }

            private void String(string value)
            {
                Add(2);
                if (value.Length > _limit - _bytes) throw new CompositeTooLargeException();
                for (var offset = 0; offset < value.Length;)
                {
                    var length = Math.Min(512, value.Length - offset);
                    if (offset + length < value.Length && char.IsHighSurrogate(value[offset + length - 1])
                        && char.IsLowSurrogate(value[offset + length])) length--;
                    _scratch.Clear();
                    _writer.Reset(_scratch);
                    _writer.WriteStringValue(value.AsSpan(offset, length));
                    _writer.Flush();
                    Add(_scratch.WrittenCount - 2);
                    offset += length;
                }
            }

            private void Property(string name, object? value, ref bool first)
            {
                if (!first) Add(1);
                first = false;
                String(name);
                Add(1);
                Value(value);
            }

            internal void Value(object? value)
            {
                switch (value)
                {
                    case null: Add(4); return;
                    case string text: String(text); return;
                    case bool flag: Add(flag ? 4 : 5); return;
                    case int or uint or long:
                        Add(Convert.ToString(value, System.Globalization.CultureInfo.InvariantCulture)!.Length); return;
                    case DapStackFrame frame:
                        {
                            Add(2); var first = true;
                            Property("id", frame.Id, ref first); Property("name", frame.Name, ref first);
                            Property("source", frame.Source, ref first); Property("line", frame.Line, ref first);
                            Property("column", frame.Column, ref first); return;
                        }
                    case DapVariable variable:
                        {
                            Add(2); var first = true;
                            Property("name", variable.Name, ref first); Property("value", variable.Value, ref first);
                            Property("type", variable.Type, ref first); Property("variablesReference", variable.VariablesReference, ref first); return;
                        }
                    case JsonElement element: Element(element); return;
                    case IDictionary<string, object?> properties:
                        {
                            Add(2); var first = true;
                            foreach (var pair in properties) Property(pair.Key, pair.Value, ref first);
                            return;
                        }
                    case System.Collections.IEnumerable items:
                        {
                            Add(2); var first = true;
                            foreach (var item in items) { if (!first) Add(1); first = false; Value(item); }
                            return;
                        }
                    default: throw new InvalidOperationException("Unsupported composite context value.");
                }
            }

            private void Element(JsonElement element)
            {
                switch (element.ValueKind)
                {
                    case JsonValueKind.Object:
                        {
                            Add(2); var first = true;
                            foreach (var property in element.EnumerateObject()) Property(property.Name, property.Value, ref first);
                            return;
                        }
                    case JsonValueKind.Array:
                        {
                            Add(2); var first = true;
                            foreach (var item in element.EnumerateArray()) { if (!first) Add(1); first = false; Element(item); }
                            return;
                        }
                    case JsonValueKind.String: String(element.GetString()!); return;
                    case JsonValueKind.Number: Add(element.GetRawText().Length); return;
                    case JsonValueKind.True: Add(4); return;
                    case JsonValueKind.False: Add(5); return;
                    case JsonValueKind.Null: Add(4); return;
                    default: throw new InvalidOperationException("Unsupported exception body value.");
                }
            }
        }

        private async ValueTask<CallToolResult> GetExceptionInfoAsync(CallToolRequestParams request, CancellationToken cancellationToken)
        {
            if (!TryReadContinueArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(GetExceptionInfo);
            }
            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.GetExceptionInfoForOptionalThreadAsync(arguments.ThreadId, operation.Token).ConfigureAwait(false);
                switch (result.Outcome)
                {
                    case DapExceptionInfoOutcome.Unsupported:
                        return Error("dap_exception_info_unsupported", "DAP_EXCEPTION_INFO_UNSUPPORTED");
                    case DapExceptionInfoOutcome.Refused:
                        return Error("dap_exception_info_refused", "DAP_EXCEPTION_INFO_REFUSED");
                }

                var serialized = JsonSerializer.Serialize(new ExceptionInfoSuccessContent("exception_info_success", result.Body));
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                {
                    closeAfterLease = true;
                    return ExceptionInfoProtocolError();
                }

                return SerializedResult(serialized, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return ExceptionInfoProtocolError();
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private static CallToolResult ExceptionInfoProtocolError() =>
            Error("dap_exception_info_protocol_error", "DAP_EXCEPTION_INFO_PROTOCOL_ERROR");

        private async ValueTask<CallToolResult> GetStepInTargetsAsync(CallToolRequestParams request, CancellationToken cancellationToken)
        {
            if (!TryReadStepTargetArguments(request.Arguments, out var args)) return InvalidArguments(GetStepInTargets);
            if (!_sessions.TryGetValue(args.SessionId, out var session) || !_slots.TryGetValue(args.SessionId, out var slot)) return NotFound();
            var lease = slot.TryAcquire();
            if (lease is null) return NotFound();
            var close = false;
            try
            {
                if (!_isUsable(session)) { close = true; return NotFound(); }
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.GetStepInTargetsAsync(args.InspectionContextId, args.Id, operation.Token).ConfigureAwait(false);
                if (result.Outcome == DapStepTargetsOutcome.Unsupported) return Error("dap_step_targets_unsupported", "DAP_STEP_TARGETS_UNSUPPORTED");
                if (result.Outcome == DapStepTargetsOutcome.Refused) return Error("dap_step_targets_refused", "DAP_STEP_TARGETS_REFUSED");
                var serialized = JsonSerializer.Serialize(new { kind = "step_in_targets_success", inspectionContextId = args.InspectionContextId, targets = result.Targets });
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                { close = true; return Error("dap_step_targets_protocol_error", "DAP_STEP_TARGETS_PROTOCOL_ERROR"); }
                return SerializedResult(serialized, false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            { close = session.RequiresInspectionDrain(); throw; }
            catch (Exception) { close = true; return Error("dap_step_targets_protocol_error", "DAP_STEP_TARGETS_PROTOCOL_ERROR"); }
            finally
            {
                lease.Dispose();
                if (close) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private ValueTask<CallToolResult> GetScopesAsync(CallToolRequestParams request, CancellationToken cancellationToken) =>
            GetInspectionAsync(request, scopes: true, cancellationToken);

        private ValueTask<CallToolResult> GetVariablesAsync(CallToolRequestParams request, CancellationToken cancellationToken, bool legacy = false) =>
            GetInspectionAsync(request, scopes: false, cancellationToken, allowFilter: legacy);

        private async ValueTask<CallToolResult> GetInspectionAsync(
            CallToolRequestParams request,
            bool scopes,
            CancellationToken cancellationToken,
            bool allowFilter = false)
        {
            var tool = scopes ? GetScopes : GetVariables;
            if (!TryReadInspectionArguments(request.Arguments, scopes, allowFilter, out var arguments))
            {
                return InvalidArguments(tool);
            }

            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                string serialized;
                if (scopes)
                {
                    var result = await session.GetScopesAsync(arguments.InspectionContextId, arguments.Id, operation.Token).ConfigureAwait(false);
                    if (result.IsRefused)
                    {
                        return Error("dap_scopes_refused", "DAP_SCOPES_REFUSED");
                    }

                    serialized = JsonSerializer.Serialize(new ScopesSuccessContent("scopes_success", result.InspectionContextId!, result.Scopes));
                }
                else
                {
                    var result = await session.GetVariablesAsync(arguments.InspectionContextId, arguments.Id,
                        arguments.Start, arguments.Count, operation.Token, arguments.Filter).ConfigureAwait(false);
                    if (result.IsRefused)
                    {
                        return Error("dap_variables_refused", "DAP_VARIABLES_REFUSED");
                    }

                    serialized = JsonSerializer.Serialize(new VariablesSuccessContent("variables_success", result.InspectionContextId!, result.Variables));
                }

                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                {
                    closeAfterLease = true;
                    return InspectionProtocolError(scopes);
                }

                return SerializedResult(serialized, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return InspectionProtocolError(scopes);
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private ValueTask<CallToolResult> EvaluateExpressionAsync(CallToolRequestParams request, CancellationToken cancellationToken) =>
            EvaluateExpressionCoreAsync(request, cancellationToken, null);

        private async ValueTask<CallToolResult> EvaluateExpressionCoreAsync(
            CallToolRequestParams request, CancellationToken cancellationToken, LegacyRuntimeSmokeEffect? effect)
        {
            if (!TryReadEvaluateArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(EvaluateExpression);
            }
            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = effect is null
                    ? await session.EvaluateExpressionAsync(arguments.InspectionContextId, arguments.FrameId,
                        arguments.Expression, operation.Token).ConfigureAwait(false)
                    : await session.EvaluateExpressionForSmokeAsync(arguments.InspectionContextId, arguments.FrameId,
                        arguments.Expression, effect.MarkEvaluationDispatched, operation.Token).ConfigureAwait(false);
                switch (result.Outcome)
                {
                    case DapEvaluateOutcome.Refused:
                        return Error("dap_evaluate_refused", "DAP_EVALUATE_REFUSED");
                    case DapEvaluateOutcome.Failed:
                        return Error("dap_evaluate_failed", "DAP_EVALUATE_FAILED");
                    case DapEvaluateOutcome.OutcomeUnknown:
                        closeAfterLease = true;
                        return EvaluateOutcomeUnknown();
                }

                var serialized = JsonSerializer.Serialize(new EvaluateSuccessContent(
                    "evaluate_success", result.InspectionContextId!, result.Result!, result.Type, result.VariablesReference));
                if (Encoding.UTF8.GetByteCount(serialized) > MaximumSerializedInspectionBytes)
                {
                    closeAfterLease = true;
                    return EvaluateOutcomeUnknown();
                }
                return SerializedResult(serialized, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return EvaluateOutcomeUnknown();
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async ValueTask<CallToolResult> SetVariableAsync(CallToolRequestParams request, CancellationToken cancellationToken)
        {
            if (!TryReadSetVariableArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(SetVariable);
            }
            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }
            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }
            var closeAfterLease = false;
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }
                using var operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, lease.AbortToken);
                var result = await session.SetVariableAsync(arguments.InspectionContextId, arguments.VariablesReference,
                    arguments.Name, arguments.Value, operation.Token).ConfigureAwait(false);
                switch (result.Outcome)
                {
                    case DapSetVariableOutcome.Unsupported:
                        return Error("dap_set_variable_unsupported", "DAP_SET_VARIABLE_UNSUPPORTED");
                    case DapSetVariableOutcome.Refused:
                        return Error("dap_set_variable_refused", "DAP_SET_VARIABLE_REFUSED");
                    case DapSetVariableOutcome.Failed:
                        return Error("dap_set_variable_failed", "DAP_SET_VARIABLE_FAILED");
                    case DapSetVariableOutcome.OutcomeUnknown:
                        closeAfterLease = true;
                        return SetVariableOutcomeUnknown();
                }
                return SerializedResult(result.SerializedContent!, isError: false);
            }
            catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresInspectionDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return SetVariableOutcomeUnknown();
            }
            finally
            {
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private static CallToolResult SetVariableOutcomeUnknown() =>
            Error("dap_set_variable_outcome_unknown", "DAP_SET_VARIABLE_OUTCOME_UNKNOWN");

        private static CallToolResult EvaluateOutcomeUnknown() =>
            Error("dap_evaluate_outcome_unknown", "DAP_EVALUATE_OUTCOME_UNKNOWN");

        private static CallToolResult InspectionProtocolError(bool scopes) => scopes
            ? Error("dap_scopes_protocol_error", "DAP_SCOPES_PROTOCOL_ERROR")
            : Error("dap_variables_protocol_error", "DAP_VARIABLES_PROTOCOL_ERROR");

        private ValueTask<CallToolResult> StepOverAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken) =>
            StepAsync(request, requestId, DapStepKind.Over, cancellationToken);

        private ValueTask<CallToolResult> StepIntoAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken) =>
            StepAsync(request, requestId, DapStepKind.Into, cancellationToken);

        private ValueTask<CallToolResult> StepOutAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken) =>
            StepAsync(request, requestId, DapStepKind.Out, cancellationToken);

        private async ValueTask<CallToolResult> StepAsync(
            CallToolRequestParams request,
            RequestId requestId,
            DapStepKind kind,
            CancellationToken cancellationToken,
            LegacyExecutionObservation? legacyStop = null, Action? onAcknowledged = null)
        {
            var tool = kind switch
            {
                DapStepKind.Over => StepOver,
                DapStepKind.Into => StepInto,
                DapStepKind.Out => StepOut,
                _ => throw new ArgumentOutOfRangeException(nameof(kind)),
            };
            if (!TryReadTargetedStepArguments(request.Arguments, kind == DapStepKind.Into, out var arguments))
            {
                return InvalidArguments(tool);
            }

            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            using var callerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            using var operation = CancellationTokenSource.CreateLinkedTokenSource(callerCancellation.Token, lease.AbortToken);
            _stepOverRequests.TryAdd(requestId, callerCancellation);
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                var stepOver = arguments.TargetId is { } target
                    ? await session.StepIntoTargetAsync(arguments.ThreadId, target, arguments.InspectionContextId!, operation.Token, onAcknowledged).ConfigureAwait(false)
                    : await session.StepForOptionalThreadAsync(arguments.ThreadId, kind, operation.Token, onAcknowledged).ConfigureAwait(false);
                legacyStop?.Progress?.FinishWaiting();
                if (stepOver.Outcome == DapStepOverOutcome.Unsupported)
                    return Error("dap_step_targets_unsupported", "DAP_STEP_TARGETS_UNSUPPORTED");
                if (stepOver.Outcome == DapStepOverOutcome.Refused)
                {
                    return kind switch
                    {
                        DapStepKind.Into => Error("dap_step_into_refused", "DAP_STEP_INTO_REFUSED"),
                        DapStepKind.Out => Error("dap_step_out_refused", "DAP_STEP_OUT_REFUSED"),
                        _ => Error("dap_step_over_refused", "DAP_STEP_OVER_REFUSED"),
                    };
                }

                if (stepOver.Outcome == DapStepOverOutcome.Succeeded)
                {
                    if (legacyStop is not null && stepOver.Stop is { } stopped)
                        await legacyStop.ReadAsync(session, stopped, slot.FrameSource, operation.Token, callerCancellation.Token).ConfigureAwait(false);
                    return Result(new StepOverSuccessContent(kind switch
                    {
                        DapStepKind.Into => "step_into_success",
                        DapStepKind.Out => "step_out_success",
                        _ => "step_over_success",
                    }, stepOver.ThreadId), isError: false);
                }

                closeAfterLease = true;
                if (stepOver.Outcome == DapStepOverOutcome.Terminal)
                {
                    return Result(new StepOverTerminalContent(kind switch
                    {
                        DapStepKind.Into => "step_into_terminal",
                        DapStepKind.Out => "step_out_terminal",
                        _ => "step_over_terminal",
                    }, stepOver.Terminal!, stepOver.ExitCode), isError: false);
                }

                if (stepOver.Outcome == DapStepOverOutcome.TimedOut)
                {
                    return Result(new StepOverTimedOutContent(kind switch
                    {
                        DapStepKind.Into => "step_into_timed_out",
                        DapStepKind.Out => "step_out_timed_out",
                        _ => "step_over_timed_out",
                    }, stepOver.ThreadId, 30), isError: false);
                }

                throw new InvalidOperationException("Unknown step outcome.");
            }
            catch (OperationCanceledException) when (callerCancellation.IsCancellationRequested)
            {
                closeAfterLease = session.RequiresStepOverDrain();
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return kind switch
                {
                    DapStepKind.Into => Error("dap_step_into_protocol_error", "DAP_STEP_INTO_PROTOCOL_ERROR"),
                    DapStepKind.Out => Error("dap_step_out_protocol_error", "DAP_STEP_OUT_PROTOCOL_ERROR"),
                    _ => Error("dap_step_over_protocol_error", "DAP_STEP_OVER_PROTOCOL_ERROR"),
                };
            }
            finally
            {
                _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, callerCancellation));
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async Task<bool> SettleLegacyContinueAdmissionAsync(NetCoreDbgSession session, LegacyTraceExecution execution, DapContinueResult result,
            TaskCompletionSource<bool>? pending, long pauseRevision)
        {
            await _legacyGate.WaitAsync().ConfigureAwait(false);
            try
            {
                var current = _legacySessionGeneration == execution.Generation
                    && ReferenceEquals(_legacyBreakpointObserverSession, session) && !_legacyStopping;
                if (pending is not null && ReferenceEquals(_legacyTraceResumePending, pending))
                {
                    if (current && pauseRevision == _legacyTracePauseRevision
                        && (result.Outcome is DapContinueOutcome.Stopped or DapContinueOutcome.Terminal
                            || result.Outcome == DapContinueOutcome.TimedOut && result.Acknowledged))
                        _legacyTracePauseVeto = false;
                    _legacyTraceResumePending = null;
                    pending.TrySetResult(true);
                }
                return current && _legacyTracepoints.Any(static point => point.Armed);
            }
            finally { _legacyGate.Release(); }
        }

        private async Task<(DapContinueResult Outcome, bool Unknown)> FollowLegacyTraceContinuesAsync(LegacyTraceExecution execution,
            NetCoreDbgSession session, DapContinueResult result, long started, CancellationToken operationToken)
        {
            var remaining = TimeSpan.FromSeconds(30) - Stopwatch.GetElapsedTime(started);
            if (remaining <= TimeSpan.Zero) return (result, false);
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(operationToken);
            deadline.CancelAfter(remaining);
            while (result is { Outcome: DapContinueOutcome.Stopped, Reason: "breakpoint", Stop: { ThreadId: not null } stop })
            {
                DapContinueResult? next;
                bool unknown;
                try
                {
                    (next, unknown) = await ProcessLegacyTraceAsync(execution.Generation, stop, deadline.Token, execution).ConfigureAwait(false);
                }
                catch (OperationCanceledException exception) when (!operationToken.IsCancellationRequested && deadline.IsCancellationRequested)
                {
                    if (session.RequiresInspectionDrain() || exception is DapContinueCanceledException { RequiresDrain: true })
                        return (result, true);
                    if (session.IsExecutionStopCurrent(stop)) return (result, false);
                    return (new DapContinueResult(DapContinueOutcome.TimedOut, stop.ThreadId, Acknowledged: true), false);
                }
                if (unknown) return (result, true);
                if (next is { Outcome: not DapContinueOutcome.Refused })
                {
                    result = next;
                    continue;
                }
                if (session.IsExecutionStopCurrent(stop)) return (result, false);
                return (DapContinueResult.Refused, false);
            }
            return (result, false);
        }

        private async ValueTask<CallToolResult> ContinueAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken,
            LegacyExecutionObservation? legacyStop = null,
            TaskCompletionSource<bool>? pendingResume = null,
            long pauseRevision = 0, Action? onAcknowledged = null, LegacyTraceExecution? legacyExecution = null)
        {
            if (!TryReadContinueArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(ContinueExecution);
            }

            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            using var callerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            using var operation = CancellationTokenSource.CreateLinkedTokenSource(callerCancellation.Token, lease.AbortToken);
            _stepOverRequests.TryAdd(requestId, callerCancellation);
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                var started = Stopwatch.GetTimestamp();
                var continued = await session.ContinueForOptionalThreadAsync(arguments.ThreadId, operation.Token,
                    legacyExecution: legacyExecution, onAcknowledged: onAcknowledged).ConfigureAwait(false);
                closeAfterLease = continued.RequiresDrain;
                if (legacyExecution is { } admitted)
                {
                    var classifyTrace = await SettleLegacyContinueAdmissionAsync(session, admitted, continued, pendingResume, pauseRevision).ConfigureAwait(false);
                    if (classifyTrace && continued is { Reason: "breakpoint", Stop: not null })
                    {
                        var result = await FollowLegacyTraceContinuesAsync(admitted, session, continued, started,
                            operation.Token).ConfigureAwait(false);
                        if (result.Unknown)
                        {
                            closeAfterLease = true;
                            operation.Token.ThrowIfCancellationRequested();
                            return Error("dap_continue_protocol_error", "DAP_CONTINUE_PROTOCOL_ERROR");
                        }
                        continued = result.Outcome;
                        closeAfterLease = continued.RequiresDrain;
                    }
                }
                legacyStop?.Progress?.FinishWaiting();
                if (legacyStop is not null && continued.Stop is { } stopped)
                    await legacyStop.ReadAsync(session, stopped, slot.FrameSource, operation.Token, callerCancellation.Token).ConfigureAwait(false);
                return continued.Outcome switch
                {
                    DapContinueOutcome.Refused => Error("dap_continue_refused", "DAP_CONTINUE_REFUSED"),
                    DapContinueOutcome.Stopped => Result(new ContinueStoppedContent(
                        "continue_stopped", continued.Reason!, continued.ThreadId, continued.AllThreadsStopped), isError: false),
                    DapContinueOutcome.Terminal => Result(new ContinueTerminalContent(
                        "continue_terminal", continued.Terminal!, continued.ExitCode), isError: false),
                    DapContinueOutcome.TimedOut => Result(new ContinueTimedOutContent(
                        "continue_timed_out", continued.ThreadId!.Value, 30, continued.Acknowledged), isError: false),
                    _ => throw new InvalidOperationException("Unknown continue outcome."),
                };
            }
            catch (DapContinueCanceledException exception) when (callerCancellation.IsCancellationRequested)
            {
                closeAfterLease = exception.RequiresDrain;
                throw;
            }
            catch (OperationCanceledException) when (callerCancellation.IsCancellationRequested)
            {
                closeAfterLease |= session.RequiresInspectionDrain();
                throw;
            }
            catch (OperationCanceledException) when (lease.AbortToken.IsCancellationRequested)
            {
                // The owner has retired this session; this is not a DAP protocol failure.
                return NotFound();
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_continue_protocol_error", "DAP_CONTINUE_PROTOCOL_ERROR");
            }
            finally
            {
                _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, callerCancellation));
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private static async Task DrainAfterUncertainOperationAsync(SessionSlot slot)
        {
            try
            {
                var cleanup = slot.CloseAndDrainAsync();
                if (!slot.IsAttached)
                {
                    await cleanup.ConfigureAwait(false);
                    return;
                }
                // Attached cleanup retains the slot until the independent target exits. An MCP
                // error must not wait for, or terminate, that target to report an unknown result.
                try { await cleanup.WaitAsync(StopTimeout).ConfigureAwait(false); }
                catch (TimeoutException)
                {
                    _ = cleanup.ContinueWith(static task => { _ = task.Exception; }, CancellationToken.None,
                        TaskContinuationOptions.OnlyOnFaulted | TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
                }
            }
            catch (Exception) { }
        }

        private async ValueTask<CallToolResult> PauseAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken)
        {
            if (!TryReadPauseArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(PauseExecution);
            }

            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            using var callerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            using var operation = CancellationTokenSource.CreateLinkedTokenSource(callerCancellation.Token, lease.AbortToken);
            _stepOverRequests.TryAdd(requestId, callerCancellation);
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                var paused = await session.PauseAsync(arguments.ThreadId, operation.Token).ConfigureAwait(false);
                closeAfterLease = paused.RequiresDrain;
                return paused.Outcome switch
                {
                    DapPauseOutcome.Acknowledged => Result(new PauseAcknowledgedContent(
                        "pause_acknowledged", paused.ThreadId!.Value), isError: false),
                    DapPauseOutcome.Terminal => Result(new PauseTerminalContent(
                        "pause_terminal", paused.Terminal!, paused.ExitCode), isError: false),
                    DapPauseOutcome.Refused => Error("dap_pause_refused", "DAP_PAUSE_REFUSED"),
                    DapPauseOutcome.NoThreads => Error("dap_pause_no_threads", "DAP_PAUSE_NO_THREADS"),
                    DapPauseOutcome.TimedOut => Error("dap_pause_timeout", "DAP_PAUSE_TIMEOUT"),
                    DapPauseOutcome.ProtocolError => Error("dap_pause_protocol_error", "DAP_PAUSE_PROTOCOL_ERROR"),
                    _ => throw new InvalidOperationException("Unknown pause outcome."),
                };
            }
            catch (DapPauseCanceledException exception)
            {
                closeAfterLease = exception.RequiresDrain;
                if (!callerCancellation.IsCancellationRequested && lease.AbortToken.IsCancellationRequested)
                {
                    return NotFound();
                }
                throw;
            }
            catch (OperationCanceledException) when (callerCancellation.IsCancellationRequested)
            {
                throw;
            }
            catch (OperationCanceledException) when (lease.AbortToken.IsCancellationRequested)
            {
                return NotFound();
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_pause_protocol_error", "DAP_PAUSE_PROTOCOL_ERROR");
            }
            finally
            {
                _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, callerCancellation));
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async ValueTask<CallToolResult> ConfigureExceptionsAsync(
            CallToolRequestParams request, RequestId requestId, CancellationToken cancellationToken)
        {
            if (!TryReadExceptionFilterArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(ConfigureExceptions);
            }
            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                return NotFound();
            }
            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }
            var closeAfterLease = false;
            using var callerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            using var operation = CancellationTokenSource.CreateLinkedTokenSource(callerCancellation.Token, lease.AbortToken);
            _stepOverRequests.TryAdd(requestId, callerCancellation);
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }
                var updated = await session.ConfigureExceptionsAsync(arguments.Filters, operation.Token).ConfigureAwait(false);
                closeAfterLease = updated.RequiresDrain;
                return updated.Outcome switch
                {
                    DapBreakpointUpdateOutcome.Unsupported => Error("dap_exception_filters_unsupported", "DAP_EXCEPTION_FILTERS_UNSUPPORTED"),
                    DapBreakpointUpdateOutcome.Refused => Error("dap_exception_filters_refused", "DAP_EXCEPTION_FILTERS_REFUSED"),
                    DapBreakpointUpdateOutcome.Acknowledged => Result(new ExceptionFiltersAcknowledgedContent(
                        "exception_filters_acknowledged", arguments.Filters,
                        updated.ExceptionVerification?.Select(static verified => new ExceptionFilterVerification(verified)).ToArray()), isError: false),
                    _ => throw new InvalidOperationException("Unknown exception filter update outcome."),
                };
            }
            catch (DapBreakpointCanceledException exception) when (callerCancellation.IsCancellationRequested)
            {
                closeAfterLease = exception.RequiresDrain;
                throw;
            }
            catch (OperationCanceledException) when (callerCancellation.IsCancellationRequested)
            {
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_exception_filters_protocol_error", "DAP_EXCEPTION_FILTERS_PROTOCOL_ERROR");
            }
            finally
            {
                _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, callerCancellation));
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async Task<DapBreakpointUpdateResult?> UpdateFunctionBreakpointsAsync(string sessionId, LegacyFunctionBreakpoint[] functions, RequestId requestId, CancellationToken cancellationToken)
        {
            if (!_sessions.TryGetValue(sessionId, out var session) || !_slots.TryGetValue(sessionId, out var slot)) return null;
            var lease = slot.TryAcquire();
            if (lease is null) return null;
            var closeAfterLease = false;
            using var caller = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            using var operation = CancellationTokenSource.CreateLinkedTokenSource(caller.Token, lease.AbortToken);
            _stepOverRequests.TryAdd(requestId, caller);
            try
            {
                if (!_isUsable(session)) { closeAfterLease = true; return null; }
                var result = await session.ReplaceFunctionBreakpointsAsync(functions, operation.Token).ConfigureAwait(false);
                closeAfterLease = result.RequiresDrain;
                return result;
            }
            catch (DapBreakpointCanceledException exception) when (caller.IsCancellationRequested)
            {
                closeAfterLease = exception.RequiresDrain;
                throw;
            }
            catch (OperationCanceledException) when (caller.IsCancellationRequested) { throw; }
            catch (Exception) { closeAfterLease = true; return null; }
            finally
            {
                _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, caller));
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private ValueTask<CallToolResult> AddBreakpointAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken) =>
            UpdateBreakpointAsync(request, requestId, cancellationToken, remove: false);

        private ValueTask<CallToolResult> RemoveBreakpointAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken) =>
            UpdateBreakpointAsync(request, requestId, cancellationToken, remove: true);

        private async ValueTask<CallToolResult> UpdateBreakpointAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken,
            bool remove,
            LegacyRequestedLine[]? replacementLines = null)
        {
            if (!TryReadBreakpointArguments(request.Arguments, out var arguments))
            {
                return InvalidArguments(remove ? RemoveBreakpoint : AddBreakpoint);
            }

            if (!_sessions.TryGetValue(arguments.SessionId, out var session)
                || !_slots.TryGetValue(arguments.SessionId, out var slot))
            {
                await RemoveNativeSceneBindingAsync(arguments.SessionId).ConfigureAwait(false);
                return NotFound();
            }

            var lease = slot.TryAcquire();
            if (lease is null)
            {
                return NotFound();
            }

            var closeAfterLease = false;
            using var callerCancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            using var operation = CancellationTokenSource.CreateLinkedTokenSource(callerCancellation.Token, lease.AbortToken);
            _stepOverRequests.TryAdd(requestId, callerCancellation);
            try
            {
                if (!_isUsable(session))
                {
                    closeAfterLease = true;
                    return NotFound();
                }

                if (!TryNormalizeBreakpointSource(arguments.File, out var file, requireExistingFile: !remove))
                {
                    return Error("breakpoint_source_unavailable", "BREAKPOINT_SOURCE_UNAVAILABLE");
                }

                var updated = replacementLines is not null
                    ? await session.ReplaceBreakpointsAsync(file, arguments.Line, remove, replacementLines, operation.Token).ConfigureAwait(false)
                    : remove
                        ? await session.RemoveBreakpointAsync(file, arguments.Line, operation.Token).ConfigureAwait(false)
                        : await session.AddBreakpointAsync(file, arguments.Line, operation.Token).ConfigureAwait(false);
                closeAfterLease = updated.RequiresDrain;
                return updated.Outcome switch
                {
                    DapBreakpointUpdateOutcome.Added => Result(new BreakpointAddedContent(
                        "breakpoint_added", file, arguments.Line, updated.Verified, updated.ActualLine), isError: false),
                    DapBreakpointUpdateOutcome.Removed or DapBreakpointUpdateOutcome.NotFound => Result(new BreakpointRemovedContent(
                        "breakpoint_removed", file, arguments.Line, updated.Outcome == DapBreakpointUpdateOutcome.Removed), isError: false),
                    DapBreakpointUpdateOutcome.Refused => Error("dap_set_breakpoints_refused", "DAP_SET_BREAKPOINTS_REFUSED"),
                    DapBreakpointUpdateOutcome.Unsupported => Error("dap_breakpoint_options_unsupported", "DAP_BREAKPOINT_OPTIONS_UNSUPPORTED"),
                    DapBreakpointUpdateOutcome.LimitReached => Error("breakpoint_limit_reached", "BREAKPOINT_LIMIT_REACHED"),
                    DapBreakpointUpdateOutcome.Unavailable => Error("breakpoint_session_unavailable", "BREAKPOINT_SESSION_UNAVAILABLE"),
                    _ => throw new InvalidOperationException("Unknown breakpoint update outcome."),
                };
            }
            catch (DapBreakpointCanceledException exception) when (callerCancellation.IsCancellationRequested)
            {
                closeAfterLease = exception.RequiresDrain;
                throw;
            }
            catch (OperationCanceledException) when (callerCancellation.IsCancellationRequested)
            {
                throw;
            }
            catch (Exception)
            {
                closeAfterLease = true;
                return Error("dap_set_breakpoints_protocol_error", "DAP_SET_BREAKPOINTS_PROTOCOL_ERROR");
            }
            finally
            {
                _stepOverRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, callerCancellation));
                lease.Dispose();
                if (closeAfterLease) await DrainAfterUncertainOperationAsync(slot).ConfigureAwait(false);
            }
        }

        private async ValueTask<CallToolResult> UiInvokeAsync(
            CallToolRequestParams request,
            RequestId requestId,
            CancellationToken cancellationToken)
        {
            if (request.Arguments is not { Count: >= 2 and <= 3 } arguments ||
                arguments.Keys.Any(key => key is not ("debugSessionId" or "automationId" or "expectedTarget")) ||
                !arguments.TryGetValue("debugSessionId", out var sessionValue) || sessionValue.ValueKind != JsonValueKind.String ||
                string.IsNullOrWhiteSpace(sessionValue.GetString()) ||
                !arguments.TryGetValue("automationId", out var automationIdValue) || automationIdValue.ValueKind != JsonValueKind.String ||
                automationIdValue.GetString() is not { } automationId || !IsValidUiInvokeAutomationId(automationId))
            {
                return InvalidArguments(UiInvoke);
            }
            JsonObject? expectedTarget = null;
            if (arguments.TryGetValue("expectedTarget", out var expectedValue) &&
                (!NativeUiDiscoveryContract.TryReadExpectation(expectedValue, out expectedTarget) ||
                 JsonSerializer.SerializeToUtf8Bytes(arguments).Length > NativeUiDiscoveryContract.MaximumRequestBytes))
                return InvalidArguments(UiInvoke);

            var sessionId = sessionValue.GetString()!;
            var binding = await ResolveNativeSceneBindingAsync(sessionId).ConfigureAwait(false);
            if (binding is null || !_sessions.TryGetValue(sessionId, out var session))
                return NotFound();

            using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            _uiInvokeRequests.TryAdd(requestId, cancellation);
            try
            {
                var payload = await binding.InvokeAsync(
                    automationId,
                    () => _sessions.TryGetValue(sessionId, out var current) && ReferenceEquals(current, session) &&
                          _nativeSceneBindings.TryGetValue(sessionId, out var currentBinding) && ReferenceEquals(currentBinding, binding) &&
                          _slots.ContainsKey(sessionId),
                    cancellation.Token, expectedTarget).ConfigureAwait(false);
                return Result(payload, isError: payload["kind"]?.GetValue<string>() != "ui_invoke_success");
            }
            finally
            {
                _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancellation));
            }
        }

        private async ValueTask<CallToolResult> UiInvokeObservedAsync(
            CallToolRequestParams request, RequestId requestId, CancellationToken cancellationToken)
        {
            if (!TryReadObservedInvokeArguments(request.Arguments, out var sessionId, out var automationId, out var target))
                return InvalidArguments(UiInvokeObserved);

            var binding = await ResolveNativeSceneBindingAsync(sessionId).ConfigureAwait(false);
            if (binding is null || !_sessions.TryGetValue(sessionId, out var session))
                return NotFound();

            using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            _uiInvokeRequests.TryAdd(requestId, cancellation);
            try
            {
                var payload = await binding.InvokeAsync(
                    automationId,
                    () => _sessions.TryGetValue(sessionId, out var current) && ReferenceEquals(current, session) &&
                          _nativeSceneBindings.TryGetValue(sessionId, out var currentBinding) && ReferenceEquals(currentBinding, binding) &&
                          _slots.ContainsKey(sessionId),
                    cancellation.Token, target, observed: true).ConfigureAwait(false);
                return Result(payload, isError: NativeUiDiscoveryContract.Text(payload, "kind") != "ui_invoke_observed_success");
            }
            finally
            {
                _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancellation));
            }
        }

        private static bool TryReadObservedInvokeArguments(
            IDictionary<string, JsonElement>? arguments, out string sessionId, out string automationId, out JsonObject target)
        {
            sessionId = automationId = string.Empty;
            target = null!;
            try
            {
                if (arguments is not { Count: 3 } ||
                    arguments.Keys.Any(key => key is not ("debugSessionId" or "target" or "expectedAutomationId")) ||
                    !arguments.TryGetValue("debugSessionId", out var sessionValue) || sessionValue.ValueKind != JsonValueKind.String ||
                    !IsValidObservedText(sessionValue.GetString(), NativeUiDiscoveryContract.MaximumRequestBytes) ||
                    !arguments.TryGetValue("expectedAutomationId", out var idValue) || idValue.ValueKind != JsonValueKind.String ||
                    !IsValidObservedText(idValue.GetString(), 256) ||
                    JsonSerializer.SerializeToUtf8Bytes(arguments).Length > NativeUiDiscoveryContract.MaximumRequestBytes ||
                    !arguments.TryGetValue("target", out var targetValue) ||
                    !NativeUiDiscoveryContract.TryReadExpectation(targetValue, out var expectation) || expectation is null ||
                    !IsValidObservedText(NativeUiDiscoveryContract.Text(expectation, "processIdentity"), NativeUiDiscoveryContract.MaximumRequestBytes) ||
                    !IsValidObservedText(NativeUiDiscoveryContract.Text(expectation, "hwnd"), NativeUiDiscoveryContract.MaximumRequestBytes))
                    return false;

                sessionId = sessionValue.GetString()!;
                automationId = idValue.GetString()!;
                target = expectation;
                return true;
            }
            catch (Exception exception) when (exception is ArgumentException or InvalidOperationException or JsonException)
            {
                return false;
            }
        }

        private static bool IsValidObservedText(string? text, int maximumCodePoints)
        {
            if (string.IsNullOrWhiteSpace(text) || text.Length > maximumCodePoints * 2)
                return false;
            var codePoints = 0;
            for (var index = 0; index < text.Length; index++)
            {
                if (char.IsSurrogate(text[index]) &&
                    (!char.IsHighSurrogate(text[index]) || ++index >= text.Length || !char.IsLowSurrogate(text[index])))
                    return false;
                if (++codePoints > maximumCodePoints)
                    return false;
            }
            return true;
        }

        private async ValueTask<CallToolResult> UiGetWindowTreeAsync(
            CallToolRequestParams request, RequestId requestId, CancellationToken cancellationToken)
        {
            var maxDepth = 3;
            var maxChildren = 50;
            if (request.Arguments is not { Count: >= 1 and <= 3 } arguments ||
                arguments.Keys.Any(key => key is not ("debugSessionId" or "maxDepth" or "maxChildren")) ||
                !arguments.TryGetValue("debugSessionId", out var sessionValue) || sessionValue.ValueKind != JsonValueKind.String ||
                (sessionValue.GetString() is not { Length: <= NativeUiDiscoveryContract.MaximumRequestBytes } sessionText ||
                 string.IsNullOrWhiteSpace(sessionText)) ||
                (arguments.TryGetValue("maxDepth", out var depth) &&
                    (depth.ValueKind != JsonValueKind.Number || !depth.TryGetInt32(out maxDepth) || maxDepth is < 0 or > 32)) ||
                (arguments.TryGetValue("maxChildren", out var children) &&
                    (children.ValueKind != JsonValueKind.Number || !children.TryGetInt32(out maxChildren) || maxChildren is < 1 or > 256)) ||
                JsonSerializer.SerializeToUtf8Bytes(arguments).Length > NativeUiDiscoveryContract.MaximumRequestBytes)
                return InvalidArguments(UiGetWindowTree);

            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, deadline.Token);
            _uiInvokeRequests.TryAdd(requestId, cancellation);
            try
            {
                var sessionId = sessionValue.GetString()!;
                var binding = await ResolveNativeSceneBindingAsync(sessionId).ConfigureAwait(false);
                if (binding is null || !_sessions.TryGetValue(sessionId, out var session))
                    return NotFound();
                bool Current() => _sessions.TryGetValue(sessionId, out var current) && ReferenceEquals(current, session) &&
                    _nativeSceneBindings.TryGetValue(sessionId, out var currentBinding) && ReferenceEquals(currentBinding, binding) &&
                    _slots.ContainsKey(sessionId);
                var payload = await binding.ObserveWindowTreeAsync(maxDepth, maxChildren, Current, cancellation.Token).ConfigureAwait(false);
                if (NativeUiDiscoveryContract.Text(payload, "code") != "UI_DISCOVERY_CLEANUP_UNCONFIRMED")
                {
                    if (deadline.IsCancellationRequested && !cancellationToken.IsCancellationRequested)
                        payload = NativeUiDiscoveryResult.Error("UI_DISCOVERY_TIMEOUT");
                    else if (cancellation.IsCancellationRequested)
                        payload = NativeUiDiscoveryResult.Error("UI_DISCOVERY_CANCELLED");
                    else if (NativeUiDiscoveryContract.Text(payload, "kind") == "ui_window_tree" && !Current())
                        payload = NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
                }
                var result = Result(payload, isError: NativeUiDiscoveryContract.Text(payload, "kind") != "ui_window_tree");
                return JsonSerializer.SerializeToUtf8Bytes(result).Length <= NativeUiDiscoveryContract.MaximumResultBytes
                    ? result : Result(NativeUiDiscoveryResult.Error("UI_DISCOVERY_LIMIT_EXCEEDED"), isError: true);
            }
            finally
            {
                _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancellation));
            }
        }

        private static bool IsValidUiInvokeAutomationId(string automationId)
        {
            if (string.IsNullOrWhiteSpace(automationId))
                return false;
            if (automationId.Length <= 256)
                return true;

            var length = 0;
            foreach (var _ in automationId.EnumerateRunes())
            {
                if (++length > 256)
                    return false;
            }
            return true;
        }

        private async ValueTask<CallToolResult> StopAsync(
            CallToolRequestParams request,
            CancellationToken cancellationToken)
        {
            if (!TryReadSessionId(request.Arguments, out var sessionId, out var hasSessionId))
            {
                return InvalidArguments(StopDebug);
            }

            if (!hasSessionId)
            {
                return NotFound();
            }

            OutputLifetime? retainedOutput;
            Task? close = null;
            lock (_lifetimeGate)
            {
                if (_shutdownRequested)
                {
                    return NotFound();
                }

                _outputs.TryGetValue(sessionId!, out retainedOutput);
                if (retainedOutput is null && _ownedSlots.ContainsKey(sessionId!))
                {
                    return NotFound();
                }

                if (retainedOutput is not null && _ownedSlots.TryGetValue(sessionId!, out var ownership))
                {
                    // The same slot owns each cleanup attempt; a retry never repeats a completed stop.
                    close = ownership.Slot.CloseAndDrainAsync();
                    _ = CompleteRetirementAsync(sessionId!, ownership.Session, ownership.Slot, retainedOutput, close);
                }
            }

            if (retainedOutput is not null)
            {
                try
                {
                    if (close is not null) await close.WaitAsync(cancellationToken).ConfigureAwait(false);
                    var state = await retainedOutput.Cleanup.Task.WaitAsync(cancellationToken).ConfigureAwait(false);
                    lock (_lifetimeGate)
                        if (_outputs.TryGetValue(sessionId!, out var current) && ReferenceEquals(current, retainedOutput))
                            _outputs.Remove(sessionId!);
                    return StopSuccess(state);
                }
                catch (SessionCleanupUnconfirmedException)
                {
                    cancellationToken.ThrowIfCancellationRequested();
                    return Error("debug_session_cleanup_unconfirmed", "DEBUG_SESSION_CLEANUP_UNCONFIRMED");
                }
                catch (Exception) when (!cancellationToken.IsCancellationRequested)
                {
                    lock (_lifetimeGate)
                        if (_outputs.TryGetValue(sessionId!, out var current) && ReferenceEquals(current, retainedOutput))
                            _outputs.Remove(sessionId!);
                    return NotFound();
                }
            }

            if (!_sessions.TryRemove(sessionId!, out var session))
            {
                await RemoveNativeSceneBindingAsync(sessionId!).ConfigureAwait(false);
                return NotFound();
            }

            _slots.TryRemove(sessionId!, out var slot);
            await RemoveNativeSceneBindingAsync(sessionId!).ConfigureAwait(false);
            if (slot is not null)
            {
                try
                {
                    await slot.CloseAndDrainAsync().WaitAsync(cancellationToken).ConfigureAwait(false);
                    return StopSuccess(session.State);
                }
                catch (Exception) when (!cancellationToken.IsCancellationRequested)
                {
                    return NotFound();
                }
            }

            try
            {
                await session.StopAsync(cancellationToken).ConfigureAwait(false);
                return StopSuccess(session.State);
            }
            catch (Exception) when (!cancellationToken.IsCancellationRequested)
            {
                return NotFound();
            }
        }

        public ValueTask DisposeAsync() => DisposeAsync(CancellationToken.None);

        public ValueTask DisposeAsync(CancellationToken cancellationToken)
        {
            SessionSlot[] slots;
            KeyValuePair<string, (SessionSlot Slot, OutputLifetime Output, NetCoreDbgSession Session)>[] owned;
            Task<DapSessionState>[] outputCleanup;
            Task startsDrained;
            TaskCompletionSource<bool> completion;
            CancellationToken shutdownToken;
            bool cancelProvision;
            lock (_lifetimeGate)
            {
                _shutdownRequested = true;
                RegisterStartShutdownCancellation(cancellationToken);
                if (_shutdownTask is { IsFaulted: true } previous && previous.Exception?.InnerException is SessionCleanupUnconfirmedException)
                    _shutdownTask = null;
                if (_shutdownTask is not null)
                {
                    return new ValueTask(_shutdownTask);
                }

                owned = _ownedSlots.ToArray();
                slots = owned.Select(static ownership => ownership.Value.Slot)
                    .Concat(_slots.Values).Distinct().ToArray();
                outputCleanup = _ownedSlots.Values.Select(static ownership => ownership.Output)
                    .Concat(_outputs.Values).Distinct().Select(static output => output.Cleanup.Task).ToArray();
                _outputs.Clear();
                startsDrained = _starts == 0
                    ? Task.CompletedTask
                    : (_startsDrained ??= new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously)).Task;
                completion = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                _shutdownTask = completion.Task;
                cancelProvision = !_startShutdownDisposed;
                shutdownToken = _startShutdownDisposed ? cancellationToken : _startShutdown.Token;
            }
            var heldCleanup = RetireLegacyWpfScope(out var heldWarning, force: true);
            var provisionCancellation = cancelProvision ? _provisionShutdown.CancelAsync() : Task.CompletedTask;

            var closes = slots.ToDictionary(static slot => slot, slot => slot.CloseAndDrainAsync(shutdownToken));
            foreach (var entry in owned)
                _ = CompleteRetirementAsync(entry.Key, entry.Value.Session, entry.Value.Slot, entry.Value.Output, closes[entry.Value.Slot]);
            var heldCleanupError = heldWarning ?? (heldCleanup is null ? null : $"Held modifier cleanup is unconfirmed: {heldCleanup.Message}");
            var smokeCleanup = Task.WhenAll(_legacySmoke.CloseAsync(shutdownToken), CloseProviderTextAsync(), heldCleanupError is null
                ? Task.CompletedTask : Task.FromException(new InvalidOperationException(heldCleanupError)));
            _ = DisposeCoreAsync(closes.Values, outputCleanup, startsDrained, smokeCleanup, provisionCancellation, shutdownToken, completion);
            return new ValueTask(completion.Task);
        }

        private async Task DisposeCoreAsync(
            IEnumerable<Task> closes,
            Task<DapSessionState>[] outputCleanup,
            Task startsDrained,
            Task smokeCleanup,
            Task provisionCancellation,
            CancellationToken cancellationToken,
            TaskCompletionSource<bool> completion)
        {
            Exception? failure = null;
            try
            {
                try
                {
                    await Task.WhenAll(closes.Append(startsDrained).Append(smokeCleanup).Append(provisionCancellation)).ConfigureAwait(false);
                    await Task.WhenAll(outputCleanup).ConfigureAwait(false);
                }
                finally
                {
                    // Starts admitted before shutdown finish their own unpublished cleanup.
                    await startsDrained.ConfigureAwait(false);
                    KeyValuePair<string, NetCoreDbgSession>[] sessions;
                    KeyValuePair<string, NativeSceneSessionBinding>[] bindings;
                    lock (_lifetimeGate)
                    {
                        sessions = _sessions.Where(item => !_ownedSlots.ContainsKey(item.Key)).ToArray();
                        bindings = _nativeSceneBindings.Where(item => !_ownedSlots.ContainsKey(item.Key)).ToArray();
                        foreach (var item in sessions) _sessions.TryRemove(item);
                        foreach (var item in bindings) _nativeSceneBindings.TryRemove(item);
                    }
                    try
                    {
                        await Task.WhenAll(bindings.Select(static binding => binding.Value.DisposeAsync().AsTask())).ConfigureAwait(false);
                    }
                    finally
                    {
                        await Task.WhenAll(sessions.Select(session => DisposeRemovedSessionAsync(session.Value, cancellationToken))).ConfigureAwait(false);
                    }
                }
            }
            catch (Exception exception)
            {
                failure = exception;
            }

            NetCoreDbgSession[] failedStartOwners;
            lock (_lifetimeGate) failedStartOwners = _failedStartOwners.ToArray();
            List<Exception>? retryFailures = null;
            foreach (var owner in failedStartOwners)
            {
                try
                {
                    await owner.StopForOwnerAsync(CancellationToken.None).ConfigureAwait(false);
                    lock (_lifetimeGate) { _failedStartOwners.Remove(owner); _failedStartAuthorities.Remove(owner); }
                }
                catch (Exception retryFailure)
                {
                    (retryFailures ??= []).Add(retryFailure);
                }
            }
            NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchOwner[] failedLaunchOwners;
            lock (_lifetimeGate) failedLaunchOwners = _failedLaunchOwners.ToArray();
            foreach (var owner in failedLaunchOwners)
            {
                try
                {
                    await Task.Run(owner.Cleanup).ConfigureAwait(false);
                    lock (_lifetimeGate) { _failedLaunchOwners.Remove(owner); _failedLaunchAuthorities.Remove(owner); }
                }
                catch (Exception retryFailure)
                {
                    (retryFailures ??= []).Add(retryFailure);
                }
            }
            NetCoreDbgSession.FailedConstructedLaunchOwner[] failedConstructed;
            PendingStartupResource[] failedStages;
            lock (_lifetimeGate)
            {
                failedConstructed = _failedConstructedOwners.ToArray();
                failedStages = _failedStartupResources.ToArray();
            }
            foreach (var owner in failedConstructed)
            {
                try
                {
                    await owner.CleanupAsync().ConfigureAwait(false);
                    lock (_lifetimeGate) { _failedConstructedOwners.Remove(owner); _failedConstructedAuthorities.Remove(owner); }
                }
                catch (Exception retryFailure) { (retryFailures ??= []).Add(retryFailure); }
            }
            foreach (var owner in failedStages)
            {
                try
                {
                    await owner.CleanupAsync().ConfigureAwait(false);
                    lock (_lifetimeGate) { _failedStartupResources.Remove(owner); _failedStartupResourceAuthorities.Remove(owner); }
                }
                catch (Exception retryFailure) { (retryFailures ??= []).Add(retryFailure); }
            }
            if (retryFailures is not null)
            {
                if (failure is not null)
                {
                    retryFailures.Insert(0, failure);
                    if (failure is not OperationCanceledException and not SessionCleanupUnconfirmedException) RecordStartCleanupFailure(failure);
                }
                lock (_lifetimeGate)
                {
                    if (_startCleanupFailure is { } recorded && !ReferenceEquals(recorded, failure))
                        retryFailures.Insert(0, recorded);
                }
                failure = new SessionCleanupUnconfirmedException(new AggregateException(retryFailures));
            }

            DisposeStartShutdownCancellation(out var startCleanupFailure, out var shutdownCancellation);
            if (failure is null or OperationCanceledException)
            {
                // Cleanup failure must not be hidden by the shutdown cancellation
                // that requested it. All owners have finished before publishing either.
                failure = startCleanupFailure ?? failure;
            }

            if (failure is OperationCanceledException cancelled)
            {
                completion.TrySetCanceled(shutdownCancellation.IsCancellationRequested ? shutdownCancellation : cancelled.CancellationToken);
            }
            else if (failure is not null)
            {
                completion.TrySetException(failure);
            }
            else if (shutdownCancellation.IsCancellationRequested)
            {
                completion.TrySetCanceled(shutdownCancellation);
            }
            else
            {
                completion.TrySetResult(true);
            }
        }

        private void RegisterStartShutdownCancellation(CancellationToken cancellationToken)
        {
            // The caller holds _lifetimeGate, as for publication and start admission.
            if (_startShutdownDisposed || !cancellationToken.CanBeCanceled)
            {
                return;
            }

            var registrations = _startShutdownRegistrations ??= new();
            foreach (var existing in registrations)
            {
                if (existing.Token == cancellationToken)
                {
                    return;
                }
            }

            var registration = cancellationToken.Register(
                static source => ((CancellationTokenSource)source!).Cancel(), _startShutdown);
            registrations.Add((cancellationToken, registration));
        }

        private void DisposeStartShutdownCancellation(out Exception? startCleanupFailure, out CancellationToken shutdownCancellation)
        {
            List<(CancellationToken Token, CancellationTokenRegistration Registration)>? registrations;
            bool disposeShutdown;
            lock (_lifetimeGate)
            {
                disposeShutdown = !_startShutdownDisposed;
                _startShutdownDisposed = true;
                startCleanupFailure = _startCleanupFailure;
                registrations = _startShutdownRegistrations;
                _startShutdownRegistrations = null;
            }

            try
            {
                // Callbacks can finish starts and re-enter _lifetimeGate.
                if (registrations is not null)
                {
                    foreach (var registration in registrations)
                    {
                        registration.Registration.Dispose();
                    }
                }
            }
            finally
            {
                if (disposeShutdown)
                {
                    _startShutdown.Dispose();
                    _provisionShutdown.Dispose();
                }
            }

            shutdownCancellation = default;
            if (registrations is not null)
            {
                foreach (var registration in registrations)
                {
                    if (registration.Token.IsCancellationRequested)
                    {
                        shutdownCancellation = registration.Token;
                        break;
                    }
                }
            }
        }

        private void OnRetirementRequested(string token, NetCoreDbgSession session)
        {
            if (_sessions.TryGetValue(token, out var registeredSession)
                && ReferenceEquals(session, registeredSession)
                && _slots.TryGetValue(token, out var slot))
            {
                _ = ObserveCloseAsync(slot);
            }
        }
        internal void CancelStepOver(RequestId requestId)
        {
            if (_stepOverRequests.TryGetValue(requestId, out var cancellation))
            {
                try
                {
                    cancellation.Cancel();
                }
                catch (ObjectDisposedException)
                {
                }
            }
        }



        internal void CancelUiInvoke(RequestId requestId)
        {
            if (_uiInvokeRequests.TryGetValue(requestId, out var cancellation))
            {
                try
                {
                    cancellation.Cancel();
                }
                catch (ObjectDisposedException)
                {
                }
            }
        }

        private static async Task ObserveCloseAsync(SessionSlot slot)
        {
            try
            {
                await slot.CloseAndDrainAsync().ConfigureAwait(false);
            }
            catch (Exception)
            {
            }
        }

        private void RemoveSlot(
            string token,
            NetCoreDbgSession session,
            NativeSceneSessionBinding binding,
            SessionSlot slot,
            OutputLifetime output)
        {
            lock (_lifetimeGate)
            {
                var state = session.State;
                if (state.Event is "exited" or "terminated") output.RetirementState = state;
                if (slot.IsAttached && _ownedSlots.TryGetValue(token, out var owner) && ReferenceEquals(owner.Slot, slot))
                    _ownedSlots.Remove(token);
                _slots.TryRemove(new KeyValuePair<string, SessionSlot>(token, slot));
                _sessions.TryRemove(new KeyValuePair<string, NetCoreDbgSession>(token, session));
                _nativeSceneBindings.TryRemove(new KeyValuePair<string, NativeSceneSessionBinding>(token, binding));
            }

            _ = CompleteRetirementAsync(token, session, slot, output);
            binding.RetireUiInvoke();
        }

        private async Task CompleteRetirementAsync(
            string token,
            NetCoreDbgSession session,
            SessionSlot slot,
            OutputLifetime output,
            Task? close = null)
        {
            DapSessionState? state = null;
            Exception? failure = null;
            try
            {
                await (close ?? slot.CloseAndDrainAsync()).ConfigureAwait(false);
                state = session.State;
            }
            catch (SessionCleanupUnconfirmedException)
            {
                // Keep this exact slot and its pending output until a later cleanup attempt succeeds.
                return;
            }
            catch (Exception exception)
            {
                failure = exception;
            }
            lock (_lifetimeGate)
            {
                if (_ownedSlots.TryGetValue(token, out var current) && ReferenceEquals(current.Slot, slot))
                    _ownedSlots.Remove(token);
            }

            if (failure is OperationCanceledException cancellation)
            {
                output.Cleanup.TrySetCanceled(cancellation.CancellationToken);
            }
            else if (failure is not null)
            {
                output.Cleanup.TrySetException(failure);
                _ = output.Cleanup.Task.Exception;
            }
            else
            {
                output.Cleanup.TrySetResult(state!);
            }
        }

        private sealed class OutputLifetime(DapOutputBuffer buffer, NetCoreDbgSession? legacySession)
        {
            internal DapOutputBuffer Buffer { get; } = buffer;
            internal NetCoreDbgSession? LegacySession { get; } = legacySession;
            internal TaskCompletionSource<DapSessionState> Cleanup { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
            internal DapSessionState? RetirementState { get; set; }
        }

        private async ValueTask DisposeSlotResourcesAsync(
            NetCoreDbgSession session,
            NativeSceneSessionBinding binding,
            PinnedFrameSourceRoot? frameSource = null)
        {
            try
            {
                frameSource?.Dispose();
                await binding.DisposeAsync().ConfigureAwait(false);
            }
            finally
            {
                await _dispose(session).ConfigureAwait(false);
            }
        }

        private async ValueTask DisposeUnpublishedResourcesAsync(
            NetCoreDbgSession? session,
            NativeSceneSessionBinding? binding,
            CancellationToken cancellationToken, CleanupAuthority cleanupAuthority = default)
        {
            Exception? stopFailure = null;
            Exception? bindingFailure = null;
            Exception? disposeFailure = null;
            if (session is not null)
            {
                try { await session.StopForOwnerAsync(cancellationToken).ConfigureAwait(false); }
                catch (Exception exception) { stopFailure = exception; }
            }
            if (binding is not null)
            {
                try { await binding.DisposeAsync().ConfigureAwait(false); }
                catch (Exception exception) { bindingFailure = exception; }
            }
            if (session is not null)
            {
                try { await _dispose(session).ConfigureAwait(false); }
                catch (Exception exception) { disposeFailure = exception; }
            }

            var unconfirmed = session is not null &&
                (IsRetryableOwnerCleanup(disposeFailure) || (disposeFailure is not null && IsRetryableOwnerCleanup(stopFailure)));
            if (unconfirmed) RetainFailedStartOwner(session!, cleanupAuthority);
            var genuine = new[] { stopFailure, bindingFailure, disposeFailure }
                .Where(static failure => failure is not null && !IsRetryableOwnerCleanup(failure))
                .Cast<Exception>().ToArray();
            if (genuine.Length != 0) RecordStartCleanupFailure(genuine.Length == 1 ? genuine[0] : new AggregateException(genuine));
            if (unconfirmed)
                throw new SessionCleanupUnconfirmedException(disposeFailure ?? stopFailure!);
            if (genuine.Length == 1) System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(genuine[0]).Throw();
            if (genuine.Length > 1) throw new AggregateException(genuine);
        }

        private static bool IsRetryableOwnerCleanup(Exception? failure) =>
            failure is NetCoreDbgSession.WindowsJobCleanupUnconfirmedException or NetCoreDbgSession.AttachResourceCleanupUnconfirmedException
                or NetCoreDbgSession.LinuxLaunchCleanupUnconfirmedException;

        private void RetainShimStage(NativeShimStage stage, CleanupAuthority authority)
        {
            RetainStartupResource(stage.Cleanup, authority);
            ReportProvisioningDiagnostic($"Debugger shim stage cleanup is unconfirmed at {JsonSerializer.Serialize(stage.RootPath)}; retry owner cleanup before removing it.");
        }

        private void RetainStartupResource(Action release, CleanupAuthority authority) =>
            RetainStartupResource(() => Task.Run(release), authority);

        private void RetainStartupResource(Func<Task> release, CleanupAuthority authority)
        {
            var owner = new PendingStartupResource(release);
            lock (_lifetimeGate)
            {
                _failedStartupResources.Add(owner);
                _failedStartupResourceAuthorities.Add(owner, authority);
            }
        }

        private void RecordStartupCleanupException(DapStartupCleanupException exception, CleanupAuthority authority)
        {
            _ = TryRetainAttachStartupResource(exception.StartupFailure, authority);
            if (exception.RetainedSession is { } session)
                RetainFailedStartOwner(session, authority);
            else if (!TryRetainAttachStartupResource(exception.CleanupFailure, authority))
                RecordStartCleanupFailure(exception);
        }

        private bool TryRetainAttachStartupResource(Exception failure, CleanupAuthority authority)
        {
            switch (failure)
            {
                case LinuxClrAttachPipeAdmissionCleanupException fifo:
                    RetainStartupResource(fifo.Lease.Dispose, authority);
                    return true;
                case PassiveStockAdapterStageCleanupException stage:
                    RetainStartupResource(stage.Stage.Dispose, authority);
                    return true;
                case NetCoreDbgSession.UnadoptedAttachCleanupException unadopted:
                    RetainStartupResource(unadopted.Retry, authority);
                    return true;
                case NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchCleanupException launch:
                    RecordFailedLaunchCleanup(launch, authority);
                    return true;
                default:
                    return false;
            }
        }

        private void RecordFailedLaunchCleanup(NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchCleanupException exception, CleanupAuthority authority)
        {
            if (exception.DisposalFailure is { } failure) RecordStartCleanupFailure(failure);
            RetainFailedLaunchOwner(exception.Owner, authority);
        }

        private void RetainFailedLaunchOwner(NetCoreDbgSession.WindowsProcessTreeOwnership.FailedLaunchOwner owner, CleanupAuthority authority)
        {
            lock (_lifetimeGate)
            {
                if (!_failedLaunchOwners.Contains(owner)) { _failedLaunchOwners.Add(owner); _failedLaunchAuthorities.Add(owner, authority); }
            }
        }

        private void RetainFailedStartOwner(NetCoreDbgSession session, CleanupAuthority authority)
        {
            lock (_lifetimeGate)
            {
                if (!_failedStartOwners.Contains(session)) { _failedStartOwners.Add(session); _failedStartAuthorities.Add(session, authority); }
            }
        }

        private void RecordStartCleanupFailure(Exception exception)
        {
            lock (_lifetimeGate)
            {
                _startCleanupFailure ??= exception;
            }
        }

        private sealed class SessionCleanupUnconfirmedException(Exception inner)
            : InvalidOperationException("Debug session cleanup is unconfirmed.", inner)
        { }

        private sealed class SessionSlot
        {
            private readonly object _gate = new();
            private readonly TimeSpan _drainTimeout;
            private readonly Func<CancellationToken, Task> _stop;
            private readonly Func<ValueTask> _dispose;
            private readonly Action _remove;
            private readonly Func<Task>? _attachDrain;
            private readonly Action? _closeAttachAdmission;
            private readonly CancellationTokenSource _abort = new();
            private CancellationTokenRegistration? _cancellationRegistration;
            private CancellationToken _externalCloseCancellation;
            private Task? _closeTask;
            private Task? _launchStopTask;
            private Task? _attachDrainTask;
            private TaskCompletionSource<bool>? _drained;
            private int _leases;
            private bool _closed;
            private bool _abortDisposed;
            private bool _legacyLaunchPublished;
            private bool _legacyStealthEffective;
            private CancellationTokenSource? _stealthRestoreStop;
            private Task? _stealthRestoreCancellation;
            private Task? _stealthRestore;

            internal SessionSlot(
                TimeSpan drainTimeout,
                Func<CancellationToken, Task> stop,
                Func<ValueTask> dispose,
                Action remove, Func<Task>? attachDrain = null, Action? closeAttachAdmission = null)
            {
                _drainTimeout = drainTimeout;
                _stop = stop;
                _dispose = dispose;
                _remove = remove;
                _attachDrain = attachDrain;
                _closeAttachAdmission = closeAttachAdmission;
            }

            internal bool IsClosing { get { lock (_gate) return _closed; } }
            internal bool IsAttached => _attachDrain is not null;
            internal PinnedFrameSourceRoot? FrameSource { get; init; }
            internal bool RequestedStealth { get; init; }
            internal bool LegacyStealthEffective => Volatile.Read(ref _legacyStealthEffective);

            internal bool TryPublishLegacyLaunch(Action publish, Func<Func<CancellationToken, Task>?>? createRestore)
            {
                lock (_gate)
                {
                    if (_closed || IsAttached || _legacyLaunchPublished) return false;
                    _legacyLaunchPublished = true;
                    var effective = RequestedStealth && OperatingSystem.IsWindows();
                    Volatile.Write(ref _legacyStealthEffective, effective);
                    publish();
                    if (effective && createRestore?.Invoke() is { } restore)
                    {
                        var stop = new CancellationTokenSource();
                        _stealthRestoreStop = stop;
                        _stealthRestore = Task.Run(() => restore(stop.Token));
                    }
                    return true;
                }
            }

            internal bool TryRestoreStealthForeground(Func<bool> restore)
            {
                lock (_gate) return !_closed && _legacyStealthEffective && _stealthRestoreStop is { IsCancellationRequested: false } && restore();
            }

            internal Task RevokeStealthRestore()
            {
                lock (_gate)
                {
                    if (_stealthRestoreStop is { IsCancellationRequested: false } stop)
                        _stealthRestoreCancellation = stop.CancelAsync();
                    return _stealthRestore ?? Task.CompletedTask;
                }
            }

            internal Task WaitForStealthRestoreAsync(CancellationToken token)
            {
                lock (_gate) return _stealthRestore?.WaitAsync(token) ?? Task.CompletedTask;
            }

            internal async Task<bool> HandoffStealthRestoreAsync(Func<bool> current, CancellationToken token)
            {
                Task restore;
                lock (_gate)
                {
                    if (_closed || token.IsCancellationRequested || !current() || token.IsCancellationRequested) return false;
                    restore = RevokeStealthRestore();
                }
                await restore.WaitAsync(token).ConfigureAwait(false);
                lock (_gate) return !_closed && !token.IsCancellationRequested && current();
            }

            internal bool TryEndLegacyStealth(Func<bool> current)
            {
                lock (_gate)
                {
                    if (_closed || _stealthRestore is { IsCompletedSuccessfully: false } || !current()) return false;
                    Volatile.Write(ref _legacyStealthEffective, false);
                    return true;
                }
            }

            internal bool TryGrantProviderWrite(Func<bool> grant)
            {
                lock (_gate) return !_closed && grant();
            }

            internal SessionLease? TryAcquire()
            {
                lock (_gate)
                {
                    if (_closed)
                    {
                        return null;
                    }

                    _leases++;
                    return new SessionLease(this, _abort.Token);
                }
            }

            internal Task CloseAndDrainAsync(CancellationToken cancellationToken = default)
            {
                Task drained;
                TaskCompletionSource<bool> completion;
                lock (_gate)
                {
                    if (_closeTask is { IsFaulted: true } previous
                        && (_attachDrain is not null || previous.Exception?.InnerException is SessionCleanupUnconfirmedException))
                        _closeTask = null;
                    if (_closeTask is not null)
                    {
                        RegisterCancellation(cancellationToken);
                        return _closeTask;
                    }

                    _closeAttachAdmission?.Invoke();
                    _closed = true;
                    RevokeStealthRestore();
                    drained = _leases == 0
                        ? Task.CompletedTask
                        : (_drained ??= new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously)).Task;
                    completion = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                    _closeTask = completion.Task;
                    RegisterCancellation(cancellationToken);
                }

                // Removal can re-enter close to observe this same completion. Never call
                // the registry while holding the lease gate or before publishing the task.
                _ = CompleteCloseAsync(drained, completion);
                return completion.Task;
            }

            private async Task CompleteCloseAsync(Task drained, TaskCompletionSource<bool> completion)
            {
                try
                {
                    await CloseAndDrainCoreAsync(drained).ConfigureAwait(false);
                    completion.TrySetResult(true);
                }
                catch (OperationCanceledException exception)
                {
                    completion.TrySetCanceled(exception.CancellationToken);
                }
                catch (Exception exception)
                {
                    completion.TrySetException(exception);
                }
            }

            private async Task CloseAndDrainCoreAsync(Task drained)
            {
                if (_attachDrain is not null)
                {
                    await drained.ConfigureAwait(false);
                    try
                    {
                        if (_attachDrainTask is null || _attachDrainTask.IsFaulted || _attachDrainTask.IsCanceled)
                            _attachDrainTask = _attachDrain();
                        await _attachDrainTask.ConfigureAwait(false);
                    }
                    catch (Exception exception)
                    {
                        throw new SessionCleanupUnconfirmedException(exception);
                    }
                    await DisposeForCloseAsync().ConfigureAwait(false);
                    _remove();
                    lock (_gate) _abortDisposed = true;
                    _abort.Dispose();
                    return;
                }
                var retryJobDrain = _launchStopTask is { IsFaulted: true } failedStop
                    && failedStop.Exception?.InnerException is NetCoreDbgSession.WindowsJobCleanupUnconfirmedException;
                var retainForRetry = false;
                try
                {
                    if (!retryJobDrain) await (_launchStopTask ??= StopLaunchedOnceAsync(drained)).ConfigureAwait(false);
                }
                catch (NetCoreDbgSession.WindowsJobCleanupUnconfirmedException exception)
                {
                    retainForRetry = true;
                    throw new SessionCleanupUnconfirmedException(exception);
                }
                finally
                {
                    try
                    {
                        if (!retainForRetry) await DisposeForCloseAsync().ConfigureAwait(false);
                    }
                    finally
                    {
                        CancellationTokenRegistration? registration = null;
                        bool disposeAbort;
                        lock (_gate)
                        {
                            disposeAbort = !_abortDisposed;
                            if (disposeAbort)
                            {
                                _abortDisposed = true;
                                registration = _cancellationRegistration;
                                _cancellationRegistration = null;
                            }
                        }

                        try
                        {
                            // A running cancellation callback may release a lease. Do
                            // not wait for it while holding the lease gate.
                            registration?.Dispose();
                        }
                        finally
                        {
                            if (disposeAbort) _abort.Dispose();
                        }
                    }
                }
            }

            private async Task StopLaunchedOnceAsync(Task drained)
            {
                try
                {
                    if (_stealthRestore is { } restore)
                    {
                        try { await Task.WhenAll(restore, _stealthRestoreCancellation!).ConfigureAwait(false); }
                        finally
                        {
                            lock (_gate)
                            {
                                _stealthRestoreStop!.Dispose();
                                _stealthRestoreStop = null;
                            }
                        }
                    }
                }
                finally
                {
                    _remove();
                    var drainExpired = await Task.WhenAny(drained, Task.Delay(_drainTimeout)).ConfigureAwait(false) != drained;
                    if (drainExpired) _abort.Cancel();
                    await drained.ConfigureAwait(false);
                    await _stop(_abort.IsCancellationRequested ? _abort.Token : CancellationToken.None).ConfigureAwait(false);
                    lock (_gate) _externalCloseCancellation.ThrowIfCancellationRequested();
                }
            }

            private async Task DisposeForCloseAsync()
            {
                try { await _dispose().ConfigureAwait(false); }
                catch (Exception exception) { throw new SessionCleanupUnconfirmedException(exception); }
            }

            private void RegisterCancellation(CancellationToken cancellationToken)
            {
                if (_attachDrain is not null) return;
                if (!_abortDisposed && !_cancellationRegistration.HasValue && cancellationToken.CanBeCanceled)
                {
                    _externalCloseCancellation = cancellationToken;
                    _cancellationRegistration = cancellationToken.Register(
                        static source => ((CancellationTokenSource)source!).Cancel(),
                        _abort);
                }
            }

            private void Release()
            {
                lock (_gate)
                {
                    _leases--;
                    if (_closed && _leases == 0)
                    {
                        _drained?.TrySetResult(true);
                    }
                }
            }

            internal sealed class SessionLease(SessionSlot slot, CancellationToken abortToken) : IDisposable
            {
                private SessionSlot? _slot = slot;

                internal CancellationToken AbortToken { get; } = abortToken;

                public void Dispose()
                {
                    Interlocked.Exchange(ref _slot, null)?.Release();
                }
            }
        }

        private static bool IsNativeSceneTool(string tool) => NativeSceneToolDispatcher.ListTools()
            .Any(candidate => StringComparer.Ordinal.Equals(candidate.Name, tool));

        private async ValueTask<NativeSceneSessionBinding?> ResolveNativeSceneBindingAsync(string sessionId)
        {
            if (!_sessions.TryGetValue(sessionId, out var session))
            {
                await RemoveNativeSceneBindingAsync(sessionId).ConfigureAwait(false);
                return null;
            }

            if (!_isUsable(session))
            {
                if (_slots.TryGetValue(sessionId, out var slot))
                {
                    try
                    {
                        await slot.CloseAndDrainAsync().ConfigureAwait(false);
                    }
                    catch (Exception)
                    {
                    }
                }
                else if (TryRemoveUnownedSession(sessionId, session))
                {
                    await RemoveNativeSceneBindingAsync(sessionId).ConfigureAwait(false);
                    await DisposeRemovedSessionAsync(session).ConfigureAwait(false);
                }

                return null;
            }

            return _nativeSceneBindings.TryGetValue(sessionId, out var binding) ? binding : null;
        }

        private async ValueTask RemoveNativeSceneBindingAsync(string sessionId)
        {
            NativeSceneSessionBinding? binding;
            lock (_lifetimeGate)
            {
                if (_ownedSlots.ContainsKey(sessionId))
                {
                    return;
                }

                _nativeSceneBindings.TryRemove(sessionId, out binding);
            }

            if (binding is not null)
            {
                await binding.DisposeAsync().ConfigureAwait(false);
            }
        }

        private bool TryRemoveUnownedSession(string sessionId, NetCoreDbgSession session)
        {
            lock (_lifetimeGate)
            {
                return !_ownedSlots.ContainsKey(sessionId)
                    && _sessions.TryRemove(new KeyValuePair<string, NetCoreDbgSession>(sessionId, session));
            }
        }

        private async Task DisposeRemovedSessionAsync(
            NetCoreDbgSession session,
            CancellationToken cancellationToken = default)
        {
            try
            {
                try
                {
                    await session.StopAsync(cancellationToken).ConfigureAwait(false);
                }
                catch (Exception) when (!cancellationToken.IsCancellationRequested)
                {
                }
            }
            finally
            {
                try
                {
                    await _dispose(session).ConfigureAwait(false);
                }
                catch (Exception)
                {
                }
            }
        }

        private static bool TryReadProgram(
            IDictionary<string, JsonElement>? arguments,
            out string? program,
            out bool hasProgram)
        {
            program = null;
            hasProgram = false;
            if (arguments is null)
            {
                return true;
            }

            if (arguments.Count > 17 || arguments.Keys.Any(static name => name is not "program" and not "breakpoints" and not "args" and not "cwd" and not "stopAtEntry" and not "stop_at_entry" and not "justMyCode" and not "env" and not "projectRoot" and not "launchProfile" and not "launch_profile" and not "preBuild" and not "pre_build" and not "buildProject" and not "build_project" and not "buildConfiguration" and not "build_configuration"))
            {
                return false;
            }

            if (!arguments.TryGetValue("program", out var element))
            {
                return true;
            }

            hasProgram = true;
            if (element.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(program = element.GetString()))
            {
                return false;
            }

            return true;
        }

        private static bool TryReadLaunchOptions(IDictionary<string, JsonElement>? arguments, out DapLaunchOptions? options)
        {
            options = null;
            if (arguments is null) return true;

            string[]? args = null;
            if (arguments.TryGetValue("args", out var argumentList) && argumentList.ValueKind != JsonValueKind.Null)
            {
                if (argumentList.ValueKind != JsonValueKind.Array) return false;
                args = new string[argumentList.GetArrayLength()];
                var index = 0;
                foreach (var argument in argumentList.EnumerateArray())
                {
                    if (argument.ValueKind != JsonValueKind.String) return false;
                    args[index++] = argument.GetString()!;
                }
            }

            string? cwd = null;
            if (arguments.TryGetValue("cwd", out var directory) && directory.ValueKind != JsonValueKind.Null)
            {
                if (directory.ValueKind != JsonValueKind.String) return false;
                cwd = directory.GetString();
                if (cwd?.Length == 0) cwd = null;
            }

            bool? stopAtEntry = null;
            if (!TryGetAliased(arguments, "stopAtEntry", "stop_at_entry", out var stop)) return false;
            if (stop.ValueKind is not (JsonValueKind.Undefined or JsonValueKind.Null))
            {
                if (stop.ValueKind is not JsonValueKind.True and not JsonValueKind.False) return false;
                stopAtEntry = stop.GetBoolean();
            }

            bool? justMyCode = null;
            if (arguments.TryGetValue("justMyCode", out var justMyCodeElement) && justMyCodeElement.ValueKind != JsonValueKind.Null)
            {
                if (justMyCodeElement.ValueKind is not JsonValueKind.True and not JsonValueKind.False) return false;
                justMyCode = justMyCodeElement.GetBoolean();
            }

            Dictionary<string, string?>? environment = null;
            if (arguments.TryGetValue("env", out var env) && env.ValueKind != JsonValueKind.Null)
            {
                if (env.ValueKind != JsonValueKind.Object) return false;
                environment = new Dictionary<string, string?>(DapLaunchEnvironment.NameComparer);
                foreach (var property in env.EnumerateObject())
                {
                    var name = property.Name;
                    if (name.Length == 0 || name.Contains('=') || name.Contains('\0')
                        || DapLaunchEnvironment.NameComparer.Equals(name, NativeSceneProbeChannel.PipeEnvironmentName)
                        || DapLaunchEnvironment.NameComparer.Equals(name, NativeSceneProbeChannel.NonceEnvironmentName)
                        || property.Value.ValueKind is not (JsonValueKind.String or JsonValueKind.Null)) return false;
                    var value = property.Value.ValueKind == JsonValueKind.Null ? null : property.Value.GetString();
                    if (value?.Contains('\0') == true) return false;
                    environment[name] = value;
                }
            }

            if (args is not null || cwd is not null || stopAtEntry is not null || justMyCode is not null || environment is not null)
                options = new DapLaunchOptions(cwd, args, stopAtEntry, justMyCode, environment);
            return true;
        }

        private static bool TryReadLaunchProfileArguments(
            IDictionary<string, JsonElement>? arguments, out string? projectRoot, out string? profileName)
        {
            projectRoot = null;
            profileName = null;
            if (arguments is null) return true;
            if (arguments.TryGetValue("projectRoot", out var root) && root.ValueKind != JsonValueKind.Null)
            {
                if (root.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(projectRoot = root.GetString())
                    || projectRoot.Contains('\0')) return false;
            }
            if (!TryGetAliased(arguments, "launchProfile", "launch_profile", out var profile)) return false;
            if (profile.ValueKind is not (JsonValueKind.Undefined or JsonValueKind.Null))
            {
                if (profile.ValueKind != JsonValueKind.String || (profileName = profile.GetString())?.Contains('\0') == true) return false;
                if (profileName?.Length == 0) profileName = null;
            }
            return true;
        }

        private static bool IsBuildConfiguration(string value, bool legacy)
        {
            if (!legacy) return value is "Debug" or "Release";
            if (value.Length == 0 || value[0] is '-' or '.' or ' ' || value[^1] is '.' or ' ') return false;
            foreach (var c in value)
                if (!char.IsLetterOrDigit(c) && c is not ('_' or '-' or '.' or ' ')) return false;
            return true;
        }

        private static bool TryReadPreBuildArguments(IDictionary<string, JsonElement>? arguments, bool legacy, out PreBuildOptions options)
        {
            var enabled = false;
            string? project = null;
            var configuration = "Debug";
            options = new PreBuildOptions(enabled, project, configuration);
            if (arguments is null) return true;
            if (!TryGetAliased(arguments, "preBuild", "pre_build", out var requested) ||
                !TryGetAliased(arguments, "buildProject", "build_project", out var path) ||
                !TryGetAliased(arguments, "buildConfiguration", "build_configuration", out var config)) return false;
            if (requested.ValueKind is not (JsonValueKind.Undefined or JsonValueKind.Null))
            {
                if (requested.ValueKind is not (JsonValueKind.True or JsonValueKind.False)) return false;
                enabled = requested.GetBoolean();
            }
            if (path.ValueKind is not (JsonValueKind.Undefined or JsonValueKind.Null))
            {
                if (path.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(project = path.GetString()) || project.Contains('\0')) return false;
            }
            if (config.ValueKind is not (JsonValueKind.Undefined or JsonValueKind.Null))
            {
                if (config.ValueKind != JsonValueKind.String || config.GetString() is not { } name || !IsBuildConfiguration(name, legacy)) return false;
                configuration = name;
            }
            options = new PreBuildOptions(enabled, project, configuration);
            return true;
        }

        private static bool TryGetAliased(IDictionary<string, JsonElement> arguments, string name, string alias, out JsonElement value)
        {
            var present = arguments.TryGetValue(name, out value);
            if (!arguments.TryGetValue(alias, out var alternate)) return true;
            if (present) return false;
            value = alternate;
            return true;
        }

        private static bool TryReadBreakpoints(
            IDictionary<string, JsonElement>? arguments,
            out DapSourceBreakpoint[] breakpoints)
        {
            breakpoints = Array.Empty<DapSourceBreakpoint>();
            if (arguments is null || !arguments.TryGetValue("breakpoints", out var element))
            {
                return true;
            }

            if (element.ValueKind != JsonValueKind.Array || element.GetArrayLength() > MaximumBreakpointCount)
            {
                return false;
            }

            if (element.GetArrayLength() == 0)
            {
                return true;
            }

            breakpoints = new DapSourceBreakpoint[element.GetArrayLength()];
            var index = 0;
            foreach (var breakpoint in element.EnumerateArray())
            {
                if (breakpoint.ValueKind != JsonValueKind.Object
                    || !breakpoint.TryGetProperty("file", out var file)
                    || file.ValueKind != JsonValueKind.String
                    || string.IsNullOrWhiteSpace(file.GetString())
                    || !breakpoint.TryGetProperty("line", out var line)
                    || line.ValueKind != JsonValueKind.Number
                    || !line.TryGetInt32(out var lineNumber)
                    || lineNumber <= 0)
                {
                    return false;
                }

                var propertyCount = 0;
                foreach (var property in breakpoint.EnumerateObject())
                {
                    if (property.Name is not "file" and not "line")
                    {
                        return false;
                    }

                    propertyCount++;
                }

                if (propertyCount != 2)
                {
                    return false;
                }

                breakpoints[index] = new DapSourceBreakpoint(index, file.GetString()!, lineNumber);
                index++;
            }

            return true;
        }

        private static bool TryNormalizeBreakpointSources(DapSourceBreakpoint[] breakpoints)
        {
            if (breakpoints.Length == 0)
            {
                return true;
            }

            try
            {
                var workingDirectory = Environment.CurrentDirectory;
                for (var index = 0; index < breakpoints.Length; index++)
                {
                    var breakpoint = breakpoints[index];
                    var path = Path.GetFullPath(breakpoint.File, workingDirectory);
                    if (!File.Exists(path))
                    {
                        return false;
                    }

                    breakpoints[index] = breakpoint with { File = path };
                }

                return true;
            }
            catch (Exception exception) when (exception is ArgumentException
                or IOException or NotSupportedException or UnauthorizedAccessException or System.Security.SecurityException)
            {
                return false;
            }
        }

        private static bool TryNormalizeBreakpointSource(string file, out string normalized, bool requireExistingFile = true)
        {
            normalized = string.Empty;
            try
            {
                var path = Path.GetFullPath(file, Environment.CurrentDirectory);
                if (requireExistingFile && !File.Exists(path))
                {
                    return false;
                }

                normalized = path;
                return true;
            }
            catch (Exception exception) when (exception is ArgumentException
                or IOException or NotSupportedException or UnauthorizedAccessException or System.Security.SecurityException)
            {
                return false;
            }
        }

        private static bool TryReadExceptionFilterArguments(IDictionary<string, JsonElement>? arguments, out ExceptionFilterArguments result)
        {
            result = null!;
            if (arguments is null || arguments.Keys.Any(static name => name is not "debugSessionId" and not "filters")
                || !arguments.TryGetValue("debugSessionId", out var sessionId)
                || sessionId.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(sessionId.GetString()))
            {
                return false;
            }
            string[] filters = [];
            if (arguments.TryGetValue("filters", out var value) && value.ValueKind != JsonValueKind.Null)
            {
                if (value.ValueKind != JsonValueKind.Array)
                {
                    return false;
                }
                filters = new string[value.GetArrayLength()];
                var index = 0;
                foreach (var filter in value.EnumerateArray())
                {
                    if (filter.ValueKind != JsonValueKind.String)
                    {
                        return false;
                    }
                    filters[index++] = filter.GetString()!;
                }
            }
            var filterBytes = JsonSerializer.SerializeToUtf8Bytes(filters).Length;
            var verificationBytes = filters.Length == 0 ? 0L : (long)filters.Length * "{\"verified\":false}".Length + filters.Length - 1;
            if (filterBytes + verificationBytes + "{\"kind\":\"exception_filters_acknowledged\",\"filters\":,\"breakpoints\":[]}".Length > MaximumSerializedInspectionBytes)
            {
                return false;
            }
            result = new ExceptionFilterArguments(sessionId.GetString()!, filters);
            return true;
        }

        private static bool TryReadBreakpointArguments(
            IDictionary<string, JsonElement>? arguments,
            out BreakpointArguments result)
        {
            result = null!;
            if (arguments is null
                || arguments.Count != 3
                || arguments.Keys.Any(static name => name is not "debugSessionId" and not "file" and not "line")
                || !arguments.TryGetValue("debugSessionId", out var sessionId)
                || sessionId.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionId.GetString())
                || !arguments.TryGetValue("file", out var file)
                || file.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(file.GetString())
                || !arguments.TryGetValue("line", out var line)
                || line.ValueKind != JsonValueKind.Number
                || !line.TryGetInt32(out var number)
                || number <= 0)
            {
                return false;
            }

            result = new BreakpointArguments(sessionId.GetString()!, file.GetString()!, number);
            return true;
        }

        private static bool TryReadOutputArguments(
            IDictionary<string, JsonElement>? arguments,
            out string sessionId,
            out bool clear,
            out string? category)
        {
            sessionId = string.Empty;
            clear = false;
            category = null;
            if (arguments is null
                || arguments.Count is < 1 or > 3
                || arguments.Keys.Any(static name => name is not "debugSessionId" and not "clear" and not "category")
                || !arguments.TryGetValue("debugSessionId", out var sessionIdElement)
                || sessionIdElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionIdElement.GetString()))
            {
                return false;
            }

            if (arguments.TryGetValue("clear", out var clearElement))
            {
                if (clearElement.ValueKind is not JsonValueKind.True and not JsonValueKind.False)
                {
                    return false;
                }

                clear = clearElement.GetBoolean();
            }

            if (arguments.TryGetValue("category", out var categoryElement))
            {
                if (categoryElement.ValueKind is not JsonValueKind.String and not JsonValueKind.Null)
                {
                    return false;
                }

                category = categoryElement.GetString();
            }

            sessionId = sessionIdElement.GetString()!;
            return true;
        }

        private static bool TryReadOutputTailArguments(
            IDictionary<string, JsonElement>? arguments,
            out string sessionId,
            out long lines,
            out string? category)
        {
            sessionId = string.Empty;
            lines = 50;
            category = null;
            if (arguments is null
                || arguments.Count is < 1 or > 3
                || arguments.Keys.Any(static name => name is not "debugSessionId" and not "lines" and not "category")
                || !arguments.TryGetValue("debugSessionId", out var sessionIdElement)
                || sessionIdElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionIdElement.GetString()))
            {
                return false;
            }

            if (arguments.TryGetValue("lines", out var linesElement) && !JsonIntegerInput.TryRead(linesElement, out lines))
            {
                return false;
            }

            if (arguments.TryGetValue("category", out var categoryElement))
            {
                if (categoryElement.ValueKind is not JsonValueKind.String and not JsonValueKind.Null)
                {
                    return false;
                }

                category = categoryElement.GetString();
            }

            sessionId = sessionIdElement.GetString()!;
            return true;
        }

        private static bool TryReadOutputSearchArguments(
            IDictionary<string, JsonElement>? arguments,
            out string sessionId,
            out string pattern,
            out long contextLines,
            out string? category)
        {
            sessionId = string.Empty;
            pattern = string.Empty;
            contextLines = 2;
            category = null;
            if (arguments is null
                || arguments.Count is < 2 or > 4
                || arguments.Keys.Any(static name => name is not "debugSessionId" and not "pattern" and not "contextLines" and not "category")
                || !arguments.TryGetValue("debugSessionId", out var sessionIdElement)
                || sessionIdElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionIdElement.GetString())
                || !arguments.TryGetValue("pattern", out var patternElement)
                || patternElement.ValueKind != JsonValueKind.String)
            {
                return false;
            }

            if (arguments.TryGetValue("contextLines", out var contextElement) && !JsonIntegerInput.TryRead(contextElement, out contextLines))
            {
                return false;
            }

            if (arguments.TryGetValue("category", out var categoryElement))
            {
                if (categoryElement.ValueKind is not JsonValueKind.String and not JsonValueKind.Null)
                {
                    return false;
                }

                category = categoryElement.GetString();
            }

            sessionId = sessionIdElement.GetString()!;
            pattern = patternElement.GetString()!;
            return true;
        }

        private static bool TryReadSessionId(
            IDictionary<string, JsonElement>? arguments,
            out string? sessionId,
            out bool hasSessionId)
        {
            sessionId = null;
            hasSessionId = false;
            if (arguments is null)
            {
                return true;
            }

            if (arguments.Count > 1 || arguments.Keys.Any(static name => name != "debugSessionId"))
            {
                return false;
            }

            if (!arguments.TryGetValue("debugSessionId", out var element))
            {
                return true;
            }

            hasSessionId = true;
            if (element.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(sessionId = element.GetString()))
            {
                return false;
            }

            return true;
        }

        private static bool TryReadPauseArguments(
            IDictionary<string, JsonElement>? arguments,
            out PauseArguments result)
        {
            result = null!;
            if (arguments is null
                || arguments.Keys.Any(static name => name is not "debugSessionId" and not "threadId")
                || !arguments.TryGetValue("debugSessionId", out var sessionId)
                || sessionId.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionId.GetString()))
            {
                return false;
            }

            int? threadId = null;
            if (arguments.TryGetValue("threadId", out var target) && target.ValueKind != JsonValueKind.Null)
            {
                if (target.ValueKind != JsonValueKind.Number || !target.TryGetInt32(out var selected))
                {
                    return false;
                }
                threadId = selected;
            }

            result = new PauseArguments(sessionId.GetString()!, threadId);
            return true;
        }


        private static bool TryReadOptionalThread(IDictionary<string, JsonElement> arguments, out int? threadId)
        {
            threadId = null;
            if (!TryGetAliased(arguments, "threadId", "thread_id", out var value)) return false;
            if (value.ValueKind is JsonValueKind.Undefined or JsonValueKind.Null) return true;
            if (!JsonIntegerInput.TryRead(value, out var parsed) || parsed is < int.MinValue or > int.MaxValue) return false;
            threadId = (int)parsed;
            return true;
        }

        private static bool TryReadContinueArguments(IDictionary<string, JsonElement>? arguments, out PauseArguments result)
        {
            result = null!;
            if (arguments is null || arguments.Keys.Any(static name => name is not "debugSessionId" and not "threadId" and not "thread_id")
                || !arguments.TryGetValue("debugSessionId", out var session)
                || session.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(session.GetString())
                || !TryReadOptionalThread(arguments, out var threadId)) return false;
            result = new PauseArguments(session.GetString()!, threadId);
            return true;
        }

        private static bool TryReadTargetedStepArguments(IDictionary<string, JsonElement>? input, bool allowTarget, out TargetedStepArguments result)
        {
            result = null!;
            if (input is null || input.Keys.Any(key => key is not ("debugSessionId" or "threadId" or "thread_id" or "targetId" or "target_id" or "inspectionContextId"))
                || !input.TryGetValue("debugSessionId", out var session) || session.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(session.GetString()) || !TryReadOptionalThread(input, out var thread)
                || !TryGetAliased(input, "targetId", "target_id", out var target)) return false;
            int? targetId = null;
            if (target.ValueKind != JsonValueKind.Undefined)
            {
                if (!allowTarget || !JsonIntegerInput.TryRead(target, out var number) || number is < int.MinValue or > int.MaxValue) return false;
                targetId = (int)number;
            }
            string? context = null;
            if (input.TryGetValue("inspectionContextId", out var element))
            {
                if (element.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(context = element.GetString()) || context.Length > 128) return false;
            }
            if ((targetId is null) != (context is null)) return false;
            result = new TargetedStepArguments(session.GetString()!, thread, targetId, context);
            return true;
        }

        private static bool TryReadSetVariableArguments(IDictionary<string, JsonElement>? arguments, out SetVariableArguments result)
        {
            result = null!;
            if (arguments is null || arguments.Count != 5
                || !arguments.TryGetValue("debugSessionId", out var session)
                || session.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(session.GetString())
                || !arguments.TryGetValue("inspectionContextId", out var context)
                || context.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(context.GetString())
                || context.GetString()!.Length > 128
                || !arguments.TryGetValue("variablesReference", out var reference)
                || reference.ValueKind != JsonValueKind.Number || !reference.TryGetInt32(out var id) || id <= 0
                || !arguments.TryGetValue("name", out var name) || name.ValueKind != JsonValueKind.String
                || !arguments.TryGetValue("value", out var value) || value.ValueKind != JsonValueKind.String)
            {
                return false;
            }
            result = new SetVariableArguments(session.GetString()!, context.GetString()!, id, name.GetString()!, value.GetString()!);
            return true;
        }

        private static bool TryReadEvaluateArguments(
            IDictionary<string, JsonElement>? arguments,
            out EvaluateArguments result)
        {
            result = null!;
            if (arguments is null
                || arguments.Count != 4
                || !arguments.TryGetValue("debugSessionId", out var sessionIdElement)
                || sessionIdElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionIdElement.GetString())
                || !arguments.TryGetValue("inspectionContextId", out var contextElement)
                || contextElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(contextElement.GetString())
                || contextElement.GetString()!.Length > 128
                || !arguments.TryGetValue("frameId", out var frameElement)
                || frameElement.ValueKind != JsonValueKind.Number
                || !frameElement.TryGetInt32(out var frameId)
                || !arguments.TryGetValue("expression", out var expressionElement)
                || expressionElement.ValueKind != JsonValueKind.String)
            {
                return false;
            }

            result = new EvaluateArguments(sessionIdElement.GetString()!, contextElement.GetString()!, frameId, expressionElement.GetString()!);
            return true;
        }

        private static bool TryReadStepTargetArguments(IDictionary<string, JsonElement>? arguments, out InspectionArguments result)
        {
            result = null!;
            if (arguments is null || arguments.Count != 3
                || arguments.Keys.Any(static key => key is not ("debugSessionId" or "inspectionContextId" or "frameId"))
                || !arguments.TryGetValue("debugSessionId", out var session) || session.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(session.GetString())
                || !arguments.TryGetValue("inspectionContextId", out var context) || context.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(context.GetString()) || context.GetString()!.Length > 128
                || !arguments.TryGetValue("frameId", out var frame) || !JsonIntegerInput.TryRead(frame, out var id)
                || id is < int.MinValue or > int.MaxValue) return false;
            result = new InspectionArguments(session.GetString()!, context.GetString()!, (int)id, null, null);
            return true;
        }

        private static bool TryReadInspectionArguments(
            IDictionary<string, JsonElement>? arguments,
            bool scopes,
            bool allowFilter,
            out InspectionArguments result)
        {
            result = null!;
            var idName = scopes ? "frameId" : "variablesReference";
            if (arguments is null
                || arguments.Keys.Any(name => name != "debugSessionId" && name != "inspectionContextId" && name != idName
                    && (scopes || name is not ("start" or "count") && !(allowFilter && name == "filter")))
                || !arguments.TryGetValue("debugSessionId", out var sessionIdElement)
                || sessionIdElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionIdElement.GetString())
                || !arguments.TryGetValue("inspectionContextId", out var contextElement)
                || contextElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(contextElement.GetString())
                || contextElement.GetString()!.Length > 128
                || !arguments.TryGetValue(idName, out var idElement)
                || idElement.ValueKind != JsonValueKind.Number
                || !idElement.TryGetInt32(out var id)
                || (!scopes && id <= 0))
            {
                return false;
            }

            int? start = null;
            if (arguments.TryGetValue("start", out var startElement) && startElement.ValueKind != JsonValueKind.Null)
            {
                if (!JsonIntegerInput.TryRead(startElement, out var value) || value is < 0 or > int.MaxValue)
                {
                    return false;
                }
                start = (int)value;
            }

            int? count = null;
            if (arguments.TryGetValue("count", out var countElement) && countElement.ValueKind != JsonValueKind.Null)
            {
                if (!JsonIntegerInput.TryRead(countElement, out var value) || value is < 0 or > int.MaxValue)
                {
                    return false;
                }
                count = (int)value;
            }

            string? filter = null;
            if (arguments.TryGetValue("filter", out var filterElement) && filterElement.ValueKind != JsonValueKind.Null)
            {
                if (filterElement.ValueKind != JsonValueKind.String) return false;
                filter = filterElement.GetString();
            }

            result = new InspectionArguments(sessionIdElement.GetString()!, contextElement.GetString()!, id, start, count, filter);
            return true;
        }

        private static bool TryReadCompositeArguments(IDictionary<string, JsonElement>? input, bool exception, bool legacy, out CompositeArguments result)
        {
            result = null!;
            if (input is null || !input.TryGetValue("debugSessionId", out var id)
                || id.ValueKind != JsonValueKind.String || string.IsNullOrWhiteSpace(id.GetString())) return false;
            var allowed = exception
                ? new[] { "debugSessionId", "maxFrames", "max_frames", "includeVariablesForFrames", "include_variables_for_frames", "maxInnerExceptions", "max_inner_exceptions" }
                : new[] { "debugSessionId", "includeVariables", "include_variables", "includeOutputTail", "include_output_tail" };
            if (input.Keys.Any(key => !allowed.Contains(key))) return false;
            bool ReadOption(string camel, string snake, out JsonElement value)
            {
                var hasCamel = input.TryGetValue(camel, out value);
                var hasSnake = input.TryGetValue(snake, out var alternate);
                if (hasCamel && hasSnake) return false;
                if (hasSnake) value = alternate;
                return true;
            }
            bool ReadInteger(string camel, string snake, int defaultValue, int minimum, int maximum, out int value)
            {
                value = defaultValue;
                if (!ReadOption(camel, snake, out var element)) return false;
                if (element.ValueKind == JsonValueKind.Undefined) return true;
                if (!JsonIntegerInput.TryRead(element, out var parsed) || parsed < 0) return false;
                if (!legacy && (parsed < minimum || parsed > maximum)) return false;
                value = (int)Math.Min(parsed, int.MaxValue);
                return true;
            }
            var frames = exception ? 10 : 5;
            var variableFrames = 1;
            var output = 10;
            var inner = 0;
            if (exception)
            {
                if (!ReadInteger("maxFrames", "max_frames", 10, 1, 20, out frames)
                    || !ReadInteger("includeVariablesForFrames", "include_variables_for_frames", 1, 0, 5, out variableFrames)
                    || !ReadInteger("maxInnerExceptions", "max_inner_exceptions", 0, 0, 5, out inner)) return false;
            }
            else
            {
                if (!ReadOption("includeVariables", "include_variables", out var variables)
                    || variables.ValueKind is not (JsonValueKind.Undefined or JsonValueKind.True or JsonValueKind.False)
                    || !ReadInteger("includeOutputTail", "include_output_tail", 10, 0, 100, out output)) return false;
                variableFrames = variables.ValueKind == JsonValueKind.False ? 0 : 1;
            }
            result = new CompositeArguments(id.GetString()!, frames, variableFrames, output, inner);
            return true;
        }

        private static bool TryReadCallStackArguments(
            IDictionary<string, JsonElement>? arguments,
            bool legacyStack,
            out CallStackArguments result)
        {
            result = null!;
            if (arguments is null
                || arguments.Count is < 1 or > 6
                || arguments.Keys.Any(static name => name is not "debugSessionId" and not "threadId" and not "thread_id" and not "startFrame" and not "levels" and not "includeInspectionContext")
                || !arguments.TryGetValue("debugSessionId", out var sessionIdElement)
                || sessionIdElement.ValueKind != JsonValueKind.String
                || string.IsNullOrWhiteSpace(sessionIdElement.GetString())
                || !TryReadOptionalThread(arguments, out var threadId))
            {
                return false;
            }

            var startFrame = 0U;
            if (arguments.TryGetValue("startFrame", out var startFrameElement)
                && (startFrameElement.ValueKind != JsonValueKind.Number
                    || !startFrameElement.TryGetUInt32(out startFrame)))
            {
                return false;
            }

            var levels = 20U;
            if (arguments.TryGetValue("levels", out var levelsElement)
                && (levelsElement.ValueKind != JsonValueKind.Number
                    || !levelsElement.TryGetUInt32(out levels)
                    || (legacyStack ? levels > int.MaxValue : levels is 0 or > 256)))
            {
                return false;
            }

            var includeInspectionContext = false;
            if (arguments.TryGetValue("includeInspectionContext", out var contextElement))
            {
                if (contextElement.ValueKind is not JsonValueKind.True and not JsonValueKind.False)
                {
                    return false;
                }

                includeInspectionContext = contextElement.GetBoolean();
            }

            result = new CallStackArguments(sessionIdElement.GetString()!, threadId, startFrame, levels, includeInspectionContext);
            return true;
        }

        private static string? ReadElicitedProgram(IDictionary<string, InputResponse>? responses, out bool hasResponse)
        {
            if (responses is null || !responses.TryGetValue(InputRequestId, out var response))
            {
                hasResponse = false;
                return null;
            }

            hasResponse = true;

            var result = response.Deserialize(InputResponse.ElicitResultJsonTypeInfo);
            return result is { IsAccepted: true, Content: { } content }
                && content.TryGetValue("program", out var program)
                && program.ValueKind == JsonValueKind.String
                && !string.IsNullOrWhiteSpace(program.GetString())
                    ? program.GetString()
                    : null;
        }

        private static string CreateToken()
        {
            Span<byte> bytes = stackalloc byte[32];
            RandomNumberGenerator.Fill(bytes);
            var base64 = Convert.ToBase64String(bytes);
            CryptographicOperations.ZeroMemory(bytes);
            return base64.TrimEnd('=').Replace('+', '-').Replace('/', '_');
        }

        private sealed record PreBuildOptions(bool Enabled, string? Project, string Configuration);

        private sealed record StartDebugSuccessContent(
            string kind, string debugSessionId, LifecycleStateContent state,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] IReadOnlyList<DapInitialBreakpoint>? initialBreakpoints,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] LaunchEnvironmentContent? launchEnvironment);

        private sealed record LaunchEnvironmentContent(
            string source, string? profile, string? path, IReadOnlyList<string> variableNames, int appliedCount);

        private static CallToolResult StopSuccess(DapSessionState state) => Result(new
        {
            kind = "stop_debug_success",
            state = new LifecycleStateContent(state.Event, state.StopReason, state.ExitCode),
        }, isError: false);

        private static LifecycleStateContent LifecycleState(DapSessionState state) => new(
            state.Event,
            state.StopReason,
            state.ExitCode,
            state.CurrentThreadId);

        private static CallToolResult NotFound() => Error("debug_session_not_found", "DEBUG_SESSION_NOT_FOUND");

        private static CallToolResult InvalidArguments(string tool) => Result(new
        {
            kind = "invalid_tool_arguments",
            error = "INVALID_TOOL_ARGUMENTS",
            tool,
        }, isError: true);

        private static CallToolResult Error(string kind, string error) => Result(new { kind, error }, isError: true);
        private static CallToolResult BuildFailure(DapBuildResult build)
        {
            const int maximumOutput = 4096;
            static string Tail(string value) => value.Length <= maximumOutput ? value : value[^maximumOutput..];
            return Result(new
            {
                kind = "start_debug_build_failed",
                error = "START_DEBUG_BUILD_FAILED",
                stage = build.Stage,
                exitCode = build.Command.ExitCode,
                stdout = Tail(build.Command.Stdout),
                stderr = Tail(build.Command.Stderr),
                stdoutTruncated = build.Command.Stdout.Length > maximumOutput,
                stderrTruncated = build.Command.Stderr.Length > maximumOutput,
            }, isError: true);
        }

        private static CallToolResult UnknownTool(string tool) => new()
        {
            ResultType = "complete",
            IsError = true,
            Content = [new TextContentBlock { Text = $"Unknown tool: {tool}" }],
        };


        private static CallToolResult Result<T>(T content, bool isError) => new()
        {
            ResultType = "complete",
            IsError = isError,
            Content = [new TextContentBlock { Text = JsonSerializer.Serialize(content) }],
            StructuredContent = JsonSerializer.SerializeToElement(content),
        };

        private static CallToolResult SerializedResult(string serializedContent, bool isError)
        {
            using var document = JsonDocument.Parse(serializedContent);
            return new CallToolResult
            {
                ResultType = "complete",
                IsError = isError,
                Content = [new TextContentBlock { Text = serializedContent }],
                StructuredContent = document.RootElement.Clone(),
            };
        }

        private sealed record LifecycleStateContent(
            string? @event,
            string? stopReason,
            int? exitCode,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? currentThreadId = null);

        private sealed record DebugStateContent(
            string? @event,
            string? stopReason,
            int? exitCode,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? currentThreadId,
            IReadOnlyDictionary<string, DapLoadedSource>? loadedSources,
            bool loadedSourcesComplete);

        private sealed record ThreadsSuccessContent(string kind, IReadOnlyList<DapThread> threads);
        private sealed record CompositeArguments(string SessionId, int MaxFrames, int VariableFrames, int OutputEntries, int InnerExceptions);
        private sealed record CallStackArguments(string SessionId, int? ThreadId, uint StartFrame, uint Levels, bool IncludeInspectionContext);
        private sealed record InspectionArguments(string SessionId, string InspectionContextId, int Id, int? Start, int? Count, string? Filter = null);
        private sealed record TargetedStepArguments(string SessionId, int? ThreadId, int? TargetId, string? InspectionContextId);
        private sealed record ScopesSuccessContent(string kind, string inspectionContextId, IReadOnlyList<DapScope> scopes);
        private sealed record VariablesSuccessContent(string kind, string inspectionContextId, IReadOnlyList<DapVariable> variables);
        private sealed record EvaluateArguments(string SessionId, string InspectionContextId, int FrameId, string Expression);
        private sealed record EvaluateSuccessContent(string kind, string inspectionContextId, string result, string? type, int variablesReference);
        private sealed record SetVariableArguments(string SessionId, string InspectionContextId, int VariablesReference, string Name, string Value);
        private sealed record ExceptionInfoSuccessContent(string kind, JsonElement exception);

        private sealed record CallStackSuccessContent(
            string kind,
            IReadOnlyList<DapStackFrame> frames,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] uint? totalFrames,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] string? inspectionContextId = null,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] IReadOnlyList<FrameSourceLine>? source_context = null);
        private sealed record StepOverSuccessContent(string kind, int threadId);
        private sealed record StepOverTerminalContent(
            string kind,
            string terminal,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? exitCode);
        private sealed record StepOverTimedOutContent(string kind, int threadId, int timeoutSeconds);
        private sealed record ContinueStoppedContent(
            string kind,
            string reason,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? threadId,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] bool? allThreadsStopped);
        private sealed record ContinueTerminalContent(
            string kind,
            string terminal,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? exitCode);
        private sealed record ContinueTimedOutContent(string kind, int threadId, int timeoutSeconds, bool acknowledged);
        private sealed record PauseArguments(string SessionId, int? ThreadId);
        private sealed record PauseAcknowledgedContent(string kind, int threadId);
        private sealed record PauseTerminalContent(
            string kind,
            string terminal,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? exitCode);
        private sealed record BreakpointArguments(string SessionId, string File, int Line);
        private sealed record ExceptionFilterArguments(string SessionId, string[] Filters);
        private sealed record ExceptionFilterVerification(bool verified);
        private sealed record ExceptionFiltersAcknowledgedContent(string kind, string[] filters, ExceptionFilterVerification[]? breakpoints);
        private sealed record BreakpointAddedContent(
            string kind,
            string file,
            int line,
            bool verified,
            [property: JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)] int? actualLine);
        private sealed record BreakpointRemovedContent(string kind, string file, int line, bool removed);

    }

    private static class ToolCatalog
    {
        private const string OptionalStoppedThreadSchema = """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"threadId":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"thread_id":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["threadId","thread_id"]}}]}""";
        private const string OptionalStoppedThreadStrictSessionSchema = """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"threadId":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"thread_id":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["threadId","thread_id"]}}]}""";
        private const string ExactUiId = """{"type":"object","properties":{"automation_id":{"type":"string","minLength":1,"maxLength":256}},"required":["automation_id"],"additionalProperties":false}""";
        private static readonly ToolAnnotations ClosedRead = new() { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false };

        private static readonly ToolAnnotations ClosedReplacement = new() { IdempotentHint = true, OpenWorldHint = false };
        private static readonly ToolAnnotations ClosedChange = new() { OpenWorldHint = false };
        private static readonly ToolAnnotations ClosedDestructive = new() { DestructiveHint = true, OpenWorldHint = false };
        private static readonly ToolAnnotations UncertainEvaluation = new() { ReadOnlyHint = false, IdempotentHint = false, DestructiveHint = true };

        private static class ReleasedCatalog
        {
            internal static readonly ListToolsResult Definitions = CreateLegacyList();
            internal static readonly Dictionary<string, string[]> IntegerFields = Definitions.Tools
                .Where(static tool => tool.InputSchema.TryGetProperty("properties", out _))
                .ToDictionary(static tool => tool.Name, static tool => tool.InputSchema.GetProperty("properties")
                    .EnumerateObject().Where(static field => IsIntegerSchema(field.Value))
                    .Select(static field => field.Name).ToArray(), StringComparer.Ordinal);

            private static bool IsIntegerSchema(JsonElement schema)
            {
                if (schema.TryGetProperty("type", out var type))
                    return type.ValueKind == JsonValueKind.String ? type.ValueEquals("integer") :
                        type.ValueKind == JsonValueKind.Array && type.GetArrayLength() == 2 &&
                        type.EnumerateArray().Any(t => t.ValueEquals("integer")) && type.EnumerateArray().Any(t => t.ValueEquals("null"));
                return schema.TryGetProperty("anyOf", out var variants) && variants.GetArrayLength() == 2 &&
                    variants.EnumerateArray().Any(v => v.TryGetProperty("type", out var t) && t.ValueEquals("integer")) &&
                    variants.EnumerateArray().Any(v => v.TryGetProperty("type", out var t) && t.ValueEquals("null"));
            }

            internal static readonly Dictionary<string, JsonElement> ProjectedInputs = Definitions.Tools
                .Where(static tool => tool.InputSchema.TryGetProperty("additionalProperties", out var extra) &&
                    extra.ValueKind == JsonValueKind.True)
                .ToDictionary(static tool => tool.Name, static tool => tool.InputSchema.GetProperty("properties"), StringComparer.Ordinal);
            internal static readonly HashSet<string> StructuredTools = Definitions.Tools
                .Where(static tool => tool.OutputSchema.HasValue).Select(static tool => tool.Name).ToHashSet(StringComparer.Ordinal);
            internal static readonly Dictionary<string, string[]> RequiredInputs = Definitions.Tools
                .Where(static tool => tool.OutputSchema.HasValue || tool.Name is "ui_collapse" or "ui_expand" or
                    "ui_get_selected_item" or "ui_property" or "ui_select_items" or "ui_set_value" or
                    FlaUIBridge.Commands.NativeUiActionContract.ToolRealize or FlaUIBridge.Commands.NativeUiActionContract.ToolFileDialog or
                    FlaUIBridge.Commands.NativeUiGridContract.ToolGrid)
                .Where(static tool => tool.InputSchema.TryGetProperty("required", out _))
                .ToDictionary(static tool => tool.Name, static tool => tool.InputSchema.GetProperty("required")
                    .EnumerateArray().Select(static field => field.GetString()!).ToArray(), StringComparer.Ordinal);
        }

        internal static ListToolsResult LegacyList() => new() { Tools = ReleasedCatalog.Definitions.Tools };

        internal static bool TryBindLegacyIntegers(string name, JsonObject arguments)
        {
            if (!ReleasedCatalog.IntegerFields.TryGetValue(name, out var keys)) return true;
            // JsonObject materializes its dictionary lazily and rejects duplicate names here.
            try { _ = arguments.Count; }
            catch (ArgumentException) { return false; }
            foreach (var key in keys)
            {
                if (arguments[key] is not JsonValue field) continue;
                if (field.TryGetValue<bool>(out var flag)) arguments[key] = flag ? 1 : 0;
                else if (field.GetValueKind() == JsonValueKind.String)
                {
                    string text;
                    try { text = field.GetValue<string>(); }
                    catch (InvalidOperationException) { continue; }
                    if (JsonIntegerInput.ParseLegacyInteger(text) is { } number) arguments[key] = number;
                }
            }
            return true;
        }

        internal static bool ProjectsLegacyArguments(string name) => ReleasedCatalog.ProjectedInputs.ContainsKey(name);

        internal static Dictionary<string, JsonElement> LegacyArguments(string name, IDictionary<string, JsonElement>? supplied)
        {
            if (supplied is null || supplied.Count == 0) return new(StringComparer.Ordinal);
            if (!ReleasedCatalog.ProjectedInputs.TryGetValue(name, out var properties))
                return new(supplied, StringComparer.Ordinal);

            // Python ignores extra keys. Never forward them as native session or adapter arguments.
            var arguments = new Dictionary<string, JsonElement>(StringComparer.Ordinal);
            foreach (var (key, value) in supplied)
                if (properties.TryGetProperty(key, out _)) arguments.Add(key, value);
            return arguments;
        }

        internal static bool IsReleasedEncoding(string? version) =>
            version is not null && string.CompareOrdinal(version, "2026-07-28") < 0;

        internal static CallToolResult? CheckReleasedInput(string name, IDictionary<string, JsonElement>? arguments)
        {
            if (name == "get_output_tail" && arguments is not null && arguments.TryGetValue("lines", out var lines)
                && !JsonIntegerInput.TryRead(lines, out _))
                return new CallToolResult
                {
                    IsError = true,
                    Content = [new TextContentBlock { Text = "Error executing tool get_output_tail: 1 validation error for get_output_tailArguments\nlines\n  Input should be a valid integer" }]
                };
            if (!ReleasedCatalog.RequiredInputs.TryGetValue(name, out var fields)) return null;
            foreach (var key in fields)
                if (arguments?.ContainsKey(key) != true)
                    return new CallToolResult
                    {
                        IsError = true,
                        Content = [new TextContentBlock { Text = $"Invalid arguments for {name}: missing required field '{key}'." }]
                    };
            return null;
        }

        internal static CallToolResult EncodeLegacyResult(string name, CallToolResult result, string? protocolVersion)
        {
            if (IsReleasedEncoding(protocolVersion) ||
                (protocolVersion is null && (IsLegacySnapshotTool(name) || IsLegacyEventTool(name))))
            {
                result.ResultType = null;
                if (result.IsError == true || !ReleasedCatalog.StructuredTools.Contains(name)) result.StructuredContent = null;
            }
            return result;
        }

        private static ListToolsResult CreateLegacyList() => new()
        {
            Tools =
            [
                Tool("ui_get_window_tree", "Read the top-level windows and bounded UI trees of the original debuggee without taking focus.", """{"properties":{"max_children":{"default":50,"title":"Max Children","type":"integer"},"max_depth":{"default":3,"title":"Max Depth","type":"integer"}},"title":"ui_get_window_treeArguments","type":"object"}""", new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_switch_window", "Select an owned top-level window by AutomationId or name for subsequent discovery.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"}},"title":"ui_switch_windowArguments","type":"object"}""", new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false }),
                Tool("ui_clipboard_read", "Read Unicode text from the system clipboard.", """{"properties":{},"title":"ui_clipboard_readArguments","type":"object"}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("ui_clipboard_write", "Write Unicode text to the system clipboard and report its UTF-16 length.", """{"properties":{"text":{"title":"Text","type":"string"}},"required":["text"],"title":"ui_clipboard_writeArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_text", "Read one selected element, observe or assert its selection, or replace an exact provider value with verified readback. Replacement requires replacement_mode=provider_value; no keyboard or pointer input.", """{"properties":{"action":{"title":"Action","type":"string"},"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"replacement_mode":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Replacement Mode"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"selection_end":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Selection End"},"selection_start":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Selection Start"},"text":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Text"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["action"],"title":"ui_textArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_query", "Read selected fields of matching elements in the selected owned window.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"fields":{"items":{"type":"string"},"title":"Fields","type":"array"},"max_results":{"default":20,"title":"Max Results","type":"integer"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["fields"],"title":"ui_queryArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_snapshot", "Capture a named field-limited UI snapshot.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"fields":{"items":{"type":"string"},"title":"Fields","type":"array"},"max_results":{"default":20,"title":"Max Results","type":"integer"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"snapshot":{"title":"Snapshot","type":"string"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["snapshot","fields"],"title":"ui_snapshotArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_diff", "Diff two named UI snapshots.", """{"properties":{"after":{"title":"After","type":"string"},"before":{"title":"Before","type":"string"},"fields":{"items":{"type":"string"},"title":"Fields","type":"array"}},"required":["before","after","fields"],"title":"ui_diffArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_events", "Start, read, or stop a bounded selector-scoped UI event buffer.", """{"properties":{"action":{"title":"Action","type":"string"},"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"buffer_id":{"title":"Buffer Id","type":"string"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"fields":{"anyOf":[{"items":{"type":"string"},"type":"array"},{"type":"null"}],"default":null,"title":"Fields"},"max_events":{"default":20,"title":"Max Events","type":"integer"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["action","buffer_id"],"title":"ui_eventsArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_monitor_start", "Start a selector-scoped semantic UI monitor.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"fields":{"anyOf":[{"items":{"type":"string"},"type":"array"},{"type":"null"}],"default":null,"title":"Fields"},"max_events":{"default":20,"title":"Max Events","type":"integer"},"monitor_id":{"title":"Monitor Id","type":"string"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["monitor_id"],"title":"ui_monitor_startArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_monitor_poll", "Poll a semantic UI monitor once and return cursor-filtered events.", """{"properties":{"after_cursor":{"default":0,"title":"After Cursor","type":"integer"},"monitor_id":{"title":"Monitor Id","type":"string"}},"required":["monitor_id"],"title":"ui_monitor_pollArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_monitor_wait", "Wait for a semantic UI monitor event or return a bounded timeout.", """{"properties":{"after_cursor":{"default":0,"title":"After Cursor","type":"integer"},"monitor_id":{"title":"Monitor Id","type":"string"},"poll_interval_ms":{"default":100,"title":"Poll Interval Ms","type":"integer"},"timeout_ms":{"default":1000,"title":"Timeout Ms","type":"integer"}},"required":["monitor_id"],"title":"ui_monitor_waitArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_monitor_events", "Return retained semantic UI monitor history without polling.", """{"properties":{"after_cursor":{"default":0,"title":"After Cursor","type":"integer"},"monitor_id":{"title":"Monitor Id","type":"string"}},"required":["monitor_id"],"title":"ui_monitor_eventsArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_find_element", "Find an element by selector inside the selected owned window. Observe the element before an action.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_find_elementArguments","type":"object"}""", new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_wait_for", "Wait for a matching element in the selected owned window.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"timeout":{"default":5,"title":"Timeout","type":"number"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_wait_forArguments","type":"object"}""", new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_maximize_window", "Maximize a top-level window via WindowPattern.\n\n        Args:\n            window_title: Match a unique partial title, or omit to use the explicitly selected window, otherwise the initial bound window.\n        ", """{"properties":{"window_title":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Window Title"}},"title":"ui_maximize_windowArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_minimize_window", "Minimize a top-level window via WindowPattern.\n\n        Args:\n            window_title: Match a unique partial title, or omit to use the explicitly selected window, otherwise the initial bound window.\n        ", """{"properties":{"window_title":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Window Title"}},"title":"ui_minimize_windowArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_move_window", "Move a window to screen coordinates (x, y) via TransformPattern.\n\n        Returns {moved: false, reason: \"...\"} if the window cannot be moved\n        (CanMove = false). Does NOT raise an exception in that case.\n\n        Args:\n            x: Target screen X coordinate for the window's top-left corner.\n            y: Target screen Y coordinate for the window's top-left corner.\n            window_title: Match a unique partial title, or omit to use the explicitly selected window, otherwise the initial bound window.\n        ", """{"properties":{"window_title":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Window Title"},"x":{"title":"X","type":"integer"},"y":{"title":"Y","type":"integer"}},"required":["x","y"],"title":"ui_move_windowArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_resize_window", "Resize a window to the given dimensions via TransformPattern.\n\n        Returns {resized: false, reason: \"...\"} if the window cannot be resized\n        (CanResize = false). Does NOT raise an exception in that case.\n\n        Args:\n            width: Target window width in pixels.\n            height: Target window height in pixels.\n            window_title: Match a unique partial title, or omit to use the explicitly selected window, otherwise the initial bound window.\n        ", """{"properties":{"height":{"title":"Height","type":"integer"},"width":{"title":"Width","type":"integer"},"window_title":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Window Title"}},"required":["width","height"],"title":"ui_resize_windowArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_close_window", "Close a top-level window via WindowPattern.\n\n        Closing the selected window invalidates operations on it.\n\n        Args:\n            window_title: Match a unique partial title, or omit to use the explicitly selected window, otherwise the initial bound window.\n        ", """{"properties":{"window_title":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Window Title"}},"title":"ui_close_windowArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_restore_window", "Restore a minimized or maximized window to normal state via WindowPattern.\n\n        Args:\n            window_title: Match a unique partial title, or omit to use the explicitly selected window, otherwise the initial bound window.\n        ", """{"properties":{"window_title":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Window Title"}},"title":"ui_restore_windowArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativePhysicalClick.HoverTool, "Move the real pointer over one uniquely resolved foreground UI element.", NativePhysicalClick.HoverSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_bring_to_front", "Request foreground once and report the final point-in-time evidence.", """{"properties":{},"title":"ui_bring_to_frontArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("ui_set_focus", "Set keyboard focus on the verified control in the owned window. XPath can confirm an exact attribute alongside an ordinary selector; it cannot select a control by itself.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_set_focusArguments","type":"object"}""", new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false }),
                Tool("ui_focus", "Read bounded focus evidence for a selector without moving focus.", """{"properties":{"action":{"title":"Action","type":"string"},"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["action"],"title":"ui_focusArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_get_focused_element", "Get information about the currently focused UI element.\n\n        Returns the focused element's automationId, name, controlType, and value.\n        Useful for verifying focus state after ui_set_focus or tab navigation.\n\n        Note: Returns focus within the app window, not always OS-level dialogs.\n        ", """{"properties":{},"title":"ui_get_focused_elementArguments","type":"object"}""", new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false, ReadOnlyHint = true }),
                Tool("ui_click", "Click a unique control in the owned selected window. An exact AutomationId uses InvokePattern when available, otherwise a guarded physical click. Compound selectors use guarded physical input.", """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_clickArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeTextKeys.Targeted, "Send text and named keys to a verified control in the selected window.", NativeTextKeys.TargetedSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeTextKeys.Focused, "Send text and named keys to the current verified focus without another selector search.", NativeTextKeys.FocusedSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeTextKeys.Batch, "Send ordered key strings to one verified receiver with a delay between nonempty entries.", NativeTextKeys.BatchSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeKeySequence.Tool, "Send scoped keys while holding modifiers and report cleanup evidence. NUMPADENTER and ordinary ENTER use distinct scan-code flags.", NativeKeySequence.Schema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeHeldModifiers.Hold, "Hold modifiers across subsequent UI input calls.", NativeHeldModifiers.HoldSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeHeldModifiers.Release, "Release held modifiers or all held modifiers.", NativeHeldModifiers.ReleaseSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeHeldModifiers.Read, "Inspect currently held modifiers.", NativeHeldModifiers.ReadSchema, new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool(NativePhysicalClick.Tool, "Physically left-click the verified owned window at signed absolute screen coordinates.", NativePhysicalClick.Schema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativePhysicalClick.AnnotatedTool, "Physically left-click a numbered mark from the last annotated screenshot. A stale generation or a changed receiver is refused before clicking.", NativePhysicalClick.AnnotatedSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativePhysicalClick.RightTool, "Physically right-click the verified control in the owned window.", NativePhysicalClick.GestureSchema(NativePhysicalClick.RightTool), new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativePhysicalClick.DragTool, NativePhysicalClick.DragDescription, NativePhysicalClick.DragSchema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativePhysicalClick.DoubleTool, "Physically double-click the verified control in the owned window.", NativePhysicalClick.GestureSchema(NativePhysicalClick.DoubleTool), new ToolAnnotations { OpenWorldHint = false }),
                Tool(NativeProviderScroll.Tool, NativeProviderScroll.Description, NativeProviderScroll.Schema, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiPropertyContract.ToolProperty, FlaUIBridge.Commands.NativeUiPropertyContract.DescriptionProperty, FlaUIBridge.Commands.NativeUiPropertyContract.SchemaProperty, new ToolAnnotations { OpenWorldHint = false, ReadOnlyHint = true }),
                Tool(FlaUIBridge.Commands.NativeUiPropertyContract.ToolText, FlaUIBridge.Commands.NativeUiPropertyContract.DescriptionText, FlaUIBridge.Commands.NativeUiPropertyContract.SchemaText, new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false, ReadOnlyHint = true }),
                Tool(FlaUIBridge.Commands.NativeUiGridContract.ToolGrid, FlaUIBridge.Commands.NativeUiGridContract.DescriptionGrid, FlaUIBridge.Commands.NativeUiGridContract.SchemaGrid, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiSelectionContract.ToolSelectedItem, FlaUIBridge.Commands.NativeUiSelectionContract.DescriptionSelectedItem, FlaUIBridge.Commands.NativeUiSelectionContract.SchemaSelectedItem, new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false, ReadOnlyHint = true }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolToggle, FlaUIBridge.Commands.NativeUiActionContract.DescriptionToggle, FlaUIBridge.Commands.NativeUiActionContract.SchemaToggle, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolExpand, FlaUIBridge.Commands.NativeUiActionContract.DescriptionExpand, FlaUIBridge.Commands.NativeUiActionContract.SchemaExpand, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolCollapse, FlaUIBridge.Commands.NativeUiActionContract.DescriptionCollapse, FlaUIBridge.Commands.NativeUiActionContract.SchemaCollapse, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolSetValue, FlaUIBridge.Commands.NativeUiActionContract.DescriptionSetValue, FlaUIBridge.Commands.NativeUiActionContract.SchemaSetValue, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolSelectItems, FlaUIBridge.Commands.NativeUiActionContract.DescriptionSelectItems, FlaUIBridge.Commands.NativeUiActionContract.SchemaSelectItems, new ToolAnnotations { OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolRealize, FlaUIBridge.Commands.NativeUiActionContract.DescriptionRealize, FlaUIBridge.Commands.NativeUiActionContract.SchemaRealize, new ToolAnnotations { IdempotentHint = true, OpenWorldHint = false }),
                Tool(FlaUIBridge.Commands.NativeUiActionContract.ToolFileDialog, FlaUIBridge.Commands.NativeUiActionContract.DescriptionFileDialog, FlaUIBridge.Commands.NativeUiActionContract.SchemaFileDialog, new ToolAnnotations { IdempotentHint = false, OpenWorldHint = false }),
                Tool("ui_invoke", "Invoke the selected control through InvokePattern. A prior observation remains pinned. No physical click or automatic retry.", FlaUIBridge.Commands.NativeUiActionContract.SchemaInvoke, new ToolAnnotations { ReadOnlyHint = false, OpenWorldHint = false }),
                Tool("ui_take_annotated_screenshot", "Capture the original or explicitly selected owned window and draw numbered UI element boxes. Returns an inline WebP preview, a session-owned HD file, and a compact or full element index.", ObservedWindowScreenshot.AnnotatedInputSchema, new ToolAnnotations { IdempotentHint = true, ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("ui_take_screenshot", "Return a full-window inline WebP preview and a session-owned HD file of the original main window or the explicitly selected main window. Both honor max_width without upscaling (default 1568). Unrecognized format names use WebP. NETCOREDBG_SCREENSHOT_QUALITY sets lossy HD quality (default 80); preview quality is always 80. Eligible evidence capture may briefly activate the original owned window for one verified BitBlt after a probable-black PrintWindow and restore the previous foreground window.", ObservedWindowScreenshot.InputSchema, new ToolAnnotations { ReadOnlyHint = false, OpenWorldHint = false }),
                Tool("start_debug", "Start one implicit native session. pre_build defaults to true and requires build_project; stealth_mode defaults to false.", """{"type":"object","properties":{"program":{"type":"string","minLength":1},"cwd":{"type":["string","null"],"default":null},"args":{"type":["array","null"],"items":{"type":"string"},"default":null},"env":{"type":["object","null"],"default":null},"launch_profile":{"type":["string","null"],"default":null},"stop_at_entry":{"type":"boolean","default":false},"pre_build":{"type":"boolean","default":true},"build_project":{"type":["string","null"],"default":null},"build_configuration":{"type":"string","minLength":1,"default":"Debug","description":"Project configuration name, such as Debug, Release or Staging."},"stealth_mode":{"type":"boolean","default":false}},"required":["program"],"additionalProperties":false}"""),
                Tool("inspect_debug_launch_compatibility", "Inspect target and active dbgshim versions without launching. Native launch does not automatically select cached shims.", """{"type":"object","properties":{"program":{"type":"string","minLength":1}},"required":["program"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_validate_plan", "Validate a supported native runtime-smoke plan without running it. Supply either an inline plan or an in-project UTF-8 JSON or YAML plan_path. Relative plan paths resolve from the server working directory. file.json, debug.evaluate, debug.tracepoint and process.metric accept before and after. process.metric samples a supported live owned Windows or Linux debug target. oracle_pack accepts file, output, evaluation, tracepoints, process metrics and app diagnostic sources. Output probes and oracle packs also accept before and after.", """{"type":"object","properties":{"plan":{"type":["object","null"],"default":null},"plan_path":{"type":["string","null"],"default":null}},"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("run_runtime_smoke", "Run a supported inline runtime-smoke plan. debug.evaluate and debug.tracepoint can execute code in the owned debug session.", """{"type":"object","properties":{"plan":{"type":"object"}},"required":["plan"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("ui_send_system_event", "Send a supported system event through the active UI backend.", """{"properties":{"event":{"title":"Event","type":"string"},"mode":{"default":"toggle","title":"Mode","type":"string"}},"required":["event"],"title":"ui_send_system_eventArguments","type":"object"}""", new ToolAnnotations { OpenWorldHint = false }),
                Tool("runtime_smoke_validate_probe", "Validate a supported runtime-smoke probe without taking debugger actions. Use agent_mode for a follow-up request.", """{"type":"object","properties":{"probe":{"type":"object"},"name":{"type":["string","null"],"default":null},"phase":{"type":"string","default":"after"},"budgets":{"type":["object","null"],"default":null},"debug_preflight":{"type":"boolean","default":false},"tracepoint_guard":{"type":["object","null"],"default":null},"agent_mode":{"type":"boolean","default":false}},"required":["probe"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_run_probe", "Start a durable runtime-smoke probe. Tracepoint guards remove only points created by their case. Use agent_mode for a follow-up request.", """{"type":"object","properties":{"probe":{"type":"object"},"name":{"type":["string","null"],"default":null},"phase":{"type":"string","default":"after"},"budgets":{"type":["object","null"],"default":null},"debug_preflight":{"type":"boolean","default":false},"tracepoint_guard":{"type":["object","null"],"default":null},"agent_mode":{"type":"boolean","default":false}},"required":["probe"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_run_plan", "Start a supported native runtime-smoke plan. Evaluation can execute code. Supply either an inline plan or an in-project UTF-8 JSON or YAML plan_path. Relative plan paths resolve from the server working directory. Use agent_mode for a follow-up request.", """{"type":"object","properties":{"plan":{"type":["object","null"],"default":null},"plan_path":{"type":["string","null"],"default":null},"agent_mode":{"type":"boolean","default":false}},"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_get_result", "Get a retained native runtime-smoke result owned by this mux client.", """{"type":"object","properties":{"run_id":{"type":"string","minLength":1}},"required":["run_id"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_wait_for_result", "Wait for an owned runtime-smoke result and its bounded evidence. Use agent_mode for a follow-up request.", """{"type":"object","properties":{"run_id":{"type":"string","minLength":1},"timeout_ms":{"type":"integer","minimum":0,"maximum":2147483647,"default":1000},"poll_interval_ms":{"type":"integer","minimum":0,"maximum":2147483647,"default":100},"after_cursor":{"type":"integer","minimum":0,"default":0},"event_limit":{"type":"integer","minimum":0,"maximum":2147483647,"default":50},"agent_mode":{"type":"boolean","default":false}},"required":["run_id"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_stop", "Cancel or join an owned native runtime-smoke run; an undrained run stays nonfinal.", """{"type":"object","properties":{"run_id":{"type":"string","minLength":1}},"required":["run_id"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_start", "Start a supported inline runtime-smoke plan as a durable run.", """{"type":"object","properties":{"plan":{"type":"object"}},"required":["plan"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_evidence_bundle", "Read bounded evidence for an owned native runtime-smoke run. Use agent_mode for a follow-up request.", """{"type":"object","properties":{"run_id":{"type":"string","minLength":1},"after_cursor":{"type":"integer","minimum":0,"default":0},"event_limit":{"type":"integer","minimum":0,"maximum":2147483647,"default":50},"agent_mode":{"type":"boolean","default":false}},"required":["run_id"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_tail_events", "Read bounded lifecycle events for an owned native runtime-smoke run.", """{"type":"object","properties":{"run_id":{"type":"string","minLength":1},"after_cursor":{"type":"integer","minimum":0,"default":0},"limit":{"type":"integer","minimum":0,"maximum":2147483647,"default":50}},"required":["run_id"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_mark_event_cursor", "Mark an owned lifecycle cursor and optional output, trace and diagnostic positions. Agent mode includes all available sources unless explicitly excluded.", """{"type":"object","properties":{"run_id":{"type":"string","minLength":1},"agent_mode":{"type":"boolean","default":false},"include_debug_output":{"type":["boolean","null"],"default":null},"include_trace_source":{"type":["boolean","null"],"default":null},"include_app_diagnostics":{"type":["boolean","null"],"default":null}},"required":["run_id"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_get_event_delta", "Read bounded lifecycle, debugger output, trace and diagnostic entries after an owned cursor. Use agent_mode for a follow-up request.", """{"type":"object","properties":{"cursor":{"type":"object"},"event_limit":{"type":"integer","minimum":0,"maximum":2147483647,"default":50},"agent_mode":{"type":"boolean","default":false}},"required":["cursor"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("runtime_smoke_cleanup_contract", "Check native runtime-smoke cleanup; unconfirmed cleanup remains blocked.", """{"type":"object","properties":{},"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("attach_debug", "Attach to an existing local process (Windows or qualified Linux x64 stock CLR transport). Stop never terminates an attached target; CLR detach may remain unconfirmed.", """{"type":"object","properties":{"process_id":{"type":"integer","minimum":1,"maximum":2147483647}},"required":["process_id"],"additionalProperties":false}"""),
                Tool("restart_debug", "Restart with the saved launch configuration; rebuild defaults to true and requires build_project.", """{"type":"object","properties":{"rebuild":{"type":"boolean","default":true}},"additionalProperties":false}"""),
                Tool("terminate_debug", "Terminate the owned debuggee or disconnect if terminate is unsupported.", """{"type":"object","properties":{},"additionalProperties":false}""", ClosedDestructive),
                Tool("apply_code_change", "Apply sequential same-line Edit-and-Continue deltas while the source and observed module state remain compatible. Windows and an EnC-enabled debugger are required; unconfirmed outcomes are not retried.", """{"type":"object","properties":{"file":{"type":"string","minLength":1},"edits":{"type":"array","items":{"type":"object","properties":{"start_line":{"type":"integer"},"end_line":{"type":"integer"},"new_text":{"type":"string"}},"required":["start_line","end_line","new_text"]}}},"required":["file","edits"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }, dictionaryOutput: true),
                Tool("cleanup_processes", "View process observations or join captured cleanup owners. PIDs do not authorize termination; attached detach remains unconfirmed.", """{"type":"object","properties":{"force":{"type":"boolean","default":false}},"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("get_debug_state", "Read observed implicit session state. Inventories are not atomic; active debuggee liveness and unobserved threads remain null. Unavailable or oversized details return only execution state with a warning.", """{"type":"object","properties":{},"additionalProperties":true}""", ClosedRead),
                Tool("debuggee_activity", "Observe DAP events and trace entries during a bounded running-session window.", """{"type":"object","properties":{"window_ms":{"type":"integer","minimum":1,"maximum":30000,"default":1000}},"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("verify_debug_freshness", "Compare recorded DAP process metadata, observed inventories, workspace and artifact paths; a recorded PID does not prove liveness or process identity.", """{"type":"object","properties":{"expected_process_id":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647,"default":null},"expected_process_name":{"type":["string","null"],"default":null},"expected_workspace":{"type":["string","null"],"default":null},"expected_sources":{"type":["array","null"],"items":{"type":"string"},"default":null},"expected_modules":{"type":["array","null"],"items":{"type":"string"},"default":null},"expected_artifacts":{"type":["array","null"],"items":{"type":"string"},"default":null},"require_active_process":{"type":"boolean","default":false}},"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("get_threads", "Get threads from the implicit session.", """{"type":"object","properties":{},"additionalProperties":true}""", ClosedRead),
                Tool("get_call_stack", "Read the call stack of a stopped thread. Omit levels for 20 frames or use 0 for all frames within the response size limit.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"]},"levels":{"default":20,"type":"integer","minimum":0,"maximum":2147483647}},"additionalProperties":true}""", ClosedRead),
                Tool("add_breakpoint", "Set a source breakpoint; requested options require advertised adapter support and are not proof of enforcement.", """{"type":"object","properties":{"file":{"type":"string","minLength":1},"line":{"type":"integer","minimum":1,"maximum":2147483647},"condition":{"default":null,"type":["string","null"]},"hit_condition":{"default":null,"type":["string","null"]}},"required":["file","line"],"additionalProperties":false}""", ClosedChange),
                Tool("remove_breakpoint", "Remove a requested source breakpoint.", """{"type":"object","properties":{"file":{"type":"string","minLength":1},"line":{"type":"integer","minimum":1,"maximum":2147483647}},"required":["file","line"],"additionalProperties":false}""", ClosedReplacement),
                Tool("add_function_breakpoint", "Set a function breakpoint; adapter support for function breakpoints is required while active. Conditions may be ignored by the adapter.", """{"type":"object","properties":{"function_name":{"type":"string"},"condition":{"default":null,"type":["string","null"]},"hit_condition":{"default":null,"type":["string","null"]}},"required":["function_name"],"additionalProperties":false}""", ClosedChange),
                Tool("remove_function_breakpoint", "Remove a requested function breakpoint by exact name.", """{"type":"object","properties":{"function_name":{"type":"string"}},"required":["function_name"],"additionalProperties":false}""", ClosedReplacement),
                Tool("list_breakpoints", "List source breakpoint and armed tracepoint locations with observed verification and hit counts. Global listing also includes function breakpoints.", """{"type":"object","properties":{"file":{"default":null,"type":["string","null"]}},"additionalProperties":false}""", ClosedRead),
                Tool("add_tracepoint", "Add an owner-guarded source tracepoint; ambiguous hits remain stopped and uncertain evaluations are not retried.", """{"type":"object","properties":{"file":{"type":"string","minLength":1},"line":{"type":"integer","minimum":1,"maximum":2147483647},"expression":{"type":"string"}},"required":["file","line","expression"],"additionalProperties":false}""", ClosedChange),
                Tool("remove_tracepoint", "Remove a tracepoint while preserving a coincident user breakpoint.", """{"type":"object","properties":{"tracepoint_id":{"type":"string"}},"required":["tracepoint_id"],"additionalProperties":false}""", ClosedChange),
                Tool("instrumentation_group_create", "Create a named group of source breakpoints and tracepoints.", """{"type":"object","properties":{"name":{"type":"string"},"breakpoints":{"default":null,"type":["array","null"],"items":{"type":"object"}},"tracepoints":{"default":null,"type":["array","null"],"items":{"type":"object"}}},"required":["name"],"additionalProperties":false}""", ClosedDestructive),
                Tool("instrumentation_group_inspect", "Inspect a named group's breakpoint hits and trace logs.", """{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("instrumentation_group_clear", "Remove only the named group's instrumentation.", """{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("get_trace_log", "Read bounded process-local trace entries; entries are retained across stop.", """{"type":"object","properties":{"since":{"default":null,"type":["number","null"]},"tracepoint_id":{"default":null,"type":["string","null"]}},"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("mark_trace_cursor", "Mark a process-local trace-log boundary, optionally filtered by tracepoint.", """{"type":"object","properties":{"tracepoint_id":{"default":null,"type":["string","null"]}},"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("get_trace_delta", "Read entries after a trace cursor or monotonic timestamp; stale marks report lost retention.", """{"type":"object","properties":{"cursor":{"type":["object","number","null"]},"limit":{"default":null,"type":["integer","null"]},"tracepoint_id":{"default":null,"type":["string","null"]}},"required":["cursor"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, OpenWorldHint = false }),
                Tool("clear_trace_log", "Clear retained trace entries with owner permission.", """{"type":"object","properties":{},"additionalProperties":false}""", ClosedDestructive),
                Tool("clear_breakpoints", "Clear source breakpoints for one file, or all source and function breakpoints. Uncertain writes are not retried.", """{"type":"object","properties":{"file":{"default":null,"type":["string","null"]}},"additionalProperties":false}""", ClosedDestructive),
                Tool("debug_hygiene_preflight", "Clear scoped direct instrumentation and report remaining points; group owners are preserved and unconfirmed writes are not retried.", """{"type":"object","properties":{"file":{"type":["string","null"],"default":null},"clear_breakpoints":{"type":"boolean","default":true},"clear_trace_log":{"type":"boolean","default":true},"clear_exception_filters":{"type":"boolean","default":false}},"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }),
                Tool("get_scopes", "Get scopes for the selected frame. The first stop defaults to the top frame. Select a fresh stack after execution.", """{"type":"object","properties":{"frame_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"additionalProperties":true}""", ClosedRead),
                Tool("get_variables", "Get variables for a reference in the current stopped context. The adapter can filter named or indexed children before paging.", """{"type":"object","properties":{"variables_reference":{"type":"integer","minimum":1,"maximum":2147483647},"filter":{"default":null,"type":["string","null"]},"start":{"default":null,"type":["integer","null"],"minimum":0,"maximum":2147483647},"count":{"default":null,"type":["integer","null"],"minimum":0,"maximum":2147483647}},"required":["variables_reference"],"additionalProperties":true}"""),
                Tool("evaluate_expression", "Evaluate in the current stopped context. Undeclared fields are ignored and cannot select a session or frame. Expressions may mutate the debuggee; mux ownership is required and uncertain writes are not retried.", """{"type":"object","properties":{"expression":{"type":"string"},"frame_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"required":["expression"],"additionalProperties":true}""", UncertainEvaluation),
                Tool("quick_evaluate", "Pause a running owned session, evaluate once and resume only the same observed pause stop. Uncertain actions are not retried.", """{"type":"object","properties":{"expression":{"type":"string"},"frame_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"required":["expression"],"additionalProperties":false}""", UncertainEvaluation),
                Tool("set_variable", "Set a variable in the selected stopped context; select a fresh stack afterwards. Uncertain writes must not be retried automatically.", """{"type":"object","properties":{"variables_reference":{"type":"integer","minimum":1,"maximum":2147483647},"name":{"type":"string"},"value":{"type":"string"}},"required":["variables_reference","name","value"],"additionalProperties":false}"""),
                Tool("configure_exceptions", "Replace exception filters with owner permission. Omitted or null filters select an empty list.", """{"type":"object","properties":{"filters":{"default":null,"type":["array","null"],"items":{"type":"string"}}},"additionalProperties":false}""", ClosedChange),
                Tool("get_exception_info", "Read exception information for the observed stopped context and optional thread.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"additionalProperties":false}""", ClosedRead),
                Tool("get_stop_context", "Read the implicit stopped context with bounded frames, first-scope locals, observed breakpoint hit counts and recent output. Pending or unavailable hit counts are refused.", """{"type":"object","properties":{"include_variables":{"default":true,"type":"boolean"},"include_output_tail":{"default":10,"type":"integer","minimum":0}},"additionalProperties":false}"""),
                Tool("get_exception_context", "Read the implicit exception context. Set max_frames to 0 for all frames within the response budget. Inner exception evaluation defaults to depth 5, may execute code and requires mux ownership; uncertain outcomes are not retried. Available scopes are included for selected frames within native bounds.", """{"type":"object","properties":{"max_frames":{"default":10,"type":"integer","minimum":0},"include_variables_for_frames":{"default":1,"type":"integer","minimum":0},"max_inner_exceptions":{"default":5,"type":"integer","minimum":0}},"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = false, IdempotentHint = false, DestructiveHint = true }),
                Tool("create_snapshot", "Capture all current-frame scope variables in a process-local snapshot; requires mux ownership. Oversized snapshots are refused.", """{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}"""),
                Tool("list_snapshots", "List process-local snapshots in creation order.", """{"type":"object","properties":{},"additionalProperties":true}""", ClosedRead),
                Tool("diff_snapshots", "Compare named process-local snapshots in sorted name order.", """{"type":"object","properties":{"name1":{"type":"string"},"name2":{"type":"string"}},"required":["name1","name2"],"additionalProperties":false}""", ClosedRead),
                Tool("analyze_collection", "Analyze bounded variables in the selected stopped context; mux ownership is required.", """{"type":"object","properties":{"variables_reference":{"type":"integer","minimum":1,"maximum":2147483647},"sample_size":{"default":5,"type":"integer","minimum":1}},"required":["variables_reference"],"additionalProperties":false}"""),
                Tool("summarize_object", "Summarize a bounded object graph in the selected stopped context; mux ownership is required.", """{"type":"object","properties":{"variables_reference":{"type":"integer","minimum":1,"maximum":2147483647},"max_depth":{"default":2,"type":"integer"},"max_properties":{"default":50,"type":"integer"}},"required":["variables_reference"],"additionalProperties":false}"""),
                Tool("get_modules", "Read the bounded module event inventory for the implicit session.", """{"type":"object","properties":{},"additionalProperties":true}""", ClosedRead),
                Tool("get_progress", "Read the bounded progress event inventory for the implicit session.", """{"type":"object","properties":{},"additionalProperties":true}""", ClosedRead),
                Tool("get_loaded_sources", "Query and refresh loaded sources when the debugger supports it.", """{"type":"object","properties":{},"additionalProperties":true}""", ClosedRead),
                Tool("read_memory", "Read memory when the adapter advertises supportsReadMemoryRequest; count defaults to zero.", """{"type":"object","properties":{"memory_reference":{"type":"string","minLength":1},"offset":{"type":"integer","minimum":-2147483648,"maximum":2147483647,"default":0},"count":{"type":"integer","minimum":0,"maximum":2147483647,"default":0}},"required":["memory_reference"],"additionalProperties":false}""", ClosedRead, dictionaryOutput: true),
                Tool("write_memory", "Write base64 bytes to debuggee memory with owner permission when supportsWriteMemoryRequest is advertised. Uncertain writes must not be retried automatically.", """{"type":"object","properties":{"memory_reference":{"type":"string","minLength":1},"data":{"type":"string"},"offset":{"type":"integer","minimum":-2147483648,"maximum":2147483647,"default":0},"allow_partial":{"type":"boolean","default":false}},"required":["memory_reference","data"],"additionalProperties":false}""", new ToolAnnotations { DestructiveHint = true, OpenWorldHint = false }, dictionaryOutput: true),
                Tool("disassemble", "Disassemble memory when the adapter advertises supportsDisassembleRequest.", """{"type":"object","properties":{"memory_reference":{"type":"string","minLength":1},"offset":{"type":"integer","minimum":-2147483648,"maximum":2147483647,"default":0},"instruction_offset":{"type":"integer","minimum":-2147483648,"maximum":2147483647,"default":0},"instruction_count":{"type":"integer","minimum":1,"maximum":2147483647,"default":64},"resolve_symbols":{"type":"boolean","default":true}},"required":["memory_reference"],"additionalProperties":false}""", ClosedRead),
                Tool("get_locations", "Resolve a location reference when the adapter advertises supportsLocationsRequest.", """{"type":"object","properties":{"location_reference":{"type":"integer","minimum":1,"maximum":2147483647}},"required":["location_reference"],"additionalProperties":false}""", ClosedRead),
                Tool("get_step_in_targets", "Query targets for the selected stopped frame; mux ownership is required.", """{"type":"object","properties":{"frame_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"additionalProperties":false}""", ClosedRead),
                Tool("step_over", "Step one stopped thread; uncertain outcomes are not retried.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"]}},"additionalProperties":false}""", ClosedChange),
                Tool("step_into", "Step into using a stopped thread; target_id requires the selected stopped context. Uncertain outcomes are not retried.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"target_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"additionalProperties":false}""", ClosedChange),
                Tool("step_out", "Step out using a stopped thread; uncertain outcomes are not retried.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"additionalProperties":false}""", ClosedChange),
                Tool("pause_execution", "Request pause; acknowledgement does not itself prove a stopped event.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"additionalProperties":false}""", ClosedChange),
                Tool("get_output", "Read captured output. Clearing the whole buffer requires mux ownership; filtered reads do not clear it.", """{"type":"object","properties":{"clear":{"default":false,"type":"boolean"},"category":{"default":null,"type":["string","null"]}},"additionalProperties":false}""", ClosedDestructive),
                Tool("get_output_tail", "Read the tail of captured output.", """{"type":"object","properties":{"lines":{"default":50,"type":"integer","minimum":-9223372036854775808,"maximum":9223372036854775807},"category":{"default":null,"type":["string","null"]}},"additionalProperties":true}""", ClosedRead),
                Tool("get_build_diagnostics", "Read the latest legacy pre-build result. Output retention and interrupted attempts can make diagnostic counts unavailable.", """{"type":"object","properties":{"include_warnings":{"type":"boolean","default":true}},"additionalProperties":true}""", ClosedRead),
                Tool("search_output", "Search shared retained output with case-insensitive Python re syntax. Counts all lines and returns at most 50 matches; bounded failures return errors.", """{"type":"object","properties":{"pattern":{"type":"string"},"context_lines":{"type":"integer","default":2},"category":{"default":null,"type":["string","null"]}},"required":["pattern"],"additionalProperties":false}""", ClosedRead),
                Tool("output_checkpoint", "Create an owner-guarded output checkpoint, including before start; successful stop clears it.", """{"type":"object","properties":{"name":{"type":"string"}},"required":["name"],"additionalProperties":false}""", ClosedReplacement),
                Tool("output_assert_since", "Assert required and forbidden patterns since an owner-guarded checkpoint. Regex matching uses case-sensitive Python re syntax by default. Discarded output fails; bounded work returns errors.", """{"type":"object","properties":{"checkpoint":{"type":"string"},"required":{"default":null,"type":["array","null"],"items":{"type":"string"}},"forbidden":{"default":null,"type":["array","null"],"items":{"type":"string"}},"regex":{"type":"boolean","default":true},"max_matches":{"type":"integer","default":20}},"required":["checkpoint"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, OpenWorldHint = false }),
                Tool("continue_execution", "Resume all threads and observe the next stop, terminal event, or timeout. thread_id selects the stopped thread context. Uncertain writes are not retried.", """{"type":"object","properties":{"thread_id":{"default":null,"type":["integer","null"]}},"additionalProperties":false}""", ClosedChange),
                NativeCodeSearchCatalog.Definition("find_code_symbol"),
                NativeCodeSearchCatalog.Definition("find_code_references"),
                NativeCodeSearchCatalog.Definition("get_source_context"),
                NativeCodeSearchCatalog.Definition("search_source"),
                Tool("stop_debug", "Stop the implicit session and release its owner.", """{"type":"object","properties":{},"additionalProperties":false}""", ClosedDestructive),
            ],
        };


        internal static ListToolsResult List() => new()
        {
            Tools =
            [
                Tool("start_debug", "Start debugging with optional project profile and pre-build. Pre-build requires buildProject and refuses while another native session or start is active. Unix cleanup controls a process group, not escaped descendants. Non-ASCII environment data may be corrupted by some Windows debugger builds. Initial breakpoint verification is not a breakpoint-hit report.", """{"type":"object","properties":{"program":{"type":"string","minLength":1},"breakpoints":{"type":"array","maxItems":256,"items":{"type":"object","properties":{"file":{"type":"string","minLength":1},"line":{"type":"integer","minimum":1,"maximum":2147483647}},"required":["file","line"],"additionalProperties":false}},"args":{"type":["array","null"],"items":{"type":"string"}},"cwd":{"type":["string","null"]},"stopAtEntry":{"type":["boolean","null"]},"stop_at_entry":{"type":["boolean","null"]},"justMyCode":{"type":["boolean","null"]},"env":{"type":["object","null"],"additionalProperties":{"type":["string","null"]}},"projectRoot":{"type":["string","null"],"minLength":1},"launchProfile":{"type":["string","null"]},"launch_profile":{"type":["string","null"]},"preBuild":{"type":["boolean","null"]},"pre_build":{"type":["boolean","null"]},"buildProject":{"type":["string","null"],"minLength":1},"build_project":{"type":["string","null"],"minLength":1},"buildConfiguration":{"type":["string","null"],"enum":["Debug","Release",null]},"build_configuration":{"type":["string","null"],"enum":["Debug","Release",null]}},"allOf":[{"not":{"required":["stopAtEntry","stop_at_entry"]}},{"not":{"required":["launchProfile","launch_profile"]}},{"not":{"required":["preBuild","pre_build"]}},{"not":{"required":["buildProject","build_project"]}},{"not":{"required":["buildConfiguration","build_configuration"]}}],"additionalProperties":false}"""),
                Tool("get_debug_state", "Get the state of a debug session.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":32}},\"required\":[\"debugSessionId\"],\"additionalProperties\":false}"),
                Tool("stop_debug", "Stop a debug session.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":32}},\"required\":[\"debugSessionId\"],\"additionalProperties\":false}"),
                Tool("get_threads", "Get threads in a debug session.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":1}},\"required\":[\"debugSessionId\"],\"additionalProperties\":false}"),
                Tool("get_call_stack", "Get a bounded stack-frame page for a stopped thread. Omit threadId or use null to select the current observed stopped thread; thread_id is an alternative spelling. Carry numeric IDs with an opted-in inspection context from the same observation.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"threadId":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"thread_id":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"startFrame":{"type":"integer","minimum":0,"maximum":4294967295},"levels":{"type":"integer","minimum":1,"maximum":256},"includeInspectionContext":{"type":"boolean","default":false}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["threadId","thread_id"]}}]}"""),
                Tool("step_over", "Step over an explicit or current observed stopped thread. Omitted or null threadId selects the current thread; thread_id is an alternative spelling.", OptionalStoppedThreadSchema),
                Tool("get_scopes", "Get bounded scopes using a frame ID and inspection context from the same stopped observation. The context is process/session-local and expires on execution or inspection invalidation.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":1},\"inspectionContextId\":{\"type\":\"string\",\"minLength\":1,\"maxLength\":128,\"pattern\":\"\\\\S\"},\"frameId\":{\"type\":\"integer\",\"minimum\":-2147483648,\"maximum\":2147483647}},\"required\":[\"debugSessionId\",\"inspectionContextId\",\"frameId\"],\"additionalProperties\":false}"),
                Tool("get_variables", "Get bounded variables using a positive variablesReference and inspection context from the same stopped observation. Optional start and count are sent to the debugger; adapter support determines the result. Zero count requests all remaining children. A returned reference of zero is a leaf. Filtering is not supported.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"inspectionContextId":{"type":"string","minLength":1,"maxLength":128,"pattern":"\\S"},"variablesReference":{"type":"integer","minimum":1,"maximum":2147483647},"start":{"type":["integer","null"],"minimum":0,"maximum":2147483647},"count":{"type":["integer","null"],"minimum":0,"maximum":2147483647}},"required":["debugSessionId","inspectionContextId","variablesReference"],"additionalProperties":false}"""),
                Tool("continue_execution", "Continue from an explicit or current observed stopped thread; the request resumes all threads. Omitted or null threadId selects the current thread; thread_id is an alternative spelling. Observe the next stop or terminal event for up to 30 seconds.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"threadId":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"thread_id":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["threadId","thread_id"]}}]}"""),
                Tool("pause_execution", "Request a pause while a session is live, including alongside a committed continue. Nonzero threadId selects that exact thread; omitted, null or zero selects the observed current thread or the first bounded discovered thread. Returns the adapter acknowledgement, not a stopped-state claim. Only a real stopped event authorizes inspection; uncertain writes are never retried.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"threadId":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647}},"required":["debugSessionId"],"additionalProperties":false}"""),
                Tool("add_breakpoint", "Add a source breakpoint to a live debug session while preserving its requested source breakpoint sets. Verification is an adapter observation, not proof of a hit. Conditions and hit counts are not supported.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":1,\"pattern\":\"\\\\S\"},\"file\":{\"type\":\"string\",\"minLength\":1,\"pattern\":\"\\\\S\"},\"line\":{\"type\":\"integer\",\"minimum\":1,\"maximum\":2147483647}},\"required\":[\"debugSessionId\",\"file\",\"line\"],\"additionalProperties\":false}"),
                Tool("remove_breakpoint", "Remove every requested source breakpoint matching this file and line from a live debug session while preserving the remaining requested order. The source file need not still exist. An absent request returns removed:false without sending setBreakpoints; successful removal confirms adapter acknowledgement, not final Python wire parity.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":1,\"pattern\":\"\\\\S\"},\"file\":{\"type\":\"string\",\"minLength\":1,\"pattern\":\"\\\\S\"},\"line\":{\"type\":\"integer\",\"minimum\":1,\"maximum\":2147483647}},\"required\":[\"debugSessionId\",\"file\",\"line\"],\"additionalProperties\":false}"),
                Tool("configure_exceptions", "Replace exception breakpoint filters in a live session. Acknowledgement is not an exception stop; per-filter verification is reported only when supplied by the adapter. Uncertain updates are not retried.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"filters":{"type":["array","null"],"items":{"type":"string"}}},"required":["debugSessionId"],"additionalProperties":false}"""),
                Tool("ui_invoke", "Invoke one uniquely resolved exact AutomationId in this session's bound debuggee main window using InvokePattern only. Optional expectedTarget compares identities observed by ui_get_window_tree; it cannot select a different target. Success confirms only that the UIA call returned; never automatically retry an unknown outcome.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"automationId":{"type":"string","minLength":1,"maxLength":256,"pattern":"\\S"},"expectedTarget":{"type":"object","properties":{"processIdentity":{"type":"string","minLength":1,"pattern":"\\S"},"hwnd":{"type":"string","minLength":1,"pattern":"\\S"},"rootRuntimeId":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"integer","minimum":-2147483648,"maximum":2147483647}},"elementRuntimeId":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"integer","minimum":-2147483648,"maximum":2147483647}}},"required":["processIdentity","hwnd","rootRuntimeId","elementRuntimeId"],"additionalProperties":false}},"required":["debugSessionId","automationId"],"additionalProperties":false}"""),
                Tool("ui_invoke_observed", "Invoke one explicitly observed runtime-ID-selected element in the bound debuggee main window using InvokePattern only. Echo target identities from ui_get_window_tree and require the selected element's exact expectedAutomationId; other AutomationIds need not be unique. Complete bounded runtime-ID selection and commit-time checks fail closed. Runtime IDs may be reused and atomicity is unproven; never automatically retry an unknown outcome. No selector or input fallback.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"target":{"type":"object","properties":{"processIdentity":{"type":"string","minLength":1,"pattern":"\\S"},"hwnd":{"type":"string","minLength":1,"pattern":"\\S"},"rootRuntimeId":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"integer","minimum":-2147483648,"maximum":2147483647}},"elementRuntimeId":{"type":"array","minItems":1,"maxItems":64,"items":{"type":"integer","minimum":-2147483648,"maximum":2147483647}}},"required":["processIdentity","hwnd","rootRuntimeId","elementRuntimeId"],"additionalProperties":false},"expectedAutomationId":{"type":"string","minLength":1,"maxLength":256,"pattern":"\\S"}},"required":["debugSessionId","target","expectedAutomationId"],"additionalProperties":false}"""),
                Tool("ui_get_window_tree", "Read a bounded preorder tree of only the bound debuggee's current main window without activation, focus, input, expansion or resume. Atomicity is unproven; partial/unreadable observations cannot prove absence or uniqueness. This is not Python all-window parity.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"maxDepth":{"type":"integer","minimum":0,"maximum":32,"default":3},"maxChildren":{"type":"integer","minimum":1,"maximum":256,"default":50}},"required":["debugSessionId"],"additionalProperties":false}"""),
                Tool("get_output", "Read retained debuggee output in DAP reader order. Category matching is case-sensitive. Clear consumes the snapshot only when category is omitted, null or empty; a nonempty category never clears the buffer.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":1,\"pattern\":\"\\\\S\"},\"clear\":{\"type\":\"boolean\",\"default\":false},\"category\":{\"type\":[\"string\",\"null\"],\"default\":null}},\"required\":[\"debugSessionId\"],\"additionalProperties\":false}"),
                Tool("get_output_tail", "Read retained output without clearing it. Filter categories before joining event fragments and splitting Python-style logical lines. Positive lines selects the last N, zero selects all, and negative lines skips the first N.", "{\"type\":\"object\",\"properties\":{\"debugSessionId\":{\"type\":\"string\",\"minLength\":1,\"pattern\":\"\\\\S\"},\"lines\":{\"type\":\"integer\",\"default\":50},\"category\":{\"type\":[\"string\",\"null\"],\"default\":null}},\"required\":[\"debugSessionId\"],\"additionalProperties\":false}"),
                Tool("search_output", "Search retained output without clearing it. The pattern uses case-insensitive Python re syntax. Category filtering precedes Python-style line splitting. Up to 50 matches and their context are returned with the total count; timeouts and application content over 256 KiB fail without partial results.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"pattern":{"type":"string"},"contextLines":{"type":"integer","default":2},"category":{"type":["string","null"],"default":null}},"required":["debugSessionId","pattern"],"additionalProperties":false}""",
                    new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, DestructiveHint = false }),
                Tool("step_into", "Step into a stopped thread; an optional targetId requires the current inspectionContextId and adapter capability. Numeric IDs are not verified as previously issued.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"threadId":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"thread_id":{"type":["integer","null"],"minimum":-2147483648,"maximum":2147483647},"targetId":{"type":"integer","minimum":-2147483648,"maximum":2147483647},"target_id":{"type":"integer","minimum":-2147483648,"maximum":2147483647},"inspectionContextId":{"type":"string","minLength":1,"maxLength":128,"pattern":"\\S"}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["threadId","thread_id"]}},{"not":{"required":["targetId","target_id"]}},{"if":{"anyOf":[{"required":["targetId"]},{"required":["target_id"]}]},"then":{"required":["inspectionContextId"]},"else":{"not":{"required":["inspectionContextId"]}}}]}"""),
                Tool("step_out", "Step out of an explicit or current observed stopped thread. Completion requires acknowledgement and a later exact step stop; inspect the stack to establish the caller.", OptionalStoppedThreadSchema),
                Tool("evaluate_expression", "Evaluate an exact expression in an explicit frame and current inspection context using DAP watch. Expressions may execute code or mutate the debuggee; watch is not read-only. A positive result reference can be expanded with get_variables in the same context. Never automatically retry a failed or unknown outcome.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"inspectionContextId":{"type":"string","minLength":1,"maxLength":128,"pattern":"\\S"},"frameId":{"type":"integer","minimum":-2147483648,"maximum":2147483647},"expression":{"type":"string"}},"required":["debugSessionId","inspectionContextId","frameId","expression"],"additionalProperties":false}""",
                    new ToolAnnotations { ReadOnlyHint = false, IdempotentHint = false, DestructiveHint = true }),
                Tool("set_variable", "Set an exact named variable in an explicit container and current inspection context. This may execute code or mutate the debuggee. Old references expire; use the returned context with the new reference. Never automatically retry an uncertain outcome.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"},"inspectionContextId":{"type":"string","minLength":1,"maxLength":128,"pattern":"\\S"},"variablesReference":{"type":"integer","minimum":1,"maximum":2147483647},"name":{"type":"string"},"value":{"type":"string"}},"required":["debugSessionId","inspectionContextId","variablesReference","name","value"],"additionalProperties":false}""",
                    new ToolAnnotations { ReadOnlyHint = false, IdempotentHint = false, DestructiveHint = true }),
                Tool("get_exception_info", "Get bounded exception information for an explicit or current observed stopped thread when the adapter advertises support. A later stop is a different observation; no exception cache or automatic retry.", OptionalStoppedThreadStrictSessionSchema),
                Tool("get_modules", "Read insertion-ordered module events retained by this live session, preserving numeric and string IDs distinctly. No DAP request or OS module scan is made; unseen events are not inferred. Incomplete retention and snapshots over 256 KiB return fixed errors without truncation or closing the session.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"}},"required":["debugSessionId"],"additionalProperties":false}""",
                    new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, DestructiveHint = false }),
                Tool("get_progress", "Read insertion-ordered active progress from this live session's DAP reader. Initialization advertises progress reporting; only reported starts, updates and ends are reflected. No DAP request is made. Incomplete retention and snapshots over 256 KiB return fixed errors without truncation or closing the session.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"}},"required":["debugSessionId"],"additionalProperties":false}""",
                    new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, DestructiveHint = false }),
                Tool("get_loaded_sources", "Request the current loaded-source snapshot when the adapter advertises support. Duplicate normalized source identities replace earlier entries. The result is a snapshot, not a live event cache, and content above 256 KiB fails without partial results.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1,"pattern":"\\S"}},"required":["debugSessionId"],"additionalProperties":false}""",
                    new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, DestructiveHint = false }),
                Tool("get_stop_context", "Read the current stopped thread, up to five frames, optional first-scope locals and recent retained output. Defaults: includeVariables true, includeOutputTail 10. An exception stop requires adapter exceptionInfo support. Results are limited to 256 KiB and refused if the inspection epoch changes.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"includeVariables":{"type":"boolean"},"include_variables":{"type":"boolean"},"includeOutputTail":{"type":"integer","minimum":0,"maximum":100},"include_output_tail":{"type":"integer","minimum":0,"maximum":100}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["includeVariables","include_variables"]}},{"not":{"required":["includeOutputTail","include_output_tail"]}}]}""",
                    new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, DestructiveHint = false }),
                Tool("get_exception_context", "Read exception information and bounded frames and first-scope locals for the current exception stop. Defaults: maxFrames 10, includeVariablesForFrames 1, maxInnerExceptions 0. Optional inner-exception evaluation may execute debuggee code and mutate state; it is off by default and never retried. Results over 256 KiB or from stale epochs are refused.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"maxFrames":{"type":"integer","minimum":1,"maximum":20},"max_frames":{"type":"integer","minimum":1,"maximum":20},"includeVariablesForFrames":{"type":"integer","minimum":0,"maximum":5},"include_variables_for_frames":{"type":"integer","minimum":0,"maximum":5},"maxInnerExceptions":{"type":"integer","minimum":0,"maximum":5},"max_inner_exceptions":{"type":"integer","minimum":0,"maximum":5}},"required":["debugSessionId"],"additionalProperties":false,"allOf":[{"not":{"required":["maxFrames","max_frames"]}},{"not":{"required":["includeVariablesForFrames","include_variables_for_frames"]}},{"not":{"required":["maxInnerExceptions","max_inner_exceptions"]}}]}""",
                    new ToolAnnotations { ReadOnlyHint = false, IdempotentHint = false, DestructiveHint = true }),
                .. NativeSceneToolDispatcher.ListTools(),
                NativeCodeSearchCatalog.Definition("find_code_symbol"),
                NativeCodeSearchCatalog.Definition("find_code_references"),
                NativeCodeSearchCatalog.Definition("get_source_context"),
                Tool("get_step_in_targets", "Get bounded adapter step-in targets for an explicit frame and current inspection context when supported. IDs are adapter observations, not proof of later validity.", """{"type":"object","properties":{"debugSessionId":{"type":"string","minLength":1},"inspectionContextId":{"type":"string","minLength":1,"maxLength":128,"pattern":"\\S"},"frameId":{"type":"integer","minimum":-2147483648,"maximum":2147483647}},"required":["debugSessionId","inspectionContextId","frameId"],"additionalProperties":false}""", new ToolAnnotations { ReadOnlyHint = true, IdempotentHint = true, DestructiveHint = false }),
            ],
            TimeToLive = CacheLifetime,
            CacheScope = CacheScope.Public,
        };

        private static Tool Tool(string name, string description, string schema, ToolAnnotations? annotations = null, bool dictionaryOutput = false) => new()
        {
            Name = name,
            Description = description,
            InputSchema = JsonDocument.Parse(schema).RootElement.Clone(),
            OutputSchema = dictionaryOutput ? NativeCodeSearchCatalog.DictionaryOutputSchema(name) : null,
            Annotations = annotations,
        };
    }

    private sealed class SessionDisposer(DebugSessionRegistry sessions) : IHostedService
    {
        public Task StartAsync(CancellationToken cancellationToken) => Task.CompletedTask;

        public async Task StopAsync(CancellationToken cancellationToken)
        {
            await sessions.CloseLegacyResourcesAsync().ConfigureAwait(false);
            await sessions.DisposeAsync(cancellationToken).ConfigureAwait(false);
        }
    }
}
