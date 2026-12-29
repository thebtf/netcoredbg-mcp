using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal sealed partial class NativeSceneSessionBinding
{
    internal bool HasClipboardBackend => _bridgePath is not null;
    internal bool IsPackagedClipboardBackend => TryGetBridgePath(out var bridge) &&
        string.Equals(bridge, Path.Combine(AppContext.BaseDirectory, "bridge", "FlaUIBridge.exe"), StringComparison.OrdinalIgnoreCase);

    private long _attachedTextRoot;
    private JsonObject? _attachedTextWindow;

    internal async Task<JsonObject> ObserveAttachedTextAsync(DebugAdapter.NetCoreDbgSession.ProviderTextTargetLease target,
        string tool, JsonObject selector, Func<bool> current, CancellationToken token)
    {
        bool Live() => Volatile.Read(ref _disposed) == 0 && !token.IsCancellationRequested && target.IsCurrent && current();
        if (!OperatingSystem.IsWindows() || !Live()) return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
        var bridge = Path.Combine(AppContext.BaseDirectory, "bridge", "FlaUIBridge.exe");
        var fallback = _bridgePath is null ? NativeUiFallbackHelper.ResolveLaunch() : null;
        if (_bridgePath is null ? !fallback.HasValue : !TryGetBridgePath(out var configured) ||
            !StringComparer.OrdinalIgnoreCase.Equals(configured, bridge) || (File.GetAttributes(bridge) & FileAttributes.ReparsePoint) != 0 ||
            (File.GetAttributes(Path.GetDirectoryName(bridge)!) & FileAttributes.ReparsePoint) != 0)
            return NativeUiDiscoveryResult.Error("UI_DISCOVERY_UNAVAILABLE");
        try
        {
            using var process = System.Diagnostics.Process.GetProcessById(target.ProcessId);
            _ = process.SafeHandle;
            if (process.StartTime.ToFileTimeUtc() != target.CreationFileTime || !Live()) return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
            var hwnd = FlaUIBridge.Commands.NativeApplicationWindow.Resolve(process);
            if (hwnd == IntPtr.Zero || GetWindowThreadProcessId(hwnd, out var owner) == 0 || owner != (uint)target.ProcessId)
                return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_UNAVAILABLE");
            var original = Interlocked.CompareExchange(ref _attachedTextRoot, hwnd.ToInt64(), 0);
            if (original != 0 && original != hwnd.ToInt64()) return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
            bool StillBound() { process.Refresh(); return Live() && !process.HasExited && FlaUIBridge.Commands.NativeApplicationWindow.Resolve(process) == hwnd; }
            var root = Volatile.Read(ref _attachedTextWindow);
            if (root is null)
            {
                var initial = await _uiInvoke.ReadAttachedTextRootAsync(bridge, target, hwnd.ToInt64(), StillBound, token, fallback).ConfigureAwait(false);
                if ((string?)initial["kind"] != "window_state_primary" || initial["window"] is not JsonObject pin || !StillBound())
                    return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
                root = Interlocked.CompareExchange(ref _attachedTextWindow, pin, null) ?? pin;
            }
            var result = await _uiInvoke.ReadAttachedTextAsync(bridge, target, hwnd.ToInt64(), tool, selector, root, StillBound, token, fallback).ConfigureAwait(false);
            return StillBound() ? result : NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED");
        }
        catch (Exception e) when (e is ArgumentException or InvalidOperationException or System.ComponentModel.Win32Exception)
        { return NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_UNAVAILABLE"); }
    }

    private Task<JsonObject> ObserveLegacyDiscoveryCoreAsync(string tool, JsonObject arguments,
        JsonObject? selectedWindow, InitialStateRoot? initial, Func<bool> isSessionCurrent, CancellationToken cancellationToken, bool snapshot)
    {
        var helper = OperatingSystem.IsWindows() && _bridgePath is null ? NativeUiFallbackHelper.ResolveLaunch() : null;
        return ObserveBoundAsync(isSessionCurrent, cancellationToken, (bridge, target, hwnd, current) =>
        {
            var route = NativeUiFallbackDiscovery.SelectRoute(_bridgePath, bridge, OperatingSystem.IsWindows(), helper.HasValue);
            if (NativeUiDiscoveryContract.Text(route, "route") == NativeUiFallbackDiscovery.RouteRefused)
                return Task.FromResult(NativeUiDiscoveryResult.Error(NativeUiFallbackDiscovery.RefusedUnavailable));
            var root = selectedWindow;
            var textRead = tool is FlaUIBridge.Commands.NativeTextObservation.Extract or FlaUIBridge.Commands.NativeTextObservation.State;
            if (root is null && (textRead || _bridgePath is not null && tool is ("ui_get_window_tree" or "ui_focus")))
            {
                if (initial is null || !target.Equals(initial.Target) ||
                    !initial.Packaged && (string?)initial.Window["hwnd"] != hwnd.ToString(System.Globalization.CultureInfo.InvariantCulture)) return Task.FromResult(NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED"));
                root = initial.Window;
            }
            return _uiInvoke.ObserveLegacyAsync(bridge, target, hwnd, tool, arguments, root, current, cancellationToken, helper, snapshot);
        }, allowUnconfiguredBridge: helper.HasValue);
    }
}
