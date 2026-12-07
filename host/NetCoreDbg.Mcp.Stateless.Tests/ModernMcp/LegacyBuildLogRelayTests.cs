using System.Diagnostics;
using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using NetCoreDbg.Mcp.Host.Tests;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>
/// The pre-build output relay the released server implements
/// (src/netcoredbg_mcp/tools/debug.py:214-243 with src/netcoredbg_mcp/build/session.py:read_stream):
/// stdout lines as info, stderr lines as warning, the first 500 lines, one truncation notice, and
/// silence once a write fails. The stream reader is driven directly so no build is launched.
/// </summary>
[Collection(NetCoreDbgSessionProcessCollection.Name)]
[Trait("Coverage", "Exclude")]
public sealed class LegacyBuildLogRelayTests
{
    private static readonly Type OutputType = LoadHost().GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.DapBuildOutput", throwOnError: true)!;
    private static readonly Type RelayType = LoadHost().GetType(
        "NetCoreDbg.Mcp.Stateless.LegacyBuildLog", throwOnError: true)!;
    private const BindingFlags StaticPrivate = BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;

    [Fact]
    public async Task Reader_ReportsEachLineWithTheStreamItCameFrom()
    {
        var observed = new List<(string Line, bool Stderr)>();
        var retained = await ReadAsync("a\r\nb\n\nc", (line, _) => { lock (observed) observed.Add((line, false)); return Task.CompletedTask; });

        Assert.Equal(["a", "b", "", "c"], observed.Select(item => item.Line));
        Assert.Equal("a\r\nb\n\nc", retained);
    }

    [Fact]
    public async Task Reader_ReportsStderrLinesAsTheErrorStream()
    {
        var observed = new List<(string Line, bool Stderr)>();
        await ReadAsync("warning NU1903: advisory\n", (line, stderr) => { lock (observed) observed.Add((line, stderr)); return Task.CompletedTask; },
            standardError: true);

        var item = Assert.Single(observed);
        Assert.Equal("warning NU1903: advisory", item.Line);
        Assert.True(item.Stderr);
    }

    [Fact]
    public async Task Reader_ReportsAnUnterminatedLastLineOnceAndRetainsTheWholeStream()
    {
        var observed = new List<string>();
        var retained = await ReadAsync("first\nsecond", (line, _) => { lock (observed) observed.Add(line); return Task.CompletedTask; });

        Assert.Equal(["first", "second"], observed);
        Assert.Equal("first\nsecond", retained);
    }

    [Fact]
    public async Task Reader_TruncatesARunawayLineAtTheReleasedBoundWithoutChangingWhatIsRetained()
    {
        var runaway = new string('x', 25_000);
        var observed = new List<string>();
        var retained = await ReadAsync(runaway + "\nshort\n",
            (line, _) => { lock (observed) observed.Add(line); return Task.CompletedTask; });

        var lines = observed.ToArray();
        Assert.Equal(2, lines.Length);
        Assert.Equal(new string('x', 10_000) + "...[truncated]", lines[0]);
        Assert.Equal("short", lines[1]);
        Assert.Equal(runaway + "\nshort\n", retained);
    }

    [Fact]
    public async Task Reader_MarksALineThatReachesTheBoundEvenWhenItsTerminatorFollows()
    {
        var observed = new List<string>();
        await ReadAsync(new string('y', 10_000) + "\n" + new string('z', 9_999) + "\n",
            (line, _) => { lock (observed) observed.Add(line); return Task.CompletedTask; });

        Assert.Equal([new string('y', 10_000) + "...[truncated]", new string('z', 9_999)], observed);
    }

    [Fact]
    public async Task Reader_ReplaysNothingAfterTheStreamEnds()
    {
        var observed = 0;
        await ReadAsync("one\ntwo\n", (_, _) => { Interlocked.Increment(ref observed); return Task.CompletedTask; });

        Assert.Equal(2, observed);
    }

    [Fact]
    public async Task Relay_ReportsTheFirstFiveHundredLinesWithTheirStreamLevel()
    {
        var sent = new List<(string Level, string Message)>();
        var relay = CreateRelay((level, message, _) =>
        {
            lock (sent) sent.Add((level, message));
            return Task.CompletedTask;
        });

        for (var line = 1; line <= 500; line++) await ObserveAsync(relay, $"line {line}", stderr: line % 2 == 0);

        Assert.Equal(500, sent.Count);
        Assert.Equal(("info", "line 1"), sent[0]);
        Assert.Equal(("warning", "line 2"), sent[1]);
        Assert.Equal(("info", "line 499"), sent[^2]);
    }

    [Fact]
    public async Task Relay_ReplacesTheNextLineWithOneTruncationNoticeThenStaysSilent()
    {
        var sent = new List<(string Level, string Message)>();
        var relay = CreateRelay((level, message, _) =>
        {
            lock (sent) sent.Add((level, message));
            return Task.CompletedTask;
        });

        for (var line = 1; line <= 502; line++) await ObserveAsync(relay, $"line {line}", stderr: true);

        Assert.Equal(501, sent.Count);
        Assert.Equal(("info", "... (501+ build lines, showing first 500)"), sent[^1]);
        Assert.DoesNotContain(sent, item => item.Message is "line 501" or "line 502");
    }

    [Fact]
    public async Task Relay_StopsSilentlyAfterTheFirstFailedWrite()
    {
        var sent = new List<string>();
        var attempts = 0;
        var relay = CreateRelay((_, message, _) =>
        {
            if (Interlocked.Increment(ref attempts) == 2) throw new IOException("pipe closed");
            lock (sent) sent.Add(message);
            return Task.CompletedTask;
        });

        for (var line = 1; line <= 5; line++) await ObserveAsync(relay, $"line {line}", stderr: false);

        Assert.Equal(["line 1"], sent);
        Assert.Equal(2, attempts);
    }

    [Fact]
    public async Task Relay_StopsQuietlyWhenTheRequestIsCancelledWithoutBreakingTheReader()
    {
        var sent = 0;
        var relay = CreateRelay((_, _, _) => { Interlocked.Increment(ref sent); return Task.CompletedTask; });
        using var cancelled = new CancellationTokenSource();
        cancelled.Cancel();

        await ObserveAsync(relay, "first", stderr: false, cancelled.Token);
        await ObserveAsync(relay, "second", stderr: false);

        Assert.Equal(0, sent);
    }

    [Fact]
    public async Task Relay_AbandonsAWriteThatOutlivesItsTwoSecondBoundAndStaysSilentAfterThat()
    {
        var attempts = 0;
        var relay = CreateRelay((_, _, token) =>
        {
            Interlocked.Increment(ref attempts);
            // Ignores its own bound: the relay must not wait for it either.
            return new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously).Task.WaitAsync(token);
        });

        var started = Stopwatch.StartNew();
        await ObserveAsync(relay, "slow", stderr: false);
        await ObserveAsync(relay, "next", stderr: false);

        Assert.True(started.Elapsed < TimeSpan.FromSeconds(10), $"reporting blocked for {started.Elapsed}");
        Assert.Equal(1, attempts);
    }

    [Fact]
    public async Task Relay_ReceivesOnlyBuildLinesAtOrAboveTheClientsCurrentLevel()
    {
        var channel = new DuplexChannel();
        using var bound = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var token = bound.Token;
        await using var server = McpServer.Create(channel.CreateServerTransport(), new McpServerOptions
        {
            ServerInfo = new Implementation { Name = "build-log-regression", Version = "1" },
        });
        _ = server.RunAsync(token);
        await using var client = await channel.CreateClientTransport().ConnectAsync(token);
        var relay = Activator.CreateInstance(RelayType, Instance, binder: null, args: [server, true], culture: null)!;
        var received = new List<(string Level, string Text)>();
        var id = 0;

        async Task<JsonNode?> RequestAsync(string method, JsonObject? parameters = null)
        {
            var requestId = new RequestId(++id);
            await client.SendMessageAsync(new JsonRpcRequest { Id = requestId, Method = method, Params = parameters }, token);
            while (true)
            {
                var message = await client.MessageReader.ReadAsync(token);
                if (message is JsonRpcNotification { Method: "notifications/message", Params: { } log })
                {
                    received.Add((log["level"]!.GetValue<string>(), log["data"]!.GetValue<string>()));
                    continue;
                }
                var response = Assert.IsType<JsonRpcResponse>(message);
                Assert.Equal(requestId, response.Id);
                return response.Result;
            }
        }

        var initialized = await RequestAsync("initialize", new JsonObject
        {
            ["protocolVersion"] = "2025-11-25",
            ["clientInfo"] = new JsonObject { ["name"] = "build-log-client", ["version"] = "1" },
            ["capabilities"] = new JsonObject(),
        });
        Assert.IsType<JsonObject>(initialized?["capabilities"]?["logging"]);
        await client.SendMessageAsync(new JsonRpcNotification { Method = "notifications/initialized" }, token);

        await ObserveAsync(relay, "visible by default", stderr: false, token);
        _ = await RequestAsync("logging/setLevel", new JsonObject { ["level"] = "warning" });
        await ObserveAsync(relay, "hidden at warning", stderr: false, token);
        await ObserveAsync(relay, "visible at warning", stderr: true, token);
        _ = await RequestAsync("logging/setLevel", new JsonObject { ["level"] = "error" });
        await ObserveAsync(relay, "hidden at error", stderr: true, token);
        _ = await RequestAsync("logging/setLevel", new JsonObject { ["level"] = "info" });
        await ObserveAsync(relay, "visible again", stderr: false, token);
        _ = await RequestAsync("ping");

        Assert.Equal([("info", "visible by default"), ("warning", "visible at warning"), ("info", "visible again")], received);
    }

    private static async Task<string> ReadAsync(string text, Func<string, bool, Task> observer, bool standardError = false)
    {
        var method = OutputType.GetMethod("ReadAsync", StaticPrivate)!;
        var stream = new MemoryStream(Encoding.UTF8.GetBytes(text));
        var task = Assert.IsAssignableFrom<Task<string>>(method.Invoke(null, [stream, observer, standardError]));
        return await task;
    }

    private static object CreateRelay(Func<string, string, CancellationToken, Task> send) =>
        Activator.CreateInstance(RelayType, BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public,
            binder: null, args: [send], culture: null)!;

    private static async Task ObserveAsync(object relay, string line, bool stderr, CancellationToken cancellationToken = default)
    {
        var task = Assert.IsAssignableFrom<Task>(RelayType.GetMethod("ObserveAsync", Instance)!
            .Invoke(relay, [line, stderr, cancellationToken]));
        await task;
    }

    private static Assembly LoadHost() => Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
}
