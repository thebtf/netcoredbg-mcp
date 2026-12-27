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

    private static object Classify(
        long elementHandle, string? elementKey, long rootHandle, string? rootKey,
        HashSet<long> handles, HashSet<string> keys, bool handlesComplete = true, bool keysComplete = true) =>
        Static("FlaUIBridge.Commands.NativeRootOwnership", "Classify").Invoke(null,
            [elementHandle, elementKey, rootHandle, rootKey, handles, keys, handlesComplete, keysComplete])!;

    private const long Main = 100;
    private const long Modal = 101;
    private const long Third = 150;
    private const string MainKey = "42,100";
    private const string ModalKey = "42,101";

    private static HashSet<long> Handles => [Main, Modal];

    private static HashSet<string> Keys => [MainKey, ModalKey];

    private static IEnumerable<string[]> ReadBranches(Queue<string> parents, Func<string, string[]> read) =>
        (IEnumerable<string[]>)Static("FlaUIBridge.Commands.OwnedChildBatch", "Read")
            .MakeGenericMethod(typeof(string), typeof(string[])).Invoke(null, [parents, read])!;

    [Fact]
    public void WindowSearchKeepsLateDuplicatesAndDoesNotEnterAnExcludedRoot()
    {
        var pending = new Queue<string>(["main"]);
        string[] Children(string window) => window switch
        {
            "main" => ["first", "second", "modal", "third", "fourth", "last"],
            "modal" => throw new InvalidOperationException("Foreign window"),
            "first" or "last" => ["editor"],
            _ => [],
        };

        var matches = new List<string>();
        foreach (var children in ReadBranches(pending, Children))
        {
            foreach (var child in children)
            {
                if (child == "modal") continue;
                if (child == "editor") matches.Add(child);
                pending.Enqueue(child);
            }
        }
        Assert.Equal(["editor", "editor"], matches);
    }

    [Fact]
    public void AnUnreadablePeerCannotLeaveAnApparentlyUniqueMatch()
    {
        var pending = new Queue<string>(["first", "second"]);
        var branches = ReadBranches(pending, window => window == "first"
            ? ["editor"] : throw new InvalidOperationException("Provider lost"));
        Assert.Throws<InvalidOperationException>(() => branches.ToArray());
    }

    [Fact]
    public void TwoMatchesProveAmbiguityBeforeALaterBranchFails()
    {
        var pending = new Queue<string>(["first", "second"]);
        var branches = ReadBranches(pending, window => window == "first"
            ? ["Save", "Save"] : throw new InvalidOperationException("Provider lost"));
        Assert.Equal(["Save", "Save"], branches.SelectMany(items => items).Take(2));
    }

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
        // The modal keeps its own handle: the owner's walk stops before it, the
        // modal's own walk admits it, and a control of a third window is admitted.
        Assert.Equal("SeparateRoot", Classify(Modal, null, Main, MainKey, Handles, Keys)!.ToString());
        Assert.Equal("Owned", Classify(Main, null, Main, MainKey, Handles, Keys)!.ToString());
        Assert.Equal("Owned", Classify(Third, null, Main, MainKey, Handles, Keys)!.ToString());

        // A window whose own handle UIA hides is still separated by its identity,
        // so the modal's marker can never be read as the main window's.
        Assert.Equal("SeparateRoot", Classify(0, ModalKey, Main, MainKey, Handles, Keys)!.ToString());
        Assert.Equal("Owned", Classify(0, MainKey, Main, MainKey, Handles, Keys)!.ToString());
    }

    [Fact]
    public void AnUnreadableIdentityIsNeverOwnership()
    {
        // Neither identity readable: nothing establishes the element as this root's
        // content, so the decision is Unknown and the caller refuses the observation.
        Assert.Equal("Unknown", Classify(0, null, Main, MainKey, Handles, Keys)!.ToString());

        // Absence from the enumerated roots proves ownership only when that
        // enumeration recorded every root. A root whose identity was unreadable at
        // enumeration time leaves an unidentified element unprovable, not owned.
        Assert.Equal("Unknown", Classify(Third, null, Main, MainKey, Handles, Keys, handlesComplete: false)!
            .ToString());
        Assert.Equal("Unknown", Classify(0, "42,150", Main, MainKey, Handles, Keys, keysComplete: false)!.ToString());

        // A readable element with a complete enumeration and no positive match is
        // ordinary content of the root being walked.
        Assert.Equal("Owned", Classify(Third, "42,150", Main, MainKey, Handles, Keys)!.ToString());
    }

    [Fact]
    public void ContradictingIdentitiesAreUnreadableRatherThanOwned()
    {
        // The handle says "this root", the runtime identity says "that enumerated
        // root". Neither witness wins: the identity is contradictory, so ownership
        // cannot be established and the observation is refused.
        Assert.Equal("Unknown", Classify(Main, ModalKey, Main, MainKey, Handles, Keys)!.ToString());
        Assert.Equal("Unknown", Classify(Modal, MainKey, Main, MainKey, Handles, Keys)!.ToString());

        // Agreement keeps the verdict, including when only one witness can speak.
        Assert.Equal("SeparateRoot", Classify(Modal, ModalKey, Main, MainKey, Handles, Keys)!.ToString());
        Assert.Equal("SeparateRoot", Classify(Modal, null, Main, null, Handles, Keys)!.ToString());
        Assert.Equal("Owned", Classify(Third, "42,150", Main, null, Handles, Keys)!.ToString());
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
