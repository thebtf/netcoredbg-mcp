using System.Buffers.Binary;
using System.Globalization;
using System.IO.Pipes;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// The private helper of the bridge-less action route. It is a sibling of
/// <see cref="NativeUiFallbackHelper"/> rather than a mode of it, because the read helper
/// owns exactly one frame and must stay unable to dispatch: this helper performs the
/// released two-frame exchange — prepare, then a commit that echoes the runtime identity
/// prepare captured — and is the only place on the bridge-less route that issues an
/// action.
///
/// The helper owns no other process, holds no state between exchanges, dispatches at most
/// once, and closes the pipe on every failure, which the host maps to a refusal or to an
/// unconfirmed outcome rather than to a claim about what happened.
/// </summary>
internal static class NativeUiFallbackAction
{
    internal const string PipeMode = "--native-ui-action-pipe";

    private const int MaximumFrameBytes = 8_192;

    /// <summary>
    /// The launch of this helper for the shared UI helper slot: the same executable and
    /// assembled prefix the read helper uses, with this helper's own mode.
    /// </summary>
    internal static NativeUiHelperLaunch? ResolveLaunch()
    {
        if (NativeUiFallbackHelper.ResolveLaunch() is not { } readHelper)
            return null;
        var prefix = (string[])readHelper.Prefix.Clone();
        var modeIndex = Array.FindLastIndex(prefix,
            part => string.Equals(part, NativeUiFallbackDiscovery.PipeMode, StringComparison.Ordinal));
        if (modeIndex < 0)
            return null;
        prefix[modeIndex] = PipeMode;
        return new NativeUiHelperLaunch(readHelper.Executable, prefix);
    }

    /// <summary>
    /// Handles the private helper mode. Returns false when the arguments are not this
    /// mode, so an ordinary MCP server start is unaffected.
    /// </summary>
    internal static bool TryHandle(string[] arguments, out int exitCode)
    {
        exitCode = 0;
        if (arguments.Length == 0 || !string.Equals(arguments[0], PipeMode, StringComparison.Ordinal))
            return false;
        if (!TryParseArguments(arguments, out var launch))
        {
            exitCode = 2;
            return true;
        }

        exitCode = Run(launch);
        return true;
    }

    /// <summary>Mode, pipe, nonce, bound process id, birth identity and retained root handle.</summary>
    private static bool TryParseArguments(string[] arguments, out NativeUiFallbackLaunch launch)
    {
        launch = default;
        if (arguments.Length != 6 ||
            string.IsNullOrWhiteSpace(arguments[1]) || arguments[1].Length > 128 ||
            string.IsNullOrWhiteSpace(arguments[2]) || arguments[2].Length != 64 ||
            !int.TryParse(arguments[3], NumberStyles.None, CultureInfo.InvariantCulture, out var processId) ||
            processId <= 0 ||
            !NativeUiFallbackDiscovery.IsProcessIdentity(arguments[4], processId) ||
            !long.TryParse(arguments[5], NumberStyles.None, CultureInfo.InvariantCulture, out var hwnd) ||
            hwnd <= 0)
        {
            return false;
        }

        launch = new NativeUiFallbackLaunch(arguments[1], arguments[2], processId, arguments[4], hwnd);
        return true;
    }

    private static int Run(NativeUiFallbackLaunch launch)
    {
        if (!OperatingSystem.IsWindows() || !NativeUiFallbackReader.IsSupported)
            return 1;
        try
        {
            using var pipe = new NamedPipeServerStream(
                launch.PipeName,
                PipeDirection.InOut,
                maxNumberOfServerInstances: 1,
                PipeTransmissionMode.Byte,
                PipeOptions.CurrentUserOnly);
            pipe.WaitForConnection();

            if (!TryReadEnvelope(pipe, launch, out var correlationId, out var request))
                return 1;
            if (!NativeUiActionContract.IsPrepare(request) ||
                NativeUiActionContract.ReadText(request, "action") is not { } actionName ||
                !NativeUiActionContract.TryParseKind(actionName, out var kind) ||
                request["selector"] is not JsonObject actionSelector ||
                request["hwnd"] is not JsonValue hwndValue || !hwndValue.TryGetValue<long>(out var hwnd) ||
                hwnd != launch.RootHwnd)
            {
                Write(pipe, launch, correlationId, Refused(NativeUiActionContract.RefusedInvalidArguments));
                return 0;
            }

            var (top, automation) = OpenRoot(launch);
            if (top is null || automation is null)
            {
                Write(pipe, launch, correlationId, Refused(NativeUiActionContract.RefusedTargetChanged));
                return 0;
            }

            using var owner = System.Diagnostics.Process.GetProcessById(launch.ProcessId);
            _ = owner.SafeHandle;
            JsonObject? window = null;
            if (kind == UiActionKind.Invoke)
            {
                var id = top.GetRuntimeId();
                if (id is not { Length: >= 1 and <= 64 } ||
                    (request.TryGetPropertyValue("selectedWindow", out var retained) &&
                     (retained is not JsonObject selected || !NativeUiFallbackDiscovery.SelectedWindowHolds(selected, hwnd, id))))
                {
                    Write(pipe, launch, correlationId, Refused(NativeUiActionContract.RefusedTargetChanged));
                    return 0;
                }
                window = NativeUiFallbackDiscovery.WindowIdentity(hwnd, id);
            }
            var observedElement = request.ContainsKey("observedElement")
                ? NativeUiActionContract.ReadPreparedRuntimeId(request["observedElement"]) : null;
            if (observedElement is not null && (kind != UiActionKind.Invoke || window is null || observedElement.Length == 0))
            {
                Write(pipe, launch, correlationId, Refused(NativeUiActionContract.RefusedInvalidArguments));
                return 0;
            }
            bool Current() => window is not null && NativeUiFallbackReader.Revalidate(automation, owner, launch, window);
            int[] elementRuntimeId;
            var prepared = kind == UiActionKind.Invoke
                ? NativeUiFallbackReader.BoundInvoke(automation, top, launch, window!, actionSelector, Current, observedElement, null, out elementRuntimeId)
                : NativeUiFallbackReader.PrepareAction(automation, top, launch, actionSelector, kind, out _, out elementRuntimeId);
            Write(pipe, launch, correlationId, prepared);
            if (NativeUiActionContract.ReadStatus(prepared) != "ready")
                return 0;

            // The commit frame can only authorize the element the prepare answer named.
            if (!TryReadEnvelope(pipe, launch, out var commitCorrelation, out var commit) ||
                !string.Equals(commitCorrelation, correlationId, StringComparison.Ordinal) ||
                commit.Count != 2 ||
                NativeUiActionContract.ReadText(commit, "operation") != NativeUiActionContract.OperationCommit ||
                !NativeUiActionContract.MatchesPreparedRuntimeId(commit["elementRuntimeId"], elementRuntimeId))
            {
                return 0;
            }

            var result = kind == UiActionKind.Invoke
                ? NativeUiFallbackReader.BoundInvoke(automation, top, launch, window!, actionSelector, Current, observedElement, elementRuntimeId, out _)
                : NativeUiFallbackReader.ExecuteAction(automation, top, launch, actionSelector, kind, elementRuntimeId);
            Write(pipe, launch, correlationId, result);
            return 0;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return 1;
        }
    }

    /// <summary>
    /// The retained root, re-verified against the bound process incarnation, the handle
    /// and the live root's own runtime identity before any element is read.
    /// </summary>
    private static (IUIAutomationElement? Top, CUIAutomation8Class? Automation) OpenRoot(NativeUiFallbackLaunch launch)
    {
        try
        {
            using var process = System.Diagnostics.Process.GetProcessById(launch.ProcessId);
            _ = process.SafeHandle;
            if (process.HasExited ||
                process.StartTime.ToUniversalTime().Ticks !=
                NativeUiFallbackDiscovery.StartTicks(launch.ProcessIdentity, launch.ProcessId))
            {
                return (null, null);
            }

            var automation = new CUIAutomation8Class();
            var top = automation.ElementFromHandle(new IntPtr(launch.RootHwnd));
            if (top is null)
                return (null, null);
            if (top.GetCurrentPropertyValue(30002) is not int pid || pid != launch.ProcessId)
                return (null, null);
            if (top.GetCurrentPropertyValue(30020) is not int native || new IntPtr(native) != new IntPtr(launch.RootHwnd))
                return (null, null);
            return (top, automation);
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return (null, null);
        }
    }

    private static bool TryReadEnvelope(Stream pipe, NativeUiFallbackLaunch launch, out string correlationId,
        out JsonObject request)
    {
        correlationId = string.Empty;
        request = new JsonObject();
        var payload = ReadFrame(pipe);
        if (payload is null || JsonNode.Parse(payload) is not JsonObject envelope || envelope.Count != 3 ||
            NativeUiActionContract.ReadText(envelope, "nonce") != launch.Nonce ||
            NativeUiActionContract.ReadText(envelope, "correlationId") is not { Length: 32 } observed ||
            envelope["request"] is not JsonObject parsed)
        {
            return false;
        }

        correlationId = observed;
        request = parsed;
        return true;
    }

    private static byte[]? ReadFrame(Stream stream)
    {
        var header = new byte[sizeof(int)];
        if (!ReadExactly(stream, header))
            return null;
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length is < 1 or > MaximumFrameBytes)
            return null;
        var payload = new byte[length];
        return ReadExactly(stream, payload) ? payload : null;
    }

    private static bool ReadExactly(Stream stream, byte[] buffer)
    {
        var offset = 0;
        while (offset < buffer.Length)
        {
            var read = stream.Read(buffer, offset, buffer.Length - offset);
            if (read <= 0)
                return false;
            offset += read;
        }

        return true;
    }

    private static void Write(Stream stream, NativeUiFallbackLaunch launch, string correlationId, JsonObject response)
    {
        var payload = DiscoveryResponseJson.SerializeToUtf8Bytes(new JsonObject
        {
            ["nonce"] = launch.Nonce,
            ["correlationId"] = correlationId,
            ["response"] = response,
        });
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, payload.Length);
        stream.Write(header, 0, header.Length);
        stream.Write(payload, 0, payload.Length);
        stream.Flush();
    }

    private static JsonObject Refused(string code) => NativeUiActionTransport.Refused(code);
}

/// <summary>
/// The raw status payloads of the action transport. They are the vocabulary the bridge and
/// the bridge-less helper both answer with, so the host translates one shape for both.
/// </summary>
internal static class NativeUiActionTransport
{
    internal static JsonObject Refused(string code) => new() { ["status"] = "refused", ["code"] = code };
}
