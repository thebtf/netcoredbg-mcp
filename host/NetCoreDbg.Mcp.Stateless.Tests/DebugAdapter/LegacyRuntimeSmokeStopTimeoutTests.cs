using System.Reflection;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Time.Testing;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacyRuntimeSmokeStopTimeoutTests
{
    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task OnlyAnActualStopDeadlineRequiresOwnerCleanupAfterTheLateResult(bool cleanupPassed)
    {
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", throwOnError: true)!;
        var clock = new FakeTimeProvider();
        var registry = type.GetConstructor(instance, null, [typeof(TimeProvider)], null)!.Invoke([clock]);
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource<JsonObject>(TaskCreationOptions.RunContinuationsAsynchronously);
        int cancellations = 0, resets = 0;
        async Task<JsonObject> Run(JsonObject _, CancellationToken token)
        {
            using var cancellation = token.Register(() => Interlocked.Increment(ref cancellations));
            entered.TrySetResult();
            return await release.Task;
        }
        object Call(string operation, params object?[] args) => type.GetMethod(operation, instance)!.Invoke(registry, args)!;
        Task<JsonObject> Stop(string id, CancellationToken token) => (Task<JsonObject>)Call("StopAsync", id, "owner", token);
        JsonObject Get(string id) => (JsonObject)Call("GetResult", id, "owner");
        JsonObject Tail(string id) => (JsonObject)Call("TailEvents", id, "owner", 0, 10);
        JsonObject Cleanup(string owner) => (JsonObject)Call("CleanupContract", owner, (Action)(() => resets++));
        JsonObject Start() => (JsonObject)Call("StartWithRunner", new JsonObject(), "owner", (Func<JsonObject, CancellationToken, Task<JsonObject>>)Run, null);
        string runId = Start()["run_id"]!.GetValue<string>();
        using var guard = new CancellationTokenSource(TimeSpan.FromSeconds(10));
        try
        {
            await entered.Task.WaitAsync(guard.Token);
            using var caller = new CancellationTokenSource();
            var cancelledWait = Stop(runId, caller.Token);
            caller.Cancel();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => cancelledWait);
            Assert.False((bool?)Get(runId)["contaminated"] == true);
            Assert.DoesNotContain(Tail(runId)["events"]!.AsArray(), row => (string?)row?["kind"] == "stop_timeout");

            var join = Stop(runId, guard.Token);
            clock.Advance(TimeSpan.FromSeconds(5));
            var timeout = await join.WaitAsync(guard.Token);
            Assert.False((bool?)timeout["final"]);
            Assert.Equal("STOPPING", (string?)timeout["status"]);
            Assert.True((bool?)timeout["contaminated"]);
            Assert.Equal("runtime_smoke_cleanup_contract", (string?)timeout["cleanup_contract"]?["next_action"]);
            Assert.Single(Tail(runId)["events"]!.AsArray(), row => (string?)row?["kind"] == "stop_timeout");
            Assert.Equal(1, Volatile.Read(ref cancellations));
            Assert.Equal("BLOCKED", (string?)Cleanup("owner")["status"]);
            Assert.Equal(0, resets);

            release.TrySetResult(Result(cleanupPassed));
            JsonObject late;
            while ((bool?)(late = Get(runId))["final"] != true)
            {
                guard.Token.ThrowIfCancellationRequested();
                await Task.Yield();
            }
            Assert.Equal(cleanupPassed ? "PASS" : "FAIL", (string?)late["cleanup"]?["status"]);
            Assert.True((bool?)late["contaminated"]);
            Assert.Equal("BLOCKED", (string?)Start()["status"]);
            Assert.Equal("FAIL", (string?)Cleanup("foreign")["status"]);
            Assert.Equal(0, resets);
            Assert.Equal(cleanupPassed ? "PASS" : "FAIL", (string?)Cleanup("owner")["status"]);
            Assert.Equal(cleanupPassed ? 1 : 0, resets);
            Assert.Single(Tail(runId)["events"]!.AsArray(), row => (string?)row?["kind"] == "stop_timeout");
            if (cleanupPassed)
            {
                Assert.NotEqual(runId, (string?)Start()["run_id"]);
                Cleanup("owner");
                Assert.Equal(1, resets);
            }
            else Assert.Equal("BLOCKED", (string?)Start()["status"]);
        }
        finally { release.TrySetResult(Result(cleanupPassed)); }
    }

    private static JsonObject Result(bool passed) => new()
    {
        ["status"] = passed ? "PASS" : "FAIL",
        ["cleanup"] = new JsonObject
        {
            ["status"] = passed ? "PASS" : "FAIL", ["failures"] = passed ? new JsonArray() : new JsonArray("cleanup remains unconfirmed"),
        },
    };
}
