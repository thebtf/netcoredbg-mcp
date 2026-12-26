using System.Buffers.Binary;
using System.Globalization;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.UIA3;
using FlaUIBridge.Commands;

namespace FlaUIBridge;

public static class Program
{
    private const int MaximumPipeRequestBytes = 1 * 1024 * 1024;
    private const int MaximumPipeResponseBytes = 96 * 1024 * 1024;

    public static async Task Main(string[] args)
    {
        if (Array.IndexOf(args, OwnedClipboardWire.Mode) >= 0)
        {
            if (args.Length == 1)
            {
                try { OwnedClipboardWire.Serve(Console.OpenStandardInput(), Console.OpenStandardOutput(), ClipboardCommands.OnOwnedTarget); }
                catch (Exception) { /* EOF is the only unconfirmed outcome. Never log clipboard text. */ }
            }
            return;
        }
        if (Array.IndexOf(args, "--provider-text-stdio") >= 0)
        {
            if (args.Length == 1)
                ProviderTextCommand.RunStdio();
            return;
        }

        AppDomain.CurrentDomain.ProcessExit += (_, _) => ModifierCommands.ReleaseAllHeldModifiers();
        try
        {
            if (args.Length > 0 && string.Equals(args[0], "--native-scene-pipe", StringComparison.Ordinal))
            {
                if (TryParseNativeScenePipeArguments(args, out var pipeName, out var nonce, out var processId))
                {
                    await RunNativeScenePipeAsync(pipeName, nonce, processId);
                }

                return;
            }

            if (args.Length > 0 && args[0] is "--native-ui-invoke-pipe" or "--native-ui-observe-pipe")
            {
                if (TryParseNativeScenePipeArguments(args, out var pipeName, out var nonce, out var processId))
                {
                    await RunNativeUiInvokePipeAsync(pipeName, nonce, processId, observationOnly: args[0] == "--native-ui-observe-pipe");
                }

                return;
            }

            if (args.Length > 0 && string.Equals(args[0], "--native-ui-action-pipe", StringComparison.Ordinal))
            {
                if (TryParseNativeScenePipeArguments(args, out var actionPipe, out var actionNonce, out var actionProcessId))
                {
                    await RunNativeUiActionPipeAsync(actionPipe, actionNonce, actionProcessId);
                }

                return;
            }

            RunStdin();
        }
        finally
        {
            ModifierCommands.ReleaseAllHeldModifiers();
            JsonRpcHandler.Dispose();
        }
    }

    internal static void RunStdin()
    {
        Log("FlaUIBridge started, waiting for JSON-RPC requests on stdin...");
        string? line;
        while ((line = Console.In.ReadLine()) is not null)
        {
            if (string.IsNullOrWhiteSpace(line))
                continue;

            JsonNode? response = ProcessRequest(line);
            if (response is null)
                continue;

            Console.Out.WriteLine(response.ToJsonString());
            Console.Out.Flush();
        }

        Log("stdin closed, shutting down.");
    }

    private static bool TryParseNativeScenePipeArguments(
        string[] args,
        out string pipeName,
        out string nonce,
        out int processId)
    {
        pipeName = string.Empty;
        nonce = string.Empty;
        processId = 0;
        if (args.Length != 4 || string.IsNullOrWhiteSpace(args[1]) || string.IsNullOrWhiteSpace(args[2]))
        {
            return false;
        }

        pipeName = args[1];
        nonce = args[2];
        return int.TryParse(args[3], NumberStyles.None, CultureInfo.InvariantCulture, out processId) && processId > 0;
    }

    private static async Task RunNativeScenePipeAsync(string pipeName, string nonce, int processId)
    {
        using var pipe = new NamedPipeServerStream(
            pipeName,
            PipeDirection.InOut,
            maxNumberOfServerInstances: 1,
            PipeTransmissionMode.Byte,
            PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
        try
        {
            await pipe.WaitForConnectionAsync();
            var payload = await ReadFrameAsync(pipe, MaximumPipeRequestBytes);
            if (payload is null || JsonNode.Parse(payload) is not JsonObject envelope ||
                !string.Equals(envelope["nonce"]?.GetValue<string>(), nonce, StringComparison.Ordinal) ||
                string.IsNullOrWhiteSpace(envelope["correlationId"]?.GetValue<string>()) ||
                envelope["request"] is not JsonObject request)
            {
                return;
            }

            var response = JsonRpcHandler.HandleNativeSceneEvidence(request, processId);
            var responsePayload = JsonSerializer.SerializeToUtf8Bytes(new JsonObject
            {
                ["nonce"] = nonce,
                ["correlationId"] = envelope["correlationId"]!.DeepClone(),
                ["response"] = response,
            });
            if (responsePayload.Length > MaximumPipeResponseBytes)
            {
                return;
            }

            await WriteFrameAsync(pipe, responsePayload);
        }
        catch
        {
            // Closing the private pipe is the only failure signal; the host maps it to OBSERVER_UNAVAILABLE.
        }
    }

    private static async Task RunNativeUiInvokePipeAsync(string pipeName, string nonce, int processId, bool observationOnly)
    {
        const int maximumInvokeFrameBytes = 8_192;
        using var pipe = new NamedPipeServerStream(
            pipeName, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
            PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
        try
        {
            await pipe.WaitForConnectionAsync();
            var payload = await ReadFrameAsync(pipe, maximumInvokeFrameBytes);
            if (payload is null || JsonNode.Parse(payload) is not JsonObject envelope || envelope.Count != 3 ||
                !string.Equals(envelope["nonce"]?.GetValue<string>(), nonce, StringComparison.Ordinal) ||
                string.IsNullOrWhiteSpace(envelope["correlationId"]?.GetValue<string>()) ||
                envelope["request"] is not JsonObject request)
            {
                return;
            }

            var correlationId = envelope["correlationId"]!.GetValue<string>();
            if (observationOnly)
            {
                var legacy = NativeUiLegacyDiscoveryCommand.IsLegacyDiscovery(request);
                var snapshot = pipeName.StartsWith(DiscoveryResponseJson.SnapshotPipePrefix, StringComparison.Ordinal);
                if (snapshot && (!legacy || request["tool"]?.GetValue<string>() != "ui_query"))
                    return;
                var observation = (string?)request["operation"] == "bind_window_state_primary"
                    ? NativeWindowStateCommand.ObservePrimary(request, processId, JsonRpcHandler.Automation)
                    : legacy
                    ? NativeUiLegacyDiscoveryCommand.Observe(request, processId, JsonRpcHandler.Automation, snapshot)
                    : NativeUiWindowTreeCommand.Observe(request, processId, JsonRpcHandler.Automation);
                await WriteFrameAsync(pipe, DiscoveryResponseJson.SerializeObservation(nonce, correlationId, observation, snapshot));
                return; // A read-only exchange never accepts a second frame or enters the action commit.
            }

            if ((string?)request["operation"] == "prepare_scoped_keys")
            {
                async Task<JsonObject?> ReadDecisionAsync()
                {
                    var frame = await ReadFrameAsync(pipe, maximumInvokeFrameBytes);
                    return frame is not null && DiscoveryResponseJson.Parse(frame) is JsonObject decision && decision.Count == 3 &&
                        (string?)decision["nonce"] == nonce && (string?)decision["correlationId"] == correlationId
                        ? decision["request"] as JsonObject : null;
                }
                await NativeScopedKeys.ExchangeAsync(request, processId, JsonRpcHandler.Automation,
                    result => WriteInvokeResponseAsync(pipe, nonce, correlationId, result), ReadDecisionAsync);
                return;
            }

            if ((string?)request["operation"] == NativeSelectorClickWire.Prepare)
            {
                async Task<JsonObject?> ReadClickDecisionAsync()
                {
                    var frame = await ReadFrameAsync(pipe, maximumInvokeFrameBytes);
                    return frame is not null && DiscoveryResponseJson.Parse(frame) is JsonObject decision && decision.Count == 3 &&
                        (string?)decision["nonce"] == nonce && (string?)decision["correlationId"] == correlationId
                        ? decision["request"] as JsonObject : null;
                }
                using var clickAutomation = new UIA3Automation();
                await NativeOwnedSelectorClick.ExchangeAsync(request, processId, clickAutomation,
                    result => WriteInvokeResponseAsync(pipe, nonce, correlationId, result), ReadClickDecisionAsync,
                    () => NativeOwnedPointer.Connected(pipe.SafePipeHandle));
                return;
            }

            if ((string?)request["operation"] == "prepare_window_state")
            {
                var first = NativeWindowStateCommand.Prepare(request, processId, JsonRpcHandler.Automation, out var window);
                using (window)
                {
                    await WriteInvokeResponseAsync(pipe, nonce, correlationId, first);
                    if (window is null) return;
                    var frame = await ReadFrameAsync(pipe, maximumInvokeFrameBytes);
                    if (frame is null || DiscoveryResponseJson.Parse(frame) is not JsonObject commit || commit.Count != 3 ||
                        (string?)commit["nonce"] != nonce || (string?)commit["correlationId"] != correlationId ||
                        commit["request"] is not JsonObject decision || decision.Count != 2 || (string?)decision["operation"] != "commit_window_state" ||
                        decision["window"] is not JsonObject approved) return;
                    await WriteInvokeResponseAsync(pipe, nonce, correlationId, window.Commit(approved));
                }
                return;
            }

            using var automation = NativeProviderAutomation.Create();
            var prepared = NativeUiInvokeCommand.Prepare(request, processId, automation, out var command);
            using (command)
            {
                await WriteInvokeResponseAsync(pipe, nonce, correlationId, prepared);
                if (command is null)
                    return;

                // Only a successfully prepared action can reach this commit, never the read-only branch above.
                payload = await ReadFrameAsync(pipe, maximumInvokeFrameBytes);
                if (payload is null || JsonNode.Parse(payload) is not JsonObject commit || commit.Count != 3 ||
                    !string.Equals(commit["nonce"]?.GetValue<string>(), nonce, StringComparison.Ordinal) ||
                    !string.Equals(commit["correlationId"]?.GetValue<string>(), correlationId, StringComparison.Ordinal) ||
                    commit["request"] is not JsonObject action || action.Count != 1 ||
                    !string.Equals(action["operation"]?.GetValue<string>(), "invoke", StringComparison.Ordinal))
                {
                    return;
                }

                await WriteInvokeResponseAsync(pipe, nonce, correlationId, command.Invoke());
            }
        }
        catch (Exception)
        {
            // The host distinguishes pre-commit refusal from a lost post-commit outcome; never retry here.
        }
    }

    [DllImport("kernel32.dll")]
    private static extern bool PeekNamedPipe(SafePipeHandle pipe, nint buffer, uint size, nint read, out uint available, nint message);

    // An opt-in Grid reveal has its own permit. It cannot authorize the later pointer batch.
    private static async Task RunNativeUiActionPipeAsync(string pipeName, string nonce, int processId)
    {
        const int maximumActionFrameBytes = 8_192;
        using var pipe = new NamedPipeServerStream(
            pipeName, PipeDirection.InOut, 1, PipeTransmissionMode.Byte,
            PipeOptions.Asynchronous | PipeOptions.CurrentUserOnly);
        try
        {
            await pipe.WaitForConnectionAsync();
            var payload = await ReadFrameAsync(pipe, maximumActionFrameBytes);
            if (payload is null || JsonNode.Parse(payload) is not JsonObject envelope || envelope.Count != 3 ||
                !string.Equals(envelope["nonce"]?.GetValue<string>(), nonce, StringComparison.Ordinal) ||
                string.IsNullOrWhiteSpace(envelope["correlationId"]?.GetValue<string>()) ||
                envelope["request"] is not JsonObject request)
            {
                return;
            }

            var correlationId = envelope["correlationId"]!.GetValue<string>();
            var grid = NativeUiActionContract.IsGridActionRequest(request);
            var gridGesture = NativeUiActionContract.IsGridGestureRequest(request);
            using var automation = gridGesture ? new UIA3Automation() : NativeProviderAutomation.Create();
            var prepared = NativeUiActionCommand.Prepare(request, processId, automation, out var command);
            using (command)
            {
                await WriteInvokeResponseAsync(pipe, nonce, correlationId, prepared, grid);
                if (command is null)
                    return;

                if (gridGesture)
                {
                    var ready = prepared;
                    if (NativeUiActionContract.ReadStatus(ready) == NativeUiGridContract.RevealReady)
                    {
                        if (!await HoldsPermitAsync(NativeUiGridContract.RevealCommit, NativeUiGridContract.RevealWitness, ready)) return;
                        ready = command.RevealGridGesture(ConnectedAndIdle);
                        await WriteInvokeResponseAsync(pipe, nonce, correlationId, ready, grid: true);
                    }
                    if (NativeUiActionContract.ReadStatus(ready) != "ready" ||
                        !await HoldsPermitAsync(NativeUiActionContract.OperationCommit, NativeUiGridContract.RowWitness, ready)) return;
                    await WriteInvokeResponseAsync(pipe, nonce, correlationId, command.CommitGridGesture(ConnectedAndIdle), grid: true);
                    return;
                }

                payload = await ReadFrameAsync(pipe, maximumActionFrameBytes);
                if (payload is null || JsonNode.Parse(payload) is not JsonObject commit || commit.Count != 3 ||
                    !string.Equals(commit["nonce"]?.GetValue<string>(), nonce, StringComparison.Ordinal) ||
                    !string.Equals(commit["correlationId"]?.GetValue<string>(), correlationId, StringComparison.Ordinal) ||
                    commit["request"] is not JsonObject action || action.Count != 2 ||
                    !string.Equals(NativeUiActionContract.ReadText(action, "operation"),
                        NativeUiActionContract.OperationCommit, StringComparison.Ordinal) ||
                    !command.HoldsPreparedIdentity(action["elementRuntimeId"]))
                {
                    return;
                }

                await WriteInvokeResponseAsync(pipe, nonce, correlationId, command.Execute(), grid);
            }

            bool ConnectedAndIdle() => PeekNamedPipe(pipe.SafePipeHandle, 0, 0, 0, out var available, 0) && available == 0;

            async Task<bool> HoldsPermitAsync(string operation, string key, JsonObject ready)
            {
                var frame = await ReadFrameAsync(pipe, maximumActionFrameBytes);
                return frame is not null && JsonNode.Parse(frame) is JsonObject commit && commit.Count == 3 &&
                    NativeUiActionContract.ReadText(commit, "nonce") == nonce && NativeUiActionContract.ReadText(commit, "correlationId") == correlationId &&
                    commit["request"] is JsonObject action && action.Count == 2 &&
                    NativeUiActionContract.ReadText(action, "operation") == operation && ready[key] is JsonObject permit &&
                    JsonNode.DeepEquals(permit, action[key]);
            }
        }
        catch (Exception)
        {
            // The host separates a pre-commit refusal from a lost post-commit outcome; never retry here.
        }
    }

    private static Task WriteInvokeResponseAsync(Stream pipe, string nonce, string correlationId, JsonObject response, bool grid = false)
    {
        var payload = JsonSerializer.SerializeToUtf8Bytes(new { nonce, correlationId, response });
        if (grid && payload.Length > NativeUiGridContract.MaximumActionResponseBytes)
            throw new InvalidDataException("Owned grid evidence exceeded its authenticated frame bound.");
        return WriteFrameAsync(pipe, payload);
    }

    private static async Task<byte[]?> ReadFrameAsync(Stream stream, int maximumPayloadBytes)
    {
        var header = new byte[sizeof(int)];
        var firstRead = await stream.ReadAsync(header.AsMemory(0, 1));
        if (firstRead == 0)
        {
            return null;
        }

        await ReadExactlyAsync(stream, header.AsMemory(firstRead));
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length <= 0 || length > maximumPayloadBytes)
        {
            throw new InvalidDataException("Native scene pipe frame length is outside the configured bound.");
        }

        var payload = new byte[length];
        await ReadExactlyAsync(stream, payload);
        return payload;
    }

    private static async Task WriteFrameAsync(Stream stream, byte[] payload)
    {
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, payload.Length);
        await stream.WriteAsync(header);
        await stream.WriteAsync(payload);
        await stream.FlushAsync();
    }

    private static async Task ReadExactlyAsync(Stream stream, Memory<byte> buffer)
    {
        var offset = 0;
        while (offset < buffer.Length)
        {
            var read = await stream.ReadAsync(buffer[offset..]);
            if (read == 0)
            {
                throw new EndOfStreamException("Native scene pipe frame ended prematurely.");
            }

            offset += read;
        }
    }

    private static JsonNode? ProcessRequest(string line)
    {
        JsonNode? id = null;
        try
        {
            var request = JsonNode.Parse(line);
            if (request is null)
                return CreateErrorResponse(null, -32700, "Parse error: null result");

            id = request["id"];
            var method = request["method"]?.GetValue<string>();
            var @params = request["params"];

            if (method is null)
                return CreateErrorResponse(id, -32600, "Invalid request: missing 'method'");

            Log($"<-- {method} (id={id})");

            if (method == "shutdown")
            {
                var shutdownResponse = CreateSuccessResponse(id, new JsonObject { ["shutdown"] = true });
                Console.Out.WriteLine(shutdownResponse.ToJsonString());
                Console.Out.Flush();
                Log("Shutdown requested, exiting.");
                JsonRpcHandler.Dispose();
                Environment.Exit(0);
                return null;
            }

            var result = JsonRpcHandler.Handle(method, @params);
            return CreateSuccessResponse(id, result);
        }
        catch (JsonException ex)
        {
            Log($"JSON parse error: {ex.Message}");
            return CreateErrorResponse(null, -32700, $"Parse error: {ex.Message}");
        }
        catch (Exception ex)
        {
            Log($"Unhandled error: {ex}");
            return CreateErrorResponse(id, -32603, $"Internal error: {ex.Message}");
        }
    }

    private static JsonNode CreateSuccessResponse(JsonNode? id, JsonNode result)
    {
        return new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = id?.DeepClone(),
            ["result"] = result
        };
    }

    private static JsonNode CreateErrorResponse(JsonNode? id, int code, string message)
    {
        return new JsonObject
        {
            ["jsonrpc"] = "2.0",
            ["id"] = id?.DeepClone(),
            ["error"] = new JsonObject
            {
                ["code"] = code,
                ["message"] = message
            }
        };
    }

    internal static void Log(string message)
    {
        Console.Error.WriteLine($"[FlaUIBridge] {message}");
    }
}
