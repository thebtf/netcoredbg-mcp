using System.Reflection;
using System.Text.Json;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class LegacyResultEncodingTests
{
    [Theory]
    [InlineData("add_breakpoint")]
    [InlineData("add_function_breakpoint")]
    [InlineData("add_tracepoint")]
    public void BreakpointConfigurationIsBoundedWithoutRecommendingRetry(string name)
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var catalog = host.GetType("NetCoreDbg.Mcp.Stateless.Program+ToolCatalog", true)!.GetMethod(
            "LegacyList", BindingFlags.Static | BindingFlags.NonPublic)!;
        var listed = Assert.IsType<ListToolsResult>(catalog.Invoke(null, null));
        var hints = Assert.IsType<ToolAnnotations>(Assert.Single(listed.Tools, tool => tool.Name == name).Annotations);
        Assert.False(hints.OpenWorldHint);
        Assert.False(hints.ReadOnlyHint ?? false);
        Assert.False(hints.IdempotentHint ?? false);
        Assert.True(hints.DestructiveHint ?? true);
    }

    [Theory]
    [InlineData("get_source_context", "{\"file\":\"private-name.cs\"}", "line")]
    [InlineData("get_source_context", "{\"line\":1}", "file")]
    [InlineData("find_code_symbol", "{}", "name")]
    [InlineData("find_code_references", "{}", "name")]
    [InlineData("search_source", "{}", "pattern")]
    [InlineData("read_memory", "{}", "memory_reference")]
    [InlineData("write_memory", "{\"data\":\"private-name\"}", "memory_reference")]
    [InlineData("write_memory", "{\"memory_reference\":\"private-name\"}", "data")]
    [InlineData("apply_code_change", "{\"edits\":[]}", "file")]
    [InlineData("apply_code_change", "{\"file\":\"private-name.cs\"}", "edits")]
    public void MissingReleasedTypedInputIsAToolErrorThatDoesNotEchoValues(string name, string args, string missing)
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var validate = host.GetType("NetCoreDbg.Mcp.Stateless.Program+ToolCatalog", true)!.GetMethod(
            "CheckReleasedRequiredInput", BindingFlags.Static | BindingFlags.NonPublic)!;
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(args)!;
        var error = Assert.IsType<CallToolResult>(validate.Invoke(null, [name, arguments]));
        Assert.True(error.IsError);
        Assert.Null(error.StructuredContent);
        var text = Assert.IsType<TextContentBlock>(Assert.Single(error.Content)).Text;
        Assert.Contains(missing, text, StringComparison.Ordinal);
        Assert.DoesNotContain("private-name", text, StringComparison.Ordinal);
        arguments[missing] = missing == "line" ? JsonSerializer.SerializeToElement(1) : JsonSerializer.SerializeToElement("Marker");
        Assert.Null(validate.Invoke(null, [name, arguments]));
    }

    [Theory]
    [InlineData("get_threads", "2025-11-25", false, false, false)]
    [InlineData("get_source_context", "2025-11-25", false, true, false)]
    [InlineData("read_memory", "2025-11-25", false, true, false)]
    [InlineData("get_source_context", "2025-11-25", true, false, false)]
    [InlineData("get_threads", "2026-07-28", false, true, true)]
    [InlineData("get_threads", null, false, true, true)]
    [InlineData("ui_property", "2025-11-25", false, false, false)]
    [InlineData("ui_invoke", "2025-11-25", false, false, false)]
    [InlineData("find_code_symbol", "2025-11-25", false, true, false)]
    [InlineData("find_code_references", "2025-11-25", false, true, false)]
    [InlineData("search_source", "2025-11-25", false, true, false)]
    [InlineData("apply_code_change", "2025-11-25", false, true, false)]
    [InlineData("write_memory", "2025-11-25", false, true, false)]
    [InlineData("disassemble", "2025-11-25", false, false, false)]
    [InlineData("ui_snapshot", null, false, false, false)]
    [InlineData("ui_snapshot", "2026-07-28", false, true, true)]
    [InlineData("ui_property", "2026-07-28", false, true, true)]
    [InlineData("ui_property", null, false, true, true)]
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
        Assert.Equal(structured ? """{"error":"diagnostic"}""" : null, result.StructuredContent?.GetRawText());
        Assert.Equal(completionKind ? "complete" : null, result.ResultType);
    }
}
