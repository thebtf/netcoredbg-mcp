using System.Reflection;
using System.Text.Json;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class LegacyResultEncodingTests
{
    [Theory]
    [InlineData("ui_property", "2025-11-25", false, false, false)]
    [InlineData("ui_invoke", "2025-11-25", false, false, false)]
    [InlineData("get_source_context", "2025-11-25", false, true, false)]
    [InlineData("get_source_context", "2025-11-25", true, false, false)]
    [InlineData("find_code_symbol", "2025-11-25", false, true, false)]
    [InlineData("find_code_references", "2025-11-25", false, true, false)]
    [InlineData("search_source", "2025-11-25", false, true, false)]
    [InlineData("apply_code_change", "2025-11-25", false, true, false)]
    [InlineData("read_memory", "2025-11-25", false, true, false)]
    [InlineData("write_memory", "2025-11-25", false, true, false)]
    [InlineData("disassemble", "2025-11-25", false, false, false)]
    [InlineData("ui_snapshot", null, false, false, false)]
    [InlineData("ui_snapshot", "2026-07-28", false, true, true)]
    [InlineData("ui_property", "2026-07-28", false, true, true)]
    [InlineData("ui_property", null, false, true, true)]
    public void LegacyRepresentationPreservesTheOriginalBodyAndUsesTheNegotiatedWire(
        string name, string? version, bool isError, bool structured, bool completionKind)
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var catalog = host.GetType("NetCoreDbg.Mcp.Stateless.Program+ToolCatalog", throwOnError: true)!;
        var encode = catalog.GetMethod("EncodeLegacyResult", BindingFlags.Static | BindingFlags.NonPublic)!;
        const string payload = """{"state":"running","data":{"text":"owned marker"}}""";
        using var document = JsonDocument.Parse(payload);
        var result = new CallToolResult
        {
            Content = [new TextContentBlock { Text = payload }],
            IsError = isError,
            StructuredContent = document.RootElement.Clone(),
            ResultType = "complete",
        };
        var encoded = Assert.IsType<CallToolResult>(encode.Invoke(null, [name, result, version]));
        Assert.Equal(payload, Assert.IsType<TextContentBlock>(Assert.Single(encoded.Content)).Text);
        Assert.Equal(isError, encoded.IsError);
        Assert.Equal(structured ? payload : null, encoded.StructuredContent?.GetRawText());
        Assert.Equal(completionKind ? "complete" : null, encoded.ResultType);
    }
}
