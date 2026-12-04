using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal sealed partial class NativeSceneSessionBinding
{
    private sealed record PatternRoot(NativeSceneTargetIdentity Target, long Handle, int[] RuntimeId);
    private PatternRoot? _primaryPatternRoot;

    internal Task<JsonObject> ActAsync(UiActionKind kind, UiActionRequest selector, Func<bool> isSessionCurrent,
        CancellationToken cancellationToken, JsonObject? selectedWindow = null, int[]? observedElement = null)
    {
        if (Volatile.Read(ref _disposed) != 0 || !isSessionCurrent())
            return Task.FromResult(NativeUiActionTransport.Refused("DEBUG_SESSION_NOT_FOUND"));
        if (!OperatingSystem.IsWindows())
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_UNAVAILABLE"));
        if (_session is not { } session || !session.TryGetNativeUiInvokeTargetIdentity(out var target))
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE"));

        bool SameSession() => Volatile.Read(ref _disposed) == 0 && isSessionCurrent() &&
            session.TryGetNativeUiInvokeTargetIdentity(out var current) && target.Equals(current);
        if (TryGetBridgePath(out var bridgePath))
            return kind == UiActionKind.Invoke ? Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED")) :
                ActOnOriginalRootAsync(bridgePath, target, kind, selector, selectedWindow, SameSession, cancellationToken);

        if (!TryGetBoundWindowHandle(out var hwnd))
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE"));
        bool Current() => SameSession() && TryGetBoundWindowHandle(out var currentHwnd) && currentHwnd == hwnd;
        var helper = NativeUiFallbackAction.ResolveLaunch();
        var route = NativeUiFallbackDiscovery.SelectRoute(_bridgePath, bridgePath, OperatingSystem.IsWindows(), helper.HasValue);
        if (NativeUiDiscoveryContract.Text(route, "route") != NativeUiFallbackDiscovery.RouteFallback || helper is not { } launch)
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_UNAVAILABLE"));
        if (kind == UiActionKind.SelectItems)
            return Task.FromResult(Current() ? NativeUiActionContract.UnbridgedSelection(selector)
                : NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE"));
        return _uiInvoke.ActNativeAsync(launch, target, hwnd, kind, selector, Current, cancellationToken, selectedWindow, observedElement);
    }

    internal static bool TryInitialPatternRoot(JsonObject read, long independentlyObservedMain, out int[] ids)
    {
        ids = [];
        return read["kind"]?.GetValue<string>() == "legacy_discovery" && read["data"] is JsonObject inventory &&
            inventory["count"] is JsonValue count && count.TryGetValue<int>(out var n) && n == 1 &&
            inventory["windows"] is JsonArray { Count: 1 } && read["window"] is JsonObject window &&
            NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var hwnd, out ids) && hwnd == independentlyObservedMain;
    }

    private async Task<JsonObject> ActOnOriginalRootAsync(string bridgePath, NativeSceneTargetIdentity target,
        UiActionKind kind, UiActionRequest selector, JsonObject? selectedWindow, Func<bool> sameSession, CancellationToken token)
    {
        var root = Volatile.Read(ref _primaryPatternRoot);
        if (root is null)
        {
            // A caller's selector/window is never an authority source. Observe the initial main window independently.
            var initial = await BindInitialStateRootAsync(sameSession, token).ConfigureAwait(false);
            if (initial is null || !initial.Target.Equals(target)) return NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE");
            var read = await ObserveLegacyDiscoveryAsync("ui_get_window_tree", new JsonObject { ["max_depth"] = 0, ["max_children"] = 1 },
                null, initial, sameSession, token).ConfigureAwait(false);
            if (!sameSession() || !TryGetBoundWindowHandle(out var hwnd) || !TryInitialPatternRoot(read, hwnd, out var ids))
                return NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE");
            var observed = new PatternRoot(target, hwnd, ids);
            root = Interlocked.CompareExchange(ref _primaryPatternRoot, observed, null) ?? observed;
            if (root.Handle != hwnd || !root.RuntimeId.AsSpan().SequenceEqual(ids))
                return NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED");
        }
        bool Current() => sameSession() && root.Target.Equals(target) &&
            GetWindowThreadProcessId(new IntPtr(root.Handle), out var pid) != 0 && pid == (uint)target.ProcessId;
        if (!Current() || !NativeUiFallbackDiscovery.SelectedWindowHolds(selectedWindow, root.Handle, root.RuntimeId))
            return NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED");
        return await _uiInvoke.ActAsync(bridgePath, target, root.Handle, root.RuntimeId, kind, selector, Current, token).ConfigureAwait(false);
    }
}
