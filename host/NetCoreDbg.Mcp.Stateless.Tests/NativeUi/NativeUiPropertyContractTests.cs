using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// The two read-only provider tools as the installed release publishes them:
/// <c>ui_property</c> and <c>ui_read_text</c>. These checks are data only — they exercise
/// the shared contract that both routes compile, not a window, a provider or a process —
/// and they pin what a client sees: the published schema and admission surface, the
/// released payload and refusal shapes, and the per-profile text order.
///
/// The contract lives in the bridge assembly (the host links the same file), so it is
/// loaded by path the way the other cross-assembly contract tests do. Members are
/// resolved by exact signature because the contract intentionally overloads
/// <c>Selector</c> and <c>PropertyInputPayload</c> per request kind.
/// </summary>
public sealed class NativeUiPropertyContractTests
{
    private const BindingFlags Flags = BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static;

    private static Type Contract
    {
        get
        {
            var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
            var bridge = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
                Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows", "win-x64",
                    "FlaUIBridge.dll");
            return Assembly.LoadFrom(bridge)
                .GetType("FlaUIBridge.Commands.NativeUiPropertyContract", throwOnError: true)!;
        }
    }

    private static Assembly Bridge => Contract.Assembly;

    private static string Constant(string name) =>
        (string)Contract.GetField(name, Flags)!.GetRawConstantValue()!;

    private static object StaticField(string name) => Contract.GetField(name, Flags)!.GetValue(null)!;

    /// <summary>Resolves one overload by name and exact parameter types.</summary>
    private static MethodInfo Method(string name, params Type[] parameters) =>
        Contract.GetMethod(name, Flags, null, parameters, null) ??
        throw new InvalidOperationException(
            $"NativeUiPropertyContract.{name}({string.Join(", ", parameters.Select(type => type.Name))}) is missing.");

    private static object? Invoke(MethodInfo method, params object?[] arguments) =>
        method.Invoke(null, arguments);

    /// <summary>
    /// Runs a method that declares <paramref name="outCount"/> trailing <c>out</c>
    /// parameters and returns its own result together with the values the runtime wrote
    /// into those slots.
    /// </summary>
    private static (bool Result, object?[] Out) CallOut(MethodInfo method, int outCount, params object?[] arguments)
    {
        var slots = new object?[arguments.Length + outCount];
        arguments.CopyTo(slots, 0);
        var result = (bool)method.Invoke(null, slots)!;
        return (result, slots[arguments.Length..]);
    }

    private static readonly Type PropertyRequestType = Contract.Assembly.GetType(
        "FlaUIBridge.Commands.PropertyRequest", throwOnError: true)!;

    private static readonly Type TextRequestType = Contract.Assembly.GetType(
        "FlaUIBridge.Commands.TextRequest", throwOnError: true)!;

    private static readonly Type TextStrategyType = Contract.Assembly.GetType(
        "FlaUIBridge.Commands.TextStrategy", throwOnError: true)!;

    private static object ParseProperty(JsonObject arguments)
    {
        var (accepted, values) = CallOut(
            Method("TryReadPropertyArguments", typeof(JsonObject), PropertyRequestType.MakeByRefType()), 1, arguments);
        Assert.True(accepted, "the released ui_property arguments were refused");
        return values[0]!;
    }

    private static string? Read(object request, string property) =>
        (string?)request.GetType().GetProperty(property)!.GetValue(request);

    private static JsonObject Arguments(params (string Key, JsonNode? Value)[] pairs)
    {
        var arguments = new JsonObject();
        foreach (var (key, value) in pairs)
            arguments[key] = value?.DeepClone();
        return arguments;
    }

    private static string[] Strings(JsonNode? array) =>
        array is JsonArray items ? items.Select(item => item!.GetValue<string>()).ToArray() : [];

    [Fact]
    public void TheLegacyCatalogRegistersBothToolsAsTheFrozenReleaseDoes()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var catalog = host.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!
            .GetNestedType("ToolCatalog", BindingFlags.NonPublic | BindingFlags.Public)!;
        var list = catalog.GetMethod("LegacyList", BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)!
            .Invoke(null, null)!;
        var tools = (System.Collections.IEnumerable)list.GetType().GetProperty("Tools")!.GetValue(list)!;
        var byName = tools.Cast<object>().ToDictionary(
            tool => (string)tool.GetType().GetProperty("Name")!.GetValue(tool)!,
            tool => tool);

        var released = JsonNode.Parse(File.ReadAllText(Path.Combine(RepositoryLayout.Root, "tests", "fixtures",
            "installed_python_0.23.17", "catalog.json")))!["catalog"]!["tools"]!;
        foreach (var name in new[] { "ui_property", "ui_read_text" })
        {
            Assert.True(byName.ContainsKey(name), $"{name} is not registered in the legacy catalog");

            var schema = byName[name].GetType().GetProperty("InputSchema")!.GetValue(byName[name])!;
            var raw = schema is System.Text.Json.JsonElement element ? element.GetRawText() : schema.ToString();
            Assert.True(JsonNode.DeepEquals(JsonNode.Parse(raw!), released[name]!["inputSchema"]),
                $"{name} registered schema");

            var description = (string)byName[name].GetType().GetProperty("Description")!
                .GetValue(byName[name])!;
            Assert.Equal(released[name]!["description"]!.GetValue<string>(), description);

            var annotations = byName[name].GetType().GetProperty("Annotations")!.GetValue(byName[name])!;
            var readOnly = (bool?)annotations.GetType().GetProperty("ReadOnlyHint")!.GetValue(annotations);
            var openWorld = (bool?)annotations.GetType().GetProperty("OpenWorldHint")!.GetValue(annotations);
            Assert.True(readOnly, $"{name} must be read only");
            Assert.False(openWorld, $"{name} must not be open world");
        }
    }

    [Fact]
    public void PublishedSchemasAndDescriptionsMatchTheFrozenRelease()
    {
        var released = JsonNode.Parse(File.ReadAllText(Path.Combine(RepositoryLayout.Root, "tests", "fixtures",
            "installed_python_0.23.17", "catalog.json")))!["catalog"]!["tools"]!;
        Assert.True(JsonNode.DeepEquals(released["ui_property"]!["inputSchema"],
            JsonNode.Parse(Constant("SchemaProperty"))), "ui_property schema");
        Assert.True(JsonNode.DeepEquals(released["ui_read_text"]!["inputSchema"],
            JsonNode.Parse(Constant("SchemaText"))), "ui_read_text schema");
        Assert.Equal(released["ui_property"]!["description"]!.GetValue<string>(), Constant("DescriptionProperty"));
        Assert.Equal(released["ui_read_text"]!["description"]!.GetValue<string>(), Constant("DescriptionText"));
        Assert.Equal("ui_property", Constant("ToolProperty"));
        Assert.Equal("ui_read_text", Constant("ToolText"));
        Assert.Equal("read", Constant("ReadAction"));
    }

    [Fact]
    public void TextReadPublishesNoControlTypeAndPropertyReadPublishesTheReadAction()
    {
        var publishes = Method("Publishes", typeof(string), typeof(string));
        Assert.True((bool)Invoke(publishes, "ui_property", "action")!);
        Assert.True((bool)Invoke(publishes, "ui_property", "property_name")!);
        Assert.True((bool)Invoke(publishes, "ui_property", "control_type")!);
        Assert.False((bool)Invoke(publishes, "ui_read_text", "control_type")!);
        Assert.False((bool)Invoke(publishes, "ui_read_text", "action")!);
        Assert.True((bool)Invoke(publishes, "ui_read_text", "root_id")!);
    }

    [Fact]
    public void UnknownActionIsTheReleasedFailPayload()
    {
        var payload = (JsonObject)Invoke(Method("PropertyInputPayload", typeof(JsonObject)), Arguments(
            ("action", "write"), ("property", "Name"), ("automation_id", "Cue")))!;
        Assert.Equal("FAIL", payload["status"]!.GetValue<string>());
        Assert.Equal("unknown property action", payload["reason"]!.GetValue<string>());
        Assert.Equal("write", payload["action"]!.GetValue<string>());
        Assert.Equal(["read"], Strings(payload["accepted_actions"]));
        Assert.Equal("Use ui_property(action=\"read\") for read-only property evidence.",
            payload["next_step"]!.GetValue<string>());
        Assert.Null(payload["selector"]);
    }

    [Fact]
    public void MissingPropertyIsTheReleasedFailPayloadWithTheAcceptedNames()
    {
        var payload = (JsonObject)Invoke(Method("PropertyInputPayload", typeof(JsonObject)), Arguments(
            ("action", "read"), ("automation_id", "Cue")))!;
        Assert.Equal("FAIL", payload["status"]!.GetValue<string>());
        Assert.Equal("invalid property", payload["reason"]!.GetValue<string>());
        Assert.Equal(["AutomationId", "Name", "ControlType", "ClassName", "Text", "Value", "ValueText"],
            Strings(payload["accepted_properties"]));
        Assert.Equal("Provide property or property_name to read.", payload["next_step"]!.GetValue<string>());
    }

    [Fact]
    public void EmptySelectorIsTheReleasedFailPayload()
    {
        var payload = (JsonObject)Invoke(Method("PropertyInputPayload", typeof(JsonObject)), Arguments(
            ("action", "read"), ("property", "Name")))!;
        Assert.Equal("""{"status":"FAIL","reason":"invalid selector"}""", payload.ToJsonString());
    }

    [Fact]
    public void PropertyNameWinsOverPropertyAndNullBehavesAsAbsent()
    {
        var named = ParseProperty(Arguments(
            ("action", "read"), ("property", "Name"), ("property_name", "Text"), ("automation_id", "Cue")));
        Assert.Equal("Text", Read(named, "Property"));
        Assert.Null(Invoke(Method("PropertyInputPayload", PropertyRequestType), named));

        var empty = ParseProperty(Arguments(
            ("action", "read"), ("property", null), ("property_name", null), ("automation_id", "Cue")));
        Assert.Null(Read(empty, "Property"));
        var emptyPayload = (JsonObject)Invoke(Method("PropertyInputPayload", PropertyRequestType), empty)!;
        Assert.Equal("invalid property", emptyPayload["reason"]!.GetValue<string>());
    }

    [Fact]
    public void UnpublishedAndMistypedArgumentsAreRefusedInsteadOfIgnored()
    {
        var readText = Method("TryReadTextArguments", typeof(JsonObject), TextRequestType.MakeByRefType());
        var readProperty = Method("TryReadPropertyArguments", typeof(JsonObject),
            PropertyRequestType.MakeByRefType());

        Assert.False(CallOut(readText, 1,
            Arguments(("automation_id", "Cue"), ("control_type", "Text"))).Result);
        Assert.False(CallOut(readProperty, 1,
            Arguments(("action", "read"), ("property", "Name"), ("automation_id", "Cue"), ("evidence", true))).Result);
        Assert.False(CallOut(readProperty, 1,
            Arguments(("property", "Name"), ("automation_id", "Cue"))).Result);
        Assert.False(CallOut(readText, 1, Arguments(("automation_id", 7))).Result);
    }

    [Fact]
    public void SelectorCarriesOnlyTheSuppliedCriteria()
    {
        var selector = Method("Selector", typeof(string), typeof(string), typeof(string), typeof(string),
            typeof(string));
        Assert.Equal("""{"automation_id":"Cue","control_type":"Text"}""",
            ((JsonObject)Invoke(selector, "Cue", null, "Text", null, null)!).ToJsonString());
        Assert.Equal("{}", ((JsonObject)Invoke(selector, null, null, null, null, null)!).ToJsonString());
    }

    [Fact]
    public void PropertyValueComesFromThePublishedRowAndAMissingKeyHasNoValue()
    {
        var published = Method("PublishedValue", typeof(JsonObject), typeof(string));
        var row = new JsonObject
        {
            ["found"] = true,
            ["automationId"] = "Cue",
            ["name"] = "Cue text",
            ["controlType"] = "Text",
        };
        Assert.Equal("Cue text", ((JsonNode)Invoke(published, row, "Name")!).GetValue<string>());
        Assert.Equal("Cue text", ((JsonNode)Invoke(published, row, "name")!).GetValue<string>());
        Assert.Equal("Cue", ((JsonNode)Invoke(published, row, "AutomationId")!).GetValue<string>());
        Assert.Equal("Cue", ((JsonNode)Invoke(published, row, "automation_id")!).GetValue<string>());
        Assert.Equal("Text", ((JsonNode)Invoke(published, row, "ControlType")!).GetValue<string>());
        // A row without className has no value for it, and nothing is invented.
        Assert.Null(Invoke(published, row, "ClassName"));
        // A row key outside the named map is unreachable even when the row carries it.
        Assert.Null(Invoke(published, new JsonObject { ["left"] = 3 }, "left"));
        Assert.Null(Invoke(published, new JsonObject { ["unbounded"] = "secret" }, "unbounded"));
    }

    [Fact]
    public void PropertyPayloadIsBoundedAndReportsTheRequestedName()
    {
        var selector = (JsonObject)Invoke(
            Method("Selector", typeof(string), typeof(string), typeof(string), typeof(string), typeof(string)),
            "Cue", null, null, null, null)!;
        var result = Method("PropertyResult", typeof(JsonObject), typeof(string), typeof(JsonNode), typeof(string),
            typeof(JsonObject));
        var row = new JsonObject
        {
            ["found"] = true,
            ["name"] = "Cue text",
            ["full_tree"] = new JsonArray(1, 2, 3),
            ["raw_tree"] = new JsonArray(),
        };
        var payload = (JsonObject)Invoke(result, selector, "Name",
            Invoke(Method("PublishedValue", typeof(JsonObject), typeof(string)), row, "Name"), null, row)!;
        Assert.Equal("PASS", payload["status"]!.GetValue<string>());
        Assert.Equal("Name", payload["property"]!.GetValue<string>());
        Assert.Equal("Cue text", payload["value"]!.GetValue<string>());
        Assert.False(payload.ContainsKey("full_tree"));
        Assert.False(payload.ContainsKey("raw_tree"));
        Assert.Null(payload["source"]);
        Assert.Equal("""{"automation_id":"Cue"}""", payload["selector"]!.ToJsonString());

        var missing = (JsonObject)Invoke(result, selector, "ClassName", null, null,
            new JsonObject { ["found"] = false, ["reason"] = "absent" })!;
        Assert.Equal("PASS", missing["status"]!.GetValue<string>());
        Assert.True(missing.ContainsKey("value"));
        Assert.Null(missing["value"]);
    }

    [Fact]
    public void TextPayloadIsTheReleasedTextAndSource()
    {
        Assert.Equal("""{"text":"Cue text","source":"TextPattern"}""",
            ((JsonObject)Invoke(Method("ReadTextPayload", typeof(string), typeof(string)), "Cue text",
                "TextPattern")!).ToJsonString());
    }

    [Fact]
    public void SelectorBlockedCarriesTheBoundedBackendRow()
    {
        var selector = (JsonObject)Invoke(
            Method("Selector", typeof(string), typeof(string), typeof(string), typeof(string), typeof(string)),
            "Cue", null, null, null, null)!;
        var payload = (JsonObject)Invoke(Method("SelectorBlocked", typeof(JsonObject), typeof(JsonObject)), selector,
            new JsonObject
            {
                ["status"] = "BLOCKED",
                ["reason"] = "Element not found",
                ["full_tree"] = new JsonArray(),
            })!;
        Assert.Equal("BLOCKED", payload["status"]!.GetValue<string>());
        Assert.Equal("selector not found", payload["reason"]!.GetValue<string>());
        Assert.Equal("""{"automation_id":"Cue"}""", payload["requested"]!["selector"]!.ToJsonString());
        Assert.Equal(["automation_id", "name", "control_type", "root_id", "xpath"],
            Strings(payload["accepted"]!["selector_keys"]));
        Assert.Equal("Inspect the fixture UI tree and update the selector.", payload["next_step"]!.GetValue<string>());
        Assert.Equal("BLOCKED", payload["result"]!["status"]!.GetValue<string>());
        Assert.False(payload["result"]!.AsObject().ContainsKey("full_tree"));
    }

    [Fact]
    public void TextPropertyNamesAreRecognisedCaseInsensitively()
    {
        var isText = Method("IsTextProperty", typeof(string));
        foreach (var name in new[] { "text", "Value", "valueText", "TEXT" })
            Assert.True((bool)Invoke(isText, name)!, name);
        foreach (var name in new[] { "Name", "AutomationId", "ClassName", "texts" })
            Assert.False((bool)Invoke(isText, name)!, name);
    }

    [Fact]
    public void BridgeProfileTriesTextPatternBeforeTheNameAndKeepsTheClrFallback()
    {
        var strategies = ((Array)StaticField("BridgeStrategies")).Cast<object>().ToArray();
        Assert.Equal(
            ["ValuePattern", "TextPattern", "Name", "LegacyIAccessible.Name", "LegacyIAccessible.Value",
                "TextDescendants"],
            strategies.Select(Source));
        Assert.Equal(["Name"], strategies.Where(SubstitutesDescendants).Select(Source));
    }

    [Fact]
    public void FallbackProfileKeepsItsOwnOrderAndNeverTriesTextPattern()
    {
        var strategies = ((Array)StaticField("FallbackStrategies")).Cast<object>().ToArray();
        Assert.Equal(["ValuePattern", "Name", "LegacyIAccessible.Name", "LegacyIAccessible.Value", "TextDescendants"],
            strategies.Select(Source));
        Assert.DoesNotContain("TextPattern", strategies.Select(Source));
        Assert.All(strategies, strategy => Assert.False(SubstitutesDescendants(strategy)));
        Assert.Equal("WindowText", Constant("FallbackWindowTextUnavailable"));
    }

    private static string Source(object strategy) =>
        (string)strategy.GetType().GetProperty("Source")!.GetValue(strategy)!;

    private static bool SubstitutesDescendants(object strategy) =>
        (bool)strategy.GetType().GetProperty("SubstitutesDescendantsForClrName")!.GetValue(strategy)!;

    private static (string Text, string Source) ReadFirstText(
        Func<string, string?> read, Func<string?> descendants, string order = "BridgeStrategies")
    {
        var method = Method("ReadFirstText", typeof(IReadOnlyList<>).MakeGenericType(TextStrategyType),
            typeof(Func<string, string?>), typeof(Func<string?>));
        return ((string, string))Invoke(method, StaticField(order), read, descendants)!;
    }

    [Fact]
    public void TheFirstStrategyWithTextWinsAndLaterOnesAreNotConsulted()
    {
        var read = ReadFirstText(StrategyAnswer, () => "descendant text");
        // ValuePattern answers nothing, TextPattern answers, so Name is never asked.
        Assert.Equal("TextPattern text", read.Text);
        Assert.Equal("TextPattern", read.Source);
    }

    [Fact]
    public void WhitespaceIsTextForTheReleaseBecauseAnEmptyStringIsTheOnlySkip()
    {
        var read = ReadFirstText(source => source == "ValuePattern" ? "  " : "later", () => null);
        Assert.Equal("  ", read.Text);
        Assert.Equal("ValuePattern", read.Source);
    }

    [Theory]
    [InlineData("BridgeStrategies")]
    [InlineData("FallbackStrategies")]
    public void AnEmptyValueDoesNotTurnAnUnreadableProviderIntoASuccess(string order)
    {
        Assert.Equal(("", "None"), ReadFirstText(_ => null, () => string.Empty, order));
        var failure = Assert.Throws<TargetInvocationException>(() =>
            ReadFirstText(_ => null, () => throw new InvalidOperationException("Unreadable descendants"), order));
        Assert.IsType<InvalidOperationException>(failure.InnerException);
    }

    private sealed record TextNode(string? Text, TextNode[] Children, bool Excluded = false);

    [Fact]
    public void DescendantTextFollowsProviderOrderAndKeepsExcludedBranchesOut()
    {
        var root = new TextNode(null,
            [new("First", [new("Inner", [])]), new("Excluded", [new("Outside", [])], Excluded: true), new("Second", [])]);
        var method = Contract.GetMethod("ReadDescendantText", Flags)!.MakeGenericMethod(typeof(TextNode));
        var text = (string)Invoke(method, root,
            (Func<TextNode, TextNode[]>)(node => node.Children), (Predicate<TextNode>)(node => !node.Excluded),
            (Func<TextNode, string?>)(node => node.Text))!;

        Assert.Equal(("First Inner Second", "TextDescendants"), ReadFirstText(_ => null, () => text));
    }

    private static string? StrategyAnswer(string source) => source == "TextPattern" ? "TextPattern text" : null;

    private static string? ClrName(string source) => source == "Name" ? "MyApp.Views.CuePanel" : null;

    [Fact]
    public void AClrTypeNameIsReplacedByTheVisibleDescendantText()
    {
        var replaced = ReadFirstText(ClrName, () => "Cue text");
        Assert.Equal("Cue text", replaced.Text);
        Assert.Equal("TextDescendants", replaced.Source);

        // With no descendant text the name is kept exactly as read.
        var kept = ReadFirstText(ClrName, () => string.Empty);
        Assert.Equal("MyApp.Views.CuePanel", kept.Text);
        Assert.Equal("Name", kept.Source);

        var likely = Method("IsLikelyClrTypeName", typeof(string));
        Assert.True((bool)Invoke(likely, "Namespace.Class")!);
        Assert.False((bool)Invoke(likely, "Cue text")!);
        Assert.False((bool)Invoke(likely, "Namespace.Class With Space")!);
        Assert.False((bool)Invoke(likely, "lower.Case")!);
        Assert.False((bool)Invoke(likely, "Plain")!);
    }

    [Fact]
    public void TextIsBoundedByCharactersAndControlCharactersAreRefused()
    {
        var fits = Method("FitsText", typeof(string));
        Assert.True((bool)Invoke(fits, new string('a', 256))!);
        Assert.False((bool)Invoke(fits, new string('a', 257))!);
        // 128 surrogate pairs are 128 characters, not 256 UTF-16 units.
        Assert.True((bool)Invoke(fits, string.Concat(Enumerable.Repeat("\U0001F600", 128)))!);
        Assert.False((bool)Invoke(fits, "Cue\ttext")!);
        Assert.False(CallOut(Method("TryReadTextArguments", typeof(JsonObject), TextRequestType.MakeByRefType()), 1,
            Arguments(("name", "Cue\n"))).Result);
    }

    [Fact]
    public void ABridgeRaiseCarriesBothTheClientAndTheBridgePrefix()
    {
        // The released client wraps a bridge-reported failure as
        // "FlaUI bridge error: {message}", and the bridge itself answers a throwing
        // command as "-32603 Internal error: {message}". A read that finds nothing is
        // such a raise, so its text keeps both prefixes — the observed primary miss
        // lacked the inner one.
        var bridge = Bridge.GetType("FlaUIBridge.Commands.NativeUiLegacyDiscoveryCommand", throwOnError: true)!;
        Assert.Equal("FlaUI bridge error: Internal error: ",
            (string)bridge.GetField("BridgeFailurePrefix", Flags)!.GetRawConstantValue()!);

        var raised = bridge.GetMethod("Raised", Flags, null, [typeof(string)], null)!;
        var outcome = raised.Invoke(null, ["Element not found. Search: automationId='x'"])!;
        var error = (string)outcome.GetType().GetProperty("Error")!.GetValue(outcome)!;
        Assert.Equal(
            "FlaUI bridge error: Internal error: Element not found. Search: automationId='x'",
            error);
    }

    [Fact]
    public void TheEmptyCriteriaRefusalNamesTheFourBridgeCriteria()
    {
        // A property read given only root_id reaches the released find_element refusal,
        // not the text reader's wording: the bridge names what it accepts.
        var bridge = Bridge.GetType("FlaUIBridge.Commands.NativeUiLegacyDiscoveryCommand", throwOnError: true)!;
        Assert.Equal(
            "At least one search criterion required: automationId, name, controlType, or xpath",
            (string)bridge.GetField("EmptyCriteriaText", Flags)!.GetRawConstantValue()!);
    }
}
