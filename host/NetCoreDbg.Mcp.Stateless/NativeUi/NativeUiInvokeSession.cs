using System.Globalization;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal sealed partial class NativeUiInvokeSession : IAsyncDisposable
{
    internal static JsonObject? TakeData(JsonObject reply) =>
        reply.Remove("data", out var payload) ? payload as JsonObject : null;

    private const uint SnapshotHelperMemoryLimit = 128 * 1024 * 1024;
    private static readonly TimeSpan OperationTimeout = TimeSpan.FromSeconds(10);
    private static readonly TimeSpan CleanupTimeout = TimeSpan.FromSeconds(2);
    private readonly object _gate = new();
    private readonly Func<Task, Task>? _drainCompletion;
    private CancellationTokenSource? _activeCancellation;
    private TaskCompletionSource<bool>? _activeCompletion;
    private NetCoreDbgSession.WindowsProcessTreeLaunch? _pendingCleanup;
    private Task _pendingDrains = Task.CompletedTask;
    private bool _retired;

    internal NativeUiInvokeSession() { }

    internal NativeUiInvokeSession(Func<Task, Task> drainCompletion)
    {
        ArgumentNullException.ThrowIfNull(drainCompletion);
        _drainCompletion = drainCompletion;
    }

    internal Task<JsonObject> InvokeAsync(
        string bridgePath, NativeSceneTargetIdentity target, long hwnd, string automationId,
        Func<bool> authorizeDispatch, CancellationToken cancellationToken, JsonObject? expectedTarget = null,
        bool observed = false)
    {
        if (observed && expectedTarget is null)
            return Task.FromResult(NativeUiInvokeResult.Refused("INVALID_TOOL_ARGUMENTS", observed));
        var request = TargetRequest(observed ? "prepare_observed" : "prepare", target, hwnd);
        request["automationId"] = automationId;
        if (expectedTarget is not null)
            request["expectedTarget"] = expectedTarget.DeepClone();
        if (observed && !NativeUiInvokeBridgeClient.IsRequestWithinBounds(request))
            return Task.FromResult(NativeUiInvokeResult.Refused("INVALID_TOOL_ARGUMENTS", observed));
        return RunAsync(bridgePath, target, hwnd, request, observation: false, authorizeDispatch, cancellationToken, observed);
    }

    internal Task<JsonObject> InvokeLegacySelectorAsync(string bridgePath, NativeSceneTargetIdentity target, long hwnd,
        string automationId, JsonObject selector, JsonObject expected, Func<bool> authorize, CancellationToken token)
    {
        var named = !string.IsNullOrWhiteSpace(NativeUiDiscoveryContract.Text(selector, "name"));
        var request = TargetRequest(named ? "prepare_legacy_named" : "prepare_legacy_exact", target, hwnd);
        request["automationId"] = automationId;
        if (named)
            request["namedSelector"] = selector.DeepClone();
        request["expectedTarget"] = expected.DeepClone();
        return NativeUiInvokeBridgeClient.IsRequestWithinBounds(request)
            ? RunAsync(bridgePath, target, hwnd, request, false, authorize, token, observedInvoke: true)
            : Task.FromResult(NativeUiInvokeResult.Refused("INVALID_TOOL_ARGUMENTS", true));
    }

    internal Task<JsonObject> ObserveAsync(
        string bridgePath, NativeSceneTargetIdentity target, long hwnd, int maxDepth, int maxChildren,
        Func<bool> authorizeDispatch, CancellationToken cancellationToken)
    {
        var request = TargetRequest("get_window_tree", target, hwnd);
        request["maxDepth"] = maxDepth;
        request["maxChildren"] = maxChildren;
        return RunAsync(bridgePath, target, hwnd, request, observation: true, authorizeDispatch, cancellationToken);
    }

    internal Task<JsonObject> ObserveLegacyAsync(string bridgePath, NativeSceneTargetIdentity target, long hwnd,
        string tool, JsonObject arguments, JsonObject? selectedWindow, Func<bool> authorizeDispatch, CancellationToken cancellationToken,
        NativeUiHelperLaunch? fallback, bool snapshot)
    {
        return ObserveReadOnlyAsync(bridgePath, target, hwnd, tool, arguments, selectedWindow, authorizeDispatch, cancellationToken, fallback, snapshot);
    }

    internal Task<JsonObject> ReadAttachedTextAsync(string bridgePath, NetCoreDbgSession.ProviderTextTargetLease target, long hwnd,
        string tool, JsonObject selector, JsonObject? window, Func<bool> current, CancellationToken token, NativeUiHelperLaunch? fallback) =>
        tool is NativeTextObservation.Extract or NativeTextObservation.State
            ? ObserveReadOnlyAsync(bridgePath, target, hwnd, tool, selector, window, current, token, fallback)
            : Task.FromResult(NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNREADABLE"));

    private Task<JsonObject> ObserveReadOnlyAsync(string bridgePath, INativeUiProcessIdentity target, long hwnd, string tool,
        JsonObject arguments, JsonObject? selectedWindow, Func<bool> authorizeDispatch, CancellationToken cancellationToken,
        NativeUiHelperLaunch? fallback, bool snapshot = false)
    {
        if (!NativeUiReadContract.SupportsObservation(tool) ||
            (selectedWindow is not null && !NativeUiDiscoveryContract.IsWindowIdentity(selectedWindow)))
            return Task.FromResult(NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNREADABLE"));
        var request = TargetRequest("legacy_discovery", target, hwnd);
        request["tool"] = tool;
        request["arguments"] = arguments.DeepClone();
        request["selectedWindow"] = selectedWindow?.DeepClone();
        if (!NativeUiInvokeBridgeClient.IsRequestWithinBounds(request))
            return Task.FromResult(NativeUiDiscoveryResult.Error("UI_DISCOVERY_LIMIT_EXCEEDED"));
        return RunAsync(bridgePath, target, hwnd, request, observation: true, authorizeDispatch, cancellationToken,
            fallback: fallback, snapshot: snapshot && !fallback.HasValue);
    }

    internal Task<JsonObject> ReadAttachedTextRootAsync(string bridge, NetCoreDbgSession.ProviderTextTargetLease lease, long hwnd,
        Func<bool> current, CancellationToken token, NativeUiHelperLaunch? fallback) => RunAsync(bridge, lease, hwnd,
            TargetRequest("bind_window_state_primary", lease, hwnd), observation: true, current, token, fallback: fallback);

    internal Task<JsonObject> ReadInitialStateWindowAsync(string bridge, NativeSceneTargetIdentity target, long anchor,
        bool packaged, Func<bool> current, CancellationToken token, NativeUiHelperLaunch? fallback = null) => RunAsync(bridge, target, anchor,
            TargetRequest("bind_window_state_primary", target, anchor), true, current, token, fallback: fallback, packagedObserver: packaged);

    internal Task<JsonObject> WindowStateAsync(string bridgePath, NativeSceneTargetIdentity target, long hwnd, string tool,
        string? title, JsonObject? selected, (int First, int Second)? transform, Func<bool> authorize,
        StealthRestoreHandoff handoff, CancellationToken token)
    {
        var request = TargetRequest("prepare_window_state", target, hwnd);
        request["tool"] = tool;
        request["windowTitle"] = title;
        if (transform is { } dimensions)
        {
            request["first"] = dimensions.First;
            request["second"] = dimensions.Second;
        }
        request["selectedWindow"] = selected?.DeepClone();
        if (!NativeUiInvokeBridgeClient.IsRequestWithinBounds(request))
            return Task.FromResult(new JsonObject { ["message"] = "The window request exceeds the private frame limit." });
        return RunAsync(bridgePath, target, hwnd, request, false, authorize, token, handoff: transform.HasValue ? handoff : null);
    }

    internal Task<JsonObject> ThemeAsync(string bridgePath, NativeSceneTargetIdentity target, long hwnd, string mode,
        JsonObject original, Func<bool> authorize, CancellationToken token)
    {
        var request = TargetRequest("prepare_window_state", target, hwnd);
        request["tool"] = "ui_send_system_event";
        request["windowTitle"] = null;
        request["selectedWindow"] = original.DeepClone();
        request["mode"] = mode;
        return RunAsync(bridgePath, target, hwnd, request, false, authorize, token);
    }

    internal Task<JsonObject> KeySequenceAsync(string bridgePath, NativeSceneTargetIdentity target, long hwnd, JsonObject sequence,
        JsonObject window, bool stealth, Func<bool> authorize, CancellationToken token)
    {
        var request = TargetRequest("prepare_scoped_keys", target, hwnd);
        request["tool"] = NativeKeySequence.Tool;
        request["selectedWindow"] = window.DeepClone();
        request["stealth"] = stealth;
        request["keySequence"] = sequence;
        return NativeUiInvokeBridgeClient.IsRequestWithinBounds(request)
            ? RunAsync(bridgePath, target, hwnd, request, false, authorize, token)
            : Task.FromResult(NativeKeySequence.Refused("The key sequence exceeds the private frame limit."));
    }

    internal Task<JsonObject> ForegroundAsync(NativeUiHelperLaunch launch, NativeSceneTargetIdentity target, long hwnd,
        Func<bool> current, StealthRestoreHandoff handoff, CancellationToken token, NativeSceneSessionBinding.ScopedKeyRecipient? scopedRecipient)
    {
        var request = TargetRequest(NativeForeground.Prepare, target, hwnd);
        request["tool"] = NativeForeground.Tool;
        if (scopedRecipient is not null)
        {
            request["selectedWindow"] = scopedRecipient.Window.DeepClone();
            request["selectedThreadId"] = (long)scopedRecipient.Thread;
        }
        return RunAsync(string.Empty, target, hwnd, request, false, current, token, fallback: launch, handoff: handoff);
    }

    internal Task<JsonObject> ClickSelectorAsync(string bridge, NativeSceneTargetIdentity target, long hwnd, JsonObject window,
        JsonObject selector, bool stealth, Func<bool> current, StealthRestoreHandoff? handoff, CancellationToken token)
    {
        var request = TargetRequest(NativeSelectorClickWire.Prepare, target, hwnd);
        request["tool"] = NativeSelectorClickWire.Tool;
        request["selectedWindow"] = window.DeepClone();
        request["selector"] = selector.DeepClone();
        request["stealth"] = stealth;
        return NativeUiInvokeBridgeClient.IsRequestWithinBounds(request)
            ? RunAsync(bridge, target, hwnd, request, false, current, token, handoff: handoff)
            : Task.FromResult(new JsonObject { ["message"] = "The click selector exceeds the private frame limit." });
    }

    internal Task<JsonObject> ChangeControlAsync(NativeUiHelperLaunch launch, NativeSceneTargetIdentity target, long hwnd, string tool, JsonObject selector,
        bool primary, JsonObject? window, Func<bool> current, StealthRestoreHandoff? handoff, CancellationToken token, TimeSpan scheduledWait = default,
        bool smokeControl = false, JsonNode? expectedRecipient = null, string? heldGridBridge = null)
    {
        var request = TargetRequest("prepare_window_state", target, hwnd);
        request["tool"] = tool;
        request["primary"] = primary;
        request["windowTitle"] = null;
        request["selectedWindow"] = window?.DeepClone();
        var scroll = tool == NativeProviderScroll.Tool;
        request[NativePhysicalClick.IsTool(tool) ? NativePhysicalClick.RequestKey(tool) : scroll ? "scrollSelector" : NativeTextKeys.IsTool(tool) ? "keySend" : "focusSelector"] = selector.DeepClone();
        if (!NativeUiInvokeBridgeClient.IsRequestWithinBounds(request)) return Task.FromResult(new JsonObject
        {
            ["message"] = scroll ? "The control request exceeds the private frame limit." : "The control focus request exceeds the private frame limit."
        });
        return RunAsync(string.Empty, target, hwnd, request, false, current, token, fallback: launch, handoff: handoff, scheduledWait: scheduledWait,
            smokeControl: smokeControl, expectedRecipient: expectedRecipient, heldGridBridge: heldGridBridge);
    }

    private async Task<JsonObject> RunAsync(
        string bridgePath, INativeUiProcessIdentity target, long hwnd, JsonObject request, bool observation,
        Func<bool> authorizeDispatch, CancellationToken cancellationToken, bool observedInvoke = false,
        NativeUiHelperLaunch? fallback = null, bool action = false, bool snapshot = false,
        bool packagedObserver = false, StealthRestoreHandoff? handoff = null, bool callerOwnsDeadline = false, TimeSpan scheduledWait = default,
        bool smokeControl = false, JsonNode? expectedRecipient = null, string? heldGridBridge = null)
    {
        var foreground = NativeUiDiscoveryContract.Text(request, "operation") == NativeForeground.Prepare;
        var keys = NativeUiDiscoveryContract.Text(request, "operation") == "prepare_scoped_keys";
        var windowState = foreground || keys || NativeUiDiscoveryContract.Text(request, "operation") is "prepare_window_state" or NativeSelectorClickWire.Prepare;
        var bindPrimary = NativeUiDiscoveryContract.Text(request, "operation") == "bind_window_state_primary";
        var tool = NativeUiDiscoveryContract.Text(request, "tool");
        var physical = NativePhysicalClick.IsTool(tool);
        var textKeys = NativeTextKeys.IsTool(tool);
        var operationTimeout = tool == NativePhysicalClick.DragTool && request["dragRequest"] is JsonObject dragRequest
            ? OperationTimeout + (dragRequest["arguments"] is JsonObject drag
                ? TimeSpan.FromMilliseconds(NativePhysicalClick.DragDuration(drag))
                : heldGridBridge is not null ? NativePhysicalClick.HeldGridTimeout(dragRequest) : NativePhysicalClick.ShapedDragWait(dragRequest))
            : tool == NativePhysicalClick.HoverTool && request["hoverSelector"] is JsonObject hoverInput && NativePhysicalClick.ReadHover(hoverInput) is { } hover
                ? OperationTimeout + TimeSpan.FromMilliseconds(hover.TimeoutMs) : OperationTimeout + scheduledWait;
        bool OwnedWindow(JsonObject window) => NativeUiDiscoveryContract.IsWindowIdentity(window) &&
            long.TryParse((string?)window["hwnd"], NumberStyles.None, CultureInfo.InvariantCulture, out var number) &&
            IsOwnedTopLevel(new IntPtr(number), target.ProcessId);
        bool ApproveWindow(JsonObject window) => authorizeDispatch() && (foreground
            ? NativeForeground.MatchesPin(request, window) && IsOwnedTopLevel(new IntPtr(hwnd), target.ProcessId)
            : OwnedWindow(window) && MatchesWindowStateRequest(request, window)) && authorizeDispatch();
        var selectorClick = (string?)request["operation"] == NativeSelectorClickWire.Prepare;
        var selectorStealth = selectorClick && (bool?)request["stealth"] == true;
        NativeForeground.PinnedForeground? selectorPrior = null;
        async Task<bool> ApprovePreparedWindowAsync(JsonObject window, CancellationToken token)
        {
            if (!(handoff is null ? ApproveWindow(window) : await handoff(() => ApproveWindow(window), token).ConfigureAwait(false)))
                return false;
            if (selectorStealth) selectorPrior = NativeForeground.PinnedForeground.TryCapture();
            return true;
        }
        JsonObject Refused(string suffix) => windowState ? new JsonObject
        {
            ["message"] = suffix switch
            {
                "BUSY" => "Another native UI operation is already active in this session.",
                "CLEANUP_UNCONFIRMED" => "Prior window helper cleanup is unconfirmed; no new operation was started.",
                "TARGET_CHANGED" => "The owned window changed before dispatch.",
                _ => "The window provider is unavailable before dispatch.",
            }
        } : observation
            ? NativeUiDiscoveryResult.Error("UI_DISCOVERY_" + suffix)
            : action
                ? SlotRefused(suffix)
                : NativeUiInvokeResult.Refused("UI_INVOKE_" + suffix, observedInvoke);
        CancellationTokenSource operation;
        TaskCompletionSource<bool> completion;
        lock (_gate)
        {
            if (_retired)
                return observation
                    ? NativeUiDiscoveryResult.Error("DEBUG_SESSION_NOT_FOUND")
                    : action
                        ? SlotRefused("DEBUG_SESSION_NOT_FOUND")
                        : NativeUiInvokeResult.Refused("DEBUG_SESSION_NOT_FOUND", observedInvoke);
            if (_activeCancellation is not null)
                return Refused("BUSY");
            if (!TryFinishRetainedCleanup())
                return Refused("CLEANUP_UNCONFIRMED");
            operation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            if (!callerOwnsDeadline) operation.CancelAfter(operationTimeout);
            completion = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
            _activeCancellation = operation;
            _activeCompletion = completion;
        }

        NetCoreDbgSession.WindowsProcessTreeLaunch? launch = null;
        Task drains = Task.CompletedTask;
        JsonObject result;
        try
        {
            operation.Token.ThrowIfCancellationRequested();
            if (!authorizeDispatch())
            {
                if (action) operation.Token.ThrowIfCancellationRequested();
                result = Refused("TARGET_CHANGED");
            }
            else
            {
                // Older configured bridges accept the same request and keep their original response ceiling.
                var prefix = snapshot ? DiscoveryResponseJson.SnapshotPipePrefix : observation ? "native-ui-observe-" : action ? "native-ui-action-" : "native-ui-invoke-";
                var pipeName = prefix + CreateToken();
                var nonce = CreateToken();
                var isAssembly = bridgePath.EndsWith(".dll", StringComparison.OrdinalIgnoreCase);
                var executable = isAssembly
                    ? Environment.GetEnvironmentVariable("DOTNET_HOST_PATH") is { Length: > 0 } dotnetHost ? dotnetHost : "dotnet.exe"
                    : bridgePath;
                var processId = target.ProcessId.ToString(CultureInfo.InvariantCulture);
                var mode = observation ? "--native-ui-observe-pipe" : action ? "--native-ui-action-pipe" : "--native-ui-invoke-pipe";
                string[] arguments = isAssembly
                    ? [bridgePath, mode, pipeName, nonce, processId]
                    : [mode, pipeName, nonce, processId];
                if (fallback is { } readOnly)
                {
                    executable = readOnly.Executable;
                    arguments = [.. readOnly.Prefix, pipeName, nonce, processId, target.ProcessIdentity, hwnd.ToString(CultureInfo.InvariantCulture)];
                }
                // All observers and the two-phase invoke share the same owned helper slot.
                launch = snapshot
                    ? NetCoreDbgSession.WindowsProcessTreeOwnership.Start(executable, arguments, SnapshotHelperMemoryLimit)
                    : NetCoreDbgSession.WindowsProcessTreeOwnership.Start(executable, arguments);
                drains = Task.WhenAll(DrainHelperOutputAsync(launch.Output), DrainHelperOutputAsync(launch.Error));
                if (_drainCompletion is { } drainCompletion)
                    drains = CompleteDrainsAsync(drains, drainCompletion);
                launch.Input.Dispose();
                await using var gridReader = heldGridBridge is null ? null : new NativeUiInvokeSession();
                Func<CancellationToken, Task<JsonObject?>>? observeGrid = null;
                if (gridReader is not null && request["selectedWindow"] is JsonObject gridWindow &&
                    request["dragRequest"] is JsonObject gridDrag && NativePhysicalClick.HeldGridObservationRequest(gridDrag) is { } gridQuery)
                    observeGrid = async readToken =>
                    {
                        bool CurrentGridWindow() => !readToken.IsCancellationRequested && ApproveWindow(gridWindow);
                        if (!CurrentGridWindow()) return null;
                        var read = await gridReader.ObserveReadOnlyAsync(heldGridBridge!, target, hwnd, NativeUiReadContract.SmokeDrag,
                            gridQuery, gridWindow, CurrentGridWindow, readToken, fallback: null).ConfigureAwait(false);
                        return CurrentGridWindow() && JsonNode.DeepEquals(gridWindow, read["window"]) ? TakeData(read) : null;
                    };
                await using var client = new NativeUiInvokeBridgeClient(pipeName, operationTimeout);
                result = action && NativeUiActionContract.IsGridGestureRequest(request)
                    ? await client.SendGridGestureAsync(nonce, request, authorizeDispatch, launch.Process, operation.Token).ConfigureAwait(false)
                    : bindPrimary ? await client.ObserveInitialStateWindowAsync(nonce, request, launch.Process, operation.Token).ConfigureAwait(false)
                    : observation ? snapshot ? await client.ObserveSnapshotAsync(nonce, request, launch.Process, operation.Token).ConfigureAwait(false)
                        : await client.ObserveAsync(nonce, request, operation.Token).ConfigureAwait(false)
                    : windowState ? await client.ChangeWindowStateAsync(nonce, request, ApprovePreparedWindowAsync, launch.Process, operation.Token,
                        smokeControl, expectedRecipient, observeGrid).ConfigureAwait(false)
                    : action ? await client.SendActionAsync(nonce, request, authorizeDispatch, operation.Token).ConfigureAwait(false)
                    : await client.SendAsync(nonce, request, authorizeDispatch, operation.Token).ConfigureAwait(false);
                if (observation)
                {
                    operation.Token.ThrowIfCancellationRequested();
                    if (!authorizeDispatch())
                        result = Refused("TARGET_CHANGED");
                    else if (bindPrimary && (result.Count != 2 || (string?)result["kind"] != "window_state_primary" ||
                        result["window"] is not JsonObject bound || !OwnedWindow(bound) ||
                        !packagedObserver && (string?)bound["hwnd"] != hwnd.ToString(CultureInfo.InvariantCulture)))
                        result = Refused("UNREADABLE");
                    else if (NativeUiDiscoveryContract.Text(result, "kind") == "ui_window_tree" &&
                        !NativeUiDiscoveryContract.IsObservation(result, target, hwnd,
                            request["maxDepth"]!.GetValue<int>(), request["maxChildren"]!.GetValue<int>()))
                        result = Refused("UNREADABLE");
                    else if (NativeUiDiscoveryContract.Text(result, "kind") == "legacy_discovery" &&
                        ((fallback.HasValue && (result.ContainsKey("target") || result.ContainsKey("namedObservation"))) || (!fallback.HasValue && result.ContainsKey("observedElement")) ||
                         !NativeUiDiscoveryContract.IsLegacyObservation(result, request, target.ProcessIdentity, hwnd,
                             fallback is null ? AttestedOwnedWindow(request, result, target, hwnd) : null)))
                    {
                        FlaUIBridge.Commands.NativeWindowReadDiagnostic.TraceRefusal(
                            FlaUIBridge.Commands.NativeWindowReadDiagnostic.Code(FlaUIBridge.Commands.WindowReadStage.HostEnvelope));
                        result = Refused("UNREADABLE");
                    }
                }
            }
        }
        catch (OperationCanceledException)
        {
            result = observation || action
                ? Refused(cancellationToken.IsCancellationRequested || IsRetired() ? "CANCELLED" : "TIMEOUT")
                : NativeUiInvokeResult.Refused("UI_INVOKE_UNAVAILABLE", observedInvoke);
        }
        catch (Exception)
        {
            // The invoke transport contains all possibly-dispatched failures; this catch sent no commit.
            result = Refused("UNAVAILABLE");
        }

        bool? dragExitedNaturally = null;
        if ((physical || keys || textKeys || tool == NativeSelectorClickWire.Tool ||
            action && NativeUiActionContract.IsGridGestureRequest(request)) && launch is not null)
        {
            // A canceled pipe ends admission, but a live helper may still owe an up or foreground restoration.
            using var grace = new CancellationTokenSource(TimeSpan.FromMilliseconds(500));
            try
            {
                await launch.Process.WaitForExitAsync(grace.Token).ConfigureAwait(false);
                if (tool == NativePhysicalClick.DragTool) dragExitedNaturally = launch.Process.ExitCode == 0;
            }
            catch (OperationCanceledException)
            {
                if (tool == NativePhysicalClick.DragTool) dragExitedNaturally = false;
            }
        }
        var cleaned = launch is null || await CleanupHelperAsync(launch, drains).ConfigureAwait(false);
        try
        {
            if (cleaned && selectorStealth && (string?)result["status"] == "complete" &&
                (string?)result["data"]?["method"] == "InvokePattern" &&
                (selectorPrior is null || request["selectedWindow"] is not JsonObject selected ||
                 !NativeUiFallbackDiscovery.TryReadWindowIdentity(selected, out var selectedHwnd, out _) ||
                 !selectorPrior.ConfirmSelectorClick(selectedHwnd, target.ProcessId,
                     NativeUiFallbackDiscovery.StartTicks(target.ProcessIdentity, target.ProcessId),
                     result[NativeSelectorClickWire.ForegroundTrace] as JsonObject,
                     () => !operation.IsCancellationRequested && ApproveWindow(selected))))
            {
                result["status"] = "unknown";
                result.Remove("data");
                result["message"] = "InvokePattern was dispatched, but the previous foreground could not be confirmed; do not automatically retry.";
            }
        }
        finally
        {
            selectorPrior?.Dispose();
            lock (_gate)
            {
                if (!cleaned)
                {
                    _pendingCleanup = launch;
                    _pendingDrains = drains;
                }
                _activeCancellation = null;
                _activeCompletion = null;
            }
            operation.Dispose();
            completion.TrySetResult(cleaned);
        }
        if (!cleaned && tool == NativePhysicalClick.HoverTool && (string?)result["status"] is "complete" or "unknown")
            return new JsonObject { ["status"] = "unknown", ["message"] = NativePhysicalClick.HoverUncertain + " Window helper cleanup was not confirmed." };
        if (!cleaned && physical && (string?)result["status"] is "complete" or "unknown")
            return new JsonObject { ["status"] = "unknown", ["message"] = ((string?)result["message"] ?? (tool == NativePhysicalClick.DragTool ? NativePhysicalClick.DragUnknown : NativePhysicalClick.Uncertain)) + " Window helper cleanup was not confirmed." };
        if (dragExitedNaturally == false && (string?)result["status"] is "complete" or "unknown")
            return new JsonObject { ["status"] = "unknown", ["message"] = NativePhysicalClick.DragUnknown + " The helper did not exit cleanly after dispatch." };
        if (!cleaned && keys)
        {
            if ((string?)result["status"] == "unknown")
                return NativeKeySequence.Unknown("The scoped key helper cleanup could not be confirmed.");
            if ((string?)result["status"] != "complete")
                return NativeKeySequence.Refused((string?)result["message"] + " The scoped key helper cleanup could not be confirmed.");
            result["cleanupUnconfirmed"] = true;
            return result;
        }
        if (!cleaned && textKeys) return new JsonObject { ["status"] = "unknown", ["message"] = NativeTextKeys.Uncertain + " Keyboard helper cleanup was not confirmed." };
        if (!cleaned && (selectorClick || smokeControl) && (string?)result["status"] is "complete" or "unknown")
        {
            result["status"] = "unknown";
            result.Remove("data");
            result["message"] = "The UI effect may have executed, but window helper cleanup was not confirmed; do not automatically retry.";
            return result;
        }
        if (!cleaned && windowState)
            return new JsonObject { ["message"] = $"{(result["data"] is JsonObject body ? "Confirmed provider reply: " + body.ToJsonString() + "." : (string?)result["message"] ?? "The window action outcome is unknown.")} Window helper cleanup was not confirmed; do not automatically retry." };
        if (!cleaned)
        {
            if (observation) return Refused("CLEANUP_UNCONFIRMED");
            if (!action) return NativeUiInvokeResult.CleanupUnconfirmed(result, observedInvoke);
            result["cleanupUnconfirmed"] = true;
        }
        return result;
    }

    internal void Retire()
    {
        CancellationTokenSource? cancellation;
        lock (_gate)
        {
            _retired = true;
            cancellation = _activeCancellation;
        }
        try { cancellation?.Cancel(); }
        catch (ObjectDisposedException) { }
    }

    public async ValueTask DisposeAsync()
    {
        Retire();
        Task? completion;
        lock (_gate)
            completion = _activeCompletion?.Task;
        if (completion is not null)
        {
            try { await completion.WaitAsync(CleanupTimeout).ConfigureAwait(false); }
            catch (TimeoutException) { throw new InvalidOperationException("Owned UI helper cleanup is unconfirmed."); }
        }
        lock (_gate)
            if (_activeCompletion is not null || !TryFinishRetainedCleanup())
                throw new InvalidOperationException("Owned UI helper cleanup is unconfirmed.");
    }

    internal bool TryClearRetainedHelper()
    {
        lock (_gate)
            return _pendingCleanup is null || (_pendingDrains.IsCompletedSuccessfully && TryFinishRetainedCleanup());
    }

    private bool IsRetired()
    {
        lock (_gate)
            return _retired;
    }

    // Called only under _gate. Never release the slot merely because a kill was requested.
    private bool TryFinishRetainedCleanup()
    {
        if (_pendingCleanup is not { } pending)
            return true;
        try
        {
            pending.Ownership.Dispose();
            if (!pending.Process.HasExited || !_pendingDrains.IsCompletedSuccessfully)
                return false;
            pending.Dispose();
            _pendingCleanup = null;
            _pendingDrains = Task.CompletedTask;
            return true;
        }
        catch (Exception) { return false; }
    }

    private static async Task<bool> CleanupHelperAsync(NetCoreDbgSession.WindowsProcessTreeLaunch launch, Task drains)
    {
        using var deadline = new CancellationTokenSource(CleanupTimeout);
        try
        {
            launch.Ownership.Dispose();
            await launch.Process.WaitForExitAsync(deadline.Token).ConfigureAwait(false);
            await drains.WaitAsync(deadline.Token).ConfigureAwait(false);
            launch.Dispose();
            return true;
        }
        catch (Exception)
        {
            // Keep the exact process handle and drains for later confirmed cleanup/admission.
            return false;
        }
    }

    /// <summary>
    /// The handle the host itself re-proves for an implicit focus read, or null.
    ///
    /// The helper resolves an implicit read against its released primary window, which is
    /// not always the window the process was launched with. The host therefore accepts a
    /// different handle only after proving it independently of the helper's claim: the
    /// window exists, it belongs to the bound process, and it is its own top-level root.
    /// The handle comes from the answer and is never taken from a caller, and the tool is
    /// limited to the two read-only focus routes so no action can reach an implicit
    /// alternate root.
    /// </summary>
    private static long? AttestedOwnedWindow(JsonObject request, JsonObject result,
        INativeUiProcessIdentity target, long boundHwnd)
    {
        if (!NativeUiDiscoveryContract.TryReadAlternateRoot(request, result, boundHwnd, out var hwnd))
            return null;
        var handle = new IntPtr(hwnd);
        if (!IsWindow(handle) || GetWindowThreadProcessId(handle, out var owner) == 0 ||
            owner != (uint)target.ProcessId || GetAncestor(handle, GetAncestorRoot) != handle)
            return null;
        return hwnd;
    }

    internal static bool MatchesWindowStateRequest(JsonObject request, JsonObject prepared) =>
        string.IsNullOrEmpty((string?)request["windowTitle"])
            ? request["selectedWindow"] is JsonObject pin && NativeUiDiscoveryContract.IsWindowIdentity(pin) && JsonNode.DeepEquals(pin, prepared)
            : request["selectedWindow"] is null;

    private static bool IsOwnedTopLevel(IntPtr handle, int pid) => IsWindow(handle) && GetWindowThreadProcessId(handle, out var owner) != 0 &&
        owner == (uint)pid && GetAncestor(handle, GetAncestorRoot) == handle;

    private static async Task CompleteDrainsAsync(Task drains, Func<Task, Task> drainCompletion)
    {
        await drains.ConfigureAwait(false);
        await drainCompletion(drains).ConfigureAwait(false);
    }

    private static async Task DrainHelperOutputAsync(Stream stream)
    {
        try { await stream.CopyToAsync(Stream.Null, 4_096).ConfigureAwait(false); }
        catch (Exception) { }
    }

    /// <summary>
    /// A slot-level refusal of the action route. The slot speaks in its own suffixes; each
    /// keeps its own meaning rather than collapsing into "the target moved".
    /// </summary>
    private static JsonObject SlotRefused(string suffix) => new()
    {
        ["status"] = "refused",
        ["code"] = suffix switch
        {
            "DEBUG_SESSION_NOT_FOUND" => "DEBUG_SESSION_NOT_FOUND",
            "BUSY" => NativeUiActionContract.RefusedBusy,
            "TIMEOUT" => "UI_ACTION_TIMEOUT",
            "CANCELLED" => "UI_ACTION_CANCELLED",
            "CLEANUP_UNCONFIRMED" => NativeUiActionContract.RefusedCleanupUnconfirmed,
            "TARGET_CHANGED" => NativeUiActionContract.RefusedTargetChanged,
            _ => NativeUiActionContract.RefusedUnavailable,
        },
    };

    private static JsonObject TargetRequest(string operation, INativeUiProcessIdentity target, long hwnd) => new()
    {
        ["operation"] = operation,
        ["processId"] = target.ProcessId,
        ["processIdentity"] = target.ProcessIdentity,
        ["hwnd"] = hwnd,
    };

    private static string CreateToken() => Convert.ToHexString(RandomNumberGenerator.GetBytes(32));

    /// <summary>The top-level ancestor request used to prove a window owns its own root.</summary>
    private const uint GetAncestorRoot = 2;

    [DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr window);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr window, uint flags);
}
