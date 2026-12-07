using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    internal static JsonObject ReadOwnedViewport(AutomationElement grid, GridReadScope scope, JsonObject request)
    {
        scope.Admit(grid);
        if (!grid.Patterns.Grid.TryGetPattern(out var gridPattern))
            return Unsupported("GridPattern");

        var identity = request["identity"] as JsonObject;
        var column = ViewportText(identity?["column"]);
        var columns = OwnedIdentityColumns(identity);
        columns.RemoveAll(string.IsNullOrWhiteSpace);
        var rows = ScopedGridRows(grid, scope);
        var snapshot = VisibleRowsResult(grid, gridPattern.RowCount.Value, rows, columns, scope);
        var observedRows = snapshot["visible_rows"]!.AsArray();

        var preserveSelection = ViewportTrue((request["expect"] as JsonObject)?["selected_payload_preserved"]);
        var visibleRows = new JsonArray();
        var selectedRows = new JsonArray();
        int? firstIndex = null;
        int? lastIndex = null;
        var identityStrategy = column is null
            ? new JsonObject { ["kind"] = "row_evidence" }
            : new JsonObject { ["kind"] = "configured_column", ["column"] = column };
        foreach (var row in RowsInsideOwnedViewport(observedRows, snapshot["grid_bounds"]))
        {
            var rowRef = ProjectViewportRow(row, column, out var index, out var derived);
            visibleRows.Add(rowRef);
            if (!preserveSelection && ViewportTrue(row["selected"]))
                selectedRows.Add(rowRef.DeepClone());
            if (index is int value)
            {
                firstIndex = Math.Min(firstIndex ?? value, value);
                lastIndex = Math.Max(lastIndex ?? value, value);
            }
            if (derived)
                identityStrategy["derived"] = true;
        }

        if (preserveSelection)
        {
            try
            {
                var gridId = ReadOwnedVisibilityRuntimeId(grid, "selection_grid_runtime_id_unavailable");
                var projected = rows.Zip(observedRows, static (element, row) => new RowMatch(element, row!.AsObject()));
                var selection = ReadOwnedVisibilitySelection(grid, scope, gridId, projected, retained: null)
                    ?? throw new OwnedVisibilityEvidenceException("selection_pattern_unavailable");
                foreach (var selected in selection.Values)
                {
                    if (selected.RealizedRow is { } row)
                    {
                        var rowRef = ProjectViewportRow(row, column, out _, out _);
                        rowRef["index"] = selected.LogicalIndex < 0 ? null : JsonValue.Create(selected.LogicalIndex);
                        selectedRows.Add(rowRef);
                    }
                    else
                    {
                        selectedRows.Add(new JsonObject
                        {
                            ["index"] = null,
                            ["identity"] = selected.Name,
                            ["derived"] = false,
                        });
                    }
                }
            }
            catch (OwnedVisibilityEvidenceException error)
            {
                return new JsonObject
                {
                    ["status"] = "BLOCKED",
                    ["reason"] = "current grid selection could not be confirmed",
                    ["check"] = error.Message,
                };
            }
        }

        return new JsonObject
        {
            ["status"] = "PASS",
            ["snapshot"] = new JsonObject
            {
                ["first_visible_index"] = firstIndex,
                ["last_visible_index"] = lastIndex,
                ["visible_rows"] = visibleRows,
                ["selected_rows"] = selectedRows,
                ["row_count"] = snapshot["row_count"]?.DeepClone(),
                ["identity_strategy"] = identityStrategy,
            },
            ["phase"] = request["phase"]?.DeepClone(),
            ["probe_name"] = request["probe_name"]?.DeepClone(),
        };
    }

    private static IEnumerable<JsonObject> RowsInsideOwnedViewport(JsonArray rows, JsonNode? gridBounds)
    {
        var observed = rows.OfType<JsonObject>();
        if (ViewportBounds(gridBounds) is not { } viewport)
            return observed;

        List<JsonObject>? intersecting = null;
        foreach (var row in observed)
        {
            if (!IntersectsViewport(row, viewport))
                continue;

            (intersecting ??= new List<JsonObject>()).Add(row);
        }
        // The released projection retains observed rows when geometry yields no intersections.
        return intersecting ?? observed;
    }

    private static bool IntersectsViewport(JsonObject row, (long Left, long Top, long Right, long Bottom) viewport) =>
        ViewportBounds(row["bounds"]) is { } bounds &&
        bounds.Left < viewport.Right && bounds.Right > viewport.Left &&
        bounds.Top < viewport.Bottom && bounds.Bottom > viewport.Top;

    private static (long Left, long Top, long Right, long Bottom)? ViewportBounds(JsonNode? bounds)
    {
        if (bounds is not JsonObject rect ||
            IntValue(rect["x"]) is not int x || IntValue(rect["y"]) is not int y ||
            IntValue(rect["width"]) is not int width || width <= 0 ||
            IntValue(rect["height"]) is not int height || height <= 0)
            return null;
        return (x, y, (long)x + width, (long)y + height);
    }

    private static JsonObject ProjectViewportRow(JsonObject row, string? column, out int? index, out bool derived)
    {
        index = IntValue(row["row_index"]) ?? IntValue(row["index"]);
        var cells = row["cells"] as JsonObject;
        var identity = column is null ? null : ViewportText(cells?[column]);
        identity ??= ViewportText(row["stable_id"]) ?? ViewportText(row["id"]) ??
            ViewportText(row["automation_id"]) ?? ViewportText(row["name"]);
        if (identity is null && cells is not null)
        {
            var cellIdentity = string.Join("|", cells.Select(static cell => ViewportText(cell.Value))
                .Where(static text => text is not null));
            if (cellIdentity.Length > 0)
                identity = cellIdentity;
        }
        derived = identity is null;
        return new JsonObject
        {
            ["index"] = index,
            ["identity"] = identity ?? $"row:{index?.ToString(CultureInfo.InvariantCulture) ?? "None"}",
            ["derived"] = derived,
        };
    }

    private static string? ViewportText(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<string>(out var text) && !string.IsNullOrEmpty(text)
            ? text
            : null;

    private static bool ViewportTrue(JsonNode? node) =>
        node is JsonValue value && value.TryGetValue<bool>(out var flag) && flag;

}
