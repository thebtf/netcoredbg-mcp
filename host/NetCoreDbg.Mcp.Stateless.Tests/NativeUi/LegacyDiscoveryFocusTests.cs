using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// Contract checks for the two read-only focus observations, <c>ui_focus(action="assert")</c>
/// and <c>ui_get_focused_element</c>: the released catalogue schemas, the closed tool set on
/// both native routes, the released payload shapes, and the rule that a focused element
/// outside the bound owned root is answered with absence rather than named. Every member
/// under test is argument or payload bookkeeping, so no desktop, window or helper process
/// is opened.
/// </summary>
public sealed class LegacyDiscoveryFocusTests
{
    private const string HostAssemblyName = "NetCoreDbg.Mcp.Stateless";
    private const string ContractTypeName = "FlaUIBridge.Commands.NativeUiFocusObservation";
    private const int BoundProcessId = 4242;

    private static readonly Assembly HostAssembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(
        TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", HostAssemblyName), HostAssemblyName));

    private static readonly Type HostContract = HostAssembly.GetType(ContractTypeName, throwOnError: true)!;
    private static readonly Type FallbackDiscovery = HostAssembly.GetType(
        HostAssemblyName + ".NativeUi.NativeUiFallbackDiscovery", throwOnError: true)!;
    private static readonly Type DiscoveryContract = HostAssembly.GetType(
        HostAssemblyName + ".NativeUi.NativeUiDiscoveryContract", throwOnError: true)!;
    private static readonly Type Registry = HostAssembly.GetType(
        HostAssemblyName + ".Program+DebugSessionRegistry", throwOnError: true)!;
    private static readonly Type ToolCatalog = HostAssembly.GetType(
        HostAssemblyName + ".Program+ToolCatalog", throwOnError: true)!;
    private static readonly Lazy<Type> BridgeCommandType = new(LoadBridgeCommandType);
    private static readonly Lazy<Assembly> BridgeAssembly = new(() => BridgeCommandType.Value.Assembly);

    [Fact]
    public void ActivationRetainsBothWindowsWhenTheirRanksSwapAndRejectsDisappearanceOrReplacement()
    {
        var kind = HostAssembly.GetType("FlaUIBridge.Commands.ActivationWindowPair", true)!;
        var live = new Dictionary<nint, int> { [11] = 1, [22] = 2, [33] = 3 };
        Func<bool>? Pin(nint window) => live.TryGetValue(window, out var birth)
            ? () => live.TryGetValue(window, out var current) && birth == current : null;
        Func<nint, bool> Prepare()
        {
            var pair = kind.GetMethod("Capture", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null,
                new object[] { (nint)11, (nint)22, (Func<nint, Func<bool>?>)Pin });
            return kind.GetMethod("Matches", BindingFlags.Instance | BindingFlags.NonPublic)!.CreateDelegate<Func<nint, bool>>(pair);
        }
        var check = Prepare();
        Assert.True(check(11));
        Assert.True(check(22));
        Assert.False(check(33));
        Assert.False(check(22)); // A witnessed third rank is terminal for this request.
        check = Prepare();
        live[11] = 4;
        Assert.False(check(22));
        live[11] = 1;
        Assert.False(check(11));
        check = Prepare();
        live.Remove(22);
        Assert.False(check(11));
    }

    [Fact]
    public void BothNativeRoutesServeBothFocusReadsAndAdmitNoOtherAction()
    {
        // Behaviour, not a count: each route must admit the two focus reads (a route that
        // forgot one would answer "unreadable" to a released tool), and must refuse a name
        // it does not serve, so the set stays closed against arbitrary desktop actions.
        foreach (var type in new[] { FallbackDiscovery, BridgeCommandType.Value })
        {
            var tools = (string[])Field(type, "Tools")!;
            foreach (var name in new[] { "ui_focus", "ui_get_focused_element" })
                Assert.Contains(name, tools);
            Assert.False(AdmitsTool(type, "ui_set_focus"));
            Assert.False(AdmitsTool(type, "ui_bring_to_front"));
            Assert.False(AdmitsTool(type, "ui_close_window"));
        }
    }

    [Fact]
    public void BridgeEnvelope_AcceptsBothFocusToolsAndRefusesAnUnknownTool()
    {
        foreach (var tool in new[] { "ui_focus", "ui_get_focused_element" })
            Assert.True(AcceptBridge(Envelope(tool)));
        Assert.False(AcceptBridge(Envelope("ui_set_focus")));
        Assert.False(AcceptBridge(Envelope("ui_bring_to_front")));
    }

    [Fact]
    public void FocusArguments_AdmitOnlyTheReadActionAndSelectorCriteria()
    {
        Assert.True(FitsFocusArguments(new JsonObject { ["action"] = "assert", ["automation_id"] = "cue" }));
        Assert.True(FitsFocusArguments(new JsonObject
        {
            ["action"] = "assert",
            ["name"] = "Cue",
            ["control_type"] = "Edit",
            ["root_id"] = "panel",
            ["xpath"] = "//Edit",
        }));
        Assert.False(FitsFocusArguments(new JsonObject { ["action"] = "focus" }));
        Assert.False(FitsFocusArguments(new JsonObject { ["action"] = "assert", ["automationId"] = "cue" }));
        Assert.False(FitsFocusArguments(new JsonObject { ["action"] = "assert", ["timeout"] = 5 }));
        Assert.False(FitsFocusArguments(new JsonObject { ["automation_id"] = "cue" }));
        Assert.False(FitsFocusArguments(new JsonObject { ["action"] = 7 }));
    }

    [Fact]
    public void ReleasedPayloads_KeepTheirExactUserVisibleFields()
    {
        var unknown = Call("UnknownAction", "focus")!;
        Assert.Equal(new[]
        {
            "status", "reason", "action", "accepted_actions", "next_step",
        }, unknown.Select(pair => pair.Key).ToArray());
        Assert.Equal("FAIL", unknown["status"]!.GetValue<string>());
        Assert.Equal("unknown focus action", unknown["reason"]!.GetValue<string>());
        Assert.Equal("focus", unknown["action"]!.GetValue<string>());
        Assert.Equal("assert", unknown["accepted_actions"]![0]!.GetValue<string>());
        Assert.Equal("Use ui_focus(action=\"assert\") for read-only focus proof.",
            unknown["next_step"]!.GetValue<string>());
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"status":"FAIL","reason":"invalid selector"}"""),
            Call("InvalidSelector")));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(
            """{"status":"UNSUPPORTED","unsupported":true,"backend":"pywinauto","reason":"FlaUI bridge required for focus assertion evidence. The pywinauto backend cannot prove focus containment safely."}"""),
            Call("UnsupportedAssert")));
    }

    [Fact]
    public void EmptyFocusedElement_IsTheReleasedBridgeAbsencePayload()
    {
        var released = (JsonObject)BridgeField("FocusCommands", "EmptyFocusedElementInfo")!.Invoke(null, null)!;
        Assert.True(JsonNode.DeepEquals(released, Call("EmptyFocusedElement")));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(
            """{"found":false,"focused":false,"automationId":"","name":"","controlType":"","className":"","value":"","rect":{"x":0,"y":0,"width":0,"height":0}}"""),
            Call("EmptyFocusedElement")));
    }

    [Fact]
    public void FocusedElement_CarriesTheReleasedFourFieldsForTheScopedBackend()
    {
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""{"name":"Cue","automationId":"cue","controlType":"Edit","value":""}"""),
            Call("FocusedElementFields", "Cue", "cue", "Edit")));
        Assert.True(JsonNode.DeepEquals(
            JsonNode.Parse("""{"name":"","automationId":"","controlType":"","value":""}"""),
            Call("FocusedElementFields", null, null, null)));
        var bridged = Call("FocusedElement",
            new JsonObject { ["found"] = true, ["automationId"] = "cue", ["name"] = "Cue" }, "text")!;
        Assert.True(bridged["focused"]!.GetValue<bool>());
        Assert.Equal("text", bridged["value"]!.GetValue<string>());
        Assert.Equal("cue", bridged["automationId"]!.GetValue<string>());
    }

    [Fact]
    public void AProvenMatchButNotAMismatchResolvesAnUnreadAncestorIdentity()
    {
        var method = HostContract.GetMethod("AccumulateIdentity", BindingFlags.NonPublic | BindingFlags.Static)!;
        bool? Add(bool? old, int[]? actual, int[]? expected) => (bool?)method.Invoke(null, [old, actual, expected]);
        Assert.Null(Add(false, [4], null));
        Assert.Null(Add(false, null, [4]));
        Assert.Null(Add(null, [6], [4]));
        Assert.False(Add(false, [6], [4]));
        Assert.True(Add(null, [4], [4]));
    }

    [Fact]
    public void AssertResult_NeverPublishesAnUnadmittedActual()
    {
        var expected = new JsonObject { ["found"] = true, ["automationId"] = "cue" };
        var outside = Call("AssertResult", expected, null, false)!;
        Assert.Equal("FAIL", outside["status"]!.GetValue<string>());
        Assert.False(outside["focused"]!.GetValue<bool>());
        Assert.Equal("focus outside selector", outside["reason"]!.GetValue<string>());
        Assert.True(outside.ContainsKey("actual"));
        Assert.Null(outside["actual"]);

        var inside = Call("AssertResult", expected, new JsonObject { ["automationId"] = "cue" }, true)!;
        Assert.Equal("PASS", inside["status"]!.GetValue<string>());
        Assert.Equal("focus matched", inside["reason"]!.GetValue<string>());
        Assert.Equal("cue", inside["actual"]!["automationId"]!.GetValue<string>());
    }

    [Fact]
    public void Bounded_KeepsOnlyReleasedAnswerKeysAndAttachesTheSelector()
    {
        var selector = new JsonObject { ["automation_id"] = "cue" };
        var bounded = Call("Bounded", new JsonObject
        {
            ["status"] = "PASS",
            ["focused"] = true,
            ["window_tree"] = new JsonObject { ["children"] = new JsonArray("leak") },
            ["unexpected"] = "leak",
        }, selector)!;
        Assert.Equal("PASS", bounded["status"]!.GetValue<string>());
        Assert.True(bounded["focused"]!.GetValue<bool>());
        Assert.False(bounded.ContainsKey("window_tree"));
        Assert.False(bounded.ContainsKey("unexpected"));
        Assert.Equal("cue", bounded["selector"]!["automation_id"]!.GetValue<string>());
        Assert.Equal("PASS", Call("Bounded", new JsonObject(), selector)!["status"]!.GetValue<string>());
    }

    [Fact]
    public void SelectorMiss_IsTheReleasedBlockedEnvelopeAndDetectedByItsReason()
    {
        var miss = Call("SelectorMiss", new JsonObject { ["automation_id"] = "gone" },
            "Element not found. Search: automationId='gone'")!;
        Assert.Equal("BLOCKED", miss["status"]!.GetValue<string>());
        Assert.Equal("selector not found", miss["reason"]!.GetValue<string>());
        Assert.Equal("gone", miss["requested"]!["selector"]!["automation_id"]!.GetValue<string>());
        Assert.Equal("automation_id", miss["accepted"]!["selector_keys"]![0]!.GetValue<string>());
        Assert.Equal("BLOCKED", miss["result"]!["status"]!.GetValue<string>());
        Assert.Equal("Element not found. Search: automationId='gone'",
            miss["result"]!["reason"]!.GetValue<string>());
        Assert.True((bool)Method(HostContract, "IsSelectorMiss")
            .Invoke(null, ["Element not found. Search: (no criteria)"])!);
        Assert.False((bool)Method(HostContract, "IsSelectorMiss").Invoke(null, ["focus outside selector"])!);
    }

    [Fact]
    public void ScopeOf_NeverTurnsAnUnreadWitnessIntoAbsence()
    {
        var scopeOf = Method(HostContract, "ScopeOf");
        Assert.Equal("Admitted", Convert.ToString(scopeOf.Invoke(null, new object?[] { true, true }))!);
        Assert.Equal("Absent", Convert.ToString(scopeOf.Invoke(null, new object?[] { false, true }))!);
        Assert.Equal("Absent", Convert.ToString(scopeOf.Invoke(null, new object?[] { true, false }))!);
        Assert.Equal("Undecidable", Convert.ToString(scopeOf.Invoke(null, new object?[] { true, null }))!);
        Assert.Equal("Undecidable", Convert.ToString(scopeOf.Invoke(null, new object?[] { null, true }))!);
        Assert.Equal("Undecidable", Convert.ToString(scopeOf.Invoke(null, new object?[] { null, null }))!);
    }

    [Fact]
    public void FocusMatchRequiresTheWholeRuntimeIdentity()
    {
        var same = Method(HostContract, "MatchesRuntimeIdentity");
        var expected = new[] { 7, 3 };
        Assert.True((bool)same.Invoke(null, new object?[] { new[] { 7, 3 }, expected })!);
        Assert.False((bool)same.Invoke(null, new object?[] { new[] { 7, 3, 4 }, expected })!);
        Assert.False((bool)same.Invoke(null, new object?[] { null, expected })!);
    }

    [Fact]
    public void Catalog_AdvertisesTheReleasedFocusSchemasAndReadAnnotations()
    {
        var released = JsonNode.Parse(File.ReadAllText(Path.Combine(RepositoryLayout.Root,
            "tests", "fixtures", "installed_python_0.23.17", "catalog.json")))!["catalog"]!["tools"]!;
        var listed = (ModelContextProtocol.Protocol.ListToolsResult)Method(ToolCatalog, "LegacyList")
            .Invoke(null, null)!;
        foreach (var name in new[] { "ui_focus", "ui_get_focused_element" })
        {
            var tool = Assert.Single(listed.Tools, entry => entry.Name == name);
            Assert.True(JsonNode.DeepEquals(released[name]!["inputSchema"],
                JsonNode.Parse(tool.InputSchema.GetRawText())), name);
            Assert.Equal(released[name]!["description"]!.GetValue<string>(), tool.Description);
            Assert.True(tool.Annotations!.ReadOnlyHint);
            Assert.False(tool.Annotations.OpenWorldHint ?? true);
        }

        Assert.True(Assert.Single(listed.Tools, tool => tool.Name == "ui_get_focused_element")
            .Annotations!.IdempotentHint);
        Assert.Null(Assert.Single(listed.Tools, tool => tool.Name == "ui_focus").Annotations!.IdempotentHint);
    }

    [Fact]
    public void HostRouting_TreatsBothFocusToolsAsDiscoveryAndGatesTheirArguments()
    {
        var discovery = Method(Registry, "IsLegacyDiscoveryTool");
        foreach (var name in new[] { "ui_focus", "ui_get_focused_element" })
            Assert.True((bool)discovery.Invoke(null, [name])!);
        Assert.False((bool)discovery.Invoke(null, ["ui_set_focus"])!);

        Assert.True(Accepts("ui_get_focused_element", "{}"));
        Assert.False(Accepts("ui_get_focused_element", "{\"action\":\"assert\"}"));
        Assert.True(Accepts("ui_focus", "{\"action\":\"assert\",\"automation_id\":\"cue\"}"));
        Assert.True(Accepts("ui_focus", "{\"action\":\"assert\",\"xpath\":null}"));
        Assert.False(Accepts("ui_focus", "{\"automation_id\":\"cue\"}"));
        Assert.False(Accepts("ui_focus", "{\"action\":7}"));
        Assert.False(Accepts("ui_focus", "{\"action\":\"assert\",\"timeout\":5}"));
        Assert.False(Accepts("ui_focus", "{\"action\":\"assert\",\"fields\":[\"text\"]}"));
    }

    [Fact]
    public void LegacyObservation_AcceptsAFocusReadAndRefusesAForeignTarget()
    {
        var window = new JsonObject { ["hwnd"] = "100", ["runtimeId"] = new JsonArray(1) };
        foreach (var tool in new[] { "ui_focus", "ui_get_focused_element" })
        {
            var request = new JsonObject { ["tool"] = tool };
            var response = new JsonObject
            {
                ["kind"] = "legacy_discovery",
                ["window"] = window.DeepClone(),
                ["data"] = new JsonObject { ["status"] = "PASS" },
            };
            Assert.True(AcceptObservation(response, request));
            response["target"] = new JsonObject
            {
                ["processIdentity"] = "process_4242_start_1",
                ["hwnd"] = "100",
                ["rootRuntimeId"] = new JsonArray(1),
                ["elementRuntimeId"] = new JsonArray(2),
            };
            Assert.False(AcceptObservation(response, request));
        }
    }

    [Fact]
    public void LegacyObservation_AcceptsAnAttestedAlternatePrimaryForAReadOnlyFocusCall()
    {
        foreach (var tool in new[] { "ui_focus", "ui_get_focused_element" })
        {
            var request = new JsonObject { ["tool"] = tool, ["selectedWindow"] = null };
            var response = new JsonObject
            {
                ["kind"] = "legacy_discovery",
                ["window"] = new JsonObject { ["hwnd"] = "205", ["runtimeId"] = new JsonArray(9) },
                ["data"] = new JsonObject { ["status"] = "PASS" },
            };
            // The release resolves an implicit read against its primary window, so a
            // different owned root is a real answer — but only after the host proved it.
            Assert.False(AcceptObservation(response, request));
            Assert.False(AcceptObservation(response, request, attestedOwnedWindow: 206L));
            Assert.True(AcceptObservation(response, request, attestedOwnedWindow: 205L));
            response["window"] = new JsonObject { ["hwnd"] = "100", ["runtimeId"] = new JsonArray(1) };
            Assert.True(AcceptObservation(response, request));
        }
    }

    [Fact]
    public void LegacyObservation_RefusesAnAttestedAlternateRootWithAnActionTarget()
    {
        var request = new JsonObject { ["tool"] = "ui_get_focused_element", ["selectedWindow"] = null };
        var response = new JsonObject
        {
            ["kind"] = "legacy_discovery",
            ["window"] = new JsonObject { ["hwnd"] = "205", ["runtimeId"] = new JsonArray(9) },
            ["data"] = new JsonObject { ["status"] = "PASS" },
            ["target"] = new JsonObject
            {
                ["processIdentity"] = "process_4242_start_1",
                ["hwnd"] = "205",
                ["rootRuntimeId"] = new JsonArray(9),
                ["elementRuntimeId"] = new JsonArray(4),
            },
        };
        Assert.False(AcceptObservation(response, request, attestedOwnedWindow: 205L));
    }

    [Fact]
    public void LegacyObservation_AttestationDoesNotReachAnyOtherTool()
    {
        var response = new JsonObject
        {
            ["kind"] = "legacy_discovery",
            ["window"] = new JsonObject { ["hwnd"] = "205", ["runtimeId"] = new JsonArray(9) },
            ["data"] = new JsonObject { ["count"] = 0 },
        };
        foreach (var tool in new[] { "ui_query", "ui_get_window_tree", "ui_find_element" })
        {
            var request = new JsonObject { ["tool"] = tool, ["selectedWindow"] = null };
            Assert.False(AcceptObservation(response, request, attestedOwnedWindow: 205L));
        }
    }

    [Fact]
    public void AlternateRootClaim_IsReadOnlyForAnImplicitReadOfTheTwoFocusTools()
    {
        JsonObject Answer(string hwnd) => new()
        {
            ["kind"] = "legacy_discovery",
            ["window"] = new JsonObject { ["hwnd"] = hwnd, ["runtimeId"] = new JsonArray(9) },
            ["data"] = new JsonObject { ["status"] = "PASS" },
        };
        foreach (var tool in new[] { "ui_focus", "ui_get_focused_element" })
        {
            // Nothing to ask the operating system about: no window, no handle.
            var windowless = new JsonObject { ["kind"] = "legacy_discovery", ["data"] = new JsonObject() };
            Assert.False(TryAlternateRoot(new JsonObject { ["tool"] = tool }, windowless, out var absent));
            Assert.Equal(0L, absent);
            // The launch window is never an alternate claim.
            Assert.False(TryAlternateRoot(new JsonObject { ["tool"] = tool }, Answer("205"), out _, mainHwnd: 205L));
            // A caller selection is answered as a selection, never as a claim.
            var selected = new JsonObject
            {
                ["tool"] = tool,
                ["selectedWindow"] = new JsonObject { ["hwnd"] = "205", ["runtimeId"] = new JsonArray(9) },
            };
            Assert.False(TryAlternateRoot(selected, Answer("205"), out _));
            // The real claim: a different, well-formed handle for an implicit read.
            Assert.True(TryAlternateRoot(new JsonObject { ["tool"] = tool }, Answer("205"), out var claimed));
            Assert.Equal(205L, claimed);
            // Every other route keeps the launch-window rule.
            Assert.False(TryAlternateRoot(new JsonObject { ["tool"] = "ui_query" }, Answer("205"), out _));
            Assert.False(TryAlternateRoot(new JsonObject { ["tool"] = "ui_get_window_tree" }, Answer("205"), out _));
            // A malformed handle is not a claim either.
            Assert.False(TryAlternateRoot(new JsonObject { ["tool"] = tool }, Answer("0"), out _));
        }
    }

    private static bool TryAlternateRoot(JsonObject request, JsonObject result, out long hwnd, long mainHwnd = 100L)
    {
        object?[] values = [request, result, mainHwnd, 0L];
        var accepted = (bool)Method(DiscoveryContract, "TryReadAlternateRoot").Invoke(null, values)!;
        hwnd = (long)values[3]!;
        return accepted;
    }

    /// <summary>Whether the named route would admit this tool name at all.</summary>
    private static bool AdmitsTool(Type route, string tool)
    {
        var request = Envelope(tool);
        if (route == FallbackDiscovery)
        {
            object?[] values = [request, BoundProcessId, null];
            return (bool)Method(route, "TryReadEnvelope").Invoke(null, values)!;
        }

        return AcceptBridge(request);
    }

    private static JsonObject Envelope(string tool) => new()
    {
        ["operation"] = "legacy_discovery",
        ["processId"] = BoundProcessId,
        ["processIdentity"] = "process_4242_start_1",
        ["hwnd"] = 100L,
        ["tool"] = tool,
        ["arguments"] = new JsonObject(),
        ["selectedWindow"] = null,
    };

    private static bool AcceptBridge(JsonObject request)
    {
        object?[] values = [request, BoundProcessId, null];
        return (bool)BridgeCommandType.Value
            .GetMethod("TryParseEnvelope", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, values)!;
    }

    private static bool AcceptObservation(JsonObject response, JsonObject request, long? attestedOwnedWindow = null) =>
        (bool)Method(DiscoveryContract, "IsLegacyObservation")
            .Invoke(null, [response, request, "process_4242_start_1", 100L, attestedOwnedWindow])!;

    private static bool FitsFocusArguments(JsonObject arguments) =>
        (bool)Method(HostContract, "FitsFocusArguments").Invoke(null, [arguments])!;

    private static bool Accepts(string name, string json)
    {
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(json)!;
        return (bool)Method(Registry, "ValidLegacyWpfArguments").Invoke(null, [name, arguments])!;
    }

    /// <summary>Invokes a contract method by name with the supplied arguments.</summary>
    private static JsonObject? Call(string name, params object?[] arguments) =>
        (JsonObject?)Method(HostContract, name).Invoke(null, arguments);

    private static MethodInfo Method(Type type, string name) =>
        type.GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)
        ?? throw new InvalidOperationException($"{type.Name}.{name} is missing.");

    private static object? Field(Type type, string name) =>
        type.GetField(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)!
            .GetValue(null);

    /// <summary>A private static member of the bridge's released focus command.</summary>
    private static MethodInfo? BridgeField(string typeName, string member) =>
        BridgeAssembly.Value.GetType("FlaUIBridge.Commands." + typeName, throwOnError: true)!
            .GetMethod(member, BindingFlags.NonPublic | BindingFlags.Static);

    private static Type LoadBridgeCommandType()
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent?.Name
            ?? throw new InvalidOperationException("Test output configuration is absent.");
        var bridgeDirectory = Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows");
        var assemblyPath = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ?? new[]
            {
                Path.Combine(bridgeDirectory, "win-x64", "FlaUIBridge.dll"),
                Path.Combine(bridgeDirectory, "FlaUIBridge.dll"),
            }
            .FirstOrDefault(File.Exists)
            ?? throw new InvalidOperationException($"Built candidate FlaUI bridge assembly is absent beneath {bridgeDirectory}.");
        return Assembly.LoadFrom(assemblyPath)
            .GetType("FlaUIBridge.Commands.NativeUiLegacyDiscoveryCommand", throwOnError: true)!;
    }
}
