using System.Reflection;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

public sealed class DiscoveryNodeBudgetTests
{
    private static readonly Type WalkType = LoadWalkType();
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;

    private static Type LoadWalkType()
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var path = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
            Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows", "win-x64", "FlaUIBridge.dll");
        return Assembly.LoadFrom(path).GetType("FlaUIBridge.Commands.NativeUiLegacyDiscoveryCommand+DiscoveryWalk", true)!;
    }

    [Fact]
    public void TruncatedChildrenAcrossLevelsCannotReuseTheInspectionBudget()
    {
        var walk = WalkType.GetMethod("For", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [2, Type.Missing]);
        var admit = WalkType.GetMethod("TryAdmit", Instance)!.CreateDelegate<Func<bool>>(walk);
        var omit = WalkType.GetMethod("TryInspect", Instance)!.CreateDelegate<Func<bool>>(walk);
        var exclude = WalkType.GetMethod("TryExclude", Instance)!.CreateDelegate<Func<bool>>(walk);
        var fits = WalkType.GetMethod("CanInspect", Instance)!.CreateDelegate<Func<int, bool>>(walk);
        Assert.True(admit());
        for (int i = 0; i < 5117; i++) Assert.True(omit());
        Assert.True(fits(2));
        Assert.False(fits(3));
        Assert.True(exclude());
        Assert.True(admit());
        Assert.False(omit());
        Assert.False(admit());
        Assert.False(exclude());
    }

    [Theory]
    [InlineData(0, 0)]
    [InlineData(2, 2)]
    [InlineData(int.MaxValue, 1024)]
    public void IgnoredRootEdgesAreBoundedWithoutConsumingTheSelectedTreesNodeAllowance(int roots, int permittedEdges)
    {
        var walk = WalkType.GetMethod("For", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [roots, Type.Missing]);
        var exclude = WalkType.GetMethod("TryExclude", Instance)!.CreateDelegate<Func<bool>>(walk);
        var admit = WalkType.GetMethod("TryAdmit", Instance)!.CreateDelegate<Func<bool>>(walk);
        for (int i = 0; i < permittedEdges; i++) Assert.True(exclude());
        Assert.False(exclude());
        for (int i = 0; i < 4096; i++) Assert.True(admit());
        Assert.False(admit());
    }
}
