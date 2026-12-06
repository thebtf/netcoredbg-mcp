namespace FlaUIBridge.Commands;

internal static class NativeSelectionTargets
{
    internal enum Ancestor { Intermediate, RequestedContainer, Refused }
    internal enum StockSelection { Enumerated, Unlisted, Contradiction }

    internal static StockSelection ReconcileStockSelection<T>(T[] aggregate, bool hadEnumeratedSelection,
        Func<T, StockSelection> observe)
    {
        var result = StockSelection.Enumerated;
        foreach (var row in aggregate)
        {
            var observation = observe(row);
            if (observation == StockSelection.Contradiction) return observation;
            if (observation == StockSelection.Unlisted) result = observation;
        }
        // SelectedIndex can undercount a valid multi-selection, but it cannot name
        // an enumerated row whose own selected state is false, or omit all selected rows.
        return result == StockSelection.Unlisted || (aggregate.Length != 0) == hadEnumeratedSelection
            ? result : StockSelection.Contradiction;
    }

    internal static List<T>? CollectCompleteSelection<T>(List<T> rows, Func<T, bool?> observed)
    {
        var selected = new List<T>();
        foreach (var row in rows)
        {
            var state = observed(row);
            if (state is null) return null;
            if (state.Value) selected.Add(row);
        }
        return selected;
    }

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

    internal static bool TryPrepareAdditions<TRow, TRefusal>(int[] indices,
        Func<int, (TRow Row, TRefusal? Refusal)> prepare,
        [System.Diagnostics.CodeAnalysis.NotNullWhen(true)] out TRow[]? rows,
        [System.Diagnostics.CodeAnalysis.NotNullWhen(false)] out TRefusal? refusal) where TRefusal : class
    {
        rows = null;
        var admitted = new TRow[indices.Length];
        for (var position = 0; position < indices.Length; ++position)
        {
            var result = prepare(indices[position]);
            if (result.Refusal is not null)
            {
                refusal = result.Refusal;
                return false;
            }
            admitted[position] = result.Row;
        }
        refusal = null;
        rows = admitted;
        return true;
    }

    internal static bool TryApplyReplacement<TPattern>(int[] indices, Func<int, TPattern?> current,
        Action<TPattern, bool> write) where TPattern : class
    {
        for (int i = 0; i < indices.Length; ++i)
        {
            var pattern = current(indices[i]);
            if (pattern is null) return false;
            write(pattern, i == 0);
        }
        return true;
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
