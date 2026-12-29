namespace FlaUIBridge.Commands;

internal static partial class ScopedDiscoveryXPath
{
    internal const int MaximumMoves = 32_768;
    internal const int MaximumResults = 4_096;
    internal const int MaximumAncestorSteps = 256;

    internal static bool TryReadExactAttributePredicate(string xpath, out string attribute, out string expected)
    {
        attribute = expected = string.Empty;
        var predicates = ReadExactPredicates(xpath);
        if (predicates is not { Count: 1 }) return false;
        (attribute, expected) = predicates[0];
        return true;
    }

    internal static List<(string Attribute, string Value)>? ReadExactPredicates(string xpath)
    {
        const string prefix = "//*[";
        var expression = xpath.AsSpan().Trim(" \t\r\n");
        if (!expression.StartsWith(prefix, StringComparison.Ordinal) || expression[^1] != ']') return null;

        var remaining = expression[prefix.Length..^1];
        var predicates = new List<(string, string)>();
        while (true)
        {
            var equals = remaining.IndexOf('=');
            if (equals <= 0) return null;
            var name = remaining[..equals] switch
            {
                "@AutomationId" => "AutomationId",
                "@Name" => "Name",
                "@ClassName" => "ClassName",
                _ => null,
            };
            remaining = remaining[(equals + 1)..];
            if (name is null || remaining.IsEmpty || remaining[0] is not ('\'' or '"')) return null;
            var quote = remaining[0];
            remaining = remaining[1..];
            var end = remaining.IndexOf(quote);
            if (end is <= 0 or > 1_024 || remaining[..end].IndexOfAny('[', ']') >= 0) return null;
            predicates.Add((name, remaining[..end].ToString()));
            remaining = remaining[(end + 1)..];
            if (remaining.IsEmpty) return predicates;
            const string conjunction = " and ";
            if (!remaining.StartsWith(conjunction, StringComparison.Ordinal)) return null;
            remaining = remaining[conjunction.Length..];
        }
    }
}

/// <summary>
/// One lazy preorder walk over a scoped subtree answering exact attribute equalities, in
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
        bool firstOnly, Func<T, bool> stillRooted) where T : class =>
        SelectWhere(root, step, owned, separated, node => string.Equals(readAttribute(node), expected, StringComparison.Ordinal),
            firstOnly, stillRooted);

    internal static IReadOnlyList<T> SelectPredicates<T>(
        T root, Func<T, bool, T?> step, Func<T, bool> owned, Func<T, bool> separated,
        Func<T, string, string?> read, List<(string Attribute, string Value)> predicates,
        bool firstOnly, Func<T, bool> stillRooted) where T : class
    {
        bool Matches(T node)
        {
            foreach (var (attribute, value) in predicates)
                if (!string.Equals(read(node, attribute), value, StringComparison.Ordinal)) return false;
            return true;
        }

        return SelectWhere(root, step, owned, separated, Matches, firstOnly, stillRooted);
    }

    private static IReadOnlyList<T> SelectWhere<T>(
        T root, Func<T, bool, T?> step, Func<T, bool> owned, Func<T, bool> separated,
        Func<T, bool> matches, bool firstOnly, Func<T, bool> stillRooted) where T : class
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
            if (matches(node))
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
