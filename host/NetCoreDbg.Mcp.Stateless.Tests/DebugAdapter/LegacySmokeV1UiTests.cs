using System.Linq.Expressions;
using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeV1UiTests
{
    private static readonly Assembly Host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
    private static readonly Type Runner = Host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", true)!;

    [Theory]
    [InlineData("""{"op":"ui.invoke","selector":{"automation_id":"Play"}}""")]
    [InlineData("""{"name":"ui.click","args":{"selector":{"automationId":"Play"}}}""")]
    [InlineData("""{"op":"ui.list.invoke_item","selector":{"automation_id":"List"},"item":{"name":"Item"}}""")]
    [InlineData("""{"op":"ui.grid.assert_rows","selector":{"automation_id":"Grid"},"rows":[{"index":1,"contains":{"Name":"Second"}}]}""")]
    [InlineData("""{"name":"ui.text.assert","args":{"selector":{"automation_id":"Receipt"},"contains":"received"}}""")]
    [InlineData("""{"op":"ui.key_sequence","selector":{"automation_id":"Editor"},"keys":["{ENTER}"]}""")]
    public void ReleasedUiPlansAreAdmittedBeforeTryingToObtainTheOriginalWindow(string step)
    {
        var plan = new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v1",
            ["steps"] = new JsonArray(JsonNode.Parse(step)),
        };

        var validation = (JsonObject)Runner.GetMethod("Validate", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [plan])!;

        Assert.Equal("PASS", (string?)validation["status"]);
        Assert.True((bool?)validation["can_run"]);
    }

    [Theory]
    [InlineData("Completed", "received", "PASS", "PASS")]
    [InlineData("Completed", "missed", "FAIL", "FAIL")]
    [InlineData("Refused", null, "BLOCKED", "FAIL")]
    public async Task NamedAssertionReadsAndReportsTheRecipientAfterOneOpInvoke(string readDelivery, string? text, string expectedStep, string expectedPlan)
    {
        var sequence = new List<string>();
        var plan = Plan("""
            "actions":[{"op":"ui.invoke","args":{"selector":{"automation_id":"Decoy"}},"selector":{"automation_id":"Play"}}],
            "assertions":[{"name":"ui.text.assert","args":{"selector":{"automationId":"Receipt"},"equals":"received"}}]
            """);
        var result = await Run(plan, (command, args) =>
        {
            sequence.Add((string)args["automation_id"]!);
            return command switch
            {
                "Invoke" => ("Completed", new JsonObject { ["invoked"] = true, ["method"] = "InvokePattern" }, null),
                "TextRead" when text is not null => (readDelivery, new JsonObject { ["text"] = text }, null),
                "TextRead" => (readDelivery, null, "selector not found"),
                _ => throw new InvalidOperationException(command),
            };
        });
        Assert.Equal(new[] { "Play", "Receipt" }, sequence);
        Assert.Equal(expectedPlan, (string?)result["status"]);
        Assert.Equal(expectedStep, (string?)result["completed_steps"]?[1]?["status"]);
        Assert.Equal(expectedStep == "BLOCKED" ? null : expectedStep == "PASS", (bool?)result["completed_steps"]?[1]?["result"]?["matched"]);
    }

    [Fact]
    public async Task RefusedInvocationTransfersTheSingleFallbackReceiptAndContinues()
    {
        var envelope = JsonNode.Parse("""{"status":"complete","data":{"status":"PASS","sent":true}}""")!.AsObject();
        var take = Host.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeSession", true)!.GetMethod("TakeData", Any)!;
        var calls = new List<string>();
        var result = await Run(Plan("""
            "actions":[{"op":"ui.invoke","selector":{"automation_id":"Play"},"fallback_key_sequence":{"selector":{"automation_id":"Play"},"keys":["ENTER"]}},
            {"op":"ui.invoke","selector":{"automation_id":"Next"}}]
            """), (command, _) =>
        {
            calls.Add(command);
            if (calls.Count == 1) return ("Refused", null, "invoke unavailable");
            if (command == "InvokeFallback") return ("Completed", (JsonObject?)take.Invoke(null, [envelope]), null);
            return ("Completed", new JsonObject { ["invoked"] = true }, null);
        }, allowFallback: true);
        Assert.Equal(new[] { "Invoke", "InvokeFallback", "Invoke" }, calls);
        Assert.Equal("PASS", (string?)result["status"]);
        Assert.True((bool?)result["completed_steps"]?[0]?["result"]?["fallback"]?["sent"]);
        Assert.Equal("PASS", (string?)result["completed_steps"]?[1]?["status"]);
    }

    [Fact]
    public async Task UnknownInvocationDoesNotSendFallbackKeysOrRunTheNextStep()
    {
        var calls = new List<string>();
        var result = await Run(Plan("""
            "actions":[{"op":"ui.invoke","selector":{"automation_id":"Play"},"fallback_key_sequence":{"selector":{"automation_id":"Play"},"keys":["ENTER"]}},
            {"op":"ui.invoke","selector":{"automation_id":"Next"}}]
            """), (command, _) =>
        {
            calls.Add(command);
            return ("Unknown", null, "provider acknowledgement lost");
        });
        Assert.Equal("Invoke", Assert.Single(calls));
        Assert.Equal("IMPASSE", (string?)result["status"]);
        Assert.True((bool?)Assert.Single(result["completed_steps"]!.AsArray())?["result"]?["outcome_unknown"]);
    }

    [Fact]
    public async Task ReleasedKeyAliasRefusesWithoutDispatch()
    {
        var result = await Run(Plan("""
            "actions":[{"op":"ui.key_sequence","selector":{"automation_id":"Play"},"keys":["ENTER"]}]
            """), (_, _) => throw new InvalidOperationException("No registered v1 key adapter."));
        var record = Assert.Single(result["completed_steps"]!.AsArray());
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.Equal("ui_key_sequence", (string?)record?["name"]);
        Assert.Equal("ui backend unsupported", (string?)record?["result"]?["reason"]);
    }

    [Theory]
    [InlineData("""{"op":"ui.text.set_text","args":{"selector":{"name":"Editor"},"text":"","replacement_mode":"provider_value"},"replacement_mode":"keys"}""")]
    [InlineData("""{"name":"ui.text.set_text","args":{"selector":{"name":"Editor"},"text":"","replacement_mode":false}}""")]
    public void InvalidReplacementModeRejectsThePlan(string step)
    {
        var plan = Plan("\"steps\":[" + step + "]");
        var validation = (JsonObject)Runner.GetMethod("Validate", Any)!.Invoke(null, [plan])!;
        Assert.Equal("INVALID_SETUP", (string?)validation["status"]);
        Assert.False((bool?)validation["can_run"]);
        Assert.Equal("steps[0].replacement_mode must be \"provider_value\" for op ui.text.set_text",
            (string?)Assert.Single(validation["validation_errors"]!.AsArray()));
    }

    [Theory]
    [InlineData("""{"op":"ui.text.set_text","selector":{"name":"Editor"},"text":"new"}""")]
    [InlineData("""{"op":"ui.text.set_text","args":{"selector":{"name":"Editor"},"text":"new","replacement_mode":"provider_value"},"replacement_mode":null}""")]
    public async Task PublicReplacementRequiresModeBeforeLaunching(string step)
    {
        var plan = Plan("\"launch\":{\"program\":\"Smoke.dll\"},\"steps\":[" + step + "]");
        var validation = (JsonObject)Runner.GetMethod("Validate", Any)!.Invoke(null, [plan])!;
        Assert.Equal("INVALID_SETUP", (string?)validation["status"]);
        Assert.False((bool?)validation["can_run"]);
        Assert.Equal("steps[0].replacement_mode is required for op ui.text.set_text",
            (string?)Assert.Single(validation["validation_errors"]!.AsArray()));
        var result = await Run(plan, (_, _) => throw new InvalidOperationException("Unexpected UI dispatch"));
        Assert.Equal("INVALID_SETUP", (string?)result["status"]);
        Assert.Empty(result["completed_steps"]!.AsArray());
    }

    [Theory]
    [InlineData("""{"name":"ui.text.set_text","args":{"selector":{"automation_id":"Editor"},"text":"new"}}""", "replacement_mode_required")]
    [InlineData("""{"name":"ui.text.set_text","args":{"selector":{"automationId":"Editor"},"text":"new","replacement_mode":null}}""", "replacement_mode_required")]
    [InlineData("""{"op":"ui.text.set_text","selector":{"automationId":"A","automation_id":"B"},"text":"new","replacement_mode":"provider_value"}""", "invalid_selector")]
    [InlineData("""{"op":"ui.text.set_text","selector":{"controlType":"Edit","control_type":"Button"},"text":"new","replacement_mode":"provider_value"}""", "invalid_selector")]
    [InlineData("""{"op":"ui.text.set_text","selector":{"name":"Editor","root_id":null},"text":"new","replacement_mode":"provider_value"}""", "invalid_selector")]
    [InlineData("""{"op":"ui.text.set_text","selector":{"automationId":"A","rootAutomationId":"Root"},"text":"new","replacement_mode":"provider_value"}""", "invalid_selector")]
    [InlineData("""{"op":"ui.text.set_text","selector":{"automationId":"A","xpath":""},"text":"new","replacement_mode":"provider_value"}""", "invalid_selector")]
    [InlineData("""{"op":"ui.text.set_text","selector":{"name":"Editor"},"text":"\u0000","replacement_mode":"provider_value"}""", "invalid_text")]
    public async Task RefusedReplacementNeverDispatches(string step, string reason)
    {
        var result = await Run(Plan("\"actions\":[" + step + "]"),
            (_, _) => throw new InvalidOperationException("Unexpected UI dispatch"),
            replace: (_, _, _) => throw new InvalidOperationException("Unexpected provider dispatch"));
        var record = Assert.Single(result["completed_steps"]!.AsArray());
        Assert.Equal("BLOCKED", (string?)result["status"]);
        Assert.True(JsonNode.DeepEquals(record?["result"], new JsonObject
        {
            ["status"] = "BLOCKED", ["reason"] = reason, ["effect_state"] = "not_started", ["verified"] = false,
        }), result.ToJsonString());
    }

    [Fact]
    public async Task ProviderReplacementPreservesLiteralValuesAndStopsAfterAnUnknownOutcome()
    {
        var plan = Plan("""
            "actions":[
              {"op":"ui.text.set_text","selector":{"automationId":"Editor","name":"Body","controlType":"TextBox"},"text":"β+{ENTER}𐐷","replacement_mode":"provider_value"},
              {"name":"ui.text.set_text","args":{"selector":{"automation_id":"Editor","automationId":"Editor","name":"Body","control_type":"TextBox"},"text":"","replacement_mode":"provider_value"}},
              {"op":"ui.text.set_text","selector":{"name":"Body"},"text":"unexpected","replacement_mode":"provider_value"}]
            """);
        var values = new List<string>();
        var result = await Run(plan, (_, _) => throw new InvalidOperationException("Unexpected UI dispatch"), replace: (selector, text, token) =>
        {
            token.ThrowIfCancellationRequested();
            Assert.True(JsonNode.DeepEquals(selector, JsonNode.Parse("""{"automation_id":"Editor","name":"Body","control_type":"TextBox"}""")));
            values.Add(text);
            return Task.FromResult(text.Length != 0
                ? new JsonObject { ["status"] = "PASS", ["effect_state"] = "completed", ["verified"] = true }
                : new JsonObject { ["status"] = "FAIL", ["effect_state"] = "unknown", ["verified"] = false, ["reason"] = "provider_outcome_unknown" });
        });
        Assert.Equal(new[] { "β+{ENTER}𐐷", "" }, values);
        Assert.Equal("IMPASSE", (string?)result["status"]);
        Assert.Equal("provider_outcome_unknown", (string?)result["reason"]);
        var steps = result["completed_steps"]!.AsArray();
        Assert.Equal(2, steps.Count);
        Assert.True(JsonNode.DeepEquals(steps[0]?["result"], JsonNode.Parse("""{"status":"PASS","effect_state":"completed","verified":true}""")));
        Assert.True(JsonNode.DeepEquals(steps[1]?["result"], JsonNode.Parse("""
            {"status":"FAIL","effect_state":"unknown","verified":false,"reason":"provider_outcome_unknown","outcome_unknown":true}
            """)), result.ToJsonString());
    }

    [Theory]
    [InlineData("unknown", "readback_unavailable", "IMPASSE")]
    [InlineData("completed", "readback_mismatch", "FAIL")]
    public async Task ProviderReplacementAssertionContinuesToEvidenceOnlyForKnownFailures(string state, string reason, string expectedStatus)
    {
        var plan = Plan("""
            "stop_on_first_failed_assertion":false,
            "assertions":[{"op":"ui.text.set_text","selector":{"name":"Editor"},"text":"assertion","replacement_mode":"provider_value"}],
            "evidence":[{"op":"ui.text.set_text","selector":{"name":"Editor"},"text":"evidence","replacement_mode":"provider_value"}]
            """);
        var values = new List<string>();
        var result = await Run(plan, (_, _) => throw new InvalidOperationException("Unexpected UI dispatch"), replace: (_, text, _) =>
        {
            values.Add(text);
            return Task.FromResult(text == "assertion"
                ? new JsonObject { ["status"] = "FAIL", ["effect_state"] = state, ["verified"] = false, ["reason"] = reason }
                : new JsonObject { ["status"] = "PASS", ["effect_state"] = "completed", ["verified"] = true });
        });
        Assert.Equal(state == "unknown" ? new[] { "assertion" } : new[] { "assertion", "evidence" }, values);
        Assert.Equal(expectedStatus, (string?)result["status"]);
        var receipt = Assert.Single(result["failed_assertions"]!.AsArray())!["result"]!;
        Assert.Equal("FAIL", (string?)receipt["status"]);
        Assert.Equal(state, (string?)receipt["effect_state"]);
        Assert.Equal(reason, (string?)receipt["reason"]);
        Assert.False((bool?)receipt["verified"]);
        Assert.Equal(state == "unknown" ? true : (bool?)null, (bool?)receipt["outcome_unknown"]);
    }

    private static JsonObject Plan(string body) => JsonNode.Parse("{\"schema\":\"netcoredbg.runtime_smoke.v1\"," + body + "}")!.AsObject();

    private const BindingFlags Any = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance;
    private static Type Resolve(string name) => Host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter." + name, true)!;

    private static Task<JsonObject> Run(JsonObject plan, Func<string, JsonObject, (string Delivery, JsonObject? Data, string? Reason)> observe,
        bool allowFallback = false, Func<JsonObject, string, CancellationToken, Task<JsonObject>>? replace = null)
    {
        var response = Resolve("LegacySmokeUiReply");
        var delivery = Resolve("LegacySmokeUiDelivery");
        var fromResponse = typeof(Task).GetMethod(nameof(Task.FromResult))!.MakeGenericMethod(response);
        var dispatch = Adapt(Resolve("LegacySmokeUiDispatch"), args =>
        {
            var (outcome, data, reason) = observe(args[0].ToString()!, (JsonObject)args[1]);
            var observed = Activator.CreateInstance(response, [Enum.Parse(delivery, outcome), data, reason, null])!;
            if (allowFallback && outcome == "Refused") response.GetProperty("CanFallback", Any)!.SetValue(observed, true);
            return fromResponse.Invoke(null, [observed])!;
        });
        var effect = Activator.CreateInstance(Resolve("LegacyRuntimeSmokeEffect"), nonPublic: true)!;
        effect.GetType().GetProperty("V1ProviderText", Any)!.SetValue(effect, replace);
        effect.GetType().GetProperty("Ui", Any)!.SetValue(effect,
            Adapt(Resolve("LegacySmokeUiBinding"), args => ((Delegate)args[0]).DynamicInvoke(dispatch, args[1])!));
        var scope = Resolve("LegacySmokeV1Scope").GetConstructors(Any).Single(ctor => ctor.GetParameters().Length == 3);
        var cleanupDelegate = scope.GetParameters()[2].ParameterType;
        var observationType = Resolve("LegacySmokeV1CleanupObservation");
        var clean = Activator.CreateInstance(observationType, [null, null, null, Array.Empty<string>(), Array.Empty<string>(), Array.Empty<string>()])!;
        var done = typeof(Task).GetMethod(nameof(Task.FromResult))!.MakeGenericMethod(observationType).Invoke(null, [clean])!;
        effect.GetType().GetProperty("V1", Any)!.SetValue(effect, scope.Invoke([null, null, Adapt(cleanupDelegate, _ => done)]));
        return (Task<JsonObject>)Resolve("LegacyRuntimeSmokeV1").GetMethod("RunAsync", Any)!.Invoke(null, [plan, effect, CancellationToken.None])!;
    }

    private static Delegate Adapt(Type signature, Func<object[], object> handler)
    {
        var invoke = signature.GetMethod("Invoke")!;
        var args = invoke.GetParameters().Select(parameter => Expression.Parameter(parameter.ParameterType)).ToArray();
        return Expression.Lambda(signature, Expression.Convert(Expression.Invoke(Expression.Constant(handler),
            Expression.NewArrayInit(typeof(object), args.Select(arg => Expression.Convert(arg, typeof(object))))), invoke.ReturnType), args).Compile();
    }
}
