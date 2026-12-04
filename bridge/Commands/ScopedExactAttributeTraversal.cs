namespace FlaUIBridge.Commands;

internal static partial class ScopedDiscoveryXPath
{
    internal const int MaximumMoves = 32_768;
    internal const int MaximumResults = 4_096;
    internal const int MaximumAncestorSteps = 256;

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
