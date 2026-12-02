using System.Xml;
using System.Xml.XPath;
using FlaUI.Core;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

internal static class ScopedDiscoveryXPath
{
    internal static IReadOnlyList<AutomationElement> Select(AutomationElement root, int pid, string xpath)
    {
        bool Owned(XPathNavigator node)
        {
            var element = node.UnderlyingObject as AutomationElement;
            for (var depth = 0; depth < 256 && element is not null; depth++)
            {
                if (!element.Properties.ProcessId.IsSupported || element.Properties.ProcessId.Value != pid) return false;
                if (element.Equals(root)) return true;
                element = element.Parent;
            }
            return false;
        }

        var navigator = new ScopedDiscoveryNavigator(new AutomationElementXPathNavigator(root), Owned);
        try
        {
            var matches = navigator.Select(xpath);
            var result = new List<AutomationElement>();
            while (matches.MoveNext())
            {
                if (result.Count >= 4096) throw new InvalidOperationException("XPath result exceeds the observation limit.");
                if (matches.Current?.UnderlyingObject is not AutomationElement element)
                    throw new ArgumentException("XPath did not select an automation element.", nameof(xpath));
                result.Add(element);
            }
            return result;
        }
        catch (XPathException ex)
        {
            throw new ArgumentException($"Invalid XPath: {ex.Message}", nameof(xpath), ex);
        }
    }
}

internal sealed class ScopedDiscoveryNavigator : XPathNavigator
{
    private sealed class Scope(XPathNavigator root, Func<XPathNavigator, bool> owned)
    {
        internal readonly XPathNavigator Root = root.Clone();
        internal readonly Func<XPathNavigator, bool> Owned = owned;
        internal int RemainingMoves = 32_768;
    }

    private readonly XPathNavigator _position;
    private readonly Scope _scope;
    internal ScopedDiscoveryNavigator(XPathNavigator root, Func<XPathNavigator, bool> owned) : this(root, new Scope(root, owned)) { }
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
    public override bool MoveToNext() => !AtRoot && AfterMove(Checked.MoveToNext());
    public override bool MoveToPrevious() => !AtRoot && AfterMove(Checked.MoveToPrevious());
    public override bool MoveToParent() => !AtRoot && AfterMove(Checked.MoveToParent());
    public override bool MoveToFirstChild() => AfterMove(Checked.MoveToFirstChild());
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
