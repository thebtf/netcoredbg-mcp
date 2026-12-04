using System.Reflection;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class ThemeRecoveryTests
{
    private static readonly Lazy<MethodInfo> ApplyTheme = new(() =>
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var bridge = Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows");
        var path = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
            new[] { Path.Combine(bridge, "win-x64", "FlaUIBridge.dll"), Path.Combine(bridge, "FlaUIBridge.dll") }
                .First(File.Exists);
        return Assembly.LoadFrom(path).GetType("FlaUIBridge.Commands.SystemEventCommands", throwOnError: true)!
            .GetMethod("ApplyTheme", BindingFlags.NonPublic | BindingFlags.Static)!;
    });

    [Theory]
    [InlineData("other", "unsupported", "Unsupported event. Supported events: theme_change")]
    [InlineData(" THEME_CHANGE ", "unsupported", "Unsupported mode. Supported modes: toggle, light, dark")]
    [InlineData("theme_change", null, "No debug session is active. Start debugging first.")]
    [InlineData(" Theme_Change ", " DaRk ", "No debug session is active. Start debugging first.")]
    public async Task LegacyTheme_ValidatesBeforeRefusingIdle(string name, string? mode, string expected)
    {
        await using var driver = await ModernMcpProcessDriver.StartAsync(new ModernMcpStartOptions(
            ClientProtocolVersion: "2025-11-25", HostArguments: ["--legacy-compat"]));
        var args = new JsonObject { ["event"] = name };
        if (mode is not null) args["mode"] = mode;
        var response = await driver.CallToolRawAsync("ui_send_system_event", args, new JsonObject(), new RequestId("theme-idle"));
        var payload = ModernMcpProcessDriver.LegacyPayload(ModernMcpProcessDriver.RequireResult(response));
        Assert.Equal(expected, (string?)payload?["error"]);
        Assert.Equal("idle", (string?)payload?["state"]);
        Assert.False(payload!.ContainsKey("data"));
    }

    [Theory]
    [InlineData("write")]
    [InlineData("flush")]
    [InlineData("broadcast")]
    public void InterruptedTheme_RestoresOriginalKindsAndValues(string failure)
    {
        object? apps = "custom";
        object? system = null;
        var flushes = 0;
        var observations = new List<(object?, object?)>();
        Action setApps = () => apps = 0;
        Action setSystem = () =>
        {
            if (failure == "write") throw new IOException("second write failed");
            system = 0;
        };
        Action flush = () =>
        {
            if (++flushes == 1 && failure == "flush") throw new IOException("flush failed");
        };
        Action broadcast = () =>
        {
            observations.Add((apps, system));
            if (observations.Count == 1 && failure == "broadcast") throw new IOException("delivery uncertain");
        };
        Action restoreApps = () => apps = "custom";
        Action restoreSystem = () => system = null;

        var outcome = Assert.IsType<InvalidOperationException>(Assert.Throws<TargetInvocationException>(() =>
            ApplyTheme.Value.Invoke(null, ["light", "dark", setApps, setSystem, flush, broadcast, restoreApps, restoreSystem]))
            .InnerException);
        Assert.Contains("registry rolled back to light", outcome.Message, StringComparison.Ordinal);
        Assert.Equal("custom", apps);
        Assert.Null(system);
        if (failure == "broadcast")
            Assert.Equal(new (object?, object?)[] { (0, 0), ("custom", null) }, observations);
        else
            Assert.Empty(observations);
    }

    [Fact]
    public void FailedFirstRestoration_DoesNotPreventRestoringTheOtherValue()
    {
        var system = 1;
        var deliveries = 0;
        Action setApps = static () => { };
        Action setSystem = () => system = 0;
        Action flush = static () => { };
        Action broadcast = () =>
        {
            if (++deliveries == 1) throw new IOException("broadcast failed");
        };
        Action restoreApps = static () => throw new UnauthorizedAccessException("first rollback failed");
        Action restoreSystem = () => system = 1;
        var outcome = Assert.IsType<InvalidOperationException>(Assert.Throws<TargetInvocationException>(() =>
            ApplyTheme.Value.Invoke(null, ["light", "dark", setApps, setSystem, flush, broadcast, restoreApps, restoreSystem]))
            .InnerException);
        Assert.Contains("rollback could not be confirmed", outcome.Message, StringComparison.Ordinal);
        Assert.Equal(1, system);
        Assert.Collection(Assert.IsType<AggregateException>(outcome.InnerException).InnerExceptions,
            primary => Assert.IsType<IOException>(primary),
            rollback => Assert.IsType<UnauthorizedAccessException>(rollback));
    }
}
