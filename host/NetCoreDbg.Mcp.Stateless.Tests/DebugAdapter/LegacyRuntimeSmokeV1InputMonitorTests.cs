using System.Linq.Expressions;
using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacyRuntimeSmokeV1InputMonitorTests
{
    private const BindingFlags Any = BindingFlags.Instance | BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public;
    private const string Prefix = "NetCoreDbg.Mcp.Stateless.DebugAdapter.";
    private const string Operation = "runtime.input_monitor.check";
    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
    private static readonly Type Runner = Production.GetType(Prefix + "LegacyRuntimeSmokeFileRunner", true)!;
    private static readonly Type Runs = Production.GetType(Prefix + "LegacyRuntimeSmokeRuns", true)!;
    private static readonly Type Effect = Production.GetType(Prefix + "LegacyRuntimeSmokeEffect", true)!;

    [Theory]
    [InlineData(null, "index:0")]
    [InlineData("named-transition", "named-transition")]
    public async Task MatchingNamedStepsUseOneObservedWindowAndReleaseIt(string? transitionId, string observerId)
    {
        var observer = new Observer();
        var plan = Plan(Step(" before_action ", transitionId: transitionId),
            Step("after_action", transitionIndex: transitionId is null ? 0 : 1, transitionId: transitionId));
        var validation = (JsonObject)Runner.GetMethod("Validate", Any)!.Invoke(null, [plan])!;

        Assert.Equal("PASS", (string?)validation["status"]);
        Assert.True((bool?)validation["can_run"]);
        var result = await Run(plan, CreateEffect(observer));

        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Collection(result["completed_steps"]!.AsArray(),
            before => AssertObservation(before, "before_action", 1),
            after => AssertObservation(after, "after_action", 2));
        Assert.Equal(new[] { ("case-a", observerId, false), ("case-a", observerId, true) }, observer.Windows);
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task OnlyTheMatchingAfterConsumesTheWindowAndItCannotBeReused()
    {
        var observer = new Observer();
        var effect = CreateEffect(observer);
        var plan = Plan(Step("before_action"));
        plan["stop_on_first_failed_assertion"] = false;
        plan["assertions"] = new JsonArray(
            Step("after_action", caseId: "case-b"),
            Step("after_action", transitionIndex: 1),
            Step("after_action", transitionId: "index:0"),
            Step("after_action", transitionIndex: null),
            Step("after_action"),
            Step("after_action"));

        var result = await Run(plan, effect);

        Assert.Equal("FAIL", (string?)result["status"]);
        Assert.Collection(result["completed_steps"]!.AsArray(),
            before => AssertObservation(before, "before_action", 1),
            wrongCase => AssertRefused(wrongCase, "input monitor missing active window"),
            wrongTransition => AssertRefused(wrongTransition, "input monitor missing active window"),
            wrongIdentityKind => AssertRefused(wrongIdentityKind, "input monitor missing active window"),
            missingTransition => AssertRefused(missingTransition, "input monitor missing transition identity"),
            after => AssertObservation(after, "after_action", 2),
            repeated => AssertRefused(repeated, "input monitor missing active window"));
        Assert.Equal(new[] { ("case-a", "index:0", false), ("case-a", "index:0", true) }, observer.Windows);
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task AnOversizedAfterIndexCannotConsumeTheLargestSupportedIndex()
    {
        var observer = new Observer();
        var before = Step("before_action");
        before["args"]!["transition_index"] = long.MaxValue;
        var after = Step("after_action");
        after["args"]!["transition_index"] = JsonNode.Parse("9223372036854775808");
        var result = await Run(Plan(before, after), CreateEffect(observer));

        Assert.Equal("BLOCKED", (string?)result["status"]);
        AssertRefused(result["completed_steps"]?[1], "input monitor missing transition identity");
        Assert.Equal(("case-a", "index:9223372036854775807", false), Assert.Single(observer.Windows));
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task AnUnfinishedWindowIsReleasedAndDoesNotCarryIntoAnotherRun()
    {
        var observer = new Observer();
        var effect = CreateEffect(observer);
        var beforeOnly = await Run(Plan(Step("before_action")), effect);
        AssertObservation(Assert.Single(beforeOnly["completed_steps"]!.AsArray()), "before_action", 1);

        var nextRun = await Run(Plan(Step("after_action")), effect);

        Assert.Equal("BLOCKED", (string?)nextRun["status"]);
        AssertRefused(Assert.Single(nextRun["completed_steps"]!.AsArray()), "input monitor missing active window");
        Assert.Equal(("case-a", "index:0", false), Assert.Single(observer.Windows));
        Assert.Equal(1, observer.Releases);
    }

    [Theory]
    [InlineData("not-a-window", "case-a", "input monitor unsupported window")]
    [InlineData("before_action", " ", "input monitor missing case identity")]
    public async Task InvalidOperandsAreRefusedWithoutOpeningAnObserver(string window, string caseId, string reason)
    {
        var observer = new Observer();
        var result = await Run(Plan(Step(window, caseId)), CreateEffect(observer));

        Assert.Equal("BLOCKED", (string?)result["status"]);
        AssertRefused(Assert.Single(result["completed_steps"]!.AsArray()), reason);
        Assert.Empty(observer.Windows);
        Assert.Equal(0, observer.Releases);
    }

    [Fact]
    public async Task LinuxReportsActualObserverUnavailability()
    {
        if (!OperatingSystem.IsLinux()) return;
        var result = await Run(Plan(Step("before_action"), Step("after_action")), CreateEffect());

        Assert.Equal("BLOCKED", (string?)result["status"]);
        var step = Assert.Single(result["completed_steps"]!.AsArray());
        AssertRefused(step, "runtime input monitor requires a Windows desktop session");
        Assert.Equal("before_action", (string?)step?["result"]?["window"]);
        Assert.Equal("monitor_unavailable", (string?)step?["result"]?["basis"]);
    }

    [Fact]
    public async Task ADirtiedWindowRetainsItsObservationAndFailsTheScenario()
    {
        var observer = new Observer { DirtyAfter = true };
        var result = await Run(Plan(Step("before_action"), Step("after_action")), CreateEffect(observer));

        Assert.Equal("FAIL", (string?)result["status"]);
        var after = result["completed_steps"]?[1];
        Assert.Equal("FAIL", (string?)after?["status"]);
        Assert.Equal("DIRTY", (string?)after?["result"]?["status"]);
        Assert.Equal("controlled", (string?)after?["result"]?["basis"]);
        Assert.Equal(2, (int?)after?["result"]?["monitor"]?["sequence"]);
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task ARefusedAfterKeepsItsBackendReasonAndReleasesDespiteCleanupFailure()
    {
        var observer = new Observer { RefuseAfter = true };
        var result = await Run(Plan(Step("before_action"), Step("after_action")), CreateEffect(observer, failCleanup: true));

        Assert.Equal("FAIL", (string?)result["status"]);
        var step = result["completed_steps"]?[1];
        AssertRefused(step, "input observer event queue stalled");
        Assert.Equal("monitor_unavailable", (string?)step?["result"]?["basis"]);
        Assert.Equal("FAIL", (string?)result["cleanup"]?["status"]);
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task CancellationDuringAfterReleasesTheOriginalObserver()
    {
        using var cancel = new CancellationTokenSource();
        var observer = new Observer { HoldAfter = true };
        var run = Run(Plan(Step("before_action"), Step("after_action")), CreateEffect(observer), cancel.Token);
        try { await observer.AfterEntered.Task.WaitAsync(TimeSpan.FromSeconds(5)); }
        finally { cancel.Cancel(); }
        var result = await run.WaitAsync(TimeSpan.FromSeconds(5));

        Assert.True((bool?)result["stopped"]);
        Assert.Empty(result["completed_steps"]!.AsArray());
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task HostShutdownCancelsTheDirectRunAndWaitsForObserverRelease()
    {
        var released = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var observer = new Observer { HoldAfter = true, ReleaseGate = released.Task };
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var plan = Plan(Step("before_action"), Step("after_action"));
        var run = (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "v1-input-monitor", CreateEffect(observer), CancellationToken.None])!;
        var timeout = TimeSpan.FromSeconds(5);
        await observer.AfterEntered.Task.WaitAsync(timeout);
        var closing = (Task)Runs.GetMethod("CloseAsync", Any)!.Invoke(registry, [CancellationToken.None])!;
        try
        {
            await observer.ReleaseEntered.Task.WaitAsync(timeout);
            Assert.False(closing.IsCompleted);
        }
        finally { released.TrySetResult(); }
        await closing.WaitAsync(timeout);
        Assert.True((bool?)(await run.WaitAsync(timeout))["stopped"]);
        Assert.Equal(1, observer.Releases);
    }

    [Fact]
    public async Task AnUnconfirmedObserverReleaseFailsCleanup()
    {
        var observer = new Observer { FailRelease = true };
        var result = await Run(Plan(Step("before_action"), Step("after_action")), CreateEffect(observer));

        Assert.Equal("FAIL", (string?)result["status"]);
        Assert.Equal("FAIL", (string?)result["cleanup"]?["status"]);
        var failure = Assert.Single(result["cleanup"]!["failures"]!.AsArray());
        Assert.Equal(Operation, (string?)failure?["operation"]);
        Assert.Equal("observer shutdown unconfirmed", (string?)failure?["reason"]);
        Assert.Equal(1, observer.Releases);
    }

    private static void AssertObservation(JsonNode? step, string window, int sequence)
    {
        Assert.Equal(Operation, (string?)step?["name"]);
        Assert.Equal("PASS", (string?)step?["status"]);
        Assert.Equal(window, (string?)step?["result"]?["window"]);
        Assert.Equal("controlled", (string?)step?["result"]?["basis"]);
        Assert.Equal(sequence, (int?)step?["result"]?["monitor"]?["sequence"]);
    }

    private static void AssertRefused(JsonNode? step, string reason)
    {
        Assert.Equal(Operation, (string?)step?["name"]);
        Assert.Equal("BLOCKED", (string?)step?["status"]);
        Assert.Equal(reason, (string?)step?["result"]?["reason"]);
        Assert.Null(step?["result"]?["monitor"]);
    }

    private static JsonObject Plan(params JsonObject[] steps) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.v1",
        ["steps"] = new JsonArray(steps),
    };

    private static JsonObject Step(string window, string caseId = "case-a", int? transitionIndex = 0, string? transitionId = null) => new()
    {
        ["name"] = Operation,
        ["args"] = new JsonObject
        {
            ["window"] = window, ["case_id"] = caseId,
            ["transition_id"] = transitionId, ["transition_index"] = transitionIndex,
        },
    };

    private static Task<JsonObject> Run(JsonObject plan, object effect, CancellationToken token = default)
    {
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        return (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "v1-input-monitor", effect, token])!;
    }

    private static object CreateEffect(Observer? observer = null, bool failCleanup = false)
    {
        var effect = Activator.CreateInstance(Effect, nonPublic: true)!;
        if (observer is not null)
        {
            Effect.GetProperty("InputWindow", Any)!.SetValue(effect,
                new Func<string, string, bool, CancellationToken, Task<JsonObject>>(observer.Window));
            Effect.GetProperty("InputRelease", Any)!.SetValue(effect, new Func<ValueTask>(observer.Release));
        }
        var scope = Production.GetType(Prefix + "LegacySmokeV1Scope", true)!;
        var constructor = scope.GetConstructors(Any).Single(item => item.GetParameters().Length == 3);
        var cleanupType = constructor.GetParameters()[2].ParameterType;
        var cleanupSignature = cleanupType.GetMethod("Invoke")!;
        var cleanupResult = cleanupSignature.ReturnType.GetGenericArguments()[0];
        var observation = Activator.CreateInstance(cleanupResult, Any, null,
            [null, null, null, Array.Empty<string>(), Array.Empty<string>(), Array.Empty<string>()], null);
        var completed = typeof(Task).GetMethod(nameof(Task.FromResult))!.MakeGenericMethod(cleanupResult).Invoke(null, [observation]);
        var body = failCleanup
            ? Expression.Throw(Expression.Constant(new InvalidOperationException("cleanup failed")), cleanupSignature.ReturnType)
            : (Expression)Expression.Constant(completed, cleanupSignature.ReturnType);
        var cleanup = Expression.Lambda(cleanupType, body,
            cleanupSignature.GetParameters().Select(parameter => Expression.Parameter(parameter.ParameterType))).Compile();
        Effect.GetProperty("V1", Any)!.SetValue(effect, constructor.Invoke([null, null, cleanup]));
        return effect;
    }

    private sealed class Observer
    {
        internal List<(string CaseId, string TransitionId, bool After)> Windows { get; } = [];
        internal bool RefuseAfter { get; init; }
        internal bool DirtyAfter { get; init; }
        internal bool HoldAfter { get; init; }
        internal bool FailRelease { get; init; }
        internal Task? ReleaseGate { get; init; }
        internal TaskCompletionSource ReleaseEntered { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal TaskCompletionSource AfterEntered { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal int Releases { get; private set; }

        internal async Task<JsonObject> Window(string caseId, string transitionId, bool after, CancellationToken token)
        {
            Windows.Add((caseId, transitionId, after));
            string window = after ? "after_action" : "before_action";
            if (after && HoldAfter)
            {
                AfterEntered.TrySetResult();
                await Task.Delay(Timeout.InfiniteTimeSpan, token);
            }
            if (after && RefuseAfter) return new JsonObject
            {
                ["status"] = "BLOCKED", ["window"] = window, ["basis"] = "monitor_unavailable",
                ["reason"] = "input observer event queue stalled",
            };
            return new JsonObject
            {
                ["status"] = after && DirtyAfter ? "DIRTY" : "PASS", ["window"] = window, ["basis"] = "controlled",
                ["monitor"] = new JsonObject { ["sequence"] = Windows.Count },
            };
        }

        internal ValueTask Release()
        {
            Releases++;
            if (FailRelease) throw new TimeoutException("observer shutdown unconfirmed");
            ReleaseEntered.TrySetResult();
            return ReleaseGate is { } gate ? new ValueTask(gate) : ValueTask.CompletedTask;
        }
    }
}
