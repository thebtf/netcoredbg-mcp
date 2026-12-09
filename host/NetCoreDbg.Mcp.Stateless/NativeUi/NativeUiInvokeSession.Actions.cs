using System.Globalization;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

// The session slot for one pattern action. It reuses the shared one-shot UI helper slot,
// the same owned-process launch, drains and cleanup accounting as the invoke route, and
// only the mode and the request shape differ.
internal sealed partial class NativeUiInvokeSession
{
    internal Task<JsonObject> ActAsync(
        string bridgePath, NativeSceneTargetIdentity target, long hwnd, int[] rootRuntimeId, UiActionKind kind,
        UiActionRequest selector, Func<bool> authorizeDispatch, CancellationToken cancellationToken,
        long anchorHwnd = 0, int[]? anchorRuntimeId = null, JsonObject? selectedDialog = null)
    {
        var request = TargetRequest(NativeUiActionContract.OperationPrepare, target, hwnd);
        request["action"] = NativeUiActionContract.Name(kind);
        request["selector"] = NativeUiActionContract.BridgeSelector(selector);
        request["expectedTarget"] = new JsonObject
        {
            ["processIdentity"] = target.ProcessIdentity,
            ["hwnd"] = hwnd.ToString(CultureInfo.InvariantCulture),
            ["rootRuntimeId"] = new JsonArray(rootRuntimeId.Select(i => (JsonNode)JsonValue.Create(i)!).ToArray()),
        };
        if (NativeUiActionContract.IsGridGesture(kind))
        {
            request["expectedTarget"]!["anchorHwnd"] = (anchorHwnd == 0 ? hwnd : anchorHwnd).ToString(CultureInfo.InvariantCulture);
            request["expectedTarget"]!["anchorRuntimeId"] = new JsonArray(
                (anchorRuntimeId ?? rootRuntimeId).Select(i => (JsonNode)JsonValue.Create(i)!).ToArray());
        }
        if (selectedDialog is not null)
            request["expectedTarget"]!["selectedDialog"] = selectedDialog.DeepClone();
        // The bound covers the whole serialized request: the fixed nonce and correlation
        // fields, the path's JSON escaping, and the selected dialog identity. A file-dialog
        // request that exceeds it is well formed, so the refusal names its size.
        if (!NativeUiInvokeBridgeClient.IsRequestWithinBounds(request))
            return Task.FromResult(NativeUiActionTransport.Refused(kind == UiActionKind.FileDialog
                ? NativeUiActionContract.RefusedRequestTooLarge
                : NativeUiActionContract.RefusedInvalidArguments));
        return RunAsync(bridgePath, target, hwnd, request, observation: false, authorizeDispatch, cancellationToken,
            action: true, callerOwnsDeadline: selector.GridRequest is { } grid && NativeUiGridContract.RowActionBudget(grid).HasValue);
    }
}
