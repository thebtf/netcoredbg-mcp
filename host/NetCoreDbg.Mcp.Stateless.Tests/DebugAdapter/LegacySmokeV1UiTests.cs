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

    private static JsonObject Plan(string body) => JsonNode.Parse("{\"schema\":\"netcoredbg.runtime_smoke.v1\"," + body + "}")!.AsObject();

    private const BindingFlags Any = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance;
    private static Type Resolve(string name) => Host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter." + name, true)!;

    private static Task<JsonObject> Run(JsonObject plan, Func<string, JsonObject, (string Delivery, JsonObject? Data, string? Reason)> observe, bool allowFallback = false)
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
