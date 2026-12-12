using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeDragPlanTests
{
    private static readonly Type PlanType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeDragPlan", true)!;

    private const string Source = """{"left":10,"top":20,"right":30,"bottom":40,"runtimeId":[4,7]}""";
    private const string Drop = """{"left":70,"top":20,"right":90,"bottom":40,"runtimeId":[4,9]}""";
    private const string Viewport = """{"left":0,"top":0,"right":120,"bottom":100,"runtimeId":[4,11]}""";

    [Theory]
    [InlineData("""{"source":{"point":{"x":10,"y":20},"row_index":1},"path":[{"x":50,"y":20}]}""")]
    [InlineData("""{"source":{"selector":{"name":"Grid"},"row_index":1.0},"path":[{"x":50,"y":20}]}""")]
    [InlineData("""{"source":{"guarded_child":{"parent":{"automation_id":"Parent"},"predicate":{"name":"Source"},"maximum_nodes":4097}},"path":[{"x":50,"y":20}]}""")]
    [InlineData("""{"source":{"point":{"x":10,"y":20}},"path":[{"x":50,"y":20},{"x":10,"y":20}],"cancel":{"key":"escape"}}""")]
    [InlineData("""{"source":{"point":{"x":10,"y":20}},"path":[{"relative_to":"viewport","x":0.5,"y":0.5}]}""")]
    [InlineData("""{"source":{"point":{"x":10,"y":20}},"path":[{"x":50,"y":20}],"duration_ms":0}""")]
    public void UnsafeOrUnresolvablePlanIsRefusedBeforeObservation(string action) => Assert.Null(Parse(action));

    [Fact]
    public void ProviderIdentityAndOrderedWaypointsReachTheShapedTransport()
    {
        var plan = Parse("""
            {"selector":{"automationId":"Source","rootAutomationId":"Scene"},"path":[
                {"relative_to":"source","x":0.5,"y":0.5},
                {"relative_to":"grid","selector":{"automation_id":"Grid"},"x":0.5,"y":0.1,"hold_ms":"400"},
                {"relative_to":"target","x":0.5,"y":0.5}
             ],"drop":{"selector":{"name":"Drop","root_id":"Scene"}},"modifiers":["CONTROL","windows"],
             "cancel":{"key":"esc"},"duration_ms":900,"step_count":75}
            """);
        var request = Assert.IsType<JsonObject>(Prepare(plan!, Source, Drop, [null, JsonNode.Parse(Viewport)!.AsObject(), null]));
        var shape = request["shape"]!.AsObject();
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"x":20,"y":30,"element":%s}""".Replace("%s", Source)), shape["from"]));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"x":80,"y":30,"element":%s}""".Replace("%s", Drop)), shape["to"]));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"x":20,"y":30,"elapsed_ms":0,"hold_ms":0},{"x":60,"y":10,"elapsed_ms":100,"hold_ms":400},{"x":80,"y":30,"elapsed_ms":550,"hold_ms":0}]"""), shape["points"]));
        Assert.True(shape["escape"]!.GetValue<bool>());
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""["ctrl","win"]"""), shape["modifiers"]));
        Assert.Null(Prepare(plan!, Source, null, [null, JsonNode.Parse(Viewport)!.AsObject(), null]));
    }

    [Fact]
    public void ElementBackedEndpointsMayReturnToSourceAfterMovement()
    {
        var plan = Parse("""
            {"source":{"cached_element":"Source"},"path":[{"relative_to":"source","x":0.5,"y":0.5},
             {"x":60,"y":30,"hold_ms":45000},{"relative_to":"drop","x":0.5,"y":0.5}],
             "drop":{"cached_element":{"automation_id":"Source","bounds":{"x":10,"y":20,"width":20,"height":20}}},"duration_ms":6000}
            """);
        Assert.NotNull(Prepare(plan!, Source, Source, new JsonObject?[3]));
        Assert.Null(Prepare(plan!, null, Source, new JsonObject?[3]));
    }

    [Theory]
    [InlineData("null", true)]
    [InlineData("{\"key\":\"escape\"}", false)]
    public void OnlyTheReleasedSameGridOperandShapeUsesHeldRowAcquisition(string cancel, bool held)
    {
        var plan = Parse("""
            {"source":{"selector":{"automation_id":"Grid","root_id":"Scene"},"row_index":" 1 "},
             "path":[{"relative_to":"source","x":0.5,"y":0.5},{"relative_to":"drop","x":0.5,"y":0.5}],
             "drop":{"selector":{"automation_id":"Grid","root_id":"Scene"},"row_identity":"Cue 070","ensure_visible":true,
             "max_scrolls":8,"scroll_settle_ms":40},"cancel":%s}
            """.Replace("%s", cancel));
        Assert.NotNull(plan);
        Assert.Equal(held, PlanType.GetProperty("UsesHeldGridRoute", BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(plan));
    }

    [Fact]
    public void RowEndpointsCarryTheirOriginalGridThroughEscape()
    {
        var plan = Parse("""
            {"source":{"selector":{"automation_id":"Grid"},"row_index":1},
             "path":[{"relative_to":"source","x":0.5,"y":0.5},{"relative_to":"drop","x":0.5,"y":0.5}],
             "drop":{"selector":{"automation_id":"Grid"},"row_index":4},"cancel":{"key":"escape"}}
            """);
        var prepared = Assert.IsType<JsonObject>(Prepare(plan!, Source, Drop, [null, null], Viewport, Viewport));
        var shape = prepared["shape"]!.AsObject();
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(Viewport), shape["from"]!["grid"]));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse(Viewport), shape["to"]!["grid"]));
        Assert.Null(Prepare(plan!, Source, Drop, [null, null], Viewport, null));
        Assert.Null(Prepare(plan!, Source, Drop, [null, null], Source, Viewport));
        Assert.Null(Prepare(plan!, Source, Drop, [null, null], Viewport, Source));
    }

    [Fact]
    public void StraightRouteCrossesTheFrozenThresholdBeforeInterpolating()
    {
        var plan = Parse("""{"source":{"point":{"x":10,"y":20}},"path":[{"x":40,"y":20}]}""");
        var request = Assert.IsType<JsonObject>(Prepare(plan!, null, null, [null]));
        Assert.Equal(15, request["shape"]!["points"]![1]!["x"]!.GetValue<int>());
        Assert.Equal(40, request["shape"]!["points"]![10]!["x"]!.GetValue<int>());
    }

    private static object? Parse(string action)
    {
        object?[] args = [JsonNode.Parse(action)!.AsObject(), null, null];
        return (bool)PlanType.GetMethod("TryParse", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, args)!
            ? args[1] : null;
    }

    private static object? Prepare(object plan, string? source, string? drop, JsonObject?[] viewports,
        string? fromGrid = null, string? toGrid = null) =>
        PlanType.GetMethod("TryPrepare", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(plan,
            [source is null ? null : JsonNode.Parse(source), drop is null ? null : JsonNode.Parse(drop), viewports,
             fromGrid is null ? null : JsonNode.Parse(fromGrid), toGrid is null ? null : JsonNode.Parse(toGrid), null]);
}
