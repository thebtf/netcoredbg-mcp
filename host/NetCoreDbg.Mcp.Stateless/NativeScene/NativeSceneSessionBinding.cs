using System.Diagnostics;
using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal sealed record NativeSceneTargetIdentity(
    int ProcessId,
    string ProcessIdentity,
    string ExecutablePath,
    string ExecutableSha256,
    string? AssemblyVersion,
    string? ProbeVersion) : INativeUiProcessIdentity;

internal sealed class NativeSceneObserverCleanupException(Exception inner)
    : InvalidOperationException("Native scene observer cleanup is unconfirmed.", inner)
{ }

internal sealed partial class NativeSceneSessionBinding : IAsyncDisposable
{
    private const string ArtifactSchemaVersion = "native-scene-artifact/1";
    private const int MaximumPngBytes = 67_108_864;
    private const int MaximumBridgeRequestBytes = 1_048_576;
    private const int MaximumBridgeResponseBytes = 100_663_296;
    private const int MaximumPngBase64Length = 89_478_488;
    private const int MaximumObservedWindowPngBytes = 4 * 1024 * 1024;
    private const int MaximumObservedWindowPngBase64Length = 5_592_408;
    private const int MaximumObservedWindowWidth = ObservedWindowScreenshot.MaximumWidth;
    private static readonly TimeSpan BridgeTimeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan ArtifactRetention = TimeSpan.FromHours(4);

    private NetCoreDbgSession? _session;
    private readonly string _debugSessionId;
    private readonly string? _bridgePath;
    private readonly string? _artifactRoot;
    private readonly bool _supportsSceneCapture;
    private readonly SemaphoreSlim _gate = new(initialCount: 1, maxCount: 1);
    private readonly NativeSceneProbeChannel _probeChannel = new();
    private readonly NativeUiInvokeSession _uiInvoke = new();

    private NativeSceneBridgeClient? _bridgeClient;
    private Process? _bridgeProcess;
    private readonly Action<Process> _terminateBridge = static process => process.Kill(entireProcessTree: true);
    private NativeSceneArtifactStore? _artifactStore;
    private NativeSceneCaptureCoordinator? _captureCoordinator;
    private JsonObject? _captureStabilityObservation;
    private readonly NativeSceneStabilityCoordinator _stabilityCoordinator;
    private int _disposed;
    private bool _cleanupComplete;

    internal NativeSceneSessionBinding(
        string debugSessionId,
        string? bridgePath,
        string? artifactRoot,
        bool supportsSceneCapture = true)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(debugSessionId);
        _debugSessionId = debugSessionId;
        _bridgePath = string.IsNullOrWhiteSpace(bridgePath) ? null : bridgePath;
        _artifactRoot = string.IsNullOrWhiteSpace(artifactRoot) ? null : artifactRoot;
        _supportsSceneCapture = supportsSceneCapture;
        AuthorizationNonce = CreateOpaqueId();
        _stabilityCoordinator = new NativeSceneStabilityCoordinator(TimeProvider.System, ObserveStabilityAsync);
    }

    internal NativeSceneSessionBinding(
        NetCoreDbgSession session,
        string debugSessionId,
        string? bridgePath,
        string? artifactRoot,
        bool supportsSceneCapture = true)
        : this(debugSessionId, bridgePath, artifactRoot, supportsSceneCapture)
    {
        AttachSession(session);
    }

    internal string AuthorizationNonce { get; }
    internal IReadOnlyDictionary<string, string> ProbeLaunchEnvironment => _probeChannel.LaunchEnvironment;

    internal void AttachSession(NetCoreDbgSession session)
    {
        ArgumentNullException.ThrowIfNull(session);
        if (Interlocked.CompareExchange(ref _session, session, null) is not null)
        {
            throw new InvalidOperationException("The native-scene binding is already attached to a debug session.");
        }
        session.NativeUiInvokeAuthorityRevoked += OnUiInvokeAuthorityRevoked;
    }


    // A configured but unavailable primary must not be reported as the optional backend.
    internal bool ActionsUseConfiguredBridge => !string.IsNullOrWhiteSpace(_bridgePath);

    internal bool SupportsVisualEvidence =>
        Volatile.Read(ref _disposed) == 0 &&
        OperatingSystem.IsWindows() &&
        TryGetBridgePath(out _);

    internal bool SupportsSceneCapture => _supportsSceneCapture && Volatile.Read(ref _disposed) == 0;

    internal void RetireUiInvoke() => _uiInvoke.Retire();

    internal bool TryClearRetainedUiHelper() => _uiInvoke.TryClearRetainedHelper();

    private void OnUiInvokeAuthorityRevoked(NetCoreDbgSession _) => _uiInvoke.Retire();

    internal Task<JsonObject> InvokeAsync(string automationId, Func<bool> isSessionCurrent, CancellationToken cancellationToken,
        JsonObject? expectedTarget = null, bool observed = false, JsonObject? legacySelector = null)
    {
        if (Volatile.Read(ref _disposed) != 0 || !isSessionCurrent())
            return Task.FromResult(NativeUiInvokeResult.Refused("DEBUG_SESSION_NOT_FOUND", observed));
        if (!OperatingSystem.IsWindows() || !TryGetBridgePath(out var bridgePath))
            return Task.FromResult(NativeUiInvokeResult.Refused("UI_INVOKE_UNAVAILABLE", observed));
        if (_session is not { } session ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !TryGetBoundWindowHandle(out var hwnd))
        {
            return Task.FromResult(NativeUiInvokeResult.Refused("UI_INVOKE_TARGET_UNAVAILABLE", observed));
        }
        if (expectedTarget is not null &&
            (NativeUiDiscoveryContract.Text(expectedTarget, "processIdentity") != target.ProcessIdentity ||
             NativeUiDiscoveryContract.Text(expectedTarget, "hwnd") != hwnd.ToString(CultureInfo.InvariantCulture)))
            return Task.FromResult(NativeUiInvokeResult.Refused("UI_INVOKE_TARGET_CHANGED", observed));


        // No observation gate or DAP lease spans this separately bounded UIA operation.
        bool Current() => Volatile.Read(ref _disposed) == 0 && isSessionCurrent() &&
            session.TryGetNativeUiInvokeTargetIdentity(out var current) && target.Equals(current) &&
            TryGetBoundWindowHandle(out var currentHwnd) && currentHwnd == hwnd;
        if (legacySelector is not null)
            return observed && expectedTarget is not null
                ? _uiInvoke.InvokeLegacySelectorAsync(bridgePath, target, hwnd, automationId, legacySelector, expectedTarget, Current, cancellationToken)
                : Task.FromResult(NativeUiInvokeResult.Refused("INVALID_TOOL_ARGUMENTS", observed));
        return _uiInvoke.InvokeAsync(bridgePath, target, hwnd, automationId, Current, cancellationToken, expectedTarget, observed);
    }

    internal sealed record InitialStateRoot(NativeSceneTargetIdentity Target, JsonObject Window, bool Packaged);

    private static void TraceWindowFailure(string stage, Exception? error = null)
    {
        if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") != "1") return;
        try
        {
            Console.Error.WriteLine(error is null ? $"NATIVE_WINDOW stage={stage}" :
                $"NATIVE_WINDOW stage={stage} exception={error.GetType().Name}");
        }
        catch (IOException) { }
    }

    internal async Task<InitialStateRoot?> BindInitialStateRootAsync(Func<bool> current, CancellationToken token)
    {
        if (!OperatingSystem.IsWindows() || _session is not { } session || !current() || !session.TryGetNativeUiInvokeTargetIdentity(out var target))
        {
            TraceWindowFailure("bind-target-unavailable");
            return null;
        }
        var fallback = _bridgePath is null ? NativeUiFallbackHelper.ResolveLaunch() : null;
        if (!TryGetBridgePath(out var configured) && fallback is null)
        {
            TraceWindowFailure("bind-bridge-unavailable");
            return null;
        }
        // Installer-owned path, never a path in the request, home directory or PATH. A custom provider can
        // corroborate only the original OS main HWND; it cannot grant an implicit alternate root.
        var bundled = Path.Combine(AppContext.BaseDirectory, "bridge", "FlaUIBridge.exe");
        var packaged = fallback is null && File.Exists(bundled) && (File.GetAttributes(bundled) & FileAttributes.ReparsePoint) == 0 &&
            (File.GetAttributes(Path.GetDirectoryName(bundled)!) & FileAttributes.ReparsePoint) == 0;
        JsonObject result;
        try
        {
            result = await ObserveBoundAsync(current, token, (_, live, anchor, authorized) =>
                target.Equals(live) ? _uiInvoke.ReadInitialStateWindowAsync(packaged ? bundled : configured, live, anchor,
                    packaged, authorized, token, fallback) : Task.FromResult(NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED")), allowUnconfiguredBridge: fallback.HasValue).ConfigureAwait(false);
        }
        catch (Exception error) when (error is not OperationCanceledException)
        {
            TraceWindowFailure("bind-observation-failed", error);
            throw;
        }
        if ((string?)result["kind"] != "window_state_primary" || result["window"] is not JsonObject window)
        {
            TraceWindowFailure(NativeUiDiscoveryContract.Text(result, "code") switch
            {
                "UI_DISCOVERY_TARGET_CHANGED" => "bind-target-changed",
                "UI_DISCOVERY_TARGET_UNAVAILABLE" => "bind-window-unavailable",
                _ => "bind-observation-failed",
            });
            return null;
        }
        if (!current() || !session.TryGetNativeUiInvokeTargetIdentity(out var still) || !still.Equals(target))
        {
            TraceWindowFailure("bind-target-changed");
            return null;
        }
        return new(target, window, packaged);
    }

    internal async Task<JsonObject> RequestForegroundAsync(Func<bool> current, StealthRestoreHandoff handoff,
        Func<Func<bool>, bool> confirmActivation, CancellationToken token, HeldModifierRecipient? heldRecipient, ScopedKeyRecipient? scopedRecipient)
    {
        heldRecipient = scopedRecipient?.Foreground ?? heldRecipient;
        static JsonObject Unavailable() => new() { ["message"] = "The bound debuggee window is unavailable." };
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || !current() || _session is not { } session ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target)) return Unavailable();
        long hwnd;
        if (heldRecipient is { } recipient)
        {
            if (!recipient.IsCurrent()) return Unavailable();
            hwnd = recipient.Hwnd;
        }
        else if (!TryGetBoundWindowHandle(out hwnd)) return Unavailable();
        if (NativeControlFocus.ResolveLaunch(NativeForeground.Mode) is not { } launch)
            return new JsonObject { ["message"] = "The packaged foreground helper is unavailable." };
        bool Current() => Volatile.Read(ref _disposed) == 0 && current() && !token.IsCancellationRequested &&
            session.TryGetNativeUiInvokeTargetIdentity(out var observed) && target.Equals(observed) &&
            (heldRecipient is { } pinned ? pinned.IsCurrent() : TryGetBoundWindowHandle(out var live) && live == hwnd);
        var reply = await _uiInvoke.ForegroundAsync(launch, target, hwnd, Current, handoff, token, scopedRecipient).ConfigureAwait(false);
        if ((string?)reply["status"] == "complete" && reply["data"] is JsonObject result)
        {
            var last = NativeForeground.Observe(hwnd, target.ProcessId, (bool)result["activation_attempted"]!, (bool?)result["activation_api_result"], Current());
            last["activated"] = (bool)result["activated"]! && (bool)last["activated"]! &&
                confirmActivation(() => Current() && NativeForeground.IsInForeground(hwnd, target.ProcessId));
            reply["data"] = last;
        }
        return reply;
    }

    internal Task<JsonObject> ClickAnnotationAsync(WindowAnnotation frame, long generation, WindowAnnotationMark mark, bool stealth,
        Func<bool> current, StealthRestoreHandoff? handoff, CancellationToken token)
    {
        bool AnnotationCurrent() => current() && _session is { } session &&
            session.TryGetNativeUiInvokeTargetIdentity(out var actual) && frame.Target.Equals(actual) &&
            TryGetBoundWindowHandle(out var hwnd) && hwnd == frame.Hwnd;
        if (!AnnotationCurrent() || NativePhysicalClick.AnnotationClickPermit.Create(frame, generation, mark) is not { } permit)
            return Task.FromResult(new JsonObject { ["message"] = "The annotated window or mark is no longer available." });
        var selected = new JsonObject
        {
            ["hwnd"] = frame.Hwnd.ToString(CultureInfo.InvariantCulture),
            ["runtimeId"] = JsonSerializer.SerializeToNode(frame.RootRuntimeId),
        };
        return ChangeControlAsync(NativePhysicalClick.AnnotatedTool, permit.ToWire(stealth), selected, null, AnnotationCurrent, handoff, token);
    }

    internal Task<JsonObject> ClickSelectorAsync(JsonObject selector, JsonObject? selected, InitialStateRoot? initial, bool stealth,
        Func<bool> current, StealthRestoreHandoff? handoff, CancellationToken token)
    {
        if (_bridgePath is null || !TryGetBridgePath(out var bridge) || !OperatingSystem.IsWindows() ||
            Volatile.Read(ref _disposed) != 0 || !current() || _session is not { } session ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !TryGetBoundWindowHandle(out var hwnd) ||
            initial is null || !target.Equals(initial.Target))
            return Task.FromResult(new JsonObject { ["message"] = "The primary click provider or original window is unavailable." });
        var window = selected ?? initial.Window;
        if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var selectedHwnd, out _))
            return Task.FromResult(new JsonObject { ["message"] = "The selected click window identity is unavailable." });
        return _uiInvoke.ClickSelectorAsync(bridge, target, hwnd, window, selector, stealth,
            () => Volatile.Read(ref _disposed) == 0 && current() && session.TryGetNativeUiInvokeTargetIdentity(out var live) && target.Equals(live) &&
                TryGetBoundWindowHandle(out var now) && (now == hwnd || now == selectedHwnd &&
                    GetWindowThreadProcessId(new IntPtr(hwnd), out var owner) != 0 && owner == (uint)target.ProcessId), handoff, token);
    }

    internal Task<JsonObject> ChangeControlAsync(string tool, JsonObject selector, JsonObject? selected, InitialStateRoot? initial,
        Func<bool> current, StealthRestoreHandoff? handoff, CancellationToken token, bool smokeControl = false)
    {
        static Task<JsonObject> Deny(string why) => Task.FromResult(new JsonObject { ["message"] = why });
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || !current() || _session is not { } session ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !TryGetBoundWindowHandle(out var hwnd)) return Deny("The bound debuggee window is unavailable.");
        var primary = _bridgePath is not null;
        if (primary && !TryGetBridgePath(out _)) return Deny("The configured window provider is unavailable.");
        var focus = tool == "ui_set_focus";
        if (focus && NativeControlFocus.SelectorRefusal(selector, primary) is { } reason) return Deny(reason);
        if (selected is null)
        {
            if (initial is null || !target.Equals(initial.Target) || !initial.Packaged && (string?)initial.Window["hwnd"] != hwnd.ToString(CultureInfo.InvariantCulture))
                return Deny(focus ? "The original window could not be verified for control focus." : "The original window could not be verified for the requested control operation.");
            selected = initial.Window;
        }
        if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(selected, out var selectedHwnd, out _)) return Deny("The selected window identity is unavailable.");
        bool AnchorCurrent() => TryGetBoundWindowHandle(out var now) && (now == hwnd || primary && now == selectedHwnd &&
            GetWindowThreadProcessId(new IntPtr(hwnd), out var owner) != 0 && owner == (uint)target.ProcessId);
        if (NativeControlFocus.ResolveLaunch() is not { } launch)
            return Deny(focus ? "The packaged control focus helper is unavailable." : "The packaged control helper is unavailable.");
        string? heldGridBridge = null;
        if (tool == NativePhysicalClick.DragTool && NativePhysicalClick.HeldGridObservationRequest(selector) is not null)
        {
            if (!primary || !TryGetBridgePath(out var bridge)) return Deny("The owned Grid provider is unavailable.");
            heldGridBridge = bridge;
        }
        return _uiInvoke.ChangeControlAsync(launch, target, hwnd, tool, selector, primary, selected,
            () => Volatile.Read(ref _disposed) == 0 && current() && session.TryGetNativeUiInvokeTargetIdentity(out var actual) && target.Equals(actual) &&
                AnchorCurrent(), handoff, token, smokeControl: smokeControl, heldGridBridge: heldGridBridge);
    }

    internal readonly record struct HeldModifierRecipient(long Hwnd, Func<bool> IsCurrent, Func<bool> CanReceive, Func<bool> Gone);

    internal HeldModifierRecipient? BindHeldModifierRecipient(JsonObject? selected, InitialStateRoot? initial)
    {
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || initial is null ||
            _session is not { } session || !session.TryGetNativeUiInvokeTargetIdentity(out var target) ||
            !target.Equals(initial.Target) || !TryGetBoundWindowHandle(out var anchor) ||
            !NativeUiFallbackDiscovery.TryReadWindowIdentity(selected ?? initial.Window, out var hwnd, out _)) return null;
        var thread = GetWindowThreadProcessId(new IntPtr(hwnd), out var pid);
        if (thread == 0 || pid != target.ProcessId) return null;
        bool IsCurrent() => Volatile.Read(ref _disposed) == 0 &&
            session.TryGetNativeUiInvokeTargetIdentity(out var live) && target.Equals(live) &&
            TryGetBoundWindowHandle(out var bound) && (bound == anchor || bound == hwnd &&
                GetWindowThreadProcessId(new IntPtr(anchor), out var owner) != 0 && owner == target.ProcessId) &&
            !Gone();
        bool CanReceive() => IsCurrent() && NativeForeground.IsInForeground(hwnd, target.ProcessId);
        bool Gone() => GetWindowThreadProcessId(new IntPtr(hwnd), out var observedPid) != thread || observedPid != target.ProcessId;
        return CanReceive() ? new(hwnd, IsCurrent, CanReceive, Gone) : null;
    }

    internal Task<JsonObject> SendTextKeysAsync(string tool, JsonObject input, JsonObject? selected, InitialStateRoot? initial,
        Func<bool> current, StealthRestoreHandoff handoff, CancellationToken token, TimeSpan scheduledWait, JsonNode? expectedRecipient = null)
    {
        static Task<JsonObject> Deny(string message) => Task.FromResult(new JsonObject { ["message"] = message });
        var primary = _bridgePath is not null;
        if (primary && !TryGetBridgePath(out _)) return Deny("The configured window provider is unavailable.");
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || !current() || _session is not { } session ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !TryGetBoundWindowHandle(out var hwnd))
            return Deny("The bound debuggee window is unavailable.");
        if (selected is null)
        {
            if (initial is null || !target.Equals(initial.Target) || !initial.Packaged && (string?)initial.Window["hwnd"] != hwnd.ToString(CultureInfo.InvariantCulture))
                return Deny("The original keyboard window could not be verified.");
            selected = initial.Window;
        }
        if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(selected, out var selectedHwnd, out _))
            return Deny("The selected keyboard window is unavailable.");
        if (NativeControlFocus.ResolveLaunch() is not { } launch) return Deny("The packaged keyboard helper is unavailable.");
        return _uiInvoke.ChangeControlAsync(launch, target, hwnd, tool, input, primary, selected,
            () => Volatile.Read(ref _disposed) == 0 && current() && session.TryGetNativeUiInvokeTargetIdentity(out var live) &&
                live.Equals(target) && TryGetBoundWindowHandle(out var bound) && (bound == hwnd || bound == selectedHwnd), handoff, token, scheduledWait, expectedRecipient: expectedRecipient);
    }

    [DllImport("user32.dll")] private static extern bool IsWindow(nint hwnd);

    internal static HeldModifierRecipient ScopedKeyForeground(long hwnd, uint thread, int pid, Func<bool> identityCurrent,
        Func<long, (uint Thread, uint Pid)> receiveOwner, Func<long, int, bool> isForeground, Func<bool> gone)
    {
        bool IsCurrent() => identityCurrent() && receiveOwner(hwnd) == (thread, (uint)pid);
        bool CanReceive() => IsCurrent() && isForeground(hwnd, pid);
        return new(hwnd, IsCurrent, CanReceive, gone);
    }

    internal sealed class ScopedKeyRecipient(JsonObject window, uint thread, int pid, int[] runtimeId,
        Process process, HeldModifierRecipient foreground) : IDisposable
    {
        private Task<bool>? _rootCheck;
        internal JsonObject Window => window;
        internal uint Thread => thread;
        internal HeldModifierRecipient Foreground => foreground;

        internal async Task<bool> ConfirmRootAsync()
        {
            if (!OperatingSystem.IsWindows() || _rootCheck is { IsCompleted: false }) return false;
            var check = _rootCheck = Task.Run(() =>
            {
                try
                {
                    var automation = new Interop.UIAutomationClient.CUIAutomation8Class();
                    var root = automation.ElementFromHandle(new IntPtr(foreground.Hwnd));
                    return root.CurrentProcessId == pid && new IntPtr(root.CurrentNativeWindowHandle).ToInt64() == foreground.Hwnd &&
                        runtimeId.AsSpan().SequenceEqual(root.GetRuntimeId());
                }
                catch (Exception) { return false; }
            });
            try { return await check.WaitAsync(TimeSpan.FromMilliseconds(350)).ConfigureAwait(false); }
            catch (TimeoutException) { return false; }
        }

        public void Dispose() => process.Dispose();
    }

    internal async Task<JsonObject> KeySequenceAsync(JsonObject sequence, JsonObject? selected, InitialStateRoot? initial, bool stealth,
        Func<bool> current, Action<ScopedKeyRecipient> retain, CancellationToken token)
    {
        if (_bridgePath is null) return NativeKeySequence.Unsupported();
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || !current() ||
            !TryGetBridgePath(out var bridge) || _session is not { } session || initial is not { Packaged: true } ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !target.Equals(initial.Target) || !TryGetBoundWindowHandle(out var anchor) ||
            !NativeUiFallbackDiscovery.TryReadWindowIdentity(selected ?? initial.Window, out var hwnd, out var rootId))
            return NativeKeySequence.Refused("The original debuggee process and window could not be verified.");
        var handle = new IntPtr(hwnd);
        var thread = GetWindowThreadProcessId(handle, out var owner);
        if (thread == 0 || owner != target.ProcessId)
            return NativeKeySequence.Refused("The original keyboard window is unavailable.");
        Process? process = null;
        try
        {
            process = Process.GetProcessById(target.ProcessId);
            _ = process.SafeHandle;
            if (process.HasExited || NativeUiFallbackDiscovery.ProcessIdentity(process.Id, process.StartTime.ToUniversalTime().Ticks) != target.ProcessIdentity)
                throw new InvalidOperationException("The original keyboard process is unavailable.");
        }
        catch (Exception error) when (error is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
        {
            process?.Dispose();
            return NativeKeySequence.Refused("The original keyboard process is unavailable.");
        }
        var retained = process;
        bool Gone()
        {
            if (retained.HasExited || !IsWindow(handle)) return true;
            var observed = GetWindowThreadProcessId(handle, out var pid);
            return observed != 0 && (observed != thread || pid != target.ProcessId);
        }
        var foreground = ScopedKeyForeground(hwnd, thread, target.ProcessId,
            () => Volatile.Read(ref _disposed) == 0 && session.TryGetNativeUiInvokeTargetIdentity(out var live) && live.Equals(target) && !retained.HasExited,
            candidate => (GetWindowThreadProcessId(new IntPtr(candidate), out var pid), pid), NativeForeground.IsInForeground, Gone);
        var window = (selected ?? initial.Window).DeepClone().AsObject();
        retain(new ScopedKeyRecipient(window, thread, target.ProcessId, rootId, retained, foreground));
        return await _uiInvoke.KeySequenceAsync(bridge, target, anchor, sequence, window, stealth,
            () => current() && foreground.IsCurrent() && TryGetBoundWindowHandle(out var bound) && (bound == anchor || bound == hwnd),
            token).ConfigureAwait(false);
    }

    internal Task<JsonObject> ChangeThemeAsync(string mode, InitialStateRoot? initial, Func<bool> current, CancellationToken token)
    {
        static Task<JsonObject> Deny(string message) => Task.FromResult(new JsonObject { ["message"] = message });
        if (_bridgePath is null)
            return Deny("FlaUI bridge required for send_system_event. The pywinauto backend cannot broadcast system events.");
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || !current() || !TryGetBridgePath(out var bridge))
            return Deny("The configured window provider is unavailable.");
        if (_session is not { } session || initial is not { Packaged: true } ||
            !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !initial.Target.Equals(target) ||
            !TryGetBoundWindowHandle(out var hwnd)) return Deny("The bound debuggee process or window cannot be established.");
        return _uiInvoke.ThemeAsync(bridge, target, hwnd, mode, initial.Window,
            () => Volatile.Read(ref _disposed) == 0 && current() && session.TryGetNativeUiInvokeTargetIdentity(out var live) &&
                target.Equals(live) && TryGetBoundWindowHandle(out var bound) && bound == hwnd, token);
    }

    internal Task<JsonObject> ChangeWindowStateAsync(string tool, string? title, JsonObject? selected,
        InitialStateRoot? initial, (int First, int Second)? transform, Func<bool> current,
        StealthRestoreHandoff handoff, CancellationToken token)
    {
        static Task<JsonObject> Deny(string message) => Task.FromResult(new JsonObject { ["message"] = message });
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _disposed) != 0 || !current()) return Deny("The debug session is unavailable or retired.");
        if (!TryGetBridgePath(out var bridge)) return Deny(_bridgePath is null ? transform.HasValue ? "FlaUI bridge required for TransformPattern" : "FlaUI bridge required for WindowPattern" : "The configured window provider is unavailable.");
        if (_session is not { } session || !session.TryGetNativeUiInvokeTargetIdentity(out var target) || !TryGetBoundWindowHandle(out var hwnd))
            return Deny("The bound debuggee process or window cannot be established.");
        if (string.IsNullOrEmpty(title) && selected is null)
        {
            if (initial is null || !initial.Target.Equals(target) || !initial.Packaged && (string?)initial.Window["hwnd"] != hwnd.ToString(CultureInfo.InvariantCulture))
                return Deny("The connection's original window could not be verified. Supply a unique window title or explicitly select an owned window.");
            selected = initial.Window;
        }
        return _uiInvoke.WindowStateAsync(bridge, target, hwnd, tool, title, selected, transform,
            () => Volatile.Read(ref _disposed) == 0 && current() && session.TryGetNativeUiInvokeTargetIdentity(out var live) && target.Equals(live) &&
                TryGetBoundWindowHandle(out var bound) && bound == hwnd, handoff, token);
    }

    internal Task<JsonObject> ObserveWindowTreeAsync(int maxDepth, int maxChildren, Func<bool> isSessionCurrent,
        CancellationToken cancellationToken) => ObserveBoundAsync(isSessionCurrent, cancellationToken,
            (bridge, target, hwnd, current) => _uiInvoke.ObserveAsync(bridge, target, hwnd, maxDepth, maxChildren, current, cancellationToken));

    /// <summary>
    /// The five released discovery tools. A configured bridge owns the route; an
    /// absent bridge selects the packaged read-only fallback; an explicitly configured
    /// but unusable or failing bridge stays fail-closed and never reaches the fallback.
    /// </summary>
    internal Task<JsonObject> ObserveLegacyDiscoveryAsync(string tool, JsonObject arguments, JsonObject? selectedWindow,
        InitialStateRoot? initial, Func<bool> isSessionCurrent, CancellationToken cancellationToken) => ObserveLegacyDiscoveryCoreAsync(
            tool, arguments, selectedWindow, initial, isSessionCurrent, cancellationToken, snapshot: false);

    internal Task<JsonObject> ObserveLegacySnapshotAsync(JsonObject arguments, JsonObject? selectedWindow,
        InitialStateRoot? initial, Func<bool> isSessionCurrent, CancellationToken cancellationToken) => ObserveLegacyDiscoveryCoreAsync(
            "ui_query", arguments, selectedWindow, initial, isSessionCurrent, cancellationToken, snapshot: true);

    private async Task<JsonObject> ObserveBoundAsync(Func<bool> isSessionCurrent, CancellationToken cancellationToken,
        Func<string, NativeSceneTargetIdentity, long, Func<bool>, Task<JsonObject>> observe, bool allowUnconfiguredBridge = false)
    {
        if (Volatile.Read(ref _disposed) != 0 || !isSessionCurrent())
            return NativeUiDiscoveryResult.Error("DEBUG_SESSION_NOT_FOUND");
        if (!OperatingSystem.IsWindows() || (!TryGetBridgePath(out var bridgePath) && !allowUnconfiguredBridge))
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNAVAILABLE");
        if (_session is not { } session || !session.TryGetNativeUiInvokeTargetIdentity(out var target) ||
            !TryGetBoundWindowHandle(out var hwnd))
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_UNAVAILABLE");

        bool SameTarget() => Volatile.Read(ref _disposed) == 0 && isSessionCurrent() &&
            session.TryGetNativeUiInvokeTargetIdentity(out var current) && target.Equals(current);
        bool Current() => SameTarget() && TryGetBoundWindowHandle(out var currentHwnd) && currentHwnd == hwnd;
        if (!SameTarget()) return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
        var result = await observe(bridgePath, target, hwnd, Current).ConfigureAwait(false);
        if (NativeUiDiscoveryContract.Text(result, "kind") == "tool_error")
            return result;
        if (cancellationToken.IsCancellationRequested)
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_CANCELLED");
        if (!Current()) return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
        if (!string.IsNullOrEmpty(bridgePath) && !cancellationToken.IsCancellationRequested)
            PublishFileDialogOwner(ref _originalFileDialogOwner, target, hwnd, result);
        return result;
    }

    internal bool TryGetCandidate(out JsonElement candidate)
        => TryGetCandidate(NativeSceneContractCatalog.LegacyContract, out candidate);

    internal async Task<RetainedWindowScreenshot?> CaptureObservedWindowPngAsync(
        InitialStateRoot? initial,
        JsonObject? selected,
        ScreenshotOptions options,
        bool rejectProbablyBlack,
        Func<bool> isSessionCurrent,
        StealthRestoreHandoff handoff,
        int quality,
        CancellationToken cancellationToken,
        JsonObject? previouslyObservedWindow = null)
    {
        static RetainedWindowScreenshot? Unavailable(string stage)
        {
            TraceWindowFailure(stage);
            return null;
        }

        if (initial is null) return Unavailable("capture-missing-root");
        if (!TryValidateObservedWindowRequest(selected ?? initial.Window, options.MaxWidth, out var pinnedHwnd, out var runtimeId))
            return Unavailable("capture-invalid-request");
        if (options.Target is { } assertion && assertion.Hwnd != pinnedHwnd)
            return Unavailable("capture-assertion-mismatch");

        await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            if (Volatile.Read(ref _disposed) != 0 || !isSessionCurrent())
                return Unavailable("capture-session-stale");
            if (!OperatingSystem.IsWindows() || !TryGetBridgePath(out _))
                return Unavailable("capture-bridge-unavailable");
            if (_session is not { } session || !session.TryGetNativeUiInvokeTargetIdentity(out var target))
                return Unavailable("capture-target-unavailable");
            if (!TryGetBoundWindowHandle(out var hwnd))
                return Unavailable("capture-window-unavailable");
            if (!initial.Target.Equals(target)) return Unavailable("capture-target-mismatch");
            if (pinnedHwnd != hwnd) return Unavailable("capture-window-mismatch");

            bool Current() => Volatile.Read(ref _disposed) == 0 && isSessionCurrent() &&
                session.TryGetNativeUiInvokeTargetIdentity(out var current) && target.Equals(current) &&
                TryGetBoundWindowHandle(out var currentHwnd) && currentHwnd == hwnd;

            var compositor = options.Route == ScreenshotRoute.CompositorFallback;
            var annotation = options.Annotation;
            var typedBitBlt = options.Evidence && !compositor && !annotation.HasValue &&
                (options.Target.HasValue || rejectProbablyBlack || previouslyObservedWindow is not null &&
                    TryValidateObservedWindowRequest(previouslyObservedWindow, options.MaxWidth, out var observedHwnd, out var observedRoot) &&
                    observedHwnd == hwnd && observedRoot.AsSpan().SequenceEqual(runtimeId));
            var guardedReceipt = compositor || typedBitBlt;
            var preparationOperation = compositor ? "prepare_observed_compositor_png" : typedBitBlt
                ? "prepare_observed_bitblt_png" : "prepare_observed_window_png";

            if (_bridgeProcess is not null)
                await DisposeBridgeAsync().ConfigureAwait(false);

            async Task<JsonObject?> Exchange(JsonObject frame, CancellationToken token)
            {
                var mutatingCaptureDispatched = false;
                try
                {
                    token.ThrowIfCancellationRequested();
                    StartBridge(target.ProcessId);
                    if (!Current())
                    {
                        TraceWindowFailure("exchange-target-changed");
                        return null;
                    }
                    mutatingCaptureDispatched = typedBitBlt &&
                        NativeUiDiscoveryContract.Text(frame, "operation") == "capture_observed_bitblt_png";
                    // The observer must finish its foreground restoration even if the caller cancels.
                    var result = await _bridgeClient.SendAsync(AuthorizationNonce, frame,
                        mutatingCaptureDispatched ? CancellationToken.None : token).ConfigureAwait(false);
                    if (!result.IsAvailable) TraceWindowFailure("exchange-unavailable");
                    if (mutatingCaptureDispatched && !result.IsAvailable)
                        throw new ObservedBitBltOutcomeUnknownException();
                    token.ThrowIfCancellationRequested();
                    return result.IsAvailable ? result.Payload : null;
                }
                catch (OperationCanceledException) when (token.IsCancellationRequested)
                {
                    throw;
                }
                catch (Exception error) when (error is not ObservedBitBltOutcomeUnknownException)
                {
                    TraceWindowFailure("exchange-failed", error);
                    if (mutatingCaptureDispatched) throw new ObservedBitBltOutcomeUnknownException();
                    return null;
                }
                finally
                {
                    try { await DisposeBridgeAsync(allowNaturalExit: mutatingCaptureDispatched).ConfigureAwait(false); }
                    catch (NativeSceneObserverCleanupException) when (mutatingCaptureDispatched)
                    {
                        throw new ObservedBitBltOutcomeUnknownException();
                    }
                }
            }
            var request = new JsonObject
            {
                ["operation"] = preparationOperation,
                ["processId"] = target.ProcessId,
                ["processIdentity"] = target.ProcessIdentity,
                ["hwnd"] = hwnd,
                ["rootRuntimeId"] = JsonSerializer.SerializeToNode(runtimeId),
                ["maxWidth"] = MaximumObservedWindowWidth,
            };
            if (!guardedReceipt && (rejectProbablyBlack || options.Evidence || annotation.HasValue)) request["rejectProbablyBlack"] = true;
            if (annotation is { } markOptions)
            {
                request["operation"] = "capture_observed_window_png";
                request["annotation"] = new JsonObject
                {
                    ["maxDepth"] = markOptions.MaxDepth,
                    ["interactiveOnly"] = markOptions.InteractiveOnly,
                };
            }
            async Task<JsonObject?> ExchangeCapture(JsonObject frame, CancellationToken token)
            {
                var reply = await Exchange(frame, token).ConfigureAwait(false);
                if (compositor && reply is { Count: 1 } && TryGetString(reply, "refusal", out var refusal))
                    throw new ObservedCompositorRefusalException($"Compositor capture was refused: {refusal}");
                return reply;
            }

            var payload = annotation.HasValue
                ? await ExchangeCapture(request, cancellationToken).ConfigureAwait(false)
                : await ExchangeObservedWindowPngAsync(request, ExchangeCapture, Current, handoff, cancellationToken).ConfigureAwait(false);
            if (payload is null && typedBitBlt && NativeUiDiscoveryContract.Text(request, "operation") == "capture_observed_bitblt_png")
                throw new ObservedBitBltOutcomeUnknownException();
            JsonNode? marks = null;
            if (annotation.HasValue && payload is not null)
            {
                marks = payload["marks"];
                payload.Remove("marks");
            }
            if (payload is null)
                return Unavailable(NativeUiDiscoveryContract.Text(request, "operation") == preparationOperation
                    ? "preparation-failed" : "capture-no-valid-receipt");
            if (!IsWithinObservedWindowBounds(payload, hwnd, MaximumObservedWindowWidth))
                return Unavailable("capture-invalid-bounds");
            if (!TryReadPng(payload, target, out var png, observedWindow: true, guardedReceipt: guardedReceipt))
                return Unavailable("capture-png-unreadable");
            if (!IsValidObservedWindowPng(png, payload, MaximumObservedWindowWidth))
                return Unavailable("capture-invalid-png");

            if (cancellationToken.IsCancellationRequested || !Current())
                return null;

            var provenance = (JsonObject)payload["provenance"]!;
            var markProjection = annotation.HasValue ? ReadWindowAnnotation(marks, provenance, target, hwnd, runtimeId) : null;
            if (annotation.HasValue && markProjection is null) return null;
            var raster = new ObservedWindowPng(png, provenance["width"]!.GetValue<int>(), provenance["height"]!.GetValue<int>())
            {
                Annotation = markProjection,
            };
            ScreenshotTargetComparison? comparison = options.Target is { } expected
                ? new ScreenshotTargetComparison(expected, new ScreenshotPhysicalTarget(hwnd, raster.Width, raster.Height))
                : null;
            var previewOnly = comparison is { Matches: false };
            if (!previewOnly && options.Crop is { } crop && !crop.Fits(raster.Width, raster.Height))
                throw new ArgumentOutOfRangeException(nameof(options), "Crop rectangle must be within the original raster bounds.");

            var formatted = ObservedWindowScreenshot.Format(raster, options, quality, previewOnly);
            if (cancellationToken.IsCancellationRequested || !Current()) return null;
            if (formatted is null)
            {
                if (comparison.HasValue) return null;
                throw new IOException("The captured window could not be encoded.");
            }
            async Task<bool> VerifyGuardedRasterBeforePublicationAsync()
            {
                var expectedGeometry = request["geometry"];
                request.Remove("geometry");
                request["operation"] = preparationOperation;
                var observed = await ExchangeCapture(request, cancellationToken).ConfigureAwait(false);
                return IsPreparedWindow(observed, request, 5) &&
                    JsonNode.DeepEquals(expectedGeometry, observed!["geometry"]) && Current();
            }

            var format = options.Format;
            if (formatted.Hd is not { } hdBytes)
            {
                if (guardedReceipt && !await VerifyGuardedRasterBeforePublicationAsync().ConfigureAwait(false)) return null;
                return new RetainedWindowScreenshot(formatted.Preview, format, formatted.Width, formatted.Height,
                    provenance, null, null, null, comparison, Current);
            }

            var store = GetOrCreateArtifactStore();
            var captureId = CreateOpaqueId();
            Task<NativeSceneArtifactStaging> Stage(string mediaType, byte[] bytes) =>
                store.StageRasterFileAsync(_debugSessionId, captureId, mediaType, ArtifactSchemaVersion, bytes, cancellationToken);

            NativeSceneArtifactStaging? raw = null, cropped = null, hd = null;
            var retained = false;
            try
            {
                if (options.Evidence) raw = await Stage("image/png", raster.Bytes).ConfigureAwait(false);
                if (formatted.Crop is { } cropPng) cropped = await Stage("image/png", cropPng).ConfigureAwait(false);
                hd = await Stage("image/" + format, hdBytes).ConfigureAwait(false);

                async Task<bool> Commit(NativeSceneArtifactStaging staged, string? expectedSha256 = null)
                {
                    var commit = await staged.CommitWhileCurrentAsync(Current, cancellationToken).ConfigureAwait(false);
                    if (commit.Descriptor is { } descriptor &&
                        (expectedSha256 is null || StringComparer.Ordinal.Equals(descriptor.Sha256, expectedSha256)))
                        return true;
                    if (!Current()) return false;
                    throw new IOException("The captured window files could not be retained together.");
                }

                if ((raw is not null && !await Commit(raw, payload["sha256"]!.GetValue<string>()).ConfigureAwait(false)) ||
                    (cropped is not null && !await Commit(cropped).ConfigureAwait(false)) ||
                    !await Commit(hd).ConfigureAwait(false) || !Current() ||
                    guardedReceipt && !await VerifyGuardedRasterBeforePublicationAsync().ConfigureAwait(false))
                    return null;

                var result = new RetainedWindowScreenshot(formatted.Preview, format,
                    formatted.Width, formatted.Height, provenance, hd, raw, cropped, comparison, Current)
                {
                    Annotation = markProjection,
                };
                retained = true;
                return result;
            }
            finally
            {
                if (!retained)
                {
                    if (raw is not null) await raw.DiscardRasterAsync().ConfigureAwait(false);
                    if (cropped is not null) await cropped.DiscardRasterAsync().ConfigureAwait(false);
                    if (hd is not null) await hd.DiscardRasterAsync().ConfigureAwait(false);
                }
            }
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (NativeSceneObserverCleanupException error)
        {
            TraceWindowFailure("capture-cleanup", error);
            return null;
        }
        finally
        {
            _gate.Release();
        }
    }

    private static async Task<JsonObject?> ExchangeObservedWindowPngAsync(
        JsonObject request, Func<JsonObject, CancellationToken, Task<JsonObject?>> exchange,
        Func<bool> current, StealthRestoreHandoff handoff, CancellationToken cancellationToken)
    {
        if (!current()) return null;
        var prepared = await exchange(request, cancellationToken).ConfigureAwait(false);
        var operation = NativeUiDiscoveryContract.Text(request, "operation");
        var compositor = operation == "prepare_observed_compositor_png";
        var guardedReceipt = compositor || operation == "prepare_observed_bitblt_png";
        if (!IsPreparedWindow(prepared, request, guardedReceipt ? 5 : 6)) return null;
        var maxWidth = request["maxWidth"]!.GetValue<int>();
        var width = 0;
        var height = 0;
        JsonObject? geometry = null;
        if (guardedReceipt)
        {
            geometry = prepared!["geometry"] as JsonObject;
            if (geometry is not { Count: 5 } ||
                !JsonNode.DeepEquals(geometry["hwnd"], request["hwnd"]) ||
                !JsonNode.DeepEquals(geometry["process_id"], request["processId"]) ||
                !TryGetInt32(geometry, "dpi", out var dpi) || dpi <= 0 ||
                !TryReadCaptureBounds(geometry["window_bounds"], "screen", "GetWindowRect", out width, out height) ||
                width > maxWidth || height > MaximumObservedWindowWidth ||
                !TryReadCaptureBounds(geometry["client_rect"], "client", "GetClientRect", out _, out _))
                return null;
        }
        else if (!TryGetInt32(prepared!, "width", out width) || width < 1 || width > maxWidth ||
            !TryGetInt32(prepared!, "height", out height) || height is < 1 or > MaximumObservedWindowWidth)
            return null;

        cancellationToken.ThrowIfCancellationRequested();
        if (!current() || !await handoff(current, cancellationToken).ConfigureAwait(false) || !current()) return null;
        cancellationToken.ThrowIfCancellationRequested();

        // The scene pipe serves one request per observer. The next authenticated exchange
        // must revalidate these exact bounds and the same window root before taking pixels.
        if (geometry is not null)
        {
            request["operation"] = compositor ? "capture_observed_compositor_png" : "capture_observed_bitblt_png";
            request["geometry"] = geometry.DeepClone();
            var capture = await exchange(request, cancellationToken).ConfigureAwait(false);
            if (capture?["provenance"] is JsonObject receipt &&
                IsExpectedGuardedRasterReceipt(receipt, request, geometry, width, height, compositor)) return capture;
            return null;
        }

        request["operation"] = "capture_observed_window_png";
        request["width"] = width;
        request["height"] = height;
        var payload = await exchange(request, cancellationToken).ConfigureAwait(false);
        return payload?["provenance"] is JsonObject provenance &&
            TryGetInt32(provenance, "width", out var actualWidth) && actualWidth == width &&
            TryGetInt32(provenance, "height", out var actualHeight) && actualHeight == height ? payload : null;
    }

    private static WindowAnnotation? ReadWindowAnnotation(JsonNode? node, JsonObject provenance,
        NativeSceneTargetIdentity target, long hwnd, int[] rootRuntimeId)
    {
        if (node is not JsonArray { Count: <= 4096 } rows || provenance["windowBounds"] is not JsonObject window ||
            !TryGetInt32(window, "left", out var left) || !TryGetInt32(window, "top", out var top) ||
            !TryGetInt32(window, "right", out var right) || !TryGetInt32(window, "bottom", out var bottom) ||
            !TryGetInt32(provenance, "dpi", out var dpi))
            return null;

        var marks = new WindowAnnotationMark[rows.Count];
        for (var i = 0; i < marks.Length; i++)
        {
            if (rows[i] is not JsonObject { Count: 5 } row || row["bounds"] is not JsonObject { Count: 4 } bounds ||
                !Coordinate(bounds, "x", out var x) || !Coordinate(bounds, "y", out var y) ||
                !Coordinate(bounds, "width", out var width) || !Coordinate(bounds, "height", out var height) ||
                width <= 0 || height <= 0 || x >= right || y >= bottom || x + width <= left || y + height <= top ||
                !ReadMarkLabel(row, "name", out var name) || !TryGetString(row, "type", out var type) ||
                !ReadMarkLabel(row, "automationId", out var automationId))
                return null;
            var runtimeId = FlaUIBridge.Commands.NativeUiActionContract.ReadPreparedRuntimeId(row["runtimeId"]);
            if (runtimeId.Length == 0) return null;
            marks[i] = new WindowAnnotationMark(runtimeId, new PhysicalAnnotationBounds(x, y, x + width, y + height),
                name, type, automationId);
        }

        return new WindowAnnotation(target, hwnd, rootRuntimeId, new PhysicalAnnotationBounds(left, top, right, bottom), dpi, marks);

        static bool ReadMarkLabel(JsonObject row, string key, out string value)
        {
            value = string.Empty;
            if (row[key] is not JsonValue item || !item.TryGetValue<string>(out var label) || label is null) return false;
            value = label;
            return true;
        }

        static bool Coordinate(JsonObject bounds, string key, out double result)
        {
            result = 0;
            return bounds[key] is JsonValue value && value.TryGetValue(out result) &&
                result >= int.MinValue && result <= int.MaxValue;
        }
    }

    private static bool IsPreparedWindow(JsonObject? prepared, JsonObject request, int count) =>
        prepared is not null && prepared.Count == count &&
        JsonNode.DeepEquals(prepared["processId"], request["processId"]) &&
        JsonNode.DeepEquals(prepared["processIdentity"], request["processIdentity"]) &&
        JsonNode.DeepEquals(prepared["hwnd"], request["hwnd"]) &&
        JsonNode.DeepEquals(prepared["rootRuntimeId"], request["rootRuntimeId"]);

    private static bool TryReadCaptureBounds(JsonNode? value, string space, string api, out int width, out int height)
    {
        width = height = 0;
        if (value is not JsonObject { Count: 7 } rect ||
            NativeUiDiscoveryContract.Text(rect, "unit") != "physical_px" ||
            NativeUiDiscoveryContract.Text(rect, "coordinate_space") != space ||
            NativeUiDiscoveryContract.Text(rect, "source_api") != api ||
            !TryGetInt32(rect, "left", out var left) || !TryGetInt32(rect, "top", out var top) ||
            !TryGetInt32(rect, "right", out var right) || !TryGetInt32(rect, "bottom", out var bottom) ||
            (long)right - left is <= 0 or > int.MaxValue || (long)bottom - top is <= 0 or > int.MaxValue)
            return false;
        width = right - left;
        height = bottom - top;
        return true;
    }

    private static bool IsExpectedGuardedRasterReceipt(JsonObject receipt, JsonObject request, JsonObject geometry,
        int windowWidth, int windowHeight, bool compositor)
    {
        if (!JsonNode.DeepEquals(receipt["processIdentity"], request["processIdentity"]) ||
            !JsonNode.DeepEquals(receipt["process_id"], geometry["process_id"]) ||
            !JsonNode.DeepEquals(receipt["hwnd"], geometry["hwnd"]) ||
            !JsonNode.DeepEquals(receipt["dpi"], geometry["dpi"]) ||
            !JsonNode.DeepEquals(receipt["window_bounds"], geometry["window_bounds"]) ||
            !JsonNode.DeepEquals(receipt["client_rect"], geometry["client_rect"]) ||
            receipt["capture_stability"] is not JsonObject { Count: 2 } stability ||
            !JsonNode.DeepEquals(stability["before"], geometry) || !JsonNode.DeepEquals(stability["after"], geometry) ||
            receipt["foreground"] is not JsonObject foreground ||
            !AllowedPolicy(receipt["capture_policy"]) ||
            receipt["bridge_assembly"] is not JsonObject { Count: 2 } bridge || !TryGetString(bridge, "path", out _) ||
            !TryGetString(bridge, "sha256", out var sha) || sha.Length != 64 ||
            sha.Any(c => c is not (>= '0' and <= '9' or >= 'a' and <= 'f')) ||
            !TryGetInt32(receipt, "width", out var width) || !TryGetInt32(receipt, "height", out var height) ||
            width < 1 || height < 1)
            return false;

        var method = NativeUiDiscoveryContract.Text(receipt, "method");
        if (method == "PrintWindow")
            return receipt.Count == 15 && foreground.Count == 1 && FalseValue(foreground["mutation_attempted"]) &&
                TryGetInt32(receipt, "flags", out var flags) && flags == 2 &&
                FiniteNumber(receipt["variance"]) && width == windowWidth && height == windowHeight;

        if (!compositor)
            return method == "BitBlt" && width == windowWidth && height == windowHeight &&
                IsExpectedTypedBitBltReceipt(receipt, geometry, foreground);
        if (foreground.Count != 1 || !FalseValue(foreground["mutation_attempted"])) return false;

        if (NativeUiDiscoveryContract.Text(receipt, "method") != "WindowsGraphicsCapture" ||
            NativeUiDiscoveryContract.Text(receipt, "source_api") != "GraphicsCaptureItem.CreateForWindow" ||
            NativeUiDiscoveryContract.Text(receipt, "capture_authority") != "hwnd_compositor_frame" ||
            NativeUiDiscoveryContract.Text(receipt, "evidence_grade") != "compositor_window_raster" ||
            !TryGetInt32(receipt, "alternate_attempts", out var attempts) || attempts != 1 ||
            receipt["compositor"] is not JsonObject { Count: 6 } frame ||
            !TryGetInt64(frame, "frame_time_ticks", out var ticks) || ticks <= 0 || !FalseValue(frame["window_closed"]) ||
            !AllowedPolicy(frame["policy"]) || !MatchesRaster(frame["item_size"]) || !MatchesRaster(frame["frame_content_size"]) ||
            frame["process_identity"] is not JsonObject { Count: 3 } owner ||
            NativeUiDiscoveryContract.Text(owner, "owner") != "retained_observed_process" ||
            !JsonNode.DeepEquals(owner["process_id"], request["processId"]) ||
            !JsonNode.DeepEquals(owner["connected_process_id"], request["processId"]))
            return false;
        return NativeUiDiscoveryContract.Text(receipt, "fallback_reason") switch
        {
            "printwindow_failed" => receipt.Count == 19,
            "probable_black_printwindow" => receipt.Count == 22 &&
                NativeUiDiscoveryContract.Text(receipt, "printwindow_classification") == "probable_black_discarded" &&
                FiniteNumber(receipt["printwindow_variance"]) &&
                receipt["printwindow_analysis"] is JsonObject { Count: 2 } analysis &&
                NativeUiDiscoveryContract.Text(analysis, "classification") == "PROBABLE_BLACK_FRAME" &&
                JsonNode.DeepEquals(receipt["printwindow_variance"], analysis["variance"]),
            _ => false,
        };

        bool MatchesRaster(JsonNode? node) => node is JsonObject { Count: 2 } size &&
            TryGetInt32(size, "width", out var itemWidth) && itemWidth == width &&
            TryGetInt32(size, "height", out var itemHeight) && itemHeight == height;
        static bool FalseValue(JsonNode? node) => node is JsonValue value && value.TryGetValue<bool>(out var flag) && !flag;
        static bool FiniteNumber(JsonNode? node) => node is JsonValue value &&
            value.TryGetValue<double>(out var number) && double.IsFinite(number);
        static bool AllowedPolicy(JsonNode? node) => node is JsonObject { Count: 3 } policy &&
            NativeUiDiscoveryContract.Text(policy, "status") == "ALLOWED" &&
            NativeUiDiscoveryContract.Text(policy, "source_api") == "GetWindowDisplayAffinity" &&
            TryGetInt32(policy, "affinity", out var affinity) && affinity == 0;
    }

    private static bool IsExpectedTypedBitBltReceipt(JsonObject receipt, JsonObject geometry, JsonObject foreground)
    {
        const string authority = "foreground_window_gdi_raster";
        return receipt.Count == 24 &&
            NativeUiDiscoveryContract.Text(receipt, "fallback") == "flash-focus" &&
            NativeUiDiscoveryContract.Text(receipt, "fallback_reason") == "probable_black_printwindow" &&
            NativeUiDiscoveryContract.Text(receipt, "authority") == authority &&
            NativeUiDiscoveryContract.Text(receipt, "capture_authority") == authority &&
            NativeUiDiscoveryContract.Text(receipt, "source_api") == "GetWindowDC" &&
            NativeUiDiscoveryContract.Text(receipt, "rop") == "SRCCOPY" &&
            NativeUiDiscoveryContract.Text(receipt, "evidence_grade") == "typed_bitblt_fallback" &&
            TryGetInt32(receipt, "alternate_attempts", out var attempts) && attempts == 1 &&
            NativeUiDiscoveryContract.Text(receipt, "printwindow_classification") == "probable_black_discarded" &&
            receipt["printwindow_variance"] is JsonValue variance && variance.TryGetValue<double>(out var number) &&
            double.IsFinite(number) && number >= 0 &&
            receipt["printwindow_analysis"] is JsonObject { Count: 2 } analysis &&
            NativeUiDiscoveryContract.Text(analysis, "classification") == "PROBABLE_BLACK_FRAME" &&
            JsonNode.DeepEquals(variance, analysis["variance"]) &&
            foreground.Count == 2 && foreground["activation"] is JsonObject { Count: 4 } activation &&
            JsonNode.DeepEquals(activation["foreground_hwnd"], geometry["hwnd"]) && Verified(activation) &&
            foreground["restoration"] is JsonObject { Count: 6 } restoration && Verified(restoration) &&
            True(restoration["required"]) && TryGetInt64(restoration, "foreground_hwnd", out var saved) && saved != 0 &&
            TryGetInt32(restoration, "process_id", out var savedOwner) && savedOwner > 0;

        static bool Verified(JsonObject transition) => True(transition["attempted"]) &&
            True(transition["set_foreground_returned"]) && True(transition["verified"]);
        static bool True(JsonNode? node) => node is JsonValue value && value.TryGetValue<bool>(out var flag) && flag;
    }

    internal static bool TryValidateObservedWindowRequest(JsonObject window, int maxWidth, out long hwnd, out int[] runtimeId)
    {
        hwnd = 0;
        runtimeId = [];
        return maxWidth is >= 1 and <= MaximumObservedWindowWidth &&
            NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out hwnd, out runtimeId);
    }

    private static bool IsWithinObservedWindowBounds(JsonObject payload, long hwnd, int maxWidth)
    {
        if (payload["provenance"] is not JsonObject provenance ||
            !TryGetInt64(provenance, "hwnd", out var observedHwnd) || observedHwnd != hwnd ||
            !TryGetInt32(provenance, "width", out var width) || width > maxWidth ||
            !TryGetInt32(provenance, "height", out var height) || height > MaximumObservedWindowWidth ||
            !TryGetInt32(payload, "byteLength", out var byteLength) ||
            byteLength > MaximumObservedWindowPngBytes)
        {
            return false;
        }

        return payload["pngBase64"] is JsonValue node &&
               node.TryGetValue<string>(out var pngBase64) &&
               pngBase64.Length <= MaximumObservedWindowPngBase64Length;
    }

    private static bool IsValidObservedWindowPng(byte[] png, JsonObject payload, int maxWidth)
    {
        ReadOnlySpan<byte> signature = [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A];
        ReadOnlySpan<byte> end = [0, 0, 0, 0, 73, 69, 78, 68, 0xAE, 0x42, 0x60, 0x82];
        if (!OperatingSystem.IsWindowsVersionAtLeast(10) || png.Length < 57 || !png.AsSpan(0, 8).SequenceEqual(signature) ||
            !png.AsSpan().EndsWith(end) || System.Buffers.Binary.BinaryPrimitives.ReadUInt32BigEndian(png.AsSpan(8, 4)) != 13 ||
            png[12] != 'I' || png[13] != 'H' || png[14] != 'D' || png[15] != 'R' ||
            payload["provenance"] is not JsonObject provenance)
        {
            return false;
        }

        var declaredWidth = System.Buffers.Binary.BinaryPrimitives.ReadInt32BigEndian(png.AsSpan(16, 4));
        var declaredHeight = System.Buffers.Binary.BinaryPrimitives.ReadInt32BigEndian(png.AsSpan(20, 4));
        if (declaredWidth is < 1 or > MaximumObservedWindowWidth || declaredHeight is < 1 or > MaximumObservedWindowWidth ||
            declaredWidth > maxWidth || !TryGetInt32(provenance, "width", out var width) || width != declaredWidth ||
            !TryGetInt32(provenance, "height", out var height) || height != declaredHeight) return false;
        return true;
    }

    internal bool TryGetCandidate(NativeSceneContractContext contract, out JsonElement candidate)
    {
        if (_session is not { } session || !session.TryGetNativeSceneTargetIdentity(out var targetIdentity))
        {
            candidate = default;
            return false;
        }

        candidate = JsonSerializer.SerializeToElement(new
        {
            processId = targetIdentity.ProcessId,
            processIdentity = targetIdentity.ProcessIdentity,
            hwnd = (string?)null,
            executableSha256 = targetIdentity.ExecutableSha256,
            assemblyVersion = targetIdentity.AssemblyVersion,
            probeVersion = targetIdentity.ProbeVersion,
            observerVersions = Array.Empty<object>(),
            contractSetHash = contract.ContractSetHash,
            storyHash = (string?)null,
            capturedAt = DateTimeOffset.UtcNow.ToString("O", CultureInfo.InvariantCulture),
            source = new
            {
                kind = "launch_manifest",
                verification = "verified",
            },
        });
        return true;
    }

    internal bool MatchesExpectedCandidateIdentity(JsonElement expectedCandidateIdentity)
    {
        return _session is { } session &&
               session.TryGetNativeSceneCaptureTargetIdentity(out var targetIdentity)
               && (expectedCandidateIdentity.ValueKind == JsonValueKind.Null ||
                   (expectedCandidateIdentity.ValueKind == JsonValueKind.Object &&
                    MatchesExpectedValue(expectedCandidateIdentity, "executableSha256", targetIdentity.ExecutableSha256) &&
                    MatchesExpectedValue(expectedCandidateIdentity, "assemblyVersion", targetIdentity.AssemblyVersion) &&
                    MatchesExpectedValue(expectedCandidateIdentity, "probeVersion", targetIdentity.ProbeVersion)));
    }
    internal Task<JsonObject> WaitForStableAsync(JsonElement sceneRequest, CancellationToken cancellationToken) =>
        _stabilityCoordinator.WaitForStableAsync(sceneRequest, cancellationToken);
    internal Task<JsonObject> CaptureElementAsync(JsonElement request, CancellationToken cancellationToken) =>
        CaptureElementAsync(request, NativeSceneContractCatalog.LegacyContract, cancellationToken);

    internal Task<JsonObject> CaptureElementAsync(JsonElement request, NativeSceneContractContext contract, CancellationToken cancellationToken) =>
        CaptureSceneAsync(request, isElement: true, contract, cancellationToken);

    internal Task<JsonObject> CaptureNativeSceneAsync(JsonElement request, CancellationToken cancellationToken) =>
        CaptureNativeSceneAsync(request, NativeSceneContractCatalog.LegacyContract, cancellationToken);

    internal Task<JsonObject> CaptureNativeSceneAsync(JsonElement request, NativeSceneContractContext contract, CancellationToken cancellationToken) =>
        CaptureSceneAsync(request, isElement: false, contract, cancellationToken);

    private async Task<JsonObject> CaptureSceneAsync(
        JsonElement request,
        bool isElement,
        NativeSceneContractContext contract,
        CancellationToken cancellationToken)
    {
        await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            if (Volatile.Read(ref _disposed) != 0)
            {
                return new JsonObject
                {
                    ["kind"] = "tool_error",
                    ["tool"] = isElement ? "capture_element_snapshot" : "capture_native_scene",
                    ["code"] = "UNSUPPORTED_CAPABILITY",
                    ["message"] = "Native scene capability is unsupported.",
                };
            }

            if (_bridgeProcess is not null) await DisposeBridgeAsync().ConfigureAwait(false);

            return isElement
                ? await GetOrCreateCaptureCoordinator().CaptureElementAsync(request, contract, cancellationToken).ConfigureAwait(false)
                : await GetOrCreateCaptureCoordinator().CaptureNativeSceneAsync(request, contract, cancellationToken).ConfigureAwait(false);
        }
        catch (NativeSceneObserverCleanupException)
        {
            return new JsonObject
            {
                ["kind"] = "tool_error",
                ["tool"] = isElement ? "capture_element_snapshot" : "capture_native_scene",
                ["code"] = "OBSERVER_UNAVAILABLE",
                ["message"] = "Native-scene observer cleanup is unconfirmed.",
            };
        }
        finally
        {
            _gate.Release();
        }
    }



    internal Task<NativeSceneVisualEvidenceResult> CaptureVisualEvidenceAsync(
        JsonElement sceneRequest,
        JsonElement evidenceScope,
        JsonElement candidate,
        CancellationToken cancellationToken)
        => CaptureVisualEvidenceAsync(sceneRequest, evidenceScope, candidate, NativeSceneContractCatalog.LegacyContract, cancellationToken);

    internal async Task<NativeSceneVisualEvidenceResult> CaptureVisualEvidenceAsync(
        JsonElement sceneRequest,
        JsonElement evidenceScope,
        JsonElement candidate,
        NativeSceneContractContext contract,
        CancellationToken cancellationToken)
    {
        var entered = false;
        try
        {
            await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
            entered = true;
            if (_bridgeProcess is not null) await DisposeBridgeAsync().ConfigureAwait(false);
            if (!SupportsVisualEvidence || _session is not { } session || !session.TryGetNativeSceneCaptureTargetIdentity(out var targetIdentity))
            {
                return NativeSceneVisualEvidenceResult.CandidateMismatch();
            }

            NativeSceneBridgeCallResult bridgeResult;
            try
            {
                StartBridge(targetIdentity.ProcessId);
                bridgeResult = await _bridgeClient.SendAsync(
                    AuthorizationNonce,
                    new JsonObject
                    {
                        ["operation"] = "capture_visual_evidence",
                        ["processId"] = targetIdentity.ProcessId,
                        ["processIdentity"] = targetIdentity.ProcessIdentity,
                    },
                    cancellationToken).ConfigureAwait(false);
            }
            catch (Exception)
            {
                return NativeSceneVisualEvidenceResult.ObserverUnavailable();
            }
            finally
            {
                await DisposeBridgeAsync().ConfigureAwait(false);
            }

            if (!bridgeResult.IsAvailable ||
                bridgeResult.Payload is null ||
                !TryReadPng(bridgeResult.Payload, targetIdentity, out var png))
            {
                return NativeSceneVisualEvidenceResult.ObserverUnavailable();
            }

            if (!session.TryGetNativeSceneCaptureTargetIdentity(out var recheckedTargetIdentity) ||
                !targetIdentity.Equals(recheckedTargetIdentity))
            {
                return NativeSceneVisualEvidenceResult.CandidateMismatch();
            }

            NativeSceneArtifactStaging? staged = null;
            var committed = false;
            try
            {
                var capturedAt = DateTimeOffset.UtcNow;
                var captureId = CreateOpaqueId();
                staged = await GetOrCreateArtifactStore().StageAsync(
                    _debugSessionId,
                    captureId,
                    "image/png",
                    ArtifactSchemaVersion,
                    png,
                    cancellationToken).ConfigureAwait(false);
                if (!session.TryGetNativeSceneCaptureTargetIdentity(out recheckedTargetIdentity) ||
                    !targetIdentity.Equals(recheckedTargetIdentity))
                {
                    return NativeSceneVisualEvidenceResult.CandidateMismatch();
                }

                var stability = await _stabilityCoordinator.RevalidateForCaptureAsync(sceneRequest, cancellationToken).ConfigureAwait(false);
                if (!session.TryGetNativeSceneCaptureTargetIdentity(out recheckedTargetIdentity) ||
                    !targetIdentity.Equals(recheckedTargetIdentity))
                {
                    return NativeSceneVisualEvidenceResult.CandidateMismatch();
                }

                var commit = await staged.CommitAsync(cancellationToken).ConfigureAwait(false);
                if (commit.Descriptor is not { } descriptor)
                {
                    return NativeSceneVisualEvidenceResult.ArtifactWriteFailed();
                }

                committed = true;
                return NativeSceneVisualEvidenceResult.Succeeded(CreateVisualEvidenceManifest(
                    contract,
                    sceneRequest,
                    evidenceScope,
                    candidate,
                    stability,
                    descriptor,
                    captureId,
                    capturedAt));
            }
            catch (Exception)
            {
                return NativeSceneVisualEvidenceResult.ArtifactWriteFailed();
            }
            finally
            {
                if (staged is not null && !committed)
                {
                    await staged.AbortAsync(CancellationToken.None).ConfigureAwait(false);
                }
            }
        }
        catch (NativeSceneObserverCleanupException)
        {
            return NativeSceneVisualEvidenceResult.ObserverUnavailable();
        }
        catch (OperationCanceledException)
        {
            return NativeSceneVisualEvidenceResult.ObserverUnavailable();
        }
        finally
        {
            if (entered)
            {
                _gate.Release();
            }
        }
    }

    internal async Task<NativeSceneArtifactReadResult> ReadCaptureArtifactAsync(
        string artifactId,
        long offset,
        int maxBytes,
        CancellationToken cancellationToken)
    {
        var entered = false;
        try
        {
            await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
            entered = true;
            if (Volatile.Read(ref _disposed) != 0 || _artifactStore is null)
            {
                return new NativeSceneArtifactReadError("ARTIFACT_NOT_FOUND", "Artifact is not available.");
            }

            return await _artifactStore.ReadAsync(
                _debugSessionId,
                artifactId,
                offset,
                maxBytes,
                cancellationToken).ConfigureAwait(false);
        }
        catch (OperationCanceledException)
        {
            return new NativeSceneArtifactReadError("ARTIFACT_NOT_FOUND", "Artifact is not available.");
        }
        finally
        {
            if (entered)
            {
                _gate.Release();
            }
        }
    }

    public async ValueTask DisposeAsync()
    {
        var firstDisposal = Interlocked.Exchange(ref _disposed, 1) == 0;
        if (firstDisposal && _session is { } session)
            session.NativeUiInvokeAuthorityRevoked -= OnUiInvokeAuthorityRevoked;
        _uiInvoke.Retire();

        await _gate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (_cleanupComplete) return;
            await _uiInvoke.DisposeAsync().ConfigureAwait(false);
            await DisposeBridgeAsync().ConfigureAwait(false);
            await _probeChannel.DisposeAsync().ConfigureAwait(false);
            if (_artifactStore is { } store)
            {
                _artifactStore = null;
                try
                {
                    await store.StopSessionAsync(_debugSessionId, CancellationToken.None).ConfigureAwait(false);
                }
                finally
                {
                    await store.DisposeAsync().ConfigureAwait(false);
                }
            }
            _cleanupComplete = true;
        }
        finally
        {
            _gate.Release();
        }
    }

    private NativeSceneArtifactStore GetOrCreateArtifactStore() => _artifactStore ??= new NativeSceneArtifactStore(
        _artifactRoot ?? Path.Combine(Path.GetTempPath(), "netcoredbg-mcp-native-scene"),
        TimeProvider.System);
    private NativeSceneCaptureCoordinator GetOrCreateCaptureCoordinator() => _captureCoordinator ??=
        new NativeSceneCaptureCoordinator(
            GetOrCreateArtifactStore(),
            _debugSessionId,
            CreateCurrentCandidate,
            GetCurrentCaptureTarget,
            _probeChannel.CaptureAsync,
            CaptureGuardedAsync,
            SetCaptureStabilityObservation,
            _stabilityCoordinator.RevalidateForCaptureAsync);

    private JsonObject CreateCurrentCandidate(NativeSceneContractContext contract)
    {
        if (!TryGetCandidate(contract, out var candidate))
        {
            throw new InvalidOperationException("Native-scene capture candidate is unavailable.");
        }

        return JsonNode.Parse(candidate.GetRawText())!.AsObject();
    }

    private NativeSceneTargetIdentity? GetCurrentCaptureTarget() =>
        _session is { } session && session.TryGetNativeSceneCaptureTargetIdentity(out var target)
            ? target
            : null;

    private void SetCaptureStabilityObservation(JsonObject? observation) =>
        _captureStabilityObservation = observation is null ? null : observation.DeepClone().AsObject();

    private async Task<JsonObject> ObserveStabilityAsync(JsonElement _, CancellationToken cancellationToken)
    {
        var observation = _captureStabilityObservation;
        if (observation is not null)
        {
            await Task.Delay(TimeSpan.FromMilliseconds(100), cancellationToken).ConfigureAwait(false);
            return observation.DeepClone().AsObject();
        }

        var probe = await _probeChannel.CaptureAsync(cancellationToken).ConfigureAwait(false);
        if (probe is not null &&
            NativeSceneCaptureCoordinator.TryCloneStabilityObservation(probe["stability"] as JsonObject, out var stability))
        {
            return stability;
        }

        return await ObserveUnobservableStabilityAsync(default, cancellationToken).ConfigureAwait(false);
    }

    private async Task<JsonObject?> CaptureGuardedAsync(
        string operation,
        JsonObject request,
        CancellationToken cancellationToken)
    {
        if (_session is not { } session ||
            !session.TryGetNativeSceneCaptureTargetIdentity(out var target) ||
            !TryGetBoundWindowHandle(out var hwnd))
        {
            return null;
        }

        request["hwnd"] = hwnd;
        NativeSceneBridgeCallResult result;
        try
        {
            StartBridge(target.ProcessId);
            result = await _bridgeClient.SendAsync(AuthorizationNonce, request, cancellationToken).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (cancellationToken.IsCancellationRequested)
        {
            throw;
        }
        catch (Exception)
        {
            return null;
        }
        finally
        {
            await DisposeBridgeAsync().ConfigureAwait(false);
        }

        return result.IsAvailable &&
               result.Payload is not null &&
               session.TryGetNativeSceneCaptureTargetIdentity(out var recheckedTarget) &&
               target.Equals(recheckedTarget)
            ? result.Payload
            : null;
    }

    internal bool HasBoundWindow() => TryGetBoundWindowHandle(out _);

    private bool TryGetBoundWindowHandle(out long hwnd)
    {
        hwnd = 0;
        if (!OperatingSystem.IsWindows() || GetCurrentCaptureTarget() is not { } target)
        {
            return false;
        }

        try
        {
            using var process = Process.GetProcessById(target.ProcessId);
            _ = process.SafeHandle;
            if (process.HasExited ||
                !StringComparer.Ordinal.Equals(
                    target.ProcessIdentity,
                    string.Concat(
                        "process_",
                        process.Id.ToString(CultureInfo.InvariantCulture),
                        "_start_",
                        process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture))))
            {
                return false;
            }

            var window = FlaUIBridge.Commands.NativeApplicationWindow.Resolve(process);
            if (window == IntPtr.Zero || GetWindowThreadProcessId(window, out var owner) == 0 || owner != (uint)target.ProcessId)
                return false;
            hwnd = window.ToInt64();
            return true;
        }
        catch (Exception)
        {
            return false;
        }
    }


    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(nint window, out uint processId);

    [MemberNotNull(nameof(_bridgeClient))]
    private void StartBridge(int processId)
    {
        if (_bridgeClient is not null || _bridgeProcess is not null || !TryGetBridgePath(out var bridgePath))
        {
            throw new InvalidOperationException("The local native-scene observer cannot be started.");
        }

        var isAssembly = bridgePath.EndsWith(".dll", StringComparison.OrdinalIgnoreCase);
        var startInfo = new ProcessStartInfo
        {
            FileName = isAssembly
                ? Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") is { Length: > 0 } dotnetHost ? dotnetHost : "dotnet"
                : bridgePath,
            UseShellExecute = false,
            CreateNoWindow = true,
        };
        if (isAssembly)
        {
            startInfo.ArgumentList.Add(bridgePath);
        }

        var pipeName = "native-scene-" + CreateOpaqueId();
        startInfo.ArgumentList.Add("--native-scene-pipe");
        startInfo.ArgumentList.Add(pipeName);
        startInfo.ArgumentList.Add(AuthorizationNonce);
        startInfo.ArgumentList.Add(processId.ToString(CultureInfo.InvariantCulture));

        var process = Process.Start(startInfo)
            ?? throw new InvalidOperationException("The local native-scene observer process did not start.");
        _bridgeProcess = process;
        _bridgeClient = new NativeSceneBridgeClient(
            pipeName,
            BridgeTimeout,
            BridgeTimeout,
            BridgeTimeout,
            MaximumBridgeRequestBytes,
            MaximumBridgeResponseBytes);
    }

    private async ValueTask DisposeBridgeAsync(bool allowNaturalExit = false)
    {
        var client = _bridgeClient;
        _bridgeClient = null;
        if (client is not null)
        {
            try { await client.DisposeAsync().ConfigureAwait(false); }
            catch (Exception) { }
        }

        var process = _bridgeProcess;
        if (process is null) return;
        try
        {
            if (allowNaturalExit && !process.HasExited)
            {
                using var grace = new CancellationTokenSource(BridgeTimeout);
                try { await process.WaitForExitAsync(grace.Token).ConfigureAwait(false); }
                catch (OperationCanceledException) when (grace.IsCancellationRequested) { }
            }
            if (!process.HasExited)
            {
                try { _terminateBridge(process); }
                catch (Exception) when (process.HasExited) { }
                if (!process.HasExited)
                {
                    using var timeout = new CancellationTokenSource(BridgeTimeout);
                    await process.WaitForExitAsync(timeout.Token).ConfigureAwait(false);
                }
            }
            if (!process.HasExited) throw new InvalidOperationException("Observer exit is unconfirmed.");
            process.Dispose();
            _bridgeProcess = null;
        }
        catch (Exception exception)
        {
            throw new NativeSceneObserverCleanupException(exception);
        }
    }

    private bool TryGetBridgePath(out string bridgePath)
    {
        bridgePath = string.Empty;
        if (string.IsNullOrWhiteSpace(_bridgePath))
        {
            return false;
        }

        try
        {
            var resolved = Path.GetFullPath(_bridgePath);
            if (!File.Exists(resolved) ||
                (!resolved.EndsWith(".dll", StringComparison.OrdinalIgnoreCase) &&
                 !resolved.EndsWith(".exe", StringComparison.OrdinalIgnoreCase)))
            {
                return false;
            }

            bridgePath = resolved;
            return true;
        }
        catch (Exception)
        {
            return false;
        }
    }

    private static bool TryReadPng(JsonObject payload, NativeSceneTargetIdentity targetIdentity, out byte[] png,
        bool observedWindow = false, bool guardedReceipt = false)
    {
        png = Array.Empty<byte>();
        if (payload.Count != 4 ||
            !TryGetString(payload, "pngBase64", out var pngBase64) ||
            pngBase64.Length > MaximumPngBase64Length ||
            !TryGetInt32(payload, "byteLength", out var byteLength) ||
            byteLength is < 1 or > MaximumPngBytes ||
            !TryGetString(payload, "sha256", out var sha256) ||
            payload["provenance"] is not JsonObject provenance ||
            (!guardedReceipt && !IsExpectedProvenance(provenance, targetIdentity, observedWindow)))
        {
            return false;
        }

        try
        {
            png = Convert.FromBase64String(pngBase64);
        }
        catch (FormatException)
        {
            return false;
        }

        var actualSha256 = Convert.ToHexString(SHA256.HashData(png)).ToLowerInvariant();
        return png.Length == byteLength &&
               png.Length <= MaximumPngBytes &&
               StringComparer.Ordinal.Equals(pngBase64, Convert.ToBase64String(png)) &&
               StringComparer.Ordinal.Equals(sha256, actualSha256);
    }

    private static bool IsExpectedProvenance(JsonObject provenance, NativeSceneTargetIdentity targetIdentity, bool observedWindow)
    {
        return provenance.Count == (observedWindow ? 10 : 9) &&
               TryGetInt32(provenance, "processId", out var observedProcessId) && observedProcessId == targetIdentity.ProcessId &&
               TryGetString(provenance, "processIdentity", out var observedProcessIdentity) &&
               StringComparer.Ordinal.Equals(observedProcessIdentity, targetIdentity.ProcessIdentity) &&
               TryGetInt64(provenance, "hwnd", out var hwnd) && hwnd != 0 &&
               TryGetInt32(provenance, "width", out var width) && width > 0 &&
               TryGetInt32(provenance, "height", out var height) && height > 0 &&
               provenance["clientRect"] is JsonObject clientRect &&
               clientRect.Count == 4 &&
               TryGetInt32(clientRect, "left", out var left) &&
               TryGetInt32(clientRect, "top", out var top) &&
               TryGetInt32(clientRect, "right", out var right) && right > left &&
               TryGetInt32(clientRect, "bottom", out var bottom) && bottom > top &&
               TryGetInt32(provenance, "dpi", out var dpi) && dpi > 0 &&
               TryGetString(provenance, "captureMethod", out var captureMethod) &&
               StringComparer.Ordinal.Equals(captureMethod, "PrintWindow") &&
               TryGetInt32(provenance, "printWindowFlags", out var printWindowFlags) && printWindowFlags == 2 &&
               (!observedWindow || (provenance["windowBounds"] is JsonObject { Count: 4 } bounds &&
                   TryGetInt32(bounds, "left", out var windowLeft) && TryGetInt32(bounds, "right", out var windowRight) &&
                   TryGetInt32(bounds, "top", out var windowTop) && TryGetInt32(bounds, "bottom", out var windowBottom) &&
                   (long)windowRight - windowLeft == width && (long)windowBottom - windowTop == height));
    }

    private static JsonObject CreateVisualEvidenceManifest(
        NativeSceneContractContext contract,
        JsonElement sceneRequest,
        JsonElement evidenceScope,
        JsonElement candidate,
        JsonObject stability,
        NativeSceneArtifactDescriptor descriptor,
        string captureId,
        DateTimeOffset capturedAt)
    {
        var timestamp = capturedAt.ToString("O", CultureInfo.InvariantCulture);
        return new JsonObject
        {
            ["kind"] = "visual_evidence_capture",
            ["status"] = "COMPLETE",
            ["captureId"] = captureId,
            ["protocolVersion"] = contract.ProtocolVersion,
            ["schemaVersion"] = contract.SchemaVersion,
            ["sceneRequest"] = CloneObject(sceneRequest),
            ["evidenceScope"] = CloneObject(evidenceScope),
            ["capturedAt"] = timestamp,
            ["candidate"] = CloneObject(candidate),
            ["stability"] = stability.DeepClone(),
            ["atomicity"] = new JsonObject { ["authority"] = "not_applicable" },
            ["element"] = null,
            ["artifacts"] = new JsonArray
            {
                new JsonObject
                {
                    ["artifactId"] = descriptor.ArtifactId,
                    ["mediaType"] = descriptor.MediaType,
                    ["byteLength"] = descriptor.ByteLength,
                    ["sha256"] = descriptor.Sha256,
                    ["artifactSchemaVersion"] = descriptor.ArtifactSchemaVersion,
                    ["captureId"] = captureId,
                    ["retention"] = new JsonObject
                    {
                        ["endsOn"] = "session_stop_or_expiry",
                        ["maximumAgeSeconds"] = (int)ArtifactRetention.TotalSeconds,
                        ["expiresAt"] = capturedAt.Add(ArtifactRetention).ToString("O", CultureInfo.InvariantCulture),
                    },
                    ["evidenceGrade"] = "lossless_visual",
                    ["capturedAt"] = timestamp,
                    ["rasterCaptureId"] = CreateOpaqueId(),
                    ["adjacentToCaptureId"] = null,
                    ["relativeProvenance"] = "bridge_print_window",
                },
            },
            ["issues"] = new JsonArray(),
        };
    }

    private static Task<JsonObject> ObserveUnobservableStabilityAsync(JsonElement _, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        return Task.FromResult(new JsonObject
        {
            ["conditions"] = new JsonObject
            {
                ["dispatcherIdle"] = ConditionUnobservable(),
                ["stableLayout"] = ConditionUnobservable(),
                ["animationState"] = ConditionUnobservable(),
                ["windowGeometry"] = ConditionUnobservable(),
                ["contextMaterialization"] = ConditionUnobservable(),
                ["asyncLoadSettled"] = ConditionUnobservable(),
            },
        });
    }

    private static JsonObject ConditionUnobservable() => new() { ["state"] = "unobservable" };

    private static JsonObject CloneObject(JsonElement value) => JsonNode.Parse(value.GetRawText()) as JsonObject
        ?? throw new InvalidOperationException("A validated native-scene request projection was not an object.");

    private static bool TryGetString(JsonObject source, string name, out string value)
    {
        if (source[name] is JsonValue node && node.TryGetValue<string>(out var parsed) && !string.IsNullOrEmpty(parsed))
        {
            value = parsed;
            return true;
        }

        value = string.Empty;
        return false;
    }

    private static bool TryGetInt32(JsonObject source, string name, out int value)
    {
        value = 0;
        return source[name] is JsonValue node && node.TryGetValue(out value);
    }

    private static bool MatchesExpectedValue(JsonElement expectedCandidateIdentity, string propertyName, string? actual)
    {
        if (!expectedCandidateIdentity.TryGetProperty(propertyName, out var expected) || expected.ValueKind == JsonValueKind.Null)
        {
            return true;
        }

        return expected.ValueKind == JsonValueKind.String &&
               actual is not null &&
               StringComparer.Ordinal.Equals(expected.GetString(), actual);
    }
    private static bool TryGetInt64(JsonObject source, string name, out long value)
    {
        value = 0;
        return source[name] is JsonValue node && node.TryGetValue(out value);
    }

    private static string CreateOpaqueId()
    {
        Span<byte> bytes = stackalloc byte[32];
        try
        {
            RandomNumberGenerator.Fill(bytes);
            return Convert.ToBase64String(bytes).TrimEnd('=').Replace('+', '-').Replace('/', '_');
        }
        finally
        {
            CryptographicOperations.ZeroMemory(bytes);
        }
    }
}

internal sealed record NativeSceneVisualEvidenceResult(JsonObject? Manifest, string? Code, string? Message)
{
    internal static NativeSceneVisualEvidenceResult Succeeded(JsonObject manifest) => new(manifest, null, null);

    internal static NativeSceneVisualEvidenceResult ObserverUnavailable() => new(
        null,
        "OBSERVER_UNAVAILABLE",
        "Native-scene observer is unavailable.");

    internal static NativeSceneVisualEvidenceResult ArtifactWriteFailed() => new(
        null,
        "ARTIFACT_WRITE_FAILED",
        "Artifact could not be committed.");

    internal static NativeSceneVisualEvidenceResult CandidateMismatch() => new(
        null,
        "CANDIDATE_MISMATCH",
        "Candidate identity does not match.");
}
