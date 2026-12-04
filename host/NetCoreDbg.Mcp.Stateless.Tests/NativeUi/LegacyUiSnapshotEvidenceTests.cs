using System.Collections;
using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// Model checks for the released named-snapshot pair. Every member under test is pure
/// payload bookkeeping — argument validation, projection, diff and bounded storage — so
/// no UI Automation provider, window, helper process or debug session is opened.
/// </summary>
public sealed class LegacyUiSnapshotEvidenceTests
{
    private const string AssemblyName = "NetCoreDbg.Mcp.Stateless";
    private const string RegistryTypeName = AssemblyName + ".Program+DebugSessionRegistry";

    private static readonly Assembly Host = AssemblyLoadContext.Default.LoadFromAssemblyPath(
        TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root, Path.Combine("host", AssemblyName), AssemblyName));

    private static readonly Type Projection = Host.GetType(AssemblyName + ".NativeUi.LegacyUiSnapshotProjection", throwOnError: true)!;
    private static readonly Type Store = Host.GetType(AssemblyName + ".NativeUi.LegacyUiSnapshotStore", throwOnError: true)!;
    private static readonly Type Registry = Host.GetType(RegistryTypeName, throwOnError: true)!;

    private static MethodInfo Method(Type owner, string name) =>
        owner.GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance | BindingFlags.Public)
        ?? throw new InvalidOperationException($"{owner.Name}.{name} is missing.");

    private static JsonObject Call(Type owner, string name, params object?[] arguments)
    {
        try
        {
            return Assert.IsType<JsonObject>(Method(owner, name).Invoke(null, arguments));
        }
        catch (TargetInvocationException failure)
        {
            throw failure.InnerException ?? failure;
        }
    }

    private static object NewStore(int? maximumRetainedBytes = null, int? mappedBudget = null) =>
        Activator.CreateInstance(Store, BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
            args: [maximumRetainedBytes ?? DefaultCeiling, mappedBudget ?? DefaultMappedCeiling], culture: null)!;

    private static readonly int DefaultCeiling = (int)Store
        .GetField("ResidentPayloadBudget", BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)!
        .GetRawConstantValue()!;

    private static readonly int DefaultMappedCeiling = (int)Store
        .GetField("MappedPayloadBudget", BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)!
        .GetRawConstantValue()!;

    private static string Save(object store, JsonObject snapshot) =>
        Method(Store, "Save").Invoke(store, [snapshot["snapshot"]!.GetValue<string>(),
            JsonSerializer.SerializeToUtf8Bytes(snapshot), (Func<bool>)(() => true)])!.ToString()!;

    private static JsonObject? Get(object store, string name) =>
        (JsonObject?)Method(Store, "Get").Invoke(store, [name]);

    private static string[] Names(object store) =>
        (string[])Method(Store, "Names").Invoke(store, [])!;

    private static JsonObject Capture(string name, params (string Id, JsonObject Fields)[] elements)
    {
        var array = new JsonArray();
        foreach (var (id, fields) in elements)
        {
            var element = (JsonObject)fields.DeepClone();
            element["element_id"] = id;
            array.Add(element);
        }

        return new JsonObject
        {
            ["status"] = "PASS",
            ["fields"] = new JsonArray("text", "value"),
            ["elements"] = array,
            ["element_count"] = elements.Length,
            ["returned_count"] = elements.Length,
            ["omitted_count"] = 0,
            ["snapshot"] = name,
        };
    }

    [Fact]
    public void Diff_MatchesByReportedElementIdAndProjectsOnlyNamedFields()
    {
        var before = Capture("before",
            ("b", new JsonObject { ["text"] = "same", ["value"] = "old", ["window"] = "main" }),
            ("z", new JsonObject { ["text"] = "gone" }));
        var after = Capture("after",
            ("a", new JsonObject { ["text"] = "fresh" }),
            ("b", new JsonObject { ["text"] = "same", ["value"] = "new", ["window"] = "main" }));

        var diff = Call(Projection, "Diff", before, after, "before", "after", new[] { "text", "value" });

        Assert.Equal("PASS", diff["status"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"element_id":"a","text":"fresh"}]"""), diff["added"]));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"element_id":"z","text":"gone"}]"""), diff["removed"]));
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""[{"element_id":"b","changes":{"value":{"before":"old","after":"new"}}}]"""),
            diff["changed"]));
        var evidence = Assert.Single(diff["evidence_refs"]!.AsArray());
        Assert.Equal("ui_diff", evidence!["kind"]!.GetValue<string>());
        Assert.Equal("ui_diff:before->after", evidence["ref"]!.GetValue<string>());
        Assert.Equal("added=1 removed=1 changed=1", evidence["summary"]!.GetValue<string>());
    }

    [Fact]
    public void Diff_SortsIdsAndSkipsUnidentifiedAndUnchangedRecords()
    {
        var before = Capture("before",
            ("b", new JsonObject { ["text"] = "one" }),
            ("", new JsonObject { ["text"] = "unidentified" }),
            ("a", new JsonObject { ["text"] = "two" }));
        var after = Capture("after",
            ("b", new JsonObject { ["text"] = "one" }),
            ("a", new JsonObject { ["text"] = "two" }),
            ("c", new JsonObject { ["text"] = "three" }));

        var diff = Call(Projection, "Diff", before, after, "before", "after", new[] { "text" });

        Assert.Equal(new[] { "c" }, diff["added"]!.AsArray().Select(node => node!["element_id"]!.GetValue<string>()));
        Assert.Empty(diff["removed"]!.AsArray());
        Assert.Empty(diff["changed"]!.AsArray());
        Assert.Equal(new[] { "text" }, diff["fields"]!.AsArray().Select(node => node!.GetValue<string>()));
    }

    [Fact]
    public void Capture_AddsNameAndOnlyNonEmptySelectorKeys()
    {
        var query = new JsonObject { ["status"] = "PASS", ["elements"] = new JsonArray() };
        var selector = Call(Projection, "Selector", new JsonObject
        {
            ["name"] = "marker",
            ["automation_id"] = "",
            ["xpath"] = "/Window[1]",
            ["root_id"] = null,
        });
        var snapshot = Call(Projection, "Snapshot", query, "first", selector);

        Assert.Equal("first", snapshot["snapshot"]!.GetValue<string>());
        Assert.Equal("PASS", snapshot["status"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""{"name":"marker","xpath":"/Window[1]"}"""), snapshot["selector"]));
        Assert.False(query.ContainsKey("snapshot"));
        Assert.False(query.ContainsKey("selector"));
    }

    [Fact]
    public void Refusals_ReportReleasedReasonsAndSortedAvailableNames()
    {
        var store = NewStore();
        Assert.Equal("Saved", Save(store, Capture("beta")));
        Assert.Equal("Saved", Save(store, Capture("alpha")));

        var duplicate = Call(Projection, "Duplicate", "beta", store);
        Assert.Equal("FAIL", duplicate["status"]!.GetValue<string>());
        Assert.Equal("snapshot name already exists", duplicate["reason"]!.GetValue<string>());
        Assert.Equal("beta", duplicate["snapshot"]!.GetValue<string>());
        Assert.Equal(new[] { "alpha", "beta" },
            duplicate["available_snapshots"]!.AsArray().Select(node => node!.GetValue<string>()));

        var missing = Call(Projection, "Missing", "alpha", "gamma", store);
        Assert.Equal("snapshot not found", missing["reason"]!.GetValue<string>());
        Assert.Equal("alpha", missing["before"]!.GetValue<string>());
        Assert.Equal("gamma", missing["after"]!.GetValue<string>());
        Assert.Equal(new[] { "alpha", "beta" },
            missing["available_snapshots"]!.AsArray().Select(node => node!.GetValue<string>()));
    }

    [Fact]
    public void Store_KeepsStoredCapturesImmutableAndNeverReplacesAName()
    {
        var store = NewStore();
        var original = Capture("kept");
        Assert.Equal("Saved", Save(store, original));

        original["status"] = "CHANGED";
        Assert.Equal("PASS", Get(store, "kept")!["status"]!.GetValue<string>());

        var read = Get(store, "kept")!;
        read["status"] = "MUTATED";
        Assert.Equal("PASS", Get(store, "kept")!["status"]!.GetValue<string>());

        Assert.Equal("Duplicate", Save(store, Capture("kept")));
        Assert.Single(Names(store));
    }

    [Fact]
    public void Store_KeepsEveryDistinctNameForTheLifeOfTheScope()
    {
        var store = NewStore();
        var captured = new[] { "first", "second", "third", "fourth", "fifth" };
        foreach (var name in captured)
            Assert.Equal("Saved", Save(store, Capture(name)));

        Assert.Equal(captured.OrderBy(static name => name, StringComparer.Ordinal), Names(store));
        foreach (var name in captured)
            Assert.Equal(name, Get(store, name)!["snapshot"]!.GetValue<string>());
    }

    [Fact]
    public void Store_DiffsBeyondTheResidentBudgetAndRetiresEveryCapture()
    {
        var first = Capture("first", ("x", new JsonObject { ["text"] = "before" }));
        var next = Capture("next", ("x", new JsonObject { ["text"] = "after" }));
        using var store = (IDisposable)NewStore(PayloadBytes(first));
        Assert.Equal("Saved", Save(store, first));
        Assert.Equal("Saved", Save(store, next));
        next["status"] = "MUTATED";
        Assert.Equal("PASS", Get(store, "next")!["status"]!.GetValue<string>());
        var args = new JsonObject { ["before"] = "first", ["after"] = "next", ["fields"] = new JsonArray("text") };
        var result = (CallToolResult)Method(Registry, "LegacyUiDiff").Invoke(null, [args, "running", store])!;
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"element_id":"x","changes":{"text":{"before":"before","after":"after"}}}]"""),
            Envelope(result)["data"]!["changed"]));
        Assert.Equal("Duplicate", Save(store, Capture("next")));
        store.Dispose();
        Assert.Empty(Names(store));
        Assert.Null(Get(store, "next"));
        Assert.Equal("Retired", Save(store, Capture("late")));
    }

    [Fact]
    public void Store_RejectsExhaustedBackingWithoutEvictingAdmittedNames()
    {
        using var store = (IDisposable)NewStore(32, 1024 * 1024);
        var text = new string('x', 500_000);
        foreach (var name in new[] { "first", "second" })
            Assert.Equal("Saved", Save(store, Capture(name, ("r", new JsonObject { ["text"] = text }))));

        Assert.Equal("CapacityExceeded", Save(store, Capture("late", ("r", new JsonObject { ["text"] = text }))));
        Assert.Null(Get(store, "late"));
        Assert.Equal(text, Get(store, "first")!["elements"]![0]!["text"]!.GetValue<string>());
        Assert.Equal(text, Get(store, "second")!["elements"]![0]!["text"]!.GetValue<string>());
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void SnapshotReplyAgreesWithCommittedNameWhenAuthorityChanges(bool beforeCommit)
    {
        var scope = Scope();
        using var store = (IDisposable)StoreOf(scope);
        var args = new JsonObject { ["fields"] = new JsonArray("text") };
        var observation = new JsonObject
        {
            ["kind"] = "legacy_discovery",
            ["window"] = new JsonObject { ["hwnd"] = "1", ["runtimeId"] = new JsonArray(1, 2) },
            ["data"] = new JsonObject
            {
                ["status"] = "PASS",
                ["fields"] = new JsonArray("text"),
                ["elements"] = new JsonArray(new JsonObject { ["element_id"] = "r", ["text"] = "whole" }),
                ["returned_count"] = 1,
                ["element_count"] = 1,
                ["omitted_count"] = 0,
            },
        };
        bool IsCurrent() => !beforeCommit && Get(store, "s") is null;
        var reply = (CallToolResult)Method(Registry, "PublishLegacySnapshot").Invoke(null,
            ["s", args, "running", scope, (Func<bool>)IsCurrent, observation])!;
        var body = Envelope(reply);
        if (beforeCommit)
        {
            Assert.NotNull(body["error"]);
            Assert.Null(Get(store, "s"));
        }
        else
        {
            Assert.Equal("whole", body["data"]!["elements"]![0]!["text"]!.GetValue<string>());
            Assert.Equal("whole", Get(store, "s")!["elements"]![0]!["text"]!.GetValue<string>());
        }
    }

    [Fact]
    public void Store_AdmitsTheSixtyFifthNameAcrossTheFormerProductionBoundary()
    {
        using var store = (IDisposable)NewStore();
        for (var i = 0; i < 65; i++)
        {
            var capture = Capture($"s{i:00}", ("x", new JsonObject { ["text"] = "", ["value"] = i }));
            if (i < 64)
                capture["elements"]![0]!["text"] = new string('x', 256 * 1024 - PayloadBytes(capture));
            Assert.Equal("Saved", Save(store, capture));
        }
        var args = new JsonObject { ["before"] = "s00", ["after"] = "s64", ["fields"] = new JsonArray("value") };
        var result = (CallToolResult)Method(Registry, "LegacyUiDiff").Invoke(null, [args, "running", store])!;
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"element_id":"x","changes":{"value":{"before":0,"after":64}}}]"""),
            Envelope(result)["data"]!["changed"]));
        Assert.Equal(65, Names(store).Length);
    }

    /// <summary>What one serialized capture occupies.</summary>
    private static int PayloadBytes(JsonObject capture) =>
        System.Text.Encoding.UTF8.GetByteCount(JsonSerializer.Serialize(capture));

    [Fact]
    public void Store_RetainsNamesOnlyWhileTheOwnerScopeLives()
    {
        var first = Scope(Capture("before"));
        Assert.Equal("before", Get(StoreOf(first), "before")!["snapshot"]!.GetValue<string>());

        // Stopping a session clears the scope and the session id; retiring it clears the scope
        // alone. Either way the selector returns a fresh store, so the old names are unreachable.
        var selector = Method(Registry, "SnapshotStoreFor");
        foreach (var (scope, sessionId) in new (object?, string?)[] { (null, "session"), (first, null) })
        {
            var retired = selector.Invoke(null, [scope, sessionId, "owner"])!;
            Assert.Empty(Names(retired));
            Assert.Null(Get(retired, "before"));
        }
    }

    private static object StoreOf(object scope) =>
        scope.GetType().GetProperty("Snapshots", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(scope)!;

    [Fact]
    public void SnapshotAndDiffArguments_MatchTheReleasedRequiredAndOptionalKeys()
    {
        Assert.True(Valid("ui_snapshot", """{"snapshot":"a","fields":["text"]}"""));
        Assert.True(Valid("ui_snapshot",
            """{"snapshot":"a","fields":["text","value"],"automation_id":"A","name":null,"control_type":"Button","root_id":null,"xpath":"/Window[1]","max_results":5}"""));
        Assert.False(Valid("ui_snapshot", """{"fields":["text"]}"""));
        Assert.False(Valid("ui_snapshot", """{"snapshot":"a"}"""));
        Assert.False(Valid("ui_snapshot", """{"snapshot":"a","fields":[7]}"""));
        Assert.False(Valid("ui_snapshot", """{"snapshot":"a","fields":[],"max_results":1.5}"""));
        Assert.False(Valid("ui_snapshot", """{"snapshot":"a","fields":["text"],"hwnd":"1"}"""));

        Assert.True(Valid("ui_diff", """{"before":"a","after":"b","fields":["text"]}"""));
        Assert.False(Valid("ui_diff", """{"before":"a","fields":["text"]}"""));
        Assert.False(Valid("ui_diff", """{"before":"a","after":"b","fields":["text"],"snapshot":"c"}"""));
        Assert.False(Valid("ui_diff", """{"before":"a","after":"b"}"""));
    }

    [Theory]
    [InlineData("ui_events", "{\"action\":\"\",\"buffer_id\":\"\"}")]
    [InlineData("ui_monitor_start", "{\"monitor_id\":\"\"}")]
    [InlineData("ui_monitor_poll", "{\"monitor_id\":\"\"}")]
    [InlineData("ui_monitor_wait", "{\"monitor_id\":\"\"}")]
    [InlineData("ui_monitor_events", "{\"monitor_id\":\"\"}")]
    public void EmptyPublicNamesAreStringsNotMissingParameters(string tool, string json) => Assert.True(Valid(tool, json));

    [Fact]
    public void SnapshotOmitsEmptySelectorStringsBeforeTheProviderQuery()
    {
        var values = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(
            """{"snapshot":"","fields":["enabled"],"automation_id":"","name":" ","control_type":null,"root_id":"Root","xpath":""}""")!;
        var args = Call(Registry, "LegacySnapshotArguments", values);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"snapshot":"","fields":["enabled"],"name":" ","root_id":"Root"}"""), args));
    }

    [Fact]
    public void UnknownFieldsKeepRepetitionsInReleasedCodePointOrder()
    {
        var fields = new JsonArray("\U00010000", "\uE000", "\U00010000", "enabled");
        var result = Call(Registry, "LegacySnapshotRefusalData", "ui_snapshot", "s", new JsonObject { ["fields"] = fields }, NewStore());
        Assert.True(JsonNode.DeepEquals(new JsonArray("\uE000", "\U00010000", "\U00010000"), result["invalid_fields"]));
    }

    [Fact]
    public void SnapshotRefusesUnknownFieldsBeforeTheNameDuplicate()
    {
        var store = NewStore();
        Assert.Equal("Saved", Save(store, Capture("taken")));
        var arguments = new JsonObject { ["fields"] = new JsonArray("text", "bogus") };

        var refusal = Assert.IsType<JsonObject>(Method(Registry, "LegacySnapshotRefusalData")
            .Invoke(null, ["ui_snapshot", "taken", arguments, store]));

        Assert.Equal("FAIL", refusal["status"]!.GetValue<string>());
        Assert.Equal("unknown UI fields", refusal["reason"]!.GetValue<string>());
        Assert.Equal(new[] { "bogus" }, refusal["invalid_fields"]!.AsArray().Select(node => node!.GetValue<string>()));

        var duplicate = Assert.IsType<JsonObject>(Method(Registry, "LegacySnapshotRefusalData")
            .Invoke(null, ["ui_snapshot", "taken", new JsonObject { ["fields"] = new JsonArray("text") }, store]));
        Assert.Equal("snapshot name already exists", duplicate["reason"]!.GetValue<string>());
    }

    [Fact]
    public async Task SnapshotRefusalsSettleBeforeTheWindowIsRead()
    {
        // The window binding is deliberately absent: a refusal that reads the bound
        // window would throw instead of answering, so this also pins the released order.
        var pending = Assert.IsAssignableFrom<Task<CallToolResult>>(Method(Registry, "CallLegacySnapshotAsync").Invoke(null,
            [new JsonObject { ["snapshot"] = "taken", ["fields"] = new JsonArray("text") }, "idle", Scope(Capture("taken")),
                null!, new Func<bool>(() => true), CancellationToken.None]));
        var duplicate = await pending;

        Assert.Equal("snapshot name already exists", Envelope(duplicate)["data"]!["reason"]!.GetValue<string>());
    }

    [Fact]
    public void DiffRefusesAnUnknownSnapshotWithoutTouchingTheWindow()
    {
        var arguments = new JsonObject { ["before"] = "alpha", ["after"] = "beta", ["fields"] = new JsonArray("text") };

        var result = (CallToolResult)Method(Registry, "LegacyUiDiff").Invoke(null,
            [arguments, "idle", StoreOf(Scope(Capture("alpha")))])!;
        var data = Envelope(result)["data"]!;

        Assert.Equal("FAIL", data["status"]!.GetValue<string>());
        Assert.Equal("snapshot not found", data["reason"]!.GetValue<string>());
        Assert.Equal(new[] { "alpha" },
            data["available_snapshots"]!.AsArray().Select(node => node!.GetValue<string>()));
    }

    [Fact]
    public void SpillCanReadAnAdmittedCaptureLargerThanItsAllocationChunk()
    {
        using var store = (IDisposable)NewStore(32);
        var text = new string('x', 1_048_577);
        Assert.Equal("Saved", Save(store, Capture("large", ("r", new JsonObject { ["text"] = text }))));
        Assert.Equal("Saved", Save(store, Capture("next", ("r", new JsonObject { ["text"] = "second" }))));
        Assert.Equal(text, Get(store, "large")!["elements"]![0]!["text"]!.GetValue<string>());
        Assert.Equal("second", Get(store, "next")!["elements"]![0]!["text"]!.GetValue<string>());
    }

    [Theory]
    [InlineData(false, 262_144)]
    [InlineData(true, 1_048_576)]
    public void AProviderFramePublishesTheWholeSnapshotOrLeavesItsNameUnused(bool snapshot, int limit)
    {
        // No window, pipe or session is opened. The synthetic input starts at the
        // provider output; framing, decoding and snapshot publication are production code.
        string nonce = Convert.ToHexString(System.Security.Cryptography.RandomNumberGenerator.GetBytes(32));
        string correlation = Guid.NewGuid().ToString("N");
        var serializer = Host.GetType("FlaUIBridge.Commands.DiscoveryResponseJson", true)!;
        var frame = Method(serializer, "SerializeObservation");
        var decoder = Host.GetType(AssemblyName + ".NativeUi.NativeUiInvokeBridgeClient", true)!;
        var request = new JsonObject { ["operation"] = "legacy_discovery" };
        var sizes = snapshot ? new[] { 270_512, limit - 1, limit, limit + 1 } : new[] { limit - 1, limit, limit + 1 };

        (string Text, string? Returned, string? SavedText, JsonObject Result, JsonObject Body) Measure(int bytes, bool snapshotFrame)
        {
            var scope = Scope();
            using var store = (IDisposable)StoreOf(scope);
            var args = new JsonObject { ["fields"] = new JsonArray("text"), ["automation_id"] = "field" };
            var value = new JsonObject { ["element_id"] = "field", ["text"] = "" };
            var data = new JsonObject
            {
                ["status"] = "PASS",
                ["fields"] = new JsonArray("text"),
                ["elements"] = new JsonArray(value),
                ["returned_count"] = 1,
                ["element_count"] = 1,
                ["omitted_count"] = 0,
                ["evidence_refs"] = new JsonArray(new JsonObject { ["kind"] = "ui_query", ["ref"] = "ui_query:field", ["summary"] = "returned=1 omitted=0 fields=text" })
            };
            var observation = new JsonObject
            {
                ["kind"] = "legacy_discovery",
                ["window"] = new JsonObject
                { ["hwnd"] = "1", ["runtimeId"] = new JsonArray(1, 2) },
                ["data"] = data
            };
            byte[] Encode() => (byte[])frame.Invoke(null, [nonce, correlation, observation, snapshotFrame])!;
            var text = new string('x', bytes - Encode().Length);
            value["text"] = text;
            Assert.Equal(bytes, JsonSerializer.SerializeToUtf8Bytes(new { nonce, correlationId = correlation, response = observation }).Length);
            var wire = JsonNode.Parse(Encode())!.AsObject();
            var result = Call(decoder, "ObservationResult", request, wire["response"]!.AsObject(), false);
            var reply = (CallToolResult)Method(Registry, "PublishLegacySnapshot").Invoke(null,
                ["s", args, "running", scope, (Func<bool>)(() => true), result])!;
            var body = Envelope(reply);
            var returned = body["data"]?["elements"]?[0]?["text"]?.GetValue<string>();
            var saved = Get(store, "s")?["elements"]?[0]?["text"]?.GetValue<string>();
            return (text, returned, saved, result, body);
        }

        foreach (var bytes in sizes)
        {
            var measured = Measure(bytes, snapshot);
            if (bytes <= limit)
            {
                Assert.Equal(measured.Text, measured.Returned);
                Assert.Equal(measured.Text, measured.SavedText);
            }
            else
            {
                Assert.Null(measured.Returned);
                Assert.Equal("UI_DISCOVERY_LIMIT_EXCEEDED", measured.Result["code"]?.GetValue<string>());
                Assert.NotNull(measured.Body["error"]);
                Assert.Null(measured.SavedText);
            }
        }
        if (!snapshot && Environment.GetEnvironmentVariable("SNAPSHOT_PROVIDER_SAMPLE") is { Length: > 0 } output)
        {
            // The handoff rows are measured through the named-snapshot serializer: the
            // ordinary 256 KiB boundary is admitted whole by the snapshot route, so the
            // three rows the released Python comparator replays come from that serializer
            // rather than from the ordinary observation ceiling it would otherwise hit.
            var rows = new JsonArray();
            foreach (var bytes in new[] { 262_143, 262_144, 262_145 })
            {
                var measured = Measure(bytes, snapshotFrame: true);
                Assert.Equal(measured.Text, measured.Returned);
                Assert.Equal(measured.Text, measured.SavedText);
                rows.Add(new JsonObject
                {
                    ["inputFrameBytes"] = bytes,
                    ["fieldBytes"] = measured.Text.Length,
                    ["returnedBytes"] = measured.Returned?.Length,
                    ["saved"] = measured.SavedText is not null,
                    ["error"] = measured.Body["error"]?.DeepClone()
                });
            }
            using var stream = new FileStream(output, FileMode.CreateNew, FileAccess.Write, FileShare.None);
            JsonSerializer.Serialize(stream, rows);
        }
    }

    [Fact]
    public void DiffReturnsBothLargeValuesFromIndividuallyAdmittedCaptures()
    {
        string oldText = new('a', 140_000), newText = new('b', 140_000);
        using var store = (IDisposable)NewStore();
        Assert.Equal("Saved", Save(store, Capture("a", ("field", new JsonObject { ["text"] = oldText }))));
        Assert.Equal("Saved", Save(store, Capture("b", ("field", new JsonObject { ["text"] = newText }))));
        var args = new JsonObject { ["before"] = "a", ["after"] = "b", ["fields"] = new JsonArray("text") };
        var reply = (CallToolResult)Method(Registry, "LegacyUiDiff").Invoke(null, [args, "running", store])!;
        var pair = Envelope(reply)["data"]!["changed"]![0]!["changes"]!["text"]!;
        Assert.Equal(oldText, pair["before"]!.GetValue<string>());
        Assert.Equal(newText, pair["after"]!.GetValue<string>());
    }

    [Fact]
    public void DiffPublishesTheReleasedDiffForStoredCaptures()
    {
        var arguments = new JsonObject { ["before"] = "before", ["after"] = "after", ["fields"] = new JsonArray("text") };

        var result = (CallToolResult)Method(Registry, "LegacyUiDiff").Invoke(null, [arguments, "idle",
            StoreOf(Scope(Capture("before", ("x", new JsonObject { ["text"] = "old" })),
                Capture("after", ("x", new JsonObject { ["text"] = "new" }))))])!;
        var data = Envelope(result)["data"]!;

        Assert.Equal("PASS", data["status"]!.GetValue<string>());
        Assert.Equal("before", data["before"]!.GetValue<string>());
        Assert.Equal("after", data["after"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""[{"element_id":"x","changes":{"text":{"before":"old","after":"new"}}}]"""),
            data["changed"]));
    }

    /// <summary>An owner scope with its own store, seeded with the given captures.</summary>
    private static object Scope(params JsonObject[] captures) => Scope("session", "owner", captures);

    [Fact]
    public void DiffReportsReleasedRefusalWhenTheSessionHasNoStore()
    {
        // No scope at all is the released idle and after-stop shape: the diff still answers,
        // names the missing pair, and lists no available capture.
        var arguments = new JsonObject { ["before"] = "before", ["after"] = "after", ["fields"] = new JsonArray("text") };

        var idle = (CallToolResult)Method(Registry, "LegacyUiDiff").Invoke(null,
            [arguments, "idle", Method(Registry, "SnapshotStoreFor").Invoke(null, [null, "session", "owner"])])!;
        var data = Envelope(idle)["data"]!;

        Assert.Equal("FAIL", data["status"]!.GetValue<string>());
        Assert.Equal("snapshot not found", data["reason"]!.GetValue<string>());
        Assert.Equal("before", data["before"]!.GetValue<string>());
        Assert.Equal("after", data["after"]!.GetValue<string>());
        Assert.Empty(Assert.IsType<JsonArray>(data["available_snapshots"]));
        Assert.Null(data["error"]);
    }

    [Fact]
    public void SnapshotStoreForHidesAnotherSessionOrAnotherOwner()
    {
        var scope = Scope("session", "owner", Capture("kept"));
        var store = Method(Registry, "SnapshotStoreFor");

        Assert.Same(StoreOf(scope), store.Invoke(null, [scope, "session", "owner"]));
        foreach (var (sessionId, owner) in new (string?, string?)[] { ("other", "owner"), ("session", "other"), ("session", null), (null, null) })
        {
            var isolated = store.Invoke(null, [scope, sessionId, owner])!;
            Assert.Empty(Names(isolated));
            Assert.Null(Get(isolated, "kept"));
        }
    }

    private static object Scope(string sessionId, string? owner, params JsonObject[] captures)
    {
        var type = Registry.GetNestedType("LegacyWpfScope", BindingFlags.NonPublic)
            ?? throw new InvalidOperationException("LegacyWpfScope is missing.");
        var scope = Activator.CreateInstance(type, BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public,
            binder: null, args: [sessionId, owner], culture: null)!;
        var store = StoreOf(scope);
        foreach (var capture in captures)
            Assert.Equal("Saved", Save(store, capture));
        return scope;
    }

    private static JsonObject Envelope(CallToolResult result) =>
        JsonNode.Parse(result.StructuredContent!.Value.GetRawText())!.AsObject();

    [Fact]
    public void LegacyCatalogPublishesTheReleasedSnapshotAndDiffSchemas()
    {
        var released = JsonNode.Parse(File.ReadAllText(Path.Combine(RepositoryLayout.Root,
            "tests", "fixtures", "installed_python_0.23.17", "catalog.json")))!["catalog"]!["tools"]!;
        var listed = Method(Host.GetType(AssemblyName + ".Program+ToolCatalog", throwOnError: true)!, "LegacyList")
            .Invoke(null, null)!;

        foreach (var name in new[] { "ui_snapshot", "ui_diff", "ui_query" })
        {
            var tool = Assert.Single(((IEnumerable)listed.GetType().GetProperty("Tools")!.GetValue(listed)!)
                .Cast<object>(), entry => Text(entry, "Name") == name);
            Assert.True(JsonNode.DeepEquals(released[name]!["inputSchema"],
                JsonNode.Parse(((JsonElement)tool.GetType().GetProperty("InputSchema")!.GetValue(tool)!).GetRawText())), name);

            var annotations = tool.GetType().GetProperty("Annotations")!.GetValue(tool)!;
            Assert.Equal(true, (bool?)annotations.GetType().GetProperty("ReadOnlyHint")!.GetValue(annotations));
            Assert.Equal(false, (bool?)annotations.GetType().GetProperty("OpenWorldHint")!.GetValue(annotations));
            Assert.Null(annotations.GetType().GetProperty("IdempotentHint")!.GetValue(annotations));

            // The existing native ui_query text was published by NCD-028 and is left alone;
            // the two new tools carry the released description verbatim.
            if (name != "ui_query")
                Assert.Equal(released[name]!["description"]!.GetValue<string>(), Text(tool, "Description"));
        }
    }

    private static bool Valid(string name, string arguments)
    {
        var values = new Dictionary<string, JsonElement>(StringComparer.Ordinal);
        foreach (var pair in JsonNode.Parse(arguments)!.AsObject())
            values[pair.Key] = JsonDocument.Parse(pair.Value?.ToJsonString() ?? "null").RootElement.Clone();
        return (bool)Method(Registry, "ValidLegacyWpfArguments").Invoke(null, [name, values])!;
    }

    private static string Text(object instance, string property) =>
        instance.GetType().GetProperty(property)!.GetValue(instance) as string ?? string.Empty;
}
