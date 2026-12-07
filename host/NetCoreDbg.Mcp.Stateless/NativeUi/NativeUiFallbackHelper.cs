using System.Buffers.Binary;
using System.Globalization;
using System.IO.Pipes;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// One-shot read-only observation helper. The host starts this process, writes a
/// single correlated frame and reads one response; the helper then exits. It owns
/// no other process, holds no state between exchanges, and every failure closes the
/// pipe, which the host maps to a refusal instead of an observation.
/// </summary>
internal static class NativeUiFallbackHelper
{
    private const int MaximumRequestBytes = 8_192;

    /// <summary>
    /// Handles the private helper mode. Returns false when the arguments are not this
    /// mode, so the ordinary MCP server start is unaffected.
    /// </summary>
    internal static bool TryHandle(string[] arguments, out int exitCode)
    {
        exitCode = 0;
        if (!NativeUiFallbackDiscovery.TryParseHelperArguments(arguments, out var launch))
        {
            // A malformed helper invocation must not fall through into the MCP server.
            exitCode = string.Equals(arguments.FirstOrDefault(), NativeUiFallbackDiscovery.PipeMode,
                StringComparison.Ordinal) ? 2 : 0;
            return exitCode != 0 || string.Equals(arguments.FirstOrDefault(),
                NativeUiFallbackDiscovery.PipeMode, StringComparison.Ordinal);
        }

        exitCode = Run(launch);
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
            var payload = ReadFrame(pipe);
            if (payload is null ||
                JsonNode.Parse(payload) is not JsonObject envelope || envelope.Count != 3 ||
                !string.Equals(NativeUiDiscoveryContract.Text(envelope, "nonce"), launch.Nonce,
                    StringComparison.Ordinal) ||
                NativeUiDiscoveryContract.Text(envelope, "correlationId") is not { Length: 32 } correlationId ||
                envelope["request"] is not JsonObject request)
            {
                return 1;
            }

            var response = (string?)request["operation"] == "bind_window_state_primary" ? NativeUiFallbackReader.ObserveInitialWindow(request, launch) :
                NativeUiFallbackDiscovery.TryReadEnvelope(request, launch.ProcessId, out var parsed) &&
                           parsed.Identity == launch.ProcessIdentity && parsed.Hwnd == launch.RootHwnd
                ? NativeUiFallbackReader.Observe(parsed, launch)
                : NativeUiFallbackDiscovery.Refused(NativeUiFallbackDiscovery.RefusedUnreadable);
            if (response.ContainsKey(FlaUIBridge.Commands.NativeGestureObservation.Key))
            {
                WriteFrame(pipe, FlaUIBridge.Commands.DiscoveryResponseJson.SerializeObservation(launch.Nonce, correlationId, response, snapshot: false));
                return 0;
            }
            WriteFrame(pipe, new JsonObject
            {
                ["nonce"] = launch.Nonce,
                ["correlationId"] = correlationId,
                ["response"] = response,
            });
            return 0;
        }
        catch (Exception exception) when (exception is not OutOfMemoryException)
        {
            return 1;
        }
    }

    internal static byte[]? ReadFrame(Stream stream)
    {
        var header = new byte[sizeof(int)];
        if (!ReadExactly(stream, header))
            return null;
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length is < 1 or > MaximumRequestBytes)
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

    internal static void WriteFrame(Stream stream, JsonObject envelope) =>
        WriteFrame(stream, FlaUIBridge.Commands.DiscoveryResponseJson.SerializeToUtf8Bytes(envelope));

    private static void WriteFrame(Stream stream, byte[] payload)
    {
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, payload.Length);
        stream.Write(header, 0, header.Length);
        stream.Write(payload, 0, payload.Length);
        stream.Flush();
    }

    /// <summary>
    /// The launch the shared UI helper slot uses: the same executable, mode and the
    /// bound process's own birth identity and retained root handle.
    /// </summary>
    internal static NativeUiHelperLaunch? ResolveLaunch()
    {
        return NativeUiFallbackDiscovery.TryResolveHelperCommand(Environment.ProcessPath,
            typeof(NativeUiFallbackHelper).Assembly.Location, out var launch) ? launch : null;
    }

    internal static string RootHandle(long hwnd) => hwnd.ToString(CultureInfo.InvariantCulture);
}
