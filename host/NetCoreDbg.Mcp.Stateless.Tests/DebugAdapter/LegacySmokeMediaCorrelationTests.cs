using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeMediaCorrelationTests
{
    private const string Schema = "netcoredbg.runtime_smoke.correlation.v1";
    private const string Redacted = "<redacted correlation identity>";
    private const BindingFlags Methods = BindingFlags.Static | BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    [Theory]
    [InlineData("[]", "transition.correlation must be an object")]
    [InlineData("{\"scope\":\"anything\",\"required_sources\":[\"receipt\"]}", "transition.correlation.scope must be media_instance")]
    [InlineData("{\"scope\":\"media_instance\",\"required_sources\":[]}", "transition.correlation.required_sources must be a non-empty list")]
    [InlineData("{\"scope\":\"media_instance\",\"required_sources\":\"receipt\"}", "transition.correlation.required_sources must be a non-empty list")]
    [InlineData("{\"scope\":\"media_instance\",\"required_sources\":[\" \"]}", "transition.correlation.required_sources[0] must be a non-empty string")]
    [InlineData("{\"scope\":\"media_instance\",\"required_sources\":[7]}", "transition.correlation.required_sources[0] must be a non-empty string")]
    [InlineData("{\"scope\":\"media_instance\",\"required_sources\":[\"receipt\",\"receipt\"]}", "transition.correlation.required_sources[1] duplicates earlier source: receipt")]
    [InlineData("{\"scope\":\"media_instance\",\"required_sources\":[\"receipt\"],\"identity\":{}}", "transition.correlation has unsupported fields: ['identity']")]
    public void MalformedPolicyCannotEnableCorrelation(string declaration, string error)
    {
        var errors = new List<string>();
        Assert.Null(Parse(JsonNode.Parse(declaration), errors));
        Assert.Equal(error, Assert.Single(errors));
    }

    [Theory]
    [InlineData("{}")]
    [InlineData("{\"correlation\":null}")]
    public void MissingOrNullPolicyDoesNotEmitAnEnvelope(string transition)
    {
        var errors = new List<string>();
        var policy = Parse(JsonNode.Parse(transition)!["correlation"], errors);
        var origin = Origin();
        var redactor = Redactor();
        Assert.Null(Compare(policy, origin, redactor, Observe("receipt", origin, redactor)));
        Assert.Empty(errors);
    }

    [Fact]
    public void RolledBackReceiptCannotCertifyTheSameReceiverButCanAdvanceOnANewLifetime()
    {
        var history = Activator.CreateInstance(Type("LegacySmokeReceiptHistory"), nonPublic: true)!;
        object Bind(object origin, int id) => Call("LegacySmokeReceiptHistory", "Bind", null, origin, new[] { 4, id })!;
        bool Accepted(object receiver, long before, long after) =>
            (bool)Call("LegacySmokeReceiptHistory", "TryAdvance", history, receiver, before, after)!;
        var first = Bind(Origin(), 9);
        Assert.True(Accepted(first, 8, 9));
        Assert.False(Accepted(Bind(Origin(6, "second-transition"), 9), 2, 3));
        Assert.False(Accepted(first, 2, 9));
        Assert.False(Accepted(first, 11, 10));
        Assert.True(Accepted(first, 2, 10));
        Assert.True(Accepted(Bind(Origin(3, 83), 9), 2, 3));
        Assert.True(Accepted(Bind(Origin(), 10), 2, 3));
    }

    [Fact]
    public void RequiredSourcesUsePlanOrderAndTheReferenceLowercaseDigests()
    {
        var origin = Origin();
        var redactor = Redactor();
        var result = Compare(Policy("debug", "receipt", "Receipt", " receipt "), origin, redactor,
            Observe(" receipt ", origin, redactor), Observe("receipt", origin, redactor),
            Observe("Receipt", origin, redactor), Observe("debug", origin, redactor, " engine-01 "),
            Observe("unrequested", null, redactor, admitted: false))!.AsObject();
        Assert.Equal(new[] { "schema", "scope", "status", "comparison", "identity", "sources" }, result.Select(property => property.Key));
        Assert.Equal(Schema, (string?)result["schema"]);
        Assert.Equal("media_instance", (string?)result["scope"]);
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal("SAME_MEDIA_INSTANCE", (string?)result["comparison"]);
        Assert.Equal(new[] { "debug", "receipt", "Receipt", " receipt " }, Strings(result["sources"]));
        Assert.Equal(new[] { "media_engine_sha256", "media_instance_sha256" }, result["identity"]!.AsObject().Select(property => property.Key));
        Assert.Equal("7c24d6c4ee89a2fb9d80094dffd2626d2b711f960b5513af89bdf95067584daa", (string?)result["identity"]!["media_engine_sha256"]);
        Assert.Equal("b5f7caf51f752ccd762e1318592fa6b3c7b10b23fbffd11ba4efe1b1cafa91f0", (string?)result["identity"]!["media_instance_sha256"]);
    }

    [Fact]
    public void MissingInvalidAndDuplicateSourcesRemainSeparateAndOrdered()
    {
        var origin = Origin();
        var redactor = Redactor();
        var result = Compare(Policy("absent", "duplicate", "stale", "partial", "absent-next"), origin, redactor,
            Observe("partial", origin, redactor, instance: null), Observe("duplicate", origin, redactor),
            Observe("stale", origin, redactor, admitted: false), Observe("duplicate", origin, redactor, admitted: false))!.AsObject();
        Assert.Equal(new[] { "schema", "scope", "status", "comparison", "reason", "sources", "missing_sources", "invalid_sources", "ambiguous_sources" },
            result.Select(property => property.Key));
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal("NOT_COMPARABLE", (string?)result["comparison"]);
        Assert.Equal("required correlation identity is unavailable", (string?)result["reason"]);
        Assert.Equal(new[] { "absent", "absent-next" }, Strings(result["missing_sources"]));
        Assert.Equal(new[] { "stale", "partial" }, Strings(result["invalid_sources"]));
        Assert.Equal(new[] { "duplicate" }, Strings(result["ambiguous_sources"]));
    }

    [Theory]
    [InlineData(0, 8L)]
    [InlineData(1, "another-session")]
    [InlineData(2, 406)]
    [InlineData(3, 27)]
    [InlineData(4, "another-run")]
    [InlineData(5, "another-case")]
    [InlineData(6, "another-transition")]
    [InlineData(7, 1)]
    [InlineData(8, "another-action")]
    [InlineData(9, "ui.click")]
    public void EqualDigestsCannotCertifyAForeignOriginEvenWhenAllSamplesShareIt(int index, object mismatch)
    {
        var owner = Origin();
        var foreign = Origin(index, mismatch);
        var redactor = Redactor();
        var policy = Policy("debug", "receipt");
        AssertUnequal(Compare(policy, owner, redactor, Observe("debug", owner, redactor), Observe("receipt", foreign, redactor)));
        AssertUnequal(Compare(policy, owner, redactor, Observe("debug", foreign, redactor), Observe("receipt", foreign, redactor)));
    }

    [Fact]
    public void EqualOriginsCannotCertifyDifferentDigestsOrAnUnboundOwner()
    {
        var origin = Origin();
        var redactor = Redactor();
        AssertUnequal(Compare(Policy("debug", "receipt"), origin, redactor,
            Observe("debug", origin, redactor), Observe("receipt", origin, redactor, instance: "media-02")));
        var noBirth = Origin(3, 0);
        AssertUnequal(Compare(Policy("receipt"), noBirth, redactor, Observe("receipt", noBirth, redactor)));
    }

    [Fact]
    public void SchemaMismatchedEvidenceIsUnavailableAndStillRedacted()
    {
        var origin = Origin();
        var redactor = Redactor();
        var raw = new JsonObject
        {
            ["schema"] = "different", ["media_engine_id"] = "foreign-engine", ["media_instance_id"] = "foreign-instance",
        };
        var sample = Call("LegacySmokeMediaCorrelation", "ObserveRaw", null, "receipt", origin, raw, true, redactor)!;
        var result = Compare(Policy("receipt"), origin, redactor, sample)!;
        Assert.Equal(new[] { "receipt" }, Strings(result["invalid_sources"]));
        Assert.Equal(Redacted, Call("LegacySmokeMediaRedactor", "RedactLabel", redactor, "foreign-instance"));
    }

    [Fact]
    public void CompositeAndSeparateDapScalarsDecodeOnceAndMatchAnUnmodifiedReceipt()
    {
        var origin = Origin();
        var redactor = Redactor();
        const string engine = "\"engine-01\"";
        const string instance = "\"media-01\"";
        var composite = Call("LegacySmokeMediaCorrelation", "ObserveDapComposite", null,
            "trace", origin, JsonSerializer.Serialize($"{engine}|{instance}"), "|", true, redactor)!;
        var separate = Call("LegacySmokeMediaCorrelation", "ObserveDapValues", null,
            "debug", origin, JsonSerializer.Serialize(engine), JsonSerializer.Serialize(instance), true, redactor)!;
        var result = Compare(Policy("trace", "debug", "receipt"), origin, redactor,
            composite, separate, Observe("receipt", origin, redactor, engine, instance))!;
        Assert.Equal("SAME_MEDIA_INSTANCE", (string?)result["comparison"]);
        Assert.Equal("4947bbeb4b825d8d9a608e9dabf4a077925465b4b69edf0fed344d7d022f04e9", (string?)result["identity"]!["media_engine_sha256"]);
        Assert.Equal("f51d6b49c184b06359e05467cc1e7a3852ce3fc641db30f3abf9d28cda5d9361", (string?)result["identity"]!["media_instance_sha256"]);
    }

    [Fact]
    public void RedactionKeepsProtocolAndEvidenceButDropsRawFieldsAndConditionOperands()
    {
        var redactor = Redactor();
        var origin = Origin();
        Observe("receipt", origin, redactor, "status", "PASS");
        Observe("partial", origin, redactor, "café\"☃", "media-private", admitted: false);
        var evidence = new JsonObject
        {
            ["kind"] = "debug.evaluate", ["status"] = "PASS", ["route"] = "native", ["name"] = "label-media-private",
            ["value"] = new JsonObject
            {
                ["media_engine_id"] = "unseen engine", ["media_instance_id"] = "unseen instance",
                ["correlation"] = new JsonObject { ["schema"] = Schema, ["media_engine_id"] = "unseen engine" },
                ["status"] = "PASS", ["[media-private]"] = "found: café\"☃; escaped: caf\\u00e9\\\"\\u2603; native: caf\\u00E9\\u0022\\u2603",
                ["condition"] = new JsonObject
                {
                    ["jsonpath"] = "$.correlation.media_instance_id", ["expected"] = "unseen expected", ["value"] = "unseen actual",
                    ["redacted_fields"] = "independent evidence",
                },
                ["untouched"] = "mymedia-privatesuffix",
            },
        };
        var result = (JsonObject)Call("LegacySmokeMediaRedactor", "RedactResultRecord", redactor, evidence, false)!;
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal("debug.evaluate", (string?)result["kind"]);
        Assert.Equal("native", (string?)result["route"]);
        Assert.Equal($"label-{Redacted}", (string?)result["name"]);
        var value = result["value"]!.AsObject();
        Assert.Equal(Redacted, (string?)value[Redacted]);
        Assert.Equal($"found: {Redacted}; escaped: {Redacted}; native: {Redacted}", (string?)value[$"[{Redacted}]"]);
        Assert.Equal("mymedia-privatesuffix", (string?)value["untouched"]);
        Assert.False(value.ContainsKey("media_engine_id"));
        Assert.False(value.ContainsKey("media_instance_id"));
        Assert.False(value.ContainsKey("correlation"));
        var condition = value["condition"]!.AsObject();
        Assert.False(condition.ContainsKey("expected"));
        Assert.False(condition.ContainsKey("value"));
        Assert.Equal("independent evidence", (string?)condition["redacted_fields#2"]);
        Assert.Equal(new[] { "expected", "value" }, Strings(condition["redacted_fields"]));
        Assert.Equal("unseen engine", (string?)evidence["value"]!["media_engine_id"]);
        var publicCondition = (JsonNode)Call("LegacySmokeMediaRedactor", "RedactPublicJson", redactor,
            new JsonObject { ["jsonpath"] = "$.state", ["expected"] = "never observed" }, true)!;
        Assert.Equal(new[] { "expected" }, Strings(publicCondition["redacted_fields"]));
        Assert.DoesNotContain("never observed", publicCondition.ToJsonString(), StringComparison.Ordinal);
    }

    [Fact]
    public void RedactedKeysCannotOverwriteEachOtherAndPublicLabelsCannotSelectASample()
    {
        var redactor = Redactor();
        var origin = Origin();
        var selfNamed = Observe("engine-01", origin, redactor);
        var other = Observe("media-01", origin, redactor);
        var evidence = new JsonObject { ["engine-01"] = "playing", ["media-01"] = "paused", [Redacted] = "preserved", [$"{Redacted}#2"] = "also preserved" };
        var result = (JsonObject)Call("LegacySmokeMediaRedactor", "RedactPublicJson", redactor, evidence, false)!;
        Assert.Equal("preserved", (string?)result[Redacted]);
        Assert.Equal("also preserved", (string?)result[$"{Redacted}#2"]);
        Assert.Equal("playing", (string?)result[$"{Redacted}#3"]);
        Assert.Equal("paused", (string?)result[$"{Redacted}#4"]);
        Assert.Equal($"probe-{Redacted}", Call("LegacySmokeMediaRedactor", "RedactLabel", redactor, "probe-media-01"));
        Assert.Equal("probe-media-01", Call("LegacySmokeMediaRedactor", "RedactLabel", Redactor(), "probe-media-01"));
        var comparison = Compare(Policy("engine-01", "probe-media-01"), origin, redactor, selfNamed, other)!;
        Assert.Equal(new[] { Redacted }, Strings(comparison["invalid_sources"]));
        Assert.Equal(new[] { $"probe-{Redacted}" }, Strings(comparison["missing_sources"]));
        Assert.Equal(new[] { Redacted, $"probe-{Redacted}" }, Strings(comparison["sources"]));
    }

    [Fact]
    public async Task DiagnosticCutIncludesPublicationsDuringPreDispatchPreparation()
    {
        var transition = Type("LegacySmokeMediaTransition");
        var history = Activator.CreateInstance(Type("LegacySmokeReceiptHistory"), nonPublic: true);
        var ctor = Assert.Single(transition.GetConstructors(Methods));
        var hookType = ctor.GetParameters()[3].ParameterType;
        var hook = hookType.GetMethod("Invoke")!.GetParameters()
            .Select(parameter => System.Linq.Expressions.Expression.Parameter(parameter.ParameterType)).ToArray();
        int publication = 0;
        int snapshot = -1;
        Func<Task> trace = async () => { await Task.Yield(); publication = 1; };
        var awaitTrace = System.Linq.Expressions.Expression.Lambda(hookType,
            System.Linq.Expressions.Expression.Invoke(System.Linq.Expressions.Expression.Constant(trace)), hook).Compile();
        var media = ctor.Invoke([Policy("handler"), Redactor(), history, awaitTrace]);
        transition.GetProperty("CapturePublications", Methods)!.SetValue(media,
            (Action<CancellationToken>)(_ => snapshot = publication));
        await (Task)Call("LegacySmokeMediaTransition", "MarkBeforeDispatchAsync", media, CancellationToken.None)!;
        Assert.Equal(1, snapshot);
    }

    [Theory]
    [InlineData(0, true, "BLOCKED", "NOT_COMPARABLE")]
    [InlineData(1, true, "PASS", "SAME_MEDIA_INSTANCE")]
    [InlineData(1, false, "BLOCKED", "NOT_COMPARABLE")]
    [InlineData(2, true, "FAIL", "NOT_COMPARABLE")]
    public async Task OnlyOneRetainedTraceAfterDispatchCanCertifyMedia(int afterCount, bool retain, string status, string comparison)
    {
        var registryType = Production.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!
            .GetNestedType("DebugSessionRegistry", BindingFlags.NonPublic)!;
        System.Type Nested(string name) => registryType.GetNestedType(name, BindingFlags.NonPublic)!;
        await using var registry = (IAsyncDisposable)Activator.CreateInstance(registryType, Methods, null, [null], null)!;
        const string pointId = "tp-1";
        const string owner = "trace-owner";
        const string prepValue = "prep-engine|prep-media";
        const string handlerValue = "handler-engine|handler-media";
        var point = Activator.CreateInstance(Nested("LegacyTracepoint"), [pointId, "Fixture.cs", 3, "handler", 1L, 1L])!;
        var scope = point.GetType().GetMethod("HitScope", Methods)!.Invoke(point, [7L, owner])!;
        var queue = registryType.GetField("_legacyTraceLog", Methods)!.GetValue(registry)!;
        void Append(long sequence, string value)
        {
            var entry = Activator.CreateInstance(Nested("LegacyTraceEntry"), ["Fixture.cs", 3, "handler", value, 42, pointId])!;
            entry.GetType().GetProperty("SmokeScope", Methods)!.SetValue(entry, scope);
            entry.GetType().GetProperty("Sequence", Methods)!.SetValue(entry, sequence);
            queue.GetType().GetMethod("Enqueue")!.Invoke(queue, [entry]);
            registryType.GetField("_legacyTraceAppendCount", Methods)!.SetValue(registry, sequence);
        }
        void SetHits(long hits)
        {
            var state = Activator.CreateInstance(Nested("LegacySmokeTraceHits"),
                [scope, 0L, hits, Enum.ToObject(Type("LegacyRuntimeSmokeTraceHit"), 0)])!;
            point.GetType().GetProperty("SmokeHits", Methods)!.SetValue(point, state);
            point.GetType().GetProperty("HitCount", Methods)!.SetValue(point, hits);
        }

        var transitionType = Type("LegacySmokeMediaTransition");
        var constructor = Assert.Single(transitionType.GetConstructors(Methods));
        var history = Activator.CreateInstance(Type("LegacySmokeReceiptHistory"), nonPublic: true);
        var transition = constructor.Invoke([Policy("handler"), Redactor(), history, null]);
        var origin = Origin();
        transitionType.GetProperty("Origin", Methods)!.SetValue(transition, origin);
        var probe = new JsonObject { ["correlation_source"] = "handler", ["expected_hit_count"] = 1, ["expected_route"] = "handler" };
        var project = registryType.GetMethod("ProjectLegacySmokeTracepoint", Methods)!;
        JsonObject Project(bool after, object? watermark = null) =>
            (JsonObject)project.Invoke(registry, [new JsonObject(), probe, point, after, null, 7L, owner, transition, watermark])!;

        Assert.Equal(0L, (long?)Project(false)["value"]?["hit_count"]);
        Append(1, prepValue);
        SetHits(1);
        var watermark = Assert.Single(Nested("LegacySmokeDispatchTrace").GetConstructors(Methods)).Invoke([point, scope, 1L, 1L]);
        for (int i = 0; retain && i < afterCount; i++) Append(2 + i, handlerValue);
        SetHits(1 + afterCount);

        var row = Project(true, watermark);
        Call("LegacySmokeMediaTransition", "AddProbe", transition, probe, row, origin, true);
        var envelope = Assert.IsType<JsonObject>(Call("LegacySmokeMediaTransition", "Compare", transition, true));
        Assert.Equal(status, (string?)row["status"]);
        Assert.Equal(retain ? afterCount : 0L, (long?)row["value"]?["hit_count"]);
        Assert.Equal(comparison, (string?)envelope["comparison"]);
        if (comparison == "SAME_MEDIA_INSTANCE")
        {
            var redactor = Redactor();
            var expected = Compare(Policy("handler"), origin, redactor, Observe("handler", origin, redactor, "handler-engine", "handler-media"));
            Assert.True(JsonNode.DeepEquals(expected?["identity"], envelope["identity"]));
        }
        if (retain && afterCount == 1)
        {
            probe.Remove("expected_hit_count");
            probe["expected"] = $"contains:{handlerValue}";
            var matched = Project(true, watermark);
            Assert.Equal("PASS", (string?)matched["status"]);
            Assert.DoesNotContain(handlerValue, matched.ToJsonString(), StringComparison.Ordinal);
            probe.Remove("expected");
            probe["expect"] = $"contains:{prepValue}";
            var mismatch = Project(true, watermark);
            Assert.Equal("FAIL", (string?)mismatch["status"]);
            Assert.DoesNotContain(prepValue, mismatch.ToJsonString(), StringComparison.Ordinal);
        }
        Assert.DoesNotContain(prepValue, row.ToJsonString(), StringComparison.Ordinal);
        Assert.DoesNotContain(handlerValue, row.ToJsonString(), StringComparison.Ordinal);
    }

    private static void AssertUnequal(JsonNode? result)
    {
        var envelope = Assert.IsType<JsonObject>(result);
        Assert.Equal("BLOCKED", (string?)envelope["status"]);
        Assert.Equal("NOT_COMPARABLE", (string?)envelope["comparison"]);
        Assert.Equal("correlation tuples are unequal", (string?)envelope["reason"]);
        Assert.False(envelope.ContainsKey("identity"));
        Assert.False(envelope.ContainsKey("invalid_sources"));
    }

    private static string?[] Strings(JsonNode? node) => node!.AsArray().Select(value => (string?)value).ToArray();

    private static object Policy(params string[] sources)
    {
        var errors = new List<string>();
        var declaration = new JsonObject
        {
            ["scope"] = "media_instance",
            ["required_sources"] = new JsonArray(sources.Select(source => (JsonNode?)JsonValue.Create(source)).ToArray()),
        };
        var policy = Parse(declaration, errors);
        Assert.Empty(errors);
        Assert.IsType(Type("LegacySmokeMediaPolicy"), policy);
        return policy!;
    }

    private static object? Parse(JsonNode? node, List<string> errors) => Call("LegacySmokeMediaPolicy", "Parse", null, node, "transition", errors);

    private static object Origin(int index = -1, object? mismatch = null)
    {
        object?[] fields = [7L, "session-01", 404, 26UL, "run-01", "case-01", "play", 0, "action-01", "ui.invoke"];
        if (index >= 0) fields[index] = index == 3 ? Convert.ToUInt64(mismatch) : mismatch;
        return Activator.CreateInstance(Type("LegacySmokeMediaOrigin"), fields)!;
    }

    private static object Redactor() => Activator.CreateInstance(Type("LegacySmokeMediaRedactor"))!;

    private static object Observe(string source, object? origin, object redactor, string? engine = "engine-01",
        string? instance = "media-01", bool admitted = true) => Call("LegacySmokeMediaCorrelation", "Observe", null, source, origin, engine, instance, admitted, redactor)!;

    private static JsonNode? Compare(object? policy, object? origin, object redactor, params object[] samples)
    {
        var typedSamples = Array.CreateInstance(Type("LegacySmokeMediaSample"), samples.Length);
        Array.Copy(samples, typedSamples, samples.Length);
        return (JsonNode?)Call("LegacySmokeMediaCorrelation", "Compare", null, policy, origin, typedSamples, redactor);
    }

    private static Type Type(string name) => Production.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter." + name, throwOnError: true)!;

    private static object? Call(string type, string method, object? target, params object?[] arguments) =>
        Type(type).GetMethod(method, Methods)!.Invoke(target, arguments);
}
