using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// Route selection is separate from the payloads: a missing bridge selects the packaged
/// fallback, a configured bridge keeps the primary route, and a configured-but-unusable
/// bridge is reported instead of being observed as a working fallback.
/// </summary>
public sealed class NativeUiFallbackRouteTests
{
    private static JsonObject Route(string? configuredBridge, string? resolvedBridge, bool platformWindows = true,
        bool helperAvailable = true)
    {
        const string assemblyName = "NetCoreDbg.Mcp.Stateless";
        var path = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", assemblyName), assemblyName);
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
        var type = assembly.GetType(assemblyName + ".NativeUi.NativeUiFallbackDiscovery", throwOnError: true)!;
        return (JsonObject)type.GetMethod("SelectRoute", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [configuredBridge, resolvedBridge, platformWindows, helperAvailable])!;
    }

    [Theory]
    [InlineData(null)]
    [InlineData("")]
    [InlineData("   ")]
    public void NoConfiguredBridgeSelectsTheFallback(string? configured) =>
        Assert.Equal("fallback", (string)Route(configured, null)!["route"]!);

    [Theory]
    [InlineData(@"C:\tools\FlaUIBridge.exe")]
    [InlineData(@"C:\tools\FlaUIBridge.dll")]
    public void AConfiguredBridgeThatResolvesKeepsThePrimaryRoute(string resolved)
    {
        var route = Route(@"C:\tools\FlaUIBridge.exe", resolved);
        Assert.Equal("bridge", (string)route["route"]!);
        Assert.Equal(resolved, (string)route["bridge"]!);
    }

    [Theory]
    [InlineData(@"C:\tools\FlaUIBridge.exe", null)]
    [InlineData(@"C:\tools\FlaUIBridge.exe", "")]
    [InlineData(@"C:\tools\FlaUIBridge.exe", @"C:\tools\bridge.json")]
    public void AConfiguredBridgeThatDoesNotResolveFailsClosed(string configured, string? resolved)
    {
        var route = Route(configured, resolved);
        Assert.Equal("refused", (string)route["route"]!);
        Assert.Equal("UI_DISCOVERY_UNAVAILABLE", (string)route["code"]!);
        Assert.False(route.ContainsKey("bridge"));
    }

    [Fact]
    public void NoBridgeOffWindowsIsRefusedRatherThanFallback()
    {
        var route = Route(null, null, platformWindows: false);
        Assert.Equal("refused", (string)route["route"]!);
        Assert.Equal("UI_DISCOVERY_UNAVAILABLE", (string)route["code"]!);
    }

    [Fact]
    public void NoBridgeWithoutAStartableHelperIsRefused()
    {
        var route = Route(null, null, helperAvailable: false);
        Assert.Equal("refused", (string)route["route"]!);
        Assert.Equal("UI_DISCOVERY_UNAVAILABLE", (string)route["code"]!);
    }
}
