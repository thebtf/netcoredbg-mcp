using System.Reflection;
using System.Text.Json;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class IntelNet8DebuggerTests
{
    private const string Net8 = """{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}""";
    private static readonly MethodInfo Request = LoadRequest();

    [Theory]
    [InlineData(Net8, null, null, null, true)]
    [InlineData(Net8, "LatestMinor", null, null, true)]
    [InlineData(Net8, "Major", null, null, false)]
    [InlineData(Net8, null, "2", null, false)]
    [InlineData(Net8, null, null, "1", false)]
    [InlineData("""{"runtimeOptions":{"rollForward":"LatestMajor","framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}""", null, null, null, false)]
    [InlineData("""{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"10.0.0"}}}""", null, null, null, false)]
    [InlineData("""{"runtimeOptions":{"includedFrameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.1"}]}}""", null, null, null, false)]
    [InlineData("""{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"8.0.0","version":"8.0.1"}}}""", null, null, null, false)]
    [InlineData("""{"runtimeOptions":{"frameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.0"},{"name":"Microsoft.AspNetCore.App","version":"8.0.0"}]}}""", null, null, null, true)]
    [InlineData("""{"runtimeOptions":{"frameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.0"},{"name":"Microsoft.AspNetCore.App","version":"9.0.0"}]}}""", null, null, null, false)]
    public void OnlyExplicitSameMajorFrameworkDependentTargetsSelectTheCompanion(
        string config, string? rollForward, string? legacyRollForward, string? prerelease, bool expected)
    {
        using var document = JsonDocument.Parse(config);
        Assert.Equal(expected, (bool)Request.Invoke(null, [document.RootElement, null, rollForward, legacyRollForward, prerelease])!);
    }

    [Theory]
    [InlineData("""{"runtimeOptions":{"rollForward":"LatestMajor"}}""", false)]
    [InlineData("""{"runtimeOptions":{"rollForwardOnNoCandidateFx":2}}""", false)]
    [InlineData("""{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"10.0.0"}}}""", false)]
    [InlineData("""{"runtimeOptions":{"additionalProbingPaths":["test-packages"]}}""", true)]
    public void DevelopmentSidecarMustNotEnableDifferentMajorOrFramework(string sidecar, bool expected)
    {
        using var main = JsonDocument.Parse(Net8);
        using var development = JsonDocument.Parse(sidecar);
        Assert.Equal(expected, (bool)Request.Invoke(null, [main.RootElement, development.RootElement, null, null, null])!);
    }

    private static MethodInfo LoadRequest()
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var host = Assembly.LoadFrom(Path.Combine(RepositoryLayout.Root, "host", "NetCoreDbg.Mcp.Stateless", "bin",
            configuration, "net8.0", "NetCoreDbg.Mcp.Stateless.dll"));
        return host.GetType("NetCoreDbg.Mcp.Stateless.IntelNet8Debugger", throwOnError: true)!
            .GetMethod("RequestsNet8", BindingFlags.Static | BindingFlags.NonPublic)!;
    }
}
