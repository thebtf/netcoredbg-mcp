using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal sealed partial class NativeSceneSessionBinding
{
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
            if (tool is "ui_get_window_tree" or "ui_focus" && root is null && _bridgePath is not null)
            {
                if (initial is null || !target.Equals(initial.Target) ||
                    !initial.Packaged && (string?)initial.Window["hwnd"] != hwnd.ToString(System.Globalization.CultureInfo.InvariantCulture)) return Task.FromResult(NativeUiDiscoveryResult.Error("UI_DISCOVERY_TARGET_CHANGED"));
                root = initial.Window;
            }
            return _uiInvoke.ObserveLegacyAsync(bridge, target, hwnd, tool, arguments, root, current, cancellationToken, helper, snapshot);
        }, allowUnconfiguredBridge: helper.HasValue);
    }
}
