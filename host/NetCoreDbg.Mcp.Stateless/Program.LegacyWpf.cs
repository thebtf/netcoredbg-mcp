using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private LegacyWpfScope? _legacyWpfScope;

        private sealed class LegacyWpfScope(string sessionId, string? owner)
        {
            internal string SessionId { get; } = sessionId;
            internal string? Owner { get; } = owner;
            internal int Busy;
            internal LegacyWpfSelection? Selection;
        }

        private sealed record LegacyWpfSelection(string AutomationId, JsonObject Target, JsonObject Element);

        private static bool IsLegacyWpfTool(string name) => name is "ui_find_element" or "ui_invoke" or "ui_take_screenshot";

        private static bool ValidLegacyWpfArguments(string name, Dictionary<string, JsonElement> args)
        {
            if (name != "ui_take_screenshot")
                return args.Count == 1 && args.TryGetValue("automation_id", out var id) && id.ValueKind == JsonValueKind.String &&
                    IsValidUiInvokeAutomationId(id.GetString()!);
            return args.Keys.All(key => key is "format" or "max_width") && args.TryGetValue("format", out var format) &&
                format.ValueKind == JsonValueKind.String && format.GetString() == "png" &&
                TryReadLegacyWpfWidth(args, out _);
        }

        private static bool TryReadLegacyWpfWidth(Dictionary<string, JsonElement> args, out int width)
        {
            width = 1568;
            if (!args.TryGetValue("max_width", out var raw)) return true;
            if (!TryReadOutputLineCount(raw, out var exact) || exact is < 1 or > 1568) return false;
            width = (int)exact;
            return true;
        }

        private async Task<CallToolResult> CallLegacyWpfAsync(string name, Dictionary<string, JsonElement> args, string state,
            LegacyWpfScope scope, NativeSceneSessionBinding binding, NetCoreDbgSession session, RequestId requestId, CancellationToken cancellationToken)
        {
            using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
            cancellation.CancelAfter(TimeSpan.FromSeconds(15));
            if (!_uiInvokeRequests.TryAdd(requestId, cancellation)) return LegacyError("Repeated active request ID.", state);
            bool Current() => ReferenceEquals(Volatile.Read(ref _legacyWpfScope), scope) &&
                _sessions.TryGetValue(scope.SessionId, out var current) && ReferenceEquals(current, session) &&
                _nativeSceneBindings.TryGetValue(scope.SessionId, out var active) && ReferenceEquals(active, binding) &&
                _slots.ContainsKey(scope.SessionId) && !cancellation.IsCancellationRequested;
            try
            {
                if (name == "ui_find_element")
                {
                    scope.Selection = null;
                    var tree = await binding.ObserveWindowTreeAsync(32, 256, Current, cancellation.Token).ConfigureAwait(false);
                    if (!Current() || tree["kind"]?.GetValue<string>() != "ui_window_tree")
                        return LegacyError("The original window could not be observed.", state);
                    var id = args["automation_id"].GetString()!;
                    var nodes = tree["nodes"]!.AsArray();
                    if (tree["truncated"]!.GetValue<bool>() || nodes.Any(n => n!["automationId"] is null ||
                        n["truncatedFields"]!.AsArray().Any(f => f!.GetValue<string>() == "automationId")))
                        return LegacyError("The exact selector could not be checked in the full window tree.", state);
                    var matches = nodes.Where(n => n!["automationId"]!.GetValue<string>() == id).Take(2).ToArray();
                    if (matches.Length == 0) return LegacyResponse(new { found = false }, state);
                    if (matches.Length != 1 || matches[0]!["runtimeId"] is not JsonArray runtimeId)
                        return LegacyError("The selector did not identify one observable element.", state);
                    var node = matches[0]!;
                    var info = new JsonObject
                    {
                        ["found"] = true,
                        ["automationId"] = id,
                        ["name"] = node["name"]?.DeepClone(),
                        ["controlType"] = node["controlType"]?.DeepClone()
                    };
                    var target = new JsonObject
                    {
                        ["processIdentity"] = tree["process"]!["processIdentity"]!.DeepClone(),
                        ["hwnd"] = tree["window"]!["hwnd"]!.DeepClone(),
                        ["rootRuntimeId"] = tree["window"]!["runtimeId"]!.DeepClone(),
                        ["elementRuntimeId"] = runtimeId.DeepClone()
                    };
                    scope.Selection = new(id, target, info);
                    return LegacyResponse(info, state);
                }
                if (scope.Selection is not { } selected || !Current())
                    return LegacyError("Find the element in the original window first.", state);
                if (name == "ui_invoke")
                {
                    if (selected.AutomationId != args["automation_id"].GetString())
                        return LegacyError("The selector differs from the observed element.", state);
                    var result = await binding.InvokeAsync(selected.AutomationId, Current, cancellation.Token, selected.Target,
                        observed: true).ConfigureAwait(false);
                    if (result["kind"]?.GetValue<string>() != "ui_invoke_observed_success")
                        return LegacyError(result["message"]?.GetValue<string>() ?? "Invocation could not be confirmed.", state);
                    var data = selected.Element.DeepClone().AsObject();
                    data["invoked"] = true;
                    data["method"] = "InvokePattern";
                    return LegacyResponse(data, state);
                }
                if (!TryReadLegacyWpfWidth(args, out var maxWidth)) return LegacyError("Invalid screenshot width.", state);
                var image = await binding.CaptureObservedWindowPngAsync(selected.Target, maxWidth, Current, cancellation.Token).ConfigureAwait(false);
                if (image is null || !Current()) return LegacyError("No PNG is available for the originally observed window.", state);
                var source = image["provenance"]!;
                var metadata = JsonSerializer.Serialize(new
                {
                    width = source["width"],
                    height = source["height"],
                    preview_width = source["width"],
                    format = "png",
                    evidence_grade = "preview_only",
                    state,
                    hwnd = source["hwnd"],
                    process_id = source["processId"],
                    sha256 = image["sha256"]
                });
                var resultImage = new CallToolResult
                {
                    ResultType = "complete",
                    Content = [
                    new ImageContentBlock { Data = Encoding.UTF8.GetBytes(image["pngBase64"]!.GetValue<string>()), MimeType = "image/png" },
                    new TextContentBlock { Text = metadata }]
                };
                return Current() ? resultImage : LegacyError("Window authority changed before image delivery.", state);
            }
            finally { _uiInvokeRequests.TryRemove(new KeyValuePair<RequestId, CancellationTokenSource>(requestId, cancellation)); }
        }
    }
}
