using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless.NativeScene;

// The binding surface for one pattern action. It is the invoke surface's sibling: the same
// bound-target checks, the same separately revoked authority, and the same one-shot helper
// slot. The two routes differ by installation, exactly as the release's two backends do:
//
//   bridge present → the bridge performs the action on its own selected root;
//   bridge absent  → the packaged bridge-less helper performs a toggle through
//                    IUIAutomationTogglePattern and answers the released ExpandCollapse
//                    refusal, which that profile does not implement.
//
// A configured but unusable bridge never falls through to the bridge-less route: that
// would report a broken primary installation as a working action.
internal sealed partial class NativeSceneSessionBinding
{
    /// <summary>
    /// Runs one released pattern action against the bound target. The arguments have
    /// already been admitted; this method decides the route, prepares, asks the caller to
    /// authorize the single dispatch, and returns the transport's own status payload:
    /// <c>succeeded</c> with the released data, <c>blocked</c> with the released selector
    /// payload, <c>failed</c> or <c>unsupported</c> with the released text, a pre-dispatch
    /// <c>refused</c> with a code, or <c>unknown</c>.
    /// </summary>
    internal Task<JsonObject> ActAsync(
        UiActionKind kind, UiActionRequest selector, Func<bool> isSessionCurrent, CancellationToken cancellationToken,
        JsonObject? selectedWindow = null, int[]? observedElement = null)
    {
        if (Volatile.Read(ref _disposed) != 0 || !isSessionCurrent())
            return Task.FromResult(NativeUiActionTransport.Refused("DEBUG_SESSION_NOT_FOUND"));
        if (!OperatingSystem.IsWindows())
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_UNAVAILABLE"));
        if (_session is not { } session || !session.TryGetNativeUiInvokeTargetIdentity(out var target) ||
            !TryGetBoundWindowHandle(out var hwnd))
        {
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE"));
        }

        bool Current() => Volatile.Read(ref _disposed) == 0 && isSessionCurrent() &&
            session.TryGetNativeUiInvokeTargetIdentity(out var current) && target.Equals(current) &&
            TryGetBoundWindowHandle(out var currentHwnd) && currentHwnd == hwnd;

        if (TryGetBridgePath(out var bridgePath))
            return kind == UiActionKind.Invoke
                ? Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_TARGET_CHANGED"))
                : _uiInvoke.ActAsync(bridgePath, target, hwnd, kind, selector, Current, cancellationToken);

        var helper = NativeUiFallbackAction.ResolveLaunch();
        var route = NativeUiFallbackDiscovery.SelectRoute(_bridgePath, bridgePath, OperatingSystem.IsWindows(),
            helper.HasValue);
        if (NativeUiDiscoveryContract.Text(route, "route") != NativeUiFallbackDiscovery.RouteFallback ||
            helper is not { } launch)
        {
            return Task.FromResult(NativeUiActionTransport.Refused("UI_ACTION_UNAVAILABLE"));
        }

        if (kind == UiActionKind.SelectItems)
            return Task.FromResult(Current() ? NativeUiActionContract.UnbridgedSelection(selector)
                : NativeUiActionTransport.Refused("UI_ACTION_TARGET_UNAVAILABLE"));

        return _uiInvoke.ActNativeAsync(launch, target, hwnd, kind, selector, Current, cancellationToken, selectedWindow, observedElement);
    }
}
