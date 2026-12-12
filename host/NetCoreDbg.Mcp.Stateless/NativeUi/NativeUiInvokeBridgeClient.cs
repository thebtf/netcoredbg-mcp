using System.Buffers.Binary;
using System.Diagnostics;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

// Observation is one exchange; only SendAsync can issue the separately authorized invoke commit.
internal sealed partial class NativeUiInvokeBridgeClient : IAsyncDisposable
{
    private const int MaximumFrameBytes = 8_192;
    private readonly NamedPipeClientStream _pipe;
    private readonly TimeSpan _timeout;
    private int _started;

    internal NativeUiInvokeBridgeClient(string pipeName, TimeSpan timeout)
    {
        ArgumentException.ThrowIfNullOrWhiteSpace(pipeName);
        if (timeout <= TimeSpan.Zero || timeout == Timeout.InfiniteTimeSpan)
            throw new ArgumentOutOfRangeException(nameof(timeout));
        _timeout = timeout;
        _pipe = new NamedPipeClientStream(".", pipeName, PipeDirection.InOut, PipeOptions.Asynchronous);
    }

    internal async Task<JsonObject> SendAsync(
        string authorizationNonce,
        JsonObject request,
        Func<bool> authorizeDispatch,
        CancellationToken cancellationToken)
    {
        var observed = NativeUiDiscoveryContract.Text(request, "operation") is "prepare_observed" or "prepare_legacy_named" or "prepare_legacy_exact";
        if (Interlocked.Exchange(ref _started, 1) != 0)
            return NativeUiInvokeResult.Refused("UI_INVOKE_ALREADY_USED", observed);

        var dispatchStarted = false;
        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(_timeout);
        try
        {
            ArgumentException.ThrowIfNullOrWhiteSpace(authorizationNonce);
            var correlationId = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            await _pipe.ConnectAsync(deadline.Token).ConfigureAwait(false);
            await WriteRequestAsync(authorizationNonce, correlationId, request, deadline.Token).ConfigureAwait(false);
            var ready = await ReadResponseAsync(authorizationNonce, correlationId, deadline.Token).ConfigureAwait(false);
            if (TryReadRefusal(ready, observed, out var refusal))
                return refusal;
            if (ready.Count != 1 || ReadString(ready, "status") != "ready")
                throw new InvalidDataException("The invoke helper did not prepare the requested element.");

            // Preparation cannot invoke. Authorize the commit only after the potentially slow UIA reads.
            deadline.Token.ThrowIfCancellationRequested();
            if (!authorizeDispatch())
                return NativeUiInvokeResult.Refused("UI_INVOKE_TARGET_CHANGED", observed);
            deadline.Token.ThrowIfCancellationRequested();
            dispatchStarted = true;
            await WriteRequestAsync(
                authorizationNonce, correlationId, new JsonObject { ["operation"] = "invoke" }, deadline.Token).ConfigureAwait(false);
            var response = await ReadResponseAsync(authorizationNonce, correlationId, deadline.Token).ConfigureAwait(false);
            if (TryReadRefusal(response, observed, out refusal))
                return refusal;
            if (response.Count == 1 && ReadString(response, "status") == "succeeded")
                return NativeUiInvokeResult.Success(observed ? "" : ReadString(request, "automationId"), observed);
            return NativeUiInvokeResult.Unknown(observed);
        }
        catch (Exception)
        {
            // A partial commit write, cancellation, lost reply, or provider exception can hide a completed action.
            return dispatchStarted ? NativeUiInvokeResult.Unknown(observed) : NativeUiInvokeResult.Refused("UI_INVOKE_UNAVAILABLE", observed);
        }
        finally
        {
            ClosePipe();
        }
    }

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool GetNamedPipeServerProcessId(SafePipeHandle pipe, out uint pid);

    internal static bool IsExpectedPipeServer(SafePipeHandle pipe, int expectedPid) => OperatingSystem.IsWindows() &&
        GetNamedPipeServerProcessId(pipe, out var actual) && actual == (uint)expectedPid;

    private bool ConnectedTo(Process expected) => !expected.HasExited && IsExpectedPipeServer(_pipe.SafePipeHandle, expected.Id) && !expected.HasExited;

    internal async Task<JsonObject> ChangeWindowStateAsync(string nonce, JsonObject request,
        Func<JsonObject, CancellationToken, Task<bool>> authorizeWindow, Process helper, CancellationToken token,
        bool smokeControl = false, JsonNode? expectedRecipient = null, Func<CancellationToken, Task<JsonObject?>>? observeGrid = null)
    {
        var scroll = (string?)request["tool"] == NativeProviderScroll.Tool;
        var theme = (string?)request["tool"] == "ui_send_system_event";
        var tool = (string?)request["tool"];
        var textKeys = NativeTextKeys.IsTool(tool);
        var scopedKeys = tool == NativeKeySequence.Tool;
        var keys = scopedKeys || textKeys;
        var selectorClick = tool == NativeSelectorClickWire.Tool && (string?)request["operation"] == NativeSelectorClickWire.Prepare;
        var physical = NativePhysicalClick.IsTool(tool);
        var windowPreparationApproved = false;
        var commitStarted = false;
        var clickRestoreApproved = false;
        JsonNode? selectorForeground = null;
        const string RestoreMayHaveRun = "The original window may already have been restored or activated. ";
        JsonObject Failed(string message)
        {
            var reply = new JsonObject
            {
                ["message"] = clickRestoreApproved
                    ? RestoreMayHaveRun + (commitStarted ? "" : "No click was authorized. ") + message + " Do not automatically retry."
                    : windowPreparationApproved
                        ? "Window preparation was requested; the window may already have been restored or activated. " + message : message
            };
            if (smokeControl && windowPreparationApproved) reply["status"] = "unknown";
            else if (physical || scopedKeys) reply["status"] = "failed";
            return reply;
        }
        if (Interlocked.Exchange(ref _started, 1) != 0) return Failed("This window operation was already used.");
        try
        {
            var id = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            await _pipe.ConnectAsync(token).ConfigureAwait(false);
            if (!ConnectedTo(helper)) return Failed("The window state helper could not be authenticated before dispatch.");
            await WriteRequestAsync(nonce, id, request, token).ConfigureAwait(false);
            JsonObject? initialGrid = null, latestGrid = null;
            async Task<JsonObject> ReadWindowReplyAsync(int readLimit, bool preparing)
            {
                for (int reads = 0; ; reads++)
                {
                    var response = await ReadResponseAsync(nonce, id, token).ConfigureAwait(false);
                    if (response.Count != 1 || (string?)response["status"] != NativePhysicalClick.HeldGridObserve) return response;
                    if (observeGrid is null || reads >= readLimit || !ConnectedTo(helper))
                        throw new InvalidDataException("Unexpected held Grid observation request.");
                    var read = latestGrid = await observeGrid(token).WaitAsync(token).ConfigureAwait(false);
                    if (preparing) initialGrid = read;
                    await WriteRequestAsync(nonce, id, new JsonObject
                    {
                        ["operation"] = NativePhysicalClick.HeldGridObserve, ["data"] = read,
                    }, token).ConfigureAwait(false);
                }
            }
            var ready = await ReadWindowReplyAsync(1, preparing: true).ConfigureAwait(false);
            var focus = (string?)request["tool"] == "ui_set_focus";
            if (focus && (bool?)request["primary"] == true && (string?)ready["status"] == "focus_window_required")
            {
                // This permission can activate the pinned window before the control itself is ready.
                if (ready.Count != 2 || ready["window"] is not JsonObject minimized || !NativeUiDiscoveryContract.IsWindowIdentity(minimized) ||
                    !JsonNode.DeepEquals(request["selectedWindow"], minimized) ||
                    !await authorizeWindow(minimized, token).ConfigureAwait(false))
                    return Failed("The selected window changed before restoration.");
                token.ThrowIfCancellationRequested();
                commitStarted = true;
                windowPreparationApproved = true;
                await WriteRequestAsync(nonce, id, new JsonObject { ["operation"] = "prepare_focus_window", ["window"] = minimized.DeepClone() }, token).ConfigureAwait(false);
                ready = await ReadResponseAsync(nonce, id, token).ConfigureAwait(false);
            }
            if ((string?)ready["status"] == NativePhysicalClick.RestoreRequired)
            {
                if (tool != NativePhysicalClick.Tool || (string?)request["operation"] != "prepare_window_state" ||
                    (bool?)request["primary"] != true || ready.Count != 3 ||
                    ready["window"] is not JsonObject minimized || !NativeUiDiscoveryContract.IsWindowIdentity(minimized) ||
                    !JsonNode.DeepEquals(request["selectedWindow"], minimized) || !NativePhysicalClick.MatchesPrepared(request, ready) ||
                    !await authorizeWindow(minimized, token).ConfigureAwait(false))
                    return Failed("The selected window changed before restoration.");
                token.ThrowIfCancellationRequested();
                clickRestoreApproved = true;
                await WriteRequestAsync(nonce, id, NativePhysicalClick.RestorePermission(minimized, ready["physicalClick"]!), token).ConfigureAwait(false);
                ready = await ReadResponseAsync(nonce, id, token).ConfigureAwait(false);
            }
            if (tool == NativePhysicalClick.HoverTool && ready.Count == 2 && (string?)ready["status"] == "complete" &&
                ready["data"] is JsonObject deadline && NativePhysicalClick.IsHoverDeadlineReport(request, deadline))
                return ready;
            if (ready.Count == 2 && (string?)ready["status"] == "failed" && (string?)ready["message"] is { Length: > 0 } beforeError)
                return Failed(beforeError);
            var foreground = (string?)request["operation"] == NativeForeground.Prepare;
            var control = focus || scroll || keys;
            if (scopedKeys && ((string?)ready["status"] != "ready" || ready[ScopedKeyGrammar.CapabilityField] is not JsonValue capability ||
                !capability.TryGetValue<string>(out var version) || version != ScopedKeyGrammar.GuardedReleaseDebt))
                return Failed("The configured scoped key helper lacks guarded release support and was refused before dispatch.");
            if (ready.Count != (scopedKeys ? 4 : control || physical || selectorClick ? 3 : 2) ||
                selectorClick && !NativeSelectorClickWire.MatchesPrepared(request, ready["ownedClick"]) ||
                physical && !NativePhysicalClick.MatchesPrepared(request, ready) || control && (ready["elementRuntimeId"] is not JsonArray { Count: >= 1 and <= 64 } ids ||
                ids.Any(e => e is not JsonValue v || !v.TryGetValue<int>(out _))) || (string?)ready["status"] != "ready" || ready["window"] is not JsonObject window ||
                !(foreground ? NativeForeground.MatchesPin(request, window) : NativeUiDiscoveryContract.IsWindowIdentity(window)) ||
                clickRestoreApproved && !JsonNode.DeepEquals(request["selectedWindow"], window)) return Failed("The owned window changed before dispatch.");
            if (observeGrid is not null && (initialGrid is null || !JsonNode.DeepEquals(initialGrid["target"], ready["physicalDrag"]?["initialTarget"])))
                return Failed("The exact Grid observation changed before dispatch.");
            if (expectedRecipient is not null && !JsonNode.DeepEquals(expectedRecipient, ready["elementRuntimeId"]))
                return Failed("The focused keyboard recipient changed before dispatch.");
            if (!await authorizeWindow(window, token).ConfigureAwait(false)) return Failed("The owned window changed before dispatch.");
            token.ThrowIfCancellationRequested();
            commitStarted = true;
            var decision = new JsonObject { ["operation"] = foreground ? NativeForeground.Commit : "commit_window_state", ["window"] = window.DeepClone() };
            if (control) decision["elementRuntimeId"] = ready["elementRuntimeId"]!.DeepClone();
            if (scopedKeys) decision[ScopedKeyGrammar.CapabilityField] = ScopedKeyGrammar.GuardedReleaseDebt;
            if (selectorClick) decision["ownedClick"] = ready["ownedClick"]!.DeepClone();
            if (physical)
            {
                var key = NativePhysicalClick.PreparedKey(tool);
                decision[key] = ready[key]!.DeepClone();
            }
            await WriteRequestAsync(nonce, id, decision, token).ConfigureAwait(false);
            var reply = keys ? await ReadKeyCompletionAsync(nonce, id, tool == NativeKeySequence.Tool, token).ConfigureAwait(false)
                : await ReadWindowReplyAsync(2 * NativeUiGridContract.MaximumScrolls + 6, preparing: false).ConfigureAwait(false);
            if (selectorClick && (bool?)request["stealth"] == true && (string?)ready["ownedClick"]?["route"] == "invoke" &&
                reply.Remove(NativeSelectorClickWire.ForegroundTrace, out var trace) &&
                NativeSelectorClickWire.MatchesForegroundTrace(trace, request, window, (string?)reply["status"]))
                selectorForeground = trace;
            if (tool != NativeKeySequence.Tool && reply.Count == 2 && (string?)reply["status"] == "failed" &&
                (string?)reply["message"] is { Length: > 0 } afterError)
                return smokeControl ? new JsonObject { ["status"] = "unknown", ["message"] = afterError } : Failed(afterError);
            if (clickRestoreApproved && reply.Count == 2 && (string?)reply["status"] == "unknown" &&
                (string?)reply["message"] is NativePhysicalClick.PriorForegroundUnconfirmed or NativePhysicalClick.TargetForegroundUnconfirmed) return reply;
            if (textKeys && reply.Count == 2 && (string?)reply["status"] == "unknown" && (string?)reply["message"] is { Length: > 0 })
                return reply;
            var rejection = tool == NativePhysicalClick.DragTool ? NativePhysicalClick.DragRejection(reply["guard"]) : null;
            if ((physical || selectorClick) && reply.Count == (rejection is null ? 2 : 3) && (string?)reply["status"] == "unknown" &&
                reply["releaseAccepted"] is JsonValue release && release.TryGetValue<bool>(out var released))
            {
                if (tool != NativePhysicalClick.DragTool) return WithRestoreContext(PhysicalUncertain(released));
                var uncertain = new JsonObject
                {
                    ["status"] = "unknown",
                    ["message"] = NativePhysicalClick.DragUnknown + (released
                        ? " No accepted button or modifier down remains owed by the helper."
                        : " The helper could not safely finish all owed releases.") + rejection,
                };
                if (observeGrid is not null) uncertain["releaseAccepted"] = released;
                return uncertain;
            }
            if (reply.Count == (tool == NativeKeySequence.Tool ? 3 : 2) && (string?)reply["status"] == "complete" &&
                (tool != NativeKeySequence.Tool || reply["releaseDebt"] is JsonObject) && reply["data"] is JsonObject body &&
                (observeGrid is null || latestGrid?["target"] is JsonObject target && JsonNode.DeepEquals(target, body["execution"]?["target"])) &&
                (selectorClick ? NativeSelectorClickWire.MatchesReport(request, ready["ownedClick"], body)
                    : tool == NativePhysicalClick.HoverTool ? NativePhysicalClick.IsHoverReport(request, ready["physicalHover"], window, body)
                    : IsCommittedWindowReply(request, window, body)))
            {
                if (foreground && Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") == "1")
                    reply["foregroundExecution"] = new JsonObject
                    {
                        ["executor"] = "SetForegroundWindow",
                        ["helperPid"] = helper.Id,
                        ["target"] = window.DeepClone(),
                        ["dispatchCount"] = (bool)body["activation_attempted"]! ? 1 : 0,
                        ["apiResult"] = body["activation_api_result"]?.DeepClone(),
                        ["correlationId"] = id
                    };
                if (focus)
                {
                    reply["optionalBackend"] = (bool?)request["primary"] == false;
                    if (smokeControl) reply["elementRuntimeId"] = ready["elementRuntimeId"]!.DeepClone();
                    if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") == "1")
                        reply["focusExecution"] = new JsonObject
                        {
                            ["executor"] = "IUIAutomationElement.SetFocus",
                            ["windowPreparationApproved"] = windowPreparationApproved,
                            ["helperPid"] = helper.Id,
                            ["window"] = window.DeepClone(),
                            ["elementRuntimeId"] = ready["elementRuntimeId"]!.DeepClone(),
                            ["correlationId"] = id
                        };
                }
                if (selectorForeground is not null) reply[NativeSelectorClickWire.ForegroundTrace] = selectorForeground;
                return reply;
            }
        }
        catch (Exception) { /* A lost commit reply does not mean the window was unchanged. */ }
        finally { ClosePipe(); }
        if (textKeys && commitStarted) return new JsonObject { ["status"] = "unknown", ["message"] = NativeTextKeys.Uncertain };
        if (keys && commitStarted) return NativeKeySequence.Unknown();
        if (selectorClick && commitStarted)
        {
            var unknown = new JsonObject
            {
                ["status"] = "unknown", ["message"] = "The click outcome could not be confirmed; do not automatically retry."
            };
            if (selectorForeground is not null) unknown[NativeSelectorClickWire.ForegroundTrace] = selectorForeground;
            return unknown;
        }
        if (physical && commitStarted && tool == NativePhysicalClick.HoverTool)
            return new JsonObject { ["status"] = "unknown", ["message"] = NativePhysicalClick.HoverUncertain };
        if (physical && commitStarted) return tool == NativePhysicalClick.DragTool
            ? new JsonObject { ["status"] = "unknown", ["message"] = NativePhysicalClick.DragUnknown + " Release could not be confirmed from the helper reply." }
            : WithRestoreContext(PhysicalUncertain());
        if (smokeControl && commitStarted) return new JsonObject { ["status"] = "unknown", ["message"] = "Focus delivery could not be confirmed; do not automatically retry." };
        if (theme && commitStarted) return Failed("Theme change could not be confirmed; do not automatically retry.");
        return Failed(commitStarted ? (scroll ? NativeProviderScroll.Unconfirmed : "Window state change could not be confirmed; do not automatically retry.")
            : "The window state provider was unavailable before dispatch.");

        JsonObject WithRestoreContext(JsonObject reply)
        {
            if (clickRestoreApproved) reply["message"] = RestoreMayHaveRun + (string?)reply["message"];
            return reply;
        }
    }

    private async Task<JsonObject> ReadKeyCompletionAsync(string nonce, string id, bool scoped, CancellationToken token)
    {
        // Keep the same read across cancellation. A canceled frame read may have already consumed its header.
        using var cleanup = new CancellationTokenSource();
        var pending = ReadResponseAsync(nonce, id, cleanup.Token);
        try
        {
            return await pending.WaitAsync(token).ConfigureAwait(false);
        }
        catch (OperationCanceledException) when (token.IsCancellationRequested)
        {
            // A scoped cleanup can revalidate up to five owed edges before publishing its terminal frame.
            cleanup.CancelAfter(TimeSpan.FromMilliseconds(scoped ? 2000 : 400));
            try
            {
                await WriteRequestAsync(nonce, id, new JsonObject { ["operation"] = "cancel_scoped_keys" }, cleanup.Token).ConfigureAwait(false);
            }
            catch (IOException) { /* Read any terminal frame the helper published before it closed. */ }
            return await pending.ConfigureAwait(false);
        }
    }

    internal static JsonObject PhysicalUncertain(bool? releaseAccepted = null) => new()
    {
        ["status"] = "unknown",
        ["message"] = NativePhysicalClick.Uncertain + (releaseAccepted switch
        {
            true => " A partial batch left a button down; Windows accepted one release attempt.",
            false => " A partial batch left a button down; Windows did not accept the release attempt.",
            null => string.Empty,
        })
    };

    internal static bool IsCommittedWindowReply(JsonObject request, JsonObject prepared, JsonObject body)
    {
        var tool = (string?)request["tool"];
        if (tool == "ui_send_system_event")
        {
            var from = (string?)body["from"];
            var to = (string?)body["to"];
            var mode = (string?)request["mode"];
            return body.Count == 3 && (string?)body["event"] == "theme_change" &&
                from is ("light" or "dark") && to is ("light" or "dark") && (mode == "toggle" ? from != to : mode == to);
        }
        if (tool == NativeForeground.Tool) return NativeForeground.MatchesPin(request, prepared) && NativeForeground.IsReport(request, body);
        if (NativeTextKeys.IsTool(tool))
        {
            if (!JsonNode.DeepEquals(request["selectedWindow"], prepared) || request["keySend"] is not JsonObject input) return false;
            var plan = NativeTextKeys.Parse(tool!, (bool?)request["primary"] == true, input);
            var flash = body["flash_ms"];
            var flashMs = flash is JsonValue value && value.TryGetValue<long>(out var elapsed) ? elapsed : -1;
            return (flash is null || flashMs >= 0) && JsonNode.DeepEquals(plan.Reply(flashMs), body);
        }
        if (tool == NativeKeySequence.Tool) return JsonNode.DeepEquals(request["selectedWindow"], prepared) && NativeKeySequence.IsReport(request, body);
        if (NativePhysicalClick.IsTool(tool)) return JsonNode.DeepEquals(request["selectedWindow"], prepared) && NativePhysicalClick.IsReport(request, body);
        if (tool == NativeProviderScroll.Tool) return JsonNode.DeepEquals(request["selectedWindow"], prepared) && NativeProviderScroll.IsReport(request, body);
        if (tool == "ui_set_focus")
        {
            if (request["focusSelector"] is not JsonObject selector || (bool?)body["focused"] != true) return false;
            var hasElement = selector.Any(p => !string.IsNullOrEmpty((string?)p.Value));
            if ((string?)body["method"] != (hasElement ? "UIA.Focus" : "Window.Focus")) return false;
            if ((bool?)request["primary"] != true || !hasElement) return body.Count == 2;
            return body.Count == 4 && body.ContainsKey("automationId") && body.ContainsKey("name") &&
                (string?)body["automationId"] == (string?)selector["automation_id"] && (string?)body["name"] == (string?)selector["name"];
        }
        if (tool is not ("ui_move_window" or "ui_resize_window")) return IsWindowStateReply(tool ?? "", body);
        var move = tool == "ui_move_window";
        if (body[move ? "moved" : "resized"] is not JsonValue flag || !flag.TryGetValue<bool>(out var applied) ||
            body["window_title"] is not JsonValue title || !title.TryGetValue<string>(out _)) return false;
        if (!applied) return body.Count == 3 && (string?)body["reason"] == (move ? "window is not movable" : "window is not resizable");
        var x = move ? "x" : "width";
        var y = move ? "y" : "height";
        if (request["first"] is null || request["second"] is null || !JsonNode.DeepEquals(body[x], request["first"]) ||
            !JsonNode.DeepEquals(body[y], request["second"])) return false;
        if (move) return body.Count == 4;
        return body.Count == 7 && body["request"] is JsonObject dimensions && JsonNode.DeepEquals(dimensions[x], body[x]) &&
            JsonNode.DeepEquals(dimensions[y], body[y]) && body["geometry"] is JsonObject geometry && (string?)geometry["status"] == "available" &&
            geometry["hwnd"] is JsonValue id && id.TryGetValue<long>(out var hwnd) && hwnd.ToString(System.Globalization.CultureInfo.InvariantCulture) == (string?)prepared["hwnd"] &&
            (string?)body["target_comparability"]?["status"] is "MATCHED" or "MISMATCH";
    }

    internal static bool IsWindowStateReply(string tool, JsonObject body)
    {
        var key = tool switch { "ui_maximize_window" => "maximized", "ui_minimize_window" => "minimized", "ui_restore_window" => "restored", "ui_close_window" => "closed", _ => null };
        if (key is null || body[key] is not JsonValue flag || !flag.TryGetValue<bool>(out var changed) ||
            body["window_title"] is not JsonValue title || !title.TryGetValue<string>(out _)) return false;
        if (changed) return body.Count == 2;
        return key == "maximized" && body.Count == 3 && NativeUiDiscoveryContract.Text(body, "reason") is "window busy" or "window cannot be maximized";
    }

    private static JsonObject InvalidObservation(Exception? error)
    {
        FlaUIBridge.Commands.NativeWindowReadDiagnostic.TraceRefusal(
            FlaUIBridge.Commands.NativeWindowReadDiagnostic.Code(FlaUIBridge.Commands.WindowReadStage.PipeEnvelope, error));
        return NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNREADABLE");
    }

    internal Task<JsonObject> ObserveAsync(string authorizationNonce, JsonObject request, CancellationToken cancellationToken) =>
        ObserveCoreAsync(authorizationNonce, request, null, cancellationToken);

    internal Task<JsonObject> ObserveInitialStateWindowAsync(string nonce, JsonObject request, Process helper, CancellationToken token) =>
        ObserveCoreAsync(nonce, request, helper, token);

    internal Task<JsonObject> ObserveSnapshotAsync(string nonce, JsonObject request, Process helper, CancellationToken token) =>
        ObserveCoreAsync(nonce, request, helper, token, snapshot: true);

    private async Task<JsonObject> ObserveCoreAsync(string authorizationNonce, JsonObject request, Process? helper,
        CancellationToken cancellationToken, bool snapshot = false)
    {
        if (Interlocked.Exchange(ref _started, 1) != 0)
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNAVAILABLE");
        try
        {
            var correlationId = Convert.ToHexString(RandomNumberGenerator.GetBytes(16));
            var primary = (string?)request["operation"] == "bind_window_state_primary";
            if ((primary && snapshot) || (primary || snapshot) != (helper is not null))
                return InvalidObservation(null);
            await _pipe.ConnectAsync(cancellationToken).ConfigureAwait(false);
            if (helper is not null && !ConnectedTo(helper)) return InvalidObservation(null);
            await WriteRequestAsync(authorizationNonce, correlationId, request, cancellationToken).ConfigureAwait(false);
            var maximum = snapshot ? DiscoveryResponseJson.MaximumSnapshotFrameBytes
                : primary ? MaximumFrameBytes : NativeUiDiscoveryContract.MaximumHelperBytes;
            var response = await ReadResponseAsync(authorizationNonce, correlationId, cancellationToken, maximum)
                .ConfigureAwait(false);
            return ObservationResult(request, response, primary);
        }
        catch (OperationCanceledException) { throw; }
        catch (NativeUiDiscoveryLimitException)
        {
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_LIMIT_EXCEEDED");
        }
        catch (Exception error) when (error is InvalidDataException or JsonException)
        {
            return InvalidObservation(error);
        }
        catch (Exception)
        {
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNAVAILABLE");
        }
        finally { ClosePipe(); }
    }

    private static JsonObject ObservationResult(JsonObject request, JsonObject response, bool primary = false)
    {
        if (response.Count == 2 && NativeUiDiscoveryContract.Text(response, "status") == "refused")
        {
            var code = NativeUiDiscoveryContract.Text(response, "code");
            FlaUIBridge.Commands.NativeWindowReadDiagnostic.TraceRefusal(code);
            return NativeUiDiscoveryResult.Error(code is "UI_DISCOVERY_TARGET_UNAVAILABLE" or "UI_DISCOVERY_TARGET_CHANGED" or
                "UI_DISCOVERY_UNREADABLE" or "UI_DISCOVERY_LIMIT_EXCEEDED" ? code : "UI_DISCOVERY_UNREADABLE");
        }
        var expectedKind = primary ? "window_state_primary" : NativeUiDiscoveryContract.Text(request, "operation") == "legacy_discovery"
            ? "legacy_discovery" : "ui_window_tree";
        if (NativeUiDiscoveryContract.Text(response, "kind") == expectedKind) return response;
        return InvalidObservation(null);
    }

    public ValueTask DisposeAsync()
    {
        ClosePipe();
        return ValueTask.CompletedTask;
    }

    private void ClosePipe()
    {
        try
        {
            _pipe.Dispose();
        }
        catch (Exception)
        {
            // Cleanup cannot replace a known result with a claim that no invocation occurred.
        }
    }

    internal static bool IsRequestWithinBounds(JsonObject request) =>
        JsonSerializer.SerializeToUtf8Bytes(new
        {
            nonce = string.Empty,
            correlationId = string.Empty,
            request,
        }).Length <= MaximumFrameBytes - 64 - 32; // Fixed hexadecimal nonce and correlation lengths.

    private async Task WriteRequestAsync(string nonce, string correlationId, JsonObject request, CancellationToken cancellationToken)
    {
        var payload = JsonSerializer.SerializeToUtf8Bytes(new { nonce, correlationId, request });
        if (payload.Length > MaximumFrameBytes)
            throw new InvalidDataException("The invoke request exceeds its frame bound.");
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, payload.Length);
        await _pipe.WriteAsync(header, cancellationToken).ConfigureAwait(false);
        await _pipe.WriteAsync(payload, cancellationToken).ConfigureAwait(false);
        await _pipe.FlushAsync(cancellationToken).ConfigureAwait(false);
    }

    private async Task<JsonObject> ReadResponseAsync(string nonce, string correlationId, CancellationToken cancellationToken,
        int maximumBytes = MaximumFrameBytes)
    {
        var header = new byte[sizeof(int)];
        await _pipe.ReadExactlyAsync(header, cancellationToken).ConfigureAwait(false);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length > maximumBytes)
            throw new NativeUiDiscoveryLimitException();
        if (length < 1)
            throw new InvalidDataException("The helper response frame is invalid.");
        var payload = new byte[length];
        await _pipe.ReadExactlyAsync(payload, cancellationToken).ConfigureAwait(false);
        if (FlaUIBridge.Commands.DiscoveryResponseJson.Parse(payload) is not JsonObject envelope || envelope.Count != 3 ||
            !StringComparer.Ordinal.Equals(ReadString(envelope, "nonce"), nonce) ||
            !StringComparer.Ordinal.Equals(ReadString(envelope, "correlationId"), correlationId) ||
            envelope["response"] is not JsonObject response)
        {
            throw new InvalidDataException("The invoke response does not match the authorized request.");
        }
        return response;
    }

    private static bool TryReadRefusal(JsonObject response, bool observed, out JsonObject refusal)
    {
        refusal = null!;
        if (response.Count != 2 || ReadString(response, "status") != "refused")
            return false;
        var code = ReadString(response, "code");
        if (code is not ("INVALID_TOOL_ARGUMENTS" or "UI_INVOKE_TARGET_UNAVAILABLE" or "UI_INVOKE_TARGET_CHANGED" or
            "ELEMENT_NOT_FOUND" or "ELEMENT_AMBIGUOUS" or "UI_INVOKE_NAMED_AMBIGUOUS" or "UI_INVOKE_SELECTION_UNREADABLE" or "UI_INVOKE_PATTERN_UNSUPPORTED"))
        {
            throw new InvalidDataException("The invoke helper returned an unknown refusal.");
        }
        refusal = NativeUiInvokeResult.Refused(code, observed);
        return true;
    }

    private static string ReadString(JsonObject source, string name) =>
        source[name] is JsonValue value && value.TryGetValue<string>(out var text)
            ? text : throw new InvalidDataException("The invoke response contains an invalid string.");
}

internal static class NativeUiInvokeResult
{
    internal static JsonObject Success(string automationId, bool observed = false) => observed ? new()
    {
        ["kind"] = "ui_invoke_observed_success",
        ["selection"] = "runtime_id",
        ["invoked"] = true,
        ["method"] = "InvokePattern",
        ["atomicity"] = "unproven",
    } : new()
    {
        ["kind"] = "ui_invoke_success",
        ["automationId"] = automationId,
        ["invoked"] = true,
        ["method"] = "InvokePattern",
    };

    internal static JsonObject Refused(string code, bool observed = false) => new()
    {
        ["kind"] = "tool_error",
        ["tool"] = observed ? "ui_invoke_observed" : "ui_invoke",
        ["code"] = code,
        ["outcome"] = "not_invoked",
        ["message"] = code switch
        {
            "DEBUG_SESSION_NOT_FOUND" => "The debug session is unavailable or retired.",
            "UI_INVOKE_TARGET_UNAVAILABLE" => "The bound debuggee process or main window cannot be established.",
            "UI_INVOKE_TARGET_CHANGED" => observed
                ? "The session, process, main window, root, runtime-ID-selected element, or its exact AutomationId changed before dispatch."
                : "The session, process, window, or selected element changed before dispatch.",
            "ELEMENT_NOT_FOUND" => observed
                ? "No element matches the observed runtime ID in the bound window."
                : "No element matches the exact AutomationId in the bound window.",
            "UI_INVOKE_NAMED_AMBIGUOUS" => "The invocation selector or its search root is ambiguous. No invocation was sent.",
            "ELEMENT_AMBIGUOUS" => observed
                ? "More than one element matches the observed runtime ID in the bound window."
                : "More than one element matches the exact AutomationId in the bound window.",
            "UI_INVOKE_SELECTION_UNREADABLE" => observed
                ? "The complete bounded runtime-ID selection, process identity, or selected element's exact AutomationId could not be read."
                : "The complete bounded selector or element identity could not be read.",
            "UI_INVOKE_PATTERN_UNSUPPORTED" => "The selected element does not support InvokePattern; no input fallback is used.",
            "UI_INVOKE_BUSY" => "Another native UI operation is already active in this session.",
            "UI_INVOKE_ALREADY_USED" => "This one-shot invoke transport cannot be reused or retried.",
            "UI_INVOKE_CLEANUP_UNCONFIRMED" => "Owned helper cleanup was not confirmed; new UI helpers remain blocked until cleanup is resolved.",
            "INVALID_TOOL_ARGUMENTS" => "The invoke request is invalid.",
            _ => "The local invoke helper is unavailable before dispatch.",
        },
    };

    internal static JsonObject CleanupUnconfirmed(JsonObject previous, bool observed = false) => new()
    {
        ["kind"] = "tool_error",
        ["tool"] = observed ? "ui_invoke_observed" : "ui_invoke",
        ["code"] = "UI_INVOKE_CLEANUP_UNCONFIRMED",
        ["outcome"] = NativeUiDiscoveryContract.Text(previous, "kind") == (observed ? "ui_invoke_observed_success" : "ui_invoke_success")
            ? "invoked" : NativeUiDiscoveryContract.Text(previous, "outcome") ?? "unknown",
        ["message"] = "Owned helper cleanup was not confirmed. The reported action outcome is preserved; do not automatically retry. New UI helpers remain blocked until cleanup is resolved.",
    };

    internal static JsonObject Unknown(bool observed = false) => new()
    {
        ["kind"] = "tool_error",
        ["tool"] = observed ? "ui_invoke_observed" : "ui_invoke",
        ["code"] = "UI_INVOKE_OUTCOME_UNKNOWN",
        ["outcome"] = "unknown",
        ["message"] = observed
            ? "InvokePattern on the runtime-ID-selected element may have run. Its result was not confirmed; do not automatically retry. Inspect the application and debugger state."
            : "InvokePattern may have run. Its result was not confirmed; do not automatically retry. Inspect the application and debugger state.",
    };
}

internal sealed class NativeUiDiscoveryLimitException : IOException { }
