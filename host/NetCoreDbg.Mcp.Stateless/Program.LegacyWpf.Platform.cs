using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.NativeUi;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private readonly bool _desktopUiAvailable = OperatingSystem.IsWindows();

        private static CallToolResult DesktopUiUnavailable(string state, object? data = null)
        {
            const string error = "The desktop UI backend is available only on Windows.";
            var body = new JsonObject
            {
                ["code"] = "UI_DESKTOP_BACKEND_UNAVAILABLE",
                ["error"] = error,
                ["state"] = state,
                ["next_actions"] = JsonSerializer.SerializeToNode(LegacyActions(state)),
                ["message"] = $"Error: {error} Try one of the suggested next_actions.",
            };
            if (data is not null) body["data"] = JsonSerializer.SerializeToNode(data);
            return Result(body, false);
        }

        private static CallToolResult RefuseUnavailableDesktop(string name, Dictionary<string, JsonElement> args,
            string state, LegacyWpfScope scope, TimeSpan deadline)
        {
            // Reject before binding a window or changing selector state. Only checks independent of a provider still apply.
            if (LegacyDiscoveryInputResult(name, args, state) is { } invalidDiscovery) return invalidDiscovery;
            if (name == "ui_focus" && FocusInputResult(args, state) is { } invalidFocus) return invalidFocus;
            if (name == "ui_snapshot" && LegacySnapshotInputResult(name, args["snapshot"].GetString(),
                LegacySnapshotArguments(args), state, scope.Snapshots) is { } invalidSnapshot) return invalidSnapshot;
            if (IsLegacyActionTool(name) && LegacyActionInputResult(name, args, state, bridgeRoute: false,
                desktopAvailable: false) is { } invalidAction) return invalidAction;
            if (name is "ui_invoke" or "ui_click" && !TryReadLegacyInvokeSelector(JsonSerializer.SerializeToNode(args)!.AsObject(), out _))
                return LegacyError(name == "ui_invoke" ? "At least one search criterion must be provided." :
                    "Pass an exact control selector for the owned click.", state);
            if (name == NativePhysicalClick.AnnotatedTool && scope.LatestAnnotation is null)
                return LegacyError(AnnotationMissing, state);
            if (name == NativePhysicalClick.DragTool && NativePhysicalClick.PrepareDragArguments(args, null) is null)
                return LegacyError(DragCacheMissing, state);
            if (NativeTextKeys.IsTool(name) && LegacyTextKeyInputError(name, NativeTextKeys.Arguments(name, args, flash: false),
                bridgeRoute: false, deadline, out _) is { } invalidKeys) return LegacyError(invalidKeys, state);
            return DesktopUiUnavailable(state, name == NativeUiActionContract.ToolFileDialog ? FileDialogNotDispatched() : null);
        }

        private static bool IsAbsolutePosixFilePath(string path)
        {
            // A double leading slash can name UNC or a Windows device and must keep Windows path validation.
            if (path.Length < 2 || path[0] != '/' || path[1] == '/' || path.Contains('\0')) return false;
            var basename = path.AsSpan(path.LastIndexOf('/') + 1);
            return !basename.IsEmpty && !basename.SequenceEqual(".") && !basename.SequenceEqual("..");
        }
    }
}
