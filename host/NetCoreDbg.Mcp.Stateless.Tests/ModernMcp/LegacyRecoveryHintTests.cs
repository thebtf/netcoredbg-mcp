using System.Reflection;
using System.Text.Json;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class LegacyRecoveryHintTests
{
    private static readonly Type Registry = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;

    [Theory]
    [InlineData("evaluate_expression", true)]
    [InlineData("set_variable", true)]
    [InlineData("write_memory", true)]
    [InlineData("get_scopes", false)]
    public void LosingAnInspectionContextKeepsTheCorrectFinalInstruction(string tool, bool mightHaveExecuted)
    {
        var result = (CallToolResult)Registry.GetMethod("LegacyInspectionChanged", Static)!.Invoke(null, [tool])!;
        var body = result.StructuredContent!.Value;
        var message = body.GetProperty("message").GetString();
        Assert.Equal("unknown", body.GetProperty("state").GetString());
        if (mightHaveExecuted)
            Assert.EndsWith("Do not retry automatically.", message);
        else
            Assert.EndsWith("Try one of the suggested next_actions.", message);
    }

    [Fact]
    public void PublishedSetupWithUnknownCleanupRetainsDataWithoutInvitingAnotherAction()
    {
        var input = new CallToolResult
        {
            Content = [],
            StructuredContent = JsonSerializer.SerializeToElement(new
            {
                error = "DEBUGGER_PROVISION_PUBLISHED_CLEANUP_UNCONFIRMED",
                data = new { published = true },
            })
        };
        var method = Registry.GetMethod("LegacyNativeError", Static, null, [typeof(CallToolResult), typeof(string)], null)!;
        var result = (CallToolResult)method.Invoke(null, [input, "unknown"])!;
        var body = result.StructuredContent!.Value;
        Assert.True(body.GetProperty("data").GetProperty("published").GetBoolean());
        Assert.Equal("Error: DEBUGGER_PROVISION_PUBLISHED_CLEANUP_UNCONFIRMED", body.GetProperty("message").GetString());
    }
}
