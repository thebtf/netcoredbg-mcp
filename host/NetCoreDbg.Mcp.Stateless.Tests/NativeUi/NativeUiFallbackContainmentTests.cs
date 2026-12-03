using System.Reflection;
using System.Runtime.Loader;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

/// <summary>
/// The ownership boundary of the bridge-less reader, decided without a desktop. UIA can
/// present a window the selected root owns as a child row of that root, and can just as
/// well present an unrelated top-level window of the same process below it; the two must
/// not be treated alike. The reference trace fixes the first case: an owned modal dialog
/// is real content of the selected fallback root, so it must not be silently dropped.
/// </summary>
public sealed class NativeUiFallbackContainmentTests
{
    private const long Root = 100;

    private static MethodInfo Containment(string name)
    {
        const string assemblyName = "NetCoreDbg.Mcp.Stateless";
        var path = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", assemblyName), assemblyName);
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
        return assembly.GetType(assemblyName + ".NativeUi.NativeUiFallbackContainment", throwOnError: true)!
            .GetMethod(name, BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)
            ?? throw new InvalidOperationException($"NativeUiFallbackContainment.{name} is missing.");
    }

    private static bool IsContent(long handle, long topLevelAncestor, params long[] ownerChain) =>
        (bool)Containment("IsContent").Invoke(null, [handle, topLevelAncestor, Root, ownerChain])!;

    [Fact]
    public void TheRootItselfAndProviderNodesWithoutAWindowAreContent()
    {
        Assert.True(IsContent(Root, Root));
        Assert.True(IsContent(0, 400, 500));
    }

    [Fact]
    public void AControlInsideTheRootWindowIsContent()
    {
        // A WinForms control has its own HWND but its top-level ancestor is the root.
        Assert.True(IsContent(200, Root));
        Assert.True(IsContent(201, Root, 300));
    }

    [Fact]
    public void AnOwnedModalDialogOfTheRootIsContentNotForeign()
    {
        // The retained reference trace: the modal is a child row of the selected root.
        Assert.True(IsContent(300, 300, Root));
        Assert.True(IsContent(301, 301, 300, Root));
    }

    [Fact]
    public void AnotherLiveTopLevelWindowOfTheSameProcessIsNotContent()
    {
        // A second top-level window that this root neither contains nor owns: its
        // controls must not be reported as the selected root's content.
        Assert.False(IsContent(400, 400));
        Assert.False(IsContent(400, 400, 500, 501));
    }

    [Fact]
    public void AnOwnedWindowThatIsNotOwnedByTheRootStaysForeign() =>
        // The modal belongs to another top-level window of the same process.
        Assert.False(IsContent(300, 300, 400));
}
