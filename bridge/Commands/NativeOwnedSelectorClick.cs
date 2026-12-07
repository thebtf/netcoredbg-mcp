using System.Diagnostics;
using System.Drawing;
using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;
using Interop.UIAutomationClient;
using static FlaUIBridge.Commands.NativeOwnedPointer.InvokeCapability;

namespace FlaUIBridge.Commands;

internal static class NativeOwnedSelectorClick
{
    internal static async Task ExchangeAsync(JsonObject request, int pid, UIA3Automation automation,
        Func<JsonObject, Task> send, Func<Task<JsonObject?>> read, Func<bool> connected)
    {
        var mayHaveDispatched = false;
        JsonObject result;
        try { result = await RunAsync(); }
        catch (System.Reflection.AmbiguousMatchException)
        {
            result = mayHaveDispatched ? Unknown() : Failed("The click selector is ambiguous.");
        }
        catch (Exception) { result = mayHaveDispatched ? Unknown() : Failed("The owned click target could not be verified."); }
        await send(result);

        async Task<JsonObject> RunAsync()
        {
            if (request.Count != 8 || (int?)request["processId"] != pid || (string?)request["processIdentity"] is not { } identity ||
                (long?)request["hwnd"] is not { } launch || request["selector"] is not JsonObject selector ||
                !NativeSelectorClickWire.ValidSelector(selector) || (bool?)request["stealth"] is not { } stealth ||
                request["selectedWindow"] is not JsonObject { Count: 2 } window || (string?)window["hwnd"] is not { } hwndText ||
                !long.TryParse(hwndText, NumberStyles.None, CultureInfo.InvariantCulture, out var handle) || handle == 0 ||
                !NativeSelectorClickWire.IsRuntimeId(window["runtimeId"])) return Failed("Invalid owned click request.");
            using var retained = Process.GetProcessById(pid);
            _ = retained.SafeHandle;
            nint anchor = new(launch), hwnd = new(handle);
            bool IsOwned(nint candidate) => NativeOwnedPointer.IsOwnedRoot(candidate, pid);
            bool Holds() => IsOwned(anchor) && IsOwned(hwnd) &&
                NativeUiInvokeCommand.IsProcessWindowCurrent(retained, identity, anchor) &&
                (retained.MainWindowHandle == anchor || retained.MainWindowHandle == hwnd);
            var exact = NativeSelectorClickWire.ExactId(selector);
            (AutomationElement Root, AutomationElement Scope, AutomationElement Target)? Resolve()
            {
                if (!connected() || !Holds()) return null;
                var root = automation.FromHandle(hwnd);
                if (!NativeUiInvokeCommand.IsRootBound(root, pid, hwnd) || !SameId(root, window["runtimeId"])) return null;
                var selected = NativeUiLegacyDiscoveryCommand.ResolveClick(automation, root, pid, selector, exact is not null);
                return selected is { } match && InRoot(match.Target, root) ? (root, match.Scope, match.Target) : null;
            }
            bool InRoot(AutomationElement element, AutomationElement root) => ScopedDiscoveryXPath.WithinRoot(element, root, pid,
                node => node.Properties.NativeWindowHandle.TryGetValue(out var native) && native != 0 && !NativeOwnedPointer.IsWithin(native, hwnd));
            using var dpi = NativeOwnedPointer.PhysicalDpi.Enter();
            if (Resolve() is not { } prepared) return Failed("No unique click target in the original window.");
            var targetId = NativeUiInvokeCommand.ReadRuntimeId(prepared.Target);
            var scopeId = NativeUiInvokeCommand.ReadRuntimeId(prepared.Scope);
            var capability = exact is null ? Absent : ReadInvoke(prepared.Target, out _);
            if (capability == Disallowed) return Failed("The InvokePattern capability could not be verified.");
            var invoke = capability == Present;
            NativeOwnedPointer.Pin? physical = null;
            if (!invoke)
            {
                if (!dpi.Established) return Failed("The physical click could not establish a per-monitor DPI context.");
                var admission = PinPhysical(prepared.Target, prepared.Root);
                if (admission.Pin is null) return Failed(admission.Reason!);
                physical = admission.Pin;
            }
            var permit = new JsonObject
            {
                ["selector"] = selector.DeepClone(), ["elementRuntimeId"] = JsonSerializer.SerializeToNode(targetId),
                ["scopeRuntimeId"] = JsonSerializer.SerializeToNode(scopeId), ["route"] = invoke ? "invoke" : "physical",
                ["point"] = physical?.ToWire(),
            };
            // A thread DPI context cannot survive an asynchronous pipe read.
            dpi.Dispose();
            await send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["ownedClick"] = permit.DeepClone() });
            if (await read() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
                !JsonNode.DeepEquals(commit["window"], window) || !JsonNode.DeepEquals(commit["ownedClick"], permit))
                return Failed("The click was not authorized.");

            using var commitDpi = NativeOwnedPointer.PhysicalDpi.Enter();
            if ((!invoke && !commitDpi.Established) || Recheck() is not { } current) return Failed("The click target changed before dispatch.");
            if (invoke)
            {
                using var prior = stealth ? NativeOwnedPointer.ForegroundPin.TryCapture() : null;
                if (stealth && prior is null) return Failed("The previous foreground window could not be pinned; no click was dispatched.");
                if (ReadInvoke(current.Target, out var pattern) != Present || pattern is null)
                    return Failed("InvokePattern is no longer available or could not be verified.");
                if (!SameId(current.Root, window["runtimeId"]) || !InRoot(current.Target, current.Root) ||
                    !targetId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(current.Target)) ||
                    !StringComparer.Ordinal.Equals(current.Target.AutomationId, exact) || !Holds() || !connected() ||
                    prior?.IsCurrentForeground() == false)
                    return Failed("The click target changed before InvokePattern dispatch.");
                var restored = true;
                try
                {
                    mayHaveDispatched = true;
                    pattern.Invoke();
                }
                finally
                {
                    if (prior is not null) restored = prior.RestoreFrom(hwnd, pid, Holds, observeInvoke: true);
                }
                return restored ? Complete(NativeSelectorClickWire.InvokeResult(exact!, stealth)) : Unknown();
            }

            bool RevalidatePoint() => Recheck() is { } live &&
                (exact is null || ReadInvoke(live.Target, out _) == Absent) &&
                PinPhysical(live.Target, live.Root, physical).Pin is { } fresh && physical!.Matches(fresh);
            var clock = Stopwatch.StartNew();
            var dispatched = physical!.Dispatch(stealth, exact is null, RevalidatePoint, Holds, connected, () => mayHaveDispatched = true);
            if ((string?)dispatched["status"] != "complete") return dispatched;
            return Complete(NativeSelectorClickWire.PhysicalResult(exact, stealth, physical.Point.X, physical.Point.Y, (int)clock.ElapsedMilliseconds));

            (AutomationElement Root, AutomationElement Scope, AutomationElement Target)? Recheck() => Resolve() is { } live &&
                prepared.Target.Equals(live.Target) && prepared.Scope.Equals(live.Scope) &&
                targetId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(live.Target)) &&
                scopeId.AsSpan().SequenceEqual(NativeUiInvokeCommand.ReadRuntimeId(live.Scope)) ? live : null;

            (NativeOwnedPointer.Pin? Pin, string? Reason) PinPhysical(AutomationElement element, AutomationElement root,
                NativeOwnedPointer.Pin? preparedPin = null)
            {
                if (!element.Properties.IsEnabled.TryGetValue(out var enabled) || !enabled ||
                    !element.Properties.IsOffscreen.TryGetValue(out var offscreen) || offscreen)
                    return (null, "The physical click target is disabled, offscreen, or its visibility could not be verified.");
                var rect = element.BoundingRectangle;
                if (rect.Width <= 0 || rect.Height <= 0) return (null, "The physical click target has no usable UI Automation bounds.");
                var point = exact is null && preparedPin is not null ? new Point(preparedPin.Point.X, preparedPin.Point.Y) :
                    exact is not null && element.TryGetClickablePoint(out var clickable) ? clickable :
                    new Point(rect.X + rect.Width / 2, rect.Y + rect.Height / 2);
                var allowInterior = preparedPin is null && exact is null;
                string? reason = null;
                var pin = NativeOwnedPointer.PinSelectorPoint<NativeOwnedPointer.Pin>(rect, point, allowInterior, CheckPoint);
                return (pin, pin is null ? reason : null);

                (NativeOwnedPointer.Pin? Pin, bool DifferentHit) CheckPoint(Point candidate)
                {
                    if (!rect.Contains(candidate)) return Refuse("The physical point is outside the selected element's bounds.");
                    if (automation.FromPoint(candidate) is not { } hit)
                        return Refuse("UI Automation found no element at the physical point.");
                    if (!hit.Equals(element))
                    {
                        // The center must still be native-owned and uncovered. A different UIA element never authorizes a point.
                        var tryInterior = allowInterior && candidate == point &&
                            element.Properties.ControlType.TryGetValue(out var control) && control == ControlType.Button &&
                            InRoot(hit, root) && NativeOwnedPointer.Pin.TryCreate(hwnd, pid, candidate, rect, targetId) is not null;
                        return Refuse("UI Automation hit a different element at the physical point.", tryInterior);
                    }
                    if (!InRoot(hit, root)) return Refuse("The UI Automation hit is outside the original window scope.");
                    var hitId = NativeUiInvokeCommand.ReadRuntimeId(hit);
                    if (!targetId.AsSpan().SequenceEqual(hitId)) return Refuse("The UI Automation hit has a different runtime ID.");
                    var fresh = NativeOwnedPointer.Pin.TryCreate(hwnd, pid, candidate, rect, hitId);
                    return fresh is null ? Refuse("The physical point failed native receiver validation in the original window.") : (fresh, false);
                }

                (NativeOwnedPointer.Pin?, bool) Refuse(string message, bool tryInterior = false)
                {
                    reason ??= message;
                    return (null, tryInterior);
                }
            }
        }
    }

    private static NativeOwnedPointer.InvokeCapability ReadInvoke(AutomationElement element, out IUIAutomationInvokePattern? pattern)
    {
        pattern = null;
        return element.FrameworkAutomationElement is UIA3FrameworkAutomationElement uia
            ? NativeOwnedPointer.ReadInvokeCapability(() => uia.NativeElement.GetCurrentPattern(UIA_PatternIds.UIA_InvokePatternId), out pattern)
            : Disallowed;
    }

    private static bool SameId(AutomationElement element, JsonNode? expected) =>
        JsonNode.DeepEquals(JsonSerializer.SerializeToNode(NativeUiInvokeCommand.ReadRuntimeId(element)), expected);

    private static JsonObject Failed(string message) => new() { ["status"] = "failed", ["message"] = message };
    private static JsonObject Unknown() => new() { ["status"] = "unknown" };
    private static JsonObject Complete(JsonObject data) => new() { ["status"] = "complete", ["data"] = data };
}
