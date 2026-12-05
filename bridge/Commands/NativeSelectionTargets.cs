namespace FlaUIBridge.Commands;

internal static class NativeSelectionTargets
{
    internal enum Ancestor { Intermediate, RequestedContainer, Refused }

    internal static bool HasNearestOwner<T>(T row, Func<T, T?> parentOf, Func<T, Ancestor> classify)
        where T : class
    {
        var current = row;
        for (var depth = 0; depth < 128; ++depth)
        {
            var parent = parentOf(current);
            if (parent is null) return false;
            var result = classify(parent);
            if (result != Ancestor.Intermediate) return result == Ancestor.RequestedContainer;
            current = parent;
        }
        return false;
    }

    // SelectionCommands.SelectionTargets in the release resolves the first nonempty group.
    internal static List<T> Choose<T>(List<T> children, Predicate<T> row, Predicate<T> selectable,
        Func<List<T>> descendantRows)
    {
        var rows = children.FindAll(row);
        if (rows.Count != 0) return rows;
        foreach (var child in children)
            if (selectable(child)) rows.Add(child);
        if (rows.Count != 0 || children.Count == 0) return rows;
        rows = descendantRows();
        return rows.Count == 0 ? children : rows;
    }
}
