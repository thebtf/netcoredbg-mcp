using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal static JsonObject? ReadAttachedSnapshot(Func<JsonObject> sample, Func<bool> current) =>
        ReadCoveredSnapshot(sample, current, []);

    internal static JsonObject? ReadCoveredSnapshot(Func<JsonObject> sample, Func<bool> current, List<string> columns)
    {
        for (var observation = 0; observation < 2 && current(); observation++)
        {
            var result = sample();
            if (!current()) return null;
            var visible = result["visible_rows"];
            var selected = result["selected_rows"];
            if (Detached(visible) || Detached(selected)) continue;
            // Some requested cells are optional. Reobserve once, but return the final attached sample as-is.
            if (observation == 1 || columns.Count == 0 || (!MissingCells(visible) && !MissingCells(selected)))
                return result;
        }
        return null;

        static bool Detached(JsonNode? rows) => rows is JsonArray items &&
            items.Any(row => row?["row_index"] is JsonValue index && index.TryGetValue<int>(out var value) && value < 0);

        bool MissingCells(JsonNode? rows) => rows is JsonArray items &&
            items.Any(row => row?["cells"] is not JsonObject cells || !HasRequestedCells(cells, columns));
    }

    internal static JsonObject? ReadOwnedAttachedGrid(AutomationElement grid, GridReadScope scope,
        string action, JsonObject request, Func<bool> current)
    {
        JsonObject Sample() => ReadOwnedGrid(grid, scope, action, request);
        var columns = ReadColumns(action == "visible_rows" ? null : request);
        return columns.Count == 0 ? ReadAttachedSnapshot(Sample, current) : ReadCoveredSnapshot(Sample, current, columns);
    }

    internal static JsonObject ReadOwnedGrid(
        AutomationElement grid,
        GridReadScope scope,
        string canonicalAction,
        JsonObject request)
    {
        scope = scope.Fresh(projectReleasedCellNames: true);
        switch (canonicalAction)
        {
            case "visible_rows":
            case "snapshot":
            case "get_state":
                scope.Admit(grid);
                return ReadOwnedVisibleRows(grid, scope, canonicalAction, request);
            case "selected_rows":
                scope.Admit(grid);
                if (!grid.Patterns.Selection.TryGetPattern(out _))
                    return Unsupported("SelectionPattern");
                return new JsonObject
                {
                    ["status"] = "PASS",
                    ["selected_rows"] = BuildSelectedRows(grid, ScopedGridRows(grid, scope), ReadColumns(request), scope)
                };
            case "assert_range":
                scope.Admit(grid);
                if (!grid.Patterns.Selection.TryGetPattern(out _))
                    return Unsupported("SelectionPattern");
                var (start, end) = ReadRange(request);
                return AssertRangeOf(grid, ScopedGridRows(grid, scope), start, end, columnRequest: null, scope: scope);
            default:
                throw new ArgumentOutOfRangeException(nameof(canonicalAction), canonicalAction, "Unsupported owned grid read");
        }
    }

    private static JsonObject ReadOwnedVisibleRows(
        AutomationElement grid,
        GridReadScope scope,
        string canonicalAction,
        JsonObject request)
    {
        if (!grid.Patterns.Grid.TryGetPattern(out var gridPattern))
            return Unsupported("GridPattern");

        var rows = ScopedGridRows(grid, scope);
        var columns = ReadColumns(canonicalAction == "visible_rows" ? null : request);
        if (canonicalAction != "get_state")
            return VisibleRowsResult(grid, gridPattern.RowCount.Value, rows, columns, scope);

        var identityColumns = OwnedIdentityColumns(request["identity"] as JsonObject);
        columns = columns.Distinct(StringComparer.Ordinal).ToList();
        foreach (var column in identityColumns)
        {
            if (!string.IsNullOrWhiteSpace(column) && !columns.Contains(column))
                columns.Add(column);
        }
        var snapshot = VisibleRowsResult(grid, gridPattern.RowCount.Value, rows, columns, scope);
        if (!grid.Patterns.Selection.TryGetPattern(out _))
        {
            var unsupported = Unsupported("SelectionPattern");
            unsupported["snapshot"] = snapshot;
            return unsupported;
        }

        snapshot["selected_rows"] = BuildSelectedRows(grid, rows, columns, scope);
        snapshot["identity_strategy"] = IdentityStrategy(identityColumns);
        return snapshot;
    }

    private static JsonObject VisibleRowsResult(
        AutomationElement grid,
        int rowCount,
        AutomationElement[] rows,
        List<string> columns,
        GridReadScope? scope = null) =>
        new()
        {
            ["status"] = "PASS",
            ["row_count"] = rowCount,
            ["grid_bounds"] = SafeRect(grid),
            ["visible_rows"] = BuildRows(grid, rows, columns, scope)
        };

    private static List<string> OwnedIdentityColumns(JsonObject? identity)
    {
        var columns = new List<string>();
        if (identity is null)
            return columns;

        AddIdentityColumn(columns, identity["column"]);
        if (identity["columns"] is JsonArray array)
        {
            foreach (var value in array)
                AddIdentityColumn(columns, value);
        }
        else
        {
            AddIdentityColumn(columns, identity["columns"]);
        }
        return columns;
    }

    private static void AddIdentityColumn(List<string> columns, JsonNode? node)
    {
        if (node is JsonValue value && value.TryGetValue<string>(out var column) &&
            !string.IsNullOrEmpty(column) && !columns.Contains(column))
            columns.Add(column);
    }

    private static JsonObject IdentityStrategy(List<string> columns)
    {
        var strategy = new JsonObject
        {
            ["kind"] = columns.Count == 0 ? "row_fallback" : "configured_column",
            ["derived"] = true
        };
        if (columns.Count == 1)
        {
            strategy["column"] = columns[0];
        }
        else if (columns.Count > 1)
        {
            var names = new JsonArray();
            foreach (var column in columns)
                names.Add(column);
            strategy["columns"] = names;
        }
        return strategy;
    }
}
