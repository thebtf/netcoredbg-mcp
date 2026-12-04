using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// Model checks for the released polling event evidence. The store folds supplied
/// <c>ui_query</c> payloads, so every case here observes two or three synthetic payloads
/// from one selector and no window, hook, helper process or debug session exists.
/// </summary>
public sealed class LegacyUiEventEvidenceTests
{
    private const string AssemblyName = "NetCoreDbg.Mcp.Stateless";
    private static readonly Assembly Host = AssemblyLoadContext.Default.LoadFromAssemblyPath(
        TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root, Path.Combine("host", AssemblyName), AssemblyName));
    private static readonly Type Store = Host.GetType(AssemblyName + ".NativeUi.LegacyUiEventBufferStore", throwOnError: true)!;

    private static MethodInfo Method(string name) =>
        Store.GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance | BindingFlags.Public)
        ?? throw new InvalidOperationException($"LegacyUiEventBufferStore.{name} is missing.");

    private static object NewStore() => Activator.CreateInstance(Store, nonPublic: true)!;

    private static JsonObject? Call(object store, string name, params object?[] arguments) =>
        (JsonObject?)Method(name).Invoke(store, arguments);

    private static JsonObject Observation(string id, params (string Field, JsonNode? Value)[] fields)
    {
        var element = new JsonObject { ["element_id"] = id };
        foreach (var (field, value) in fields)
            element[field] = value?.DeepClone();
        return new JsonObject
        {
            ["status"] = "PASS",
            ["fields"] = new JsonArray("focus", "selection", "text"),
            ["elements"] = new JsonArray(element),
            ["element_count"] = 1,
            ["returned_count"] = 1,
            ["omitted_count"] = 0,
        };
    }

    private static JsonObject Selector() => new() { ["automation_id"] = "grid" };

    private static string[] DefaultFields() => ["focus", "selection", "text"];

    [Fact]
    public void Start_StoresTheBaselineAndOpensAtCursorZero()
    {
        var store = NewStore();
        var selector = Selector();
        var baseline = Observation("row-1", ("text", "A"));

        var started = Call(store, "Start", "flow", selector, DefaultFields(), 20, baseline)!;

        Assert.Equal("PASS", started["status"]!.GetValue<string>());
        Assert.Equal("flow", started["buffer_id"]!.GetValue<string>());
        Assert.Equal("polling", started["source"]!.GetValue<string>());
        Assert.Equal(0, started["event_count"]!.GetValue<int>());
        Assert.Equal(0, started["dropped_count"]!.GetValue<int>());
        Assert.Equal(0, started["cursor"]!.GetValue<int>());
        Assert.Equal(0, started["next_cursor"]!.GetValue<int>());
        Assert.Equal(1, started["oldest_cursor"]!.GetValue<int>());
        Assert.False(started["stale_cursor"]!.GetValue<bool>());
        Assert.Equal(new[] { "focus", "selection", "text" },
            started["fields"]!.AsArray().Select(node => node!.GetValue<string>()));

        // The stored baseline is the only state a later read compares against, and the
        // caller's payload must stay untouched so a callback cannot rewrite it.
        Assert.False(selector.ContainsKey("fields"));
        Assert.True(baseline.ContainsKey("status"));
        selector["automation_id"] = "changed";
        var names = (string[])Method("Names").Invoke(store, [])!;
        Assert.Equal(new[] { "flow" }, names);
    }

    [Theory]
    [InlineData("Start")]
    [InlineData("MonitorStart")]
    public void Start_RefusesAnExistingBufferBeforeAnyObservation(string duplicateStart)
    {
        var store = NewStore();
        Assert.NotNull(Call(store, "Start", "flow", Selector(), DefaultFields(), 20, Observation("row-1")));

        // A second start answers with the released refusal and leaves the first buffer intact.
        var duplicate = Call(store, duplicateStart, "flow", Selector(), DefaultFields(), 20, Observation("row-1"))!;
        Assert.False(duplicate.ContainsKey("monitor_id"));
        Assert.False(duplicate.ContainsKey("baseline_count"));
        Assert.Equal("FAIL", duplicate["status"]!.GetValue<string>());
        Assert.Equal("event buffer already exists", duplicate["reason"]!.GetValue<string>());
        Assert.Equal("flow", duplicate["buffer_id"]!.GetValue<string>());
        Assert.Equal(new[] { "flow" }, (string[])Method("Names").Invoke(store, [])!);
    }

    [Fact]
    public void Read_ReportsTheDifferedFieldsAndAdvancesTheBaseline()
    {
        var store = NewStore();
        Call(store, "Start", "flow", Selector(), new[] { "text", "focus" }, 20,
            Observation("row-1", ("text", "A"), ("focus", false)));

        var first = Call(store, "Read", "flow", Observation("row-1", ("text", "B"), ("focus", false)))!;

        Assert.Equal("PASS", first["status"]!.GetValue<string>());
        Assert.Null(first["monitor_id"]);
        Assert.Equal(1, first["event_count"]!.GetValue<int>());
        var changed = Assert.Single(first["events"]!.AsArray());
        Assert.Equal("changed", changed!["kind"]!.GetValue<string>());
        Assert.Equal("row-1", changed["element_id"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"text":{"before":"A","after":"B"}}"""), changed["changes"]));
        Assert.False(changed.AsObject().ContainsKey("sequence"));

        // The second read compares against the first observation, not the start baseline, and
        // returns the whole retained history: the earlier event plus this one.
        var second = Call(store, "Read", "flow", Observation("row-1", ("text", "C"), ("focus", true)))!;
        Assert.Equal(2, second["event_count"]!.GetValue<int>());
        var next = second["events"]!.AsArray()[1]!;
        Assert.Equal("row-1", next["element_id"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(next["changes"],
            JsonNode.Parse("""{"text":{"before":"B","after":"C"},"focus":{"before":false,"after":true}}""")));
    }

    [Fact]
    public void Read_ReportsAddedAndRemovedRecordsAndCountsTheOverflow()
    {
        var store = NewStore();
        Call(store, "Start", "flow", Selector(), new[] { "text" }, 1,
            Observation("row-1", ("text", "A")));

        // One observation that adds row-2 and drops row-1 yields two events against a bound of
        // one. The released append order is changed, added, removed, so the added record is the
        // oldest and is the one discarded; the removal is retained and counted once.
        var replaced = new JsonObject
        {
            ["status"] = "PASS",
            ["elements"] = new JsonArray(new JsonObject { ["element_id"] = "row-2", ["text"] = "new" }),
            ["element_count"] = 1,
            ["returned_count"] = 1,
            ["omitted_count"] = 0,
        };
        var read = Call(store, "Read", "flow", replaced)!;

        Assert.Equal(1, read["event_count"]!.GetValue<int>());
        Assert.Equal(1, read["dropped_count"]!.GetValue<int>());
        var remaining = Assert.Single(read["events"]!.AsArray())!;
        Assert.Equal("removed", remaining["kind"]!.GetValue<string>());
        Assert.Equal("row-1", remaining["element"]!["element_id"]!.GetValue<string>());
        Assert.Equal("events=1 dropped=1", Assert.Single(read["evidence_refs"]!.AsArray())!["summary"]!.GetValue<string>());

        // Without the bound the released order is preserved: added first, then removed.
        var unbounded = NewStore();
        Call(unbounded, "Start", "flow", Selector(), new[] { "text" }, 20, Observation("row-1", ("text", "A")));
        var both = Call(unbounded, "Read", "flow", replaced)!;
        var kinds = both["events"]!.AsArray().Select(node => node!["kind"]!.GetValue<string>()).ToArray();
        Assert.Equal(new[] { "added", "removed" }, kinds);
        Assert.Equal(0, both["dropped_count"]!.GetValue<int>());
    }

    [Fact]
    public void Monitor_FiltersByCursorAndFlagsAStaleCursor()
    {
        var store = NewStore();
        var started = Call(store, "MonitorStart", "monitor", Selector(), new[] { "text" }, 20,
            Observation("row-1", ("text", "A")))!;
        Assert.Equal("monitor", started["monitor_id"]!.GetValue<string>());
        Assert.Equal(1, started["baseline_count"]!.GetValue<int>());

        Call(store, "MonitorPoll", "monitor", Observation("row-1", ("text", "B")), JsonValue.Create(0));
        Call(store, "MonitorPoll", "monitor", Observation("row-1", ("text", "C")), JsonValue.Create(1));
        var history = Call(store, "MonitorEvents", "monitor", JsonValue.Create(1))!;

        Assert.Equal("PASS", history["status"]!.GetValue<string>());
        Assert.Equal("monitor", history["monitor_id"]!.GetValue<string>());
        Assert.Equal(1, history["event_count"]!.GetValue<int>());
        Assert.Equal(2, history["retained_event_count"]!.GetValue<int>());
        Assert.Equal(1, history["cursor"]!.GetValue<int>());
        Assert.Equal(2, history["next_cursor"]!.GetValue<int>());
        Assert.Equal(1, history["oldest_cursor"]!.GetValue<int>());
        Assert.False(history["stale_cursor"]!.GetValue<bool>());
        Assert.Equal("ui_monitor", Assert.Single(history["evidence_refs"]!.AsArray())!["kind"]!.GetValue<string>());
        var latest = Assert.Single(history["events"]!.AsArray())!;
        Assert.True(JsonNode.DeepEquals(latest["changes"],
            JsonNode.Parse("""{"text":{"before":"B","after":"C"}}""")));
    }

    [Fact]
    public void Monitor_ReportsATimedOutWaitAsBlockedWithoutLosingTheHistory()
    {
        var store = NewStore();
        Call(store, "MonitorStart", "monitor", Selector(), new[] { "text" }, 20, Observation("row-1", ("text", "A")));
        var history = Call(store, "MonitorEvents", "monitor", JsonValue.Create(0))!;

        var blocked = LegacyUiEventBufferStoreWaitTimedOut(history);

        Assert.Equal("BLOCKED", blocked["status"]!.GetValue<string>());
        Assert.Equal("ui monitor wait timed out", blocked["reason"]!.GetValue<string>());
        Assert.Equal("monitor", blocked["monitor_id"]!.GetValue<string>());
        Assert.Equal(0, blocked["event_count"]!.GetValue<int>());
        Assert.Empty(blocked["events"]!.AsArray());
    }

    private static JsonObject LegacyUiEventBufferStoreWaitTimedOut(JsonObject result) =>
        (JsonObject)Method("WaitTimedOut").Invoke(null, [result])!;

    [Fact]
    public void Store_KeepsTwoBuffersIndependentAndForgetsOneOnStop()
    {
        var store = NewStore();
        Call(store, "Start", "first", Selector(), new[] { "text" }, 20, Observation("row-1", ("text", "A")));
        Call(store, "Start", "second", Selector(), new[] { "text" }, 20, Observation("row-9", ("text", "Z")));

        var first = Call(store, "Read", "first", Observation("row-1", ("text", "B")))!;
        var second = Call(store, "Read", "second", Observation("row-9", ("text", "Y")))!;
        Assert.Equal("row-1", Assert.Single(first["events"]!.AsArray())!["element_id"]!.GetValue<string>());
        Assert.Equal("row-9", Assert.Single(second["events"]!.AsArray())!["element_id"]!.GetValue<string>());
        Assert.Equal(new[] { "first", "second" }, (string[])Method("Names").Invoke(store, [])!);

        var stopped = Call(store, "Stop", "first")!;
        Assert.Equal("PASS", stopped["status"]!.GetValue<string>());
        Assert.Equal(1, stopped["event_count"]!.GetValue<int>());
        Assert.Equal(1, stopped["next_cursor"]!.GetValue<int>());
        Assert.Null(Call(store, "Read", "first", Observation("row-1", ("text", "C"))));
        Assert.NotNull(Call(store, "Read", "second", Observation("row-9", ("text", "X"))));
        Assert.Equal(new[] { "second" }, (string[])Method("Names").Invoke(store, [])!);
    }

    [Fact]
    public void Store_DoesNotPublishACompletedSampleIntoAReplacementWithTheSameName()
    {
        var store = NewStore();
        var fields = new[] { "text" };
        Call(store, "Start", "monitor", new JsonObject { ["automation_id"] = "original" }, fields, 20,
            Observation("old", ("text", "before")));
        var generation = Assert.IsType<long>(Method("MonitorGeneration").Invoke(store, ["monitor"]));
        var query = Call(store, "QueryRegisteredMonitor", "monitor", generation)!;
        Assert.Equal("original", (string?)query["automation_id"]);

        Call(store, "Stop", "monitor");
        Call(store, "Start", "monitor", new JsonObject { ["automation_id"] = "replacement" }, fields, 20,
            Observation("new", ("text", "kept")));
        Assert.Null(Call(store, "PollRegisteredMonitor", "monitor", generation,
            Observation("old", ("text", "after")), JsonValue.Create(0)));
        Assert.Null(Call(store, "ReadRegisteredMonitor", "monitor", generation, JsonValue.Create(0)));
        var replacement = Call(store, "MonitorPoll", "monitor", Observation("new", ("text", "kept")), JsonValue.Create(0))!;
        Assert.Empty(replacement["events"]!.AsArray());
        Assert.Equal(0, (int?)replacement["next_cursor"]);
    }

    [Fact]
    public void Store_RefusesNewHistoryAtCapacityWithoutEvictionAndReleasesCapacityOnStop()
    {
        var store = NewStore();
        var baseline = Observation("row-1", ("text", "before"));
        JsonObject Start(string name) => Call(store, "MonitorStart", name, Selector(), new[] { "text" }, 20, baseline)!;
        Assert.Equal("PASS", (string?)Start("original")["status"]);
        Assert.Equal("PASS", (string?)Start("to-stop")["status"]);
        JsonObject? full = null;
        string? refused = null;
        for (var index = 0; index < 64; index++)
        {
            var name = $"buffer-{index}";
            var started = Start(name);
            if ((string?)started["status"] == "PASS") continue;
            full = started;
            refused = name;
            break;
        }
        Assert.Equal("BLOCKED", (string?)full?["status"]);
        Assert.Null(Call(store, "MonitorEvents", refused!, JsonValue.Create(0)));
        var existing = Call(store, "MonitorPoll", "original", Observation("row-1", ("text", "after")), JsonValue.Create(0))!;
        var recorded = Assert.Single(existing["events"]!.AsArray());
        Assert.Equal("before", (string?)recorded?["changes"]?["text"]?["before"]);
        Assert.Equal("after", (string?)recorded?["changes"]?["text"]?["after"]);

        Assert.Equal("PASS", (string?)Call(store, "Stop", "to-stop")?["status"]);
        Assert.Equal("PASS", (string?)Start(refused!)["status"]);
        Assert.Single(Call(store, "MonitorEvents", "original", JsonValue.Create(0))!["events"]!.AsArray());
    }

    [Fact]
    public void Store_ReportsAMissingBufferWithSortedAvailableNames()
    {
        var store = NewStore();
        Call(store, "Start", "beta", Selector(), DefaultFields(), 20, Observation("row-1"));
        Call(store, "Start", "alpha", Selector(), DefaultFields(), 20, Observation("row-1"));

        Assert.Null(Call(store, "Read", "missing", Observation("row-1")));
        Assert.Null(Call(store, "MonitorEvents", "missing", JsonValue.Create(0)));

        var missing = (JsonObject)Method("Missing").Invoke(store, ["missing", true])!;
        Assert.Equal("FAIL", missing["status"]!.GetValue<string>());
        Assert.Equal("event buffer not found", missing["reason"]!.GetValue<string>());
        Assert.Equal("missing", missing["buffer_id"]!.GetValue<string>());
        Assert.Equal("missing", missing["monitor_id"]!.GetValue<string>());
        Assert.Equal(new[] { "alpha", "beta" },
            missing["available_buffers"]!.AsArray().Select(node => node!.GetValue<string>()));

        var eventsOnly = (JsonObject)Method("Missing").Invoke(store, ["missing", false])!;
        Assert.False(eventsOnly.ContainsKey("monitor_id"));
    }

    [Fact]
    public void Store_ClampsTheLimitAndKeepsTheStoredSelectorImmutable()
    {
        var store = NewStore();
        var selector = Selector();
        var fields = new[] { "text" };
        Call(store, "Start", "flow", selector, fields, 500, Observation("row-1", ("text", "A")));

        // The caller may mutate its own selector and field array afterwards; the buffer keeps
        // the copies it was started with, so the same two records still differ on "text".
        selector["automation_id"] = "mutated";
        fields[0] = "focus";
        var read = Call(store, "Read", "flow", new JsonObject
        {
            ["status"] = "PASS",
            ["elements"] = new JsonArray(
                new JsonObject { ["element_id"] = "row-1", ["text"] = "B" },
                new JsonObject { ["element_id"] = "row-2", ["text"] = "C" }),
        })!;
        var recorded = read["events"]!.AsArray();
        Assert.Contains(recorded, node => node!["kind"]!.GetValue<string>() == "changed" &&
            node["element_id"]!.GetValue<string>() == "row-1");

        // A limit above the released maximum is clamped to 20, so these two events are kept.
        Assert.Equal(2, read["event_count"]!.GetValue<int>());
        Assert.Equal(0, read["dropped_count"]!.GetValue<int>());
    }

    private static Type Registry => Host.GetType(AssemblyName + ".Program+DebugSessionRegistry", throwOnError: true)!;

    private static MethodInfo RegistryMethod(string name) =>
        Registry.GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance | BindingFlags.Public)
        ?? throw new InvalidOperationException($"DebugSessionRegistry.{name} is missing.");

    private static object NewScope(string sessionId = "session", string? owner = "owner") =>
        Activator.CreateInstance(Registry.GetNestedType("LegacyWpfScope", BindingFlags.NonPublic)!,
            BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public, binder: null, args: [sessionId, owner],
            culture: null)!;

    private static object EventsOf(object scope) =>
        scope.GetType().GetProperty("Events", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(scope)!;

    private static JsonObject Envelope(CallToolResult result) =>
        JsonNode.Parse(result.StructuredContent!.Value.GetRawText())!.AsObject();

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task DiscoveryWait_WhileAMonitorOwnsTheSample_ReturnsTimeoutOrCallerCancellation(bool callerCancels)
    {
        var scope = NewScope();
        var gate = (SemaphoreSlim)scope.GetType().GetProperty("WindowSample", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(scope)!;
        Assert.True(gate.Wait(0));
        using var caller = new CancellationTokenSource();
        try
        {
            var args = new Dictionary<string, JsonElement>
            {
                ["automation_id"] = JsonSerializer.SerializeToElement("Target"),
                ["timeout"] = JsonSerializer.SerializeToElement(0.5),
            };
            // No provider is needed: the queued lookup must not be dispatched in either case.
            var pending = (Task<CallToolResult>)RegistryMethod("CallLegacyDiscoveryAsync").Invoke(null,
                ["ui_wait_for", args, "running", scope, null, (Func<bool>)(() => true), caller.Token])!;
            if (callerCancels)
            {
                caller.Cancel();
                await Assert.ThrowsAnyAsync<OperationCanceledException>(() => pending.WaitAsync(TimeSpan.FromSeconds(5)));
            }
            else
            {
                var reply = Envelope(await pending.WaitAsync(TimeSpan.FromSeconds(5)));
                Assert.Equal("Element not found within 0.5s. Last error: ", (string?)reply["error"]);
            }
            Assert.False(gate.Wait(0));
        }
        finally
        {
            caller.Cancel();
            gate.Release();
            scope.GetType().GetMethod("Retire", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(scope, null);
        }
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task DiscoveryWait_InitialSetupIsOutsideTheSearchBudgetButLaterAttemptsAreNot(bool slowInitialSetup)
    {
        var scope = NewScope();
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var binds = 0;
        var lookups = 0;
        Task Bind() => (++binds == 1) == slowInitialSetup
            ? Task.Delay(TimeSpan.FromMilliseconds(850), deadline.Token)
            : Task.CompletedTask;
        Task<JsonObject> Find() => Task.FromResult(++lookups == 1 && !slowInitialSetup
            ? new JsonObject { ["kind"] = "legacy_discovery", ["errorType"] = "element_not_found" }
            : new JsonObject
            {
                ["kind"] = "legacy_discovery",
                ["window"] = new JsonObject { ["hwnd"] = "31" },
                ["data"] = new JsonObject { ["found"] = true, ["automationId"] = "Target" },
            });
        try
        {
            var pending = (Task<CallToolResult>)RegistryMethod("WaitLegacyDiscoveryAsync").Invoke(null,
                [scope, slowInitialSetup ? 0.5 : 1.0, "running", (Func<Task>)Bind,
                    (Func<Task<JsonObject>>)Find, (Func<bool>)(() => true), deadline.Token])!;
            var reply = Envelope(await pending.WaitAsync(deadline.Token));
            if (slowInitialSetup)
            {
                Assert.True((bool?)reply["data"]?["found"]);
                Assert.Equal("Target", (string?)reply["data"]?["element"]?["automationId"]);
                Assert.Equal(1, binds);
            }
            else
            {
                Assert.Equal("Element not found within 1.0s. Last error: ", (string?)reply["error"]);
                Assert.Equal(2, binds);
            }
            Assert.Equal(1, lookups);
        }
        finally
        {
            scope.GetType().GetMethod("Retire", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(scope, null);
        }
    }

    [Fact]
    public void Host_RefusesUnknownFieldsBeforeAnyWindowForBothStartTools()
    {
        var invalid = (JsonObject)RegistryMethod("LegacyEventFields").Invoke(null,
            ["ui_monitor_start", new JsonObject { ["fields"] = new JsonArray("text", "bogus") }])!;

        Assert.Equal("FAIL", invalid["status"]!.GetValue<string>());
        Assert.Equal("unknown UI fields", invalid["reason"]!.GetValue<string>());
        Assert.Equal(new[] { "bogus" }, invalid["invalid_fields"]!.AsArray().Select(node => node!.GetValue<string>()));
        Assert.Null(RegistryMethod("LegacyEventFields").Invoke(null,
            ["ui_monitor_start", new JsonObject { ["fields"] = new JsonArray("text", "focus") }]));
        // ui_events validates its own selector fields with the same released list.
        Assert.NotNull(RegistryMethod("LegacyEventFields").Invoke(null,
            ["ui_events", new JsonObject { ["action"] = "start", ["fields"] = new JsonArray("nope") }]));
    }

    [Fact]
    public void Host_AnswersHistoryAndStopFromDataAlone()
    {
        var scope = NewScope();
        var events = EventsOf(scope);
        Call(events, "Start", "first", Selector(), new[] { "text" }, 20, Observation("row-1", ("text", "A")));
        Call(events, "Start", "second", Selector(), new[] { "text" }, 20, Observation("row-9", ("text", "Z")));

        var history = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_events", new JsonObject { ["monitor_id"] = "first" }, "idle", events])!);
        Assert.Equal("PASS", history["data"]!["status"]!.GetValue<string>());
        Assert.Empty(history["data"]!["events"]!.AsArray());

        var stopped = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_events", new JsonObject { ["action"] = "stop", ["buffer_id"] = "first" }, "idle", events])!);
        Assert.Equal("PASS", stopped["data"]!["status"]!.GetValue<string>());
        Assert.Equal(new[] { "second" }, (string[])Method("Names").Invoke(events, [])!);

        var unknownAction = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_events", new JsonObject { ["action"] = "pause", ["buffer_id"] = "second" }, "idle", events])!);
        Assert.Equal("unknown UI events action", unknownAction["data"]!["reason"]!.GetValue<string>());

        // A known buffer still needs an observation; an unknown one is answered here.
        Assert.Null(RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_poll", new JsonObject { ["monitor_id"] = "second" }, "idle", events]));
        var missing = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_poll", new JsonObject { ["monitor_id"] = "gone" }, "idle", events])!);
        Assert.Equal("event buffer not found", missing["data"]!["reason"]!.GetValue<string>());
        Assert.Equal("gone", missing["data"]!["monitor_id"]!.GetValue<string>());
        Assert.Equal(new[] { "second" },
            missing["data"]!["available_buffers"]!.AsArray().Select(node => node!.GetValue<string>()));
    }

    [Theory]
    [InlineData("2.0", "2", 0)]
    [InlineData("-1e1", "-10", 1)]
    [InlineData("2147483648", "2147483648", 0)]
    [InlineData("9223372036854775808123", "9223372036854775808123", 0)]
    public void IntegralEventArgumentsFilterAndEchoTheClientsActualCursor(string input, string echoed, int returned)
    {
        var events = NewStore();
        Call(events, "Start", "m", Selector(), new[] { "text" }, 20, Observation("row", ("text", "A")));
        Call(events, "MonitorPoll", "m", Observation("row", ("text", "B")), JsonValue.Create(0));
        var args = JsonNode.Parse("{\"monitor_id\":\"m\",\"after_cursor\":" + input + "}")!.AsObject();
        var reply = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null, ["ui_monitor_events", args, "running", events])!);
        Assert.Equal(echoed, reply["data"]!["cursor"]!.ToJsonString());
        Assert.Equal(returned, reply["data"]!["event_count"]!.GetValue<int>());
    }

    [Theory]
    [InlineData("2e1", 20)]
    [InlineData("5.0", 5)]
    [InlineData("4000000000", 20)]
    [InlineData("-17", 1)]
    public void IntegralEventStartUsesTheReleasedPageBound(string number, int expected)
    {
        var args = JsonNode.Parse("{\"max_events\":" + number + "}")!.AsObject();
        var limit = (int)RegistryMethod("LegacyEventLimit").Invoke(null, [args])!;
        var query = (JsonObject)RegistryMethod("LegacyEventQuery").Invoke(null, [args, limit])!;
        Assert.Equal(expected, query["max_results"]!.GetValue<int>());
    }

    [Fact]
    public void StoppedHistoryPreservesTheMaintainedNativeGuidanceWithoutPolling()
    {
        var events = NewStore();
        Call(events, "Start", "m", Selector(), new[] { "text" }, 20, Observation("r", ("text", "A")));
        Call(events, "MonitorPoll", "m", Observation("r", ("text", "B")), JsonValue.Create(0));
        var result = (CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_events", new JsonObject { ["monitor_id"] = "m" }, "stopped", events])!;
        var envelope = Envelope(result);
        Assert.Equal("stopped", envelope["state"]!.GetValue<string>());
        Assert.Equal("A debuggee thread is stopped; UI may be unresponsive. Inspect the call stack before reading variables.",
            envelope["message"]!.GetValue<string>());
        var actions = envelope["next_actions"]!.AsArray().Select(v => v!.GetValue<string>()).ToArray();
        Assert.Contains("get_call_stack", actions);
        Assert.DoesNotContain("ui_click", actions);
        Assert.Equal(1, envelope["data"]!["event_count"]!.GetValue<int>());
        Assert.Equal("B", envelope["data"]!["events"]![0]!["changes"]!["text"]!["after"]!.GetValue<string>());
    }

    [Fact]
    public void Host_AnswersAWaitAtOnceWhenHistoryAlreadyHasEventsOrTimeoutIsZero()
    {
        var scope = NewScope();
        var events = EventsOf(scope);
        Call(events, "Start", "monitor", Selector(), new[] { "text" }, 20, Observation("row-1", ("text", "A")));
        Call(events, "MonitorPoll", "monitor", Observation("row-1", ("text", "B")), JsonValue.Create(0));

        var immediate = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_wait", new JsonObject { ["monitor_id"] = "monitor", ["after_cursor"] = 0 }, "idle", events])!);
        Assert.Equal("PASS", immediate["data"]!["status"]!.GetValue<string>());
        Assert.Equal(1, immediate["data"]!["event_count"]!.GetValue<int>());

        var timedOut = Envelope((CallToolResult)RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_wait", new JsonObject
            {
                ["monitor_id"] = "monitor", ["after_cursor"] = 1, ["timeout_ms"] = 0,
            }, "idle", events])!);
        Assert.Equal("BLOCKED", timedOut["data"]!["status"]!.GetValue<string>());
        Assert.Equal("ui monitor wait timed out", timedOut["data"]!["reason"]!.GetValue<string>());
        Assert.Equal("monitor", timedOut["data"]!["monitor_id"]!.GetValue<string>());

        // A positive timeout with no retained event needs a real observation.
        Assert.Null(RegistryMethod("LegacyEventInputResult").Invoke(null,
            ["ui_monitor_wait", new JsonObject { ["monitor_id"] = "monitor", ["after_cursor"] = 1 }, "idle", events]));
    }

    [Fact]
    public void Host_HidesAnotherSessionOrAnotherOwnerAndForgetsARetiredScope()
    {
        var scope = NewScope("session", "owner");
        Call(EventsOf(scope), "Start", "kept", Selector(), new[] { "text" }, 20, Observation("row-1", ("text", "A")));
        var select = RegistryMethod("EventStoreFor");

        Assert.Same(EventsOf(scope), select.Invoke(null, [scope, "session", "owner"]));
        foreach (var (sessionId, owner) in new (string?, string?)[] { ("other", "owner"), ("session", "other"), (null, null) })
        {
            var isolated = select.Invoke(null, [scope, sessionId, owner])!;
            Assert.Empty((string[])Method("Names").Invoke(isolated, [])!);
            Assert.False((bool)Method("Contains").Invoke(isolated, ["kept"])!);
        }

        // A retired session clears the scope; the selector then yields an empty store, so the
        // released missing-buffer answer lists no available buffers.
        var retired = select.Invoke(null, [null, "session", "owner"])!;
        var missing = (JsonObject)Method("Missing").Invoke(retired, ["kept", true])!;
        Assert.Empty(missing["available_buffers"]!.AsArray());
    }

    [Fact]
    public void Catalog_PublishesTheFiveReleasedEventToolsWithTheirSchemas()
    {
        var released = JsonNode.Parse(File.ReadAllText(Path.Combine(RepositoryLayout.Root,
            "tests", "fixtures", "installed_python_0.23.17", "catalog.json")))!["catalog"]!["tools"]!;
        var listed = Host.GetType(AssemblyName + ".Program+ToolCatalog", throwOnError: true)!
            .GetMethod("LegacyList", BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)!.Invoke(null, null)!;

        foreach (var name in new[] { "ui_events", "ui_monitor_start", "ui_monitor_poll", "ui_monitor_wait", "ui_monitor_events" })
        {
            var tool = Assert.Single(((System.Collections.IEnumerable)listed.GetType().GetProperty("Tools")!.GetValue(listed)!)
                .Cast<object>(), entry => Text(entry, "Name") == name);
            Assert.True(JsonNode.DeepEquals(released[name]!["inputSchema"],
                JsonNode.Parse(((System.Text.Json.JsonElement)tool.GetType().GetProperty("InputSchema")!.GetValue(tool)!).GetRawText())), name);
            Assert.Equal(released[name]!["description"]!.GetValue<string>(), Text(tool, "Description"));

            var annotations = tool.GetType().GetProperty("Annotations")!.GetValue(tool)!;
            Assert.Equal(false, (bool?)annotations.GetType().GetProperty("OpenWorldHint")!.GetValue(annotations));
            Assert.Equal(name == "ui_monitor_events",
                (bool?)annotations.GetType().GetProperty("ReadOnlyHint")!.GetValue(annotations) ?? false);
            Assert.Null(annotations.GetType().GetProperty("IdempotentHint")!.GetValue(annotations));
        }
    }

    [Theory]
    [InlineData("{}")]
    [InlineData("{\"fields\":null}")]
    [InlineData("{\"fields\":[]}")]
    public void EmptyEventFieldListsObserveTheSamePropertiesAsOmission(string json)
    {
        var args = JsonNode.Parse(json)!.AsObject();
        var query = (JsonObject)RegistryMethod("LegacyEventQuery").Invoke(null, [args, 20])!;
        Assert.True(JsonNode.DeepEquals(new JsonArray("focus", "selection", "text"), query["fields"]));
    }

    [Fact]
    public void Host_BuildsTheStartQueryFromItsOwnRequest()
    {
        var query = (JsonObject)RegistryMethod("LegacyEventQuery").Invoke(null,
            [new JsonObject { ["monitor_id"] = "m", ["root_id"] = "SnapshotGroup", ["max_events"] = 7 }, 7])!;

        Assert.Equal("SnapshotGroup", query["root_id"]!.GetValue<string>());
        Assert.Equal(new[] { "focus", "selection", "text" },
            query["fields"]!.AsArray().Select(node => node!.GetValue<string>()));
        Assert.Equal(7, query["max_results"]!.GetValue<int>());
        Assert.False(query.ContainsKey("monitor_id"));

        // A page above the released maximum is clamped, as the store clamps it.
        var clamped = (JsonObject)RegistryMethod("LegacyEventQuery").Invoke(null,
            [new JsonObject { ["monitor_id"] = "m", ["fields"] = new JsonArray("text") }, 500])!;
        Assert.Equal(20, clamped["max_results"]!.GetValue<int>());
        Assert.Equal(new[] { "text" }, clamped["fields"]!.AsArray().Select(node => node!.GetValue<string>()));
    }

    private static string Text(object instance, string property) =>
        instance.GetType().GetProperty(property)!.GetValue(instance) as string ?? string.Empty;
}
