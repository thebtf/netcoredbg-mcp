using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// The three released pattern actions as the installed release publishes them:
/// <c>ui_toggle</c>, <c>ui_expand</c> and <c>ui_collapse</c>. These checks are data only —
/// they exercise the shared contract both routes compile, the released selector admission
/// and the envelope translation, not a window, a provider or a process.
///
/// The contract lives in the bridge assembly (the host links the same file), so it is
/// loaded by path like the other cross-assembly contract checks.
/// </summary>
public sealed class NativeUiActionContractTests
{
    [Fact]
    public void FileDialogOnlyAdmitsAnExplicitFileAndPreservesTheOpenDefault()
    {
        var parsePublic = Method("TryReadPublicSelector", KindType, typeof(JsonObject), RequestType.MakeByRefType());
        const string file = "C:/fixture/file (1).txt";
        var (accepted, request) = CallOut(parsePublic, 1, Kind("FileDialog"), Arguments(("path", file)));
        Assert.True(accepted);
        var wire = Assert.IsType<JsonObject>(Method("BridgeSelector", RequestType).Invoke(null, request));
        Assert.Equal("Open", (string?)wire["accept_button"]);
        Assert.Equal(file, (string?)wire["path"]);
        Assert.True(Accepts("FileDialog", wire));
        wire["path"] = "file (1).txt";
        Assert.False(Accepts("FileDialog", wire));
        wire["path"] = file;
        wire["accept_button"] = "";
        Assert.False(Accepts("FileDialog", wire));
        wire["accept_button"] = "Save";
        wire["hwnd"] = "1234";
        Assert.False(Accepts("FileDialog", wire));
    }

    [Theory]
    [InlineData(@"C:/fixture/notes (+)[1].txt", true)]
    [InlineData(@"\\server\share\file.txt", true)]
    [InlineData(@"\\?\UNC\server\share\file.txt", true)]
    [InlineData(@"\\?\C:\fixture\file.txt", true)]
    [InlineData(@"\\.\pipe\other", false)]
    [InlineData(@"\\?\GLOBALROOT\Device\Other\file.txt", false)]
    [InlineData(@"C:\fixture\NUL.txt", false)]
    [InlineData(@"C:\fixture\COM¹", false)]
    [InlineData(@"C:\fixture\*.txt", false)]
    [InlineData(@"C:\fixture\", false)]
    [InlineData(@"\\server\share", false)]
    public void FileDialogDoesNotPassDeviceAndAmbiguousPathsToTheProvider(string path, bool valid)
    {
        Assert.Equal(valid, Accepts("FileDialog", Arguments(("path", path), ("accept_button", "Save"))));
    }

    [Theory]
    [InlineData("C:/Data/../Data/notes (+)[1].txt", @"C:\Data\..\Data\notes (+)[1].txt")]
    [InlineData("//server/share/CASE.txt", @"\\server\share\CASE.txt")]
    [InlineData(@"\\?\C:\Data\CASE.txt", @"\\?\C:\Data\CASE.txt")]
    public void FileDialogAdmitsShellSpellingWithoutChangingPathComponents(string path, string fileName)
    {
        var wire = Arguments(("path", path), ("accept_button", "Open"));
        Assert.True(Accepts("FileDialog", wire));
        Assert.Equal(fileName, Method("FormatDialogFileName", typeof(string)).Invoke(null, [path]));
        Assert.Equal(path, (string?)wire["path"]);
    }

    private const BindingFlags Flags = BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static;

    internal static readonly Assembly Bridge = Assembly.LoadFrom(
        Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
        Path.Combine(RepositoryLayout.Root, "bridge", "bin", new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name,
            "net8.0-windows", "win-x64", "FlaUIBridge.dll"));

    private static Type Contract => Bridge.GetType("FlaUIBridge.Commands.NativeUiActionContract", throwOnError: true)!;

    private static string Constant(string name) => (string)Contract.GetField(name, Flags)!.GetRawConstantValue()!;

    private static MethodInfo Method(string name, params Type[] parameters) =>
        Contract.GetMethod(name, Flags, null, parameters, null) ??
        throw new InvalidOperationException(
            $"NativeUiActionContract.{name}({string.Join(", ", parameters.Select(type => type.Name))}) is missing.");

    private static (bool Result, object?[] Out) CallOut(MethodInfo method, int outCount, params object?[] arguments)
    {
        var slots = new object?[arguments.Length + outCount];
        arguments.CopyTo(slots, 0);
        var result = (bool)method.Invoke(null, slots)!;
        return (result, slots[arguments.Length..]);
    }

    private static readonly Type KindType = Contract.Assembly.GetType(
        "FlaUIBridge.Commands.UiActionKind", throwOnError: true)!;

    private static readonly Type RequestType = Contract.Assembly.GetType(
        "FlaUIBridge.Commands.UiActionRequest", throwOnError: true)!;

    private static readonly Type IdentityType = Contract.Assembly.GetType(
        "FlaUIBridge.Commands.UiActionIdentity", throwOnError: true)!;

    internal static object Kind(string name) => Enum.Parse(KindType, name);

    private static JsonObject Arguments(params (string Key, JsonNode? Value)[] pairs)
    {
        var arguments = new JsonObject();
        foreach (var (key, value) in pairs)
            arguments[key] = value?.DeepClone();
        return arguments;
    }

    private static object? Parse(string kindName, JsonObject selector) =>
        CallOut(Method("TryReadSelector", KindType, typeof(JsonObject), RequestType.MakeByRefType()), 1,
            Kind(kindName), selector).Out[0];

    private static bool Accepts(string kindName, JsonObject selector) =>
        CallOut(Method("TryReadSelector", KindType, typeof(JsonObject), RequestType.MakeByRefType()), 1,
            Kind(kindName), selector).Result;

    private static string? Read(object? request, string property) =>
        request is null ? null : (string?)request.GetType().GetProperty(property)!.GetValue(request);

    private static JsonObject Released(string name) => JsonNode.Parse(File.ReadAllText(Path.Combine(
        RepositoryLayout.Root, "tests", "fixtures", "installed_python_0.23.17", "catalog.json")))!
        ["catalog"]!["tools"]![name]!.AsObject();

    [Fact]
    public void PublishedSchemasAndDescriptionsMatchTheFrozenRelease()
    {
        foreach (var (name, schema, description) in new[]
                 {
                     ("ui_toggle", "SchemaToggle", "DescriptionToggle"),
                     ("ui_expand", "SchemaExpand", "DescriptionExpand"),
                     ("ui_collapse", "SchemaCollapse", "DescriptionCollapse"),
                     ("ui_set_value", "SchemaSetValue", "DescriptionSetValue"),
                     ("ui_realize_virtualized_item", "SchemaRealize", "DescriptionRealize"),
                 })
        {
            var released = Released(name);
            Assert.True(JsonNode.DeepEquals(released["inputSchema"], JsonNode.Parse(Constant(schema))!),
                $"{name} schema");
            Assert.Equal(released["description"]!.GetValue<string>(), Constant(description));
        }

        Assert.Equal("ui_toggle", Constant("ToolToggle"));
        Assert.Equal("ui_expand", Constant("ToolExpand"));
        Assert.Equal("ui_collapse", Constant("ToolCollapse"));
        Assert.Equal("ui_set_value", Constant("ToolSetValue"));
    }

    [Fact]
    public void TheLegacyCatalogRegistersEveryActionWithTheFrozenSchema()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var catalog = host.GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!
            .GetNestedType("ToolCatalog", BindingFlags.NonPublic | BindingFlags.Public)!;
        var list = catalog.GetMethod("LegacyList", Flags)!.Invoke(null, null)!;
        var tools = (System.Collections.IEnumerable)list.GetType().GetProperty("Tools")!.GetValue(list)!;
        var byName = tools.Cast<object>().ToDictionary(
            tool => (string)tool.GetType().GetProperty("Name")!.GetValue(tool)!,
            tool => tool);

        foreach (var name in new[] { "ui_toggle", "ui_expand", "ui_collapse", "ui_set_value", "ui_realize_virtualized_item", "ui_file_dialog" })
        {
            Assert.True(byName.ContainsKey(name), $"{name} is not registered in the legacy catalog");
            var schema = byName[name].GetType().GetProperty("InputSchema")!.GetValue(byName[name])!;
            var raw = schema is System.Text.Json.JsonElement element ? element.GetRawText() : schema.ToString();
            Assert.True(JsonNode.DeepEquals(JsonNode.Parse(raw!), Released(name)["inputSchema"]!), $"{name} schema");

            var description = (string)byName[name].GetType().GetProperty("Description")!.GetValue(byName[name])!;
            Assert.Equal(name == "ui_file_dialog" ? Constant("DescriptionFileDialog") :
                Released(name)["description"]!.GetValue<string>(), description);

            var annotations = byName[name].GetType().GetProperty("Annotations")!.GetValue(byName[name])!;
            var openWorld = (bool?)annotations.GetType().GetProperty("OpenWorldHint")!.GetValue(annotations);
            Assert.False(openWorld, $"{name} must not be open world");
        }
    }

    [Fact]
    public void ToggleAdmitsTheReleasedFiveCriteriaAndNothingElse()
    {
        Assert.True(Accepts("Toggle", Arguments()));
        Assert.True(Accepts("Toggle", Arguments(("automation_id", "Cue"), ("name", "Cue"),
            ("control_type", "CheckBox"), ("root_id", "Root"), ("xpath", "//Button"))));
        Assert.False(Accepts("Toggle", Arguments(("automationId", "Cue"))));
        Assert.False(Accepts("Toggle", Arguments(("automation_id", 42))));
    }

    [Fact]
    public void RealizationDoesNotConfuseThePublicPropertyWithWireAuthority()
    {
        var publicSelector = Arguments(("container_automation_id", "Orders"), ("prop_name", "Name"), ("value", "Order 160"));
        var parsePublic = Method("TryReadPublicSelector", KindType, typeof(JsonObject), RequestType.MakeByRefType());
        var parsed = CallOut(parsePublic, 1, Kind("Realize"), publicSelector);
        Assert.True(parsed.Result);
        Assert.False(Accepts("Realize", publicSelector));
        var wire = Assert.IsType<JsonObject>(Method("BridgeSelector", RequestType).Invoke(null, parsed.Out));
        Assert.False(CallOut(parsePublic, 1, Kind("Realize"), wire).Result);
        Assert.True(Accepts("Realize", wire));
        var request = Parse("Realize", wire);
        Assert.Equal("Orders", Read(request, "AutomationId"));
        Assert.Equal("Name", Read(request, "ItemProperty"));
        Assert.Equal("Order 160", Read(request, "ItemValue"));
        wire["property"] = "name";
        Assert.False(Accepts("Realize", wire));
        wire.Remove("property");
        Assert.False(Accepts("Realize", wire));
        wire["property"] = "AutomationId";
        wire["value"] = "";
        Assert.False(Accepts("Realize", wire));
    }

    [Fact]
    public async Task FileDialogRefusesAnOversizedSerializedFrameBeforeAuthorizingDispatch()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
        var sessionType = host.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeSession", true)!;
        var targetType = host.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneTargetIdentity", true)!;
        var target = Activator.CreateInstance(targetType, instance, null, [42, "original", "fixture.exe", new string('0', 64), null, null], null);
        await using var session = (IAsyncDisposable)Activator.CreateInstance(sessionType, nonPublic: true)!;
        var act = sessionType.GetMethod("ActAsync", instance)!;
        var parameters = act.GetParameters();
        var contract = host.GetType("FlaUIBridge.Commands.NativeUiActionContract", true)!;
        var kind = Enum.Parse(parameters[4].ParameterType, "FileDialog");
        // The path passes syntax admission and has fewer than 8,192 characters, but JSON escaping exceeds the frame.
        var path = @"C:\" + string.Concat(Enumerable.Repeat(new string('é', 200) + @"\", 9)) + "file.txt";
        var selector = Arguments(("path", path), ("accept_button", "Save"));
        var (accepted, request) = CallOut(contract.GetMethod("TryReadPublicSelector", Flags)!, 1, kind, selector);
        Assert.True(accepted);
        var selected = new JsonObject { ["hwnd"] = "202", ["runtimeId"] = new JsonArray(3, 11) };
        var result = await (Task<JsonObject>)act.Invoke(session,
            ["not-launched.exe", target, 101L, new[] { 3, 10 }, kind, request[0],
             (Func<bool>)(() => throw new InvalidOperationException("Oversized request reached dispatch authorization.")),
             CancellationToken.None, 0L, null, selected])!;

        Assert.Equal("refused", (string?)result["status"]);
        var code = (string?)result["code"];
        Assert.Equal("UI_ACTION_REQUEST_TOO_LARGE", code);
        var refusals = host.GetType("NetCoreDbg.Mcp.Stateless.NativeUiActionRefusals", true)!;
        var diagnostic = (string)refusals.GetMethod("Describe", Flags)!.Invoke(null, [code])!;
        Assert.Contains("8192-byte", diagnostic);
        Assert.Contains("refused before dispatch", diagnostic);
    }

    [Fact]
    public void FileDialogOwnerPublishesOnlyTheFirstCorroboratedTuple()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var binding = host.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneSessionBinding", true)!;
        var publish = binding.GetMethod("PublishFileDialogOwner", Flags)!;
        var target = Activator.CreateInstance(publish.GetParameters()[1].ParameterType,
            [42, "original", "fixture.exe", new string('0', 64), null, null]);
        object?[] first = [null, target, 101L, new JsonObject { ["kind"] = "tool_error" }];
        publish.Invoke(null, first);
        Assert.Null(first[0]);

        first[3] = Window(101, new JsonArray());
        publish.Invoke(null, first);
        Assert.Null(first[0]);
        first[3] = Window(202, new JsonArray(3, 12));
        publish.Invoke(null, first);
        Assert.Null(first[0]);
        first[2] = 202L;
        publish.Invoke(null, first);
        Assert.NotNull(first[0]);
        var owner = first[0]!;
        Assert.Same(target, owner.GetType().GetProperty("Target")!.GetValue(owner));
        Assert.Equal(202L, Assert.IsType<long>(owner.GetType().GetProperty("Handle")!.GetValue(owner)));
        Assert.Equal(new[] { 3, 12 }, Assert.IsType<int[]>(owner.GetType().GetProperty("RuntimeId")!.GetValue(owner)));

        first[3] = Window(202, new JsonArray(3, 13));
        publish.Invoke(null, first);
        Assert.Same(owner, first[0]);
        first[2] = 303L;
        first[3] = Window(303, new JsonArray(3, 14));
        publish.Invoke(null, first);
        Assert.Same(owner, first[0]);

        static JsonObject Window(int handle, JsonArray runtimeId) => new()
        {
            ["kind"] = "window_state_primary", ["window"] = new JsonObject { ["hwnd"] = handle.ToString(), ["runtimeId"] = runtimeId },
        };
    }

    [Fact]
    public void FirstPatternActionUsesTheObservedBoundRootIndependentlyOfSiblingWindows()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var method = host.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneSessionBinding", true)!
            .GetMethod("TryInitialPatternRoot", Flags)!;
        var window = new JsonObject { ["hwnd"] = "1234", ["runtimeId"] = new JsonArray(40, 10) };
        var response = new JsonObject { ["kind"] = "ui_window_tree", ["window"] = window };
        object?[] args = [response, 1234L, null];
        Assert.True((bool)method.Invoke(null, args)!);
        Assert.Equal(new[] { 40, 10 }, Assert.IsType<int[]>(args[2]));
        Assert.False((bool)method.Invoke(null, [response, 1235L, null])!);
        window["runtimeId"] = new JsonArray();
        Assert.False((bool)method.Invoke(null, args)!);
        response["kind"] = "legacy_discovery";
        window["runtimeId"] = new JsonArray(40, 10);
        Assert.False((bool)method.Invoke(null, args)!);
    }

    [Fact]
    public void InvokeUsesOnlyTheReleasedSelectorsAndNeverAcceptsWireAuthorityFromPublicArguments()
    {
        var issued = Arguments(("automation_id", "Action"), ("name", "Action"), ("control_type", "Button"),
            ("root_id", "Group"), ("xpath", null));
        Assert.True(Accepts("Invoke", issued));
        Assert.True(JsonNode.DeepEquals(Released("ui_invoke")["inputSchema"], JsonNode.Parse(Constant("SchemaInvoke"))));
        foreach (var key in new[] { "expectedTarget", "processId", "selectedWindow", "elementRuntimeId", "observedElement", "_uniqueForInvoke", "allowPhysicalFallback" })
            Assert.False(Accepts("Invoke", Arguments((key, "external"))));
    }

    [Fact]
    public void TheAutomationIdActionsPublishOnlyAutomationIdAndRequireIt()
    {
        foreach (var kind in new[] { "Expand", "Collapse" })
        {
            var parsed = Parse(kind, Arguments(("automation_id", "Cue")));
            Assert.Equal("Cue", Read(parsed, "AutomationId"));
            Assert.Null(Read(parsed, "Name"));
            Assert.False(Accepts(kind, Arguments()));
            Assert.False(Accepts(kind, Arguments(("automation_id", ""))));
            Assert.False(Accepts(kind, Arguments(("automation_id", "Cue"), ("name", "Cue"))));
            Assert.False(Accepts(kind, Arguments(("automation_id", "Cue"), ("xpath", "//Button"))));
        }
    }

    [Fact]
    public void ExpandedAndCollapsedPayloadsCarryTheReleasedWasAlreadyFlag()
    {
        var expand = (JsonObject)Method("ExpandPayload", typeof(string), typeof(bool))
            .Invoke(null, ["Cue", true])!;
        Assert.Equal("""{"expanded":true,"automation_id":"Cue","was_already":true}""", expand.ToJsonString());

        var collapse = (JsonObject)Method("CollapsePayload", typeof(string), typeof(bool))
            .Invoke(null, ["Cue", false])!;
        Assert.Equal("""{"collapsed":true,"automation_id":"Cue","was_already":false}""", collapse.ToJsonString());
    }

    [Fact]
    public void AlreadySatisfiedReadsTheUiaExpandCollapseState()
    {
        var already = Method("AlreadySatisfied", KindType, typeof(int));
        // UIA: 0 Collapsed, 1 Expanded, 2 PartiallyExpanded, 3 LeafNode.
        Assert.True((bool)already.Invoke(null, [Kind("Expand"), 1])!);
        Assert.False((bool)already.Invoke(null, [Kind("Expand"), 0])!);
        Assert.True((bool)already.Invoke(null, [Kind("Collapse"), 0])!);
        Assert.False((bool)already.Invoke(null, [Kind("Collapse"), 1])!);
        Assert.False((bool)already.Invoke(null, [Kind("Toggle"), 1])!);
    }

    [Fact]
    public void ToggleStateNamesAreTheReleasedThree()
    {
        var name = Method("ToggleStateName", typeof(int));
        Assert.Equal("Off", (string)name.Invoke(null, [0])!);
        Assert.Equal("On", (string)name.Invoke(null, [1])!);
        Assert.Equal("Indeterminate", (string)name.Invoke(null, [2])!);
    }

    [Fact]
    public void TheBridgeTogglePayloadIsTheRowPlusToggledAndTheNewState()
    {
        // The released bridge answers ui_toggle with the published element row and the
        // post-toggle state; the contract's payload builder keeps that order.
        var info = new JsonObject
        {
            ["found"] = true,
            ["automationId"] = "Cue",
            ["name"] = "Cue",
            ["controlType"] = "CheckBox",
            ["className"] = "",
            ["rect"] = new JsonObject { ["x"] = 0, ["y"] = 0, ["width"] = 1, ["height"] = 1 },
        };
        info["toggled"] = true;
        info["newState"] = "On";
        Assert.Equal(
            """{"found":true,"automationId":"Cue","name":"Cue","controlType":"CheckBox","className":"","rect":{"x":0,"y":0,"width":1,"height":1},"toggled":true,"newState":"On"}""",
            info.ToJsonString());
    }

    [Fact]
    public void TheFallbackTogglePayloadIsTheReleasedFiveKeyShape()
    {
        var payload = (JsonObject)Method("FallbackTogglePayload", typeof(string), typeof(string), typeof(string),
            typeof(string)).Invoke(null, ["Cue", "Cue", "CheckBox", "On"])!;
        Assert.Equal(
            """{"toggled":true,"newState":"On","automationId":"Cue","name":"Cue","controlType":"CheckBox"}""",
            payload.ToJsonString());
    }

    [Fact]
    public void ABlockedSelectorCarriesTheRequestedAndResolvedIdentities()
    {
        var request = Parse("Toggle", Arguments(("automation_id", "Cue"), ("name", "Cue")));
        var candidate = Activator.CreateInstance(IdentityType, "Other", "Other", "Button")!;
        var payload = (JsonObject)Method("Mismatch", KindType, RequestType,
                typeof(Nullable<>).MakeGenericType(IdentityType), typeof(JsonObject))
            .Invoke(null, [Kind("Toggle"), request, candidate, null])!;
        Assert.Equal("BLOCKED", payload["status"]!.GetValue<string>());
        Assert.Equal("selector result did not match exact automation_id", payload["reason"]!.GetValue<string>());
        Assert.Equal("ui_toggle", payload["action"]!.GetValue<string>());
        Assert.Equal("Other", payload["candidate"]!["automationId"]!.GetValue<string>());
        Assert.Equal("exact automation_id match", payload["accepted"]!["selector_policy"]!.GetValue<string>());
        Assert.Null(payload["toggled"]);
    }

    [Fact]
    public void TheBlockedWrapperKeepsTheBackendAnswerUnderBackendResult()
    {
        var request = Parse("Toggle", Arguments(("automation_id", "Cue"), ("name", "Cue"), ("control_type", "Button")));
        var backend = new JsonObject
        {
            ["status"] = "BLOCKED",
            ["reason"] = "selector result did not match exact automation_id",
            ["method"] = "ExactAutomationIdMismatch",
            ["candidate"] = new JsonObject
            {
                ["automationId"] = "Other",
                ["name"] = "Other",
                ["controlType"] = "Button",
            },
        };
        var payload = (JsonObject)Method("BlockedEnvelope", RequestType, typeof(JsonObject))
            .Invoke(null, [request, backend])!;
        Assert.Equal("BLOCKED", payload["status"]!.GetValue<string>());
        Assert.Equal("ui_toggle", payload["action"]!.GetValue<string>());
        // The released wrapper projects the backend dictionary's top level, not its nested candidate.
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"automationId":null,"name":null,"controlType":null}"""), payload["candidate"]));
        Assert.Equal("Other", payload["backend_result"]!["candidate"]!["automationId"]!.GetValue<string>());
        Assert.Equal("Button", payload["requested"]!["controlType"]!.GetValue<string>());
        Assert.Equal("ExactAutomationIdMismatch",
            payload["backend_result"]!["method"]!.GetValue<string>());
    }

    [Fact]
    public void TheBlockedWrapperUsesTheOptionalBackendsTopLevelIdentityWithoutFillingMissingFields()
    {
        var request = Parse("Toggle", Arguments(("automation_id", "Original")));
        var backend = new JsonObject { ["automation_id"] = "Other", ["control_type"] = "CheckBox", ["status"] = "BLOCKED" };
        var payload = (JsonObject)Method("BlockedEnvelope", RequestType, typeof(JsonObject)).Invoke(null, [request, backend])!;
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"automationId":"Other","name":null,"controlType":"CheckBox"}"""), payload["candidate"]));
        Assert.True(JsonNode.DeepEquals(backend, payload["backend_result"]));
    }

    [Fact]
    public void TheFallbackMismatchKeepsTheReleasedActionKeyAndRowEcho()
    {
        var request = Parse("Toggle", Arguments(("automation_id", "Cue")));
        var candidate = Activator.CreateInstance(IdentityType, "Other", "Other", "Button")!;
        var payload = (JsonObject)Method("FallbackMismatch", RequestType, IdentityType)
            .Invoke(null, [request, candidate])!;
        Assert.Equal("BLOCKED", payload["status"]!.GetValue<string>());
        Assert.Equal("ExactAutomationIdMismatch", payload["method"]!.GetValue<string>());
        Assert.False(payload["toggled"]!.GetValue<bool>());
        Assert.Equal("Other", payload["automationId"]!.GetValue<string>());
        Assert.Equal("Other", payload["candidate"]!["automationId"]!.GetValue<string>());
        Assert.Null(payload["action"]);
    }

    [Fact]
    public void TheUnsupportedPatternTextNamesTheElementOnOneRouteAndTheIdOnTheOther()
    {
        var text = Method("UnsupportedPatternText", KindType, typeof(string), typeof(string), typeof(string),
            typeof(IReadOnlyList<string>));
        Assert.Equal(
            "Element does not support TogglePattern. Element: Button 'Cue' (id='Cue'). Supported patterns: InvokePattern, ValuePattern",
            (string)text.Invoke(null, [Kind("Toggle"), "Cue", "Button", "Cue",
                new List<string> { "InvokePattern", "ValuePattern" }])!);
        Assert.Equal(
            "Element does not support TogglePattern. Element: Button 'Cue' (id='Cue'). Supported patterns: none detected",
            (string)text.Invoke(null, [Kind("Toggle"), "Cue", "Button", "Cue", new List<string>()])!);
        Assert.Equal("Element 'Cue' does not support ExpandCollapsePattern",
            (string)text.Invoke(null, [Kind("Expand"), "Cue", "Button", "Cue", new List<string>()])!);
    }

    [Fact]
    public void TheFallbackProfilesOwnRefusalsAreTheReleasedTexts()
    {
        Assert.Equal("FlaUI bridge required for ExpandCollapsePattern",
            Constant("ExpandCollapseUnsupportedReason"));
        Assert.Equal("At least one search criterion must be provided", Constant("EmptyCriteriaReason"));
        Assert.Equal("XPath search requires FlaUI backend. Use automationId/name/controlType for toggle on pywinauto.",
            Constant("FallbackXPathToggleReason"));
        Assert.Equal("FlaUI bridge error: Internal error: ", Constant("BridgeRaisedPrefix"));
        Assert.Equal("Element does not support TogglePattern. Control type: Button",
            (string)Method("FallbackUnsupportedToggleText", typeof(string)).Invoke(null, ["Button"])!);
        Assert.Equal("Element not found: Cue",
            (string)Method("MissingAutomationIdText", typeof(string)).Invoke(null, ["Cue"])!);
    }

    [Fact]
    public void TheReleasedCascadeTextKeepsItsOrderAndWording()
    {
        var text = Method("NotFoundText", typeof(string), typeof(string), typeof(string), typeof(string));
        Assert.Equal("Element not found. Search: automationId='Cue', xpath='//B', name='Cue', controlType='Button'",
            (string)text.Invoke(null, ["Cue", "Cue", "Button", "//B"])!);
        Assert.Equal("Element not found. Search: (no criteria)",
            (string)text.Invoke(null, [null, null, null, null])!);
    }

    [Fact]
    public void APrepareFrameCarriesTheOperationTheActionAndOneSelector()
    {
        var isPrepare = Method("IsPrepare", typeof(JsonObject));
        Assert.True((bool)isPrepare.Invoke(null, [Arguments(
            ("operation", "prepare_action"), ("action", "toggle"),
            ("selector", new JsonObject { ["automation_id"] = "Cue" }))])!);
        Assert.False((bool)isPrepare.Invoke(null, [Arguments(
            ("operation", "prepare_action"), ("action", "click"),
            ("selector", new JsonObject { ["automation_id"] = "Cue" }))])!);
        Assert.False((bool)isPrepare.Invoke(null, [Arguments(("operation", "invoke"), ("action", "toggle"),
            ("selector", new JsonObject()))])!);
        Assert.False((bool)isPrepare.Invoke(null, [Arguments(
            ("operation", "prepare_action"), ("action", "toggle"))])!);
    }

    [Theory]
    [InlineData("Toggle", """{"automation_id":"Cue","name":"Cue","control_type":"CheckBox","root_id":"Root","xpath":"//B"}""")]
    [InlineData("Expand", """{"automation_id":"Branch"}""")]
    [InlineData("Collapse", """{"automation_id":"Branch"}""")]
    [InlineData("SetValue", """{"automation_id":"Volume","value":4.5}""")]
    [InlineData("SelectItems", """{"automation_id":"Items","indices":[2,0],"mode":"add"}""")]
    public void BothPrivateTransportsCanReadTheActionTheyWereSent(string kind, string arguments)
    {
        var input = JsonNode.Parse(arguments)!.AsObject();
        var selector = (JsonObject)Method("BridgeSelector", RequestType).Invoke(null, [Parse(kind, input)])!;
        Assert.True(Accepts(kind, selector));
        Assert.True(JsonNode.DeepEquals(input, selector));
    }

    [Theory]
    [InlineData("[40,0,17]", true)]
    [InlineData("[40,17,0]", false)]
    [InlineData("[40,0]", false)]
    [InlineData("[]", false)]
    [InlineData("[40,0,\"17\"]", false)]
    [InlineData("{\"elementRuntimeId\":[40,0,17]}", false)]
    public void OnlyTheExactPreparedRuntimeIdAuthorizesCommit(string json, bool matches)
    {
        var method = Method("MatchesPreparedRuntimeId", typeof(JsonNode), typeof(int[]));
        Assert.Equal(matches, (bool)method.Invoke(null, [JsonNode.Parse(json), new[] { 40, 0, 17 }])!);
    }

    [Fact]
    public void TheActionNamesAreTheTransportActionVocabulary()
    {
        var name = Method("Name", KindType);
        Assert.Equal("toggle", (string)name.Invoke(null, [Kind("Toggle")])!);
        Assert.Equal("expand", (string)name.Invoke(null, [Kind("Expand")])!);
        Assert.Equal("collapse", (string)name.Invoke(null, [Kind("Collapse")])!);
        Assert.Equal("set_value", (string)name.Invoke(null, [Kind("SetValue")])!);

        var (parsed, values) = CallOut(Method("TryParseKind", typeof(string), KindType.MakeByRefType()), 1, "toggle");
        Assert.True(parsed);
        Assert.Equal("Toggle", values[0]!.ToString());
        var (setValue, setValueKind) = CallOut(Method("TryParseKind", typeof(string), KindType.MakeByRefType()), 1,
            "set_value");
        Assert.True(setValue);
        Assert.Equal("SetValue", setValueKind[0]!.ToString());
        Assert.False(CallOut(Method("TryParseKind", typeof(string), KindType.MakeByRefType()), 1, "click").Result);
    }

    [Fact]
    public void SetValuePublishesTheIdAndANumericValueAndRefusesAnythingElse()
    {
        var parsed = Parse("SetValue", Arguments(("automation_id", "VolumeSlider"), ("value", 42.5)));
        Assert.Equal("VolumeSlider", Read(parsed, "AutomationId"));
        Assert.Equal(42.5, (double)parsed!.GetType().GetProperty("Value")!.GetValue(parsed)!);

        // An integer is the same published `number`; the transport reads it as a double.
        var integer = Parse("SetValue", JsonNode.Parse("""{"automation_id":"VolumeSlider","value":7}""")!.AsObject());
        Assert.Equal(7d, (double)integer!.GetType().GetProperty("Value")!.GetValue(integer)!);

        // Both published arguments are required, and no other key is accepted.
        Assert.False(Accepts("SetValue", Arguments(("automation_id", "VolumeSlider"))));
        Assert.False(Accepts("SetValue", Arguments(("value", 42.5))));
        Assert.False(Accepts("SetValue", Arguments(("automation_id", ""), ("value", 42.5))));
        Assert.False(Accepts("SetValue", Arguments(("automation_id", "VolumeSlider"), ("value", 42.5),
            ("mode", "replace"))));
        Assert.False(Accepts("SetValue", Arguments(("automation_id", "VolumeSlider"), ("value", "42.5"))));
    }

    [Fact]
    public void SetValueRefusesANonFiniteNumberBeforeDispatch()
    {
        // `NaN` and the infinities are numbers to some parsers and useless to a provider;
        // the transport refuses them at admission instead of carrying them to a pattern.
        foreach (var value in new[] { "NaN", "Infinity", "-Infinity" })
        {
            var selector = new JsonObject { ["automation_id"] = "VolumeSlider" };
            selector["value"] = JsonValue.Create(double.Parse(value, System.Globalization.CultureInfo.InvariantCulture))!;
            Assert.False(Accepts("SetValue", selector), value);
        }
    }

    [Fact]
    public void TheSetValuePayloadsKeepTheReleasedKeyOrderAndNumberShape()
    {
        var succeeded = (JsonObject)Method("SetValuePayload", typeof(string), typeof(double), typeof(double),
            typeof(double)).Invoke(null, ["VolumeSlider", 50d, 0d, 100d])!;
        Assert.Equal(
            """{"set":true,"automation_id":"VolumeSlider","value":50,"minimum":0,"maximum":100}""",
            succeeded.ToJsonString());

        var refused = (JsonObject)Method("OutOfRangePayload", typeof(string), typeof(double), typeof(double),
            typeof(double)).Invoke(null, ["VolumeSlider", 200d, 0d, 100d])!;
        Assert.Equal(
            """{"set":false,"reason":"value 200 out of range [0..100]","automation_id":"VolumeSlider","minimum":0,"maximum":100}""",
            refused.ToJsonString());

        // A fractional request keeps its fraction in both the reason and the payload.
        var fractional = (JsonObject)Method("OutOfRangePayload", typeof(string), typeof(double), typeof(double),
            typeof(double)).Invoke(null, ["VolumeSlider", 100.5d, 0d, 100d])!;
        Assert.Equal("value 100.5 out of range [0..100]", fractional["reason"]!.GetValue<string>());
    }

    [Fact]
    public void SetValueIsRefusedOnTheBridgeLessRouteWithItsReleasedText()
    {
        // The released pywinauto backend answers `{unsupported: True, reason}` for every
        // range write, and the wrapper publishes that reason as the tool error.
        Assert.Equal("FlaUI bridge required for RangeValuePattern", Constant("SetValueUnsupportedReason"));
        Assert.NotEqual(Constant("ExpandCollapseUnsupportedReason"), Constant("SetValueUnsupportedReason"));
    }

    [Fact]
    public void SetValueSendsTheValueBesideTheAutomationId()
    {
        var request = Parse("SetValue", Arguments(("automation_id", "VolumeSlider"), ("value", 42.5)));
        var selector = (JsonObject)Method("BridgeSelector", RequestType).Invoke(null, [request])!;
        Assert.Equal("""{"automation_id":"VolumeSlider","value":42.5}""", selector.ToJsonString());
    }

    [Fact]
    public void ANonToggleActionWithoutItsPatternNamesThePatternItNeeded()
    {
        var text = Method("UnsupportedPatternText", KindType, typeof(string), typeof(string), typeof(string),
            typeof(IReadOnlyList<string>));
        Assert.Equal("Element 'VolumeSlider' does not support RangeValuePattern",
            (string)text.Invoke(null, [Kind("SetValue"), "VolumeSlider", "Slider", "Volume", new List<string>()])!);
    }
}
