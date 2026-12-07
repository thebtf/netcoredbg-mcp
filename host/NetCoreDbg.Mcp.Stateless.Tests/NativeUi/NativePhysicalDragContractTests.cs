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

    [Theory]
    [InlineData(Coordinates, true)]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target","speed_ms":20,"hold_modifiers":[" CTRL ","ctrl","shift","Alt","Win"]}""", true)]
    [InlineData("""{"from_x":-20,"from_y":31,"to_x":-10,"to_y":31,"speed_ms":19}""", false)]
    [InlineData("""{"from_x":-20,"from_y":31,"to_x":-20,"to_y":31}""", false)]
    [InlineData("""{"from_automation_id":"Source","to_x":50,"to_y":80}""", false)]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target","hold_modifiers":["escape"]}""", false)]
    public void PublicArgumentsRequireTwoEndpointsInTheSameMode(string input, bool expected)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        Assert.Equal(expected, (bool)Invoke("ValidDragArguments", args)!);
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
