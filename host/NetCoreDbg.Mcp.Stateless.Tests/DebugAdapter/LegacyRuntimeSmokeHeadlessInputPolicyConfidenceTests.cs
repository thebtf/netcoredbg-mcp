using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacyRuntimeSmoke_HeadlessInputPolicyConfidenceTests
{
    private const BindingFlags Any = BindingFlags.Instance | BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public;
    private const string Prefix = "NetCoreDbg.Mcp.Stateless.DebugAdapter.";

    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    private static readonly Type Effect = Production.GetType(Prefix + "LegacyRuntimeSmokeEffect", true)!;
    private static readonly Type Runs = Production.GetType(Prefix + "LegacyRuntimeSmokeRuns", true)!;
    private static readonly Type Runner = Production.GetType(Prefix + "LegacyRuntimeSmokeFileRunner", true)!;

    [Fact]
    public void ANoOperatorPlanValidatesWithoutAcquiringAnObserver()
    {
        using var marker = new OwnedMarker();
        var validation = (JsonObject)Runner.GetMethod("Validate", Any)!.Invoke(null, [NoOperatorPlan(marker.Path)])!;

        Assert.Equal("PASS", (string?)validation["status"]);
        Assert.True((bool?)validation["can_run"], validation.ToJsonString());
        Assert.Null(validation["run_confidence"]);
        Assert.Empty(Assert.IsType<JsonArray>(validation["validation_errors"]));
        Assert.Equal("netcoredbg.runtime_smoke.v2", (string?)validation["accepted_schema_values"]?[1]);
    }

    [Fact]
    public async Task AnUnavailableObserverOpenRefusesBeforeAnyProbeOrAction()
    {
        if (!OperatingSystem.IsLinux()) return;
        using var marker = new OwnedMarker();
        var result = await Run(NoOperatorPlan(marker.Path), null);

        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal(0, (int?)result["action_count"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("UNPROVEN", (string?)confidence["classification"]);
        Assert.False((bool?)confidence["product_verdict_allowed"]);
        Assert.Equal("monitor_unavailable", (string?)confidence["basis"]);
        Assert.Equal("UNPROVEN", (string?)result["compact"]?["run_confidence"]?["classification"]);
        Assert.False((bool?)result["operator_isolated"]);
        Assert.Equal("operator-free scenario confidence is unproven", (string?)result["reason"]);
        Assert.Empty(Assert.IsType<JsonArray>(result["cases"]));
        Assert.Equal("UNPROVEN", (string?)result["blocked"]?["accepted"]?["classification"]);
        Assert.False((bool?)result["blocked"]?["accepted"]?["product_verdict_allowed"]);
    }

    [Fact]
    public async Task AnUnavailableWindowSeamRefusesBeforeAnyProbeOrAction()
    {
        using var marker = new OwnedMarker();
        var (effect, scope) = EffectWithObserver((_, _, _, _) => Task.FromResult(new JsonObject
        {
            ["status"] = "BLOCKED",
            ["basis"] = "monitor_unavailable",
            ["reason"] = "no interactive input desktop is attached to this process",
        }));

        var result = await Run(NoOperatorPlan(marker.Path), effect);

        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal(0, (int?)result["action_count"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("UNPROVEN", (string?)confidence["classification"]);
        Assert.Equal("monitor_unavailable", (string?)confidence["basis"]);
        Assert.Contains("no interactive input desktop", (string?)confidence["reason"], StringComparison.Ordinal);
        var transition = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]));
        Assert.Equal("BLOCKED", (string?)transition?["status"]);
        Assert.Empty(Assert.IsType<JsonArray>(transition?["actions"]));
        AssertNoProbeResults(transition);
        Assert.Equal([false], scope.Windows);
        Assert.Equal(1, scope.Releases);
    }

    [Fact]
    public async Task AnObservedDeviceEventInTheFinalWindowIsDirtyUnproven()
    {
        using var marker = new OwnedMarker();
        var (effect, scope) = EffectWithObserver((_, _, after, _) => Task.FromResult(after
            ? new JsonObject
            {
                ["status"] = "DIRTY",
                ["basis"] = "win32_raw_input",
                ["source"] = "physical",
                ["window"] = "after_action",
                ["summary"] = "input arrived during the monitored action",
                ["monitor"] = new JsonObject
                {
                    ["events"] = new JsonArray(new JsonObject
                    {
                        ["sequence"] = 1, ["kind"] = "keyboard", ["source"] = "physical",
                    }),
                    ["sequence"] = 1,
                    ["queue_depth"] = 1,
                    ["registration"] = "active",
                },
            }
            : new JsonObject
            {
                ["status"] = "PASS",
                ["basis"] = "win32_raw_input",
                ["window"] = "before_action",
                ["monitor"] = new JsonObject { ["events"] = new JsonArray(), ["sequence"] = 0, ["queue_depth"] = 0 },
            }));

        var result = await Run(NoOperatorPlan(marker.Path), effect);

        Assert.Equal("BLOCKED", (string?)result["status"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("DIRTY_UNPROVEN", (string?)confidence["classification"]);
        Assert.False((bool?)confidence["product_verdict_allowed"]);
        Assert.Equal("physical", (string?)confidence["contamination"]?["source"]);
        Assert.Equal("after_action", (string?)confidence["contamination"]?["window"]);
        Assert.Equal("keyboard", (string?)confidence["contamination"]?["event"]?["kind"]);
        // The final check follows the work it covers, so the dispatched action stays visible while
        // the refused window withholds its observations and blocks the transition.
        Assert.Equal(1, (int?)result["action_count"]);
        var transition = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]));
        Assert.Equal("BLOCKED", (string?)transition?["status"]);
        var dispatched = Assert.Single(Assert.IsType<JsonArray>(transition?["actions"]));
        Assert.Equal("wait", (string?)dispatched?["route"]);
        AssertNoProbeResults(transition);
        Assert.Equal("DIRTY_UNPROVEN", (string?)transition?["run_confidence"]?["classification"]);
        Assert.Equal("DIRTY_UNPROVEN", (string?)transition?["blocked"]?["accepted"]?["classification"]);
        Assert.False((bool?)transition?["blocked"]?["accepted"]?["product_verdict_allowed"]);
        Assert.Equal([false, true], scope.Windows);
        Assert.Equal(1, scope.Releases);
    }

    [Fact]
    public async Task ATickAdvanceWithoutAnObservedEventIsUnprovenNotDirty()
    {
        using var marker = new OwnedMarker();
        var (effect, _) = EffectWithObserver((_, _, _, _) => Task.FromResult(new JsonObject
        {
            ["status"] = "BLOCKED",
            ["basis"] = "monitor_unobserved_input",
            ["window"] = "after_action",
            ["reason"] = "last-input tick advanced by 137 ms without a reported input event",
        }));

        var result = await Run(NoOperatorPlan(marker.Path), effect);

        Assert.Equal("BLOCKED", (string?)result["status"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("UNPROVEN", (string?)confidence["classification"]);
        Assert.Null(confidence["contamination"]);
        Assert.Contains("without a reported input event", (string?)confidence["reason"], StringComparison.Ordinal);
        AssertNoProbeResults(Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"])));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ACleanWindowReadsTheMarkerAndReportsUnconfirmedTeardown(bool shutdownUnconfirmed)
    {
        using var marker = new OwnedMarker();
        var (effect, scope) = EffectWithObserver((_, _, _, _) => Task.FromResult(new JsonObject
        {
            ["status"] = "PASS",
            ["basis"] = "win32_raw_input",
            ["window"] = "after_action",
            ["monitor"] = new JsonObject { ["events"] = new JsonArray(), ["sequence"] = 0, ["queue_depth"] = 0 },
        }));

        scope.ShutdownUnconfirmed = shutdownUnconfirmed;
        var result = await Run(NoOperatorPlan(marker.Path), effect);

        Assert.Equal(shutdownUnconfirmed ? "FAIL" : "PASS", (string?)result["status"]);
        Assert.Equal(shutdownUnconfirmed ? "FAIL" : "PASS", (string?)result["cleanup"]?["status"]);
        if (shutdownUnconfirmed)
        {
            var failure = Assert.Single(Assert.IsType<JsonArray>(result["cleanup"]?["failures"]));
            Assert.Equal("runtime.input_monitor", (string?)failure?["kind"]);
        }
        Assert.Equal(1, (int?)result["action_count"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("CLEAN_PROVEN", (string?)confidence["classification"]);
        Assert.True((bool?)confidence["product_verdict_allowed"]);
        Assert.Equal("CLEAN_PROVEN", (string?)result["compact"]?["run_confidence"]?["classification"]);
        Assert.Equal("CLEAN_PROVEN", (string?)result["cases"]?[0]?["run_confidence"]?["classification"]);
        var probe = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]));
        Assert.Equal("PASS", (string?)probe?["status"]);
        Assert.Equal("observed", (string?)probe?["value"]);
        Assert.Equal([false, true], scope.Windows);
        Assert.Equal(1, scope.Releases);
    }

    private static Task<JsonObject> Run(JsonObject plan, object? effect)
    {
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        return (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "no-operator", effect, CancellationToken.None])!;
    }

    private static (object Effect, ObserverScope Scope) EffectWithObserver(
        Func<string, string, bool, CancellationToken, Task<JsonObject>> window)
    {
        var property = Effect.GetProperty("InputWindow", Any)
            ?? throw new Xunit.Sdk.XunitException(
                "LegacyRuntimeSmokeEffect has no InputWindow seam, so an unavailable or contaminated observation cannot be refused before probes.");
        var release = Effect.GetProperty("InputRelease", Any)
            ?? throw new Xunit.Sdk.XunitException("LegacyRuntimeSmokeEffect has no InputRelease seam.");
        var scope = new ObserverScope(window);
        var effect = Activator.CreateInstance(Effect, nonPublic: true)!;
        property.SetValue(effect, scope.Window);
        release.SetValue(effect, new Func<ValueTask>(scope.Release));
        return (effect, scope);
    }

    private sealed class ObserverScope
    {
        internal ObserverScope(Func<string, string, bool, CancellationToken, Task<JsonObject>> window)
        {
            Window = (caseId, transitionId, after, token) =>
            {
                lock (Windows) Windows.Add(after);
                return window(caseId, transitionId, after, token);
            };
        }

        internal List<bool> Windows { get; } = [];
        internal int Releases { get; private set; }
        internal bool ShutdownUnconfirmed { get; set; }
        internal Func<string, string, bool, CancellationToken, Task<JsonObject>> Window { get; }

        internal ValueTask Release()
        {
            Releases++;
            if (ShutdownUnconfirmed) throw new TimeoutException("input observer shutdown could not be confirmed");
            return ValueTask.CompletedTask;
        }
    }

    private static void AssertNoProbeResults(JsonNode? transition)
    {
        foreach (var phase in new[] { "before", "after" })
        {
            Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?[phase]));
            Assert.Empty(Assert.IsType<JsonObject>(transition?[phase]));
        }
        Assert.Empty(Assert.IsType<JsonObject>(transition?["diff"]));
    }

    private sealed class OwnedMarker : IDisposable
    {
        private readonly string _directory = Directory.CreateTempSubdirectory("ncd-044-no-operator-").FullName;

        internal OwnedMarker()
        {
            Path = System.IO.Path.Combine(_directory, "marker.json");
            File.WriteAllText(Path, """{"nonce":"observed"}""");
        }

        internal string Path { get; }

        public void Dispose() => Directory.Delete(_directory, recursive: true);
    }

    private static JsonObject NoOperatorPlan(string marker) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.v2",
        ["run_confidence"] = new JsonObject { ["no_operator"] = true },
        ["cases"] = new JsonArray(new JsonObject
        {
            ["id"] = "confidence",
            ["transitions"] = new JsonArray(new JsonObject
            {
                ["id"] = "window",
                ["settle"] = new JsonObject { ["idle_ms"] = 0 },
                ["action"] = new JsonObject { ["kind"] = "wait", ["idle_ms"] = 1 },
                ["probes"] = new JsonArray(new JsonObject
                {
                    ["kind"] = "file.json", ["phase"] = "after", ["name"] = "marker",
                    ["path"] = marker, ["jsonpath"] = "$.nonce",
                }),
            })
        })
    };
}
