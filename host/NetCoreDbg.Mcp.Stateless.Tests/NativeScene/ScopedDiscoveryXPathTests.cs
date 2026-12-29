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

    private static Type BridgeType(string name)
    {
        var configuration = new DirectoryInfo(AppContext.BaseDirectory).Parent!.Name;
        var path = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_BRIDGE_ASSEMBLY") ??
            Path.Combine(RepositoryLayout.Root, "bridge", "bin", configuration, "net8.0-windows", "win-x64",
                "FlaUIBridge.dll");
        return Assembly.LoadFrom(path).GetType(name, throwOnError: true)!;
    }

    [Theory]
    [InlineData("//*[@AutomationId='ScopedMarker']", "AutomationId", "ScopedMarker")]
    [InlineData("//*[@Name=\"Main marker\"]", "Name", "Main marker")]
    [InlineData("  //*[@ClassName='TextBlock']  ", "ClassName", "TextBlock")]
    public void OneAttributeEqualityKeepsItsMeaningOnTheExactTraversal(string xpath, string attribute, string value)
    {
        var parse = BridgeType("FlaUIBridge.Commands.ScopedDiscoveryXPath")
            .GetMethod("TryReadExactAttributePredicate", BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)!;
        object?[] arguments = [xpath, null, null];
        Assert.True((bool)parse.Invoke(null, arguments)!);
        Assert.Equal(attribute, arguments[1]);
        Assert.Equal(value, arguments[2]);
    }

    [Theory]
    [InlineData("//Button[@AutomationId='X']")]
    [InlineData("//*[@Name='']")]
    [InlineData("\u00a0//*[@Name='X']")]
    [InlineData("//*[@AutomationId='X'][1]")]
    [InlineData("(//*[@AutomationId='X'])[1]")]
    [InlineData("//*[@AutomationId='X']/Group")]
    [InlineData("/Group/Button[2]")]
    [InlineData("//*[@AutomationId!='X']")]
    [InlineData("//*[@ControlType='Button']")]
    [InlineData("//*[contains(@Name,'X')]")]
    [InlineData("//*[@AutomationId='X]]")]
    [InlineData("//*[@AutomationId='X' or @Name='Y']")]
    [InlineData("//*[@AutomationId='X' and @Name!='Y']")]
    [InlineData("//*[@AutomationId='X' and @Name='Y' or @Name='Z']")]
    [InlineData("//*[@AutomationId='X' and @ControlType='Button']")]
    [InlineData("//*[@AutomationId='X' and @Name='Y'][1]")]
    [InlineData("//*[@AutomationId='X' and @Name='Y\"]")]
    [InlineData("//*[@AutomationId='X' and ]")]
    public void ExpressionsOutsideExactConjunctionsKeepTheGeneralNavigator(string xpath) =>
        Assert.Null(ParsePredicates(xpath));

    private static List<(string Attribute, string Value)>? ParsePredicates(string xpath) =>
        (List<(string, string)>?)BridgeType("FlaUIBridge.Commands.ScopedDiscoveryXPath")
            .GetMethod("ReadExactPredicates", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [xpath]);

    [Fact]
    public void QuotesAndConjunctionTextInsideLiteralsArePreserved()
    {
        var predicates = ParsePredicates("//*[@Name=\"A's and B\" and @ClassName='a\"b' and @AutomationId='x=y']");
        Assert.Equal([("Name", "A's and B"), ("ClassName", "a\"b"), ("AutomationId", "x=y")], predicates);
    }

    [Fact]
    public void PointerConjunctionRequiresBothAttributesOnEachOwnedMatch()
    {
        const string xpath = "//*[@AutomationId='PointerTarget' and @Name='Pointer target']";
        var predicates = ParsePredicates(xpath);
        Assert.NotNull(predicates);
        var (children, siblings) = Relations(Scene());
        var asked = new List<string>();
        string Read(string node, string attribute) => attribute switch
        {
            "AutomationId" when node != "Row1" => "PointerTarget",
            "Name" when node is "Row1" or "MarkerTop" or "MarkerNested" or "MarkerForeign" => "Pointer target",
            _ => "other",
        };
        var select = BridgeType("FlaUIBridge.Commands.ScopedExactAttributeTraversal")
            .GetMethod("SelectPredicates", BindingFlags.NonPublic | BindingFlags.Static)!.MakeGenericMethod(typeof(string));
        var matches = (IReadOnlyList<string>)select.Invoke(null,
        [
            "ScopedRoot", Traversal(children, siblings, asked), (Func<string, bool>)(_ => true),
            (Func<string, bool>)(node => node == "ForeignKey"), (Func<string, string, string>)Read,
            predicates, false, (Func<string, bool>)(_ => true),
        ])!;
        Assert.Equal(["MarkerTop", "MarkerNested"], matches);
        Assert.DoesNotContain("first:ForeignKey", asked);
    }

    /// <summary>
    /// A fake control-view tree over the real cursor protocol: <c>step(node, true)</c> is
    /// the first child of <c>node</c>, <c>step(node, false)</c> is the next sibling of
    /// <c>node</c>. Siblings are declared per node, so repeated AutomationIds stay distinct
    /// elements and every provider step is recorded for the assertions below.
    /// </summary>
    private static Func<string, bool, string?> Traversal(
        Dictionary<string, string[]> childrenOf,
        Dictionary<string, string> siblingsOf,
        List<string> asked)
    {
        return (node, first) =>
        {
            asked.Add(first ? $"first:{node}" : $"next:{node}");
            return first ? childrenOf.GetValueOrDefault(node)?.FirstOrDefault() : siblingsOf.GetValueOrDefault(node);
        };
    }

    /// <summary>The scene's graph as both relations, so one declaration drives the fake.</summary>
    private static (Dictionary<string, string[]> Children, Dictionary<string, string> Siblings) Relations(
        Dictionary<string, string[]> graph)
    {
        var siblings = new Dictionary<string, string>();
        foreach (var list in graph.Values)
            for (var index = 1; index < list.Length; index++)
                siblings.Add(list[index - 1], list[index]);
        return (graph, siblings);
    }

    private static MethodInfo ExactSelect() =>
        BridgeType("FlaUIBridge.Commands.ScopedExactAttributeTraversal")
            .GetMethod("Select", BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)!
            .MakeGenericMethod(typeof(string));

    private static IReadOnlyList<string> Run(
        IReadOnlyDictionary<string, string[]> graph,
        Func<string, bool, string?> step,
        Func<string, string?> read,
        Func<string, bool>? separated = null,
        bool firstOnly = false,
        string expected = "ScopedMarker", Func<string, bool>? stillRooted = null) =>
        (IReadOnlyList<string>)ExactSelect().Invoke(null,
        [
            "ScopedRoot",
            step,
            (Func<string, bool>)(_ => true),
            separated ?? (_ => false),
            read,
            expected,
            firstOnly,
            stillRooted ?? (_ => true),
        ])!;

    private static Dictionary<string, string[]> Scene() => new()
    {
        // Two distinct elements carry the same AutomationId, as the fixture does: one
        // directly under the root, one realized deep inside a grid.
        ["ScopedRoot"] = ["title", "MarkerTop", "SelectedGrid", "ForeignKey"],
        ["title"] = [],
        ["MarkerTop"] = [],
        ["SelectedGrid"] = ["Row1", "Row2", "MarkerNested"],
        ["Row1"] = [],
        ["Row2"] = [],
        ["MarkerNested"] = [],
        ["MarkerForeign"] = [],
        ["ForeignKey"] = ["MarkerForeign"],
    };

    [Fact]
    public void DocumentOrderAndTheOwnedCountSurviveALazyWalk()
    {
        var read = new List<string>();
        var (children, siblings) = Relations(Scene());
        var matches = Run((IReadOnlyDictionary<string, string[]>)Scene(),
            Traversal(children, siblings, []), node =>
        {
            read.Add(node);
            return node.StartsWith("Marker", StringComparison.Ordinal) ? "ScopedMarker" : string.Empty;
        });

        // Document order. Without a root boundary supplied, the third marker is counted
        // too: it is in the bound process, so the process check cannot exclude it and only
        // the boundary can. The next test shows that exclusion.
        Assert.Equal(["MarkerTop", "MarkerNested", "MarkerForeign"], matches);

        // The root is XPathNodeType.Root for the navigator: never compared, never returned.
        Assert.DoesNotContain("ScopedRoot", read);
        Assert.Equal(["title", "MarkerTop", "SelectedGrid", "Row1", "Row2", "MarkerNested", "ForeignKey", "MarkerForeign"],
            read);
    }

    [Fact]
    public void ASeparateRootIsSteppedOverWithoutReadingItOrItsSubtree()
    {
        var read = new List<string>();
        var (children, siblings) = Relations(Scene());
        var matches = Run((IReadOnlyDictionary<string, string[]>)Scene(),
            Traversal(children, siblings, []),
            node => { read.Add(node); return node.StartsWith("Marker", StringComparison.Ordinal) ? "ScopedMarker" : string.Empty; },
            node => node == "ForeignKey");

        // The foreign marker would match, but the separate root is stepped over whole.
        Assert.Equal(["MarkerTop", "MarkerNested"], matches);
        Assert.DoesNotContain("ForeignKey", read);
        Assert.DoesNotContain("MarkerForeign", read);
    }

    [Fact]
    public void FirstOnlyStopsBeforeTheLaterSiblingsAreEverAskedFor()
    {
        var asked = new List<string>();
        var graph = new Dictionary<string, string[]>
        {
            ["ScopedRoot"] = ["head", "tail1", "tail2", "tail3"],
            ["head"] = ["MarkerDeep"],
            ["MarkerDeep"] = [],
            ["tail1"] = [],
            ["tail2"] = [],
            ["tail3"] = [],
        };
        var (children, siblings) = Relations(graph);
        var matches = Run(graph, Traversal(children, siblings, asked),
            node => node == "MarkerDeep" ? "ScopedMarker" : null, firstOnly: true);

        Assert.Equal(["MarkerDeep"], matches);
        Assert.Equal(["first:ScopedRoot", "first:head"], asked);
    }

    [Fact]
    public void APositiveMatchMustStillBelongToTheSelectedRoot()
    {
        var graph = Scene();
        var (children, siblings) = Relations(graph);
        var observed = new List<string>();
        var failure = Assert.Throws<TargetInvocationException>(() => Run(graph, Traversal(children, siblings, []),
            node => node == "MarkerTop" ? "ScopedMarker" : null, firstOnly: true,
            stillRooted: node => { observed.Add(node); return false; }));
        Assert.IsType<InvalidOperationException>(failure.InnerException);
        Assert.Equal(["MarkerTop"], observed);
    }

    [Theory]
    [InlineData(255, true)]
    [InlineData(256, false)]
    public void ExactPredicatesUseTheSameAncestryLimitAsTheNavigator(int depth, bool reachable)
    {
        var graph = new Dictionary<string, string[]>();
        var parent = "ScopedRoot";
        for (var i = 0; i < depth; i++)
        {
            var next = $"level{i}";
            graph[parent] = [next];
            parent = next;
        }
        graph[parent] = [];
        var (children, siblings) = Relations(graph);
        IReadOnlyList<string> Select() => Run(graph, Traversal(children, siblings, []), node => node == parent ? "ScopedMarker" : null, firstOnly: true);
        if (reachable) Assert.Equal([parent], Select());
        else Assert.IsType<InvalidOperationException>(Assert.Throws<TargetInvocationException>(() => Select()).InnerException);
    }

    [Fact]
    public void TheBudgetStopsAWideLevelInsteadOfReadingItWhole()
    {
        // Far more siblings than the ceiling allows, each its own provider call.
        var width = 40_000;
        var children = Enumerable.Range(0, width).Select(index => $"child{index}").ToArray();
        var graph = new Dictionary<string, string[]> { ["ScopedRoot"] = children };
        foreach (var child in children) graph[child] = [];
        var asked = new List<string>();
        var (relations, siblingsOf) = Relations(graph);

        var failure = Assert.Throws<TargetInvocationException>(() =>
            Run(graph, Traversal(relations, siblingsOf, asked), _ => string.Empty));

        // Exhaustion refuses the read: no partial match set is ever published.
        var inner = Assert.IsType<InvalidOperationException>(failure.InnerException);
        Assert.Equal("XPath traversal exceeds the observation limit.", inner.Message);
        Assert.Equal(ScopedMaximumMoves(), asked.Count);
        Assert.True(asked.Count < width);
    }

    private static int ScopedMaximumMoves() =>
        (int)BridgeType("FlaUIBridge.Commands.ScopedDiscoveryXPath")
            .GetField("MaximumMoves", BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Static)!
            .GetRawConstantValue()!;
}
