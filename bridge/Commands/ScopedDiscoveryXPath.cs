using System.Xml;
using System.Xml.XPath;
using FlaUI.Core;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

internal static class ScopedDiscoveryXPath
{
    internal static IReadOnlyList<AutomationElement> Select(AutomationElement root, int pid, string xpath) =>
        Select(root, pid, xpath, null);

    internal const int MaximumMoves = 32_768;
    internal const int MaximumResults = 4_096;
    internal const int MaximumAncestorSteps = 256;

    // Exact attribute equality needs no general XPath navigator. Traverse the same
    // control view once; other expressions keep the released navigator semantics.
    internal static IReadOnlyList<AutomationElement> Select(
        AutomationElement root, int pid, string xpath, Func<AutomationElement, bool>? otherRoot, bool firstOnly = false)
    {
        if (TryReadExactAttributePredicate(xpath, out var attribute, out var value))
            return SelectExactAttribute(root, pid, attribute, value, otherRoot, firstOnly);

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

    /// <summary>
    /// Answers one descendant attribute equality over the same control-view subtree the
    /// released navigator walks, through that navigator's own child step.
    /// </summary>
    private static IReadOnlyList<AutomationElement> SelectExactAttribute(
        AutomationElement root, int pid, string attribute, string expected,
        Func<AutomationElement, bool>? otherRoot, bool firstOnly)
    {
        var walker = root.Automation.TreeWalkerFactory.GetControlViewWalker();
        return ScopedExactAttributeTraversal.Select(
            root,
            (element, first) => first ? walker.GetFirstChild(element) : walker.GetNextSibling(element),
            element => element.Properties.ProcessId.TryGetValue(out var elementPid) && elementPid == pid,
            element => otherRoot is not null && otherRoot(element),
            element => attribute switch
            {
                // The navigator reports an unset automation property as the empty
                // string, so a predicate on it compares against the same value here.
                "AutomationId" => element.Properties.AutomationId.ValueOrDefault ?? string.Empty,
                "Name" => element.Properties.Name.ValueOrDefault ?? string.Empty,
                "ClassName" => element.Properties.ClassName.ValueOrDefault ?? string.Empty,
                _ => string.Empty,
            },
            expected,
            firstOnly,
            element => WithinRoot(element, root, pid, otherRoot));
    }

    /// <summary>
    /// Accepts exactly one descendant step carrying one attribute equality —
    /// <c>//*[@Attribute='value']</c>, either quote. Another step, a second predicate,
    /// a positional index, a non-equality operator, an attribute the released navigator
    /// does not expose, or a value this parser cannot delimit keeps the general
    /// navigator, so no released expression changes meaning by taking this path.
    /// </summary>
    internal static bool TryReadExactAttributePredicate(string xpath, out string attribute, out string expected)
    {
        attribute = string.Empty;
        expected = string.Empty;
        const string prefix = "//*[@";
        var expression = xpath.AsSpan().Trim(" \t\r\n");
        if (!expression.StartsWith(prefix, StringComparison.Ordinal) || expression[^1] != ']')
            return false;

        var inner = expression[prefix.Length..^1];
        var equals = inner.IndexOf('=');
        if (equals <= 0)
            return false;

        var name = inner[..equals] switch
        {
            "AutomationId" => "AutomationId",
            "Name" => "Name",
            "ClassName" => "ClassName",
            _ => null,
        };
        if (name is null) return false;

        var quoted = inner[(equals + 1)..];
        if (quoted.Length <= 2)
            return false;
        var quote = quoted[0];
        if (quote is not ('\'' or '"') || quoted[^1] != quote)
            return false;

        var value = quoted[1..^1];
        if (value.Length > 1_024 || value.Contains('[') || value.Contains(']') || value.Contains(quote))
            return false;

        attribute = name;
        expected = value.ToString();
        return true;
    }
}

/// <summary>
/// One lazy preorder walk over a scoped subtree answering a single attribute equality, in
/// document order. Each provider step is charged before it is asked for, and a cursor is
/// retained only while a deeper level is unfinished, so a wide level costs one sibling
/// step at a time rather than a materialized child list.
/// <para>
/// Ownership is proven once per visited node: by the descent that produced it plus one
/// process read. A parent in the bound process contributes children of that process only,
/// so an admitted child reaches the root through bound-process parents — what the
/// navigator re-proves by walking ancestors. A node of another enumerated root is stepped
/// over with its subtree, as the navigator declines to enter such a child. Exhaustion
/// throws, so a bounded walk never reports a partial match set as a complete one.
/// </para>
/// </summary>
internal static class ScopedExactAttributeTraversal
{
    internal static IReadOnlyList<T> Select<T>(
        T root,
        Func<T, bool, T?> step,
        Func<T, bool> owned,
        Func<T, bool> separated,
        Func<T, string?> readAttribute,
        string expected,
        bool firstOnly, Func<T, bool> stillRooted) where T : class
    {
        var result = new List<T>();
        var moves = 0;

        T? Move(T from, bool firstChild, int depth)
        {
            while (true)
            {
                if (++moves > ScopedDiscoveryXPath.MaximumMoves)
                    throw new InvalidOperationException("XPath traversal exceeds the observation limit.");
                var next = step(from, firstChild);
                if (next is null) return null;
                if (depth >= ScopedDiscoveryXPath.MaximumAncestorSteps || !owned(next)) throw new InvalidOperationException("XPath left the selected owned subtree.");
                if (!separated(next)) return next;
                from = next;
                firstChild = false;
            }
        }

        if (!owned(root)) throw new InvalidOperationException("XPath left the selected owned subtree.");
        var ancestors = new Stack<T>();
        var node = Move(root, true, 1); // The navigator's root is not an XPath element.
        while (node is not null)
        {
            if (string.Equals(readAttribute(node), expected, StringComparison.Ordinal))
            {
                if (result.Count >= ScopedDiscoveryXPath.MaximumResults)
                    throw new InvalidOperationException("XPath result exceeds the observation limit.");
                if (!stillRooted(node)) throw new InvalidOperationException("XPath left the selected owned subtree.");
                result.Add(node);
                if (firstOnly) break;
            }
            var child = Move(node, true, ancestors.Count + 2);
            if (child is not null)
            {
                ancestors.Push(node);
                node = child;
                continue;
            }
            do { node = Move(node, false, ancestors.Count + 1); }
            while (node is null && ancestors.TryPop(out node));
        }
        return result;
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
