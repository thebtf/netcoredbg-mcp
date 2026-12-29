using System.Xml;
using System.Xml.XPath;
using FlaUI.Core;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

internal static partial class ScopedDiscoveryXPath
{
    internal static IReadOnlyList<AutomationElement> Select(AutomationElement root, int pid, string xpath) =>
        Select(root, pid, xpath, null);



    // Exact attribute equality needs no general XPath navigator. Traverse the same
    // control view once; other expressions keep the released navigator semantics.
    internal static IReadOnlyList<AutomationElement> Select(
        AutomationElement root, int pid, string xpath, Func<AutomationElement, bool>? otherRoot, bool firstOnly = false)
    {
        if (ReadExactPredicates(xpath) is { } predicates)
            return SelectExactAttributes(root, pid, predicates, otherRoot, firstOnly);

        bool Owned(XPathNavigator node)
        {
            return node.UnderlyingObject is AutomationElement element && WithinRoot(element, root, pid, null);
        }

        bool Separated(XPathNavigator node) =>
            otherRoot is not null && node.UnderlyingObject is AutomationElement element &&
            !element.Equals(root) && otherRoot(element);

        var navigator = new ScopedDiscoveryNavigator(new AutomationElementXPathNavigator(root), Owned, Separated);
        try
        {
            var matches = navigator.Select(xpath);
            var result = new List<AutomationElement>();
            while (matches.MoveNext())
            {
                if (result.Count >= MaximumResults) throw new InvalidOperationException("XPath result exceeds the observation limit.");
                if (matches.Current?.UnderlyingObject is not AutomationElement element)
                    throw new ArgumentException("XPath did not select an automation element.", nameof(xpath));
                if (Separated(matches.Current))
                    throw new InvalidOperationException("XPath selected another owned top-level window.");
                result.Add(element);
                if (firstOnly) break;
            }
            return result;
        }
        catch (XPathException ex)
        {
            throw new ArgumentException($"Invalid XPath: {ex.Message}", nameof(xpath), ex);
        }
    }

    internal static bool WithinRoot(AutomationElement? element, AutomationElement root, int pid, Func<AutomationElement, bool>? separate)
    {
        for (var depth = 0; depth < MaximumAncestorSteps && element is not null; depth++, element = element.Parent)
        {
            if (!element.Properties.ProcessId.TryGetValue(out var actualPid) || actualPid != pid) return false;
            if (element.Equals(root)) return true;
            if (separate?.Invoke(element) == true) return false;
        }
        return false;
    }

    private static IReadOnlyList<AutomationElement> SelectExactAttributes(
        AutomationElement root, int pid, List<(string Attribute, string Value)> predicates,
        Func<AutomationElement, bool>? otherRoot, bool firstOnly)
    {
        var walker = root.Automation.TreeWalkerFactory.GetControlViewWalker();
        var cache = NativeUiLegacyDiscoveryCommand.SelectorCache(root);
        var properties = root.Automation.PropertyLibrary.Element;
        if (predicates.Exists(p => p.Attribute == "Name")) cache.Add(properties.Name);
        if (predicates.Exists(p => p.Attribute == "ClassName")) cache.Add(properties.ClassName);

        AutomationElement? Step(AutomationElement element, bool first)
        {
            using var activation = cache.Activate();
            return first ? walker.GetFirstChild(element) : walker.GetNextSibling(element);
        }

        bool Owned(AutomationElement element)
        {
            // The supplied root predates this request. Only walker results carry its cache.
            using var activation = ReferenceEquals(element, root) ? null : cache.Activate();
            return element.Properties.ProcessId.TryGetValue(out var actual) && actual == pid;
        }

        bool Separated(AutomationElement element)
        {
            using var activation = cache.Activate();
            return otherRoot is not null && otherRoot(element);
        }

        string? Read(AutomationElement element, string attribute)
        {
            using var activation = cache.Activate();
            return attribute switch
            {
                "AutomationId" => element.Properties.AutomationId.ValueOrDefault,
                "Name" => element.Properties.Name.ValueOrDefault,
                "ClassName" => element.Properties.ClassName.ValueOrDefault,
                _ => throw new InvalidOperationException("Unsupported exact XPath attribute."),
            };
        }

        return ScopedExactAttributeTraversal.SelectPredicates(root, Step, Owned, Separated, Read, predicates,
            firstOnly, element => WithinRoot(element, root, pid, otherRoot));
    }
}

internal sealed class ScopedDiscoveryNavigator : XPathNavigator
{
    private sealed class Scope(XPathNavigator root, Func<XPathNavigator, bool> owned, Func<XPathNavigator, bool> separated)
    {
        internal readonly XPathNavigator Root = root.Clone();
        internal readonly Func<XPathNavigator, bool> Owned = owned;
        internal readonly Func<XPathNavigator, bool> Separated = separated;
        internal int RemainingMoves = ScopedDiscoveryXPath.MaximumMoves;
    }

    private readonly XPathNavigator _position;
    private readonly Scope _scope;
    internal ScopedDiscoveryNavigator(XPathNavigator root, Func<XPathNavigator, bool> owned)
        : this(root, owned, _ => false) { }
    internal ScopedDiscoveryNavigator(
        XPathNavigator root, Func<XPathNavigator, bool> owned, Func<XPathNavigator, bool> separated)
        : this(root, new Scope(root, owned, separated)) { }
    private ScopedDiscoveryNavigator(XPathNavigator position, Scope scope)
    {
        _position = position.Clone();
        _scope = scope;
        _ = Checked;
    }

    private XPathNavigator Checked => _scope.Owned(_position) ? _position :
        throw new InvalidOperationException("XPath left the selected owned subtree.");
    private bool AtRoot => _position.IsSamePosition(_scope.Root);
    private bool AfterMove(bool moved)
    {
        if (--_scope.RemainingMoves < 0) throw new InvalidOperationException("XPath traversal exceeds the observation limit.");
        if (moved) _ = Checked;
        return moved;
    }

    public override XPathNavigator Clone() => new ScopedDiscoveryNavigator(_position, _scope);
    public override bool IsSamePosition(XPathNavigator other) => other is ScopedDiscoveryNavigator scoped &&
        _scope == scoped._scope && _position.IsSamePosition(scoped._position);
    public override bool MoveTo(XPathNavigator other) => other is ScopedDiscoveryNavigator scoped && _scope == scoped._scope &&
        AfterMove(_position.MoveTo(scoped.Checked));
    public override void MoveToRoot()
    {
        if (!AfterMove(_position.MoveTo(_scope.Root))) throw new InvalidOperationException("XPath root is unavailable.");
    }

    // FlaUI stops at the root on MoveToParent, but its sibling methods do not stop there.
    public override bool MoveToNext() => !AtRoot && StepSibling(forward: true);
    public override bool MoveToPrevious() => !AtRoot && StepSibling(forward: false);
    public override bool MoveToParent() => !AtRoot && AfterMove(Checked.MoveToParent());

    /// <summary>
    /// Steps over a sibling that is another live top-level window of the bound
    /// process, so that window's subtree is never entered from this root. A failed
    /// step leaves the position exactly where it started, as <see cref="MoveToNext"/>
    /// and <see cref="MoveToPrevious"/> promise.
    /// </summary>
    private bool StepSibling(bool forward)
    {
        var start = _position.Clone();
        if (--_scope.RemainingMoves < 0) throw new InvalidOperationException("XPath traversal exceeds the observation limit.");
        while (forward ? _position.MoveToNext() : _position.MoveToPrevious())
        {
            if (--_scope.RemainingMoves < 0) throw new InvalidOperationException("XPath traversal exceeds the observation limit.");
            if (!_scope.Separated(Checked)) return true;
        }

        _position.MoveTo(start);
        return false;
    }

    /// <summary>
    /// Descends only into this root's own controls. A direct child that is another
    /// live top-level window is stepped over; when every child belongs elsewhere the
    /// position returns to this same node and the descent reports no children.
    /// </summary>
    public override bool MoveToFirstChild()
    {
        if (!AfterMove(_position.MoveToFirstChild()))
            return false;
        while (_scope.Separated(_position))
        {
            if (!AfterMove(_position.MoveToNext()))
            {
                // Only direct children were traversed, so one step restores the node.
                _ = _position.MoveToParent();
                return false;
            }
        }

        return true;
    }

    public override bool MoveToFirstAttribute() => AfterMove(Checked.MoveToFirstAttribute());
    public override bool MoveToNextAttribute() => AfterMove(Checked.MoveToNextAttribute());
    public override bool MoveToAttribute(string localName, string namespaceUri) => AfterMove(Checked.MoveToAttribute(localName, namespaceUri));
    public override bool MoveToFirstNamespace(XPathNamespaceScope namespaceScope) => false;
    public override bool MoveToNextNamespace(XPathNamespaceScope namespaceScope) => false;
    public override bool MoveToId(string id) => false;
    public override string GetAttribute(string localName, string namespaceUri) => Checked.GetAttribute(localName, namespaceUri);
    public override object? UnderlyingObject => Checked.UnderlyingObject;
    public override string BaseURI => _position.BaseURI;
    public override bool IsEmptyElement => Checked.IsEmptyElement;
    public override string LocalName => Checked.LocalName;
    public override string Name => Checked.Name;
    public override string NamespaceURI => _position.NamespaceURI;
    public override XmlNameTable NameTable => _position.NameTable;
    public override XPathNodeType NodeType => AtRoot ? XPathNodeType.Root : Checked.NodeType;
    public override string Prefix => _position.Prefix;
    public override string Value => Checked.Value;
}
