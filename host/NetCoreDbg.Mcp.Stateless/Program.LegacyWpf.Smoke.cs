using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {

        private sealed class SmokeUiAuthority
        {
            internal NativeSceneSessionBinding? Scene;
            internal NativeSceneSessionBinding.InitialStateRoot? Original;
            internal JsonObject? Window;
            internal bool Disconnected;
            internal bool PlanLaunch { get; init; }
        }

        private async Task<LegacySmokeUiReply> BindLegacySmokeUiAsync(long generation, string? id, string? owner,
            SmokeUiAuthority authority, LegacySmokeUiWork work, CancellationToken token)
        {
            LegacyWpfScope scope;
            NativeSceneSessionBinding scene;
            NetCoreDbgSession session;
            SessionSlot slot;
            await _legacyGate.WaitAsync(token).ConfigureAwait(false);
            try
            {
                if (id is null || !SmokeUiSessionMatches(generation, id, owner) || _legacyAttachSession is not null ||
                    !_nativeSceneBindings.TryGetValue(id, out scene!) || !_sessions.TryGetValue(id, out session!) ||
                    !_slots.TryGetValue(id, out slot!) || slot.IsClosing || authority.Scene is not null && !ReferenceEquals(authority.Scene, scene))
                    return LegacySmokeUiReply.Refused("The original owned local debug launch is unavailable for UI smoke.");
                lock (_lifetimeGate)
                {
                    if (_shutdownRequested) return LegacySmokeUiReply.Refused("The original debug launch is shutting down.");
                    if (GetLegacyWpfScope(id, owner, out scope) is { } blocked) return LegacySmokeUiReply.Refused(blocked.Message);
                    if (!scope.TryEnter()) return LegacySmokeUiReply.Refused("Another window operation is in progress.");
                }
                authority.Scene = scene;
                authority.Disconnected = false;
                _legacyCompositeEvaluations++;
            }
            finally { _legacyGate.Release(); }
            try
            {
                return await CallLegacyWpfAsync(work, authority, generation, scope, scene, session, slot, token).ConfigureAwait(false);
            }
            finally
            {
                scope.Exit();
                await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
                try
                {
                    _legacyCompositeEvaluations--;
                    if (SmokeUiSessionMatches(generation, id, owner) && owner is not null) _legacyOwnerActivity = Stopwatch.GetTimestamp();
                }
                finally { _legacyGate.Release(); }
            }
        }

        private bool SmokeUiSessionMatches(long generation, string id, string? owner, bool draining = false) =>
            Volatile.Read(ref _legacySessionGeneration) == generation && Volatile.Read(ref _legacySessionId) == id &&
            Volatile.Read(ref _legacyHasOwner) && Volatile.Read(ref _legacyOwner) == owner &&
            !Volatile.Read(ref _legacyStarting) && !Volatile.Read(ref _legacySessionStopActive) &&
            (draining || !Volatile.Read(ref _legacyDrainingSmoke)) && !Volatile.Read(ref _legacyAttachClosing);

        private async Task<JsonObject?> DisconnectLegacySmokeUiAsync(long generation, string? id, string? owner, SmokeUiAuthority authority, bool v1 = false)
        {
            if (authority.Disconnected || !v1 && authority.Scene is null) return null;
            await _legacyGate.WaitAsync(CancellationToken.None).ConfigureAwait(false);
            try
            {
                if (v1 && authority.Scene is null && (_legacyWpfScope is not { InitialStateWindow: not null } existing || existing.SessionId != id || existing.Owner != owner)) return null;
                // Only an already-owned disconnect may run while its own v2 drain holds the gate; new UI operations still refuse.
                if (id is null || !SmokeUiSessionMatches(generation, id, owner, draining: true) ||
                    !_nativeSceneBindings.TryGetValue(id, out var scene) || authority.Scene is not null && !ReferenceEquals(authority.Scene, scene))
                    return Failure("UI cleanup cannot confirm the original debug launch.");
                // UI providers are one-shot. Only an unsettled helper can remain; a disconnected run must not release another UI owner's debt.
                if (_legacyWpfScope is not { } scope || scope.SessionId != id || scope.Owner != owner || !scope.TryEnter())
                    return Failure("UI provider cleanup could not acquire the original window owner.");
                try
                {
                    lock (_lifetimeGate)
                        if (_scopedKeyLease is not null) return Failure("UI cleanup cannot release a caller's retained keyboard custody.");
                    if (!scene.TryClearRetainedUiHelper()) return Failure("Owned UI provider cleanup is unconfirmed.");
                    if (v1) authority.Disconnected = true;
                    return new JsonObject { ["status"] = "PASS", ["reason"] = "ui backend disconnected" };
                }
                finally { scope.Exit(); }
            }
            finally { _legacyGate.Release(); }

            static JsonObject Failure(string reason) => new() { ["status"] = "FAIL", ["reason"] = reason };
        }

        private static async Task<bool> AwaitSmokeWindowAsync(Func<bool> current, Func<bool> ready, CancellationToken token)
        {
            var start = Stopwatch.GetTimestamp();
            while (current() && Stopwatch.GetElapsedTime(start) < TimeSpan.FromSeconds(10))
            {
                token.ThrowIfCancellationRequested();
                if (ready()) return current();
                await Task.Delay(50, token).ConfigureAwait(false);
            }
            return false;
        }

        private async Task<LegacySmokeUiReply> CallLegacyWpfAsync(LegacySmokeUiWork work, SmokeUiAuthority authority,
            long generation, LegacyWpfScope scope, NativeSceneSessionBinding binding, NetCoreDbgSession session,
            SessionSlot slot, CancellationToken token)
        {
            using var retired = CancellationTokenSource.CreateLinkedTokenSource(token, scope.Retirement);
            bool OwnerCurrent() => SmokeUiSessionMatches(generation, scope.SessionId, scope.Owner) &&
                LegacyWpfOwnerCurrent(scope, binding, session, slot) && !retired.IsCancellationRequested;
            var entered = false;
            bool completedMutation = false;
            try
            {
                await scope.WindowSample.WaitAsync(retired.Token).ConfigureAwait(false);
                entered = true;
                if (!OwnerCurrent()) return LegacySmokeUiReply.Refused("The original UI owner is no longer current.");
                if (authority.PlanLaunch && scope.InitialStateWindow is null &&
                    !await AwaitSmokeWindowAsync(OwnerCurrent, binding.HasBoundWindow, retired.Token).ConfigureAwait(false))
                    return LegacySmokeUiReply.Refused("The launch did not publish an owned window before retirement or timeout.");
                await BindInitialWindowOnceAsync(scope, binding, OwnerCurrent, retired.Token).ConfigureAwait(false);
                if (!OwnerCurrent() || scope.InitialStateWindow is not { } original)
                    return LegacySmokeUiReply.Refused("The original window is unavailable.");
                var window = scope.WindowExplicitlySelected ? scope.Window : original.Window;
                if (window is null || authority.Original is not null && (!ReferenceEquals(authority.Original, original) ||
                    !JsonNode.DeepEquals(authority.Window, window)))
                    return LegacySmokeUiReply.Refused("The original smoke window identity changed.");
                authority.Original = original;
                authority.Window ??= window.DeepClone().AsObject();
                return await work(DispatchAsync, retired.Token).ConfigureAwait(false);

                bool RootCurrent() => OwnerCurrent() && ReferenceEquals(scope.InitialStateWindow, original) &&
                    JsonNode.DeepEquals(authority.Window, scope.WindowExplicitlySelected ? scope.Window : original.Window);

                async Task<LegacySmokeUiReply> DispatchAsync(LegacySmokeUiCommand command, JsonObject arguments, CancellationToken ct, LegacySmokeDragPlan? drag)
                {
                    ct.ThrowIfCancellationRequested();
                    if (!RootCurrent()) return LegacySmokeUiReply.Refused("The original smoke window identity changed before dispatch.");
                    bool pointer = command is LegacySmokeUiCommand.Click or LegacySmokeUiCommand.RightClick or LegacySmokeUiCommand.DoubleClick or LegacySmokeUiCommand.Hover or LegacySmokeUiCommand.Drag ||
                        command is LegacySmokeUiCommand.Grid or LegacySmokeUiCommand.LegacyGrid && NativeUiGridContract.IsGesture((string?)arguments["action"]);
                    bool foreground = pointer || command is LegacySmokeUiCommand.Focus or LegacySmokeUiCommand.Keys or
                        LegacySmokeUiCommand.LegacySetFocus or LegacySmokeUiCommand.FocusedKeys or LegacySmokeUiCommand.ListInvoke or
                        LegacySmokeUiCommand.InvokeFallback;
                    if (foreground)
                    {
                        lock (_lifetimeGate)
                            if (_scopedKeyLease is not null || !HeldInputMatches(scope))
                                return LegacySmokeUiReply.Refused("Another input operation still holds keyboard custody.");
                        if (LegacySnapshot().State == "stopped") return LegacySmokeUiReply.Refused("The app is stopped at a breakpoint.");
                    }
                    bool Current() => RootCurrent() && (!foreground || HeldInputMatches(scope));
                    Task<bool> Handoff(Func<bool> targetCurrent, CancellationToken cancel)
                    {
                        lock (_lifetimeGate) return slot.HandoffStealthRestoreAsync(() => targetCurrent() && Current(), cancel);
                    }
                    LegacySmokeUiReply reply;
                    if (command == LegacySmokeUiCommand.InvokeFallback)
                    {
                        var keys = arguments["selector"]!.AsObject().ToDictionary(pair => pair.Key, pair => JsonSerializer.SerializeToElement(pair.Value));
                        foreach (var field in new[] { "modifiers", "keys" })
                            keys.Add(field, JsonSerializer.SerializeToElement(new JsonArray(arguments[field]!.AsArray()
                                .Select(value => (JsonNode?)JsonValue.Create(LegacyRuntimeSmokeV2.PyString(value))).ToArray())));
                        reply = NativeKeySequence.TryRead(keys, out var sequence, out var invalid)
                            ? await RunScopedKeysAsync(sequence, scope, binding, slot.LegacyStealthEffective, Current, ct).ConfigureAwait(false)
                            : LegacySmokeUiReply.Completed(invalid);
                    }
                    else reply = await DispatchSmokeUiAsync(command, arguments, scope, binding, original, window, slot.LegacyStealthEffective,
                        Current, Handoff, ct, drag).ConfigureAwait(false);
                    if (reply.Delivery == LegacySmokeUiDelivery.Completed && (foreground || command is LegacySmokeUiCommand.Invoke or LegacySmokeUiCommand.ListToggle ||
                        command is LegacySmokeUiCommand.Grid or LegacySmokeUiCommand.LegacyGrid && NativeUiGridContract.TryGetWriteKind(arguments, out _))) completedMutation = true;
                    return reply;
                }
            }
            catch (OperationCanceledException) when (completedMutation)
            {
                return LegacySmokeUiReply.Unknown("A UI effect occurred before the smoke operation could be verified. Do not automatically retry.");
            }
            catch (OperationCanceledException) when (!token.IsCancellationRequested && scope.Retirement.IsCancellationRequested)
            {
                return LegacySmokeUiReply.Refused("The original debug launch retired before UI dispatch.");
            }
            finally { if (entered) scope.WindowSample.Release(); }
        }

        private static async Task<LegacySmokeUiReply> DispatchSmokeUiAsync(LegacySmokeUiCommand command, JsonObject args,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, NativeSceneSessionBinding.InitialStateRoot original,
            JsonObject window, bool stealth, Func<bool> current, StealthRestoreHandoff handoff, CancellationToken token, LegacySmokeDragPlan? drag)
        {
            var primary = binding.ActionsUseConfiguredBridge;
            switch (command)
            {
                case LegacySmokeUiCommand.Invoke:
                case LegacySmokeUiCommand.Click when !primary:
                    if (!NativeUiActionContract.TryReadSelector(UiActionKind.Invoke, args, out var request) || !NativeUiActionContract.HasCriterion(request))
                        return LegacySmokeUiReply.Refused("An exact invocation selector is required.");
                    if (primary) return await InvokeLegacyBridgeSelectorAsync(args, request, scope, binding, window, current, token).ConfigureAwait(false);
                    if (!string.IsNullOrEmpty(request.XPath)) return LegacySmokeUiReply.Refused("XPath Invoke requires the configured provider.");
                    var invoked = await binding.ActAsync(UiActionKind.Invoke, request, current, token, window).ConfigureAwait(false);
                    return SmokeActionReply(invoked, current, data => (bool?)data["invoked"] == true && (string?)data["method"] == "InvokePattern") with
                    { CanFallback = current() && NativeUiActionContract.ReadStatus(invoked) == "refused" &&
                        NativeUiActionContract.ReadCode(invoked) == NativeUiActionContract.RefusedPatternUnsupported };
                case LegacySmokeUiCommand.Click:
                    if (!NativeSelectorClickWire.ValidSelector(args)) return LegacySmokeUiReply.Refused("An exact click selector is required.");
                    var clicked = await binding.ClickSelectorAsync(args, window, original, stealth, current,
                        stealth ? handoff : null, token).ConfigureAwait(false);
                    return SmokeControlReply(clicked, current, data => (bool?)data["clicked"] == true);
                case LegacySmokeUiCommand.Drag:
                    if (stealth) return LegacySmokeUiReply.Refused(NativePhysicalClick.StealthRefusal(NativePhysicalClick.DragTool));
                    return await ExecuteLegacySmokeDragAsync(scope, binding, window, original, current, handoff, drag!, token).ConfigureAwait(false);
                case LegacySmokeUiCommand.RightClick:
                case LegacySmokeUiCommand.DoubleClick:
                case LegacySmokeUiCommand.Hover:
                    if (stealth) return LegacySmokeUiReply.Refused("The pointer operation requires a non-stealth foreground window.");
                    var tool = command == LegacySmokeUiCommand.Hover ? NativePhysicalClick.HoverTool : command == LegacySmokeUiCommand.RightClick
                        ? NativePhysicalClick.RightTool : NativePhysicalClick.DoubleTool;
                    if (command == LegacySmokeUiCommand.Hover)
                    {
                        if (NativePhysicalClick.ReadHover(args) is not { } hover) return LegacySmokeUiReply.Refused("Invalid hover request.");
                        if (!primary) return LegacySmokeUiReply.Refused("The owned hover requires a configured provider.", NativePhysicalClick.HoverUnsupported(hover));
                        if (NativePhysicalClick.HoverDeadline(hover, "move_pointer", 0) is { } deadline) return LegacySmokeUiReply.Refused((string)deadline["reason"]!, deadline);
                    }
                    var pointerArgs = command == LegacySmokeUiCommand.Hover ? args : new JsonObject { ["selector"] = args.DeepClone(), ["cache"] = null };
                    var gesture = await binding.ChangeControlAsync(tool, pointerArgs, window, original, current, handoff: null, token).ConfigureAwait(false);
                    return SmokeControlReply(gesture, current, data => command switch
                    {
                        LegacySmokeUiCommand.Hover => (string?)data["status"] == "PASS",
                        LegacySmokeUiCommand.RightClick => (bool?)data["right_clicked"] == true,
                        _ => (bool?)data["double_clicked"] == true,
                    });
                case LegacySmokeUiCommand.Focus:
                case LegacySmokeUiCommand.LegacySetFocus:
                    var focus = await binding.ChangeControlAsync("ui_set_focus", args, window, original, current, handoff, token, smokeControl: true).ConfigureAwait(false);
                    return SmokeControlReply(focus, current, data => (bool?)data["focused"] == true && (bool?)data["focus_within"] != false &&
                        (command == LegacySmokeUiCommand.LegacySetFocus || NativeUiActionContract.ReadPreparedRuntimeId(focus["elementRuntimeId"]).Length > 0));
                case LegacySmokeUiCommand.FocusAssert:
                    var focusArgs = args.DeepClone().AsObject();
                    focusArgs["action"] = NativeUiFocusObservation.AcceptedAction;
                    return await Observe(NativeUiFocusObservation.ToolFocus, focusArgs).ConfigureAwait(false);
                case LegacySmokeUiCommand.Keys:
                case LegacySmokeUiCommand.FocusedKeys:
                    var keys = (string)args["keys"]!;
                    if (command == LegacySmokeUiCommand.Keys && NativeUiActionContract.ReadPreparedRuntimeId(args["recipient"]).Length == 0)
                        return LegacySmokeUiReply.Refused("The focus action did not establish a keyboard recipient.");
                    var keyInput = new JsonObject { ["selector"] = new JsonObject(), ["keys"] = keys, ["delay_ms"] = 0, ["flash"] = false };
                    TimeSpan scheduled;
                    try
                    {
                        if (!NativeTextKeys.Parse(NativeTextKeys.Focused, primary, keyInput).TryGetScheduledWait(TimeSpan.FromSeconds(15), out scheduled))
                            return LegacySmokeUiReply.Refused(NativeTextKeys.TimerRefusal);
                    }
                    catch (ArgumentException error) { return LegacySmokeUiReply.Refused(error.Message); }
                    var sent = await binding.SendTextKeysAsync(NativeTextKeys.Focused, keyInput, window, original, current, handoff, token,
                        scheduled, keys.Length == 0 ? null : args["recipient"]).ConfigureAwait(false);
                    var delivered = SmokeControlReply(sent, current, data => (string?)data["sent"] == keys);
                    if (command != LegacySmokeUiCommand.FocusedKeys || delivered.Delivery != LegacySmokeUiDelivery.Completed) return delivered;
                    return LegacySmokeUiReply.Completed(new JsonObject { ["keys"] = keys, ["result"] = delivered.Data });
                case LegacySmokeUiCommand.ListInvoke:
                case LegacySmokeUiCommand.ListToggle:
                    if (!primary) return LegacySmokeUiReply.Completed(new JsonObject
                    {
                        ["status"] = "UNSUPPORTED", ["unsupported"] = true, ["backend"] = "pywinauto",
                        ["reason"] = "FlaUI bridge required for scoped list item evidence. The pywinauto backend cannot prove item-scoped child operations.",
                    });
                    var listKind = command == LegacySmokeUiCommand.ListInvoke ? UiActionKind.ListInvoke : UiActionKind.ListToggle;
                    if (listKind == UiActionKind.ListInvoke)
                    {
                        args = args.DeepClone().AsObject();
                        args["stealth"] = stealth;
                    }
                    if (!NativeUiActionContract.TryReadSelector(listKind, args, out var list))
                        return LegacySmokeUiReply.Refused("Invalid scoped list request.");
                    var applied = await binding.ActAsync(listKind, list, current, token, window).ConfigureAwait(false);
                    var listReply = SmokeActionReply(applied, current, data => (string?)data["status"] is "PASS" or "FAIL");
                    if (listReply.Data is not { } listData || !listData.Remove("listRecipient", out var recipient)) return listReply;
                    if (listReply.Delivery != LegacySmokeUiDelivery.Completed) return listReply;
                    LegacySmokeUiReply enter;
                    try
                    {
                        enter = await DispatchSmokeUiAsync(LegacySmokeUiCommand.Keys, new JsonObject { ["keys"] = "{ENTER}", ["recipient"] = recipient },
                            scope, binding, original, window, stealth, current, handoff, token, null).ConfigureAwait(false);
                    }
                    catch (OperationCanceledException)
                    {
                        return LegacySmokeUiReply.Unknown("List selection or focus changed before Enter could be confirmed. Do not automatically retry.", listData);
                    }
                    if (LegacySmokeUiAction.Status(enter) != "PASS")
                        return LegacySmokeUiReply.Unknown(enter.Reason ?? "List selection occurred but Enter was not confirmed. Do not automatically retry.", listData);
                    listData["invoked"] = true;
                    return listReply;
                case LegacySmokeUiCommand.Grid:
                case LegacySmokeUiCommand.LegacyGrid:
                    if (!primary && command == LegacySmokeUiCommand.LegacyGrid && (string?)args["action"] is not ("viewport" or "select_set"))
                        return LegacySmokeUiReply.Completed(new JsonObject
                        {
                            ["status"] = "UNSUPPORTED", ["unsupported"] = true, ["backend"] = "pywinauto",
                            ["reason"] = "FlaUI bridge required for DataGrid evidence. The pywinauto backend cannot provide UIA Grid/Selection proof.",
                        });
                    if (!primary || args["xpath"] is not null) return LegacySmokeUiReply.Refused("The exact owned Grid selector or provider is unavailable.");
                    if (NativeUiGridContract.TryGetWriteKind(args, out var kind))
                    {
                        if (stealth && NativeUiActionContract.IsGridGesture(kind)) return LegacySmokeUiReply.Refused("Grid row gestures require non-stealth foreground mouse input.");
                        var requestGrid = new UiActionRequest(kind, null, null, null, null, null, GridRequest: args);
                        return await SmokeGridActionAsync(args, TimeProvider.System, token, current,
                            cancel => binding.ActAsync(kind, requestGrid, current, cancel, window),
                            data => kind != UiActionKind.GridSelectSet
                            ? data["status"] is not null
                            : (string?)data["status"] is "FAIL" or "BLOCKED" ||
                                (string?)data["status"] == "PASS" && (bool?)data["confirmed_selection"] == true).ConfigureAwait(false);
                    }
                    if (!NativeUiGridContract.IsReadObservation(args)) return LegacySmokeUiReply.Refused("The Grid operation is not available through the owned provider.");
                    return await Observe(NativeUiGridContract.ToolGrid, args).ConfigureAwait(false);
                case LegacySmokeUiCommand.Property:
                case LegacySmokeUiCommand.LegacyProperty:
                    var property = (string)args["property"]!;
                    var propertySelector = args.DeepClone().AsObject();
                    propertySelector.Remove("property");
                    if (NativeUiPropertyContract.TextPropertyNames.Contains(property, StringComparer.OrdinalIgnoreCase))
                    {
                        var text = await Observe(NativeTextObservation.Extract, propertySelector).ConfigureAwait(false);
                        return text.Delivery == LegacySmokeUiDelivery.Completed && text.Data?.TryGetPropertyValue("text", out var value) == true
                            ? LegacySmokeUiReply.Completed(PropertyResult(value, text.Data!)) : text;
                    }
                    var found = await Observe("ui_find_element", propertySelector).ConfigureAwait(false);
                    if (found.Delivery != LegacySmokeUiDelivery.Completed || found.Data is not { } element) return found;
                    if ((bool?)element["found"] != true) return LegacySmokeUiReply.Refused("selector not found", element);
                    var key = property.ToLowerInvariant() switch
                    {
                        "automationid" or "automation_id" => "automationId", "controltype" or "control_type" => "controlType",
                        "classname" or "class_name" => "className", "name" => "name", _ => property,
                    };
                    return LegacySmokeUiReply.Completed(PropertyResult(element[key], element));

                    JsonObject PropertyResult(JsonNode? value, JsonObject result) => command == LegacySmokeUiCommand.LegacyProperty
                        ? new JsonObject { ["value"] = value?.DeepClone(), ["result"] = result }
                        : new JsonObject { ["value"] = value?.DeepClone() };
                case LegacySmokeUiCommand.Find:
                    var lookup = args.DeepClone().AsObject();
                    if (primary) lookup["_smokeFindEvidence"] = true;
                    var foundTarget = await Observe("ui_find_element", lookup).ConfigureAwait(false);
                    if (primary || foundTarget.Delivery != LegacySmokeUiDelivery.Completed || foundTarget.Data is not { } row)
                        return foundTarget;
                    return SmokeFallbackFind(row);
                case LegacySmokeUiCommand.TextState:
                case LegacySmokeUiCommand.TextRead:
                    return await Observe(command == LegacySmokeUiCommand.TextRead ? NativeTextObservation.Extract : NativeTextObservation.State, args).ConfigureAwait(false);
                default:
                    throw new InvalidOperationException("Unknown native smoke UI command.");
            }

            async Task<LegacySmokeUiReply> Observe(string tool, JsonObject arguments)
            {
                var observed = await binding.ObserveLegacyDiscoveryAsync(tool, arguments, window, original, current, token).ConfigureAwait(false);
                if (!current() || (string?)observed["kind"] != "legacy_discovery" || !JsonNode.DeepEquals(observed["window"], window))
                    return LegacySmokeUiReply.Refused((string?)observed["message"] ?? "The original window could not be observed.");
                if (observed["data"] is not JsonObject data)
                {
                    if (tool == "ui_find_element" && (string?)observed["errorType"] == "element_not_found")
                        return LegacySmokeUiReply.Completed(new JsonObject { ["found"] = false });
                    return LegacySmokeUiReply.Refused((string?)observed["error"] ?? "No owned observation was returned.");
                }
                if (tool is NativeTextObservation.Extract or NativeTextObservation.State)
                {
                    if (NativeTextObservation.IsFieldFailure(data))
                    {
                        var failure = (string)data["failure"]!;
                        return LegacySmokeUiReply.Refused(FieldFailureMessage(tool, arguments, data),
                            failure is "primary_missing" or "fallback_missing" ? new JsonObject { ["found"] = false } : null);
                    }
                    observed.Remove("data");
                    return SmokeFieldReply(tool, data, (bool?)arguments["_smokeReceiptPin"] == true);
                }
                JsonNode? recipient = null;
                if (data.Remove("gridRuntimeId", out var gridId) && NativeUiActionContract.ReadPreparedRuntimeId(gridId).Length > 0)
                {
                    recipient = new JsonObject { ["window"] = window.DeepClone(), ["grid"] = gridId };
                }
                observed.Remove("data");
                return LegacySmokeUiReply.Completed(data, recipient);
            }
        }

        private static LegacySmokeUiReply SmokeFallbackFind(JsonObject row)
        {
            if (LegacySmokeUiAction.Flag(row["found"]) == false) return LegacySmokeUiReply.Completed(row);
            if (row.ContainsKey("found") || row.ContainsKey("error") || row.ContainsKey("status") ||
                LegacySmokeUiAction.Text(row["automationId"]) is null || LegacySmokeUiAction.Text(row["controlType"]) is null ||
                row["rectangle"] is not JsonObject || LegacySmokeUiAction.Flag(row["isVisible"]) is null ||
                LegacySmokeUiAction.Flag(row["isEnabled"]) is null)
                return LegacySmokeUiReply.Refused("The fallback did not observe the requested element.");
            row["found"] = true;
            return LegacySmokeUiReply.Completed(row);
        }

        private static LegacySmokeUiReply SmokeFieldReply(string tool, JsonObject data, bool pinReceipt)
        {
            JsonNode? recipient = null;
            if (pinReceipt && (tool != NativeTextObservation.Extract || !data.Remove("receiptRuntimeId", out recipient) ||
                               NativeUiActionContract.ReadPreparedRuntimeId(recipient).Length == 0))
                return LegacySmokeUiReply.Refused("The original receipt reader could not be identified.");
            return NativeTextObservation.IsFieldReply(tool, data)
                ? LegacySmokeUiReply.Completed(data, recipient)
                : LegacySmokeUiReply.Refused("The owned field evidence is unavailable.");
        }

        private static LegacySmokeUiReply SmokeControlReply(JsonObject reply, Func<bool> current, Func<JsonObject, bool> confirm)
        {
            var status = (string?)reply["status"];
            var reason = (string?)reply["message"];
            var data = NativeUiInvokeSession.TakeData(reply);
            if ((string?)data?["pointerMutationState"] == "not_started" && (string?)data["status"] == "BLOCKED")
                return LegacySmokeUiReply.Refused((string?)data["reason"] ?? "No pointer movement was dispatched.", data);
            if (status == "complete" && current() && data is not null && confirm(data))
                return LegacySmokeUiReply.Completed(data, reply["elementRuntimeId"]);
            return status is "unknown" or "complete"
                ? LegacySmokeUiReply.Unknown(reason ?? "UI delivery could not be verified. Do not automatically retry.")
                : LegacySmokeUiReply.Refused(reason ?? "UI delivery was refused before dispatch.");
        }

        private static async Task<LegacySmokeUiReply> SmokeGridActionAsync(JsonObject args, TimeProvider clock,
            CancellationToken token, Func<bool> current, Func<CancellationToken, Task<JsonObject>> dispatch,
            Func<JsonObject, bool> confirm)
        {
            if ((string?)args["action"] is not ("select_row" or "select_range" or NativeUiGridContract.SelectSet) ||
                NativeUiGridContract.RowActionBudget(args) is not { } budget)
                return SmokeActionReply(await dispatch(token).ConfigureAwait(false), current, confirm);

            using var deadline = new CancellationTokenSource(budget, clock);
            using var linked = CancellationTokenSource.CreateLinkedTokenSource(token, deadline.Token);
            var reply = await dispatch(linked.Token).ConfigureAwait(false);
            if (NativeUiActionContract.ReadStatus(reply) == "refused" &&
                NativeUiActionContract.ReadCode(reply) == "UI_ACTION_CANCELLED")
                return LegacySmokeUiReply.Refused(NativeUiActionRefusals.Describe(
                    deadline.IsCancellationRequested && !token.IsCancellationRequested ? "UI_ACTION_TIMEOUT" : "UI_ACTION_CANCELLED"));
            return SmokeActionReply(reply, () => !linked.IsCancellationRequested && current(), confirm);
        }

        private static LegacySmokeUiReply SmokeActionReply(JsonObject reply, Func<bool> current, Func<JsonObject, bool> confirm)
        {
            var status = NativeUiActionContract.ReadStatus(reply);
            reply.Remove("result", out var payload);
            var data = payload as JsonObject;
            var reason = NativeUiActionContract.ReadMessage(reply) ?? (string?)data?["reason"];
            if (status == "succeeded" && current() && (bool?)reply["cleanupUnconfirmed"] != true && data is not null && confirm(data))
            {
                if ((bool?)data["viewport_effect_unconfirmed"] == true)
                    return LegacySmokeUiReply.Unknown(reason ?? "Grid viewport effect could not be verified. Do not automatically retry.", data);
                if ((bool?)data["selection_mutated"] == false && data["ensure_visible_result"] is null)
                    return LegacySmokeUiReply.Refused(reason ?? "Grid selection was not dispatched.", data);
                return LegacySmokeUiReply.Completed(data);
            }
            return status is "unknown" or "succeeded" or "failed"
                ? LegacySmokeUiReply.Unknown(reason ?? "Provider action could not be verified. Do not automatically retry.", data)
                : LegacySmokeUiReply.Refused(reason ?? RefusalText(reply), data);
        }
    }
}
