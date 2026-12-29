using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Win32.SafeHandles;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using ForegroundWindow = (long Hwnd, int Pid, uint ThreadId, long BirthUtcTicks);
using WindowsProcess = NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession.WindowsNativeSceneProcess;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal delegate Task<bool> StealthRestoreHandoff(Func<bool> preparedTargetCurrent, CancellationToken token);

internal static class NativeForeground
{
    internal const string Mode = "--native-ui-foreground-pipe";
    internal const string Prepare = "prepare_owned_foreground";
    internal const string Commit = "commit_owned_foreground";
    internal const string Tool = "ui_bring_to_front";

    [DllImport("user32.dll")] private static extern bool IsWindow(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern bool ShowWindow(IntPtr hwnd, int show);
    [DllImport("user32.dll")] private static extern bool SetForegroundWindow(IntPtr hwnd);

    internal static bool Activate(nint hwnd, nint foreground, bool attach, Func<bool> current) =>
        FlaUIBridge.Commands.OwnedPointerInput.Activate(hwnd, foreground, attach, current);

    private static int? Owner(IntPtr hwnd) => hwnd != IntPtr.Zero && IsWindow(hwnd) && GetWindowThreadProcessId(hwnd, out var pid) != 0 && pid is > 0 and <= int.MaxValue ? (int)pid : null;

    internal static JsonObject Project(long hwnd, int pid, int? observedPid, long? foreground, int? foregroundPid,
        bool attempted, bool? apiResult, bool current)
    {
        bool? matches = observedPid is null || foreground is null || foregroundPid is null ? null :
            observedPid == pid && foreground == hwnd && foregroundPid == pid;
        return new JsonObject
        {
            ["activated"] = attempted && current && matches == true,
            ["hwnd"] = hwnd,
            ["target"] = new JsonObject { ["hwnd"] = hwnd, ["expected_pid"] = pid, ["observed_pid"] = observedPid },
            ["foreground"] = new JsonObject { ["hwnd"] = foreground, ["pid"] = foregroundPid },
            ["foreground_matches_target"] = matches,
            ["activation_requested"] = true,
            ["activation_attempted"] = attempted,
            ["activation_api_result"] = apiResult,
            ["stealth_mode"] = false,
        };
    }

    internal static bool IsInForeground(long hwnd, int pid)
    {
        var front = GetForegroundWindow();
        return front.ToInt64() == hwnd && Owner(front) == pid && GetForegroundWindow() == front;
    }

    internal static JsonObject Observe(long hwnd, int pid, bool attempted, bool? apiResult, bool current)
    {
        var front = GetForegroundWindow();
        var foregroundPid = Owner(front);
        return Project(hwnd, pid, front.ToInt64() == hwnd ? foregroundPid : Owner(new IntPtr(hwnd)),
            front == IntPtr.Zero ? null : front.ToInt64(), foregroundPid, attempted, apiResult, current);
    }

    private static readonly int[] LaunchRestoreSamplesMs = [0, 50, 250, 750, 1750, 3250, 5250];
    private static readonly TimeSpan LaunchRestoreDeadline = TimeSpan.FromMilliseconds(5500);

    internal sealed class LaunchSnapshot : IDisposable
    {
        private PinnedForeground? _pin;

        internal void Capture() => _pin = PinnedForeground.TryCapture();

        internal PinnedForeground? Take()
        {
            var captured = _pin;
            _pin = null;
            return captured;
        }

        public void Dispose() => _pin?.Dispose();
    }

    internal sealed class PinnedForeground : IDisposable
    {
        private readonly ForegroundWindow _window;
        private readonly SafeProcessHandle _process;

        private PinnedForeground(ForegroundWindow window, SafeProcessHandle process) => (_window, _process) = (window, process);

        internal static PinnedForeground? TryCapture()
        {
            var hwnd = GetForegroundWindow();
            var thread = GetWindowThreadProcessId(hwnd, out var pid);
            if (hwnd == IntPtr.Zero || pid is 0 or > int.MaxValue || thread == 0) return null;
            var process = WindowsProcess.Open((int)pid);
            if (TryReadWindow(hwnd, (int)pid, thread, process, out var window) && GetForegroundWindow() == hwnd)
                return new PinnedForeground(window, process);
            process.Dispose();
            return null;
        }

        public void Dispose() => _process.Dispose();

        internal async Task RestoreAsync(NetCoreDbgSession session, Func<Func<bool>, bool> withAdmission,
            string requestId, string sessionId, long publishedAt, CancellationToken stop)
        {
            string? reason = null;
            var dispatches = 0;
            var admittedBirthUtcTicks = 0L;
            ForegroundWindow foreground = default;
            ForegroundWindow pendingDispatch = default;
            ForegroundWindow restoredFrom = default;
            ForegroundWindow pending = default;
            NativeSceneTargetIdentity? admitted = null;
            Task WaitForSample(int sampleMs, CancellationToken token)
            {
                var delay = TimeSpan.FromMilliseconds(sampleMs) - Stopwatch.GetElapsedTime(publishedAt);
                return delay > TimeSpan.Zero ? Task.Delay(delay, token) : Task.CompletedTask;
            }
            string? Sample()
            {
                string? outcome = null;
                if (!withAdmission(() =>
                {
                    if (stop.IsCancellationRequested || session.NativeUiInvokeAuthorityLost) return false;
                    if (Stopwatch.GetElapsedTime(publishedAt) > LaunchRestoreDeadline)
                    {
                        outcome = "expired";
                        return true;
                    }
                    if (session.TryGetNativeUiInvokeTargetIdentity(out var target))
                    {
                        if (admitted is not null && !admitted.Equals(target)) return false;
                        if (admitted is null)
                        {
                            admitted = target;
                            admittedBirthUtcTicks = NativeUiFallbackDiscovery.StartTicks(target.ProcessIdentity, target.ProcessId);
                        }
                    }
                    else if (admitted is not null) return false;

                    if (admitted is not null && pending.Hwnd != 0 &&
                        !MatchesLaunchTarget(pending, admitted.ProcessId, admittedBirthUtcTicks))
                    {
                        foreground = pending;
                        outcome = "foreign_foreground";
                        return true;
                    }
                    var sample = RestoreStep(_window, admitted?.ProcessId ?? 0, admittedBirthUtcTicks,
                        () => !stop.IsCancellationRequested && !session.NativeUiInvokeAuthorityLost &&
                            (admitted is null || session.TryGetNativeUiInvokeTargetIdentity(out var live) && admitted.Equals(live)),
                        DestinationCurrent, ReadForeground, Restore);
                    foreground = sample.Foreground;
                    if (sample.Dispatched)
                    {
                        dispatches++;
                        pendingDispatch = foreground;
                    }
                    outcome = sample.Reason;
                    if (outcome == "restored" || outcome is null && pendingDispatch.Hwnd != 0 && foreground == _window)
                    {
                        restoredFrom = pendingDispatch;
                        pendingDispatch = default;
                        outcome = "restored";
                    }
                    if (outcome is null && admitted is null && foreground.Hwnd != 0 && foreground != _window)
                    {
                        if (pending.Hwnd != 0 && (pending.Pid != foreground.Pid || pending.BirthUtcTicks != foreground.BirthUtcTicks))
                            outcome = "foreign_foreground";
                        else pending = foreground;
                    }
                    return true;
                })) return "revoked";
                return outcome;
            }
            try
            {
                reason = await RunLaunchRestoreScheduleAsync(WaitForSample, Sample, stop).ConfigureAwait(false);
                if (reason == "restored") foreground = restoredFrom;
            }
            catch (OperationCanceledException) when (stop.IsCancellationRequested) { reason = "revoked"; }
            finally
            {
                Dispose();
                if (Environment.GetEnvironmentVariable("NETCOREDBG_MCP_WINDOW_TRACE") == "1")
                {
                    try
                    {
                        Console.Error.WriteLine("NATIVE_STEALTH_RESTORE " + JsonSerializer.Serialize(new
                        {
                            requestId,
                            sessionId,
                            reason = reason ?? "expired",
                            dispatches,
                            destination = TraceWindow(_window),
                            foreground = TraceWindow(foreground),
                            targetPid = admitted?.ProcessId,
                            targetIdentity = admitted?.ProcessIdentity,
                        }));
                    }
                    catch (IOException) { }
                }
            }
        }

        internal bool IsCurrentForeground(nint hwnd) => hwnd == _window.Hwnd && DestinationCurrent() && GetForegroundWindow() == hwnd;

        internal void RestoreFlashFrom(nint target, int pid, Func<bool> targetCurrent, Func<nint, Func<bool>, bool> activate)
        {
            bool EndpointsCurrent() => DestinationCurrent() && IsInForeground(target, pid);
            if (!targetCurrent() || !EndpointsCurrent() || !activate(new IntPtr(_window.Hwnd), EndpointsCurrent)) return;
            var settling = Stopwatch.StartNew();
            while (GetForegroundWindow() == target && settling.ElapsedMilliseconds < 250) Thread.Sleep(10);
        }

        internal bool ConfirmSelectorClick(long target, int pid, long birth, JsonObject? receipt, Func<bool> current)
        {
            var destination = new IntPtr(_window.Hwnd);
            bool TargetCurrent()
            {
                var front = ReadForeground();
                return front.Hwnd == target && MatchesLaunchTarget(front, pid, birth);
            }
            return ConfirmSelectorRestore(destination, new IntPtr(target), receipt, GetForegroundWindow,
                () => current() && DestinationCurrent(), TargetCurrent,
                (source, permitted) => FlaUIBridge.Commands.NativeOwnedPointer.Activate(destination, source, attach: true, permitted),
                FlaUIBridge.Commands.NativeOwnedPointer.WaitWhileForeground);
        }

        private bool DestinationCurrent() => TryReadWindow(new IntPtr(_window.Hwnd), _window.Pid, _window.ThreadId, _process, out var live) && live == _window;

        private void Restore() => _ = SetForegroundWindow(new IntPtr(_window.Hwnd));
    }

    internal static bool ConfirmSelectorRestore(nint original, nint target, JsonObject? receipt, Func<nint> foreground,
        Func<bool> originalCurrent, Func<bool> targetCurrent, Func<nint, Func<bool>, bool> activate, Action<nint> settle)
    {
        var priorConfirmed = (bool?)receipt?["restorationConfirmed"] == true && (long?)receipt["pinnedHwnd"] == original &&
            (long?)receipt["dispatch"]?["hwnd"] == original && (long?)receipt["restored"]?["hwnd"] == original;
        return FlaUIBridge.Commands.NativeOwnedPointer.RestoreForeground(original, foreground, originalCurrent,
            source => priorConfirmed && source == target && targetCurrent(), activate, settle);
    }

    internal static async Task<string?> RunLaunchRestoreScheduleAsync(
        Func<int, CancellationToken, Task> waitForSample, Func<string?> sample, CancellationToken stop)
    {
        var restored = false;
        foreach (var sampleMs in LaunchRestoreSamplesMs)
        {
            await waitForSample(sampleMs, stop).ConfigureAwait(false);
            stop.ThrowIfCancellationRequested();
            var reason = sample();
            if (reason == "restored") restored = true;
            else if (reason is not null) return reason == "expired" && restored ? "restored" : reason;
        }
        return restored ? "restored" : null;
    }

    private static object? TraceWindow(ForegroundWindow window) => window.Hwnd == 0 ? null : new
    {
        hwnd = window.Hwnd,
        pid = window.Pid,
        birthUtcTicks = window.BirthUtcTicks,
        threadId = window.ThreadId,
    };

    private static bool TryReadWindow(IntPtr hwnd, int pid, uint thread, SafeProcessHandle process, out ForegroundWindow window)
    {
        window = default;
        if (!WindowsProcess.IsAlive(process) || !WindowsProcess.TryReadCreationFileTime(process, out var birth) ||
            GetWindowThreadProcessId(hwnd, out var livePid) != thread || livePid != (uint)pid || !WindowsProcess.IsAlive(process))
            return false;
        window = (hwnd.ToInt64(), pid, thread, DateTime.FromFileTimeUtc(birth).Ticks);
        return true;
    }

    private static ForegroundWindow ReadForeground()
    {
        var hwnd = GetForegroundWindow();
        if (hwnd == IntPtr.Zero) return default;
        var thread = GetWindowThreadProcessId(hwnd, out var pid);
        if (pid is > 0 and <= int.MaxValue && thread != 0)
        {
            using var process = WindowsProcess.Open((int)pid);
            if (TryReadWindow(hwnd, (int)pid, thread, process, out var window) && GetForegroundWindow() == hwnd) return window;
        }
        return (hwnd.ToInt64(), 0, 0, 0);
    }

    private static bool MatchesLaunchTarget(ForegroundWindow window, int pid, long birthUtcTicks) =>
        window.Pid == pid && window.BirthUtcTicks == birthUtcTicks;

    internal static (string? Reason, bool Dispatched, ForegroundWindow Foreground) RestoreStep(
        ForegroundWindow original, int targetPid, long targetBirthUtcTicks, Func<bool> current, Func<bool> originalCurrent,
        Func<ForegroundWindow> sample, Action restore)
    {
        if (!current()) return ("revoked", false, default);
        var foreground = sample();
        if (!originalCurrent()) return ("destination_changed", false, foreground);
        if (foreground.Hwnd == 0 || foreground == original) return (null, false, foreground);
        if (foreground.Pid == 0) return ("source_changed", false, foreground);
        if (targetPid == 0) return (null, false, foreground);
        if (!MatchesLaunchTarget(foreground, targetPid, targetBirthUtcTicks)) return ("foreign_foreground", false, foreground);
        if (!originalCurrent()) return ("destination_changed", false, foreground);
        if (!current()) return ("revoked", false, foreground);
        var latest = sample();
        if (latest != foreground) return ("source_changed", false, latest);
        if (!current()) return ("revoked", false, latest);

        // Win32 supplies no atomic compare-and-activate operation. Recheck both endpoints before
        // dispatch and use foreground readback, never the API return, to confirm restoration.
        restore();
        var readback = sample();
        if (readback == original && originalCurrent()) return ("restored", true, foreground);
        if (readback != foreground && readback.Hwnd != 0) return ("source_changed", true, readback);
        return (null, true, foreground);
    }

    internal static bool MatchesPin(JsonObject request, JsonObject pin) => pin.Count == 3 &&
        (string?)request["operation"] == Prepare && (string?)request["tool"] == Tool &&
        request["hwnd"] is JsonValue h && h.TryGetValue<long>(out var expected) && expected > 0 &&
        (string?)pin["hwnd"] == expected.ToString(CultureInfo.InvariantCulture) &&
        request["processId"] is JsonValue p && p.TryGetValue<int>(out var pid) && pid > 0 && (int?)pin["processId"] == pid &&
        (string?)pin["processIdentity"] == (string?)request["processIdentity"] && NativeUiFallbackDiscovery.IsProcessIdentity((string?)pin["processIdentity"], pid);

    internal static bool IsReport(JsonObject request, JsonObject data)
    {
        if (request["hwnd"] is not JsonValue raw || !raw.TryGetValue<long>(out var hwnd) || hwnd <= 0 ||
            (int?)request["processId"] is not { } pid || !data.ContainsKey("activation_api_result") ||
            data["target"] is not JsonObject target || !target.ContainsKey("observed_pid") ||
            data["foreground"] is not JsonObject front || !front.ContainsKey("hwnd") || !front.ContainsKey("pid") ||
            (bool?)data["activation_attempted"] is not { } attempted || !attempted && data["activation_api_result"] is not null ||
            (bool?)data["activated"] is not { } activated) return false;
        var observed = (int?)target["observed_pid"]; var fg = (long?)front["hwnd"]; var owner = (int?)front["pid"];
        if (observed is <= 0 || fg is <= 0 || owner is <= 0 || fg is null && owner is not null) return false;
        var expected = Project(hwnd, pid, observed, fg, owner, attempted, (bool?)data["activation_api_result"], activated);
        return JsonNode.DeepEquals(expected, data);
    }

    internal static bool? Request(Func<bool> holds, Action restore, Func<bool> activate)
    {
        if (!holds()) return null;
        restore();
        return holds() ? activate() : null;
    }

    internal static int Exchange(NativeUiFallbackLaunch launch, JsonObject request, Action<JsonObject> send, Func<JsonObject?> readCommit)
    {
        var scoped = request.ContainsKey("selectedWindow");
        if (request.Count != (scoped ? 7 : 5) || (string?)request["operation"] != Prepare || (string?)request["tool"] != Tool ||
            (long?)request["hwnd"] != launch.RootHwnd || (int?)request["processId"] != launch.ProcessId ||
            (string?)request["processIdentity"] != launch.ProcessIdentity) return 1;
        using var process = Process.GetProcessById(launch.ProcessId);
        _ = process.SafeHandle;
        var hwnd = new IntPtr(launch.RootHwnd);
        int[]? runtimeId = null;
        uint thread = 0;
        if (scoped && (request["selectedThreadId"] is not JsonValue threadId || !threadId.TryGetValue<uint>(out thread) || thread == 0 ||
            request["selectedWindow"] is not JsonObject window ||
            !NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var selectedHwnd, out runtimeId) || selectedHwnd != launch.RootHwnd)) return 1;
        var automation = scoped ? new Interop.UIAutomationClient.CUIAutomation8Class() : null;
        bool Holds()
        {
            process.Refresh();
            if (process.HasExited || NativeUiFallbackDiscovery.ProcessIdentity(process.Id, process.StartTime.ToUniversalTime().Ticks) != launch.ProcessIdentity ||
                Owner(hwnd) != launch.ProcessId || GetAncestor(hwnd, 2) != hwnd || !IsWindowVisible(hwnd)) return false;
            if (automation is null) return FlaUIBridge.Commands.NativeApplicationWindow.Resolve(process) == hwnd;
            if (GetWindowThreadProcessId(hwnd, out var beforePid) != thread || beforePid != launch.ProcessId) return false;
            var root = automation.ElementFromHandle(hwnd);
            return root.CurrentProcessId == launch.ProcessId && new IntPtr(root.CurrentNativeWindowHandle) == hwnd &&
                runtimeId.AsSpan().SequenceEqual(root.GetRuntimeId()) &&
                GetWindowThreadProcessId(hwnd, out var afterPid) == thread && afterPid == launch.ProcessId;
        }
        if (!Holds()) { send(new JsonObject { ["status"] = "failed", ["message"] = "The owned foreground window is unavailable before dispatch." }); return 0; }
        var pin = new JsonObject { ["hwnd"] = launch.RootHwnd.ToString(CultureInfo.InvariantCulture), ["processId"] = launch.ProcessId, ["processIdentity"] = launch.ProcessIdentity };
        send(new JsonObject { ["status"] = "ready", ["window"] = pin.DeepClone() });
        if (readCommit() is not { Count: 2 } commit || (string?)commit["operation"] != Commit || !JsonNode.DeepEquals(pin, commit["window"])) return 1;
        var result = Request(Holds, () => { _ = ShowWindow(hwnd, 9); }, () => SetForegroundWindow(hwnd));
        send(new JsonObject { ["status"] = "complete", ["data"] = Observe(launch.RootHwnd, launch.ProcessId, result.HasValue, result, Holds()) });
        return 0;
    }
}
