using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private static bool ValidLegacyGridArguments(Dictionary<string, JsonElement> args) =>
            args.ContainsKey("action") && args.All(pair =>
                NativeUiGridContract.ValidArgument(pair.Key, pair.Value, static value => JsonIntegerInput.TryRead(value, out _)));

        private static CallToolResult? AdmitLegacyGrid(Dictionary<string, JsonElement> args, string state, out JsonObject? observation)
        {
            observation = null;
            var arguments = JsonSerializer.SerializeToNode(args)!.AsObject();
            var action = args["action"].GetString()!;
            var start = GridIndex(args, "start_index");
            var end = GridIndex(args, "end_index");
            var rowIndex = GridIndex(args, "row_index");
            if (NativeUiGridContract.Refusal(action, arguments, start, end, rowIndex) is { } refusal)
                return LegacyResponse(refusal, state);
            if (arguments["identity"] is JsonObject identity)
                arguments["identity"] = NormalizeGridIdentity(identity);
            observation = NativeUiGridContract.Observation(action, arguments, start, end, rowIndex,
                GridIndex(args, "max_scrolls"), GridIndex(args, "scroll_settle_ms"));
            return null;
        }

        private static JsonObject NormalizeGridIdentity(JsonObject identity)
        {
            var normalized = new JsonObject();
            if (identity["column"] is { } column && LegacyRuntimeSmokeV2.Truth(column))
                normalized["column"] = LegacyRuntimeSmokeV2.PyString(column);
            var columns = identity["columns"];
            if (columns is JsonArray values)
            {
                var names = new JsonArray();
                foreach (var item in values)
                    if (LegacyRuntimeSmokeV2.Truth(item)) names.Add(LegacyRuntimeSmokeV2.PyString(item));
                normalized["columns"] = names;
            }
            else if (LegacyRuntimeSmokeV2.Truth(columns))
                normalized["columns"] = LegacyRuntimeSmokeV2.PyString(columns);
            return normalized;
        }

        private static long? GridIndex(Dictionary<string, JsonElement> args, string key) =>
            args.TryGetValue(key, out var input) && JsonIntegerInput.TryRead(input, out var index) ? index : null;

        private static async Task<CallToolResult> CallLegacyGridAsync(JsonObject observation, string action, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, bool stealth, Func<bool> current, CancellationToken token, CancellationToken deadline)
        {
            var write = NativeUiGridContract.TryGetWriteKind(observation, out var kind);
            if (write && NativeUiActionContract.IsGridGesture(kind) && stealth)
            {
                var gesture = kind switch
                {
                    UiActionKind.GridRightClick => "right click", UiActionKind.GridDoubleClick => "double click", _ => "click",
                };
                return LegacyResponse(NativeUiGridContract.Project(new JsonObject
                {
                    ["status"] = "BLOCKED", ["reason"] = $"grid row {gesture} requires foreground mouse input",
                    ["requested"] = new JsonObject { ["mode"] = "stealth" },
                    ["accepted"] = new JsonObject { ["mode"] = "non-stealth FlaUI bridge" },
                    ["next_step"] = "Disable stealth mode or use a non-coordinate UIA action.",
                    ["action_skipped"] = true,
                }, action), state);
            }
            if (!binding.ActionsUseConfiguredBridge)
                return LegacyError("The owned Grid read requires a configured provider.", state);
            if (scope.Window is null) await BindInitialWindowOnceAsync(scope, binding, current, token).ConfigureAwait(false);
            if (!current() || (scope.Window ?? scope.InitialStateWindow?.Window) is not { } selected)
                return LegacyError("The selected window is no longer observable.", state);

            if (write)
            {
                var command = new UiActionRequest(kind, null, null, null, null, null, GridRequest: observation);
                var reply = await binding.ActAsync(kind, command, current, token, selected).ConfigureAwait(false);
                if (reply["result"] is JsonObject evidence)
                    NativeUiGridContract.Project(evidence, action);
                if (LegacyActionCompletionIssue(kind, reply, current(), state, deadline.IsCancellationRequested) is { } issue) return issue;
                var status = NativeUiActionContract.ReadStatus(reply);
                if ((status is "succeeded" or "blocked") && reply["result"] is JsonObject selection)
                {
                    var response = LegacyResponse(selection, state);
                    return status == "succeeded" ? RememberUiAction(response) : response;
                }
                return LegacyError(NativeUiActionContract.ReadMessage(reply) ?? RefusalText(reply), state);
            }

            var result = await binding.ObserveLegacyDiscoveryAsync(NativeUiGridContract.ToolGrid, observation, selected,
                scope.InitialStateWindow, current, token).ConfigureAwait(false);
            if (!current() || (string?)result["kind"] != "legacy_discovery")
                return RefuseLegacyDiscovery(scope, state, result);
            if (result["data"] is not JsonObject data)
                return LegacyError((string?)result["error"] ?? "No grid observation was returned.", state);
            if (scope.Window is null) scope.Window = selected;
            return LegacyResponse(NativeUiGridContract.Project(data, action), state);
        }
    }
}
