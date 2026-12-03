using System.Reflection;
using System.Text.Json;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public class LegacyResultEncodingTests
{
    [Theory]
    [InlineData("get_threads", "2025-11-25", false, false, false)]
    [InlineData("get_source_context", "2025-11-25", false, true, false)]
    [InlineData("read_memory", "2025-11-25", false, true, false)]
    [InlineData("get_source_context", "2025-11-25", true, false, false)]
    [InlineData("get_threads", "2026-07-28", false, true, true)]
    [InlineData("get_threads", null, false, true, true)]
    public void CompletedResultKeepsTheContentBlocksAndUsesTheNegotiatedRepresentation(
        string name, string? version, bool error, bool structured, bool completionKind)
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var encode = host.GetType("NetCoreDbg.Mcp.Stateless.Program+ToolCatalog", true)!.GetMethod(
            "EncodeLegacyResult", BindingFlags.Static | BindingFlags.NonPublic)!;
        var result = new CallToolResult
        {
            Content = [new TextContentBlock { Text = "original text" }],
            IsError = error,
            StructuredContent = JsonSerializer.SerializeToElement(new { error = "diagnostic" }),
            ResultType = "complete"
        };
        var blocks = result.Content;
        Assert.Same(result, encode.Invoke(null, [name, result, version]));
        Assert.Same(blocks, result.Content);
        Assert.Equal("original text", Assert.IsType<TextContentBlock>(Assert.Single(result.Content)).Text);
        Assert.Equal(error, result.IsError);
        Assert.Equal(structured, result.StructuredContent.HasValue);
        Assert.Equal(completionKind ? "complete" : null, result.ResultType);
    }
}
