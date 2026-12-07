using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativePhysicalDragContractTests
{
    private static readonly Type Drag = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativePhysicalClick", true)!;
    private const string Coordinates = """{"from_x":-20,"from_y":31,"to_x":-10,"to_y":31}""";
    private const string CachedSource = """{"from_automation_id":"Source","from_x":100,"to_x":-10,"to_y":31,"to_automation_id":"Missing"}""";
    private const string CachedTarget = """{"from_x":-20,"from_y":31,"from_automation_id":"Missing","to_automation_id":"Target","to_y":100}""";
    private const string Cache = """
        {"Source":{"left":-23,"top":29,"right":-16,"bottom":33,"runtimeId":[7,1]},
         "Target":{"left":-13,"top":29,"right":-6,"bottom":33,"runtimeId":[7,2]}}
        """;

    [Theory]
    [InlineData(Coordinates, true)]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target","speed_ms":20,"hold_modifiers":[" CTRL ","ctrl","shift","Alt","Win"]}""", true)]
    [InlineData("""{"from_x":-20,"from_y":31,"to_x":-10,"to_y":31,"speed_ms":19}""", false)]
    [InlineData("""{"from_x":-20,"from_y":31,"to_x":-20,"to_y":31}""", false)]
    [InlineData(CachedSource, true)]
    [InlineData(CachedTarget, true)]
    [InlineData("""{"from_automation_id":"Source","to_x":50}""", false)]
    [InlineData("""{"from_y":31,"from_automation_id":"","to_x":50,"to_y":80}""", false)]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target","hold_modifiers":["escape"]}""", false)]
    public void PublicArgumentsRequireTwoIndependentlySpecifiedEndpoints(string input, bool expected)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        Assert.Equal(expected, (bool)Invoke("ValidDragArguments", args)!);
    }

    [Theory]
    [InlineData(Coordinates, null, null)]
    [InlineData(CachedSource, "Source", null)]
    [InlineData(CachedTarget, null, "Target")]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target"}""", "Source", "Target")]
    public void PreparedDragUsesOnlyTheSelectedEndpointObservations(string input, string? source, string? target)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        var cache = JsonNode.Parse(Cache)!.AsObject();
        var prepared = Assert.IsType<JsonObject>(Invoke("PrepareDragArguments", args, cache));
        Assert.True(JsonNode.DeepEquals(prepared["fromCache"], source is null ? null : cache[source]));
        Assert.True(JsonNode.DeepEquals(prepared["toCache"], target is null ? null : cache[target]));

        var request = new JsonObject { ["tool"] = "ui_drag", ["dragRequest"] = prepared };
        var ready = new JsonObject { ["physicalDrag"] = new JsonObject
        {
            ["request"] = prepared.DeepClone(), ["receiver"] = 100L,
            ["route"] = new JsonArray(Enumerable.Range(-20, 11)
                .Select(x => (JsonNode)new JsonObject { ["x"] = x, ["y"] = 31 }).ToArray()),
        } };
        Assert.True((bool)Invoke("MatchesPrepared", request, ready)!);
    }

    [Theory]
    [InlineData(CachedSource, null)]
    [InlineData(CachedTarget, """{"Source":{"left":-23,"top":29,"right":-16,"bottom":33,"runtimeId":[7,1]}}""")]
    [InlineData(CachedTarget, """{"Target":{"left":-13,"top":29,"right":-6,"bottom":33,"runtimeId":[]}}""")]
    [InlineData("""{"from_automation_id":"Source","to_x":-20,"to_y":31}""", Cache)]
    public void UnobservedOrCoincidentEndpointsCannotBePrepared(string input, string? cache)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        Assert.Null(Invoke("PrepareDragArguments", args, cache is null ? null : JsonNode.Parse(cache)!.AsObject()));
    }

    [Theory]
    [InlineData("none", true)]
    [InlineData("middle-point", false)]
    [InlineData("destination", false)]
    [InlineData("duration", false)]
    [InlineData("missing-receiver", false)]
    public void PreparedRouteCannotReplaceAnEndpointOrTravelThroughADifferentPoint(string changed, bool expected)
    {
        var request = new JsonObject { ["tool"] = "ui_drag", ["dragRequest"] = new JsonObject
        {
            ["arguments"] = JsonNode.Parse(Coordinates), ["fromCache"] = null, ["toCache"] = null,
        } };
        var ready = new JsonObject { ["physicalDrag"] = new JsonObject
        {
            ["request"] = request["dragRequest"]!.DeepClone(), ["receiver"] = 100L,
            ["route"] = new JsonArray(Enumerable.Range(-20, 11)
                .Select(x => (JsonNode)new JsonObject { ["x"] = x, ["y"] = 31 }).ToArray()),
        } };
        var permit = ready["physicalDrag"]!;
        switch (changed)
        {
            case "middle-point": permit["route"]![6]!["y"] = 400; break;
            case "destination": permit["route"]![10]!["x"] = -5; break;
            case "duration": permit["request"]!["arguments"]!["speed_ms"] = 300; break;
            case "missing-receiver": permit["receiver"] = 0L; break;
        }
        Assert.Equal(expected, (bool)Invoke("MatchesPrepared", request, ready)!);
    }

    private static object? Invoke(string name, params object?[] arguments) =>
        Drag.GetMethod(name, BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, arguments);
}
