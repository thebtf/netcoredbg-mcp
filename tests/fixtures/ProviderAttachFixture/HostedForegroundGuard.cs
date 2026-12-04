using System.Diagnostics;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Interop;

namespace ProviderAttachFixture;

internal sealed class HostedForegroundGuard(Window window, string directory)
{
    private string _state = "idle";
    private long _lockedAt;

    internal static bool Enabled(string role) => Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_FOREGROUND_GUARD") == role &&
        Environment.GetEnvironmentVariable("GITHUB_ACTIONS") == "true" && Environment.GetEnvironmentVariable("RUNNER_ENVIRONMENT") == "github-hosted" &&
        Environment.GetEnvironmentVariable("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp";

    internal JsonObject Observation()
    {
        var hwnd = new WindowInteropHelper(window).Handle;
        if (_state == "idle" && File.Exists(Path.Combine(directory, "foreground-guard.begin")))
        {
            _state = "unavailable";
            if (hwnd != IntPtr.Zero && GetForegroundWindow() == hwnd && GetAncestor(GetFocus(), 2) == hwnd && LockSetForegroundWindow(1))
            {
                _lockedAt = Stopwatch.GetTimestamp();
                _state = "locked";
            }
        }
        if (_state == "locked")
        {
            if (File.Exists(Path.Combine(directory, "foreground-guard.end"))) End("released");
            else if (Stopwatch.GetElapsedTime(_lockedAt) >= TimeSpan.FromSeconds(20)) End("expired");
        }
        return new JsonObject { ["state"] = _state, ["foregroundHwnd"] = GetForegroundWindow().ToInt64(), ["keyboardHwnd"] = GetFocus().ToInt64() };
    }

    internal void End(string reason)
    {
        if (_state == "locked") _state = LockSetForegroundWindow(2) ? reason : "unlock-failed";
    }

    [DllImport("user32.dll")] private static extern bool LockSetForegroundWindow(uint mode);
    [DllImport("user32.dll")] private static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] private static extern IntPtr GetFocus();
    [DllImport("user32.dll")] private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
}
