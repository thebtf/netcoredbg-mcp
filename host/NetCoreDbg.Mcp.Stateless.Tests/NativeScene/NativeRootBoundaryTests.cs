using System.Reflection;
using System.Xml;
using System.Xml.XPath;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

/// <summary>
/// Regression for the discovery root boundary: a WinForms/Avalonia modal window is a
/// separate top-level HWND of the bound process, yet UIA presents it as a child of
/// the window that owns it. These checks need no desktop: they exercise the
/// enumeration decisions and the scoped navigator over a document shaped the way
/// the failing evidence showed the live tree.
/// </summary>
public sealed class NativeRootBoundaryTests
{
    private static Assembly Bridge()
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var path = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
            Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows", "win-x64",
                "FlaUIBridge.dll");
        return Assembly.LoadFrom(path);
    }

    private static MethodInfo Static(string typeName, string method) =>
        Bridge().GetType(typeName, throwOnError: true)!
            .GetMethod(method, BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)!;

    private static bool RootCandidate(
        bool visible, uint owner, long handle, long rootAncestor, bool sized, int width, int height) =>
        (bool)Static("FlaUIBridge.Commands.NativeRootOwnership", "IsRootCandidate").Invoke(null,
            [visible, owner, 4242, handle, rootAncestor, sized, width, height])!;

    private static bool SeparateRoot(
        long elementHandle, string? elementKey, long rootHandle, string? rootKey,
        HashSet<long> handles, HashSet<string> keys) =>
        (bool)Static("FlaUIBridge.Commands.NativeRootOwnership", "IsSeparateRoot").Invoke(null,
            [elementHandle, elementKey, rootHandle, rootKey, handles, keys])!;

    [Fact]
    public void OnlyVisibleOwnedSizedWindowsBecomeDiscoveryRoots()
    {
        const long main = 100;
        const long modal = 101;

        // The live pair from the retained WinForms evidence: an owned, visible modal.
        Assert.True(RootCandidate(true, 4242, main, main, true, 520, 320));
        Assert.True(RootCandidate(true, 4242, modal, modal, true, 400, 200));

        // Hidden helpers, message-only and zero-size windows are not roots.
        Assert.False(RootCandidate(false, 4242, 200, 200, true, 400, 200));
        Assert.False(RootCandidate(true, 4242, 0, 0, true, 400, 200));
        Assert.False(RootCandidate(true, 4242, 201, 201, true, 0, 0));
        Assert.False(RootCandidate(true, 4242, 202, 202, false, 0, 0));

        // A foreign window and a child window are not roots of this process.
        Assert.False(RootCandidate(true, 9999, 203, 203, true, 400, 200));
        Assert.False(RootCandidate(true, 4242, 204, main, true, 400, 200));
    }

    [Fact]
    public void ANestedOwnedWindowIsItsOwnRootEvenInsideTheOwnersControlTree()
    {
        HashSet<long> handles = [100, 101];
        HashSet<string> keys = ["42,100", "42,101"];

        // The modal keeps its own handle: the owner's walk stops before it, the
        // modal's own walk admits it, and a control of a third window is admitted.
        Assert.True(SeparateRoot(101, null, 100, "42,100", handles, keys));
        Assert.False(SeparateRoot(100, null, 100, "42,100", handles, keys));
        Assert.False(SeparateRoot(150, null, 100, "42,100", handles, keys));

        // A window whose own handle UIA hides is still separated by its identity,
        // so the modal's marker can never be read as the main window's.
        Assert.True(SeparateRoot(0, "42,101", 100, "42,100", handles, keys));
        Assert.False(SeparateRoot(0, "42,100", 100, "42,100", handles, keys));
        Assert.False(SeparateRoot(0, null, 100, "42,100", handles, keys));
    }

    private const string NestedModalDocument =
        "<Desktop>" +
        "<Window Name='Discovery Main' AutomationId='DiscoveryMainWindow'>" +
        "<Group AutomationId='ScopedRoot'><Text AutomationId='ScopedMarker' Name='Main marker'/></Group>" +
        "<Window Name='Discovery Modal' AutomationId='DiscoveryModalWindow'>" +
        "<Group AutomationId='ScopedRoot'><Text AutomationId='ScopedMarker' Name='Modal marker'/></Group>" +
        "</Window>" +
        "</Window>" +
        "</Desktop>";

    private static XPathNavigator Navigator(string xml, string rootPath, Func<XPathNavigator, bool>? excluded)
    {
        var document = new XmlDocument();
        document.LoadXml(xml);
        var root = document.CreateNavigator()!.SelectSingleNode(rootPath)!;
        var type = Bridge().GetType("FlaUIBridge.Commands.ScopedDiscoveryNavigator", throwOnError: true)!;
        return (XPathNavigator)Activator.CreateInstance(type, BindingFlags.NonPublic | BindingFlags.Instance, null,
            [root, (Func<XPathNavigator, bool>)(_ => true), excluded ?? (_ => false)], null)!;
    }

    private static Func<XPathNavigator, bool> NestedModalOwnedByAnotherHandle =>
        node => node.GetAttribute("AutomationId", "") == "DiscoveryModalWindow";

    [Fact]
    public void TheMainWindowSelectsOnlyItsOwnMarkerWhenTheModalIsNested()
    {
        var unscoped = Navigator(NestedModalDocument, "/Desktop/Window[1]", null);
        Assert.Equal(2, unscoped.Select("//*[@AutomationId='ScopedMarker']").Count);

        var scoped = Navigator(NestedModalDocument, "/Desktop/Window[1]", NestedModalOwnedByAnotherHandle);
        var matches = new List<XPathNavigator>();
        var iterator = scoped.Select("//*[@AutomationId='ScopedMarker']");
        while (iterator.MoveNext())
            matches.Add(iterator.Current!);

        var marker = Assert.Single(matches);
        Assert.Equal("Main marker", marker.GetAttribute("Name", ""));
    }

    [Fact]
    public void TheModalSelectsItsOwnMarkerWhenItIsItsOwnRoot()
    {
        var scoped = Navigator(NestedModalDocument, "//Window[@Name='Discovery Modal']",
            NestedModalOwnedByAnotherHandle);
        var iterator = scoped.Select("//*[@AutomationId='ScopedMarker']");
        Assert.True(iterator.MoveNext());
        Assert.Equal("Modal marker", iterator.Current!.GetAttribute("Name", ""));
        Assert.False(iterator.MoveNext());
    }

    [Fact]
    public void WalkingPastANestedWindowReturnsToTheOwnersChildren()
    {
        var navigator = Navigator(NestedModalDocument, "/Desktop/Window[1]", NestedModalOwnedByAnotherHandle);
        Assert.True(navigator.MoveToFirstChild());
        Assert.Equal("Group", navigator.LocalName);
        Assert.Equal("ScopedRoot", navigator.GetAttribute("AutomationId", ""));

        // The modal is the next sibling of the group and belongs to its own root.
        Assert.False(navigator.MoveToNext());
        Assert.Equal("Group", navigator.LocalName);

        // The position must still be inside the owner so the walk can climb back.
        Assert.True(navigator.MoveToParent());
        Assert.Equal("DiscoveryMainWindow", navigator.GetAttribute("AutomationId", ""));
    }

    [Fact]
    public void AFirstChildThatIsAnotherRootIsSteppedOver()
    {
        const string xml =
            "<Desktop><Window Name='Main' AutomationId='DiscoveryMainWindow'>" +
            "<Window Name='Modal' AutomationId='DiscoveryModalWindow'><Text Name='Modal marker'/></Window>" +
            "<Group Name='Own'/>" +
            "</Window></Desktop>";
        var navigator = Navigator(xml, "/Desktop/Window[1]", NestedModalOwnedByAnotherHandle);
        Assert.True(navigator.MoveToFirstChild());
        Assert.Equal("Group", navigator.LocalName);
        Assert.False(navigator.MoveToNext());
        Assert.True(navigator.MoveToParent());
        Assert.Equal("DiscoveryMainWindow", navigator.GetAttribute("AutomationId", ""));
    }

    [Fact]
    public void WithoutASeparateRootTheNestedWindowStaysVisible()
    {
        var navigator = Navigator(NestedModalDocument, "/Desktop/Window[1]", null);
        Assert.True(navigator.MoveToFirstChild());
        Assert.Equal("Group", navigator.LocalName);
        Assert.True(navigator.MoveToNext());
        Assert.Equal("Window", navigator.LocalName);
        Assert.Equal("DiscoveryModalWindow", navigator.GetAttribute("AutomationId", ""));
    }
}
