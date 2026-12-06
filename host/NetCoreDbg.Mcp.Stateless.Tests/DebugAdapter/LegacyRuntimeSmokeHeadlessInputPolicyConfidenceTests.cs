using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// `run_confidence.no_operator` must report the real status of the Windows input observation, or
/// refuse before any probe or action when that observation is unavailable. The observer is supplied
/// through the same effect seam the runner already uses for owned work, so each row is deterministic
/// and no test claims that silence is proof. "The marker was not read" is proved by holding the only
/// handle with exclusive sharing, so any read attempt inside the run could not have succeeded.
/// </summary>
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
        using var marker = new SealedMarker();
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
        // No seam: the host opens the platform observer itself. On this platform it is unavailable,
        // so the refusal happens before the run acquires any work at all.
        using var marker = new SealedMarker();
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
        marker.Dispose();
    }

    [Fact]
    public async Task AnUnavailableWindowSeamRefusesBeforeAnyProbeOrAction()
    {
        // The seam itself reports an unavailable window, which is the shape a Windows host without
        // an interactive input desktop produces. The barrier runs before any before-probe, so no
        // action is dispatched and the sealed marker is never read.
        using var marker = new SealedMarker();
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
        marker.AssertNoReadAttempt(result);
        Assert.Equal([false], scope.Windows);
        Assert.Equal(1, scope.Releases);
    }

    [Fact]
    public async Task AnObservedDeviceEventInTheFinalWindowIsDirtyUnproven()
    {
        // The reference runs after-probes before the final monitor check, so actual work may have
        // happened. The sealed marker proves the probe was really attempted: it is present and it
        // reports the read failure rather than a value.
        using var marker = new SealedMarker();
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
        Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?["after"]));
        Assert.Equal("DIRTY_UNPROVEN", (string?)transition?["run_confidence"]?["classification"]);
        Assert.Equal("DIRTY_UNPROVEN", (string?)transition?["blocked"]?["accepted"]?["classification"]);
        Assert.False((bool?)transition?["blocked"]?["accepted"]?["product_verdict_allowed"]);
        Assert.Equal([false, true], scope.Windows);
        Assert.Equal(1, scope.Releases);
    }

    [Fact]
    public async Task ATickAdvanceWithoutAnObservedEventIsUnprovenNotDirty()
    {
        using var marker = new SealedMarker();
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
        marker.AssertNoReadAttempt(result);
    }

    [Fact]
    public async Task ACleanWindowProvesTheObservationAndStillReadsTheMarker()
    {
        var marker = new SealedMarker();
        var (effect, scope) = EffectWithObserver((_, _, _, _) => Task.FromResult(new JsonObject
        {
            ["status"] = "PASS",
            ["basis"] = "win32_raw_input",
            ["window"] = "after_action",
            ["monitor"] = new JsonObject { ["events"] = new JsonArray(), ["sequence"] = 0, ["queue_depth"] = 0 },
        }));

        marker.ReleaseForRead();
        var result = await Run(NoOperatorPlan(marker.Path), effect);

        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal(1, (int?)result["action_count"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("CLEAN_PROVEN", (string?)confidence["classification"]);
        Assert.True((bool?)confidence["product_verdict_allowed"]);
        Assert.Equal("CLEAN_PROVEN", (string?)result["compact"]?["run_confidence"]?["classification"]);
        var probe = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]));
        Assert.Equal("PASS", (string?)probe?["status"]);
        Assert.Equal("observed", (string?)probe?["value"]);
        Assert.Equal([false, true], scope.Windows);
        Assert.Equal(1, scope.Releases);
        marker.Dispose();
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
        internal Func<string, string, bool, CancellationToken, Task<JsonObject>> Window { get; }

        internal ValueTask Release()
        {
            Releases++;
            return ValueTask.CompletedTask;
        }
    }

    /// <summary>
    /// The only handle on the marker is held with exclusive sharing, so a probe inside the run could
    /// not have read it even if it tried. An empty probe list therefore means no read attempt, not
    /// merely an unchanged timestamp.
    /// </summary>
    private sealed class SealedMarker : IDisposable
    {
        private readonly string _directory;
        private FileStream? _handle;

        internal SealedMarker()
        {
            _directory = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "ncd-044-no-operator", Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(_directory);
            Path = System.IO.Path.Combine(_directory, "marker.json");
            _handle = new FileStream(Path, FileMode.CreateNew, FileAccess.ReadWrite, FileShare.None);
            var bytes = """{"nonce":"observed"}"""u8;
            _handle.Write(bytes);
            _handle.Flush();
        }

        internal string Path { get; }

        internal void AssertNoReadAttempt(JsonObject? result)
        {
            Assert.NotNull(_handle);
            if (result is null) return;
            var transition = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]));
            Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?["before"]));
            Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?["after"]));
            Assert.Empty(Assert.IsType<JsonObject>(transition?["after"]));
            Assert.Empty(Assert.IsType<JsonObject>(transition?["before"]));
        }

        internal void ReleaseForRead()
        {
            _handle?.Dispose();
            _handle = null;
        }

        public void Dispose()
        {
            _handle?.Dispose();
            _handle = null;
            try { Directory.Delete(_directory, recursive: true); }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException) { }
        }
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
