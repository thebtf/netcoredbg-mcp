using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// Which effect a run is allowed to call unknown. Only a dispatched evaluation whose outcome never
/// came back is unconfirmed; a PASS confirmed before a later probe's deadline (or a stop arriving
/// afterwards) must leave the run and the next admission clean. Observers here are inert: they
/// signal once and then await the run's own token, so nothing is executed and no target is used.
/// </summary>
public sealed class LegacyRuntimeSmokeEffectBookkeepingTests
{
    private const BindingFlags Any = BindingFlags.Instance | BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public;
    private const string Prefix = "NetCoreDbg.Mcp.Stateless.DebugAdapter.";

    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    private static readonly Type Effect = Production.GetType(Prefix + "LegacyRuntimeSmokeEffect", true)!;
    private static readonly Type Runs = Production.GetType(Prefix + "LegacyRuntimeSmokeRuns", true)!;
    private static readonly Type Runner = Production.GetType(Prefix + "LegacyRuntimeSmokeFileRunner", true)!;

    [Fact]
    public void ADispatchIsPendingUntilItsOutcomeIsObservedAndANewDispatchIsPendingAgain()
    {
        var effect = NewEffect();
        Assert.False(Flag("EvaluationDispatched", effect));
        Assert.False(Flag("EvaluationUnresolved", effect));

        Invoke("MarkEvaluationDispatched", effect);
        Assert.True(Flag("EvaluationDispatched", effect));
        Assert.True(Flag("EvaluationUnresolved", effect));

        Invoke("MarkEvaluationResolved", effect);
        Assert.True(Flag("EvaluationDispatched", effect));
        Assert.False(Flag("EvaluationUnresolved", effect));

        // A second evaluation on the same run is a new pending effect, not a lingering clearance.
        Invoke("MarkEvaluationDispatched", effect);
        Assert.True(Flag("EvaluationUnresolved", effect));
    }

    [Fact]
    public void ADeadlineWarnsAgainstRetryOnlyWhileTheEvaluationIsUnresolved()
    {
        string Reason(object? effect) => (string)Runner.GetMethod("TimeoutReason", BindingFlags.Static | BindingFlags.NonPublic)!
            .Invoke(null, [effect])!;
        var pending = NewEffect();
        Invoke("MarkEvaluationDispatched", pending);
        var confirmed = NewEffect();
        Invoke("MarkEvaluationDispatched", confirmed);
        Invoke("MarkEvaluationResolved", confirmed);

        Assert.Contains("Do not retry automatically", Reason(pending), StringComparison.Ordinal);
        Assert.Equal("elapsed time budget exhausted", Reason(confirmed));
        // No evaluation in the plan is the same clean reason as a confirmed one.
        Assert.Equal("elapsed time budget exhausted", Reason(null));
    }

    [Theory]
    [InlineData("pending")]
    [InlineData("pass")]
    [InlineData("fail")]
    public async Task ACancelledDirectRunContaminatesOnlyAnUnresolvedEvaluation(string state)
    {
        var effect = NewEffect();
        bool resolved = state != "pending";
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var plan = Plan(Evaluate("6 * 7"), Output("tail"));
        Func<JsonObject, CancellationToken, Task<JsonObject>> observer = async (probe, token) =>
        {
            if (Text(probe["kind"]) == "debug.evaluate")
            {
                Invoke("MarkEvaluationDispatched", effect);
                if (resolved)
                    return new JsonObject
                    {
                        ["name"] = "evaluation",
                        ["kind"] = "debug.evaluate",
                        ["status"] = state == "pass" ? "PASS" : "FAIL",
                        ["value"] = "42",
                        ["reason"] = state == "pass" ? null : "expected value did not match"
                    };
            }
            started.TrySetResult();
            await Task.Delay(Timeout.Infinite, token);
            return new JsonObject();
        };
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        using var cancellation = new CancellationTokenSource();
        var direct = (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, observer, "test", effect, cancellation.Token])!;
        await started.Task.WaitAsync(TimeSpan.FromSeconds(5));
        cancellation.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => direct);

        var cleanup = (JsonObject)Runs.GetMethod("CleanupContract", Any)!.Invoke(registry, ["test", null])!;
        Assert.Equal(!resolved, (bool?)cleanup["contaminated"]);
        Assert.Equal(resolved ? "PASS" : "FAIL", (string?)cleanup["status"]);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task AStoppedDurableRunHoldsTheNextAdmissionOnlyWhileTheEvaluationIsUnresolved(bool confirmed)
    {
        var effect = NewEffect();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var plan = Plan(Evaluate("6 * 7"));
        var dispatched = false;
        Func<JsonObject, CancellationToken, Task<JsonObject>> runner = async (_, token) =>
        {
            if (!dispatched)
            {
                dispatched = true;
                Invoke("MarkEvaluationDispatched", effect);
                if (confirmed) Invoke("MarkEvaluationResolved", effect);
                started.TrySetResult();
            }
            await Task.Delay(Timeout.Infinite, token);
            return new JsonObject();
        };
        var admission = (JsonObject)Runs.GetMethod("StartWithRunner", Any)!
            .Invoke(registry, [plan, "test", runner, effect])!;
        var id = (string)admission["run_id"]!;
        await started.Task.WaitAsync(TimeSpan.FromSeconds(5));
        var stopped = await (Task<JsonObject>)Runs.GetMethod("StopAsync", Any)!
            .Invoke(registry, [id, "test", CancellationToken.None])!;
        Assert.Equal("IMPASSE", (string?)stopped["status"]);
        Assert.Equal(confirmed ? "PASS" : "FAIL", (string?)stopped["cleanup"]!["status"]);
        // Only an unresolved evaluation warns against retrying and records the unknown effect.
        Assert.Equal(confirmed ? "runtime smoke run stopped" : "runtime smoke stopped; evaluation may have executed. Do not retry automatically.",
            (string?)stopped["reason"]);
        Assert.Equal(!confirmed, ((JsonArray?)stopped["cleanup"]!["failures"])?.Any(node => Text(node) == "evaluation outcome is unconfirmed") == true);
        var cleanup = (JsonObject)Runs.GetMethod("CleanupContract", Any)!.Invoke(registry, ["test", null])!;
        Assert.Equal(!confirmed, (bool?)cleanup["contaminated"]);
        // A confirmed evaluation leaves no effect behind: the next admission is not held.
        var next = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "test", null, CancellationToken.None])!;
        Assert.Equal(!confirmed, ((string?)next["reason"])!.Contains("cleanup is unconfirmed", StringComparison.Ordinal));
    }

    [Fact]
    public async Task ADeadlineExpiringAfterAConfirmedPassLeavesTheRunConfirmable()
    {
        // The reported path: an evaluation returns PASS, then a later probe runs out of the plan's
        // five-second budget. The run is still IMPASSE, but nothing about the evaluation is
        // unknown, so it must not be recorded as an unconfirmed effect.
        var effect = NewEffect();
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v2",
            ["budgets"] = new JsonObject { ["max_actions"] = 1, ["max_elapsed_seconds"] = 5 },
            ["cases"] = new JsonArray(new JsonObject
            {
                ["id"] = "deadline",
                ["transitions"] = new JsonArray(new JsonObject
                {
                    ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                    ["probes"] = new JsonArray(Evaluate("6 * 7"), Output("tail"))
                })
            })
        };
        Func<JsonObject, CancellationToken, Task<JsonObject>> observer = async (probe, token) =>
        {
            if (Text(probe["kind"]) == "debug.evaluate")
            {
                Invoke("MarkEvaluationDispatched", effect);
                return new JsonObject { ["name"] = "evaluation", ["kind"] = "debug.evaluate", ["status"] = "PASS", ["value"] = "42" };
            }
            await Task.Delay(Timeout.Infinite, token);
            return new JsonObject();
        };
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var result = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, observer, "test", effect, CancellationToken.None])!;

        Assert.Equal("IMPASSE", (string?)result["status"]);
        Assert.Equal("elapsed time budget exhausted", (string?)result["reason"]);
        Assert.Equal("PASS", (string?)result["cleanup"]!["status"]);
        Assert.Equal("PASS", (string?)result["cases"]![0]!["cleanup"]!["status"]);
        var cleanup = (JsonObject)Runs.GetMethod("CleanupContract", Any)!.Invoke(registry, ["test", null])!;
        Assert.False((bool?)cleanup["contaminated"]);
    }

    [Fact]
    public async Task TwoRowsForOneProjectionKeyAreRefusedBeforeProjection()
    {
        // Source-backed false positive for the duplicate-name finding. The v2 contract builds a
        // probe path from `kind` and `name` (`kind + "." + name`) and refuses a second path in the
        // same phase; the runner derives the after/diff key from the same two fields the same way.
        // A native plan accepts only the after phase, so two rows can never reach the projection
        // with one key and one rule over both maps is enough. No per-row bookkeeping is added.
        var plan = Plan(Evaluate("6 * 7"), Evaluate("6 * 8"));
        var run = Runner.GetMethod("RunAsync", BindingFlags.Static | BindingFlags.NonPublic, null,
            [typeof(JsonNode), typeof(CancellationToken), typeof(Func<JsonObject, CancellationToken, Task<JsonObject>>), Effect], null)!;
        var result = await (Task<JsonObject>)run.Invoke(null,
            [plan, CancellationToken.None, new Func<JsonObject, CancellationToken, Task<JsonObject>>((_, _) => Task.FromResult(new JsonObject())), NewEffect()])!;
        Assert.Equal("INVALID_SETUP", (string?)result["status"]);
        Assert.Contains("duplicate probe path", string.Concat(result["validation_errors"]!.AsArray().Select(Text)), StringComparison.Ordinal);
        Assert.Null(result["cases"]);
        // And the key the validator refuses is the key the projection would have used.
        Assert.Equal("debug.evaluate.evaluation", Runner.GetMethod("ProbeKey", BindingFlags.Static | BindingFlags.NonPublic)!
            .Invoke(null, [Evaluate("6 * 7")]));
    }

    [Theory]
    [InlineData(70UL, true)]
    [InlineData(71UL, false)]
    public async Task ProcessMetricDeltaRequiresTheSameProcessBirth(ulong afterBirth, bool sameLifetime)
    {
        var plan = Plan(new JsonObject
        {
            ["kind"] = "process.metric", ["name"] = "owned", ["phases"] = "both", ["pid"] = 17,
        });
        var admission = (JsonObject)Runner.GetMethod("Validate", Any)!.Invoke(null, [plan])!;
        Assert.Equal("PASS", (string?)admission["status"]);

        var samples = new Queue<(int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)>(
            [(17, 70, 4_194_304, 2_097_152), (17, afterBirth, 9_437_184, 4_194_304)]);
        Func<int?, CancellationToken, ValueTask<(int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)?>> capture =
            (pid, _) => ValueTask.FromResult<(int, ulong, ulong, ulong?)?>(pid == 17 ? samples.Dequeue() : null);
        var effect = NewEffect();
        Effect.GetProperty("ProcessMetric", Any)!.SetValue(effect, capture);
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var result = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "test", effect, CancellationToken.None])!;

        Assert.Equal(sameLifetime ? "PASS" : "BLOCKED", (string?)result["status"]);
        var probes = result["cases"]![0]!["transitions"]![0]!["probes"]!;
        Assert.Equal(4, (double?)probes["before"]![0]!["value"]!["working_set_mb"]);
        var observed = probes["after"]![0]!;
        if (sameLifetime)
        {
            Assert.Equal(5, (double?)observed["value"]!["working_set_delta_mb"]);
            Assert.Equal(2, (double?)observed["value"]!["private_bytes_delta_mb"]);
        }
        else Assert.Null(observed["value"]);
    }

    [Theory]
    [InlineData(true, true)]
    [InlineData(true, false)]
    [InlineData(false, false)]
    public async Task LegacyRuntimeSmoke_CaseMemoryThresholdUsesTheSumOfSameBirthTransitions(bool sameBirth, bool hasPrivate)
    {
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2",
             "metrics_thresholds":{"working_set_delta_mb":{"max":5.5},"private_bytes_delta_mb":{"min":4}},
             "cases":[{"id":"memory-limits","transitions":[
               {"id":"first","action":{"kind":"wait","idle_ms":1},"settle":{"idle_ms":0},"probes":[]},
               {"id":"second","action":{"kind":"noop"},"settle":{"idle_ms":0},"probes":[]}
             ]}]}
            """)!;
        const ulong mb = 1024 * 1024;
        ulong? Private(ulong value) => hasPrivate ? value * mb : null;
        var samples = new Queue<(int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)>(
            [(17, 70, 4 * mb, Private(4)), (17, 70, 7 * mb, Private(6)),
             (17, 70, 7 * mb, Private(6)), (17, sameBirth ? 70UL : 71UL, 11 * mb, Private(7))]);
        Func<int?, CancellationToken, ValueTask<(int, ulong, ulong, ulong?)?>> capture =
            (pid, _) => ValueTask.FromResult<(int, ulong, ulong, ulong?)?>(pid is null ? samples.Dequeue() : null);
        var effect = NewEffect();
        Effect.GetProperty("ProcessMetric", Any)!.SetValue(effect, capture);
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var result = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "test", effect, CancellationToken.None])!;

        Assert.Equal(sameBirth ? "FAIL" : "PASS", (string?)result["status"]);
        Assert.Equal(2, (int?)result["action_count"]);
        var row = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        Assert.Equal(sameBirth ? 7d : (double?)null, (double?)row?["metrics"]?["working_set_delta_mb"]);
        Assert.Equal(hasPrivate ? 3d : (double?)null, (double?)row?["metrics"]?["private_bytes_delta_mb"]);
        Assert.Equal(!hasPrivate, (bool?)row?["metrics"]?["partial"]);
        var transitions = Assert.IsType<JsonArray>(row?["transitions"]);
        Assert.Equal(3d, (double?)transitions[0]?["metrics"]?["working_set_delta_mb"]);
        Assert.Equal(sameBirth ? 4d : (double?)null, (double?)transitions[1]?["metrics"]?["working_set_delta_mb"]);
        var violations = Assert.IsType<JsonArray>(row?["failed_assertions"]);
        Assert.Equal(sameBirth ? (hasPrivate ? 2 : 1) : 0, violations.Count);
        if (sameBirth)
        {
            Assert.Equal("metric threshold exceeded", (string?)result["reason"]);
            Assert.Contains(violations, v => (string?)v?["metric"] == "working_set_delta_mb" &&
                (double?)v?["value"] == 7d && (double?)v?["threshold"]?["max"] == 5.5d);
        }
        if (hasPrivate)
            Assert.Contains(violations, v => (string?)v?["metric"] == "private_bytes_delta_mb" &&
                (double?)v?["value"] == 3d && (double?)v?["threshold"]?["min"] == 4d);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
    }

    [Theory]
    [InlineData(false, false, false)]
    [InlineData(false, true, false)]
    [InlineData(true, false, false)]
    [InlineData(true, true, false)]
    [InlineData(false, true, true)]
    public async Task LegacyRuntimeSmoke_CaseMemoryThresholdRejectsAnObservationThatReturnsAfterDeadline(
        bool inputConfidence, bool afterAction, bool withAfterProbe)
    {
        var plan = JsonNode.Parse("""
            {"schema":"netcoredbg.runtime_smoke.v2", "budgets":{"max_elapsed_seconds":2},
             "run_confidence":{"no_operator":true},
             "cases":[{"transitions":[{"action":{"kind":"noop"},"settle":{"idle_ms":0},"probes":[]}]}]}
            """)!;
        if (withAfterProbe) plan["cases"]![0]!["transitions"]![0]!["probes"]!.AsArray().Add(Output("tail"));
        var effect = NewEffect();
        int samples = 0, releases = 0, afterProbes = 0;
        var expired = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task ReturnAfterDeadline(CancellationToken token)
        {
            using var registration = token.Register(() => expired.TrySetResult());
            await expired.Task;
        }
        Func<int?, CancellationToken, ValueTask<(int, ulong, ulong, ulong?)?>> capture = async (_, token) =>
        {
            int sample = ++samples;
            if (!inputConfidence && sample == (afterAction ? 2 : 1)) await ReturnAfterDeadline(token);
            return (17, 70, 4_194_304UL * (ulong)sample, 2_097_152UL * (ulong)sample);
        };
        Func<string, string, bool, CancellationToken, Task<JsonObject>> window = async (_, _, after, token) =>
        {
            if (inputConfidence && after == afterAction) await ReturnAfterDeadline(token);
            return new JsonObject { ["status"] = "PASS" };
        };
        Effect.GetProperty("ProcessMetric", Any)!.SetValue(effect, capture);
        Effect.GetProperty("InputWindow", Any)!.SetValue(effect, window);
        Effect.GetProperty("InputRelease", Any)!.SetValue(effect, new Func<ValueTask>(() =>
        {
            releases++;
            return ValueTask.CompletedTask;
        }));
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        Func<JsonObject, CancellationToken, Task<JsonObject>> observe = (_, _) =>
        {
            afterProbes++;
            return Task.FromResult(new JsonObject { ["status"] = "PASS" });
        };
        var execution = (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, observe, "test", effect, CancellationToken.None])!;
        var result = await execution.WaitAsync(TimeSpan.FromSeconds(15));

        Assert.True(expired.Task.IsCompletedSuccessfully);
        Assert.Equal("IMPASSE", (string?)result["status"]);
        Assert.Equal("elapsed time budget exhausted", (string?)result["reason"]);
        Assert.Equal(afterAction ? 1 : 0, (int?)result["action_count"]);
        var row = Assert.Single(Assert.IsType<JsonArray>(result["cases"]));
        var transition = Assert.Single(Assert.IsType<JsonArray>(row?["transitions"]));
        Assert.Equal("IMPASSE", (string?)transition?["status"]);
        var actions = Assert.IsType<JsonArray>(transition?["actions"]);
        if (afterAction) Assert.Equal("PASS", (string?)Assert.Single(actions)?["status"]);
        else Assert.Empty(actions);
        Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?["after"]));
        Assert.Equal(0, afterProbes);
        if (!inputConfidence)
        {
            Assert.Null(transition?["metrics"]?["working_set_delta_mb"]);
            Assert.Equal("BLOCKED", (string?)transition?["metrics"]?["field_status"]?["working_set_delta_mb"]?["status"]);
        }
        else Assert.False((bool?)result["run_confidence"]?["product_verdict_allowed"]);
        Assert.Equal("PASS", (string?)result["cleanup"]?["status"]);
        Assert.Equal(1, releases);
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_OraclePackStopsBeforeDispatchingAfterAnUnknownEvaluation()
    {
        var pack = OraclePack("after", ("first", Evaluate("first effect")), ("second", Evaluate("second effect")));
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var effect = NewEffect();
        var dispatched = new List<string>();
        Func<JsonObject, CancellationToken, Task<JsonObject>> observer = (probe, _) =>
        {
            dispatched.Add((string)probe["expression"]!);
            Invoke("MarkEvaluationDispatched", effect);
            return Task.FromResult(new JsonObject
            {
                ["kind"] = "debug.evaluate", ["status"] = "IMPASSE", ["outcome_unknown"] = true,
                ["reason"] = "Evaluation may have executed. Do not retry automatically.",
            });
        };
        var response = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [Plan(pack), observer, "owner", effect, CancellationToken.None])!;
        Assert.Equal(["first effect"], dispatched);
        Assert.Equal("IMPASSE", (string?)response["status"]);
        Assert.Contains("Do not retry automatically", (string?)response["reason"], StringComparison.Ordinal);
        Assert.Equal("FAIL", (string?)response["cleanup"]?["status"]);
        var observation = response["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.True((bool?)observation?["outcome_unknown"]);
        var retained = Assert.Single(Assert.IsType<JsonArray>(observation?["value"]?["sources"]));
        Assert.Equal("first", (string?)retained?["id"]);
    }

    [Fact]
    public async Task LegacyRuntimeSmoke_OraclePackDoesNotShareBaselinesBetweenSameNamedSources()
    {
        JsonObject Probe() => new() { ["kind"] = "process.metric", ["pid"] = 17, ["name"] = "same", ["phase"] = "after" };
        var plan = Plan(OraclePack("both", ("first", Probe()), ("second", Probe())));
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var effect = NewEffect();
        const ulong mb = 1024 * 1024;
        var samples = new Queue<ulong>([4 * mb, 8 * mb, 9 * mb, 11 * mb]);
        Func<int?, CancellationToken, ValueTask<(int, ulong, ulong, ulong?)?>> capture =
            (pid, _) => ValueTask.FromResult<(int, ulong, ulong, ulong?)?>(pid == 17 ? (17, 70, samples.Dequeue(), null) : null);
        Effect.GetProperty("ProcessMetric", Any)!.SetValue(effect, capture);
        var response = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "owner", effect, CancellationToken.None])!;
        var phases = response["cases"]?[0]?["transitions"]?[0]?["probes"];
        var before = phases?["before"]?[0]?["value"]?["sources"];
        var after = phases?["after"]?[0]?["value"]?["sources"];
        Assert.Equal(4d, (double?)before?[0]?["value"]?["working_set_mb"]);
        Assert.Equal(8d, (double?)before?[1]?["value"]?["working_set_mb"]);
        Assert.Equal(5d, (double?)after?[0]?["value"]?["working_set_delta_mb"]);
        Assert.Equal(3d, (double?)after?[1]?["value"]?["working_set_delta_mb"]);
    }

    [Theory]
    [InlineData("stop")]
    [InlineData("caller")]
    [InlineData("deadline")]
    [InlineData("failed-rollback")]
    public async Task BaselineInterruptionRollsBackOnlyAcknowledgedRestores(string interruption)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        var files = Directory.CreateTempSubdirectory("ncd-044-baseline-");
        try
        {
            string Write(string name, string text)
            {
                var path = Path.Combine(files.FullName, name);
                File.WriteAllText(path, text);
                return path;
            }
            var first = Write("first.txt", "first baseline");
            var second = Write("second.txt", "second baseline");
            var target = Write("target.txt", "starting bytes");
            var untouched = Write("untouched.txt", "untouched bytes");
            JsonObject Restore(string id, string path, string source) => new()
            {
                ["id"] = id, ["kind"] = "fixture.restore", ["path"] = path, ["baseline_file"] = source,
            };
            var plan = Plan(Output("must-not-run"));
            plan["baseline"] = new JsonObject { ["steps"] = new JsonArray(
                Restore("first", target, first), Restore("second", target, second),
                new JsonObject { ["id"] = "wait-for-interruption", ["kind"] = "debug_hygiene_preflight" },
                Restore("must-not-run", untouched, second)) };
            if (interruption == "deadline") plan["budgets"] = new JsonObject { ["max_elapsed_seconds"] = 3 };
            var effect = NewEffect();
            Effect.GetProperty("FixtureProjectRoot", Any)!.SetValue(effect, files.FullName);
            var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            var hygiene = Effect.GetProperty("BaselineHygiene", Any)!;
            hygiene.SetValue(effect, typeof(LegacyRuntimeSmokeEffectBookkeepingTests).GetMethod(nameof(BaselineGate), Any)!
                .MakeGenericMethod(hygiene.PropertyType.GenericTypeArguments[0]).Invoke(null, [entered]));
            var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
            int probeCalls = 0;
            Func<JsonObject, CancellationToken, Task<JsonObject>> observer = (_, _) =>
            {
                probeCalls++;
                return Task.FromResult(new JsonObject { ["status"] = "PASS" });
            };
            using var caller = new CancellationTokenSource();
            var direct = (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
                .Invoke(registry, [plan, observer, "owner", effect, caller.Token])!;
            try
            {
                await entered.Task.WaitAsync(TimeSpan.FromSeconds(10));
                Assert.Equal("second baseline", File.ReadAllText(target));
                if (interruption == "failed-rollback") File.Delete(first);
                if (interruption is "stop" or "failed-rollback")
                    await (Task<(JsonObject? Result, bool HasPlanCleanup)>)Runs.GetMethod("StopActiveAsync", Any)!
                        .Invoke(registry, ["owner", CancellationToken.None])!;
                else if (interruption == "caller") caller.Cancel();

                JsonObject cleanup;
                var expectedAttempt = $"fixture.restore:{target}";
                if (interruption == "caller")
                {
                    await Assert.ThrowsAnyAsync<OperationCanceledException>(() => direct);
                    cleanup = Assert.IsType<JsonObject>(Effect.GetProperty("PlanCleanupEvidence", Any)!.GetValue(effect));
                }
                else
                {
                    var response = await direct.WaitAsync(TimeSpan.FromSeconds(10));
                    Assert.Equal("IMPASSE", Text(response["status"]));
                    Assert.Empty(Assert.IsType<JsonArray>(response["cases"]));
                    cleanup = Assert.IsType<JsonObject>(response["cleanup"]);
                    if (interruption == "deadline")
                    {
                        Assert.Equal("elapsed time budget exhausted", Text(response["reason"]));
                        Assert.Equal("IMPASSE", Text(response["baseline"]?["status"]));
                        Assert.Equal(new[] { "first", "second" }, response["baseline"]!["steps"]!.AsArray().Select(step => Text(step?["id"])));
                        Assert.Equal(new[] { expectedAttempt, expectedAttempt }, response["baseline"]!["cleanup"]!["attempted"]!.AsArray().Select(Text));
                    }
                    else Assert.True((bool?)response["stopped"]);
                }
                Assert.Equal(new[] { expectedAttempt, expectedAttempt }, cleanup["attempted"]!.AsArray().Select(Text));
                Assert.Equal(0, probeCalls);
                Assert.Equal("untouched bytes", File.ReadAllText(untouched));
                Assert.Equal("second baseline", File.ReadAllText(second));
                if (interruption == "failed-rollback")
                {
                    Assert.Equal("second baseline", File.ReadAllText(target));
                    Assert.Equal("FAIL", Text(cleanup["status"]));
                    var failure = Assert.Single(cleanup["failures"]!.AsArray());
                    Assert.Equal("baseline.cleanup", Text(failure?["kind"]));
                    Assert.Contains("fixture baseline read failed", Text(failure?["failures"]?[0]?["reason"]), StringComparison.Ordinal);
                }
                else
                {
                    Assert.Equal("first baseline", File.ReadAllText(target));
                    Assert.Equal("PASS", Text(cleanup["status"]));
                    Assert.Equal("first baseline", File.ReadAllText(first));
                }
            }
            finally
            {
                caller.Cancel();
                try { await direct.WaitAsync(TimeSpan.FromSeconds(10)); }
                catch (OperationCanceledException) { }
            }
        }
        finally { files.Delete(recursive: true); }
    }

    private static Func<T, CancellationToken, Task<JsonObject>> BaselineGate<T>(TaskCompletionSource entered) => async (_, token) =>
    {
        entered.TrySetResult();
        await Task.Delay(Timeout.Infinite, token);
        throw new InvalidOperationException("The baseline gate must be interrupted.");
    };

    [Fact]
    public async Task UnknownEvaluationOverrulesOtherFailuresWithoutLosingPartialEvidence()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        var missing = Path.Combine(Path.GetTempPath(), $"ncd-044-{Guid.NewGuid():N}.json");
        var plan = Plan(new JsonObject
        {
            ["kind"] = "file.json", ["phase"] = "before", ["name"] = "missing", ["path"] = missing, ["jsonpath"] = "$.value",
        }, Output("captured"), Evaluate("synthetic effect"), Output("must-not-run"));
        var effect = NewEffect();
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        var calls = new List<string?>();
        const string reason = "Evaluation may have executed. Do not retry automatically.";
        Func<JsonObject, CancellationToken, Task<JsonObject>> observer = (probe, _) =>
        {
            calls.Add(Text(probe["name"]));
            if (Text(probe["kind"]) == "debug.evaluate")
            {
                Invoke("MarkEvaluationDispatched", effect);
                return Task.FromResult(new JsonObject { ["status"] = "IMPASSE", ["reason"] = reason, ["outcome_unknown"] = true });
            }
            return Task.FromResult(new JsonObject { ["status"] = "PASS", ["value"] = "prior marker" });
        };
        var response = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, observer, "owner", effect, CancellationToken.None])!;
        var item = Assert.Single(response["cases"]!.AsArray());
        var transition = Assert.Single(item!["transitions"]!.AsArray());
        foreach (var row in new[] { response, item, transition })
            Assert.Equal(("IMPASSE", reason), (Text(row?["status"]), Text(row?["reason"])));
        Assert.Equal(new[] { "captured", "evaluation" }, calls);
        var before = Assert.Single(transition!["probes"]!["before"]!.AsArray());
        Assert.Equal(("FAIL", "json file missing"), (Text(before?["status"]), Text(before?["reason"])));
        Assert.Equal("prior marker", Text(transition["after"]?["output.since.captured"]));
        Assert.True((bool?)transition["probes"]?["after"]?[1]?["outcome_unknown"]);
        Assert.Equal("FAIL", Text(response["cleanup"]?["status"]));
        var cleanup = (JsonObject)Runs.GetMethod("CleanupContract", Any)!.Invoke(registry, ["owner", null])!;
        Assert.True((bool?)cleanup["contaminated"]);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task OraclePackRedactsObservedValuesAfterSelectingAndComparing(bool disagree)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        var files = Directory.CreateTempSubdirectory("ncd-044-oracle-");
        try
        {
            const string raw = """
                {"payload":{"password":"synthetic-one","rows":[{"access_token":"synthetic-two",
                "api_key":"synthetic-three","secret":"synthetic-four","screenshot_base64":"synthetic-five",
                "raw_tree":"synthetic-six","ui_tree":"synthetic-seven","window_tree":"synthetic-eight",
                "password_hint":"public marker"}]}}
                """;
            var path = Path.Combine(files.FullName, "marker.json");
            File.WriteAllText(path, raw);
            var peer = JsonNode.Parse(raw)!["payload"]!.DeepClone().AsObject();
            if (disagree) peer["password"] = "synthetic-different";
            var originalPeer = peer.DeepClone();
            var pack = OraclePack("after", ("file", new JsonObject
            {
                ["kind"] = "file.json", ["phase"] = "after", ["path"] = path, ["jsonpath"] = "$.payload",
            }), ("peer", Evaluate("synthetic oracle")));
            var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
            var observedPeer = new JsonObject { ["status"] = "PASS", ["value"] = peer };
            Func<JsonObject, CancellationToken, Task<JsonObject>> observer = (_, _) => Task.FromResult(observedPeer);
            var response = await (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
                .Invoke(registry, [Plan(pack), observer, "owner", NewEffect(), CancellationToken.None])!;
            Assert.Equal(disagree ? "BLOCKED" : "PASS", Text(response["status"]));
            var oracle = response["cases"]![0]!["transitions"]![0]!["probes"]!["after"]![0]!;
            string? Hint(JsonNode? value) => Text(value?["rows"]?[0]?["password_hint"]);
            var sources = oracle["value"]!["sources"]!.AsArray();
            Assert.Equal(new[] { "file", "peer" }, sources.Select(source => Text(source?["id"])));
            Assert.All(sources, source => Assert.Equal("public marker", Hint(source?["value"])));
            if (disagree)
            {
                Assert.Equal("DISAGREEING_SOURCES", Text(oracle["classification"]));
                Assert.Equal("public marker", Hint(oracle["value"]?["source_values"]?["file"]));
                Assert.Equal("public marker", Hint(oracle["requested"]?["source_values"]?["peer"]));
            }
            Assert.DoesNotContain("synthetic-", response.ToJsonString(), StringComparison.Ordinal);
            Assert.Equal(raw, File.ReadAllText(path));
            Assert.True(JsonNode.DeepEquals(originalPeer, observedPeer["value"]));
        }
        finally { files.Delete(recursive: true); }
    }

    private static JsonObject OraclePack(string phase, params (string Id, JsonObject Probe)[] sources) => new()
    {
        ["kind"] = "oracle_pack", ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1", ["id"] = "pack",
        ["phase"] = phase, ["status"] = "PASS", ["checks"] = new JsonArray(),
        ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32768 },
        ["sources"] = new JsonArray(sources.Select(source => (JsonNode)new JsonObject
        {
            ["id"] = source.Id, ["probe"] = source.Probe,
        }).ToArray()),
    };

    private static object NewEffect() => Activator.CreateInstance(Effect, nonPublic: true)!;

    private static void Invoke(string method, object effect) => Effect.GetMethod(method, Any)!.Invoke(effect, null);

    private static bool Flag(string name, object effect) => (bool)Effect.GetProperty(name, Any)!.GetValue(effect)!;

    private static JsonObject Evaluate(string expression) => new()
    { ["kind"] = "debug.evaluate", ["phase"] = "after", ["name"] = "evaluation", ["expression"] = expression };

    private static JsonObject Output(string name) => new()
    { ["kind"] = "output.since", ["phase"] = "after", ["name"] = name };

    private static JsonObject Plan(params JsonObject[] probes) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.v2",
        ["cases"] = new JsonArray(new JsonObject
        {
            ["id"] = "effect",
            ["transitions"] = new JsonArray(new JsonObject
            {
                ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                ["probes"] = new JsonArray(probes)
            })
        })
    };

    private static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
}
