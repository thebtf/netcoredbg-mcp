using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeKeySequenceTests
{
    private static readonly Type Contract = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless")).GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeKeySequence", true)!;

    private static bool Read(Dictionary<string, JsonElement> arguments, out JsonObject sequence, out JsonObject invalid)
    {
        object?[] parameters = [arguments, null, null];
        var accepted = (bool)Contract.GetMethod("TryRead", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, parameters)!;
        sequence = Assert.IsType<JsonObject>(parameters[1]);
        invalid = Assert.IsType<JsonObject>(parameters[2]);
        return accepted;
    }

    private static bool IsReport(JsonObject request, JsonObject report) =>
        (bool)Contract.GetMethod("IsReport", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [request, report])!;

    [Theory]
    [InlineData("""{"modifiers":["control"],"keys":"ENTER"}""", "keys", "invalid_field")]
    [InlineData("""{"modifiers":["control"],"keys":["ENTER"]}""", "control", "invalid_modifier")]
    [InlineData("""{"modifiers":[],"keys":["NUMPADDEL"]}""", "NUMPADDEL", "invalid_key")]
    public void PublicValidation_RefusesWithoutAdmittingInput(string json, string unexpected, string field)
    {
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(json)!;
        Assert.False(Read(arguments, out _, out var invalid));
        Assert.Equal(unexpected, (string?)invalid[field]);
        Assert.Equal(0, (int?)invalid["sent_count"]);
    }

    [Fact]
    public void InterruptedReply_OnlyAcceptsTheRequestedOrderedPrefix()
    {
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(
            """{"modifiers":[" SHIFT ","shift"],"keys":["{numpadenter}","ENTER","é"],"automation_id":"exact"}""")!;
        Assert.True(Read(arguments, out var sequence, out _));
        var request = new JsonObject { ["keySequence"] = sequence };
        var report = JsonNode.Parse("""
            {"status":"FAIL","reason":"focus changed","sent_count":1,"sent_keys":["NUMPADENTER"],
            "held_modifiers_during_sequence":["shift"],"focused":{},"unreleased_keys":[],"final_held_modifiers":[],
            "release_result":{"released":true,"modifiers":[]}}
            """)!.AsObject();
        Assert.True(IsReport(request, report));
        report["sent_keys"] = new JsonArray("ENTER");
        Assert.False(IsReport(request, report));
        report["sent_keys"] = new JsonArray("NUMPADENTER");
        report["status"] = "PASS";
        Assert.False(IsReport(request, report));
    }
}
