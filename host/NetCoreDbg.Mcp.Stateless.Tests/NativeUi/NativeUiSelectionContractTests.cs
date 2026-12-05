using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// <c>ui_select_items</c> and <c>ui_get_selected_item</c> as the installed release publishes
/// them. These checks are data only: the frozen schema and docstring, the argument surface,
/// the released payload rows and the refusals. No window, provider or process is touched.
/// </summary>
public sealed class NativeUiSelectionContractTests
{
    private const BindingFlags Flags = BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static;

    private static Assembly Bridge => NativeUiActionContractTests.Bridge;

    private static Type SelectionContract =>
        Bridge.GetType("FlaUIBridge.Commands.NativeUiSelectionContract", throwOnError: true)!;

    private static Type ActionContract => Bridge.GetType("FlaUIBridge.Commands.NativeUiActionContract",
        throwOnError: true)!;

    private static string Constant(Type type, string name) =>
        (string)type.GetField(name, Flags)!.GetRawConstantValue()!;

    private static MethodInfo Method(Type type, string name, params Type[] parameters) =>
        type.GetMethod(name, Flags, null, parameters, null) ??
        throw new InvalidOperationException($"{type.Name}.{name} is missing.");

    private static JsonNode Released(string name) => JsonNode.Parse(File.ReadAllText(Path.Combine(
        RepositoryLayout.Root, "tests", "fixtures", "installed_python_0.23.17", "catalog.json")))!
        ["catalog"]!["tools"]![name]!;

    private static JsonObject Arguments(params (string Key, JsonNode? Value)[] pairs)
    {
        var arguments = new JsonObject();
        foreach (var (key, value) in pairs)
            arguments[key] = value?.DeepClone();
        return arguments;
    }

    private static readonly Type KindType = Bridge.GetType("FlaUIBridge.Commands.UiActionKind",
        throwOnError: true)!;

    private static readonly Type RequestType = Bridge.GetType("FlaUIBridge.Commands.UiActionRequest",
        throwOnError: true)!;

    private static object Kind(string name) => Enum.Parse(KindType, name);

    private static (bool Result, object?[] Out) CallOut(MethodInfo method, int outCount, params object?[] arguments)
    {
        var slots = new object?[arguments.Length + outCount];
        arguments.CopyTo(slots, 0);
        var result = (bool)method.Invoke(null, slots)!;
        return (result, slots[arguments.Length..]);
    }

    private static (bool Result, object? Request) Selector(string kindName, JsonObject selector)
    {
        var (result, values) = CallOut(Method(ActionContract, "TryReadSelector", KindType, typeof(JsonObject),
            RequestType.MakeByRefType()), 1, Kind(kindName), selector);
        return (result, values[0]);
    }

    [Fact]
    public void SelectItemsAndSelectedItemMatchTheFrozenRelease()
    {
        var selectItems = Released("ui_select_items");
        Assert.True(JsonNode.DeepEquals(selectItems["inputSchema"],
            JsonNode.Parse(Constant(ActionContract, "SchemaSelectItems"))!), "ui_select_items schema");
        Assert.Equal(selectItems["description"]!.GetValue<string>(),
            Constant(ActionContract, "DescriptionSelectItems"));

        var selectedItem = Released("ui_get_selected_item");
        Assert.True(JsonNode.DeepEquals(selectedItem["inputSchema"],
            JsonNode.Parse(Constant(SelectionContract, "SchemaSelectedItem"))!), "ui_get_selected_item schema");
        Assert.Equal(selectedItem["description"]!.GetValue<string>(),
            Constant(SelectionContract, "DescriptionSelectedItem"));

        // ui_get_selected_item is published read-only and idempotent; ui_select_items is neither.
        Assert.True(selectedItem["annotations"]!["readOnlyHint"]!.GetValue<bool>());
        Assert.True(selectedItem["annotations"]!["idempotentHint"]!.GetValue<bool>());
        Assert.False(selectItems["annotations"] is JsonObject annotations && annotations.ContainsKey("readOnlyHint"));
    }

    [Fact]
    public void SelectItemsTakesTheIdIndicesAndAValidatedMode()
    {
        Assert.True(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", new JsonArray(0, 2)))).Result);

        var (result, request) = Selector("SelectItems",
            Arguments(("automation_id", "ItemsList"), ("indices", new JsonArray(1)), ("mode", "add")));
        Assert.True(result);
        Assert.Equal("add", request!.GetType().GetProperty("Mode")!.GetValue(request));
        Assert.Equal([1], (int[])request.GetType().GetProperty("Indices")!.GetValue(request)!);

        // The published mode has exactly two values; anything else is refused before dispatch.
        Assert.False(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", new JsonArray(0)), ("mode", "toggle"))).Result);

        // An empty list is legal and selects nothing; a negative or non-integer index is not.
        Assert.True(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", new JsonArray()))).Result);
        Assert.False(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", new JsonArray(-1)))).Result);
        Assert.False(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", new JsonArray(1.5)))).Result);
        Assert.False(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", "0,1"))).Result);

        // An id is required, and an unpublished key is not silently dropped.
        Assert.False(Selector("SelectItems", Arguments(("indices", new JsonArray(0)))).Result);
        Assert.False(Selector("SelectItems", Arguments(("automation_id", "ItemsList"),
            ("indices", new JsonArray(0)), ("name", "Item"))).Result);
    }

    [Theory]
    [InlineData("ADD", "add")]
    [InlineData("RePlAcE", "replace")]
    [InlineData("", null)]
    [InlineData("toggle", null)]
    public void PublicModeIsEchoedByAnEmptyUnbridgedSelectionButOnlyCanonicalOperationsCanReachTheBridge(string input, string? canonical)
    {
        var arguments = Arguments(("automation_id", "ItemsList"), ("indices", new JsonArray()), ("mode", input));
        var (accepted, fields) = CallOut(Method(ActionContract, "TryReadPublicSelector", KindType, typeof(JsonObject),
            RequestType.MakeByRefType()), 1, Kind("SelectItems"), arguments);
        Assert.True(accepted);
        var empty = (JsonObject)Method(ActionContract, "UnbridgedSelection", RequestType).Invoke(null, [fields[0]])!;
        Assert.Equal(input, empty["result"]!["mode"]!.GetValue<string>());
        var parsed = Selector("SelectItems", arguments);
        Assert.Equal(canonical is not null, parsed.Result);
        if (canonical is not null) Assert.Equal(canonical, parsed.Request!.GetType().GetProperty("Mode")!.GetValue(parsed.Request));
    }

    [Fact]
    public void OmittedListModeHasADefaultButExplicitNullDoesNot()
    {
        var arguments = Arguments(("automation_id", "ItemsList"), ("indices", new JsonArray()));
        var method = Method(ActionContract, "TryReadPublicSelector", KindType, typeof(JsonObject), RequestType.MakeByRefType());
        var (ok, values) = CallOut(method, 1, Kind("SelectItems"), arguments);
        Assert.True(ok);
        Assert.Equal("replace", values[0]!.GetType().GetProperty("Mode")!.GetValue(values[0]));
        arguments["mode"] = null;
        Assert.False(CallOut(method, 1, Kind("SelectItems"), arguments).Result);
        Assert.False(Selector("SelectItems", arguments).Result);
    }

    [Fact]
    public void DuplicateIndicesAreAppliedAsSentAndOrderIsKept()
    {
        // Parsing and the response must preserve caller order and repeats. The installed
        // provider test independently observes the distinct rows actually selected.
        var result = Selector("SelectItems", Arguments(("automation_id", "ItemsList"), ("indices", new JsonArray(3, 0, 3, 1))));
        Assert.True(result.Result);
        var indices = (int[])RequestType.GetProperty("Indices")!.GetValue(result.Request)!;
        var payload = (JsonObject)Method(ActionContract, "SelectItemsPayload", typeof(string),
                typeof(IReadOnlyList<int>), typeof(string), typeof(string))
            .Invoke(null, ["ItemsList", indices, "replace", "SelectionItemPattern"])!;
        Assert.Equal([3, 0, 3, 1], payload["indices"]!.AsArray().Select(index => index!.GetValue<int>()));
        Assert.Equal(4, payload["selected"]!.GetValue<int>());
    }

    [Theory]
    [InlineData("WindowsForms10.LISTBOX.app.0.1f550a4_r3_ad1", 0x50000008, true)]
    [InlineData("ListBox", 0x50000800, true)]
    [InlineData("ListBox", 0x50000001, false)]
    [InlineData("WindowsForms10.SysListView32.app.0.1f550a4_r3_ad1", 0x50000800, false)]
    public void StockListWriteGuardDoesNotClassifySingleSelectOrDifferentControls(string className, int style, bool guarded)
    {
        var isListBox = (bool)Method(ActionContract, "IsWinFormsListBoxClass", typeof(string)).Invoke(null, [className])!;
        var multiple = (bool)Method(ActionContract, "IsMultiSelectListBoxStyle", typeof(int)).Invoke(null, [style])!;
        Assert.Equal(guarded, isListBox && multiple);
    }

    [Fact]
    public void TheSelectItemsPayloadKeepsTheReleasedKeyOrder()
    {
        // The released wrapper publishes `selected` as the count, not as a flag.
        var payload = (JsonObject)Method(ActionContract, "SelectItemsPayload", typeof(string),
                typeof(IReadOnlyList<int>), typeof(string), typeof(string))
            .Invoke(null, ["ItemsList", new List<int> { 0, 2 }, "replace", "SelectionItemPattern"])!;
        Assert.Equal(
            """{"selected":2,"selected_count":2,"automationId":"ItemsList","indices":[0,2],"mode":"replace","method":"SelectionItemPattern"}""",
            payload.ToJsonString());

        var single = (JsonObject)Method(ActionContract, "SelectItemsPayload", typeof(string),
                typeof(IReadOnlyList<int>), typeof(string), typeof(string))
            .Invoke(null, ["ItemsList", new List<int> { 1 }, "add", "SelectionItemPattern"])!;
        Assert.Equal(1, single["selected"]!.GetValue<int>());
        Assert.Equal("add", single["mode"]!.GetValue<string>());
    }

    [Theory]
    [InlineData("replace")]
    [InlineData("add")]
    public void EmptyUnbridgedSelectionAppliesNothingAndNonemptySelectionIsNotDispatched(string mode)
    {
        var decide = Method(ActionContract, "UnbridgedSelection", RequestType);
        JsonObject Resolve(JsonArray indices)
        {
            var request = Selector("SelectItems", Arguments(("automation_id", "ItemsList"), ("indices", indices), ("mode", mode))).Request;
            return (JsonObject)decide.Invoke(null, [request])!;
        }
        var empty = Resolve(new JsonArray());
        Assert.Equal("succeeded", empty["status"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(new JsonObject
        {
            ["selected"] = 0,
            ["indices"] = new JsonArray(),
            ["mode"] = mode,
            ["method"] = "pattern"
        }, empty["result"]));
        var refused = Resolve(new JsonArray(0, 2));
        Assert.Equal("failed", refused["status"]!.GetValue<string>());
        Assert.Equal("List selection requires the FlaUI bridge. No items were changed.", refused["message"]!.GetValue<string>());
        Assert.False(refused.ContainsKey("result"));
    }

    [Fact]
    public void TheSelectionMethodNamesAreTheReleasedTwo()
    {
        Assert.Equal("SelectionItemPattern", Constant(ActionContract, "SelectionMethod"));
        Assert.Equal("SelectionPattern", Constant(SelectionContract, "MethodSelectionPattern"));
        Assert.Equal("SelectionItemPatternScan", Constant(SelectionContract, "MethodSelectionItemScan"));
    }

    [Fact]
    public void AnEmptySelectionIsTheReleasedMinusOneRow()
    {
        var empty = (JsonObject)Method(SelectionContract, "EmptyPayload", typeof(string))
            .Invoke(null, ["SelectionPattern"])!;
        Assert.Equal(
            """{"index":-1,"name":"","automationId":"","controlType":"","selected":false,"selected_count":0,"method":"SelectionPattern"}""",
            empty.ToJsonString());

        // The bridge-less profile answers four keys and no method.
        var fallback = (JsonObject)Method(SelectionContract, "FallbackEmptyPayload").Invoke(null, null)!;
        Assert.Equal("""{"index":-1,"name":"","automationId":"","controlType":""}""", fallback.ToJsonString());
    }

    [Fact]
    public void ASelectedItemRowCarriesItsIndexAndTheSelectionCount()
    {
        var row = new JsonObject
        {
            ["found"] = true,
            ["automationId"] = "BranchTwo",
            ["name"] = "Second",
            ["controlType"] = "TreeItem",
        };
        var payload = (JsonObject)Method(SelectionContract, "SelectedPayload", typeof(JsonObject),
                typeof(int), typeof(int), typeof(string))
            .Invoke(null, [row, 1, 3, "SelectionPattern"])!;

        Assert.Equal(
            """{"found":true,"automationId":"BranchTwo","name":"Second","controlType":"TreeItem","index":1,"selected":true,"selected_count":3,"method":"SelectionPattern"}""",
            payload.ToJsonString());

        // The caller's row is not mutated by the payload projection.
        Assert.False(row.ContainsKey("index"));

        var fallback = (JsonObject)Method(SelectionContract, "FallbackSelectedPayload", typeof(int),
                typeof(string), typeof(string), typeof(string))
            .Invoke(null, [2, "Third", "BranchThree", "ListItem"])!;
        Assert.Equal("""{"index":2,"name":"Third","automationId":"BranchThree","controlType":"ListItem"}""",
            fallback.ToJsonString());
    }

    [Fact]
    public void TheSelectedItemArgumentsAreTheReleasedThreeKeys()
    {
        Assert.Equal(["automation_id", "root_id", "xpath"],
            (string[])SelectionContract.GetField("SelectedItemArguments", Flags)!.GetValue(null)!);

        // `name` and `control_type` belong to the other read tools, not to this one.
        var publishes = Method(SelectionContract, "Publishes", typeof(string));
        Assert.True((bool)publishes.Invoke(null, ["automation_id"])!);
        Assert.True((bool)publishes.Invoke(null, ["root_id"])!);
        Assert.True((bool)publishes.Invoke(null, ["xpath"])!);
        Assert.False((bool)publishes.Invoke(null, ["name"])!);
        Assert.False((bool)publishes.Invoke(null, ["control_type"])!);
    }

    [Fact]
    public void SelectItemsSendsTheIndicesAndModeBesideTheAutomationId()
    {
        var request = Selector("SelectItems",
            Arguments(("automation_id", "ItemsList"), ("indices", new JsonArray(0, 2)), ("mode", "add"))).Request;
        var selector = (JsonObject)Method(ActionContract, "BridgeSelector", RequestType)
            .Invoke(null, [request])!;
        Assert.Equal("""{"automation_id":"ItemsList","indices":[0,2],"mode":"add"}""", selector.ToJsonString());
    }

    [Fact]
    public void TheHostAdmitsTheSelectedItemArgumentsAndRefusesTheOthers()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var program = host.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!;
        var valid = program.GetNestedType("DebugSessionRegistry", BindingFlags.NonPublic)!
            .GetMethod("ValidSelectedItemArguments", Flags)!;

        static Dictionary<string, System.Text.Json.JsonElement> Args(string json) =>
            System.Text.Json.JsonSerializer.Deserialize<Dictionary<string, System.Text.Json.JsonElement>>(json)!;

        Assert.True((bool)valid.Invoke(null, [Args("""{"automation_id":"ItemsList"}""")])!);
        Assert.True((bool)valid.Invoke(null, [Args("""{"automation_id":"ItemsList","root_id":"Panel"}""")])!);
        Assert.True((bool)valid.Invoke(null, [Args("""{"automation_id":"ItemsList","xpath":null}""")])!);
        Assert.False((bool)valid.Invoke(null, [Args("""{"automation_id":""}""")])!);
        Assert.False((bool)valid.Invoke(null, [Args("""{"root_id":"Panel"}""")])!);
        Assert.False((bool)valid.Invoke(null, [Args("""{"automation_id":"ItemsList","name":"Row"}""")])!);
        Assert.False((bool)valid.Invoke(null, [Args("""{"automation_id":"ItemsList","control_type":"List"}""")])!);
        Assert.False((bool)valid.Invoke(null, [Args("""{"automation_id":"ItemsList","indices":[0]}""")])!);
    }

    [Theory]
    [InlineData("ui_get_selected_item", true, "UI_DISCOVERY_TARGET_CHANGED")]
    [InlineData("ui_get_selected_item", false, "UI_DISCOVERY_UNREADABLE")]
    [InlineData("ui_select_items", true, "UI_DISCOVERY_UNREADABLE")]
    public async Task SelectionReadHonorsBoundWindowAndNeverAdmitsAWrite(string name, bool validWindow, string code)
    {
        const BindingFlags members = BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public;
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var session = host.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeSession", true)!;
        var identity = host.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneTargetIdentity", true)!;
        var target = Activator.CreateInstance(identity, members, null, [1, "owned", "unused", new string('0', 64), null, null], null)!;
        await using var owner = (IAsyncDisposable)Activator.CreateInstance(session, nonPublic: true)!;
        var window = new JsonObject { ["hwnd"] = "321", ["runtimeId"] = validWindow ? new JsonArray(4, 2) : new JsonArray() };
        var args = new JsonObject { ["automation_id"] = "PatternList", ["root_id"] = "PatternGroup" };
        var observe = session.GetMethod("ObserveLegacyAsync", members)!;
        var result = await (Task<JsonObject>)observe.Invoke(owner,
            [string.Empty, target, 321L, name, args, window, (Func<bool>)(() => false), CancellationToken.None,
                /* fallback */ null, /* snapshot */ false])!;
        Assert.Equal(code, result["code"]!.GetValue<string>());
        Assert.False(result.ContainsKey("target"));
        Assert.False(result.ContainsKey("data"));
    }

    [Fact]
    public void TheLegacyCatalogRegistersBothSelectionTools()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var catalog = host.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!
            .GetNestedType("ToolCatalog", BindingFlags.NonPublic | BindingFlags.Public)!;
        var list = (ModelContextProtocol.Protocol.ListToolsResult)catalog.GetMethod("LegacyList", Flags)!.Invoke(null, null)!;
        foreach (var name in new[] { "ui_select_items", "ui_get_selected_item" })
        {
            var tool = Assert.Single(list.Tools, item => item.Name == name);
            Assert.True(JsonNode.DeepEquals(Released(name)["inputSchema"], JsonNode.Parse(tool.InputSchema.GetRawText())), name);
            Assert.Equal(Released(name)["description"]!.GetValue<string>(), tool.Description);
        }
    }
}
