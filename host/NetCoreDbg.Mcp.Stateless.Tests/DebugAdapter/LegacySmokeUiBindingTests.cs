using System.Linq.Expressions;
using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeUiBindingTests
{
    private const BindingFlags Any = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static;
    private static readonly Assembly Host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    [Theory]
    [InlineData(1, true)]
    [InlineData(3, true)]
    [InlineData(4, false)]
    public async Task FirstWindowMustArriveBeforeTheLaunchRetires(int available, bool expected)
    {
        var method = Host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", true)!
            .GetMethod("AwaitSmokeWindowAsync", Any)!;
        var samples = 0;
        Func<bool> current = () => samples < 3 || available == 3;
        Func<bool> ready = () => ++samples == available;
        var bound = (Task<bool>)method.Invoke(null, [current, ready, CancellationToken.None])!;
        Assert.Equal(expected, await bound);
        Assert.Equal(Math.Min(3, available), samples);
    }

    [Fact]
    public async Task CancelledLaunchDoesNotReadAnotherWindow()
    {
        var method = Host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", true)!
            .GetMethod("AwaitSmokeWindowAsync", Any)!;
        using var source = new CancellationTokenSource();
        var samples = 0;
        Func<bool> ready = () => { samples++; source.Cancel(); return false; };
        var bound = (Task<bool>)method.Invoke(null, [(Func<bool>)(() => true), ready, source.Token])!;
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => bound);
        Assert.Equal(1, samples);
    }

    [Fact]
    public void SmokePauseRetainsTheApplicationThreadUntilExitAndHonorsUserSelection()
    {
        var type = Resolve("NetCoreDbgSession").GetNestedType("LaunchThread", BindingFlags.NonPublic)!;
        var lifetime = Activator.CreateInstance(type)!;
        void Event(string name, int id) => type.GetMethod(name, Any)!.Invoke(lifetime, [id]);
        int? Select(int? requested = null, int? current = null) =>
            (int?)type.GetMethod("Select", Any)!.Invoke(lifetime, [requested, current]);

        Assert.Null(Select());
        Event("Started", 40);
        Event("Started", 11);
        Assert.Equal(40, Select());
        Assert.Equal(11, Select(current: 11));
        Assert.Equal(17, Select(requested: 17, current: 11));
        Event("Exited", 11);
        Assert.Equal(40, Select());
        Event("Exited", 40);
        Event("Started", 40);
        Assert.Null(Select());
    }

    [Theory]
    [InlineData("Completed", "PASS")]
    [InlineData("Refused", "BLOCKED")]
    [InlineData("Unknown", "IMPASSE")]
    public async Task ProtectedClickOnlyInvokesTheOriginalScopedSelector(string delivery, string expected)
    {
        var calls = new List<(string Command, JsonObject Arguments)>();
        var plan = Plan("""{"kind":"ui.click","selector":{"automationId":"Play","rootAutomationId":"Media"},"input_policy":{"no_global_input":false}}""");
        plan["input_policy"] = JsonNode.Parse("""{"no_global_input":true}""");
        var result = await Run(plan, (command, args) =>
        {
            calls.Add((command, args));
            return delivery == "Completed" ? (delivery, JsonNode.Parse("""{"invoked":true,"method":"InvokePattern"}""")!.AsObject(), null, null)
                : (delivery, null, "original receiver could not be confirmed", null);
        });
        var call = Assert.Single(calls);
        Assert.Equal("Invoke", call.Command);
        Assert.Equal("Play", (string?)call.Arguments["automation_id"]);
        Assert.Equal("Media", (string?)call.Arguments["root_id"]);
        Assert.Equal(expected, (string?)result["status"]);
        var action = ActionOf(result);
        Assert.Equal(delivery, (string?)action["delivery"]);
        Assert.Equal(false, (bool?)action["physical_fallback_attempted"]);
        Assert.Equal(delivery == "Unknown" ? true : null, (bool?)action["outcome_unknown"]);
    }

    [Fact]
    public async Task DuplicateGridIdentityCannotDispatchOrFallBackToIndices()
    {
        var plan = Plan("""
            {"kind":"ui.grid.select","selector":{"automation_id":"Grid"},"identity":{"column":"Name"},
             "row_identities":[" First", "First", "Second"],"indices":[2]}
            """);
        var result = await Run(plan, (_, _) => throw new InvalidOperationException("Duplicate identities were dispatched."));
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal("Refused", (string?)ActionOf(result)["delivery"]);
        Assert.Equal("grid identity selection contains duplicate identities", (string?)ActionOf(result)["reason"]);
    }

    [Theory]
    [InlineData("seed", "absent", "FAIL")]
    [InlineData("", "", "FAIL")]
    [InlineData("seed", "ee", "PASS")]
    public async Task TextAssertionPublishesOnlyConfirmedValues(string actual, string required, string status)
    {
        var plan = Plan("""{"kind":"ui.noop"}""");
        plan["cases"]![0]!["transitions"]![0]!["probes"] = JsonNode.Parse($$$"""
            [{"name":"precondition","kind":"ui.text","action":"assert","phase":"before",
              "selector":{"automation_id":"Editor"},"contains":"{{{required}}}","must_exist":true}]
            """);
        var result = await Run(plan, (command, _) => command == "TextRead"
            ? ("Completed", new JsonObject { ["text"] = actual }, null, null)
            : throw new InvalidOperationException(command));
        var step = result["cases"]![0]!["transitions"]![0]!;
        Assert.Equal(status, (string?)result["status"]);
        var row = Assert.Single(step["probes"]!["before"]!.AsArray())!.AsObject();
        Assert.Equal(status, (string?)row["status"]);
        Assert.True(row.TryGetPropertyValue("value", out var value));
        Assert.Equal(status == "PASS" ? actual : null, (string?)value);
        var action = Assert.Single(step["actions"]!.AsArray())!.AsObject();
        Assert.Equal("noop", (string?)action["route"]);
        Assert.Equal("PASS", (string?)action["status"]);
    }

    [Theory]
    [InlineData("automationId", "selector not found", "PASS")]
    [InlineData("text", "field missing", "BLOCKED")]
    [InlineData("automationId", "owner changed", "BLOCKED")]
    public async Task OnlyAnObservedPropertyMissProjectsNull(string property, string reason, string status)
    {
        var plan = Plan("""{"kind":"ui.noop"}""");
        plan["cases"]![0]!["transitions"]![0]!["probes"] = JsonNode.Parse($$$"""
            [{"name":"missing","kind":"ui.property","property":"{{{property}}}","phase":"before",
              "selector":{"automation_id":"Missing"}}]
            """);
        var result = await Run(plan, (command, _) => command == "Property"
            ? ("Refused", reason == "owner changed" ? null : new JsonObject { ["found"] = false }, reason, null)
            : throw new InvalidOperationException(command));
        var row = result["cases"]![0]!["transitions"]![0]!["probes"]!["before"]![0]!.AsObject();
        Assert.Equal(status, (string?)row["status"]);
        Assert.True(row.TryGetPropertyValue("value", out var value));
        Assert.Null(value);
    }

    [Theory]
    [InlineData("ui.hover")]
    [InlineData("ui.click_verified")]
    [InlineData("ui.input.ensure_target")]
    [InlineData("ui.grid.right_click_row")]
    public async Task RestrictedActionNeverOpensTheUiBinding(string kind)
    {
        var plan = Plan($$$"""{"kind":"{{{kind}}}","selector":{"automation_id":"Target","root_id":"Scope"},"input_policy":{"no_global_input":true},"require":{"focus":true},"row":{"index":0},"postcondition":{"op":"ui.get_property","property":"Name","equals":"Okay"}}""");
        var result = await Run(plan, (_, _) => throw new InvalidOperationException("Physical operation was dispatched."));
        var action = ActionOf(result);
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal("Refused", (string?)action["delivery"]);
        Assert.Equal("REQUIRES_GLOBAL_INPUT", (string?)action["input_classification"]);
    }

    [Theory]
    [InlineData("ui.click_verified", "Click", "clicked")]
    [InlineData("ui.right_click_verified", "RightClick", "right_clicked")]
    [InlineData("ui.double_click_verified", "DoubleClick", "double_clicked")]
    public async Task VerifiedClickReadsSeparateScopedPropertyAfterExactlyOneGesture(string kind, string gesture, string field)
    {
        var calls = new List<string>();
        var plan = Plan($$$"""{"kind":"{{{kind}}}","selector":{"name":"Play","root_id":"Media"},"postcondition":{"op":"ui.get_property","property_name":"Value","selector":{"automationId":"Reception","rootAutomationId":"ReceiptPanel"},"equals":"one"}}""");
        var result = await Run(plan, (command, args) =>
        {
            calls.Add(command);
            Assert.Equal(command == "Property" ? "ReceiptPanel" : "Media", (string?)args["root_id"]);
            return command switch
            {
                "Find" => Complete("""{"found":true,"isVisible":true,"isEnabled":true}"""),
                "Focus" => Complete("""{"focused":true}"""),
                "Property" => Complete("""{"value":"zero"}"""),
                _ when command == gesture => Complete($$"""{"{{field}}":true}"""),
                _ => throw new InvalidOperationException(command),
            };
        });
        Assert.Equal(new[] { "Find", "Focus", gesture, "Property" }, calls);
        Assert.Equal("FAIL", (string?)result["status"]);
        var actual = ActionOf(result)["postcondition"];
        Assert.Equal("one", (string?)actual?["expected"]);
        Assert.Equal("zero", (string?)actual?["actual"]);
        Assert.Equal(false, (bool?)actual?["verified"]);
    }

    [Fact]
    public async Task Utf16PrefixCannotAuthorizeReplacement()
    {
        var keys = new List<string>();
        var result = await Run(Plan("""{"kind":"ui.text.type_replace_selection","selector":{"automation_id":"Editor"},"text":"a+{}"}"""),
            (command, args) => command switch
            {
                "Find" => Complete("""{"found":true}"""),
                "Focus" => ("Completed", new JsonObject { ["focused"] = true }, null, new JsonArray(30, 4)),
                "Keys" => Send(args),
                "TextState" when JsonNode.DeepEquals(new JsonArray(30, 4), args["_smokeRuntimeId"]) =>
                    Complete("""{"status":"PASS","text":"A😀","selection":{"start":0,"end":2},"focus_within":true}"""),
                _ => throw new InvalidOperationException(command),
            });
        Assert.Equal(new[] { "^a" }, keys);
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal(false, (bool?)ActionOf(result)["precondition"]?["selected"]);
        return;

        (string, JsonObject?, string?, JsonNode?) Send(JsonObject args)
        {
            Assert.True(JsonNode.DeepEquals(new JsonArray(30, 4), args["recipient"]));
            keys.Add((string)args["keys"]!);
            return Complete("""{"sent":"^a"}""");
        }
    }

    [Theory]
    [InlineData(false, "PASS")]
    [InlineData(true, "BLOCKED")]
    public async Task ViewportComparisonCannotJoinAReplacementGrid(bool changedRecipient, string expected)
    {
        var plan = Plan("""{"kind":"ui.noop"}""");
        plan["cases"]![0]!["transitions"]![0]!["probes"] = JsonNode.Parse("""[{"kind":"ui.grid.viewport","name":"view","selector":{"automation_id":"Queue","root_id":"Panel"},"expect":{"viewport_moved":true,"direction":"down","selected_payload_preserved":true}}]""");
        var index = 0;
        var result = await Run(plan, (command, args) =>
        {
            Assert.Equal("Grid", command);
            Assert.Equal("Panel", (string?)args["root_id"]);
            Assert.Equal(index == 0 ? "before" : "after", (string?)args["phase"]);
            var first = ++index == 1 ? 1 : 2;
            var data = JsonNode.Parse($$$"""{"status":"PASS","snapshot":{"first_visible_index":{{{first}}},"last_visible_index":8,"row_count":30,"selected_rows":[{"identity":"Selected"}],"visible_rows":[{"identity":"Visible"}]}}""")!.AsObject();
            return ("Completed", data, null, new JsonArray(changedRecipient && index == 2 ? 99 : 17));
        });
        Assert.Equal(expected, (string?)result["status"]);
        var after = result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        if (!changedRecipient) Assert.Equal(true, (bool?)after?["comparison"]?["selected_payload_preserved"]);
        else Assert.Null(after?["comparison"]);
    }

    [Theory]
    [InlineData("actual", "PASS")]
    [InlineData("decoy", "BLOCKED")]
    public async Task OraclePackComparesTheScopedUiLeaves(string second, string expected)
    {
        var plan = Plan("""{"kind":"ui.noop"}""");
        plan["cases"]![0]!["transitions"]![0]!["probes"] = JsonNode.Parse("""
            [{"id":"pack","kind":"oracle_pack","phase":"after","schema":"netcoredbg.runtime_smoke.diagnostics.v1","status":"PASS","checks":[],
              "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768},"sources":[
                {"id":"property","probe":{"kind":"ui.property","property_name":"Name","selector":{"automationId":"One","rootAutomationId":"Scoped"}}},
                {"id":"text","probe":{"kind":"ui.text","action":"read","selector":{"automation_id":"Two","root_id":"Scoped"}}}]}]
            """);
        var result = await Run(plan, (command, args) =>
        {
            Assert.Equal("Scoped", (string?)args["root_id"]);
            return command switch
            {
                "Property" when (string?)args["property"] == "Name" && (string?)args["automation_id"] == "One" => Complete("""{"value":"actual"}"""),
                "TextRead" when (string?)args["automation_id"] == "Two" => ("Completed", new JsonObject { ["text"] = second }, null, null),
                _ => throw new InvalidOperationException(command),
            };
        });
        Assert.Equal(expected, (string?)result["status"]);
        var probe = result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"]?[0];
        Assert.Equal("actual", (string?)probe?["value"]?["sources"]?[0]?["value"]);
        Assert.Equal(second, (string?)probe?["value"]?["sources"]?[1]?["value"]);
        if (expected == "BLOCKED") Assert.Equal("DISAGREEING_SOURCES", (string?)probe?["classification"]);
    }

    [Fact]
    public async Task ScopedUiDisconnectIsAdmittedOnlyForTheOriginalOwnerDuringItsOwnDrain()
    {
        const string session = "drain-scope-session";
        const string owner = "drain-scope-owner";
        var nested = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;
        var registryType = Host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", true)!;
        var scopeType = registryType.GetNestedType("LegacyWpfScope", BindingFlags.NonPublic)!;
        var authorityType = registryType.GetNestedType("SmokeUiAuthority", BindingFlags.NonPublic)!;
        var leaseType = registryType.GetNestedType("ScopedKeyLease", BindingFlags.NonPublic)!;
        var bindingType = Host.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneSessionBinding", true)!;
        await using var registry = (IAsyncDisposable)registryType.GetConstructor(nested, [typeof(string), typeof(string), typeof(string)])!
            .Invoke([null, null, null]);
        var binding = bindingType.GetConstructor(nested, [typeof(string), typeof(string), typeof(string), typeof(bool)])!
            .Invoke([session, null, null, false]);
        Assert.NotNull(binding);
        var scope = Activator.CreateInstance(scopeType, nested, null, [session, owner], null)!;
        var bindings = (System.Collections.IDictionary)registryType.GetField("_nativeSceneBindings", nested)!.GetValue(registry)!;
        bindings[session] = binding;
        registryType.GetField("_legacySessionGeneration", nested)!.SetValue(registry, 7L);
        registryType.GetField("_legacySessionId", nested)!.SetValue(registry, session);
        registryType.GetField("_legacyHasOwner", nested)!.SetValue(registry, true);
        registryType.GetField("_legacyOwner", nested)!.SetValue(registry, owner);
        registryType.GetField("_legacyDrainingSmoke", nested)!.SetValue(registry, true);
        registryType.GetField("_legacyWpfScope", nested)!.SetValue(registry, scope);
        var disconnect = registryType.GetMethod("DisconnectLegacySmokeUiAsync", nested)!;
        var matches = registryType.GetMethod("SmokeUiSessionMatches", nested)!;
        var leaseField = registryType.GetField("_scopedKeyLease", nested)!;
        object Authority(bool withScene)
        {
            var authority = Activator.CreateInstance(authorityType, nonPublic: true)!;
            if (withScene) authorityType.GetField("Scene", nested)!.SetValue(authority, binding);
            return authority;
        }
        async Task<JsonObject?> Disconnect(long generation, string id, string who, bool v1 = false, bool withScene = true) =>
            await (Task<JsonObject?>)disconnect.Invoke(registry, [generation, id, who, Authority(withScene), v1])!;
        bool Admitted(string who, bool draining) => (bool)matches.Invoke(registry, [7L, session, who, draining])!;

        Assert.True(Admitted(owner, draining: true));
        Assert.False(Admitted(owner, draining: false));
        Assert.False(Admitted("foreign-scope-owner", draining: true));
        Assert.False(Admitted("foreign-scope-owner", draining: false));

        var foreign = await Disconnect(7L, session, "foreign-scope-owner");
        Assert.Equal("FAIL", (string?)foreign?["status"]);
        Assert.Equal("UI cleanup cannot confirm the original debug launch.", (string?)foreign?["reason"]);

        var original = await Disconnect(7L, session, owner);
        Assert.Equal("PASS", (string?)original?["status"]);
        Assert.Equal("ui backend disconnected", (string?)original?["reason"]);

        var staleGeneration = await Disconnect(6L, session, owner);
        Assert.Equal("FAIL", (string?)staleGeneration?["status"]);
        var staleSession = await Disconnect(7L, "other-session", owner);
        Assert.Equal("FAIL", (string?)staleSession?["status"]);

        leaseField.SetValue(registry, leaseType.GetConstructors(nested).Single().Invoke([scope, binding]));
        try
        {
            var leased = await Disconnect(7L, session, owner);
            Assert.Equal("FAIL", (string?)leased?["status"]);
            Assert.Equal("UI cleanup cannot release a caller's retained keyboard custody.", (string?)leased?["reason"]);
        }
        finally { leaseField.SetValue(registry, null); }

        registryType.GetField("_legacyDrainingSmoke", nested)!.SetValue(registry, false);
        Assert.True(Admitted(owner, draining: false));
        Assert.Null(await Disconnect(7L, session, owner, v1: true, withScene: false));
    }

    [Theory]
    [InlineData("not_started")]
    [InlineData("moved")]
    public void BlockedGesturePayloadLeavesTheProviderEnvelopeExactlyOnce(string pointerState)
    {
        var registry = Host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", true)!;
        var method = registry.GetMethod("SmokeControlReply", Any)!;
        var envelope = new JsonObject
        {
            ["status"] = "complete", ["elementRuntimeId"] = new JsonArray(7),
            ["data"] = new JsonObject
            {
                ["status"] = pointerState == "not_started" ? "BLOCKED" : "PASS",
                ["pointerMutationState"] = pointerState, ["reason"] = "hover deadline exceeded",
            },
        };
        var refused = method.Invoke(null, [envelope,
            (Func<bool>)(() => true),
            (Func<JsonObject, bool>)(data => (string?)data["pointerMutationState"] == "not_started"
                ? throw new InvalidOperationException("A blocked hover must not be confirmed.") : true)])!;
        var delivery = refused.GetType().GetProperty("Delivery")!.GetValue(refused)!.ToString();
        var data = (JsonObject?)refused.GetType().GetProperty("Data")!.GetValue(refused);

        Assert.Equal(pointerState == "not_started" ? "Refused" : "Completed", delivery);
        Assert.Null(envelope["data"]);
        Assert.NotNull(data);
        Assert.Equal(pointerState, (string?)data!["pointerMutationState"]);
        if (pointerState == "not_started")
            Assert.Equal("hover deadline exceeded", (string?)refused.GetType().GetProperty("Reason")!.GetValue(refused));
        var claimed = new JsonObject();
        claimed["result"] = data;
        Assert.Equal(pointerState, (string?)claimed["result"]!["pointerMutationState"]);
    }

    private static Type Resolve(string name) => Host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter." + name, true)!;
    private static JsonNode ActionOf(JsonObject result) => result["cases"]![0]!["transitions"]![0]!["actions"]![0]!;
    private static (string, JsonObject?, string?, JsonNode?) Complete(string json) => ("Completed", JsonNode.Parse(json)!.AsObject(), null, null);

    private static JsonObject Plan(string action) => JsonNode.Parse($$"""
        {"schema":"netcoredbg.runtime_smoke.v2","cases":[{"id":"ui","transitions":[{"id":"step","settle":{"idle_ms":0},"action":{{action}}}]}]}
        """)!.AsObject();

    private static Task<JsonObject> Run(JsonObject plan, Func<string, JsonObject, (string Outcome, JsonObject? Data, string? Reason, JsonNode? Recipient)> provider)
    {
        var reply = Resolve("LegacySmokeUiReply");
        var delivery = Resolve("LegacySmokeUiDelivery");
        var fromResult = typeof(Task).GetMethod(nameof(Task.FromResult))!.MakeGenericMethod(reply);
        var dispatch = Adapt(Resolve("LegacySmokeUiDispatch"), args =>
        {
            var value = provider(args[0].ToString()!, (JsonObject)args[1]);
            var result = Activator.CreateInstance(reply, [Enum.Parse(delivery, value.Outcome), value.Data, value.Reason, value.Recipient]);
            return fromResult.Invoke(null, [result])!;
        });
        var binding = Adapt(Resolve("LegacySmokeUiBinding"), args => ((Delegate)args[0]).DynamicInvoke(dispatch, args[1])!);
        var effect = Activator.CreateInstance(Resolve("LegacyRuntimeSmokeEffect"), nonPublic: true)!;
        effect.GetType().GetProperty("Ui", Any)!.SetValue(effect, binding);
        var runs = Activator.CreateInstance(Resolve("LegacyRuntimeSmokeRuns"), nonPublic: true)!;
        return (Task<JsonObject>)runs.GetType().GetMethod("RunDirectAsync", Any)!.Invoke(runs, [plan, null, null, effect, CancellationToken.None])!;
    }

    private static Delegate Adapt(Type signature, Func<object[], object> handler)
    {
        var invoke = signature.GetMethod("Invoke")!;
        var args = invoke.GetParameters().Select(parameter => Expression.Parameter(parameter.ParameterType)).ToArray();
        return Expression.Lambda(signature, Expression.Convert(Expression.Invoke(Expression.Constant(handler),
            Expression.NewArrayInit(typeof(object), args.Select(arg => Expression.Convert(arg, typeof(object))))), invoke.ReturnType), args).Compile();
    }
}
