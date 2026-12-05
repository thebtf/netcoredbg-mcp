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
    [Fact]
    public async Task CancelledCallerCannotLeaveAnIncompleteFrameOrSendWhileQueued()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var gate = host.GetType("NetCoreDbg.Mcp.Stateless.OutboundMcpFrameGate", throwOnError: true)!;
        var instance = Activator.CreateInstance(gate, nonPublic: true)!;
        var wrap = gate.GetMethod("Wrap", BindingFlags.Instance | BindingFlags.NonPublic)!;
        var wire = new DuplexChannel();
        await using var stdout = new HeldFirstWrite();
        var sender = new StreamServerTransport(wire.ServerInputStream, stdout);
        await using var server = McpServer.Create(sender, new McpServerOptions());
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        using var caller = new CancellationTokenSource();
        using var queued = new CancellationTokenSource();
        var send = (McpMessageHandler)wrap.Invoke(instance,
            [(McpMessageHandler)((context, ct) => sender.SendMessageAsync(context.JsonRpcMessage, ct))])!;
        var notification = new MessageContext(server, new JsonRpcNotification { Method = NotificationMethods.ProgressNotification });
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
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => blocked.WaitAsync(deadline.Token));
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => first.WaitAsync(deadline.Token));
            second = send(reply, deadline.Token);
            Assert.False(second.IsCompleted, "The admitted frame still owns stdout after its progress caller stops waiting.");
        }
        finally { stdout.Release.TrySetResult(); }
        await second.WaitAsync(deadline.Token);
        var frames = Encoding.UTF8.GetString(stdout.ToArray()).Split('\n', StringSplitOptions.RemoveEmptyEntries);
        Assert.Equal(2, frames.Length);
        Assert.Equal(NotificationMethods.ProgressNotification, JsonNode.Parse(frames[0])?["method"]?.GetValue<string>());
        Assert.Equal("operation", JsonNode.Parse(frames[1])?["id"]?.GetValue<string>());
    }

    [Fact]
    public void LinuxBirthUsesKernelStartTimeEvenWhenTheNameContainsClosingParentheses()
    {
        var prefix = "47 (adapter ) test) S " + string.Join(" ", Enumerable.Repeat("0", 18));
        Assert.Equal(7351, ControlledLinuxBirth.Parse(prefix + " 7351 12 341"));
        Assert.Throws<InvalidDataException>(() => ControlledLinuxBirth.Parse(prefix + " -1 7351 12"));
    }

    private sealed class HeldFirstWrite : MemoryStream
    {
        private bool _held;
        internal TaskCompletionSource PayloadWritten { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal TaskCompletionSource Release { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public override async ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default)
        {
            await base.WriteAsync(buffer, cancellationToken);
            if (_held) return;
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
