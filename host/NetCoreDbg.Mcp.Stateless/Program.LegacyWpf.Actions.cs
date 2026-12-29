using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private const string AcknowledgedUiAction = "The provider confirmed its response for the original target. Do not automatically retry.";
    private static readonly ConditionalWeakTable<CallToolResult, string> CompletedUiActions = new();

    private static CallToolResult RememberUiAction(CallToolResult result, string detail = AcknowledgedUiAction)
    {
        CompletedUiActions.Add(result, detail);
        return result;
    }

    private static string LegacyCancellationMessage(CallToolResult? result) =>
        result is not null && CompletedUiActions.TryGetValue(result, out var detail) ? detail : "Request cancelled";

    private sealed partial class DebugSessionRegistry
    {
        /// <summary>
        /// The released pattern and selection actions: <c>ui_toggle</c>, <c>ui_expand</c>,
        /// <c>ui_collapse</c>, <c>ui_set_value</c> and <c>ui_select_items</c>. They are not
        /// discovery tools — they change the application — and they are not
        /// <c>ui_invoke</c> either: each names its own released pattern.
        /// </summary>
        private static bool IsLegacyActionTool(string name) => name is
            NativeUiActionContract.ToolToggle or NativeUiActionContract.ToolExpand or
            NativeUiActionContract.ToolCollapse or NativeUiActionContract.ToolSetValue or
            NativeUiActionContract.ToolSelectItems or NativeUiActionContract.ToolRealize or NativeUiActionContract.ToolFileDialog;

        /// <summary>
        /// The released argument admission of one action. <c>ui_toggle</c> publishes five
        /// optional criteria and publishes nothing else; the automation-id actions publish
        /// exactly <c>automation_id</c> and require it, and <c>ui_set_value</c> publishes
        /// <c>automation_id</c> and its required numeric <c>value</c>. A key outside the
        /// published schema, a mistyped value or an empty required id is refused here,
        /// before a backend or a bound session is consulted.
        /// </summary>
        private static bool ValidLegacyActionArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (!NativeUiActionContract.TryParseKind(ActionKindName(name), out var kind))
                return false;
            if (!NativeUiActionContract.TryReadPublicSelector(kind, JsonSerializer.SerializeToNode(args)!.AsObject(),
                    out var request))
                return false;
            // ui_expand / ui_collapse require a non-empty automation_id; TryReadSelector
            // enforces the key set, and this is the released "automation_id is required".
            // ui_select_items names its container the same way, which TryReadSelector also
            // enforces, so neither needs the extra id check here.
            return kind is UiActionKind.Toggle or UiActionKind.SetValue or UiActionKind.SelectItems or UiActionKind.Realize or UiActionKind.FileDialog ||
                args.TryGetValue("automation_id", out var id) && id.ValueKind == JsonValueKind.String &&
                !string.IsNullOrWhiteSpace(id.GetString());
        }

        private static string ActionKindName(string name) => name switch
        {
            NativeUiActionContract.ToolToggle => "toggle",
            NativeUiActionContract.ToolExpand => "expand",
            NativeUiActionContract.ToolSetValue => "set_value",
            NativeUiActionContract.ToolSelectItems => "select_items",
            NativeUiActionContract.ToolRealize => "realize_virtualized_item",
            NativeUiActionContract.ToolFileDialog => "file_dialog",
            _ => "collapse",
        };

        /// <summary>
        /// The released refusals that happen before a backend is touched. <c>ui_expand</c>
        /// and <c>ui_collapse</c> raise <c>automation_id is required</c> for an empty id,
        /// and a <c>ui_toggle</c> that names no criterion is that profile's own refusal.
        /// The bridge-less profile refuses an XPath toggle with its released text; the
        /// bridge profile publishes XPath, so its own resolution answers that call.
        /// </summary>
        private static CallToolResult? LegacyActionInputResult(string name, Dictionary<string, JsonElement> args,
            string state, bool bridgeRoute, bool desktopAvailable)
        {
            if (!NativeUiActionContract.TryParseKind(ActionKindName(name), out var kind))
                return LegacyError("The action is not one of the released pattern actions.", state);

            if (!NativeUiActionContract.TryReadPublicSelector(kind,
                    JsonSerializer.SerializeToNode(args)!.AsObject(), out var request))
                return LegacyError("The action selector is invalid.", state);

            if (kind == UiActionKind.FileDialog)
            {
                if (desktopAvailable || !IsAbsolutePosixFilePath(request.DialogPath!))
                {
                    if (NativeUiActionContract.FileDialogInputError(request) is { } error)
                        return LegacyError(error, state, FileDialogNotDispatched());
                }
                else if (string.IsNullOrWhiteSpace(request.AcceptButton))
                    return LegacyError("accept_button is required", state, FileDialogNotDispatched());
                return !desktopAvailable || bridgeRoute ? null :
                    LegacyError("The packaged provider is required for an owned file dialog.", state, FileDialogNotDispatched());
            }

            if (kind == UiActionKind.Realize)
            {
                if (NativeUiActionContract.RealizationInputError(request) is { } error)
                    return LegacyError(error, state);
                return !desktopAvailable || bridgeRoute ? null : LegacyError(NativeUiActionContract.RealizationUnsupportedReason, state);
            }

            if (kind == UiActionKind.SelectItems && bridgeRoute && NativeUiActionContract.CanonicalSelectionMode(request.Mode) is null)
                return LegacyError(NativeUiActionContract.BridgeRaisedPrefix + "Unknown multi_select mode. Use 'replace' or 'add'.", state);
            if (kind != UiActionKind.Toggle)
            {
                return string.IsNullOrWhiteSpace(request.AutomationId)
                    ? LegacyError("automation_id is required", state)
                    : null;
            }

            if (desktopAvailable && !bridgeRoute && !string.IsNullOrEmpty(request.XPath))
                return LegacyError(NativeUiActionContract.FallbackXPathToggleReason, state);
            if (!NativeUiActionContract.HasCriterion(request))
            {
                return LegacyError(
                    bridgeRoute ? NativeUiActionContract.NotFoundText(null, null, null, null)
                        : NativeUiActionContract.EmptyCriteriaReason,
                    state);
            }

            return null;
        }

        /// <summary>
        /// Runs one released pattern action on the bound target and translates the
        /// transport's status into the released envelope:
        ///
        /// <list type="bullet">
        /// <item><c>succeeded</c> — the released data envelope;</item>
        /// <item><c>blocked</c> — the released <c>BLOCKED</c> selector payload as data, so
        /// the action did not run and no retry guidance is invented;</item>
        /// <item><c>failed</c> / <c>unsupported</c> — the released error text, raised by the
        /// profile that produced it, with the bridge profile's own client prefix;</item>
        /// <item><c>refused</c> — a pre-dispatch refusal, never an outcome claim;</item>
        /// <item><c>unknown</c> — the released "do not retry automatically" uncertainty.</item>
        /// </list>
        /// </summary>
        private async Task<CallToolResult> CallLegacyActionAsync(string name, Dictionary<string, JsonElement> args,
            string state, NativeSceneSessionBinding binding, Func<bool> current, bool bridgeRoute, JsonObject? selectedWindow,
            CancellationToken cancellationToken, CancellationToken deadline)
        {
            if (!NativeUiActionContract.TryParseKind(ActionKindName(name), out var kind) ||
                !NativeUiActionContract.TryReadPublicSelector(kind, JsonSerializer.SerializeToNode(args)!.AsObject(),
                    out var request))
                return LegacyError("The action selector is invalid.", state);

            var result = await binding.ActAsync(kind, request, current, cancellationToken, selectedWindow).ConfigureAwait(false);
            if (LegacyActionCompletionIssue(kind, result, current(), state, deadline.IsCancellationRequested) is { } issue) return issue;

            switch (NativeUiActionContract.ReadStatus(result))
            {
                case "succeeded" when result["result"] is JsonObject data:
                    return RememberUiAction(LegacyResponse(data.DeepClone(), state));
                case "blocked" when result["result"] is JsonObject blocked:
                    // The released wrapper reports the requested and resolved identities,
                    // and keeps the backend's own answer under backend_result. A call that
                    // requested no automation_id has no such wrapper in the release.
                    return LegacyResponse(
                        string.IsNullOrEmpty(request.AutomationId)
                            ? blocked.DeepClone()
                            : NativeUiActionContract.BlockedEnvelope(request, blocked),
                        state);
                case "failed":
                    return LegacyError(RaisedText(result, bridgeRoute), state);
                default:
                    return kind == UiActionKind.FileDialog
                        ? LegacyError(RefusalText(result), state, FileDialogNotDispatched())
                        : LegacyError(RefusalText(result), state);
            }
        }

        /// <summary>
        /// The released text of a raised backend failure. The bridge profile surfaces a
        /// raise as <c>FlaUI bridge error: Internal error: {message}</c>, exactly as the
        /// released client does; the bridge-less profile reports the raise itself.
        /// </summary>
        private static string RaisedText(JsonObject result, bool bridgeRoute)
        {
            var message = NativeUiActionContract.ReadMessage(result) ?? "The action could not be completed.";
            return bridgeRoute ? NativeUiActionContract.BridgeRaisedPrefix + message : message;
        }

        private static CallToolResult? LegacyActionCompletionIssue(UiActionKind kind, JsonObject result, bool current, string state, bool deadlineExpired)
        {
            var status = NativeUiActionContract.ReadStatus(result);
            var code = NativeUiActionContract.ReadCode(result);
            var interrupted = status == "refused" && code is "UI_ACTION_TIMEOUT" or "UI_ACTION_CANCELLED";
            var held = code == NativeUiActionContract.RefusedCleanupUnconfirmed;
            var cleanup = held || result["cleanupUnconfirmed"]?.GetValue<bool>() == true;
            if (current && !cleanup && status != "unknown" && !interrupted) return null;
            var detail = status switch
            {
                "unknown" when NativeUiActionContract.IsGridGesture(kind) => UnknownGridGestureText(result["result"] as JsonObject),
                "unknown" => UnknownActionText(kind),
                "succeeded" => AcknowledgedUiAction,
                "blocked" when NativeUiActionContract.IsGridGesture(kind) && result["result"] is JsonObject gridReceipt =>
                    BlockedGridGestureText(gridReceipt),
                "refused" when interrupted => NativeUiActionRefusals.Describe(deadlineExpired ? "UI_ACTION_TIMEOUT" : code),
                "blocked" or "refused" => "This request was refused without applying the action.",
                "failed" => "The provider reported a failure on the original request. Do not automatically retry.",
                _ => UnknownActionText(kind),
            };
            if (!current && !interrupted) detail += " The original session is no longer current.";
            if (cleanup) detail += " Owned helper cleanup is unconfirmed; new helpers remain blocked.";
            var responseState = current ? state : "unknown";
            var response = current && status == "succeeded" && result["result"] is JsonObject currentData
                ? LegacyUncertainError(detail, responseState, currentData)
                : NativeUiActionContract.IsGridGesture(kind) && result["result"] is JsonObject gridData
                    ? LegacyUncertainError(detail, responseState, current ? gridData : NativeUiGridContract.EffectReceipt(gridData))
                    : kind == UiActionKind.FileDialog
                        ? LegacyUncertainError(detail, responseState, FileDialogReceipt(result, status))
                        : LegacyUncertainError(detail, responseState);
            return status is "unknown" or "succeeded" ? RememberUiAction(response, detail) : response;
        }

        private static object FileDialogNotDispatched() => new { input_status = "not_dispatched", application_outcome = "not_attempted" };

        private static object FileDialogReceipt(JsonObject result, string? status)
        {
            if (status is "refused" or "blocked") return FileDialogNotDispatched();
            if (status != "succeeded" || result["result"] is not JsonObject data)
                return new { input_status = "unknown", application_outcome = "unconfirmed" };

            // Keep the correlated acknowledgment but withhold the path and full receipt.
            var receipt = new JsonObject { ["input_status"] = "acknowledged", ["application_outcome"] = "unconfirmed" };
            CopyStage("readback_confirmed");
            CopyStage("submit_invocation_returned");
            return receipt;

            void CopyStage(string stage)
            {
                if (data[stage] is JsonValue flag && flag.TryGetValue<bool>(out var value)) receipt[stage] = value;
            }
        }

        private static string RefusalText(JsonObject result) =>
            NativeUiActionRefusals.Describe(NativeUiActionContract.ReadCode(result));

        private static string BlockedGridGestureText(JsonObject receipt)
        {
            if (receipt["cursor_moved"]?.GetValue<bool>() == true || receipt["cursor_effect_unconfirmed"]?.GetValue<bool>() == true ||
                receipt["foreground_activation_requested"]?.GetValue<bool>() == true)
                return "No row gesture buttons were dispatched. See the foreground, cursor, or viewport receipt before retrying.";
            return receipt["ensure_visible_result"] is JsonObject
                ? "The row gesture was skipped. See the viewport receipt before retrying."
                : "This request was refused without applying the action.";
        }

        private static string UnknownGridGestureText(JsonObject? receipt)
        {
            if (receipt?["viewport_effect_unconfirmed"]?.GetValue<bool>() == true)
                return "The grid viewport may have moved. The row gesture was skipped. Do not automatically retry.";
            if (receipt?["action_skipped"]?.GetValue<bool>() == true)
                return "The grid reveal was confirmed, but the row gesture was skipped. See the viewport receipt before retrying.";
            return "The grid row pointer gesture may have been delivered. Do not automatically retry. Inspect the original grid.";
        }

        private static string UnknownActionText(UiActionKind kind) => kind switch
        {
            UiActionKind.Invoke => "InvokePattern may have run. Do not automatically retry. Inspect the application state.",
            UiActionKind.Toggle =>
                "TogglePattern may have run. Its result was not confirmed; do not automatically retry. " +
                "Inspect the application and debugger state.",
            UiActionKind.Expand =>
                "ExpandCollapsePattern.Expand may have run. Its result was not confirmed; do not automatically " +
                "retry. Inspect the application and debugger state.",
            UiActionKind.SetValue =>
                "RangeValuePattern.SetValue may have run. Its result was not confirmed; do not automatically " +
                "retry. Inspect the application and debugger state.",
            UiActionKind.GridVisibility =>
                "The grid viewport may have moved. The requested row was not confirmed; inspect the original grid before retrying.",
            UiActionKind.GridRange or UiActionKind.GridSingle =>
                "The grid selection may have changed. Its exact result was not confirmed; do not automatically retry. " +
                "Inspect the original grid.",
            UiActionKind.FileDialog =>
                "The filename write or accept invocation may have run. The result was not confirmed; do not automatically retry. " +
                "Inspect the original dialog and application state.",
            UiActionKind.Realize =>
                "VirtualizedItemPattern.Realize may have run. Its result was not confirmed; do not automatically retry. " +
                "Inspect the application and debugger state.",
            UiActionKind.SelectItems =>
                "The list selection action may have run. Its result was not confirmed; do not automatically retry. " +
                "Inspect the application and debugger state.",
            _ =>
                "ExpandCollapsePattern.Collapse may have run. Its result was not confirmed; do not automatically " +
                "retry. Inspect the application and debugger state.",
        };
    }
}

/// <summary>
/// The released sentence for one pre-dispatch action refusal. Kept apart from the routing
/// so the wording can be checked without a session.
/// </summary>
internal static class NativeUiActionRefusals
{
    internal static string Describe(string? code) => code switch
    {
        "DEBUG_SESSION_NOT_FOUND" => "The debug session is unavailable or retired.",
        "UI_ACTION_TARGET_UNAVAILABLE" => "The bound debuggee process or main window cannot be established.",
        "UI_ACTION_TARGET_CHANGED" =>
            "The session, process, main window, or the element resolved for this action changed before dispatch.",
        "UI_ACTION_NOT_FOUND" => "No element matches the requested selector in the bound window.",
        "UI_ACTION_AMBIGUOUS" => "More than one element matches the requested selector in the bound window.",
        "UI_ACTION_SELECTION_UNREADABLE" => "The complete bounded selector or element identity could not be read.",
        "UI_ACTION_PATTERN_UNSUPPORTED" =>
            "The resolved element does not expose the pattern this action needs; no input fallback is used.",
        "UI_ACTION_UNSUPPORTED" => "FlaUI bridge required for ExpandCollapsePattern",
        "UI_ACTION_TIMEOUT" => "The UI action timed out before dispatch.",
        "UI_ACTION_CANCELLED" => "The UI action was cancelled before dispatch.",
        "UI_ACTION_UNAVAILABLE" => "The local UI helper is unavailable before dispatch.",
        "UI_ACTION_BUSY" => "Another native UI operation is already active in this session.",
        "UI_ACTION_CLEANUP_UNCONFIRMED" =>
            "Owned helper cleanup was not confirmed; new UI helpers remain blocked until cleanup is resolved.",
        "INVALID_TOOL_ARGUMENTS" => "The action request is invalid.",
        "UI_ACTION_REQUEST_TOO_LARGE" =>
            "The complete action request exceeds the 8192-byte route limit; it was refused before dispatch.",
        _ => "The action could not be dispatched.",
    };
}
