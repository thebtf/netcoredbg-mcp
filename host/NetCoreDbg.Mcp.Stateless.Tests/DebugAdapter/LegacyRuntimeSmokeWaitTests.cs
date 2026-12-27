using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Microsoft.Extensions.Time.Testing;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacyRuntimeSmokeWaitTests
{
    [Fact]
    public async Task ACompletedRunIsReadAtTheNextRequestedPoll()
    {
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", throwOnError: true)!;
        var clock = new FakeTimeProvider();
        var registry = type.GetConstructor(instance, null, [typeof(TimeProvider)], null)!.Invoke([clock]);
        var release = new TaskCompletionSource<JsonObject>(TaskCreationOptions.RunContinuationsAsynchronously);
        Func<JsonObject, CancellationToken, Task<JsonObject>> runner = (_, token) => release.Task.WaitAsync(token);
        var plan = new JsonObject { ["name"] = "gated-clock" };
        var started = (JsonObject)type.GetMethod("StartWithRunner", instance)!.Invoke(registry, [plan, "owner", runner, null])!;
        var runId = started["run_id"]!.GetValue<string>();
        using var guard = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var wait = (Task<JsonObject>)type.GetMethod("WaitForResultAsync", instance)!.Invoke(registry,
            [runId, "owner", 1500, 500, 0, 10, guard.Token])!;

        clock.Advance(TimeSpan.FromMilliseconds(100));
        release.SetResult(new JsonObject { ["status"] = "PASS", ["cleanup"] = new JsonObject { ["status"] = "PASS" } });
        var result = type.GetMethod("GetResult", instance)!;
        while ((bool?)((JsonObject)result.Invoke(registry, [runId, "owner"])!)["final"] != true)
        {
            guard.Token.ThrowIfCancellationRequested();
            await Task.Yield();
        }
        clock.Advance(TimeSpan.FromMilliseconds(399));
        Assert.False(wait.IsCompleted);
        clock.Advance(TimeSpan.FromMilliseconds(1));
        var observed = await wait.WaitAsync(guard.Token);
        Assert.Equal(runId, (string?)observed["run_id"]);
        Assert.True((bool?)observed["final"]);
        Assert.Equal("PASS", (string?)observed["result"]?["status"]);
    }

    [Fact]
    public async Task NonNegativeEventCountsAndWaitBoundsAcceptLargeCapsWithoutInvalidSetup()
    {
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var runsType = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", throwOnError: true)!;
        var facadeType = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFacade", throwOnError: true)!;
        var clock = new FakeTimeProvider();
        var registry = runsType.GetConstructor(instance, null, [typeof(TimeProvider)], null)!.Invoke([clock]);
        Func<JsonObject, CancellationToken, Task<JsonObject>> runner = (_, _) =>
            Task.FromResult(new JsonObject { ["status"] = "PASS", ["cleanup"] = new JsonObject { ["status"] = "PASS" } });
        var started = (JsonObject)runsType.GetMethod("StartWithRunner", instance)!
            .Invoke(registry, [new JsonObject(), "owner", runner, null])!;
        var runId = started["run_id"]!.GetValue<string>();
        using var guard = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var result = (JsonObject)runsType.GetMethod("GetResult", instance)!.Invoke(registry, [runId, "owner"])!;
        while ((bool?)result["final"] != true)
        {
            guard.Token.ThrowIfCancellationRequested();
            await Task.Yield();
            result = (JsonObject)runsType.GetMethod("GetResult", instance)!.Invoke(registry, [runId, "owner"])!;
        }
        Assert.Equal("PASS", (string?)result["status"]);
        var facade = facadeType.GetConstructor(instance, null, [runsType], null)!.Invoke([registry]);
        Dictionary<string, JsonElement> Arguments(object value) =>
            JsonSerializer.SerializeToElement(value).EnumerateObject().ToDictionary(p => p.Name, p => p.Value);

        var tail = (JsonObject)facadeType.GetMethod("Observe", instance)!
            .Invoke(facade, ["runtime_smoke_tail_events", Arguments(new { run_id = runId, limit = 256 }), "owner", null, null])!;
        Assert.Equal("PASS", (string?)tail["status"]);
        Assert.NotEmpty(Assert.IsType<JsonArray>(tail["events"]));

        var bundle = (JsonObject)facadeType.GetMethod("Observe", instance)!
            .Invoke(facade, ["runtime_smoke_evidence_bundle", Arguments(new { run_id = runId, event_limit = 129 }), "owner", null, null])!;
        Assert.Equal("PASS", (string?)bundle["status"]);
        Assert.Equal(129, (int?)bundle["event_cursor"]?["limit"]);

        var mark = (JsonObject)facadeType.GetMethod("Observe", instance)!
            .Invoke(facade, ["runtime_smoke_mark_event_cursor", Arguments(new { run_id = runId }), "owner", null, null])!;
        var cursor = mark["cursor"]!;
        var delta = (JsonObject)facadeType.GetMethod("Observe", instance)!
            .Invoke(facade, ["runtime_smoke_get_event_delta", Arguments(new { cursor, event_limit = 256 }), "owner", null, null])!;
        Assert.Equal("PASS", (string?)delta["status"]);
        Assert.Empty(Assert.IsType<JsonArray>(delta["events"]));
        Assert.Equal(256, (int?)delta["event_cursor"]?["limit"]);

        var waited = await (Task<JsonObject>)facadeType.GetMethod("WaitAsync", instance)!
            .Invoke(facade, [runId, "owner", Arguments(new { run_id = runId, timeout_ms = 60000, poll_interval_ms = 60000, event_limit = 129 }), guard.Token])!;
        Assert.Equal("PASS", (string?)waited["status"]);
        Assert.Equal(129, (int?)waited["event_cursor"]?["limit"]);

        var refused = (JsonObject)facadeType.GetMethod("Observe", instance)!
            .Invoke(facade, ["runtime_smoke_tail_events", Arguments(new { run_id = runId, limit = -1 }), "owner", null, null])!;
        Assert.Equal("INVALID_SETUP", (string?)refused["status"]);
    }
}
