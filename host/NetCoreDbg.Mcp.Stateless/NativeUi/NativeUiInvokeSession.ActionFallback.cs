using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

// The bridge-less action exchange over the shared helper slot: prepare, authorize, commit.
internal sealed partial class NativeUiInvokeSession
{
    internal Task<JsonObject> ActNativeAsync(
        NativeUiHelperLaunch launch, NativeSceneTargetIdentity target, long hwnd, UiActionKind kind,
        UiActionRequest selector, Func<bool> authorizeDispatch, CancellationToken cancellationToken, JsonObject? selectedWindow = null)
    {
        var request = new JsonObject
        {
            ["operation"] = NativeUiActionContract.OperationPrepare,
            ["action"] = NativeUiActionContract.Name(kind),
            ["processId"] = target.ProcessId,
            ["processIdentity"] = target.ProcessIdentity,
            ["hwnd"] = hwnd,
            ["selector"] = NativeUiActionContract.BridgeSelector(selector),
        };
        if (selectedWindow is not null) request["selectedWindow"] = selectedWindow.DeepClone();
        if (!NativeUiInvokeBridgeClient.IsRequestWithinBounds(request))
        {
            return Task.FromResult(NativeUiActionTransport.Refused(NativeUiActionContract.RefusedInvalidArguments));
        }

        return RunAsync(string.Empty, target, hwnd, request, observation: false, authorizeDispatch, cancellationToken,
            fallback: launch, action: true);
    }
}
