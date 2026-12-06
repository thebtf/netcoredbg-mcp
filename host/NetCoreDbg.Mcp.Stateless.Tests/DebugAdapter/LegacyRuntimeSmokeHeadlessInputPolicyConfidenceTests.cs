using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// `run_confidence.no_operator` must report the real status of the Windows input observation, or
/// refuse before any probe or action when that observation is unavailable. The observer is supplied
/// through the same effect seam the runner already uses for owned work, so each row is deterministic
/// and no test claims that silence is proof.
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
        var validation = (JsonObject)Runner.GetMethod("Validate", Any)!.Invoke(null, [NoOperatorPlan(Marker())])!;

        Assert.Equal("PASS", (string?)validation["status"]);
        Assert.True((bool?)validation["can_run"], validation.ToJsonString());
        Assert.Null(validation["run_confidence"]);
        Assert.Empty(Assert.IsType<JsonArray>(validation["validation_errors"]));
    }

    [Fact]
    public async Task AnUnavailableObserverRefusesBeforeAnyProbeOrAction()
    {
        var marker = Marker();
        var written = File.GetLastWriteTimeUtc(marker);
        var (effect, scope) = EffectWithObserver(Window("BLOCKED", "monitor_unavailable", "GetLastInputInfo failed: 5"));

        var result = await Run(NoOperatorPlan(marker), effect);

        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal(0, (int?)result["action_count"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("UNPROVEN", (string?)confidence["classification"]);
        Assert.False((bool?)confidence["product_verdict_allowed"]);
        Assert.Contains("GetLastInputInfo failed: 5", (string?)confidence["reason"], StringComparison.Ordinal);
        Assert.Equal("UNPROVEN", (string?)result["compact"]?["run_confidence"]?["classification"]);
        Assert.False((bool?)result["operator_isolated"]);
        AssertUnread(result, marker, written);
        Assert.Single(scope.Windows);
        Assert.False(Assert.Single(scope.Windows));
        Assert.Equal(1, scope.Releases);
    }

    [Fact]
    public async Task AContaminatedWindowIsDirtyUnprovenAndLeavesTheMarkerUnread()
    {
        var marker = Marker();
        var written = File.GetLastWriteTimeUtc(marker);
        var (effect, scope) = EffectWithObserver(Window("DIRTY", "monitor_blocked", "last-input tick advanced"));

        var result = await Run(NoOperatorPlan(marker), effect);

        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal(0, (int?)result["action_count"]);
        var confidence = Assert.IsType<JsonObject>(result["run_confidence"]);
        Assert.Equal("DIRTY_UNPROVEN", (string?)confidence["classification"]);
        Assert.False((bool?)confidence["product_verdict_allowed"]);
        Assert.Contains("last-input tick advanced", confidence.ToJsonString(), StringComparison.Ordinal);
        AssertUnread(result, marker, written);
        Assert.Equal(1, scope.Releases);
    }

    [Fact]
    public async Task ACleanWindowProvesTheObservationAndStillReadsTheMarker()
    {
        var marker = Marker();
        var (effect, scope) = EffectWithObserver(Window("PASS", "win32_raw_input", null));

        var result = await Run(NoOperatorPlan(marker), effect);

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
    }

    private static void AssertUnread(JsonObject result, string marker, DateTime written)
    {
        Assert.True(File.Exists(marker));
        Assert.Equal(written, File.GetLastWriteTimeUtc(marker));
        var transition = Assert.Single(Assert.IsType<JsonArray>(result["cases"]?[0]?["transitions"]));
        Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?["before"]));
        Assert.Empty(Assert.IsType<JsonArray>(transition?["probes"]?["after"]));
        Assert.Empty(Assert.IsType<JsonObject>(transition?["after"]));
    }

    private static Task<JsonObject> Run(JsonObject plan, object effect)
    {
        var registry = Activator.CreateInstance(Runs, nonPublic: true)!;
        return (Task<JsonObject>)Runs.GetMethod("RunDirectAsync", Any)!
            .Invoke(registry, [plan, null, "no-operator", effect, CancellationToken.None])!;
    }

    private static (object Effect, ObserverScope Scope) EffectWithObserver(Func<string, string, bool, CancellationToken, Task<JsonObject>> window)
    {
        var property = Effect.GetProperty("InputMonitor", Any)
            ?? throw new Xunit.Sdk.XunitException(
                "LegacyRuntimeSmokeEffect has no InputMonitor seam, so an unavailable or contaminated observation cannot be refused before probes.");
        var scope = new ObserverScope(window);
        var scopeType = property.PropertyType;
        var instance = Activator.CreateInstance(scopeType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
            null, [window, (Func<ValueTask>)scope.Release], null)
            ?? throw new Xunit.Sdk.XunitException($"{scopeType.Name} exposes no (window, release) constructor.");
        var effect = Activator.CreateInstance(Effect, nonPublic: true)!;
        property.SetValue(effect, instance);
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

    private static Func<string, string, bool, CancellationToken, Task<JsonObject>> Window(string status, string basis, string? reason) =>
        (_, _, after, _) => Task.FromResult(new JsonObject
        {
            ["status"] = status,
            ["basis"] = basis,
            ["window"] = after ? "after_action" : "before_action",
            ["reason"] = reason,
            ["monitor"] = new JsonObject { ["events"] = new JsonArray() },
        });

    private static string Marker()
    {
        var directory = Path.Combine(Path.GetTempPath(), "ncd-044-no-operator", Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(directory);
        var marker = Path.Combine(directory, "marker.json");
        File.WriteAllText(marker, """{"nonce":"observed"}""");
        return marker;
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
