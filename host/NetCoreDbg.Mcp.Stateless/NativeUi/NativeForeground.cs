using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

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

    internal static JsonObject Observe(long hwnd, int pid, bool attempted, bool? apiResult, bool current)
    {
        var front = GetForegroundWindow();
        var foregroundPid = Owner(front);
        return Project(hwnd, pid, front.ToInt64() == hwnd ? foregroundPid : Owner(new IntPtr(hwnd)),
            front == IntPtr.Zero ? null : front.ToInt64(), foregroundPid, attempted, apiResult, current);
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
        if (request.Count != 5 || (string?)request["operation"] != Prepare || (string?)request["tool"] != Tool ||
            (long?)request["hwnd"] != launch.RootHwnd || (int?)request["processId"] != launch.ProcessId ||
            (string?)request["processIdentity"] != launch.ProcessIdentity) return 1;
        using var process = Process.GetProcessById(launch.ProcessId);
        _ = process.SafeHandle;
        var hwnd = new IntPtr(launch.RootHwnd);
        bool Holds()
        {
            process.Refresh();
            return !process.HasExited && NativeUiFallbackDiscovery.ProcessIdentity(process.Id, process.StartTime.ToUniversalTime().Ticks) == launch.ProcessIdentity &&
                process.MainWindowHandle == hwnd && Owner(hwnd) == launch.ProcessId && GetAncestor(hwnd, 2) == hwnd && IsWindowVisible(hwnd);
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
