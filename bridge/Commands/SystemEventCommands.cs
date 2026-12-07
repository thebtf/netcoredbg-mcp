using System.ComponentModel;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.Principal;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;
using Microsoft.Win32;

namespace FlaUIBridge.Commands;

public static class SystemEventCommands
{
    private sealed record RegistryValueSnapshot(object? Value, RegistryValueKind? Kind)
    {
        public bool Exists => Kind.HasValue;
    }

    private const string ThemeChangeEventName = "theme_change";
    private const string PersonalizeRegistryPath = @"SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize";
    private const string AppsUseLightThemeValueName = "AppsUseLightTheme";
    private const string SystemUsesLightThemeValueName = "SystemUsesLightTheme";
    private const uint WmSettingChange = 0x001A;
    private const uint SmtoAbortIfHung = 0x0002;
    private static readonly IntPtr HwndBroadcast = new(0xFFFF);

    [DllImport("user32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr SendMessageTimeout(
        IntPtr hWnd,
        uint msg,
        UIntPtr wParam,
        string lParam,
        uint fuFlags,
        uint uTimeout,
        out UIntPtr lpdwResult);

    public static JsonNode SendSystemEvent(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var eventName = @params?["event"]?.GetValue<string>()?.Trim().ToLowerInvariant()
            ?? throw new ArgumentException("Missing required parameter: event");

        if (!string.Equals(eventName, ThemeChangeEventName, StringComparison.Ordinal))
        {
            throw new ArgumentException(
                $"Unsupported event '{eventName}'. Supported events: {ThemeChangeEventName}");
        }

        var requestedMode = @params?["mode"]?.GetValue<string>()?.Trim().ToLowerInvariant() ?? "toggle";
        if (requestedMode is not ("light" or "dark" or "toggle"))
        {
            throw new ArgumentException(
                $"Unsupported mode '{requestedMode}'. Supported modes: light, dark, toggle");
        }

        return SendThemeChange(requestedMode);
    }

    internal static JsonObject SendThemeChange(string requestedMode)
    {
        using var gate = AcquireThemeWriteMutex();
        try { return ChangeTheme(requestedMode); }
        finally { gate.ReleaseMutex(); }
    }

    private static Mutex AcquireThemeWriteMutex()
    {
        using var user = WindowsIdentity.GetCurrent();
        var sid = user.User ?? throw new InvalidOperationException("The Windows theme account could not be identified.");
        // HKCU is shared by this account even when the bridge runs in a different logon session.
        var gate = new Mutex(false, $@"Global\NetCoreDbg.Mcp.Theme.{sid.Value}");
        try
        {
            if (!gate.WaitOne(0)) throw new InvalidOperationException("Another theme change is already in progress.");
            return gate;
        }
        catch (AbandonedMutexException error)
        {
            gate.ReleaseMutex();
            gate.Dispose();
            throw new InvalidOperationException("A previous theme change ended before its result was known.", error);
        }
        catch
        {
            gate.Dispose();
            throw;
        }
    }

    private static JsonObject ChangeTheme(string requestedMode)
    {
        using var existingKey = Registry.CurrentUser.OpenSubKey(PersonalizeRegistryPath, writable: false);
        var keyCreated = existingKey is null;
        using var key = Registry.CurrentUser.CreateSubKey(PersonalizeRegistryPath, writable: true)
            ?? throw new InvalidOperationException($"Failed to open or create registry key: {PersonalizeRegistryPath}");

        if (keyCreated)
        {
            Program.Log($"Created missing registry key: HKCU\\{PersonalizeRegistryPath}");
        }

        var previousAppsTheme = CaptureRegistryValue(key, AppsUseLightThemeValueName);
        var previousSystemTheme = CaptureRegistryValue(key, SystemUsesLightThemeValueName);
        var currentMode = ReadCurrentMode(previousAppsTheme.Value);
        var targetMode = requestedMode == "toggle"
            ? (currentMode == "dark" ? "light" : "dark")
            : requestedMode;

        var targetValue = targetMode == "light" ? 1 : 0;
        ApplyTheme(currentMode, targetMode,
            () => key.SetValue(AppsUseLightThemeValueName, targetValue, RegistryValueKind.DWord),
            () => key.SetValue(SystemUsesLightThemeValueName, targetValue, RegistryValueKind.DWord),
            key.Flush,
            BroadcastThemeChange,
            () => RestoreRegistryValue(key, AppsUseLightThemeValueName, previousAppsTheme),
            () => RestoreRegistryValue(key, SystemUsesLightThemeValueName, previousSystemTheme));

        Program.Log($"theme_change system event: {currentMode} -> {targetMode}");

        return new JsonObject
        {
            ["event"] = ThemeChangeEventName,
            ["from"] = currentMode,
            ["to"] = targetMode
        };
    }

    private static string ReadCurrentMode(object? currentValue)
    {
        if (currentValue is int intValue)
        {
            return intValue == 0 ? "dark" : "light";
        }

        if (currentValue is long longValue)
        {
            return longValue == 0 ? "dark" : "light";
        }

        return "light";
    }

    private static RegistryValueSnapshot CaptureRegistryValue(RegistryKey key, string valueName)
    {
        try
        {
            return new RegistryValueSnapshot(
                key.GetValue(valueName, null, RegistryValueOptions.DoNotExpandEnvironmentNames),
                key.GetValueKind(valueName));
        }
        catch (IOException)
        {
            return new RegistryValueSnapshot(null, null);
        }
    }

    internal static void ApplyTheme(string currentMode, string targetMode,
        Action setApps, Action setSystem, Action flush, Action broadcast, Action restoreApps, Action restoreSystem)
    {
        var broadcasting = false;
        try
        {
            setApps();
            setSystem();
            flush();
            broadcasting = true;
            broadcast();
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException or System.Security.SecurityException
            or InvalidOperationException or Win32Exception)
        {
            List<Exception>? recovery = null;
            void Restore(Action action)
            {
                try { action(); }
                catch (Exception failure) when (failure is IOException or UnauthorizedAccessException or System.Security.SecurityException
                    or InvalidOperationException or Win32Exception)
                {
                    (recovery ??= []).Add(failure);
                }
            }

            Restore(restoreApps);
            Restore(restoreSystem);
            Restore(flush);
            if (broadcasting) Restore(broadcast);
            var phase = broadcasting ? "broadcast" : "registry write";
            if (recovery is null)
                throw new InvalidOperationException($"theme_change {phase} failed ({error.Message}); registry rolled back to {currentMode}. " +
                    $"Attempted target mode: {targetMode}.", error);
            recovery.Insert(0, error);
            throw new InvalidOperationException($"theme_change {phase} failed ({error.Message}); rollback could not be confirmed. " +
                $"Attempted target mode: {targetMode}. Manual recovery required.", new AggregateException(recovery));
        }
    }

    private static void BroadcastThemeChange()
    {
        if (SendMessageTimeout(HwndBroadcast, WmSettingChange, UIntPtr.Zero, "ImmersiveColorSet",
                SmtoAbortIfHung, 100, out _) == IntPtr.Zero)
            throw new InvalidOperationException(DescribeBroadcastFailure(Marshal.GetLastWin32Error()));
    }

    private static void RestoreRegistryValue(
        RegistryKey key,
        string valueName,
        RegistryValueSnapshot snapshot)
    {
        if (!snapshot.Exists)
        {
            key.DeleteValue(valueName, throwOnMissingValue: false);
            return;
        }

        key.SetValue(valueName, snapshot.Value!, snapshot.Kind!.Value);
    }

    private static string DescribeBroadcastFailure(int errorCode)
    {
        if (errorCode == 0)
        {
            return "SendMessageTimeout returned 0 without a Win32 error code";
        }

        return new Win32Exception(errorCode).Message;
    }
}
