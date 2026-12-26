using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

/// <summary>
/// Model checks for the read-only legacy discovery contract. Every member under
/// test is pure argument/window bookkeeping, so no UI Automation provider, window
/// or helper process is opened.
/// </summary>
public sealed class LegacyDiscoveryEnvelopeTests
{
    private const int BoundProcessId = 4242;

    private static readonly Type CommandType = LoadCommandType();
    private static readonly Assembly BridgeAssembly = CommandType.Assembly;
    private static readonly Type ResponseJson = BridgeAssembly.GetType(
        "FlaUIBridge.Commands.DiscoveryResponseJson", throwOnError: true)!;

    [Theory]
    [InlineData("2147483648")]
    [InlineData("-2147483649")]
    public void GenericQueryPreservesTheReleasedInt32ConversionError(string wireValue)
    {
        var page = BridgeAssembly.GetType("FlaUIBridge.Commands.SnapshotCommands", true)!
            .GetMethod("QueryPageSize", BindingFlags.Static | BindingFlags.NonPublic)!
            .CreateDelegate<Func<JsonNode?, int>>();
        var failure = Assert.Throws<FormatException>(() => page(JsonNode.Parse(wireValue)));
        Assert.Equal(new FormatException().Message, failure.Message);
        Assert.Equal(20, page(JsonNode.Parse("2147483647")));
        Assert.Equal(1, page(JsonNode.Parse("-2147483648")));
        Assert.Equal(20, page(null));
    }

    [Fact]
    public void Envelope_AcceptsExactClosedShapeForEveryReleasedTool()
    {
        foreach (var tool in new[] { "ui_get_window_tree", "ui_switch_window", "ui_find_element", "ui_query" })
        {
            var request = Envelope(tool, new JsonObject(), selectedWindow: null);
            Assert.True(AcceptFor(tool)(request));
        }
    }

    [Fact]
    public void Envelope_RejectsUnknownPropertyWrongProcessAndMissingArguments()
    {
        var extra = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") }, null);
        extra["unexpected"] = 1;
        Assert.False(Accept(extra));

        var wrongProcess = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") }, null);
        wrongProcess["processId"] = BoundProcessId + 1;
        Assert.False(Accept(wrongProcess));

        var noArguments = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") }, null);
        noArguments.Remove("arguments");
        Assert.False(Accept(noArguments));

        var unknownTool = Envelope("ui_click", new JsonObject { ["automation_id"] = "x" }, null);
        Assert.False(Accept(unknownTool));

        var nonNumericHwnd = Envelope("ui_get_window_tree", new JsonObject(), null);
        nonNumericHwnd["hwnd"] = "100";
        Assert.False(Accept(nonNumericHwnd));
    }

    [Fact]
    public void Envelope_RejectsMalformedSelectedWindow()
    {
        var runtimeIdMissing = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") },
            new JsonObject { ["hwnd"] = "101" });
        Assert.False(Accept(runtimeIdMissing));
        var arrayRoot = Envelope("ui_query", new JsonObject(), null);
        arrayRoot["selectedWindow"] = new JsonArray();
        Assert.False(Accept(arrayRoot));

        var emptyRuntimeId = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") },
            new JsonObject { ["hwnd"] = "101", ["runtimeId"] = new JsonArray() });
        Assert.False(Accept(emptyRuntimeId));

        var negativeHandle = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") },
            new JsonObject { ["hwnd"] = "-1", ["runtimeId"] = new JsonArray(7) });
        Assert.False(Accept(negativeHandle));

        var wellFormed = Envelope("ui_query", new JsonObject { ["fields"] = new JsonArray("name") },
            new JsonObject { ["hwnd"] = "101", ["runtimeId"] = new JsonArray(7) });
        Assert.True(Accept(wellFormed));
    }

    [Theory]
    [InlineData("0")]
    [InlineData("-5")]
    [InlineData("loud")]
    [InlineData("0000000000000000000000000000000000000000")]
    public void WindowIdentity_RejectsHandlesThatAreNotPositiveDecimalStrings(string hwnd)
    {
        var window = new JsonObject { ["hwnd"] = hwnd, ["runtimeId"] = new JsonArray(1) };
        Assert.False(ReadWindow(window));
    }

    [Fact]
    public void WindowIdentity_RejectsUnknownFieldsAndUnreadableRuntimeIds()
    {
        Assert.False(ReadWindow(new JsonObject
        {
            ["hwnd"] = "100",
            ["runtimeId"] = new JsonArray(1),
            ["name"] = "extra",
        }));
        Assert.False(ReadWindow(new JsonObject
        {
            ["hwnd"] = "100",
            ["runtimeId"] = new JsonArray("one"),
        }));
        Assert.False(ReadWindow(new JsonObject
        {
            ["hwnd"] = "100",
            ["runtimeId"] = new JsonArray(Enumerable.Range(1, 65).Select(value => (JsonNode)value).ToArray()),
        }));
        Assert.True(ReadWindow(new JsonObject { ["hwnd"] = "100", ["runtimeId"] = new JsonArray(1) }));
    }

    [Fact]
    public void SwitchSelection_PrefersAutomationIdAndRefusesDuplicatesInsteadOfChoosing()
    {
        var windows = new (string AutomationId, string Name)[]
        {
            ("main", "Main App"),
            ("dialog", "Create collection"),
            ("dialog", "Other dialog"),
        };

        Assert.Equal(0, SelectUniqueWindow(windows, "main", null));
        Assert.Equal(0, SelectUniqueWindow(windows, "main", "Create collection"));
        Assert.Equal(1, SelectUniqueWindow(windows, null, "Create collection"));
        Assert.Equal(-2, SelectUniqueWindow(windows, "dialog", null));
        Assert.Equal(-1, SelectUniqueWindow(windows, null, "Missing dialog"));
        Assert.Equal(-1, SelectUniqueWindow(windows, "absent", "Missing dialog"));
    }

    [Fact]
    public void TreeLimits_KeepReleasedDefaultsAndBounds()
    {
        Assert.True(TreeLimits(new JsonObject(), 3, 50));
        Assert.True(TreeLimits(new JsonObject { ["max_depth"] = 0, ["max_children"] = 1 }, 0, 1));
        Assert.True(TreeLimits(new JsonObject { ["max_depth"] = 32, ["max_children"] = 256 }, 32, 256));
        Assert.False(TreeLimits(new JsonObject { ["max_depth"] = 33 }, 3, 50));
        Assert.False(TreeLimits(new JsonObject { ["max_children"] = 0 }, 3, 50));
        Assert.False(TreeLimits(new JsonObject { ["max_children"] = 257 }, 3, 50));
        Assert.False(TreeLimits(new JsonObject { ["max_depth"] = 3.5f }, 3, 50));
        Assert.False(TreeLimits(new JsonObject { ["depth"] = 3 }, 3, 50));
    }

    [Fact]
    public void WindowSelector_RequiresOneNonblankCriterionOfAtMostTheSelectorLimit()
    {
        Assert.False(WindowSelector(new JsonObject(), out _, out _));
        Assert.False(WindowSelector(new JsonObject { ["automation_id"] = "  " }, out _, out _));
        Assert.False(WindowSelector(new JsonObject { ["automation_id"] = new string('a', 257) }, out _, out _));
        Assert.False(WindowSelector(new JsonObject { ["title"] = "Main" }, out _, out _));
        Assert.True(WindowSelector(new JsonObject { ["name"] = new string('a', 256) }, out _, out _));
        Assert.True(WindowSelector(new JsonObject { ["automation_id"] = "main", ["name"] = "Main App" },
            out var automationId, out var name));
        Assert.Equal("main", automationId);
        Assert.Equal("Main App", name);
    }

    [Fact]
    public void ElementArguments_MapReleasedSnakeCaseIntoTheSelectorAndKeepXPathSeparate()
    {
        var ok = ElementArguments(new JsonObject
        {
            ["automation_id"] = "saveButton",
            ["control_type"] = "Button",
            ["root_id"] = "panel",
            ["fields"] = new JsonArray("name", "controlType"),
            ["max_results"] = 5,
        }, out var selector, out var rootId, out var xpath, out var fields, out var maxResults);
        Assert.True(ok);
        Assert.Equal("saveButton", selector["automationId"]!.GetValue<string>());
        Assert.Equal("Button", selector["controlType"]!.GetValue<string>());
        Assert.Null(selector["automation_id"]);
        Assert.Equal("panel", rootId);
        Assert.Null(xpath);
        Assert.Equal(2, fields!.Count);
        Assert.Equal(5, maxResults);

        Assert.True(ElementArguments(new JsonObject { ["xpath"] = "//Button" },
            out var xpathOnly, out _, out var expression, out _, out _));
        Assert.Null(xpathOnly["automationId"]);
        Assert.Equal("//Button", expression);

        Assert.False(ElementArguments(new JsonObject { ["automationId"] = "saveButton" },
            out _, out _, out _, out _, out _));

        Assert.False(ElementArguments(new JsonObject { ["automation_id"] = new string('a', 257) },
            out _, out _, out _, out _, out _));
        Assert.True(ElementArguments(new JsonObject { ["max_results"] = 21 }, out _, out _, out _, out _, out var tooLarge));
        Assert.Equal(20, tooLarge);
        Assert.True(ElementArguments(new JsonObject { ["max_results"] = 0 }, out _, out _, out _, out _, out var tooSmall));
        Assert.Equal(1, tooSmall);
        Assert.False(ElementArguments(new JsonObject { ["max_results"] = "5" }, out _, out _, out _, out _, out _));
        Assert.False(ElementArguments(new JsonObject { ["unknown"] = 1 }, out _, out _, out _, out _, out _));
        Assert.False(ElementArguments(new JsonObject { ["xpath"] = "" }, out _, out _, out _, out _, out _));
    }

    [Fact]
    public void FindSelector_ReadsEachCriterionWithoutInventingOne()
    {
        Assert.Null(AutomationIdOf(new JsonObject()));
        Assert.Equal("saveButton", AutomationIdOf(new JsonObject { ["automationId"] = "saveButton" }));
        Assert.Null(AutomationIdOf(new JsonObject { ["automationId"] = 5 }));

        Assert.Null(NameOf(new JsonObject()));
        Assert.Equal("Save", NameOf(new JsonObject { ["name"] = "Save" }));

        Assert.Null(ControlTypeOf(new JsonObject()));
        Assert.Equal("Button", ControlTypeOf(new JsonObject { ["controlType"] = "Button" }));
        Assert.Equal("Button", ControlTypeOf(new JsonObject { ["controlType"] = "button" }));
        Assert.Throws<TargetInvocationException>(() => ControlTypeOf(new JsonObject { ["controlType"] = "Nope" }));
    }

    [Fact]
    public void FindSelector_AndsEveryOrdinaryCriterionInsteadOfPickingOne()
    {
        // The released find_element builds one AndCondition; a value that cannot be
        // satisfied must never be dropped in favour of an earlier criterion.
        var original = JsonObject.Parse("""
            {"automation_id":"saveButton","name":"Save","control_type":"Button"}
            """)!.AsObject();
        Assert.True(ElementArguments(original, out var selector, out _, out _, out _, out _));
        Assert.Equal(3, selector.Count);
        Assert.Equal("saveButton", AutomationIdOf(selector));
        Assert.Equal("Save", NameOf(selector));
        Assert.Equal("Button", ControlTypeOf(selector));

        // XPath stays out of the ordinary selector, so it cannot be ANDed by mistake.
        Assert.True(ElementArguments(new JsonObject { ["xpath"] = "//Button", ["name"] = "Save" },
            out var mixed, out _, out var xpath, out _, out _));
        Assert.Equal("Save", NameOf(mixed));
        Assert.Equal("//Button", xpath);
    }

    [Theory]
    [InlineData(1)]
    [InlineData(3)]
    [InlineData(32)]
    public void AdvertisedTreeDepthSurvivesBothPrivateEnvelopeEncodings(int maxDepth)
    {
        var tree = Tree(maxDepth);
        var response = new JsonObject
        {
            ["kind"] = "legacy_discovery",
            ["window"] = new JsonObject { ["hwnd"] = "100", ["runtimeId"] = new JsonArray(1) },
            ["data"] = tree.DeepClone(),
        };

        // The bridge writes an anonymous observation wrapper; the helper writes a
        // JsonObject. Both go through the shared bounded response serializer.
        var bridgeFrame = Encode(new { nonce = new string('a', 64), correlationId = new string('b', 32), response = response.DeepClone() });
        var helperFrame = Encode(new JsonObject
        {
            ["nonce"] = new string('a', 64),
            ["correlationId"] = new string('b', 32),
            ["response"] = response.DeepClone(),
        });

        foreach (var payload in new[] { bridgeFrame, helperFrame })
        {
            var envelope = Assert.IsType<JsonObject>(Parse(payload));
            Assert.Equal(3, envelope.Count);
            var carried = Assert.IsType<JsonObject>(envelope["response"]);
            Assert.Equal("legacy_discovery", carried["kind"]!.GetValue<string>());
            Assert.Equal(maxDepth + 1, TreeLevels(Assert.IsType<JsonObject>(carried["data"])));
            Assert.True(payload.Length <= 262_144);
        }
    }

    [Fact]
    public void TheAdvertisedTreeDepthExceedsTheDefaultSerializerDepth()
    {
        // The defect this covers: a tree at the advertised bound nests past the default
        // depth of 64, so a serializer left at that default refuses the whole observation.
        var tree = Tree(32);
        Assert.True(NestingDepth(tree) > 64);
        Assert.Throws<JsonException>(() => JsonSerializer.Serialize(tree));
    }

    [Fact]
    public void ThePublicLegacyTreeResultIsOneTextEnvelopeAndNoStructuredContent()
    {
        var text = EncodeTreeText(Tree(32));
        var parsed = Assert.IsType<JsonObject>(JsonNode.Parse(text, documentOptions: new JsonDocumentOptions { MaxDepth = 96 }));
        Assert.Equal("stopped", parsed["state"]!.GetValue<string>());
        Assert.NotEmpty(Assert.IsType<JsonArray>(parsed["next_actions"]));
        Assert.False(string.IsNullOrWhiteSpace(parsed["message"]!.GetValue<string>()));
        Assert.Equal(33, TreeLevels(Assert.IsType<JsonObject>(parsed["data"])));

        var shallow = Assert.IsType<JsonObject>(JsonNode.Parse(EncodeTreeText(Tree(1)),
            documentOptions: new JsonDocumentOptions { MaxDepth = 96 }));
        Assert.Equal(2, TreeLevels(Assert.IsType<JsonObject>(shallow["data"])));
    }

    [Fact]
    public void TheProductionLegacyTreeResultCarriesTheTreeThroughTheSdkSerializer()
    {
        var host = AssemblyLoadContext.Default.LoadFromAssemblyPath(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var registry = host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;
        var build = registry.GetMethod("LegacyTreeResponse", BindingFlags.NonPublic | BindingFlags.Static)
            ?? throw new InvalidOperationException("Program.LegacyTreeResponse is missing.");

        var result = build.Invoke(null, [Tree(32), "stopped"])!;
        var content = Assert.IsAssignableFrom<IList<ModelContextProtocol.Protocol.ContentBlock>>(
            result.GetType().GetProperty("Content")!.GetValue(result));
        var block = Assert.IsType<ModelContextProtocol.Protocol.TextContentBlock>(Assert.Single(content));
        Assert.Null(result.GetType().GetProperty("StructuredContent")!.GetValue(result));

        // The SDK's own shared serializer must carry this frame: a text block holding the
        // complete envelope stays shallow, which is why the depth bound stays inside the
        // private transports and the text.
        var frame = JsonSerializer.SerializeToNode(result, ModelContextProtocol.McpJsonUtilities.DefaultOptions)!;
        var text = frame["content"]![0]!["text"]!.GetValue<string>();
        var parsed = Assert.IsType<JsonObject>(JsonNode.Parse(text, documentOptions: new JsonDocumentOptions { MaxDepth = 96 }));
        Assert.Equal(33, TreeLevels(Assert.IsType<JsonObject>(parsed["data"])));
        Assert.False(frame.AsObject().ContainsKey("structuredContent"));
    }

    /// <summary>
    /// The released public envelope for a legacy tree: one text block carrying the complete
    /// data envelope. Built through the production serializer and the same field set.
    /// </summary>
    private static string EncodeTreeText(JsonObject data) =>
        (string)ResponseJson.GetMethods(BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)
            .Single(method => method.Name == "Serialize" && method.IsGenericMethodDefinition)
            .MakeGenericMethod(typeof(object))
            .Invoke(null, [new
            {
                state = "stopped",
                next_actions = new[] { "get_debug_state", "stop_debug" },
                message = "A debuggee thread is stopped; UI may be unresponsive.",
                data,
            }])!;

    private static byte[] Encode(object value) =>
        (byte[])ResponseJson.GetMethods(BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)
            .Single(method => method.Name == "SerializeToUtf8Bytes" && method.IsGenericMethodDefinition)
            .MakeGenericMethod(value.GetType())
            .Invoke(null, [value])!;

    private static JsonNode Parse(byte[] payload) =>
        (JsonNode)ResponseJson.GetMethod("Parse", BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)!
            .Invoke(null, [payload])!;

    /// <summary>An ordinary bounded tree: exactly one child per level.</summary>
    private static JsonObject Tree(int maxDepth)
    {
        var root = Node(0);
        var current = root;
        for (var depth = 1; depth <= maxDepth; depth++)
        {
            var child = Node(depth);
            current["children"] = new JsonArray(child);
            current = child;
        }

        current["children"] = new JsonArray();
        return root;

        static JsonObject Node(int depth) => new()
        {
            ["found"] = true,
            ["automationId"] = $"node{depth}",
            ["name"] = $"Node {depth}",
            ["controlType"] = "Pane",
            ["className"] = "Class",
            ["rect"] = new JsonObject { ["x"] = 0, ["y"] = 0, ["width"] = 10, ["height"] = 10 },
        };
    }

    /// <summary>Tree levels carried by a node, counting the node itself.</summary>
    private static int TreeLevels(JsonObject node) =>
        node["children"] is JsonArray { Count: > 0 } children && children[0] is JsonObject child
            ? 1 + TreeLevels(child) : 1;

    private static int NestingDepth(JsonNode node) => node switch
    {
        JsonObject value => value.Count == 0 ? 1 : 1 + value.Max(pair => pair.Value is null ? 0 : NestingDepth(pair.Value)),
        JsonArray value => value.Count == 0 ? 1 : 1 + value.Max(item => item is null ? 0 : NestingDepth(item)),
        _ => 1,
    };

    private static string? AutomationIdOf(JsonObject selector) =>
        (string?)CommandType
            .GetMethod("AutomationIdOf", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [selector]);

    private static string? NameOf(JsonObject selector) =>
        (string?)CommandType
            .GetMethod("NameOf", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [selector]);

    private static string? ControlTypeOf(JsonObject selector) =>
        CommandType
            .GetMethod("ControlTypeOf", BindingFlags.NonPublic | BindingFlags.Static, [typeof(JsonObject)])!
            .Invoke(null, [selector])
            ?.ToString();

    private static JsonObject Envelope(string tool, JsonObject arguments, JsonObject? selectedWindow) => new()
    {
        ["operation"] = "legacy_discovery",
        ["processId"] = BoundProcessId,
        ["processIdentity"] = "process_4242_start_1",
        ["hwnd"] = 100L,
        ["tool"] = tool,
        ["arguments"] = arguments,
        ["selectedWindow"] = selectedWindow?.DeepClone(),
    };

    private static bool Accept(JsonObject request) =>
        (bool)CommandType
            .GetMethod("TryParseEnvelope", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [request, BoundProcessId, null])!;

    private static Func<JsonObject, bool> AcceptFor(string tool) => request =>
    {
        Assert.True(Accept(request));
        var envelope = Decode(request);
        Assert.Equal(tool, envelope.GetType().GetProperty("Tool")!.GetValue(envelope));
        return true;
    };

    private static object Decode(JsonObject request)
    {
        var arguments = new object?[] { request, BoundProcessId, null };
        Assert.True((bool)CommandType
            .GetMethod("TryParseEnvelope", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, arguments)!);
        return arguments[2]!;
    }

    private static bool ReadWindow(JsonObject window)
    {
        object?[] arguments = [window, null, null, null];
        var read = (bool)CommandType
            .GetMethod("TryReadWindowIdentity", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, arguments)!;
        return read;
    }

    private static int SelectUniqueWindow((string AutomationId, string Name)[] windows, string? automationId, string? name) =>
        (int)CommandType
            .GetMethod("SelectUniqueWindow", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [windows, automationId, name])!;

    private static bool TreeLimits(JsonObject arguments, int expectedDepth, int expectedChildren)
    {
        object?[] values = [arguments, null, null];
        var read = (bool)CommandType
            .GetMethod("TryReadTreeLimits", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, values)!;
        if (read)
        {
            Assert.Equal(expectedDepth, (int)values[1]!);
            Assert.Equal(expectedChildren, (int)values[2]!);
        }

        return read;
    }

    private static bool WindowSelector(JsonObject arguments, out string? automationId, out string? name)
    {
        object?[] values = [arguments, null, null];
        var read = (bool)CommandType
            .GetMethod("TryReadWindowSelector", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, values)!;
        automationId = values[1] as string;
        name = values[2] as string;
        return read;
    }

    private static bool ElementArguments(
        JsonObject arguments,
        out JsonObject selector,
        out string? rootId,
        out string? xpath,
        out JsonArray? fields,
        out int maxResults)
    {
        object?[] values = [arguments, null, null, null, null, null];
        var read = (bool)CommandType
            .GetMethod("TryReadElementArguments", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, values)!;
        selector = values[1] as JsonObject ?? new JsonObject();
        rootId = values[2] as string;
        xpath = values[3] as string;
        fields = values[4] as JsonArray;
        maxResults = values[5] as int? ?? 0;
        return read;
    }

    private static Type LoadCommandType()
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
