using ModelContextProtocol;
using ModelContextProtocol.Protocol;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class LegacyPromptContractTests
{
    [Fact]
    public async Task LegacyHost_AdvertisesAndRendersExistingPromptsWithNativeLimitations()
    {
        await using var driver = await ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
            ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"]));

        Assert.NotNull(driver.Client.ServerCapabilities?.Prompts);
        var catalog = await driver.Client.ListPromptsAsync(new ListPromptsRequestParams());
        Assert.Equal(new[] { "debug", "debug-gui", "debug-exception", "debug-visual", "debug-mistakes", "investigate", "debug-scenario", "dap-escape-hatch" },
            catalog.Prompts.Select(prompt => prompt.Name));

        var guide = await driver.Client.GetPromptAsync("debug-gui");
        var text = string.Join("\n", guide.Messages.Select(message => Assert.IsType<TextContentBlock>(message.Content).Text));
        Assert.Contains("# Debugging WPF / Avalonia / WinForms Apps", text);
        Assert.Contains("UI tools", text, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("not yet", text, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("ui_invoke(automation_id=\"btnSave\") uses the provider's InvokePattern only", text);
        Assert.Contains("ui_click(automation_id=\"btnSave\") uses InvokePattern when available", text);
        Assert.Contains("may fall back to a guarded physical click", text);
        Assert.Contains("ui_click_at(x, y) sends a physical click at absolute screen coordinates", text);
        Assert.Contains("owned window, which must be in the foreground", text);
        Assert.DoesNotContain("Click button (coordinate) | ui_click(", text);
        Assert.DoesNotContain("automation-id clicks avoid foreground", text);

        var visual = await driver.Client.GetPromptAsync("debug-visual");
        var visualText = string.Join("\n", visual.Messages.Select(message => Assert.IsType<TextContentBlock>(message.Content).Text));
        Assert.Contains("inline WebP preview (`image/webp`)", visualText);
        Assert.Contains("text block with JSON metadata", visualText);
        Assert.Contains("`elements` index", visualText);
        Assert.Contains("\"1: Save\"", visualText);
        Assert.Contains("compact=False", visualText);
        Assert.Contains("ui_click_annotated(element_id=1)", visualText);
        Assert.DoesNotContain("PNG", visualText, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("\"image\":", visualText);

        var debug = await driver.Client.GetPromptAsync("debug");
        var debugText = string.Join("\n", debug.Messages.Select(message => Assert.IsType<TextContentBlock>(message.Content).Text));
        Assert.Contains("Windows x64", debugText);
        Assert.Contains(@".\NetCoreDbg.Mcp.Stateless.exe --legacy-compat setup --enc", debugText);
        Assert.DoesNotContain("netcoredbg-mcp setup --enc", debugText);
        Assert.Contains("resumes all threads", debugText);
        Assert.DoesNotContain("resume only that thread", debugText);
        Assert.Contains("data.currentThreadId", debugText);
        Assert.Contains("confirm RUNNING before clicks, keyboard input, dragging or scrolling", debugText);
        var stopped = Assert.Single(debugText.Split('\n'), line => line.StartsWith("| STOPPED |", StringComparison.Ordinal));
        Assert.Contains("continue_execution", stopped);
        Assert.DoesNotContain("ui_", stopped);
        Assert.Contains("A click does not confirm a breakpoint hit", text);
        Assert.Contains("get_call_stack(thread_id=N) for each stopped thread", text);
        Assert.Contains("confirm RUNNING before acting", visualText);

        var investigation = await driver.Client.GetPromptAsync("investigate", new Dictionary<string, object?>
        {
            ["symptom"] = "example symptom",
            ["app_type"] = "console",
        });
        var investigationText = string.Join("\n", investigation.Messages.Select(message => Assert.IsType<TextContentBlock>(message.Content).Text));
        Assert.Contains("example symptom", investigationText);
        await Assert.ThrowsAsync<McpProtocolException>(() => driver.Client.GetPromptAsync("investigate").AsTask());
        await Assert.ThrowsAsync<McpProtocolException>(() => driver.Client.GetPromptAsync("not-a-prompt").AsTask());
    }

    [Fact]
    public async Task ModernHost_DoesNotAdvertiseLegacyPrompts()
    {
        await using var driver = await ModernMcpProcessDriver.StartAsync();
        Assert.Null(driver.Client.ServerCapabilities?.Prompts);
        await Assert.ThrowsAsync<McpProtocolException>(() => driver.Client.ListPromptsAsync(new ListPromptsRequestParams()).AsTask());
    }
}
