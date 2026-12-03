using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

public sealed class LegacyQueryProjectionTests
{
    private static JsonObject Project(string raw, string arguments)
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var bridge = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
            Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows", "win-x64", "FlaUIBridge.dll");
        var type = Assembly.LoadFrom(bridge).GetType("FlaUIBridge.Commands.LegacyQueryProjection", throwOnError: true)!;
        return (JsonObject)type.GetMethod("Project", BindingFlags.Static | BindingFlags.NonPublic)!
            .Invoke(null, [JsonNode.Parse(raw)!.AsObject(), JsonNode.Parse(arguments)!.AsObject()])!;
    }

    [Fact]
    public void ProjectionKeepsOnlyRequestedFieldsAndAccountsForOmittedElements()
    {
        var data = Project("""{"elements":[{"automationId":"A","text":"Modal marker","value":"private"},{"name":"B"}],"element_count":7}""",
            """{"fields":["text","visible"],"max_results":0,"name":"needle"}""");
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"element_id":"A","text":"Modal marker"}]"""), data["elements"]));
        Assert.Equal(1, data["returned_count"]!.GetValue<int>());
        Assert.Equal(6, data["omitted_count"]!.GetValue<int>());
        Assert.Equal("ui_query:needle", data["evidence_refs"]![0]!["ref"]!.GetValue<string>());
    }

    [Fact]
    public void InvalidFieldsReturnAllUnknownNamesInReferenceOrderAndNoElements()
    {
        var data = Project("{}", """{"fields":["z","text","b","z"]}""");
        Assert.Equal("FAIL", data["status"]!.GetValue<string>());
        Assert.Equal(new[] { "b", "z", "z" }, data["invalid_fields"]!.AsArray().Select(n => n!.GetValue<string>()));
        Assert.False(data.ContainsKey("elements"));
    }

    [Fact]
    public void UnsupportedProviderPreservesReasonWithoutReturningCandidateElements()
    {
        var data = Project("""{"status":"UNSUPPORTED","reason":"provider","elements":[{"value":"unconfirmed"}]}""", """{"fields":["value"]}""");
        Assert.Equal("BLOCKED", data["status"]!.GetValue<string>());
        Assert.Equal("provider", data["reason"]!.GetValue<string>());
        Assert.Empty(data["elements"]!.AsArray());
    }
}
