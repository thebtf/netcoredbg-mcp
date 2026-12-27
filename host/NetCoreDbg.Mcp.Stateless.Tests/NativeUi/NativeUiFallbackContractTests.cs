using System.Linq.Expressions;
using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// Payload contract of the packaged fallback. These are the pieces that decide what an
/// operator or a client sees, so they are pinned here rather than only at run time:
/// envelope strictness, released payload text, tree bounds, find selectors, and the
/// guarantee that a fallback read never supplies an action target.
/// </summary>
public sealed class NativeUiFallbackContractTests
{
    private const string AssemblyName = "NetCoreDbg.Mcp.Stateless";

    private static Type Contract
    {
        get
        {
            var path = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
                Path.Combine("host", AssemblyName), AssemblyName);
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
            return assembly.GetType(AssemblyName + ".NativeUi.NativeUiFallbackDiscovery", throwOnError: true)!;
        }
    }

    private static MethodInfo Method(string name) =>
        Contract.GetMethod(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)
        ?? throw new InvalidOperationException($"NativeUiFallbackDiscovery.{name} is missing.");

    private static object? Field(string name) =>
        Contract.GetField(name, BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Public)!
            .GetRawConstantValue();

    /// <summary>Return value of a contract method.</summary>
    private static object? Result(string name, params object?[] arguments) => Method(name).Invoke(null, arguments);

    /// <summary>Reflection writes back <c>out</c> values into the argument array, so callers read them from there.</summary>
    private static object?[] Call(string name, params object?[] arguments)
    {
        var values = arguments.ToArray();
        Method(name).Invoke(null, values);
        return values;
    }

    private static JsonObject Window(string hwnd, params int[] runtimeId)
    {
        var ids = new JsonArray();
        foreach (var value in runtimeId)
            ids.Add(value);
        return new JsonObject { ["hwnd"] = hwnd, ["runtimeId"] = ids };
    }

    private static JsonObject Request(string tool = "ui_find_element", JsonObject? arguments = null,
        int processId = 4242, string identity = "process_4242_start_133", long hwnd = 100, JsonObject? selected = null)
        => new()
        {
            ["operation"] = "legacy_discovery",
            ["processId"] = processId,
            ["processIdentity"] = identity,
            ["hwnd"] = hwnd,
            ["tool"] = tool,
            ["arguments"] = arguments ?? new JsonObject { ["automation_id"] = "ScopedMarker" },
            ["selectedWindow"] = selected,
        };

    private static bool TryReadEnvelope(JsonObject request)
    {
        var values = new object?[] { request, 4242, null };
        return (bool)Method("TryReadEnvelope").Invoke(null, values)!;
    }

    private static (bool Accepted, int Depth, int Children) TreeLimits(JsonObject arguments)
    {
        var values = new object?[] { arguments, 0, 0 };
        var accepted = (bool)Method("TryReadTreeLimits").Invoke(null, values)!;
        return (accepted, (int)values[1]!, (int)values[2]!);
    }

    private static (bool Accepted, JsonObject Selector, string? RootId, string? XPath, JsonArray? Fields, int MaxResults)
        ElementArguments(JsonObject arguments)
    {
        var values = new object?[] { arguments, null, null, null, null, 0 };
        var accepted = (bool)Method("TryReadElementArguments").Invoke(null, values)!;
        return (accepted, (JsonObject?)values[1] ?? new JsonObject(), (string?)values[2], (string?)values[3],
            (JsonArray?)values[4], (int)values[5]!);
    }

    [Theory]
    [InlineData("true", "true", "Completed")]
    [InlineData("false", "false", "Completed")]
    [InlineData("null", "true", "Refused")]
    [InlineData("true", "1", "Refused")]
    public void SmokeFallbackFindPreservesObservedFlags(string visible, string enabled, string delivery)
    {
        var registry = Contract.Assembly.GetType(AssemblyName + ".Program+DebugSessionRegistry", throwOnError: true)!;
        var find = registry.GetMethod("SmokeFallbackFind", BindingFlags.NonPublic | BindingFlags.Static)!;
        var row = new JsonObject
        {
            ["automationId"] = "control", ["controlType"] = "Button", ["rectangle"] = new JsonObject(),
            ["isVisible"] = JsonNode.Parse(visible), ["isEnabled"] = JsonNode.Parse(enabled),
        };
        var reply = find.Invoke(null, [row])!;
        Assert.Equal(delivery, reply.GetType().GetProperty("Delivery")!.GetValue(reply)!.ToString());
        if (delivery == "Completed")
        {
            Assert.True((bool?)row["found"]);
            Assert.Equal(visible, row["isVisible"]!.ToJsonString());
            Assert.Equal(enabled, row["isEnabled"]!.ToJsonString());
        }
        else Assert.False(row.ContainsKey("found"));
        var missing = new JsonObject { ["found"] = false };
        var miss = find.Invoke(null, [missing])!;
        Assert.Equal("Completed", miss.GetType().GetProperty("Delivery")!.GetValue(miss)!.ToString());
        Assert.False((bool?)missing["found"]);
    }

    [Theory]
    [InlineData(true, "[42,7]", true)]
    [InlineData(false, null, true)]
    [InlineData(false, "[42,7]", false)]
    [InlineData(true, null, false)]
    [InlineData(true, "[]", false)]
    [InlineData(true, "[42,\"7\"]", false)]
    public void SmokeReceiptPreservesThePinnedReaderWithoutExposingItsIdentity(bool pin, string? runtime, bool accepted)
    {
        var registry = Contract.Assembly.GetType(AssemblyName + ".Program+DebugSessionRegistry", throwOnError: true)!;
        var data = new JsonObject { ["text"] = "receipt", ["source"] = "ValuePattern" };
        if (runtime is not null) data["receiptRuntimeId"] = JsonNode.Parse(runtime);
        var reply = registry.GetMethod("SmokeFieldReply", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, ["text_extract", data, pin])!;
        var delivery = reply.GetType().GetProperty("Delivery")!.GetValue(reply);
        Assert.Equal(accepted ? "Completed" : "Refused", delivery!.ToString());
        var observed = reply.GetType().GetProperty("Data")!.GetValue(reply);
        var recipient = reply.GetType().GetProperty("Recipient")!.GetValue(reply);
        if (!accepted)
        {
            Assert.Null(observed);
            Assert.Null(recipient);
            return;
        }
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"text":"receipt","source":"ValuePattern"}"""), (JsonObject?)observed));
        Assert.True(JsonNode.DeepEquals(pin ? JsonNode.Parse("[42,7]") : null, (JsonNode?)recipient));
    }

    [Theory]
    [InlineData("SmokeActionReply", "succeeded", "result")]
    [InlineData("SmokeControlReply", "complete", "data")]
    public void SmokeReceiptKeepsTheOriginalProviderResult(string route, string status, string payloadKey)
    {
        var registry = Contract.Assembly.GetType(AssemblyName + ".Program+DebugSessionRegistry", throwOnError: true)!;
        var payload = new JsonObject { ["automationId"] = "PatternInvoke", ["invoked"] = true };
        var envelope = new JsonObject { ["status"] = status, [payloadKey] = payload };
        var reply = registry.GetMethod(route, BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [envelope, (Func<bool>)(() => true), (Func<JsonObject, bool>)(data => (bool?)data["invoked"] == true)])!;
        var observed = (JsonObject)reply.GetType().GetProperty("Data")!.GetValue(reply)!;
        var receipt = new JsonObject { ["result"] = observed };

        Assert.Equal("PatternInvoke", (string?)receipt["result"]?["automationId"]);
        Assert.Equal(true, (bool?)receipt["result"]?["invoked"]);

    }

    [Fact]
    public void AStrictEnvelopeIsAcceptedAndExtraPropertiesAreRefused()
    {
        Assert.True(TryReadEnvelope(Request()));
        var extra = Request();
        extra["target"] = new JsonObject();
        Assert.False(TryReadEnvelope(extra));
        Assert.False(TryReadEnvelope(Request(tool: "ui_invoke")));
        Assert.False(TryReadEnvelope(Request(processId: 999)));
        Assert.False(TryReadEnvelope(Request(hwnd: 0)));
        Assert.False(TryReadEnvelope(Request(identity: "process_4242_start_0")));
        var wrongArguments = Request();
        wrongArguments["arguments"] = new JsonArray();
        Assert.False(TryReadEnvelope(wrongArguments));
    }

    [Fact]
    public void AForeignOrMalformedSelectedWindowIsRefused()
    {
        Assert.True(TryReadEnvelope(Request(selected: Window("100", 1))));
        Assert.False(TryReadEnvelope(Request(selected: new JsonObject { ["hwnd"] = "100" })));
        Assert.False(TryReadEnvelope(Request(selected: Window("100"))));
        Assert.False(TryReadEnvelope(Request(selected: new JsonObject
        {
            ["hwnd"] = "100",
            ["runtimeId"] = new JsonArray(1),
            ["extra"] = 1,
        })));
    }

    [Fact]
    public void RetainedSelectionMustStillMatchTheBoundHandleAndRuntimeIdentity()
    {
        Assert.True((bool)Result("SelectedWindowHolds", Window("100", 1, 2), 100L, new[] { 1, 2 })!);
        Assert.False((bool)Result("SelectedWindowHolds", Window("101", 1, 2), 100L, new[] { 1, 2 })!);
        Assert.False((bool)Result("SelectedWindowHolds", Window("100", 1, 3), 100L, new[] { 1, 2 })!);
        Assert.True((bool)Result("SelectedWindowHolds", null, 100L, new[] { 1, 2 })!);
    }

    [Fact]
    public void TreeBoundsMatchTheReleasedArgumentRanges()
    {
        Assert.Equal((true, 3, 50), TreeLimits(new JsonObject()));
        Assert.Equal((true, 0, 1), TreeLimits(new JsonObject { ["max_depth"] = 0, ["max_children"] = 1 }));
        Assert.False(TreeLimits(new JsonObject { ["max_depth"] = 33 }).Accepted);
        Assert.False(TreeLimits(new JsonObject { ["max_children"] = 0 }).Accepted);
        Assert.False(TreeLimits(new JsonObject { ["max_children"] = 257 }).Accepted);
        Assert.False(TreeLimits(new JsonObject { ["depth"] = 1 }).Accepted);
    }

    [Fact]
    public void ElementArgumentsKeepCombinedCriteriaAndRejectUnknownKeys()
    {
        var combined = ElementArguments(new JsonObject
        {
            ["automation_id"] = "ScopedMarker",
            ["name"] = "Marker",
            ["control_type"] = "Text",
            ["root_id"] = "ScopedRoot",
            ["max_results"] = 5,
        });
        Assert.True(combined.Accepted);
        Assert.Equal("ScopedMarker", (string)combined.Selector["automationId"]!);
        Assert.Equal("Marker", (string)combined.Selector["name"]!);
        Assert.Equal("Text", (string)combined.Selector["controlType"]!);
        Assert.Equal("ScopedRoot", combined.RootId);
        Assert.Equal(5, combined.MaxResults);

        Assert.False(ElementArguments(new JsonObject { ["auto_id"] = "ScopedMarker" }).Accepted);
        Assert.False(ElementArguments(new JsonObject { ["automation_id"] = "  " }).Accepted);
        var emptyFields = ElementArguments(new JsonObject { ["fields"] = new JsonArray() });
        Assert.True(emptyFields.Accepted);
        Assert.Empty(emptyFields.Fields!);
        Assert.False(ElementArguments(new JsonObject { ["fields"] = new JsonArray(1) }).Accepted);
    }

    [Theory]
    [InlineData(-1, 1)]
    [InlineData(0, 1)]
    [InlineData(1, 1)]
    [InlineData(21, 20)]
    public void OutOfRangeQueryLimitsAreClampedInsteadOfRefusingTheQuery(int requested, int expected)
    {
        var query = ElementArguments(new JsonObject { ["fields"] = new JsonArray("text"), ["max_results"] = requested });
        Assert.True(query.Accepted);
        Assert.Equal(expected, query.MaxResults);
    }

    [Fact]
    public void RefusalsCarryTheReleasedBackendText()
    {
        Assert.Equal(
            "XPath search requires FlaUI backend. Install FlaUIBridge.exe or use automationId/name/controlType search instead.",
            (string)Field("XPathUnavailableReason")!);
        Assert.Equal(
            "switch_window requires the FlaUI bridge backend. The pywinauto backend does not support multi-window retargeting.",
            (string)Field("SwitchUnavailableReason")!);
        Assert.Equal(
            "FlaUI bridge required for focused UI evidence. The pywinauto backend cannot provide bounded field proof.",
            (string)Field("QueryUnavailableReason")!);
        Assert.Equal("At least one search criterion must be provided", (string)Field("EmptyCriteriaReason")!);
    }

    [Fact]
    public void CriteriaTextNamesTheReleasedPywinautoCriteriaKeys()
    {
        Assert.Equal("{'auto_id': 'ScopedRoot'}", (string)Result("CriteriaText", "ScopedRoot", null, null)!);
        Assert.Equal("{'auto_id': 'A', 'title': 'B', 'control_type': 'Text'}",
            (string)Result("CriteriaText", "A", "B", "Text")!);
        Assert.Equal("{}", (string)Result("CriteriaText", null, null, null)!);
        Assert.Contains("Element not found with criteria", (string)Result("NotFoundReason", "{'auto_id': 'X'}")!,
            StringComparison.Ordinal);
        Assert.StartsWith("There are 2 elements that match the criteria",
            (string)Result("AmbiguousReason", "{'auto_id': 'X'}", 2)!, StringComparison.Ordinal);
    }

    [Fact]
    public void AQueryOnTheFallbackBackendIsBlockedWithNoElements()
    {
        var blocked = (JsonObject)Result("QueryBlocked", null, null)!;
        Assert.Equal("BLOCKED", (string)blocked["status"]!);
        Assert.True((bool)blocked["unsupported"]!);
        Assert.Equal("pywinauto", (string)blocked["backend"]!);
        Assert.Empty((JsonArray)blocked["elements"]!);
        Assert.DoesNotContain("value", blocked.Select(property => property.Key));
    }

    [Theory]
    [InlineData("DataGrid")]
    [InlineData("data_grid")]
    [InlineData("Grid")]
    public void ASelectionOnlyGridQueryPublishesTheDataGridReason(string controlType)
    {
        var selector = new JsonObject { ["controlType"] = controlType };
        var blocked = (JsonObject)Result("QueryBlocked", selector, new JsonArray("selection"))!;
        Assert.Equal(
            "FlaUI bridge required for DataGrid evidence. The pywinauto backend cannot provide UIA Grid/Selection proof.",
            (string)blocked["reason"]!);
        Assert.Empty((JsonArray)blocked["elements"]!);
    }

    [Theory]
    [InlineData("DataGrid", "value")]
    [InlineData("Button", "selection")]
    [InlineData("DataGrid", "selection")]
    public void TheDataGridReasonNeedsASelectionOnlyGridQuery(string controlType, string field)
    {
        var selector = new JsonObject { ["controlType"] = controlType };
        var extra = field == "selection" ? new JsonArray("selection", "value") : new JsonArray(field);
        var blocked = (JsonObject)Result("QueryBlocked", selector, extra)!;
        Assert.Equal(
            "FlaUI bridge required for focused UI evidence. The pywinauto backend cannot provide bounded field proof.",
            (string)blocked["reason"]!);
    }

    [Fact]
    public void AResponseNeverCarriesAnActionTarget()
    {
        var window = Window("100", 1);
        var found = (JsonObject)Result("Respond", window, new JsonObject { ["automationId"] = "A" }, null)!;
        Assert.Equal("legacy_discovery", (string)found["kind"]!);
        Assert.Equal(["kind", "window", "data"], found.Select(property => property.Key));
        Assert.False(found.ContainsKey("target"));
        Assert.False(found.ContainsKey("error"));

        var failed = (JsonObject)Result("Respond", window, null, "Element not found with criteria {'auto_id': 'X'}.")!;
        Assert.Equal(["kind", "window", "error"], failed.Select(property => property.Key));
        Assert.False(failed.ContainsKey("data"));
        Assert.False(failed.ContainsKey("target"));
    }

    [Fact]
    public void ObservedElementCanConstrainOnlyASuccessfulFind()
    {
        var verify = Contract.Assembly.GetType(AssemblyName + ".NativeUi.NativeUiDiscoveryContract", true)!
            .GetMethod("IsLegacyObservation", BindingFlags.Static | BindingFlags.NonPublic)!;
        var window = Window("100", 41, 1);
        var reply = (JsonObject)Result("Respond", window, new JsonObject { ["automationId"] = "Button" }, null)!;
        bool Valid(string name) => (bool)verify.Invoke(null, [reply, Request(tool: name), "process_4242_start_133", 100L, null])!;
        reply["observedElement"] = new JsonArray(41, 22);
        Assert.True(Valid("ui_find_element"));
        Assert.False(Valid("ui_get_window_tree"));
        reply["target"] = new JsonObject();
        Assert.False(Valid("ui_find_element"));
        reply.Remove("target");
        reply["observedElement"] = new JsonArray();
        Assert.False(Valid("ui_find_element"));
        reply["observedElement"] = new JsonArray(41, 22);
        reply["error"] = "not found";
        Assert.False(Valid("ui_find_element"));
    }

    private static bool TryParseHelper(string[] arguments, out object? launch)
    {
        var values = new object?[] { arguments, null };
        var accepted = (bool)Method("TryParseHelperArguments").Invoke(null, values)!;
        launch = values[1];
        return accepted;
    }

    [Fact]
    public void HelperArgumentsRequireTheBoundIdentityAndHandle()
    {
        var mode = (string)Field("PipeMode")!;
        var identity = (string)Result("ProcessIdentity", 4242, 133L)!;
        Assert.True((bool)Result("IsProcessIdentity", identity, 4242)!);
        Assert.False((bool)Result("IsProcessIdentity", identity, 4243)!);
        Assert.Equal(133L, (long)Result("StartTicks", identity, 4242)!);

        var pipe = @"\\.\pipe\netcore-dbg-fallback";
        var nonce = new string('a', 64);
        Assert.True(TryParseHelper([mode, pipe, nonce, "4242", identity, "100"], out var accepted));
        Assert.NotNull(accepted);
        Assert.False(TryParseHelper([mode, pipe, nonce, "4242", "process_4243_start_133", "100"], out _));
        Assert.False(TryParseHelper([mode, pipe, nonce, "4242", identity, "0"], out _));
        Assert.False(TryParseHelper([mode, pipe, "short", "4242", identity, "100"], out _));
        Assert.False(TryParseHelper([mode, pipe, nonce, "4242", identity], out _));
    }

    private static bool TryResolveHelper(string? processPath, string? assemblyPath)
    {
        var values = new object?[] { processPath, assemblyPath, null };
        var accepted = (bool)Method("TryResolveHelperCommand").Invoke(null, values)!;
        return accepted;
    }

    [Fact]
    public void HelperCommandResolutionRefusesAHostThatCannotAnswerThePrivateMode()
    {
        Assert.False(TryResolveHelper(@"C:\tools\dotnet.exe", @"C:\missing.dll"));
        Assert.False(TryResolveHelper(@"C:\tools\testhost.exe", @"C:\tools\testhost.dll"));
        Assert.False(TryResolveHelper(null, null));
    }

    [Fact]
    public void TheSelectorBoundCountsUnicodeScalarsNotUtf16Units()
    {
        // 256 supplementary scalars are 512 UTF-16 units: the bound is the scalar count,
        // so a legal selector must not be refused for the width of its encoding.
        var supplementary = string.Concat(Enumerable.Repeat("\U0001F600", 256));
        Assert.Equal(512, supplementary.Length);
        Assert.True((bool)Result("FitsText", supplementary)!);
        Assert.False((bool)Result("FitsText", supplementary + "x")!);

        Assert.True((bool)Result("FitsText", new string('x', 256))!);
        Assert.False((bool)Result("FitsText", new string('x', 257))!);

        // A control character is refused whatever its width.
        Assert.False((bool)Result("FitsText", "selector\u0007")!);
        Assert.True((bool)Result("FitsText", "ScopedMarker")!);
    }

    [Fact]
    public void AnOverlongOrControlBearingSelectorIsRefusedAsAnArgument()
    {
        var supplementary = string.Concat(Enumerable.Repeat("\U0001F600", 256));
        Assert.True(ElementArguments(new JsonObject { ["automation_id"] = supplementary }).Accepted);
        Assert.False(ElementArguments(new JsonObject { ["automation_id"] = new string('x', 257) }).Accepted);
        Assert.False(ElementArguments(new JsonObject { ["name"] = "main\u0000" }).Accepted);
    }
}

/// <summary>
/// The match decisions of the bridge-less find, decided without a desktop. An unread
/// property is not an observation: it may neither select an element nor prove that the
/// element is a different one, and it may never leave the search reporting that a single
/// confirmed element is unique or that no element is there at all.
/// </summary>
public sealed class NativeUiFallbackSelectionTests
{
    private const string AssemblyName = "NetCoreDbg.Mcp.Stateless";

    private static Type SelectionType
    {
        get
        {
            var path = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
                Path.Combine("host", AssemblyName), AssemblyName);
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
            return assembly.GetType(AssemblyName + ".NativeUi.NativeUiFallbackSelection", throwOnError: true)!;
        }
    }

    private static Type FactsType =>
        SelectionType.GetNestedType("MatchFacts", BindingFlags.NonPublic | BindingFlags.Public)
        ?? throw new InvalidOperationException("NativeUiFallbackSelection.MatchFacts is missing.");

    /// <summary>One strictly read element: every fact below was actually observed.</summary>
    private static object Facts(bool visible = true, string automationId = "ScopedMarker", string name = "Main marker",
        string controlType = "Text") =>
        Activator.CreateInstance(FactsType, true, visible, true, automationId, true, name, true, controlType)!;

    private static object FactsUnread(string field, bool visible = true, string automationId = "ScopedMarker",
        string name = "Main marker", string controlType = "Text")
    {
        var values = new object?[] { true, visible, true, automationId, true, name, true, controlType };
        var index = field switch
        {
            "visibility" => 0,
            "automationId" => 2,
            "name" => 4,
            "controlType" => 6,
            _ => throw new ArgumentOutOfRangeException(nameof(field), field, "Unknown match fact."),
        };
        values[index] = false;
        values[index + 1] = field == "visibility" ? false : string.Empty;
        return Activator.CreateInstance(FactsType, values)!;
    }

    private static string Judge(string? automationId, string? name, string? controlType, object facts, bool visibleOnly = true) =>
        SelectionType.GetMethod("Judge", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [automationId, name, controlType, facts, visibleOnly])!.ToString()!;

    private static string Decide(int confirmed, int unconfirmed) =>
        SelectionType.GetMethod("Decide", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [confirmed, unconfirmed])!.ToString()!;

    [Fact]
    public void AReadableDifferenceDisqualifiesEvenWhenAnotherPropertyCouldNotBeRead()
    {
        // An offscreen element is not a candidate: the released find runs visible_only.
        Assert.Equal("Rejected", Judge("ScopedMarker", null, null,
            Facts(visible: false)));
        // A read criterion whose value differs proves this is another element, so the
        // element is decided even when its visibility was never read.
        Assert.Equal("Rejected", Judge("ScopedMarker", null, null,
            FactsUnread("visibility", automationId: "OtherMarker")));
        Assert.Equal("Rejected", Judge(null, "Modal marker", null,
            FactsUnread("automationId", name: "Main marker")));
        Assert.Equal("Rejected", Judge(null, null, "Button",
            FactsUnread("name", controlType: "Text")));
    }

    [Fact]
    public void PrimaryFocusCanMatchARealizedClippedFieldWithoutLosingExactSelectorChecks()
    {
        Assert.Equal("Confirmed", Judge("ScopedMarker", null, null, Facts(visible: false), visibleOnly: false));
        Assert.Equal("Confirmed", Judge("ScopedMarker", null, null, FactsUnread("visibility"), visibleOnly: false));
        Assert.Equal("Rejected", Judge("Other", null, null, Facts(visible: false), visibleOnly: false));
        Assert.Equal("Unconfirmed", Judge("ScopedMarker", null, null, FactsUnread("automationId", visible: false), visibleOnly: false));
        Assert.Equal("Rejected", Judge("ScopedMarker", null, null, Facts(visible: false)));
    }

    [Theory]
    [InlineData("unique", "editor")]
    [InlineData("different selectors same editor", "editor")]
    [InlineData("different selectors different editors", null)]
    [InlineData("duplicate XPath", null)]
    [InlineData("missing XPath", null)]
    [InlineData("stale target", null)]
    [InlineData("duplicate scope", null)]
    [InlineData("unreadable scope", null)]
    [InlineData("moving scope", null)]
    [InlineData("duplicate target", null)]
    [InlineData("unreadable target", null)]
    [InlineData("foreign target only", null)]
    public void KeyboardRecipientBelongsToTheOnlyMatchingScope(string scenario, string? expected)
    {
        bool moved = false;
        string[] Children(string parent)
        {
            if (parent == "trigger") moved = true;
            return parent switch
            {
                "window" => ["pane", "outside"],
                "pane" when scenario == "foreign target only" => [],
                "pane" when scenario == "moving scope" && !moved => ["editor", "other pane"],
                "pane" => ["editor", "other control"],
                "outside" => ["trigger", "foreign editor"],
                _ => [],
            };
        }
        string Scope(string node) => node switch
        {
            "pane" or "other pane" => "Confirmed",
            "other control" when scenario == "duplicate scope" => "Confirmed",
            "other control" when scenario == "unreadable scope" => "Unconfirmed",
            _ => "Rejected",
        };
        var editorSeen = false;
        string Target(string node)
        {
            if (node == "editor" && scenario == "stale target")
            {
                if (editorSeen) return "Rejected";
                editorSeen = true;
            }
            return node switch
            {
                "editor" or "foreign editor" => "Confirmed",
                "other control" when scenario == "duplicate target" => "Confirmed",
                "other control" when scenario == "unreadable target" => "Unconfirmed",
                _ => "Rejected",
            };
        }
        var method = SelectionType.GetMethod("FindScoped", BindingFlags.NonPublic | BindingFlags.Static)!
            .MakeGenericMethod(typeof(string), typeof(string[]));
        var match = method.GetParameters()[3].ParameterType;
        var outcome = match.GetGenericArguments()[1];
        Delegate Bind(Func<string, string> decide)
        {
            var node = Expression.Parameter(typeof(string));
            Func<string, object> read = value => Enum.Parse(outcome, decide(value));
            var decision = Expression.Convert(Expression.Invoke(Expression.Constant(read), node), outcome);
            return Expression.Lambda(match, decision, node).Compile();
        }
        IReadOnlyList<string> XPath(string scope) => scenario switch
        {
            "different selectors different editors" => ["other control"],
            "duplicate XPath" => ["editor", "control view only"],
            "missing XPath" => [],
            _ => scope == "pane" ? ["editor"] : [],
        };
        Func<string, IReadOnlyList<string>>? project = scenario == "unique" ? null : XPath;
        var result = (ValueTuple<string, string>?)method.Invoke(null,
            ["window", (Func<string, string[]>)Children, (Func<string[], IEnumerable<string>>)(rows => rows), Bind(Scope), Bind(Target),
                project, (Func<string, string, bool>)string.Equals, (Func<string, bool>)(node => node == "editor")]);
        Assert.Equal(expected, result?.Item2);
        if (expected is not null) Assert.Equal("pane", result?.Item1);
    }

    [Fact]
    public void AnUnnamedSiblingIsDifferentFromAnUnreadableSibling()
    {
        Assert.Equal("Rejected", Judge(null, "Main marker", null, Facts(name: "")));
        Assert.Equal("Unconfirmed", Judge(null, "Main marker", null, FactsUnread("name")));
    }

    [Fact]
    public void AnUnreadPropertyThatDecidesTheAnswerMakesTheElementUnconfirmed()
    {
        Assert.Equal("Unconfirmed", Judge("ScopedMarker", null, null,
            FactsUnread("automationId")));
        Assert.Equal("Unconfirmed", Judge(null, "Main marker", null,
            FactsUnread("name")));
        Assert.Equal("Unconfirmed", Judge(null, null, "Text",
            FactsUnread("controlType")));
        Assert.Equal("Unconfirmed", Judge("ScopedMarker", "Main marker", "Text",
            FactsUnread("visibility")));
    }

    [Fact]
    public void EveryReadCriterionMustHoldAndControlTypeIgnoresCase()
    {
        var facts = Facts(automationId: "ScopedMarker", name: "Main marker", controlType: "Text");
        Assert.Equal("Confirmed", Judge("ScopedMarker", "Main marker", "Text", facts));
        Assert.Equal("Confirmed", Judge("ScopedMarker", "Main marker", "text", facts));
        Assert.Equal("Rejected", Judge("ScopedMarker", "Popup marker", null, facts));
        Assert.Equal("Rejected", Judge("ScopedMarker", null, "Button", facts));
        // An element with no supplied criteria is decided by visibility alone.
        Assert.Equal("Confirmed", Judge(null, null, null, facts));
    }

    [Fact]
    public void AnUncertainInScopeSetIsNeverUniqueAndNeverMissing()
    {
        // One confirmed element plus one unread potential match: not a unique answer.
        Assert.NotEqual("Unique", Decide(1, 1));
        Assert.Equal("Unobservable", Decide(1, 1));
        // No confirmed element and one unread one: the search cannot claim absence.
        Assert.NotEqual("Missing", Decide(0, 1));
        Assert.Equal("Unobservable", Decide(0, 1));
        Assert.Equal("Unobservable", Decide(0, 2));
        // Two confirmed matches prove ambiguity whatever else is unread.
        Assert.Equal("Ambiguous", Decide(2, 0));
        Assert.Equal("Ambiguous", Decide(2, 1));
        Assert.Equal("Ambiguous", Decide(3, 0));
    }

    [Fact]
    public void OnlyACompleteConfirmedSetIsUniqueOrMissing()
    {
        Assert.Equal("Unique", Decide(1, 0));
        Assert.Equal("Missing", Decide(0, 0));
    }

    [Fact]
    public void AnUnmappedControlTypeIsUnreadRatherThanADifferentType()
    {
        // A provider's unsupported property answers zero, and the released name table has no
        // entry for it. Reading that empty name as "another control type" would reject an
        // element nobody observed; it is an unread fact instead.
        Assert.Equal("Unconfirmed", Judge(null, null, "Text",
            Facts(controlType: string.Empty)));
        // A named type that really differs is still a proven mismatch.
        Assert.Equal("Rejected", Judge(null, null, "Text", Facts(controlType: "Button")));
    }

    [Fact]
    public void ANegativeMatchCountIsRefusedInsteadOfDecided()
    {
        Assert.Throws<TargetInvocationException>(() => Decide(-1, 0));
        Assert.Throws<TargetInvocationException>(() => Decide(0, -1));
    }

    private static bool TryAsText(object? value, out string text)
    {
        var values = new object?[] { value, null };
        var accepted = (bool)SelectionType.GetMethod("TryAsText", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, values)!;
        text = (string)values[1]!;
        return accepted;
    }

    private static bool TryAsNumber(object? value, out int number)
    {
        var values = new object?[] { value, 0 };
        var accepted = (bool)SelectionType.GetMethod("TryAsNumber", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, values)!;
        number = (int)values[1]!;
        return accepted;
    }

    [Fact]
    public void AProviderThatCannotAnswerAPropertyIsNotAnEmptyValue()
    {
        // An unimplemented property answers an empty VARIANT, which marshals as null.
        Assert.False(TryAsText(null, out var text));
        Assert.Equal(string.Empty, text);
        // A provider that answers another type has not answered the text question either.
        Assert.False(TryAsText(0, out _));
        Assert.False(TryAsText(true, out _));
        // A string it really returned is a read, including the empty one.
        Assert.True(TryAsText("ScopedMarker", out var marker));
        Assert.Equal("ScopedMarker", marker);
        Assert.True(TryAsText(string.Empty, out var empty));
        Assert.Equal(string.Empty, empty);
    }

    [Fact]
    public void AnUnreadableNumberIsNotTheReleasedZero()
    {
        Assert.False(TryAsNumber(null, out var none));
        Assert.Equal(0, none);
        Assert.False(TryAsNumber("50020", out _));
        Assert.False(TryAsNumber(50020L, out _));

        Assert.True(TryAsNumber(50020, out var controlType));
        Assert.Equal(50020, controlType);
        Assert.True(TryAsNumber(true, out var on));
        Assert.Equal(1, on);
        Assert.True(TryAsNumber(false, out var off));
        Assert.Equal(0, off);
    }
}
