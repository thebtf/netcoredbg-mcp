using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using NetCoreDbg.Mcp.Host.Tests;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;
using Xunit.Abstractions;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

[Collection(NetCoreDbgSessionProcessCollection.Name)]
[Trait("Coverage", "Exclude")]
public sealed class LegacyExecutionProgressTests(ITestOutputHelper output)
{
    private static readonly Assembly Host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
    private static readonly Type Gate = Host.GetType("NetCoreDbg.Mcp.Stateless.OutboundMcpFrameGate", throwOnError: true)!;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;

    [Fact]
    public Task CancelledCallerCannotLeaveAnIncompleteFrameOrSendWhileQueued() =>
        AssertCancelledNotificationPreservesFramesAsync(NotificationMethods.ProgressNotification,
            new JsonObject { ["progressToken"] = "motion", ["progress"] = 50 });

    [Fact]
    public Task CancelledBuildLogCallerStopsWaitingWithoutBreakingStdout() =>
        AssertCancelledNotificationPreservesFramesAsync("notifications/message",
            new JsonObject { ["level"] = "info", ["data"] = "Building\nDone" });

    private static async Task AssertCancelledNotificationPreservesFramesAsync(string method, JsonObject payload)
    {
        var gate = Activator.CreateInstance(Gate, nonPublic: true)!;
        var wire = new DuplexChannel();
        await using var stdout = new HeldFirstWrite();
        var sender = new StreamServerTransport(wire.ServerInputStream, stdout);
        await using var server = McpServer.Create(sender, new McpServerOptions());
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        using var caller = new CancellationTokenSource();
        using var queued = new CancellationTokenSource();
        var replyEntered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var send = WrapSend(gate, (context, ct) =>
        {
            if (context.JsonRpcMessage is JsonRpcResponse) replyEntered.TrySetResult();
            return sender.SendMessageAsync(context.JsonRpcMessage, ct);
        });
        var notification = new MessageContext(server, new JsonRpcNotification { Method = method, Params = payload });
        var abandoned = new MessageContext(server, new JsonRpcNotification { Method = "abandoned" });
        var reply = new MessageContext(server, new JsonRpcResponse { Id = new RequestId("operation"), Result = new JsonObject() });
        var first = send(notification, caller.Token);
        Task second;
        try
        {
            await stdout.PayloadWritten.Task.WaitAsync(deadline.Token);
            var blocked = send(abandoned, queued.Token);
            caller.Cancel();
            queued.Cancel();
            var blockedCancellation = await Assert.ThrowsAnyAsync<OperationCanceledException>(() => blocked.WaitAsync(deadline.Token));
            Assert.Equal(queued.Token, blockedCancellation.CancellationToken);
            var firstCancellation = await Assert.ThrowsAnyAsync<OperationCanceledException>(() => first.WaitAsync(deadline.Token));
            Assert.True(firstCancellation.CancellationToken == caller.Token,
                "The admitted send must stop waiting on caller cancellation, before the watchdog expires.");
            second = send(reply, deadline.Token);
            Assert.False(replyEntered.Task.IsCompleted, "The reply must not reach the wrapped send while the notification owns stdout.");
        }
        finally { stdout.Release.TrySetResult(); }
        await second.WaitAsync(deadline.Token);
        Assert.True(replyEntered.Task.IsCompletedSuccessfully);
        Assert.EndsWith("\n", Encoding.UTF8.GetString(stdout.ToArray()));
        var frames = ReadFrames(stdout);
        Assert.Equal(2, frames.Length);
        Assert.Equal(method, frames[0]["method"]?.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(payload, frames[0]["params"]));
        Assert.Equal("operation", frames[1]["id"]?.GetValue<string>());
    }

    [Theory]
    [InlineData("before-sdk")]
    [InlineData("queued")]
    [InlineData("admitted")]
    [InlineData("tool-error")]
    public async Task ReleasedWire_TerminalProgressRequiresAnAdmittedSuccessfulReply(string scenario)
    {
        var gate = Activator.CreateInstance(Gate, nonPublic: true)!;
        var progressType = Host.GetType("NetCoreDbg.Mcp.Stateless.LegacyExecutionProgress", throwOnError: true)!;
        var operationId = new RequestId("operation");
        var cancelProcessed = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var initSent = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var staged = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var responseOffered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var replySent = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        var wire = new DuplexChannel();
        await using var stdout = new HeldFirstWrite(scenario == "queued" ? "test/blocker" : "\"progress\":100");
        await using var stdin = new StreamWriter(wire.ClientWriteStream, new UTF8Encoding(false)) { AutoFlush = true };
        var options = new McpServerOptions
        {
            Handlers = new McpServerHandlers
            {
                CallToolHandler = async (context, _) =>
                {
                    using var progress = (IDisposable)Activator.CreateInstance(progressType, Instance | BindingFlags.Public,
                        binder: null, args: [context.Server, context.Params.ProgressToken!.Value], culture: null)!;
                    progressType.GetMethod("Acknowledge", Instance)!.Invoke(progress, null);
                    Assert.Equal("2025-11-25", context.Server.NegotiatedProtocolVersion);
                    progressType.GetMethod("StageResult", Instance)!.Invoke(progress, [context, "stopped", "step", false, null, true]);
                    staged.TrySetResult();
                    if (scenario == "before-sdk") await cancelProcessed.Task.WaitAsync(deadline.Token);
                    return new CallToolResult
                    {
                        IsError = scenario == "tool-error",
                        Content = [new TextContentBlock { Text = "stopped" }],
                    };
                },
            },
        };
        options.Filters.Message.IncomingFilters.Add(next =>
        {
            var receive = (McpMessageHandler)Gate.GetMethod("WrapRequest", BindingFlags.Static | BindingFlags.NonPublic)!
                .Invoke(null, [next, deadline.Token])!;
            return async (context, ct) =>
            {
                await receive(context, ct);
                if (context.JsonRpcMessage is JsonRpcNotification { Method: NotificationMethods.CancelledNotification })
                    cancelProcessed.TrySetResult();
            };
        });
        options.Filters.Message.OutgoingFilters.Add(next =>
        {
            var send = WrapSend(gate, next);
            return async (context, ct) =>
            {
                var write = send(context, ct);
                if (context.JsonRpcMessage is JsonRpcResponse response && response.Id == operationId)
                    responseOffered.TrySetResult();
                await write;
                if (context.JsonRpcMessage is JsonRpcMessageWithId message)
                {
                    if (message.Id == new RequestId("init")) initSent.TrySetResult();
                    if (message.Id == operationId) replySent.TrySetResult();
                }
            };
        });
        await using var server = McpServer.Create(new StreamServerTransport(wire.ServerInputStream, stdout), options);
        _ = server.RunAsync(deadline.Token);
        Task? otherSend = null;
        try
        {
            await WriteAsync("""{"jsonrpc":"2.0","id":"init","method":"initialize","params":{"protocolVersion":"2025-11-25","clientInfo":{"name":"terminal-pair","version":"1"},"capabilities":{}}}""");
            await initSent.Task.WaitAsync(deadline.Token);
            await WriteAsync("""{"jsonrpc":"2.0","method":"notifications/initialized"}""");
            if (scenario == "queued")
            {
                otherSend = server.SendMessageAsync(new JsonRpcNotification { Method = "test/blocker" }, deadline.Token);
                await stdout.PayloadWritten.Task.WaitAsync(deadline.Token);
            }

            await WriteAsync("""{"jsonrpc":"2.0","id":"operation","method":"tools/call","params":{"name":"step_over","_meta":{"progressToken":"motion"}}}""");
            await staged.Task.WaitAsync(deadline.Token);
            if (scenario == "queued") await responseOffered.Task.WaitAsync(deadline.Token);
            if (scenario == "admitted")
            {
                await stdout.PayloadWritten.Task.WaitAsync(deadline.Token);
                await responseOffered.Task.WaitAsync(deadline.Token);
                otherSend = server.SendMessageAsync(new JsonRpcNotification { Method = "test/after" }, deadline.Token);
            }
            if (scenario != "tool-error")
            {
                await WriteAsync("""{"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":"operation"}}""");
                await cancelProcessed.Task.WaitAsync(deadline.Token);
            }
        }
        finally { stdout.Release.TrySetResult(); }
        await replySent.Task.WaitAsync(deadline.Token);
        if (otherSend is not null) await otherSend.WaitAsync(deadline.Token);

        var frames = ReadFrames(stdout).Skip(1).ToArray();
        var reply = Assert.Single(frames, frame => frame["id"]?.GetValue<string>() == "operation");
        if (scenario == "admitted")
        {
            Assert.Equal(3, frames.Length);
            Assert.Equal(NotificationMethods.ProgressNotification, frames[0]["method"]?.GetValue<string>());
            Assert.Equal("motion", frames[0]["params"]?["progressToken"]?.GetValue<string>());
            Assert.Equal(100, frames[0]["params"]?["progress"]?.GetValue<int>());
            Assert.Same(reply, frames[1]);
            Assert.Equal("stopped", reply["result"]?["content"]?[0]?["text"]?.GetValue<string>());
            Assert.Equal("test/after", frames[2]["method"]?.GetValue<string>());
        }
        else
        {
            Assert.Equal(scenario == "queued" ? 2 : 1, frames.Length);
            if (scenario == "queued") Assert.Equal("test/blocker", frames[0]["method"]?.GetValue<string>());
            Assert.Same(reply, frames[^1]);
            if (scenario == "tool-error")
            {
                Assert.True(reply["result"]?["isError"]?.GetValue<bool>());
            }
            else
            {
                Assert.Equal(0, reply["error"]?["code"]?.GetValue<int>());
                Assert.Equal("Request cancelled", reply["error"]?["message"]?.GetValue<string>());
            }
        }

        Task WriteAsync(string message) => stdin.WriteLineAsync(message.AsMemory(), deadline.Token);
    }

    private static McpMessageHandler WrapSend(object gate, McpMessageHandler next) =>
        (McpMessageHandler)Gate.GetMethod("Wrap", Instance)!.Invoke(gate, [next])!;

    private static JsonNode[] ReadFrames(MemoryStream stdout) => Encoding.UTF8.GetString(stdout.ToArray())
        .Split('\n', StringSplitOptions.RemoveEmptyEntries).Select(frame => JsonNode.Parse(frame)!).ToArray();

    [Fact]
    public void LinuxBirthUsesKernelStartTimeEvenWhenTheNameContainsClosingParentheses()
    {
        var prefix = "47 (adapter ) test) S " + string.Join(" ", Enumerable.Repeat("0", 18));
        Assert.Equal(7351, ControlledLinuxBirth.Parse(prefix + " 7351 12 341"));
        Assert.Throws<InvalidDataException>(() => ControlledLinuxBirth.Parse(prefix + " -1 7351 12"));
    }

    private sealed class HeldFirstWrite(string? holdMarker = null) : MemoryStream
    {
        private bool _held;
        internal TaskCompletionSource PayloadWritten { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal TaskCompletionSource Release { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public override async ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default)
        {
            await base.WriteAsync(buffer, cancellationToken);
            if (_held || (holdMarker is not null && !Encoding.UTF8.GetString(buffer.Span).Contains(holdMarker, StringComparison.Ordinal))) return;
            _held = true;
            PayloadWritten.TrySetResult();
            await Release.Task;
        }
    }

    [Theory]
    [InlineData("continue_execution", "continue", "continue-ack-held-stop", "continue-acknowledged", true)]
    [InlineData("step_over", "next", "post-ack-ignored-stops", "next-final-stop-gated", false)]
    [InlineData("step_into", "stepIn", "post-ack-ignored-stops", "next-final-stop-gated", false)]
    [InlineData("step_out", "stepOut", "post-ack-ignored-stops", "next-final-stop-gated", false)]
    public async Task ReleasedWire_ReportsProgressBeforeAndAfterTheOwnedStop(
        string tool, string command, string mode, string held, bool checkHeartbeat)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(35));
        var token = deadline.Token;
        await using var driver = await ModernMcpProcessDriver.StartFirstWireAsync(token, options: new ModernMcpStartOptions(
            HostArguments: ["--legacy-compat"],
            FixtureConfiguration: new FixtureConfiguration(LifecycleMode: "all-stop", NextResponseMode: mode)));
        try
        {
            await RunJourneyAsync(driver, tool, command, held, checkHeartbeat, token);
        }
        catch (Exception failure)
        {
            output.WriteLine(failure.ToString());
            throw;
        }
    }

    private static async Task RunJourneyAsync(ModernMcpFirstWireDriver driver, string tool, string command,
        string held, bool checkHeartbeat, CancellationToken token)
    {
        var initialized = Assert.IsType<JsonRpcResponse>(await driver.SendFirstRequestAsync("initialize", new JsonObject
        {
            ["protocolVersion"] = "2025-11-25",
            ["clientInfo"] = new JsonObject { ["name"] = "execution-progress", ["version"] = "1" },
            ["capabilities"] = new JsonObject(),
        }, new RequestId("init"), token));
        Assert.Equal("2025-11-25", initialized.Result?["protocolVersion"]?.GetValue<string>());
        await driver.SendNotificationAsync("notifications/initialized", token);

        var owner = new JsonObject { ["muxSessionId"] = "execution-owner" };
        var withProgress = new JsonObject { ["muxSessionId"] = "execution-owner", ["progressToken"] = "owned-step-token" };
        var received = new List<JsonObject>();
        var reached = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        void Observe(JsonRpcNotification notice)
        {
            if (notice.Method != NotificationMethods.ProgressNotification) return;
            var report = Assert.IsType<JsonObject>(notice.Params);
            received.Add(report);
            var message = report["message"]?.GetValue<string>();
            if (checkHeartbeat ? message?.StartsWith("Still waiting...", StringComparison.Ordinal) == true
                : message == "Waiting for stop event...")
                reached.TrySetResult();
        }

        Task<JsonRpcMessage> Call(string name, JsonObject args, JsonObject meta, string id,
            Action<JsonRpcNotification>? observe = null) => driver.SendFirstRequestAsync("tools/call", new JsonObject
            {
                ["name"] = name,
                ["arguments"] = args,
                ["_meta"] = meta.DeepClone(),
            }, new RequestId(id), token, timeout: TimeSpan.FromSeconds(20), observeNotification: observe);

        static JsonObject Payload(JsonRpcMessage message) => Assert.IsType<JsonObject>(
            ModernMcpProcessDriver.LegacyPayload(ModernMcpProcessDriver.RequireResult(Assert.IsType<JsonRpcResponse>(message))));
        var started = Payload(await Call("start_debug", new JsonObject
        {
            ["program"] = driver.InertProgramPath,
            ["pre_build"] = false,
            ["stop_at_entry"] = true,
        }, owner, "start"));
        Assert.True(started["data"]?["success"]?.GetValue<bool>());
        await driver.WaitForFixtureStopAsync(token);
        using var adapter = await driver.CaptureSingleAdapterAsync();

        try
        {
            _ = Payload(await Call("get_threads", new JsonObject(), owner, "threads"));
            var pending = Call(tool, new JsonObject(), withProgress, "owned-operation", Observe);
            bool reportedWhileHeld;
            try
            {
                await driver.WaitForFixtureRecordAsync(held, token);
                reportedWhileHeld = await Task.WhenAny(reached.Task, pending,
                    Task.Delay(TimeSpan.FromSeconds(checkHeartbeat ? 8 : 2), token)) == reached.Task && !pending.IsCompleted;
            }
            finally { driver.ReleaseNextResponse(); }
            var result = Payload(await pending);
            var repliesBeforeResult = received.Count;
            _ = Payload(await Call("get_debug_state", new JsonObject(), owner, "untokened-barrier", Observe));
            Assert.Equal(repliesBeforeResult, received.Count);
            Assert.Equal("stopped", result["state"]?.GetValue<string>());
            Assert.Single(await driver.ReadNativeActionsAsync(token), item => item.Command == command);
            Assert.True(reportedWhileHeld, "The requesting MCP client did not receive progress while the adapter held the stop.");
            Assert.All(received, report =>
            {
                Assert.Equal("owned-step-token", report["progressToken"]?.GetValue<string>());
                Assert.Equal(100, report["total"]?.GetValue<int>());
            });
            Assert.Equal(tool + "...", received[0]["message"]?.GetValue<string>());
            Assert.Equal("Waiting for stop event...", received[1]["message"]?.GetValue<string>());
            Assert.Equal("Program stopped: " + result["reason"]?.GetValue<string>(), received[^1]["message"]?.GetValue<string>());
            var values = received.Select(report => report["progress"]?.GetValue<int>()).ToArray();
            Assert.Equal(0, values[0]);
            Assert.Equal(100, values[^1]);
            Assert.All(values[1..^1], progress => Assert.Equal(30, progress));
            Assert.Equal(checkHeartbeat ? 4 : 3, values.Length);
        }
        finally
        {
            using var cleanup = new CancellationTokenSource(TimeSpan.FromSeconds(12));
            await driver.StopSingleLegacySessionAsync(owner, adapter, cleanup.Token);
        }
    }
}
