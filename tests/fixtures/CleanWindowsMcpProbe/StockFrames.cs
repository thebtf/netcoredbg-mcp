using System.Globalization;
using System.Text;
using System.Text.Json;

namespace CleanWindowsMcpProbe;

internal sealed record StockTargetExit(int Pid, int ExitCode);

internal sealed class StockFrames : IDisposable
{
    private readonly Stream _requests;
    private readonly BufferedStream _responses;
    private readonly TaskCompletionSource _initialized = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly TaskCompletionSource<JsonElement>[] _replies = Enumerable.Range(0, 4)
        .Select(_ => new TaskCompletionSource<JsonElement>(TaskCreationOptions.RunContinuationsAsynchronously)).ToArray();
    private static readonly string[] Commands = ["initialize", "launch", "configurationDone", "disconnect"];
    private readonly TaskCompletionSource<StockTargetExit> _targetExit = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private int _written;
    private string? _fixture;
    private int? _targetPid;
    internal bool ConfigurationWritten => _written >= 3;
    internal Task Completion { get; }
    internal Task<StockTargetExit> TargetExit => _targetExit.Task;

    internal Dictionary<string, bool?> ReplySuccesses() => Commands.Select((command, index) => (command, index))
        .ToDictionary(entry => entry.command, entry => _replies[entry.index].Task is { IsCompletedSuccessfully: true } reply &&
            reply.Result.TryGetProperty("success", out var value) && value.ValueKind is JsonValueKind.True or JsonValueKind.False
            ? (bool?)value.GetBoolean() : null);

    internal StockFrames(Stream requests, Stream responses, CancellationToken token)
    {
        _requests = requests;
        _responses = new BufferedStream(responses);
        Completion = PumpAsync(token);
    }

    internal async Task InitializeAsync(CancellationToken token)
    {
        await SendAsync(1, new
        {
            clientID = "netcoredbg-mcp-stateless", clientName = "netcoredbg-mcp-stateless", adapterID = "coreclr",
            pathFormat = "path", linesStartAt1 = true, columnsStartAt1 = true, supportsRunInTerminalRequest = false,
            supportsVariableType = true, supportsVariablePaging = true, supportsInvalidatedEvent = true, supportsProgressReporting = true,
        }, token);
        var reply = await ReplyAsync(1, token);
        await BeforeEofAsync(_initialized.Task, token);
        Probe.Require(reply.GetProperty("body").GetProperty("supportsConfigurationDoneRequest").GetBoolean(),
            "Direct stock did not advertise configurationDone.");
    }

    internal async Task LaunchAsync(string fixture, string oracle, CancellationToken token)
    {
        _fixture = fixture;
        await SendAsync(2, new
        {
            program = fixture, cwd = Path.GetDirectoryName(fixture), stopAtEntry = false,
            env = new Dictionary<string, string> { ["NATIVE_DISCOVERY_ORACLE_DIR"] = oracle, ["NATIVE_DISCOVERY_PATTERNS"] = "1" },
        }, token);
        await SendAsync(3, null, token);
        _ = await ReplyAsync(3, token);
        _ = await ReplyAsync(2, token);
    }

    internal async Task DisconnectAsync(CancellationToken token)
    {
        await SendAsync(4, new { terminateDebuggee = false }, token);
        _ = await ReplyAsync(4, token);
    }

    private async Task<JsonElement> ReplyAsync(int request, CancellationToken token)
    {
        var pending = _replies[request - 1].Task;
        await BeforeEofAsync(pending, token);
        var reply = await pending;
        Probe.Require(reply.GetProperty("success").ValueKind == JsonValueKind.True,
            $"Direct stock refused {Commands[request - 1]}.");
        return reply;
    }

    private async Task BeforeEofAsync(Task expected, CancellationToken token)
    {
        await Task.WhenAny(expected, Completion).WaitAsync(token);
        if (expected.IsCompletedSuccessfully) return;
        await Completion;
        throw new EndOfStreamException("Direct stock stdout ended before the expected DAP message.");
    }

    private async Task SendAsync(int seq, object? arguments, CancellationToken token)
    {
        var command = Commands[seq - 1];
        var payload = arguments is null
            ? JsonSerializer.SerializeToUtf8Bytes(new { seq, type = "request", command })
            : JsonSerializer.SerializeToUtf8Bytes(new { seq, type = "request", command, arguments });
        var header = Encoding.ASCII.GetBytes(FormattableString.Invariant($"Content-Length: {payload.Length}\r\n\r\n"));
        await _requests.WriteAsync(header, token);
        await _requests.WriteAsync(payload, token);
        _written = seq;
        await _requests.FlushAsync(token);
    }

    private async Task PumpAsync(CancellationToken token)
    {
        var header = new byte[1024];
        for (int index = 0; index < 128; index++)
        {
            var count = 0;
            for (;;)
            {
                if (await _responses.ReadAsync(header.AsMemory(count, 1), token) == 0) return;
                count++;
                if (count >= 4 && header.AsSpan(count - 4, 4).SequenceEqual("\r\n\r\n"u8)) break;
                Probe.Require(count < header.Length, "Direct DAP header exceeds the evidence bound.");
            }
            var lines = Encoding.ASCII.GetString(header, 0, count).Split("\r\n");
            const string name = "Content-Length:";
            var lengths = lines.Where(line => line.StartsWith(name, StringComparison.OrdinalIgnoreCase)).ToArray();
            var length = 0;
            Probe.Require(lengths.Length == 1 && int.TryParse(lengths[0].AsSpan(name.Length).Trim(), NumberStyles.None,
                CultureInfo.InvariantCulture, out length) && length is > 0 and <= 65536, "Invalid bounded direct DAP frame length.");
            var payload = new byte[length];
            try { await _responses.ReadExactlyAsync(payload, token); }
            catch (EndOfStreamException) { return; }
            using var frame = JsonDocument.Parse(payload);
            var message = frame.RootElement;
            if (message.GetProperty("type").GetString() == "response")
            {
                var seq = message.GetProperty("request_seq").GetInt32();
                Probe.Require(seq is >= 1 and <= 4 && message.GetProperty("command").GetString() == Commands[seq - 1]
                    && _replies[seq - 1].TrySetResult(message.Clone()), "Unmatched or duplicate direct DAP reply.");
            }
            else if (message.TryGetProperty("event", out var kind))
            {
                if (kind.GetString() == "initialized") _initialized.TrySetResult();
                else if (message.TryGetProperty("body", out var body) && body.ValueKind == JsonValueKind.Object)
                    ObserveTargetEvent(kind.GetString(), body);
            }
        }
        throw new InvalidDataException("Direct DAP frame count exceeds the evidence bound.");
    }

    private void ObserveTargetEvent(string? kind, JsonElement body)
    {
        if (kind == "process" && _fixture is { } fixture && body.TryGetProperty("name", out var name) &&
            name.ValueKind == JsonValueKind.String && Probe.SamePath(name.GetString()!, fixture) &&
            body.TryGetProperty("isLocalProcess", out var local) && local.ValueKind == JsonValueKind.True &&
            body.TryGetProperty("startMethod", out var method) && method.ValueKind == JsonValueKind.String && method.GetString() == "launch" &&
            body.TryGetProperty("systemProcessId", out var id) && id.ValueKind == JsonValueKind.Number && id.TryGetInt32(out var pid) && pid > 0)
        {
            Probe.Require(_targetPid is null, "Duplicate direct DAP launch process event.");
            _targetPid = pid;
        }
        else if (kind == "exited" && _targetPid is int target && Accepted(2) && Accepted(3) &&
            body.TryGetProperty("exitCode", out var code) && code.ValueKind == JsonValueKind.Number && code.TryGetInt32(out var exitCode))
            Probe.Require(_targetExit.TrySetResult(new StockTargetExit(target, exitCode)), "Duplicate direct DAP exit event.");
    }

    private bool Accepted(int request) => _replies[request - 1].Task is { IsCompletedSuccessfully: true } reply &&
        reply.Result.TryGetProperty("success", out var success) && success.ValueKind == JsonValueKind.True;

    public void Dispose() => _responses.Dispose();
}
