using System.Diagnostics;
using System.Globalization;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using Interop.UIAutomationClient;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

// Unlike discovery, this private process accepts exactly one identity-bound commit.
internal static class NativeControlFocus
{
    private const string XPathRefusal = "This focus backend cannot confirm the requested XPath; control focus was not dispatched.";
    internal const string Mode = "--native-ui-control-focus-pipe";
    internal static NativeUiHelperLaunch? ResolveLaunch(string mode = Mode)
    {
        if (NativeUiFallbackHelper.ResolveLaunch() is not { } launch || launch.Prefix[^1] != NativeUiFallbackDiscovery.PipeMode) return null;
        if (mode is not (Mode or NativeForeground.Mode)) return null;
        launch.Prefix[^1] = mode;
        return launch;
    }

    [DllImport("kernel32.dll")] private static extern bool PeekNamedPipe(SafePipeHandle pipe, IntPtr buffer, uint size,
        IntPtr bytesRead, IntPtr available, IntPtr left);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool IsIconic(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern uint GetDpiForWindow(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool ShowWindowAsync(IntPtr hwnd, int command);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);

    private static bool OwnedHandle(IntPtr hwnd, int pid) => hwnd != IntPtr.Zero && GetAncestor(hwnd, 2) == hwnd &&
        GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid;

    internal static bool Fits(JsonObject args) => args.All(p => p.Key is ("automation_id" or "name" or "control_type" or "root_id" or "xpath") &&
        (p.Value is null || p.Value is JsonValue v && v.TryGetValue<string>(out _)));

    internal static string? SelectorRefusal(JsonObject args, bool primary)
    {
        if (!Fits(args)) return "Invalid control focus selector.";
        bool Has(string key) => !string.IsNullOrEmpty((string?)args[key]);
        if (Has("xpath"))
        {
            if (!Has("name") && !Has("automation_id") && (!Has("control_type") || primary))
                return !primary && !Has("control_type") && !Has("root_id") ? NativeUiFallbackDiscovery.EmptyCriteriaReason : XPathRefusal;
            if (!FlaUIBridge.Commands.ScopedDiscoveryXPath.TryReadExactAttributePredicate((string)args["xpath"]!, out _, out _)) return XPathRefusal;
        }
        if (!Has("automation_id") && !Has("name"))
        {
            if (primary && (Has("control_type") || Has("root_id"))) return "This focus backend requires an AutomationId or name for a scoped element; no focus was changed.";
            if (!primary && !Has("control_type") && !Has("root_id")) return NativeUiFallbackDiscovery.EmptyCriteriaReason;
        }
        return null;
    }

    private static bool TryReadControlXPath(NativePhysicalClick.Intent? intent, NativePhysicalClick.Selector selector,
        out string? attribute, out string? value)
    {
        attribute = value = null;
        return intent is NativePhysicalClick.Hover || selector.XPath is not { } xpath ||
            ((intent is null || selector.AutomationId is not null || selector.Name is not null || selector.ControlType is not null) &&
                FlaUIBridge.Commands.ScopedDiscoveryXPath.TryReadExactAttributePredicate(xpath, out attribute, out value));
    }

    internal static int Run(string[] arguments)
    {
        var mode = arguments.FirstOrDefault();
        if (!OperatingSystem.IsWindows() || mode is not (Mode or NativeForeground.Mode) || !NativeUiFallbackDiscovery.TryParseLaunch(arguments, mode, out var launch)) return 2;
        try
        {
            using var pipe = new NamedPipeServerStream(launch.PipeName, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
                PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
            pipe.WaitForConnection();
            JsonObject? Read(string? expected, out string? id)
            {
                id = null;
                if (NativeUiFallbackHelper.ReadFrame(pipe) is not { } bytes || JsonNode.Parse(bytes) is not JsonObject e || e.Count != 3 ||
                    (string?)e["nonce"] != launch.Nonce || (string?)e["correlationId"] is not { Length: 32 } value || expected is not null && expected != value) return null;
                id = value;
                return e["request"] as JsonObject;
            }
            if (Read(null, out var id) is not { } req) return 1;
            void Send(JsonObject response) => NativeUiFallbackHelper.WriteFrame(pipe, new JsonObject { ["nonce"] = launch.Nonce, ["correlationId"] = id, ["response"] = response });
            if (mode == NativeForeground.Mode) return NativeForeground.Exchange(launch, req, Send, () => Read(id, out _));
            var tool = (string?)req["tool"];
            var scroll = tool == NativeProviderScroll.Tool;
            var physical = NativePhysicalClick.IsTool(tool);
            var textKeys = NativeTextKeys.IsTool(tool);
            if (req.Count != 9 || (string?)req["operation"] != "prepare_window_state" ||
                tool != "ui_set_focus" && !scroll && !physical && !textKeys || (int?)req["processId"] != launch.ProcessId || (string?)req["processIdentity"] != launch.ProcessIdentity ||
                (long?)req["hwnd"] != launch.RootHwnd || !req.ContainsKey("windowTitle") || req["windowTitle"] is not null ||
                !req.ContainsKey("selectedWindow") || req[physical ? NativePhysicalClick.RequestKey(tool) : scroll ? "scrollSelector" : textKeys ? "keySend" : "focusSelector"] is not JsonObject input || req["primary"] is not JsonValue raw || !raw.TryGetValue<bool>(out var primary)) return 1;
            int Fail(string reason) { Send(new JsonObject { ["status"] = "failed", ["message"] = reason }); return 0; }
            NativeTextKeys.Plan? keyPlan = null;
            var args = input;
            if (textKeys)
            {
                try { keyPlan = NativeTextKeys.Parse(tool!, primary, input); }
                catch (ArgumentException error) { return Fail(error.Message); }
                args = input["selector"]!.AsObject();
                if (args.Count != 0 && args["automation_id"] is null && args["name"] is null && args["control_type"] is null)
                    return Fail("Keyboard targeting requires an AutomationId, name or control type.");
            }
            var intent = physical ? NativePhysicalClick.ReadIntent(tool, args) : null;
            if (physical && intent is null) return 1;
            if (!physical && !scroll && !textKeys && SelectorRefusal(args, primary) is { } reason) return Fail(reason);
            using var retained = Process.GetProcessById(launch.ProcessId);
            _ = retained.SafeHandle;
            var anchor = new IntPtr(launch.RootHwnd);
            FlaUIBridge.Commands.ActivationWindowPair? activation = null;
            bool TryGetSessionWindow(out IntPtr current)
            {
                current = IntPtr.Zero;
                retained.Refresh();
                if (retained.HasExited || retained.StartTime.ToUniversalTime().Ticks != NativeUiFallbackDiscovery.StartTicks(launch.ProcessIdentity, launch.ProcessId) ||
                    !OwnedHandle(anchor, launch.ProcessId)) return false;
                current = FlaUIBridge.Commands.NativeApplicationWindow.Resolve(retained);
                return activation?.Matches(current) ?? (current == anchor);
            }
            bool SessionHolds() => TryGetSessionWindow(out _);
            var handle = launch.RootHwnd;
            int[]? required = null;
            if (req["selectedWindow"] is JsonObject pin)
            {
                if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(pin, out handle, out required) || !primary && !physical && !textKeys && handle != launch.RootHwnd) return 1;
            }
            else return Fail(scroll ? "No confirmed original window is available for the requested control operation." : "No confirmed original window is available for control focus.");
            var hwnd = new IntPtr(handle);
            if (!SessionHolds() || !OwnedHandle(hwnd, launch.ProcessId))
                return Fail(scroll ? "The owned window changed before the control operation." : "The owned window changed before focus.");
            var automation = new CUIAutomation8Class();
            var ownership = NativeUiFallbackReader.OwnershipCache(automation);
            var ancestors = automation.RawViewWalker;
            bool HoldsRoot(IUIAutomationElement e) => e.CurrentProcessId == launch.ProcessId && new IntPtr(e.CurrentNativeWindowHandle) == hwnd && OwnedHandle(hwnd, launch.ProcessId);
            var root = automation.ElementFromHandle(hwnd);
            var rootId = root.GetRuntimeId();
            if (!HoldsRoot(root) || rootId is not { Length: > 0 and <= 64 } || required is not null && !rootId.AsSpan().SequenceEqual(required)) return Fail("The selected window is no longer available.");
            var window = new JsonObject { ["hwnd"] = handle.ToString(CultureInfo.InvariantCulture), ["runtimeId"] = JsonSerializer.SerializeToNode(rootId) };
            if (scroll)
                return NativeProviderScroll.Exchange(args, automation, hwnd, launch.ProcessId, rootId, root,
                    window, SessionHolds, HoldsRoot, InPinnedRoot, Send, () => Read(id, out _));
            string? Arg(string key) => (string?)args[key] is { Length: > 0 } value ? value : null;
            var criteria = intent is NativePhysicalClick.ElementGesture gesture ? gesture.Criteria :
                new NativePhysicalClick.Selector(Arg("automation_id"), Arg("name"), Arg("control_type"), Arg("root_id"), Arg("xpath"));
            var (autoId, name, type, rootKey, _) = criteria;
            var scopeIsWindow = autoId is null && name is null && type is null && rootKey is null;
            var xpathRefusal = physical ? "This physical gesture requires an ordinary selector and an exact XPath attribute predicate." : XPathRefusal;
            if (intent is NativePhysicalClick.ElementGesture && scopeIsWindow) return Fail(NativeUiFallbackDiscovery.EmptyCriteriaReason);
            if (!TryReadControlXPath(intent, criteria, out var attribute, out var attributeValue)) return Fail(xpathRefusal);
            string? refused = null;
            var missing = false;
            Func<IUIAutomationElement, FallbackMatch>? observeRoot = tool == NativeTextKeys.Batch && autoId is not null
                ? ObserveBatchRoot : null;
            var searchMode = primary ? NativeUiFallbackReader.SearchMode.RealizedFocus : NativeUiFallbackReader.SearchMode.VisibleRichTitle;
            IUIAutomationElement? Find(IUIAutomationElement scope, string? a, string? n, string? t)
            {
                var found = NativeUiFallbackReader.Search(automation, scope, a, n, t, launch.ProcessId, hwnd,
                    mode: searchMode, observeRoot: observeRoot);
                if (found.Outcome == NativeUiFallbackReader.SearchOutcome.Unique) return found.Element;
                missing = found.Outcome == NativeUiFallbackReader.SearchOutcome.Missing;
                refused = found.Outcome switch
                {
                    NativeUiFallbackReader.SearchOutcome.Ambiguous => physical ? "The control selector is ambiguous." : "The control selector is ambiguous; no focus was changed.",
                    NativeUiFallbackReader.SearchOutcome.Unobservable => physical ? "The control selector could not be verified." : "The control selector could not be verified; no focus was changed.",
                    _ when primary => $"FlaUI bridge error: Internal error: Element not found: automationId={a}, name={n}",
                    _ => NativeUiFallbackDiscovery.NotFoundReason(NativeUiFallbackDiscovery.CriteriaText(a, n, t)),
                };
                return null;
            }
            IUIAutomationElement? Resolve(IUIAutomationElement top, out IUIAutomationElement? requiredScope, bool recheckFocus = false)
            {
                requiredScope = null;
                if (textKeys && (!SessionHolds() || !HoldsRoot(top) || !rootId.AsSpan().SequenceEqual(top.GetRuntimeId()))) return null;
                var nested = rootKey is not null && top.CurrentAutomationId != rootKey ? rootKey : null;
                if (tool == NativeTextKeys.Targeted || recheckFocus && (autoId is not null || name is not null || type is not null))
                {
                    var selection = NativeUiFallbackReader.FindScopedRecipient(automation, top, nested, autoId, name, type,
                        launch.ProcessId, hwnd, searchMode, InPinnedRoot, attribute, attributeValue);
                    if (selection is not { } pair) return null;
                    if (nested is not null) requiredScope = pair.Scope;
                    if (textKeys && ObservePinnedRoot(pair.Target, pair.Scope) != FallbackMatch.Confirmed) return null;
                    return pair.Target;
                }
                var scope = nested is null ? top : Find(top, nested, null, null);
                if (scope is null || autoId is null && name is null && type is null) return scope;
                if (nested is not null) requiredScope = scope;
                var ordinary = Find(scope, autoId, name, type);
                if (ordinary is null) return null;
                if (attribute is null) return ordinary;
                var walker = automation.ControlViewWalker;
                var matches = FlaUIBridge.Commands.ScopedExactAttributeTraversal.Select<IUIAutomationElement>(scope,
                    (e, child) => child ? walker.GetFirstChildElementBuildCache(e, ownership) : walker.GetNextSiblingElementBuildCache(e, ownership),
                    e => (ReferenceEquals(e, scope) ? e.CurrentProcessId : e.CachedProcessId) == launch.ProcessId,
                    e => { var local = e.CachedNativeWindowHandle; return local != IntPtr.Zero && GetAncestor(local, 2) != hwnd; },
                    e => attribute switch { "AutomationId" => e.CurrentAutomationId, "Name" => e.CurrentName, "ClassName" => e.CurrentClassName, _ => throw new InvalidOperationException() },
                    attributeValue!, false, InPinnedRoot);
                if (matches.Count == 1 && automation.CompareElements(ordinary, matches[0]) != 0) return ordinary;
                missing = false;
                refused = xpathRefusal;
                return null;
            }
            bool InPinnedRoot(IUIAutomationElement element) => ObservePinnedRoot(element) == FallbackMatch.Confirmed;
            FallbackMatch ObserveBatchRoot(IUIAutomationElement element)
            {
                try { return ObservePinnedRoot(element); }
                catch (COMException) { return FallbackMatch.Unconfirmed; }
            }
            FallbackMatch ObservePinnedRoot(IUIAutomationElement element, IUIAutomationElement? requiredScope = null)
            {
                var scopeSeen = requiredScope is null;
                var current = element.BuildUpdatedCache(ownership);
                for (int depth = 0; depth < 64 && current is not null; depth++, current = ancestors.GetParentElementBuildCache(current, ownership))
                {
                    var pid = current.CachedProcessId;
                    if (pid == 0) return FallbackMatch.Unconfirmed;
                    if (pid != launch.ProcessId) return FallbackMatch.Rejected;
                    if (!scopeSeen && depth > 0 && automation.CompareElements(current, requiredScope!) != 0) scopeSeen = true;
                    var native = current.CachedNativeWindowHandle;
                    if (native == IntPtr.Zero) continue;
                    var top = GetAncestor(native, 2);
                    if (top == IntPtr.Zero) return FallbackMatch.Unconfirmed;
                    if (top != hwnd) return FallbackMatch.Rejected;
                    if (native == hwnd && current.GetRuntimeId() is { } found && rootId.AsSpan().SequenceEqual(found))
                        return scopeSeen ? FallbackMatch.Confirmed : FallbackMatch.Rejected;
                }
                return FallbackMatch.Unconfirmed;
            }
            Func<bool>? PinRoot(IntPtr h)
            {
                var captured = automation.ElementFromHandle(h);
                var idAtCapture = captured.GetRuntimeId();
                if (!OwnedHandle(h, launch.ProcessId) || captured.CurrentProcessId != launch.ProcessId ||
                    new IntPtr(captured.CurrentNativeWindowHandle) != h || idAtCapture is not { Length: > 0 and <= 64 } ||
                    h == hwnd && !rootId.AsSpan().SequenceEqual(idAtCapture)) return null;
                return () =>
                {
                    var fresh = automation.ElementFromHandle(h);
                    return OwnedHandle(h, launch.ProcessId) && fresh.CurrentProcessId == launch.ProcessId &&
                        new IntPtr(fresh.CurrentNativeWindowHandle) == h && idAtCapture.AsSpan().SequenceEqual(fresh.GetRuntimeId()) &&
                        automation.CompareElements(captured, fresh) != 0;
                };
            }
            var pair = primary || physical || textKeys ? FlaUIBridge.Commands.ActivationWindowPair.Capture(anchor, hwnd, PinRoot) : null;
            if ((primary || physical || textKeys) && (pair is null || !SessionHolds() || !pair.Matches(anchor))) return Fail("Original focus windows could not be pinned.");
            bool PrepareActivation()
            {
                if (pair is null || !SessionHolds() || !pair.Matches(anchor)) return false;
                activation = pair;
                return true;
            }
            if (keyPlan is not null)
            {
                var hasSelector = args.Count != 0;
                IUIAutomationElement? Choose(IUIAutomationElement top) =>
                    hasSelector ? Resolve(top, out _) : automation.GetFocusedElement();
                return NativeTextKeys.Exchange(keyPlan, hasSelector, hwnd, launch.ProcessId, window,
                    () => automation.ElementFromHandle(hwnd), HoldsRoot, InPinnedRoot, Choose, automation.GetFocusedElement,
                    SessionHolds, PrepareActivation, Send, () => Read(id, out _));
            }
            bool SameWindow() => TryGetSessionWindow(out var current) && pair!.Matches(current);
            if (intent is NativePhysicalClick.Hover hover)
            {
                if (!primary) return Fail("The packaged hover provider is unavailable.");
                return NativePhysicalClick.ExchangeHover(hover, automation, root, hwnd, launch.ProcessId, window, InPinnedRoot,
                    () => SameWindow() && !IsIconic(hwnd), Send,
                    () => Read(id, out _), () => PeekNamedPipe(pipe.SafePipeHandle, IntPtr.Zero, 0, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero));
            }
            if (intent is not null)
            {
                if (intent is NativePhysicalClick.AnnotatedLeft { Mark: var permitMark } && (permitMark.Hwnd != handle || permitMark.ProcessId != launch.ProcessId))
                    return Fail("The annotation refers to a different process or window.");
                bool HoldsClick() => SameWindow() && !IsIconic(hwnd);
                NativePhysicalClick.PinnedElement? PinElement(string? endpointAutomationId, NativePhysicalClick.CachePin? cache)
                {
                    NativePhysicalClick.PinnedElement? Deny(string message) { Fail(message); return null; }
                    if (!HoldsClick()) return Deny(NativePhysicalClick.Refused);
                    IUIAutomationElement? ResolveTarget() => endpointAutomationId is null
                        ? Resolve(root, out _) : Find(root, endpointAutomationId, null, null);
                    var exactId = primary ? endpointAutomationId ?? (criteria is { Name: null, ControlType: null, RootId: null, XPath: null } ? autoId : null) : null;
                    var target = endpointAutomationId is not null && exactId is not null && cache is not null
                        ? root.FindFirst(TreeScope.TreeScope_Descendants, automation.CreatePropertyCondition(30011, exactId))
                        : ResolveTarget();
                    if (target is null) return Deny(refused ?? "No matching control.");
                    var idAtPrepare = target.GetRuntimeId();
                    if (idAtPrepare is not { Length: > 0 and <= 64 } || !InPinnedRoot(target) ||
                        target.CurrentIsOffscreen != 0 || target.CurrentIsEnabled == 0) return Deny(NativePhysicalClick.Refused);
                    var box = target.CurrentBoundingRectangle;
                    var bounds = new FlaUIBridge.Commands.NativeGestureObservation.Bounds(box.left, box.top, box.right, box.bottom);
                    if (!bounds.IsUsable) return Deny(NativePhysicalClick.Refused);
                    if (cache is { } cached && (cached.Bounds != bounds || !cached.RuntimeId.AsSpan().SequenceEqual(idAtPrepare)))
                        return Deny("The cached control changed. Refresh the window tree before retrying.");
                    var (x, y) = cache is not null ? bounds.CacheCenter :
                        ((int)(((long)bounds.Left + bounds.Right) / 2), (int)(((long)bounds.Top + bounds.Bottom) / 2));
                    var point = new NativePhysicalClick.PhysicalClick(x, y);
                    var screen = new tagPOINT { x = point.X, y = point.Y };
                    IUIAutomationElement? HitInTarget()
                    {
                        var hit = automation.ElementFromPoint(screen);
                        if (hit is null || !InPinnedRoot(hit)) return null;
                        var walker = automation.RawViewWalker;
                        var local = hit;
                        for (int depth = 0; depth < 64 && local is not null; depth++, local = walker.GetParentElement(local))
                        {
                            if (automation.CompareElements(target, local) != 0) return hit;
                            if (local.CurrentIsKeyboardFocusable != 0 || automation.CompareElements(root, local) != 0) break;
                        }
                        return null;
                    }
                    var firstHit = HitInTarget();
                    if (firstHit?.GetRuntimeId() is not { Length: > 0 and <= 64 } hitId)
                        return Deny("The physical point does not hit the original control.");
                    bool Receives(bool resolveSelector)
                    {
                        try
                        {
                            var fresh = resolveSelector ? ResolveTarget() : target;
                            if (fresh is null || !idAtPrepare.AsSpan().SequenceEqual(fresh.GetRuntimeId()) ||
                                automation.CompareElements(target, fresh) == 0 || !InPinnedRoot(fresh) ||
                                exactId is not null && fresh.CurrentAutomationId != exactId ||
                                fresh.CurrentIsOffscreen != 0 || fresh.CurrentIsEnabled == 0) return false;
                            var live = fresh.CurrentBoundingRectangle;
                            return new FlaUIBridge.Commands.NativeGestureObservation.Bounds(live.left, live.top, live.right, live.bottom) == bounds &&
                                HitInTarget() is { } hit && hitId.AsSpan().SequenceEqual(hit.GetRuntimeId()) && automation.CompareElements(firstHit, hit) != 0;
                        }
                        catch (COMException) { return false; }
                    }
                    bool StillReceives() => Receives(resolveSelector: exactId is null);
                    bool ConfirmSelector() => Receives(resolveSelector: true);
                    return new NativePhysicalClick.PinnedElement(point, idAtPrepare, StillReceives, exactId is null ? null : ConfirmSelector);
                }
                NativePhysicalClick.PinnedElement? PinAt(NativePhysicalClick.PhysicalClick point, NativePhysicalClick.WindowRect bounds,
                    Func<int[], bool> matchesRuntimeId, Func<bool> currentCoordinates, string refusal)
                {
                    (IUIAutomationElement Hit, IUIAutomationElement Target, int[] RuntimeId)? FindHit()
                    {
                        if (!currentCoordinates() || !bounds.Contains(point)) return null;
                        var hit = automation.ElementFromPoint(new tagPOINT { x = point.X, y = point.Y });
                        if (hit is null) return null;
                        var walker = automation.RawViewWalker;
                        var local = hit;
                        for (var depth = 0; depth < 64 && local is not null; depth++, local = walker.GetParentElement(local))
                        {
                            if (local.CurrentProcessId != launch.ProcessId) return null;
                            var native = new IntPtr(local.CurrentNativeWindowHandle);
                            if (native != IntPtr.Zero && GetAncestor(native, 2) != hwnd) return null;
                            var runtimeId = local.GetRuntimeId();
                            if (matchesRuntimeId(runtimeId))
                            {
                                var box = local.CurrentBoundingRectangle;
                                return bounds == new NativePhysicalClick.WindowRect(box.left, box.top, box.right, box.bottom) &&
                                    local.CurrentIsEnabled != 0 && local.CurrentIsOffscreen == 0 && InPinnedRoot(local)
                                    ? (hit, local, runtimeId) : null;
                            }
                            if (local.CurrentIsKeyboardFocusable != 0 || rootId.AsSpan().SequenceEqual(runtimeId)) return null;
                        }
                        return null;
                    }
                    try
                    {
                        if (FindHit() is { } first && first.Hit.GetRuntimeId() is { Length: > 0 and <= 64 } hitId)
                        {
                            bool StillReceives()
                            {
                                try
                                {
                                    return FindHit() is { } live && hitId.AsSpan().SequenceEqual(live.Hit.GetRuntimeId()) &&
                                        automation.CompareElements(first.Hit, live.Hit) != 0 && automation.CompareElements(first.Target, live.Target) != 0;
                                }
                                catch (COMException) { return false; }
                            }
                            return new NativePhysicalClick.PinnedElement(point, first.RuntimeId, StillReceives);
                        }
                    }
                    catch (COMException) { }
                    Fail(refusal);
                    return null;
                }
                NativePhysicalClick.PinnedElement? PinAnnotation(NativePhysicalClick.AnnotatedLeft request) =>
                    PinAt(request.Mark.Bounds.Center, request.Mark.Bounds,
                        runtimeId => request.Mark.RuntimeId.AsSpan().SequenceEqual(runtimeId),
                        () => GetDpiForWindow(hwnd) == request.Mark.Dpi, "The annotated mark or its receiver changed; no click was dispatched.");
                NativePhysicalClick.PinnedElement? PinShapedEndpoint(NativePhysicalClick.ShapedDragEndpoint endpoint) =>
                    endpoint.Element is { } element ? PinAt(endpoint.Point, element.Bounds,
                        runtimeId => element.RuntimeId.AsSpan().SequenceEqual(runtimeId), HoldsClick,
                        "The drag endpoint or its receiver changed; no drag was dispatched.") : null;
                var observedGrids = new List<(NativePhysicalClick.ShapedDragElement Pin, IUIAutomationElement Element)>(2);
                (IUIAutomationElement Hit, IUIAutomationElement Target)? FindGridHit(NativePhysicalClick.PhysicalClick point,
                    NativePhysicalClick.ShapedDragElement grid, NativePhysicalClick.ShapedDragElement? row = null)
                {
                    if (!HoldsClick() || !grid.Bounds.Contains(point)) return null;
                    var hit = automation.ElementFromPoint(new tagPOINT { x = point.X, y = point.Y });
                    var walker = automation.RawViewWalker;
                    IUIAutomationElement? target = null;
                    var local = hit;
                    for (int depth = 0; local is not null && depth < 64; depth++, local = walker.GetParentElement(local))
                    {
                        if (local.CurrentProcessId != launch.ProcessId) return null;
                        var native = new IntPtr(local.CurrentNativeWindowHandle);
                        if (native != IntPtr.Zero && GetAncestor(native, 2) != hwnd) return null;
                        var runtime = local.GetRuntimeId();
                        if (grid.RuntimeId.AsSpan().SequenceEqual(runtime))
                        {
                            if (!CurrentBounds(local, grid) || !InPinnedRoot(local) || !HoldsClick()) return null;
                            bool known = false;
                            foreach (var observed in observedGrids)
                            {
                                if (!observed.Pin.RuntimeId.AsSpan().SequenceEqual(runtime)) continue;
                                if (observed.Pin.Bounds != grid.Bounds || automation.CompareElements(observed.Element, local) == 0)
                                    return null;
                                known = true;
                                break;
                            }
                            if (!known) observedGrids.Add((grid, local));
                            return row is null ? (hit, local) : target is not null ? (hit, target) : null;
                        }
                        if (local.CurrentControlType is UIA_ControlTypeIds.UIA_DataGridControlTypeId or UIA_ControlTypeIds.UIA_TableControlTypeId)
                            return null;
                        if (row is not null && target is null)
                        {
                            if (row.RuntimeId.AsSpan().SequenceEqual(runtime) && CurrentBounds(local, row)) target = local;
                            else if (local.CurrentControlType is UIA_ControlTypeIds.UIA_ButtonControlTypeId or
                                UIA_ControlTypeIds.UIA_EditControlTypeId or UIA_ControlTypeIds.UIA_CheckBoxControlTypeId or
                                UIA_ControlTypeIds.UIA_ComboBoxControlTypeId or UIA_ControlTypeIds.UIA_HyperlinkControlTypeId)
                                return null;
                        }
                    }
                    return null;

                    static bool CurrentBounds(IUIAutomationElement element, NativePhysicalClick.ShapedDragElement pin)
                    {
                        var bounds = element.CurrentBoundingRectangle;
                        return element.CurrentIsEnabled != 0 && element.CurrentIsOffscreen == 0 &&
                            pin.Bounds == new NativePhysicalClick.WindowRect(bounds.left, bounds.top, bounds.right, bounds.bottom);
                    }
                }
                bool GridReceives(NativePhysicalClick.PhysicalClick point, NativePhysicalClick.ShapedDragElement grid)
                {
                    try { return FindGridHit(point, grid) is not null; }
                    catch (COMException) { return false; }
                }
                NativePhysicalClick.PinnedElement? PinGridRow(NativePhysicalClick.ShapedDragEndpoint endpoint,
                    NativePhysicalClick.ShapedDragElement grid)
                {
                    try
                    {
                        if (endpoint.Element is not { } row || FindGridHit(endpoint.Point, grid, row) is not { } first ||
                            first.Hit.GetRuntimeId() is not { Length: > 0 and <= 64 } hitId) return null;
                        bool StillReceives()
                        {
                            try
                            {
                                return FindGridHit(endpoint.Point, grid, row) is { } live && hitId.AsSpan().SequenceEqual(live.Hit.GetRuntimeId()) &&
                                    automation.CompareElements(first.Hit, live.Hit) != 0 && automation.CompareElements(first.Target, live.Target) != 0;
                            }
                            catch (COMException) { return false; }
                        }
                        return new NativePhysicalClick.PinnedElement(endpoint.Point, row.RuntimeId.ToArray(), StillReceives);
                    }
                    catch (COMException) { return null; }
                }
                JsonObject? ObserveHeldGrid()
                {
                    if (!primary || !Connected()) return null;
                    try
                    {
                        Send(new JsonObject { ["status"] = NativePhysicalClick.HeldGridObserve });
                        return Read(id, out _) is { Count: 2 } response &&
                            (string?)response["operation"] == NativePhysicalClick.HeldGridObserve && Connected()
                            ? response["data"] as JsonObject : null;
                    }
                    catch (IOException) { return null; }
                }
                JsonObject? ReadClick() => Read(id, out _);
                bool Connected() => PeekNamedPipe(pipe.SafePipeHandle, IntPtr.Zero, 0, IntPtr.Zero, IntPtr.Zero, IntPtr.Zero);
                if (primary && intent is NativePhysicalClick.CoordinateLeft coordinate && IsIconic(hwnd))
                    return NativePhysicalClick.ExchangeMinimized(coordinate, hwnd, launch.ProcessId, window, SameWindow,
                        () => IsIconic(hwnd), () => ShowWindowAsync(hwnd, 9), PrepareActivation, Connected, Send, ReadClick,
                        (foreground, send) => NativePhysicalClick.Exchange(coordinate, PinElement, PinAnnotation, hwnd, launch.ProcessId,
                            window, HoldsClick, PrepareActivation, send, ReadClick, Connected, foreground));
                return NativePhysicalClick.Exchange(intent, PinElement, PinAnnotation, hwnd, launch.ProcessId, window, HoldsClick,
                    PrepareActivation, Send, ReadClick, Connected, pinShapedEndpoint: PinShapedEndpoint,
                    gridReceives: GridReceives, pinGridRow: PinGridRow, observeGrid: ObserveHeldGrid);
            }
            var minimized = primary && IsIconic(hwnd);
            IUIAutomationElement? preparedScope = null;
            var element = minimized ? null : Resolve(root, out preparedScope);
            var preparedWindow = primary && (minimized || element is null && missing && GetForegroundWindow() != hwnd);
            if (preparedWindow)
            {
                Send(new JsonObject { ["status"] = "focus_window_required", ["window"] = window.DeepClone() });
                if (Read(id, out _) is not { Count: 2 } permission || (string?)permission["operation"] != "prepare_focus_window" ||
                    !JsonNode.DeepEquals(window, permission["window"])) return 1;
                bool SameRoot() => SessionHolds() && HoldsRoot(root) && rootId.AsSpan().SequenceEqual(root.GetRuntimeId());
                if (!SameRoot()) return Fail("The selected window changed before it could be restored.");
                if (!PrepareActivation()) return Fail("The original window anchor changed before preparation.");
                if (IsIconic(hwnd) && !ShowWindowAsync(hwnd, 9)) return Fail("Windows did not accept the restore request.");
                var settle = Stopwatch.StartNew();
                while (IsIconic(hwnd) && SameRoot() && settle.ElapsedMilliseconds < 750) Thread.Sleep(15);
                if (!SameRoot()) return Fail("The original window identity changed during restoration.");
                if (IsIconic(hwnd)) return Fail("The original window remained minimized after restoration.");
                if (GetForegroundWindow() != hwnd)
                {
                    _ = SetForegroundWindow(hwnd);
                    settle.Restart();
                    while (GetForegroundWindow() != hwnd && SameRoot() && settle.ElapsedMilliseconds < 750) Thread.Sleep(15);
                    if (!SameRoot() || GetForegroundWindow() != hwnd) return Fail("The original window did not confirm activation.");
                }
                element = Resolve(root, out preparedScope);
            }
            var start = Stopwatch.StartNew();
            var lookupDeadline = TimeSpan.FromSeconds(primary ? 2.65 : 5);
            while (element is null && missing && start.Elapsed < lookupDeadline)
            {
                var remaining = lookupDeadline - start.Elapsed;
                if (remaining > TimeSpan.Zero) Thread.Sleep(remaining > TimeSpan.FromMilliseconds(100) ? TimeSpan.FromMilliseconds(100) : remaining);
                if (!SessionHolds() || !HoldsRoot(root) || !rootId.AsSpan().SequenceEqual(root.GetRuntimeId())) return Fail("The original window changed during lookup.");
                element = Resolve(root, out preparedScope);
            }
            if (element is null) return Fail(refused ?? "No matching control.");
            var eid = element.GetRuntimeId();
            var scopeId = preparedScope?.GetRuntimeId();
            if (eid is not { Length: > 0 and <= 64 } || preparedScope is not null && scopeId is not { Length: > 0 and <= 64 } ||
                ObservePinnedRoot(element, preparedScope) != FallbackMatch.Confirmed || !SessionHolds())
                return Fail("The requested control is not in the original window.");
            var elementId = JsonSerializer.SerializeToNode(eid);
            Send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["elementRuntimeId"] = elementId });
            if (Read(id, out _) is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["elementRuntimeId"], elementId)) return 1;
            if (!SessionHolds()) return Fail("The owned window changed before dispatch.");
            var liveRoot = automation.ElementFromHandle(hwnd);
            if (!HoldsRoot(liveRoot) || !rootId.AsSpan().SequenceEqual(liveRoot.GetRuntimeId())) return Fail("The original window changed before dispatch.");
            var live = Resolve(liveRoot, out var liveScope, recheckFocus: true);
            if (live is null || automation.CompareElements(element, live) == 0 ||
                (preparedScope is null) != (liveScope is null) ||
                liveScope is not null && automation.CompareElements(preparedScope!, liveScope) == 0 ||
                !LiveTargetHolds() || !SessionHolds()) return Fail("The requested control changed before dispatch.");
            bool LiveTargetHolds() => eid.AsSpan().SequenceEqual(live.GetRuntimeId()) &&
                (liveScope is null || scopeId.AsSpan().SequenceEqual(liveScope.GetRuntimeId())) &&
                ObservePinnedRoot(live, liveScope) == FallbackMatch.Confirmed;
            if (primary && GetForegroundWindow() != hwnd)
            {
                if (preparedWindow) return Fail("The prepared window lost foreground before focus dispatch.");
                if (!PrepareActivation()) return Fail("The original window anchor changed before activation.");
            }
            if (!SessionHolds() || !HoldsRoot(liveRoot) || !rootId.AsSpan().SequenceEqual(liveRoot.GetRuntimeId()) ||
                !LiveTargetHolds()) return Fail("The control changed before focus dispatch.");
            live.SetFocus();
            bool FocusHolds()
            {
                var focused = automation.GetFocusedElement();
                return focused is not null && GetForegroundWindow() == hwnd &&
                    (scopeIsWindow || eid.AsSpan().SequenceEqual(focused.GetRuntimeId()) && automation.CompareElements(live, focused) != 0) &&
                    ObservePinnedRoot(focused, liveScope) == FallbackMatch.Confirmed && SessionHolds() && GetForegroundWindow() == hwnd;
            }
            bool PinsHold() => SessionHolds() && HoldsRoot(liveRoot) && rootId.AsSpan().SequenceEqual(liveRoot.GetRuntimeId()) && LiveTargetHolds();
            var settled = Stopwatch.StartNew();
            while (true)
            {
                if (!PinsHold()) { Send(new JsonObject { ["status"] = "unknown" }); return 0; }
                if (FocusHolds()) break;
                if (settled.ElapsedMilliseconds >= 750) { Send(new JsonObject { ["status"] = "unknown" }); return 0; }
                Thread.Sleep(15); // Observe only: never repeat SetFocus or request foreground again.
            }
            if (!scopeIsWindow)
            {
                var confirmed = Resolve(liveRoot, out var confirmedScope, recheckFocus: true);
                if (confirmed is null || automation.CompareElements(live, confirmed) == 0 ||
                    (liveScope is null) != (confirmedScope is null) ||
                    confirmedScope is not null && automation.CompareElements(liveScope!, confirmedScope) == 0 ||
                    !PinsHold() || !FocusHolds())
                { Send(new JsonObject { ["status"] = "unknown" }); return 0; }
            }
            var data = new JsonObject { ["focused"] = true, ["method"] = scopeIsWindow ? "Window.Focus" : "UIA.Focus" };
            if (primary && !scopeIsWindow) { data["automationId"] = autoId; data["name"] = name; }
            Send(new JsonObject { ["status"] = "complete", ["data"] = data });
            return 0;
        }
        catch (Exception error) when (error is not OutOfMemoryException) { return 1; }
    }
}
