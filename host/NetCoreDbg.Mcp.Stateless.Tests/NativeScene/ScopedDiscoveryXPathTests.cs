using System.Reflection;
using System.Xml;
using System.Xml.XPath;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

public sealed class ScopedDiscoveryXPathTests
{
    private static XPathNavigator SelectWindow(Func<XPathNavigator, bool>? owned = null, Func<XPathNavigator, bool>? excluded = null)
    {
        var xml = new XmlDocument();
        xml.LoadXml("<Desktop><Window><Text Name='foreign-before'/></Window><Window Name='owned'><Group><Button AutomationId='X' Name='One'/><Button AutomationId='X' Name='Two'/></Group></Window><Window><Text Name='foreign-after'/></Window></Desktop>");
        var root = xml.CreateNavigator()!.SelectSingleNode("/Desktop/Window[@Name='owned']")!;
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var bridge = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
            Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows", "win-x64", "FlaUIBridge.dll");
        var type = Assembly.LoadFrom(bridge).GetType("FlaUIBridge.Commands.ScopedDiscoveryNavigator", throwOnError: true)!;
        return (XPathNavigator)Activator.CreateInstance(type, BindingFlags.NonPublic | BindingFlags.Instance, null,
            [root, owned ?? (_ => true), excluded ?? (_ => false)], null)!;
    }

    [Theory]
    [InlineData("/Group/Button[2]", "Two")]
    [InlineData("(//*[@AutomationId='X'])[1]", "One")]
    [InlineData("//Button[@Name='Two']/preceding-sibling::Button", "One")]
    public void ReleasedExpressionsUseOnlyTheSelectedWindow(string xpath, string name) =>
        Assert.Equal(name, SelectWindow().SelectSingleNode(xpath)!.GetAttribute("Name", ""));

    [Theory]
    [InlineData("../Window")]
    [InlineData("following-sibling::Window//Text")]
    [InlineData("preceding-sibling::Window//Text")]
    [InlineData("//Text")]
    public void SiblingWindowsAreOutsideTheVirtualDocument(string xpath) =>
        Assert.Null(SelectWindow().SelectSingleNode(xpath));

    [Theory]
    [InlineData("Group")]
    [InlineData("Two")]
    public void UnreadableAncestorOrSiblingCannotYieldAnOwnedLookingMatch(string unreadable)
    {
        var navigator = SelectWindow(excluded: node =>
            node.LocalName == unreadable || node.GetAttribute("Name", "") == unreadable
                ? throw new InvalidOperationException("Unobservable root identity") : false);
        var failure = Assert.Throws<InvalidOperationException>(() => navigator.SelectSingleNode("//Button[@Name='Two']"));
        Assert.Equal("Unobservable root identity", failure.Message);
    }

    [Fact]
    public void OwnershipLossWhileSearchingProducesNoPartialResults()
    {
        var navigator = SelectWindow(node => node.GetAttribute("Name", "") != "Two");
        Assert.Throws<InvalidOperationException>(() => navigator.Select("//Button").Count);
    }
}
