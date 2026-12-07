using System.Globalization;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Patterns;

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
        var preserveSelection = ViewportTrue((request["expect"] as JsonObject)?["selected_payload_preserved"]);
        try
        {
            var gridId = preserveSelection ? ReadOwnedVisibilityRuntimeId(grid, "selection_grid_runtime_id_unavailable") : null;
            var snapshot = ReadOwnedVisibilityView(grid, scope, gridPattern.RowCount.Value, columns);
            return ReadOwnedViewportSnapshot(grid, scope, gridPattern, request, column, columns, snapshot, gridId);
        }
        catch (OwnedVisibilityEvidenceException error) when (preserveSelection)
        {
            return new JsonObject
            {
                ["status"] = "BLOCKED",
                ["reason"] = "current grid selection could not be confirmed",
                ["check"] = error.Message,
            };
        }
    }

    private static JsonObject ReadOwnedViewportSnapshot(AutomationElement grid, GridReadScope scope,
        IGridPattern gridPattern, JsonObject request, string? column, List<string> columns,
        OwnedVisibilityView snapshot, int[]? gridId)
    {
        if (ViewportBounds(snapshot.Bounds) is not { } viewport)
        {
            return new JsonObject
            {
                ["status"] = "BLOCKED",
                ["reason"] = "current grid viewport bounds are unavailable",
            };
        }

        var visibleRows = new JsonArray();
        var selectedRows = new JsonArray();
        int? firstIndex = null;
        int? lastIndex = null;
        var identityStrategy = column is null
            ? new JsonObject { ["kind"] = "row_evidence" }
            : new JsonObject { ["kind"] = "configured_column", ["column"] = column };
        var before = gridId is null ? null : new OwnedViewportObservation(gridId, snapshot.RowCount, snapshot.Bounds,
            VisibleViewportRows(snapshot, viewport).ToArray(), SelectedViewportRows(snapshot));
        foreach (var match in before?.Visible ?? VisibleViewportRows(snapshot, viewport))
        {
            var row = match.Row;
            var rowRef = ProjectViewportRow(row, column, out var index, out var derived);
            visibleRows.Add(rowRef);
            if (gridId is null && ViewportTrue(row["selected"]))
                selectedRows.Add(rowRef.DeepClone());
            if (index is int value)
            {
                firstIndex = Math.Min(firstIndex ?? value, value);
                lastIndex = Math.Max(lastIndex ?? value, value);
            }
            if (derived)
                identityStrategy["derived"] = true;
        }

        if (before is not null)
        {
            var selection = ReadOwnedVisibilitySelection(grid, scope, before.GridId, snapshot.Rows, columns, retained: null)
                ?? throw new OwnedVisibilityEvidenceException("selection_pattern_unavailable");
            var closing = ReadOwnedVisibilityView(grid, scope, gridPattern.RowCount.Value, columns);
            if (ViewportBounds(closing.Bounds) is not { } closingViewport || !before.Matches(new OwnedViewportObservation(
                    ReadOwnedVisibilityRuntimeId(grid, "selection_grid_runtime_id_unavailable"), closing.RowCount,
                    closing.Bounds, VisibleViewportRows(closing, closingViewport).ToArray(), SelectedViewportRows(closing))))
                throw new OwnedVisibilityEvidenceException("viewport_changed_during_selection_read");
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
                    if (column is not (null or "Name"))
                        throw new OwnedVisibilityEvidenceException("selection_virtualized_configured_identity_unavailable");
                    selectedRows.Add(new JsonObject
                    {
                        ["index"] = null,
                        ["identity"] = selected.Name,
                        ["derived"] = false,
                    });
                }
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
                ["row_count"] = snapshot.RowCount,
                ["identity_strategy"] = identityStrategy,
            },
            ["phase"] = request["phase"]?.DeepClone(),
            ["probe_name"] = request["probe_name"]?.DeepClone(),
        };
    }

    private sealed record OwnedViewportObservation(int[] GridId, int RowCount, JsonObject Bounds,
        RowMatch[] Visible, RowMatch[] RealizedSelection)
    {
        internal bool Matches(OwnedViewportObservation current) => GridId.AsSpan().SequenceEqual(current.GridId) &&
            RowCount == current.RowCount && JsonNode.DeepEquals(Bounds, current.Bounds) &&
            SameRows(Visible, current.Visible) && SameRows(RealizedSelection, current.RealizedSelection);

        private static bool SameRows(RowMatch[] before, RowMatch[] after)
        {
            if (before.Length != after.Length) return false;
            for (var index = 0; index < before.Length; index++)
            {
                if (!before[index].ObservedId.AsSpan().SequenceEqual(after[index].ObservedId) ||
                    !JsonNode.DeepEquals(before[index].Row, after[index].Row))
                    return false;
            }
            return true;
        }
    }

    private static IEnumerable<RowMatch> VisibleViewportRows(OwnedVisibilityView view,
        (long Left, long Top, long Right, long Bottom) viewport) => view.Rows.Where(match =>
            IntersectsViewport(match.Row, viewport) && !ProviderReportsOffscreen(match.Element));

    private static RowMatch[] SelectedViewportRows(OwnedVisibilityView view) =>
        view.Rows.Where(match => ViewportTrue(match.Row["selected"])).ToArray();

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
        index = IntValue(row["row_index"]);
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
