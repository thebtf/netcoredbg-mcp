using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

internal sealed partial class NativeSceneSessionBinding
{
    private sealed record PatternRoot(NativeSceneTargetIdentity Target, long Handle, int[]? RuntimeId);
    private PatternRoot? _primaryPatternRoot;
    private PatternRoot? _originalFileDialogOwner;

    private PatternRoot RememberFileDialogOwner(NativeSceneTargetIdentity target, long hwnd)
    {
        // Reserve the OS anchor before UIA can fail or return a different primary window.
        if (Volatile.Read(ref _originalFileDialogOwner) is { } original) return original;
        var observed = new PatternRoot(target, hwnd, null);
        return Interlocked.CompareExchange(ref _originalFileDialogOwner, observed, null) ?? observed;
    }

    private void CorroborateFileDialogOwner(PatternRoot owner, NativeSceneTargetIdentity target, long hwnd, JsonObject result)
    {
        if (owner.RuntimeId is null && owner.Handle == hwnd && owner.Target.Equals(target) &&
            NativeUiDiscoveryContract.Text(result, "kind") is "ui_window_tree" or "window_state_primary" &&
            result["window"] is JsonObject window &&
            NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var actual, out var runtimeId) && actual == hwnd)
            Interlocked.CompareExchange(ref _originalFileDialogOwner, owner with { RuntimeId = runtimeId }, owner);
    }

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

        if (kind is UiActionKind.Realize or UiActionKind.FileDialog || NativeUiActionContract.IsGridAction(kind))
            return Task.FromResult(NativeUiActionTransport.Refused(NativeUiActionContract.RefusedUnavailable));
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
        return NativeUiDiscoveryContract.Text(read, "kind") == "ui_window_tree" && read["window"] is JsonObject window &&
            NativeUiFallbackDiscovery.TryReadWindowIdentity(window, out var hwnd, out ids) && hwnd == independentlyObservedMain;
    }

    private async Task<JsonObject> ActOnOriginalRootAsync(string bridgePath, NativeSceneTargetIdentity target,
        UiActionKind kind, UiActionRequest selector, JsonObject? selectedWindow, Func<bool> sameSession, CancellationToken token)
    {
        var root = kind == UiActionKind.FileDialog
            ? await GetFileDialogOwnerAsync(target, sameSession, token).ConfigureAwait(false)
            : Volatile.Read(ref _primaryPatternRoot);
        if (root is null && kind != UiActionKind.FileDialog)
        {
            // A caller's selector/window is never an authority source. Observe the bound HWND itself.
            if (!TryGetBoundWindowHandle(out var hwnd)) return NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE");
            bool SameRoot() => sameSession() && TryGetBoundWindowHandle(out var currentHwnd) && currentHwnd == hwnd;
            var read = await ObserveWindowTreeAsync(0, 1, SameRoot, token).ConfigureAwait(false);
            if (!SameRoot() || !TryInitialPatternRoot(read, hwnd, out var ids))
                return NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE");
            var observed = new PatternRoot(target, hwnd, ids);
            root = Interlocked.CompareExchange(ref _primaryPatternRoot, observed, null) ?? observed;
            if (root.Handle != hwnd || !root.RuntimeId.AsSpan().SequenceEqual(ids))
                return NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED");
        }
        JsonObject RefuseRoot(string stage, string code)
        {
            if (kind == UiActionKind.FileDialog) NativeUiInvokeBridgeClient.TraceFileDialogRefusal(stage);
            return NativeUiActionTransport.Refused(code);
        }

        if (root is null) return RefuseRoot("pre-helper-owner-missing", "UI_ACTION_TARGET_UNAVAILABLE");
        bool Current() => PatternOwnerCurrent(root, target, sameSession);
        if (!Current()) return RefuseRoot("pre-helper-owner-authorization", "UI_ACTION_TARGET_CHANGED");
        if (root.RuntimeId is not { } runtimeId) return RefuseRoot("pre-helper-owner-runtime-id", "UI_ACTION_TARGET_UNAVAILABLE");
        if (NativeUiActionContract.IsGridAction(kind) && selectedWindow is not null)
        {
            if (!NativeUiFallbackDiscovery.TryReadWindowIdentity(selectedWindow, out var selectedHwnd, out var selectedId))
                return NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED");
            bool SelectedCurrent() => Current() && GetWindowThreadProcessId(new IntPtr(selectedHwnd), out var owner) != 0 &&
                owner == (uint)target.ProcessId;
            if (!SelectedCurrent()) return NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED");
            return await _uiInvoke.ActAsync(bridgePath, target, selectedHwnd, selectedId, kind, selector, SelectedCurrent, token,
                root.Handle, root.RuntimeId)
                .ConfigureAwait(false);
        }
        JsonObject? selectedDialog = null;
        if (!NativeUiFallbackDiscovery.SelectedWindowHolds(selectedWindow, root.Handle, runtimeId))
        {
            if (kind != UiActionKind.FileDialog || selectedWindow is null ||
                !NativeUiFallbackDiscovery.TryReadWindowIdentity(selectedWindow, out var selectedHwnd, out _) ||
                selectedHwnd == root.Handle)
                return RefuseRoot("pre-helper-selected-window", "UI_ACTION_TARGET_CHANGED");
            selectedDialog = selectedWindow;
        }
        return await _uiInvoke.ActAsync(bridgePath, target, root.Handle, runtimeId, kind, selector, Current, token,
            selectedDialog: selectedDialog).ConfigureAwait(false);
    }

    private async Task<PatternRoot?> GetFileDialogOwnerAsync(NativeSceneTargetIdentity target, Func<bool> sameSession, CancellationToken token)
    {
        var root = Volatile.Read(ref _originalFileDialogOwner);
        if (root is not null && (root.RuntimeId is not null || !PatternOwnerCurrent(root, target, sameSession))) return root;

        bool ObserveOriginal() => sameSession() &&
            (root is null || TryGetBoundWindowHandle(out var main) && main == root.Handle);
        await ObserveWindowTreeAsync(0, 1, ObserveOriginal, token).ConfigureAwait(false);
        return Volatile.Read(ref _originalFileDialogOwner);
    }

    private static bool PatternOwnerCurrent(PatternRoot root, NativeSceneTargetIdentity target, Func<bool> sameSession) =>
        sameSession() && root.Target.Equals(target) &&
        GetWindowThreadProcessId(new IntPtr(root.Handle), out var pid) != 0 && pid == (uint)target.ProcessId;
}
