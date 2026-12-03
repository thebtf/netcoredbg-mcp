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
