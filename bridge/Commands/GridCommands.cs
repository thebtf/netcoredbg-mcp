using System.Text.Json.Nodes;
using System.Threading;
using System.Drawing;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Conditions;
using FlaUI.Core.Definitions;
using FlaUI.Core.Patterns;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

public static partial class GridCommands
{
    private const string WpfCellDisplayNameMarker = "column display index:";
    private static readonly string[] CellPlaceholderSubstrings =
    {
        "display column index",
        "индекс отображения столбца"
    };

    public static JsonNode VisibleRows(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Grid.TryGetPattern(out var gridPattern))
            return Unsupported("GridPattern");

        var rows = GridRows(grid, automation);
        var columns = ReadColumns(@params);
        return VisibleRowsResult(grid, gridPattern.RowCount.Value, rows, columns);
    }

    public static JsonNode SelectedRows(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Selection.TryGetPattern(out _))
            return Unsupported("SelectionPattern");

        var rows = GridRows(grid, automation);
        var columns = ReadColumns(@params);
        return new JsonObject
        {
            ["status"] = "PASS",
            ["selected_rows"] = BuildSelectedRows(grid, rows, columns)
        };
    }

    /// <summary>
    /// Released <c>grid_selected_rows</c> over an element the caller already resolved
    /// inside a revalidated window. Nothing here re-resolves a selector or a window, and
    /// every row, header and cell is admitted by <paramref name="scope"/> before any
    /// property of it is read, so a caller that owns the selected-window scope keeps it.
    /// </summary>
    internal static JsonObject SelectedRowsOf(AutomationElement grid, UIA3Automation automation, GridReadScope scope)
    {
        scope.Admit(grid);
        if (!grid.Patterns.Selection.TryGetPattern(out _))
            return Unsupported("SelectionPattern");

        var rows = ScopedGridRows(grid, scope);
        return new JsonObject
        {
            ["status"] = "PASS",
            ["selected_rows"] = BuildSelectedRows(grid, rows, new List<string>(), scope)
        };
    }

    /// <summary>
    /// Effort and ownership accounting for one read over an
    /// already resolved grid. Every element the read hands out, and every element a
    /// provider pattern returns into the read, is checked against the bound process and
    /// the selected root before any property of it is read. One fixed node budget bounds
    /// the whole read: a grid whose subtree does not fit refuses instead of publishing
    /// partial evidence.
    /// </summary>
    internal sealed class GridReadScope
    {
        private const int MaximumNodes = 4_096;

        private readonly NativeRootBoundary _boundary;
        private readonly int _pid;
        private readonly int _excludedLimit;
        private readonly bool _boundActionEvidence;
        private int _excluded;
        private int _inspections;
        private int _projectedBytes;

        /// <summary>
        /// A read of one grid. <paramref name="rootCount"/> is the already enumerated live
        /// top-level window count of the bound process: at most that many direct children
        /// can be another root's content and be left out of this grid.
        /// </summary>
        internal GridReadScope(int pid, NativeRootBoundary boundary, int rootCount, bool boundActionEvidence = false)
        {
            _pid = pid;
            _boundary = boundary;
            _excludedLimit = Math.Clamp(rootCount, 0, MaximumNodes);
            _boundActionEvidence = boundActionEvidence;
        }

        internal bool ProjectReleasedCellNames { get; private init; }

        internal GridReadScope Fresh(bool projectReleasedCellNames = false) =>
            new(_pid, _boundary, _excludedLimit, _boundActionEvidence) { ProjectReleasedCellNames = projectReleasedCellNames };

        internal bool Contains(AutomationElement ancestor, AutomationElement element) =>
            ScopedDiscoveryXPath.WithinRoot(element, ancestor, _pid, node => !_boundary.IsContentOfRoot(node));

        internal void AdmitProjectedRow(JsonObject row)
        {
            if (!_boundActionEvidence) return;
            var bytes = GridEvidenceBytes(row);
            if (bytes > NativeUiGridContract.MaximumProjectedViewBytes - _projectedBytes)
                throw new OwnedGridEvidenceLimitException();
            _projectedBytes += bytes;
        }

        /// <summary>
        /// Admits one element the read is about to publish or read from. A foreign
        /// element, content of another enumerated root, an element whose ownership
        /// cannot be established, and an exhausted budget each refuse the whole read:
        /// nothing about the element is published and no partial selection is reported.
        /// </summary>
        internal void Admit(AutomationElement element)
        {
            if (!AdmitChild(element))
                throw new NativeWindowReadException(WindowReadStage.TreeChildOwner);
        }

        /// <summary>
        /// True when the element is content of the selected root and may be read, false
        /// when it is another live top-level window's content and therefore no part of
        /// this grid. An element whose ownership cannot be established refuses instead of
        /// being treated as either, and a read that steps over more separate roots than
        /// were enumerated refuses rather than claiming covered coverage.
        /// </summary>
        private bool AdmitChild(AutomationElement element)
        {
            if (++_inspections > MaximumNodes)
                throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
            try
            {
                if (!element.Properties.ProcessId.TryGetValue(out var pid) || pid != _pid)
                    throw new NativeWindowReadException(WindowReadStage.TreeChildOwner);
            }
            catch (Exception ex) when (ex is not NativeWindowReadException and not OutOfMemoryException)
            {
                throw new NativeWindowReadException(WindowReadStage.TreeChildOwner, ex);
            }
            if (_boundary.IsContentOfRoot(element))
                return true;
            if (++_excluded > _excludedLimit)
                throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
            return false;
        }

        /// <summary>
        /// Direct children of an already admitted node that are this root's content.
        /// Another live top-level window's child is that window's own root and is left
        /// out here rather than read.
        /// </summary>
        internal AutomationElement[] Children(AutomationElement parent, Func<ControlType, bool>? include = null)
        {
            var cache = NativeUiLegacyDiscoveryCommand.SelectorCache(parent);
            if (include is not null) cache.Add(parent.Automation.PropertyLibrary.Element.ControlType);
            // Restrict cached reads to admission and filtering. Patterns and identity checks stay live.
            using var activation = cache.Activate();
            var children = parent.FindAllChildren();
            if (children.Length > MaximumNodes - _inspections)
                throw new NativeWindowReadException(WindowReadStage.TreeNodeLimit);
            var admitted = new List<AutomationElement>(children.Length);
            foreach (var child in children)
            {
                if (AdmitChild(child) && (include is null || include(child.ControlType)))
                    admitted.Add(child);
            }
            return admitted.ToArray();
        }

        /// <summary>
        /// Every descendant of an already admitted node, in preorder, with each
        /// intermediate node admitted as well, so no control is reached through an
        /// ancestor that was never verified and another root's subtree is never entered.
        /// </summary>
        internal AutomationElement[] PreorderDescendants(AutomationElement root) => PreorderDescendants(Children(root));

        internal AutomationElement[] PreorderDescendants(AutomationElement[] admittedChildren)
        {
            var found = new List<AutomationElement>();
            var pending = new Stack<AutomationElement>();
            Push(pending, admittedChildren);
            while (pending.Count != 0)
            {
                var current = pending.Pop();
                found.Add(current);
                Push(pending, Children(current));
            }
            return found.ToArray();
        }

        private static void Push(Stack<AutomationElement> pending, AutomationElement[] children)
        {
            for (var index = children.Length - 1; index >= 0; index--)
                pending.Push(children[index]);
        }
    }

    public static JsonNode Snapshot(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        return VisibleRows(@params, automation, mainWindow);
    }

    public static JsonNode AssertRows(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Grid.TryGetPattern(out _))
            return Unsupported("GridPattern");

        var expectedRows = @params?["rows"] as JsonArray
            ?? throw new ArgumentException("Missing required parameter: rows");
        var columns = ReadColumns(@params);
        if (columns.Count == 0)
            columns = ColumnsFromAssertions(expectedRows);
        var visibleRows = BuildRows(grid, GridRows(grid, automation), columns);
        var failures = new JsonArray();
        var matched = new JsonArray();

        foreach (var expectedNode in expectedRows)
        {
            var expected = expectedNode as JsonObject
                ?? throw new ArgumentException("Each row assertion must be an object");
            var rowIndex = expected["index"]?.GetValue<int>()
                ?? throw new ArgumentException("Row assertion requires index");
            var contains = expected["contains"] as JsonObject
                ?? throw new ArgumentException("Row assertion requires contains");
            var actual = RowObjectByIndex(visibleRows, rowIndex);
            if (actual is null)
            {
                failures.Add(new JsonObject
                {
                    ["index"] = rowIndex,
                    ["reason"] = "row not found"
                });
                continue;
            }

            var cells = actual["cells"] as JsonObject;
            if (cells is null || cells.Count == 0)
            {
                failures.Add(new JsonObject
                {
                    ["index"] = rowIndex,
                    ["reason"] = "row cell evidence unavailable"
                });
                continue;
            }

            var missing = new JsonObject();
            foreach (var expectedCell in contains)
            {
                var key = expectedCell.Key;
                var expectedValue = expectedCell.Value?.GetValue<string>() ?? "";
                var actualValue = cells[key]?.GetValue<string>() ?? "";
                if (!string.Equals(actualValue, expectedValue, StringComparison.Ordinal))
                    missing[key] = expectedValue;
            }

            if (missing.Count > 0)
            {
                failures.Add(new JsonObject
                {
                    ["index"] = rowIndex,
                    ["reason"] = "row cell assertion failed",
                    ["missing"] = missing,
                    ["actual_cells"] = CloneObject(cells)
                });
                continue;
            }

            matched.Add(rowIndex);
        }

        var reason = failures.Count == 0
            ? "row assertions passed"
            : failures.Any(failure =>
                failure?["reason"]?.GetValue<string>() == "row cell evidence unavailable")
                ? "row cell evidence unavailable"
                : "row cell assertion failed";

        return new JsonObject
        {
            ["status"] = failures.Count == 0 ? "PASS" : "FAIL",
            ["asserted"] = failures.Count == 0,
            ["reason"] = reason,
            ["matched_rows"] = matched,
            ["failed_rows"] = failures,
            ["visible_rows"] = visibleRows
        };
    }

    public static JsonNode SelectRange(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Grid.TryGetPattern(out _))
            return Unsupported("GridPattern");
        if (!grid.Patterns.Selection.TryGetPattern(out _))
            return Unsupported("SelectionPattern");

        var (start, end) = ReadRange(@params);
        var rows = GridRows(grid, automation);
        if (start < 0 || end < start || end >= rows.Length)
            return new JsonObject
            {
                ["status"] = "AMBIGUOUS",
                ["reason"] = "row range is outside visible rows",
                ["selection_mutated"] = false
            };

        var itemPatterns = new List<ISelectionItemPattern>();
        for (var i = start; i <= end; i++)
        {
            if (!rows[i].Patterns.SelectionItem.TryGetPattern(out var itemPattern))
                return Unsupported("SelectionItemPattern");
            itemPatterns.Add(itemPattern);
        }

        for (var index = 0; index < itemPatterns.Count; index++)
        {
            if (index == 0)
            {
                var itemPattern = itemPatterns[index];
                itemPattern.Select();
            }
            else
            {
                var itemPattern = itemPatterns[index];
                itemPattern.AddToSelection();
            }
        }

        return new JsonObject
        {
            ["status"] = "PASS",
            ["selected_range"] = new JsonObject { ["start"] = start, ["end"] = end },
            ["selected_rows"] = BuildSelectedRows(grid, rows, ReadColumns(@params))
        };
    }

    public static JsonNode ClickRow(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        if (JsonRpcHandler.Stealth)
        {
            return Blocked(
                "grid row click requires foreground mouse input",
                new JsonObject { ["mode"] = "stealth" },
                new JsonObject { ["mode"] = "non-stealth FlaUI bridge" },
                "Disable stealth mode or use a non-coordinate UIA action.");
        }

        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Grid.TryGetPattern(out _))
            return Unsupported("GridPattern");

        var rowIndex = @params?["row_index"]?.GetValue<int>()
            ?? throw new ArgumentException("Missing required parameter: row_index");
        var rows = GridRows(grid, automation);
        if (rowIndex < 0 || rowIndex >= rows.Length)
        {
            return Blocked(
                "grid row is outside visible rows",
                new JsonObject { ["row_index"] = rowIndex, ["visible_count"] = rows.Length },
                new JsonObject { ["row_index"] = "currently visible row index" },
                "Scroll the grid or choose a currently visible row before clicking.");
        }

        var row = rows[rowIndex];
        var columns = ReadColumns(@params);
        var requestedColumn = @params?["column"]?.GetValue<string>();
        var targetResult = ResolveClickTarget(grid, row, requestedColumn, columns);
        if (targetResult.Blocked is not null)
            return targetResult.Blocked;

        var target = targetResult.Target ?? row;
        var pointResult = ClickPoint(target);
        if (pointResult.Blocked is not null)
            return pointResult.Blocked;

        var clickResult = ClickCommands.Click(
            new JsonObject { ["x"] = pointResult.Point.X, ["y"] = pointResult.Point.Y },
            automation,
            mainWindow);

        var output = new JsonObject
        {
            ["status"] = "PASS",
            ["clicked"] = true,
            ["row_index"] = rowIndex,
            ["x"] = pointResult.Point.X,
            ["y"] = pointResult.Point.Y,
            ["click_result"] = clickResult.DeepClone(),
            ["row"] = BuildRow(row, rowIndex, columns, ColumnHeaders(grid))
        };
        if (clickResult is JsonObject clickObject &&
            clickObject["method"] is JsonNode methodNode)
            output["method"] = methodNode.DeepClone();
        if (!string.IsNullOrWhiteSpace(requestedColumn))
            output["column"] = requestedColumn;
        if (!string.IsNullOrWhiteSpace(targetResult.ActualColumn))
            output["actual_column"] = targetResult.ActualColumn;
        return output;
    }

    public static JsonNode RightClickRow(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        if (JsonRpcHandler.Stealth)
        {
            return Blocked(
                "grid row right click requires foreground mouse input",
                new JsonObject { ["mode"] = "stealth" },
                new JsonObject { ["mode"] = "non-stealth FlaUI bridge" },
                "Disable stealth mode or use a non-coordinate UIA action.");
        }

        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Grid.TryGetPattern(out _))
            return Unsupported("GridPattern");

        var rowIndex = @params?["row_index"]?.GetValue<int>()
            ?? throw new ArgumentException("Missing required parameter: row_index");
        var rows = GridRows(grid, automation);
        if (rowIndex < 0 || rowIndex >= rows.Length)
        {
            return Blocked(
                "grid row is outside visible rows",
                new JsonObject { ["row_index"] = rowIndex, ["visible_count"] = rows.Length },
                new JsonObject { ["row_index"] = "currently visible row index" },
                "Scroll the grid or choose a currently visible row before clicking.");
        }

        var row = rows[rowIndex];
        var columns = ReadColumns(@params);
        var requestedColumn = @params?["column"]?.GetValue<string>();
        var targetResult = ResolveClickTarget(grid, row, requestedColumn, columns);
        if (targetResult.Blocked is not null)
            return targetResult.Blocked;

        var target = targetResult.Target ?? row;
        var pointResult = ClickPoint(target);
        if (pointResult.Blocked is not null)
            return pointResult.Blocked;

        var clickResult = ClickCommands.RightClick(
            new JsonObject { ["x"] = pointResult.Point.X, ["y"] = pointResult.Point.Y },
            automation,
            mainWindow);

        var output = new JsonObject
        {
            ["status"] = "PASS",
            ["clicked"] = true,
            ["right_clicked"] = true,
            ["click_kind"] = "right",
            ["row_index"] = rowIndex,
            ["x"] = pointResult.Point.X,
            ["y"] = pointResult.Point.Y,
            ["click_result"] = clickResult?.DeepClone(),
            ["row"] = BuildRow(row, rowIndex, columns, ColumnHeaders(grid))
        };
        if (clickResult is JsonObject clickObject &&
            clickObject["method"] is JsonNode methodNode)
            output["method"] = methodNode.DeepClone();
        if (!string.IsNullOrWhiteSpace(requestedColumn))
            output["column"] = requestedColumn;
        if (!string.IsNullOrWhiteSpace(targetResult.ActualColumn))
            output["actual_column"] = targetResult.ActualColumn;
        return output;
    }

    public static JsonNode DoubleClickRow(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        if (JsonRpcHandler.Stealth)
        {
            return Blocked(
                "grid row double click requires foreground mouse input",
                new JsonObject { ["mode"] = "stealth" },
                new JsonObject { ["mode"] = "non-stealth FlaUI bridge" },
                "Disable stealth mode or use a non-coordinate UIA action.");
        }

        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Grid.TryGetPattern(out _))
            return Unsupported("GridPattern");

        var rowIndex = @params?["row_index"]?.GetValue<int>()
            ?? throw new ArgumentException("Missing required parameter: row_index");
        var rows = GridRows(grid, automation);
        if (rowIndex < 0 || rowIndex >= rows.Length)
        {
            return Blocked(
                "grid row is outside visible rows",
                new JsonObject { ["row_index"] = rowIndex, ["visible_count"] = rows.Length },
                new JsonObject { ["row_index"] = "currently visible row index" },
                "Scroll the grid or choose a currently visible row before clicking.");
        }

        var row = rows[rowIndex];
        var columns = ReadColumns(@params);
        var requestedColumn = @params?["column"]?.GetValue<string>();
        var targetResult = ResolveClickTarget(grid, row, requestedColumn, columns);
        if (targetResult.Blocked is not null)
            return targetResult.Blocked;

        var target = targetResult.Target ?? row;
        var pointResult = ClickPoint(target);
        if (pointResult.Blocked is not null)
            return pointResult.Blocked;
        var rowEvidence = BuildRow(row, rowIndex, columns, ColumnHeaders(grid));

        var clickResult = ClickCommands.DoubleClick(
            new JsonObject { ["x"] = pointResult.Point.X, ["y"] = pointResult.Point.Y },
            automation,
            mainWindow);

        var output = new JsonObject
        {
            ["status"] = "PASS",
            ["clicked"] = true,
            ["double_clicked"] = true,
            ["click_kind"] = "double",
            ["row_index"] = rowIndex,
            ["x"] = pointResult.Point.X,
            ["y"] = pointResult.Point.Y,
            ["click_result"] = clickResult?.DeepClone(),
            ["row"] = rowEvidence
        };
        if (clickResult is JsonObject clickObject &&
            clickObject["method"] is JsonNode methodNode)
            output["method"] = methodNode.DeepClone();
        if (!string.IsNullOrWhiteSpace(requestedColumn))
            output["column"] = requestedColumn;
        if (!string.IsNullOrWhiteSpace(targetResult.ActualColumn))
            output["actual_column"] = targetResult.ActualColumn;
        return output;
    }

    public static JsonNode AssertRange(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        var grid = ResolveGrid(@params, automation, mainWindow);
        if (!grid.Patterns.Selection.TryGetPattern(out _))
            return Unsupported("SelectionPattern");

        var (start, end) = ReadRange(@params);
        return AssertRangeOf(grid, GridRows(grid, automation), start, end, @params);
    }

    private static JsonObject AssertRangeOf(
        AutomationElement grid,
        AutomationElement[] rows,
        int start,
        int end,
        JsonNode? columnRequest,
        GridReadScope? scope = null)
    {
        if (start < 0 || end < start || end >= rows.Length)
            return new JsonObject
            {
                ["status"] = "AMBIGUOUS",
                ["reason"] = "row range is outside visible rows",
                ["selection_mutated"] = false
            };

        var selectedRows = SelectedRowIndices(rows);
        var expected = Enumerable.Range(start, end - start + 1).ToList();
        var passed = selectedRows.Count == expected.Count && !expected.Except(selectedRows).Any();

        return new JsonObject
        {
            ["status"] = passed ? "PASS" : "FAIL",
            ["asserted"] = passed,
            ["expected_range"] = new JsonObject { ["start"] = start, ["end"] = end },
            ["selected_indices"] = ToJsonArray(selectedRows),
            ["selected_rows"] = BuildSelectedRows(grid, rows, ReadColumns(columnRequest), scope)
        };
    }

    private static AutomationElement ResolveGrid(
        JsonNode? @params,
        UIA3Automation automation,
        AutomationElement? mainWindow)
    {
        if (mainWindow is null)
            throw new InvalidOperationException("Not connected. Call 'connect' first.");

        var selector = @params?["selector"]
            ?? throw new ArgumentException("Missing required parameter: selector");
        var root = ElementCommands.ResolveSearchRoot(mainWindow, selector, automation);
        var cf = new ConditionFactory(automation.PropertyLibrary);
        var conditions = new List<ConditionBase>();

        var automationId = selector["automationId"]?.GetValue<string>();
        if (!string.IsNullOrWhiteSpace(automationId))
            conditions.Add(cf.ByAutomationId(automationId));

        var name = selector["name"]?.GetValue<string>();
        if (!string.IsNullOrWhiteSpace(name))
            conditions.Add(cf.ByName(name));

        var controlType = selector["controlType"]?.GetValue<string>() ?? "DataGrid";
        if (!Enum.TryParse<ControlType>(controlType, true, out var ct))
            throw new ArgumentException($"Unknown DataGrid controlType: {controlType}");
        conditions.Add(cf.ByControlType(ct));

        if (conditions.Count == 0)
            throw new ArgumentException("DataGrid selector requires automationId, name, or controlType");

        var condition = conditions.Count == 1
            ? conditions[0]
            : new AndCondition(conditions.ToArray());
        return FindGridWithRetry(root, condition, ReadGridFindTimeout(@params))
            ?? throw new InvalidOperationException("DataGrid target not found.");
    }

    private static AutomationElement? FindGridWithRetry(
        AutomationElement root,
        ConditionBase condition,
        TimeSpan timeout)
    {
        var deadline = DateTime.UtcNow.Add(timeout);
        while (true)
        {
            var match = root.FindFirstDescendant(condition);
            if (match is not null)
                return match;

            var remaining = deadline - DateTime.UtcNow;
            if (remaining <= TimeSpan.Zero)
                break;

            Thread.Sleep(
                remaining < TimeSpan.FromMilliseconds(100)
                    ? remaining
                    : TimeSpan.FromMilliseconds(100));
        }

        return null;
    }

    private static TimeSpan ReadGridFindTimeout(JsonNode? @params)
    {
        var timeoutNode = @params?["timeout_ms"];
        if (timeoutNode is null)
            return TimeSpan.FromSeconds(5);

        var timeoutMs = Math.Clamp(timeoutNode.GetValue<int>(), 0, 30_000);
        return TimeSpan.FromMilliseconds(timeoutMs);
    }

    private static int? ReadOptionalInt(JsonNode? @params, string key)
    {
        return IntValue(@params?[key]);
    }

    private static int ReadBoundedInt(JsonNode? @params, string key, int fallback, int min, int max)
    {
        var value = IntValue(@params?[key]) ?? fallback;
        return Math.Clamp(value, min, max);
    }

    private static AutomationElement[] GridRows(AutomationElement grid, UIA3Automation automation)
    {
        var rowCondition = RowCondition(automation);
        var directRows = grid.FindAllChildren(rowCondition)
            .Where(IsRowLike)
            .ToArray();
        if (directRows.Length > 0)
            return directRows;

        var descendants = grid.FindAllDescendants(rowCondition)
            .Where(IsRowLike)
            .ToArray();
        var selectableRows = descendants
            .Where(IsSelectableRow)
            .ToArray();
        return selectableRows.Length > 0 ? selectableRows : descendants;
    }

    private static ConditionBase RowCondition(UIA3Automation automation)
    {
        var cf = new ConditionFactory(automation.PropertyLibrary);
        return new OrCondition(
            cf.ByControlType(ControlType.DataItem),
            cf.ByControlType(ControlType.Custom),
            cf.ByControlType(ControlType.ListItem));
    }

    /// <summary>
    /// Released <see cref="GridRows"/> order over a grid whose every candidate is
    /// admitted by <paramref name="scope"/> first: direct children win, and only a grid
    /// with no direct row is searched by descendant. The split into selectable-first is
    /// the released one.
    /// </summary>
    private static AutomationElement[] ScopedGridRows(AutomationElement grid, GridReadScope scope) =>
        ScopedGridRows(grid, scope, out _);

    private static AutomationElement[] ScopedGridRows(AutomationElement grid, GridReadScope scope, out bool direct)
    {
        var children = scope.Children(grid);
        var directRows = children
            .Where(IsRowLike)
            .ToArray();
        direct = directRows.Length > 0;
        if (direct)
            return directRows;

        var descendants = scope.PreorderDescendants(children)
            .Where(IsRowLike)
            .ToArray();
        var selectableRows = descendants
            .Where(IsSelectableRow)
            .ToArray();
        return selectableRows.Length > 0 ? selectableRows : descendants;
    }

    private static bool IsSelectableRow(AutomationElement element)
    {
        return IsRowLike(element) && element.Patterns.SelectionItem.TryGetPattern(out _);
    }

    private static bool IsRowLike(AutomationElement element)
    {
        var controlType = element.ControlType;
        return controlType == ControlType.DataItem ||
               controlType == ControlType.Custom ||
               controlType == ControlType.ListItem;
    }

    private static JsonObject SafeRect(AutomationElement element)
    {
        try
        {
            var rect = element.BoundingRectangle;
            return new JsonObject
            {
                ["x"] = rect.X,
                ["y"] = rect.Y,
                ["width"] = rect.Width,
                ["height"] = rect.Height
            };
        }
        catch
        {
            return new JsonObject
            {
                ["x"] = 0,
                ["y"] = 0,
                ["width"] = 0,
                ["height"] = 0
            };
        }
    }

    private static JsonArray BuildRows(
        AutomationElement grid,
        AutomationElement[] gridRows,
        List<string> columns,
        GridReadScope? scope = null)
    {
        var headers = ColumnHeaders(grid, scope);
        var rows = new JsonArray();
        var index = 0;
        foreach (var row in gridRows)
        {
            rows.Add(BuildRow(row, index, columns, headers, scope));
            index++;
        }
        return rows;
    }

    private static JsonObject BuildRow(
        AutomationElement row,
        int index,
        List<string> columns,
        List<string> headers,
        GridReadScope? scope = null,
        bool requireLogicalIndex = false)
    {
        var cells = BuildCells(row, columns, headers, scope, out var patternCells);
        var projected = new JsonObject
        {
            ["index"] = index,
            ["row_index"] = RowIndex(row, requireLogicalIndex ? null : index, scope, patternCells),
            ["automation_id"] = SafeString(() => row.AutomationId),
            ["name"] = SafeString(() => row.Name),
            ["control_type"] = SafeString(() => row.ControlType.ToString()),
            ["bounds"] = SafeRect(row),
            ["selected"] = IsSelected(row),
            ["cells"] = cells.Object,
            ["cell_values"] = cells.Array
        };
        scope?.AdmitProjectedRow(projected);
        return projected;
    }

    private static int GridEvidenceBytes(JsonObject value) => System.Text.Encoding.UTF8.GetByteCount(value.ToJsonString()) + 1;

    private sealed class OwnedGridEvidenceLimitException : Exception;

    private static JsonArray BuildSelectedRows(
        AutomationElement grid,
        AutomationElement[] gridRows,
        List<string> columns,
        GridReadScope? scope = null)
    {
        var headers = ColumnHeaders(grid, scope);
        var rows = new JsonArray();
        for (var index = 0; index < gridRows.Length; index++)
        {
            var row = gridRows[index];
            if (!row.Patterns.SelectionItem.TryGetPattern(out var itemPattern))
                continue;
            if (!itemPattern.IsSelected.Value)
                continue;
            rows.Add(BuildRow(row, index, columns, headers, scope));
        }
        return rows;
    }

    private static (JsonObject Object, JsonArray Array) BuildCells(
        AutomationElement row,
        List<string> columns,
        List<string> headers,
        GridReadScope? scope,
        out AutomationElement[]? observedCells)
    {
        var checkRequested = scope is not null && columns.Count != 0;
        var patternCells = BuildPatternCells(row, columns, headers, scope, checkRequested, out observedCells);
        if (checkRequested ? HasRequestedCells(patternCells.Object, columns) : HasLegacyCellCoverage(patternCells, columns, headers))
            return patternCells;

        var descendantCells = BuildDescendantCells(row, columns, headers, scope, checkRequested);
        var merged = MergeCellEvidence(patternCells, descendantCells);
        if (scope is not null && checkRequested && !HasRequestedCells(merged.Object, columns))
            RecoverRequestedCells(row, columns, headers, scope, merged);
        return merged;
    }

    private static bool HasRequestedCells(JsonObject cells, List<string> columns) =>
        columns.All(cells.ContainsKey);

    private static void RecoverRequestedCells(AutomationElement row, List<string> columns, List<string> headers,
        GridReadScope scope, (JsonObject Object, JsonArray Array) cells)
    {
        // A nested text peer has no column identity. Only its owning grid cell can fill a missing column.
        foreach (var cell in scope.PreorderDescendants(row))
        {
            if (!cell.Patterns.GridItem.TryGetPattern(out var item) ||
                !item.Column.TryGetValue(out var index) || index < 0)
                continue;
            var key = CellKey(cell, index, columns, headers);
            if (!columns.Contains(key) || cells.Object.ContainsKey(key) ||
                !item.ContainingGrid.TryGetValue(out var grid) || grid is null || grid.Equals(row) ||
                !scope.Contains(grid, row) || !scope.Contains(row, cell))
                continue;
            if (!TryReadProjectedCellText(cell, scope, allowBlank: true, out var text))
                continue;
            AddCellEvidence(cells, cell, key, text);
            if (HasRequestedCells(cells.Object, columns)) return;
        }
    }

    private static bool HasLegacyCellCoverage(
        (JsonObject Object, JsonArray Array) cells,
        List<string> columns,
        List<string> headers)
    {
        var expectedColumns = Math.Max(columns.Count, headers.Count);
        return expectedColumns > 0 &&
               (cells.Object.Count >= expectedColumns || cells.Array.Count >= expectedColumns);
    }

    private static (JsonObject Object, JsonArray Array) BuildDescendantCells(
        AutomationElement row,
        List<string> columns,
        List<string> headers,
        GridReadScope? scope,
        bool indexedColumnsOnly)
    {
        var cells = (Object: new JsonObject(), Array: new JsonArray());
        var candidates = scope is null
            ? row.FindAllChildren().Where(IsCellTextCandidate).ToArray()
            : scope.Children(row, IsCellTextCandidate);
        if (candidates.Length == 0 && !indexedColumnsOnly)
        {
            candidates = Descendants(row, scope)
                .Where(IsCellTextCandidate)
                .ToArray();
        }
        var ordinal = 0;

        foreach (var cell in candidates)
        {
            var currentOrdinal = ordinal++;
            var columnIndex = indexedColumnsOnly ? CellColumnIndex(cell, -1) : currentOrdinal;
            var key = CellKey(cell, columnIndex < 0 ? currentOrdinal : columnIndex, columns, headers);
            var requested = indexedColumnsOnly && columns.Contains(key);
            if (requested && columnIndex < 0)
                continue;
            if (TryReadProjectedCellText(cell, scope, requested, out var text))
                AddCellEvidence(cells, cell, key, text);
        }

        return cells;
    }

    private static bool TryReadProjectedCellText(AutomationElement cell, GridReadScope? scope,
        bool allowBlank, out string text, string? patternText = null)
    {
        text = patternText ?? "";
        if (IsProjectedCellText(text, allowWpfDisplayName: false)) return true;
        text = ReadCellText(cell, scope);
        if (IsProjectedCellText(text, allowWpfDisplayName: false)) return true;

        // The released read exposes the indexed cell's display name before falling back to an empty ValuePattern.
        if (scope?.ProjectReleasedCellNames == true && IsProjectedCellText(text, allowWpfDisplayName: true) &&
            cell.Patterns.GridItem.TryGetPattern(out var item) &&
            item.Row.TryGetValue(out var row) && row >= 0 && item.Column.TryGetValue(out var column) && column >= 0)
            return true;

        // An empty value is evidence only when the bound cell's provider explicitly supplies it.
        if (allowBlank && cell.Patterns.Value.TryGetPattern(out var valuePattern) &&
            valuePattern.Value.TryGetValue(out var value) && value is not null && string.IsNullOrWhiteSpace(value))
        {
            text = value;
            return true;
        }
        return false;
    }

    internal static bool IsProjectedCellText(string value, bool allowWpfDisplayName) =>
        !string.IsNullOrWhiteSpace(value) && !IsLikelyClrTypeName(value) &&
        !IsLikelyCellPlaceholder(value, allowWpfDisplayName);

    private static void AddCellEvidence((JsonObject Object, JsonArray Array) cells,
        AutomationElement cell, string key, string text)
    {
        cells.Object[key] = text;
        cells.Array.Add(new JsonObject
        {
            ["column"] = key,
            ["text"] = text,
            ["automation_id"] = SafeString(() => cell.AutomationId),
            ["name"] = SafeString(() => cell.Name),
            ["control_type"] = SafeString(() => cell.ControlType.ToString())
        });
    }

    private static (JsonObject Object, JsonArray Array) MergeCellEvidence(
        (JsonObject Object, JsonArray Array) primary,
        (JsonObject Object, JsonArray Array) fallback)
    {
        if (primary.Array.Count == 0)
            return fallback;
        if (fallback.Array.Count == 0)
            return primary;

        var cellMap = new JsonObject();
        var cellValues = new JsonArray();
        var seenColumns = new HashSet<string>(StringComparer.Ordinal);

        AppendCellEvidence(primary, cellMap, cellValues, seenColumns);
        AppendCellEvidence(fallback, cellMap, cellValues, seenColumns);

        return (cellMap, cellValues);
    }

    private static void AppendCellEvidence(
        (JsonObject Object, JsonArray Array) source,
        JsonObject targetObject,
        JsonArray targetArray,
        HashSet<string> seenColumns)
    {
        foreach (var cell in source.Array)
        {
            var column = CellEvidenceColumn(cell);
            if (!seenColumns.Add(CellEvidenceDedupeKey(column)))
                continue;
            targetArray.Add(cell?.DeepClone());
        }

        foreach (var item in source.Object)
        {
            if (targetObject.ContainsKey(item.Key))
                continue;
            targetObject[item.Key] = item.Value?.DeepClone();
            seenColumns.Add(CellEvidenceDedupeKey(item.Key));
        }
    }

    private static string CellEvidenceDedupeKey(string column)
    {
        return string.IsNullOrWhiteSpace(column) ? "<empty-column>" : column;
    }

    private static string CellEvidenceColumn(JsonNode? cell)
    {
        try
        {
            return cell?["column"]?.GetValue<string>() ?? "";
        }
        catch
        {
            return "";
        }
    }

    private static (JsonObject Object, JsonArray Array) BuildPatternCells(
        AutomationElement row,
        List<string> columns,
        List<string> headers,
        GridReadScope? scope,
        bool indexedColumnsOnly,
        out AutomationElement[]? observedCells)
    {
        observedCells = null;
        var projected = (Object: new JsonObject(), Array: new JsonArray());

        try
        {
            var gridRow = new GridRow(row.FrameworkAutomationElement);
            var cells = gridRow.Cells;
            if (scope is not null) observedCells = cells;
            for (var ordinal = 0; ordinal < cells.Length; ordinal++)
            {
                var cell = cells[ordinal];
                scope?.Admit(cell);
                var columnIndex = CellColumnIndex(cell, indexedColumnsOnly ? -1 : ordinal);
                var key = CellKey(cell, columnIndex < 0 ? ordinal : columnIndex, columns, headers);
                var requested = indexedColumnsOnly && columns.Contains(key);
                if (requested && columnIndex < 0)
                    continue;
                if (TryReadProjectedCellText(cell, scope, requested, out var text, SafeString(() => cell.Value)))
                    AddCellEvidence(projected, cell, key, text);
            }
        }
        catch (Exception ex) when (ex is not NativeWindowReadException)
        {
            System.Diagnostics.Debug.WriteLine(
                $"GridCommands.BuildPatternCells fallback after GridRow.Cells failure: {ex}");
            // Fall back to descendant text evidence for providers that do not
            // expose GridRow.Cells consistently.
        }

        return projected;
    }

    private static List<string> ColumnHeaders(AutomationElement grid, GridReadScope? scope = null)
    {
        var headers = new List<string>();
        try
        {
            var gridElement = new Grid(grid.FrameworkAutomationElement);
            foreach (var header in gridElement.ColumnHeaders)
            {
                scope?.Admit(header);
                var text = ReadCellText(header, scope);
                headers.Add(
                    IsLikelyClrTypeName(text) || IsLikelyCellPlaceholder(text)
                        ? ""
                        : text);
            }
        }
        catch (Exception ex) when (ex is not NativeWindowReadException)
        {
            System.Diagnostics.Debug.WriteLine(
                $"GridCommands.ColumnHeaders best-effort extraction failed: {ex}");
            // Header evidence is best-effort; row cell extraction still works
            // via explicit plan columns or fallback cell names.
        }
        return headers;
    }

    private static List<int> SelectedRowIndices(AutomationElement[] rows)
    {
        var selected = new List<int>();
        for (var index = 0; index < rows.Length; index++)
        {
            if (rows[index].Patterns.SelectionItem.TryGetPattern(out var itemPattern) &&
                itemPattern.IsSelected.Value)
                selected.Add(index);
        }
        return selected;
    }

    private static (int Start, int End) ReadRange(JsonNode? @params)
    {
        var start = @params?["start_index"]?.GetValue<int>()
            ?? throw new ArgumentException("Missing required parameter: start_index");
        var end = @params?["end_index"]?.GetValue<int>()
            ?? throw new ArgumentException("Missing required parameter: end_index");
        return (start, end);
    }

    private static List<string> ReadColumns(JsonNode? @params)
    {
        var columns = new List<string>();
        if (@params?["columns"] is not JsonArray array)
            return columns;
        foreach (var node in array)
        {
            var value = node?.GetValue<string>();
            if (!string.IsNullOrWhiteSpace(value))
                columns.Add(value);
        }
        return columns;
    }

    private static List<string> ColumnsFromAssertions(JsonArray expectedRows)
    {
        var columns = new List<string>();
        foreach (var expectedNode in expectedRows)
        {
            if (expectedNode is not JsonObject expected ||
                expected["contains"] is not JsonObject contains)
                continue;
            foreach (var item in contains)
            {
                if (!columns.Contains(item.Key))
                    columns.Add(item.Key);
            }
        }
        return columns;
    }

    private static JsonObject? RowObjectByIndex(JsonArray rows, int index)
    {
        foreach (var rowNode in rows)
        {
            if (rowNode is not JsonObject row)
                continue;
            if (row["index"]?.GetValue<int>() == index)
                return row;
        }
        return null;
    }

    private static JsonObject CloneObject(JsonObject source)
    {
        var clone = new JsonObject();
        foreach (var item in source)
            clone[item.Key] = item.Value?.DeepClone();
        return clone;
    }

    private static JsonObject Unsupported(string pattern)
    {
        return new JsonObject
        {
            ["status"] = "UNSUPPORTED",
            ["unsupported"] = true,
            ["reason"] = $"DataGrid target does not support {pattern}"
        };
    }

    private static JsonObject Blocked(
        string reason,
        JsonObject requested,
        JsonObject accepted,
        string nextStep)
    {
        return new JsonObject
        {
            ["status"] = "BLOCKED",
            ["reason"] = reason,
            ["requested"] = requested,
            ["accepted"] = accepted,
            ["next_step"] = nextStep
        };
    }

    private static (AutomationElement? Target, string? ActualColumn, JsonObject? Blocked) ResolveClickTarget(
        AutomationElement grid,
        AutomationElement row,
        string? requestedColumn,
        List<string> columns)
    {
        if (string.IsNullOrWhiteSpace(requestedColumn))
            return (row, null, null);

        var headers = ColumnHeaders(grid);
        AutomationElement[] cells;
        try
        {
            var gridRow = new GridRow(row.FrameworkAutomationElement);
            cells = gridRow.Cells;
        }
        catch
        {
            return (
                null,
                null,
                Blocked(
                    "grid row column evidence unavailable",
                    new JsonObject { ["column"] = requestedColumn },
                    new JsonObject { ["column"] = "visible GridRow cell column" },
                    "Use a visible column with GridItem evidence or omit column to click the row."));
        }

        for (var ordinal = 0; ordinal < cells.Length; ordinal++)
        {
            var cell = cells[ordinal];
            var columnIndex = CellColumnIndex(cell, ordinal);
            var actualColumn = CellKey(cell, columnIndex, columns, headers);
            if (string.Equals(actualColumn, requestedColumn, StringComparison.Ordinal))
                return (cell, actualColumn, null);
        }

        return (
            null,
            null,
            Blocked(
                "grid row column is not visible",
                new JsonObject { ["column"] = requestedColumn },
                new JsonObject { ["column"] = "visible GridRow cell column" },
                "Choose a visible column name or omit column to click the row."));
    }

    private static (Point Point, JsonObject? Blocked) ClickPoint(AutomationElement element)
    {
        try
        {
            if (element.TryGetClickablePoint(out var clickable))
                return (clickable, null);
        }
        catch
        {
            // Fall back to center point from bounds below.
        }

        try
        {
            var rect = element.BoundingRectangle;
            if (rect.Width <= 0 || rect.Height <= 0)
            {
                return (
                    Point.Empty,
                    Blocked(
                        "row bounds are empty",
                        new JsonObject
                        {
                            ["bounds"] = new JsonObject
                            {
                                ["x"] = rect.X,
                                ["y"] = rect.Y,
                                ["width"] = rect.Width,
                                ["height"] = rect.Height
                            }
                        },
                        new JsonObject { ["bounds"] = "non-empty visible row bounds" },
                        "Ensure the row is visible before clicking it."));
            }

            return (
                new Point(
                    rect.X + rect.Width / 2,
                    rect.Y + rect.Height / 2),
                null);
        }
        catch
        {
            return (
                Point.Empty,
                Blocked(
                    "row bounds are empty",
                    new JsonObject { ["bounds"] = "unavailable" },
                    new JsonObject { ["bounds"] = "non-empty visible row bounds" },
                    "Ensure the row is visible before clicking it."));
        }
    }

    private static JsonArray ToJsonArray(IEnumerable<int> values)
    {
        var array = new JsonArray();
        foreach (var value in values)
            array.Add(value);
        return array;
    }

    private static bool IsSelected(AutomationElement element)
    {
        try
        {
            return element.Patterns.SelectionItem.TryGetPattern(out var pattern) &&
                   pattern.IsSelected.Value;
        }
        catch { return false; }
    }

    private static bool IsCellTextCandidate(AutomationElement element) => IsCellTextCandidate(element.ControlType);

    private static bool IsCellTextCandidate(ControlType controlType)
    {
        return controlType == ControlType.Text ||
               controlType == ControlType.Edit ||
               controlType == ControlType.Document ||
               controlType == ControlType.Custom ||
               controlType == ControlType.DataItem;
    }

    /// <summary>
    /// Descendants of a node in document order for a discovery read, admitting every
    /// intermediate node on the way down. Without a scope this is the released
    /// unverified descendant enumeration.
    /// </summary>
    private static AutomationElement[] Descendants(AutomationElement node, GridReadScope? scope) =>
        scope is null ? node.FindAllDescendants() : scope.PreorderDescendants(node);

    private static string CellKey(
        AutomationElement cell,
        int columnIndex,
        List<string> columns,
        List<string> headers)
    {
        if (columnIndex < headers.Count)
        {
            var header = headers[columnIndex];
            if (!string.IsNullOrWhiteSpace(header) && !IsLikelyClrTypeName(header))
                return header;
        }

        if (columnIndex < columns.Count)
            return columns[columnIndex];
        var automationId = SafeString(() => cell.AutomationId);
        if (!string.IsNullOrWhiteSpace(automationId))
            return automationId;
        var name = SafeString(() => cell.Name);
        if (!string.IsNullOrWhiteSpace(name) && !IsLikelyClrTypeName(name))
            return name;
        return $"column_{columnIndex}";
    }

    private static int CellColumnIndex(AutomationElement cell, int fallback)
    {
        try
        {
            if (cell.Patterns.GridItem.TryGetPattern(out var pattern))
                return pattern.Column.Value;
        }
        catch { /* fallback */ }

        return fallback;
    }

    private static int? RowIndex(AutomationElement row, int? fallback, GridReadScope? scope = null,
        AutomationElement[]? observedCells = null)
    {
        try
        {
            if (row.Patterns.GridItem.TryGetPattern(out var pattern) && TryReadIndex(pattern, out var index))
                return index;
        }
        catch { /* fallback */ }

        try
        {
            foreach (var cell in observedCells ?? new GridRow(row.FrameworkAutomationElement).Cells)
            {
                scope?.Admit(cell);
                if (cell.Patterns.GridItem.TryGetPattern(out var pattern) && TryReadIndex(pattern, out var index))
                    return index;
            }
        }
        catch (NativeWindowReadException) { throw; }
        catch { /* fallback */ }

        return fallback;

        bool TryReadIndex(IGridItemPattern item, out int index)
        {
            if (fallback is null)
                return item.Row.TryGetValue(out index) && index >= 0;
            index = item.Row.Value;
            return true;
        }
    }

    private static string ReadCellText(AutomationElement element, GridReadScope? scope = null)
    {
        var ownText = ReadOwnCellText(element);
        if (!string.IsNullOrWhiteSpace(ownText) &&
            !IsLikelyCellPlaceholder(ownText))
            return ownText;

        var descendantText = ReadDescendantCellText(element, scope);
        if (!string.IsNullOrWhiteSpace(descendantText))
            return descendantText;

        return ownText;
    }

    private static string ReadOwnCellText(AutomationElement element)
    {
        try
        {
            if (element.Patterns.Value.TryGetPattern(out var valuePattern))
            {
                var value = valuePattern.Value.ValueOrDefault;
                if (!string.IsNullOrWhiteSpace(value))
                    return value;
            }
        }
        catch { /* fallback */ }

        try
        {
            if (element.Patterns.Text.TryGetPattern(out var textPattern))
            {
                var text = textPattern.DocumentRange.GetText(-1);
                if (!string.IsNullOrWhiteSpace(text))
                    return text.Trim();
            }
        }
        catch { /* fallback */ }

        return SafeString(() => element.Name);
    }

    private static string ReadDescendantCellText(AutomationElement element, GridReadScope? scope = null)
    {
        try
        {
            foreach (var descendant in Descendants(element, scope)
                         .Where(IsCellTextCandidate))
            {
                var text = ReadOwnCellText(descendant);
                if (!string.IsNullOrWhiteSpace(text) &&
                    !IsLikelyClrTypeName(text) &&
                    !IsLikelyCellPlaceholder(text))
                    return text;
            }
        }
        catch (NativeWindowReadException) { throw; }
        catch { /* fallback */ }

        return "";
    }

    /// <summary>
    /// Filters CLR type-name fallbacks such as "System.String" from cell text.
    /// Domain-like strings, versioned identifiers, or short codes can match this
    /// heuristic; that tradeoff is acceptable for the DataGrid smoke fixtures.
    /// </summary>
    private static bool IsLikelyClrTypeName(string value)
    {
        return value.Contains('.') &&
               !value.Contains(' ') &&
               value.Any(char.IsUpper) &&
               value.Any(char.IsLower);
    }

    private static bool IsLikelyCellPlaceholder(string value, bool allowWpfDisplayName = false) =>
        (!allowWpfDisplayName && value.Contains(WpfCellDisplayNameMarker, StringComparison.OrdinalIgnoreCase)) ||
        CellPlaceholderSubstrings.Any(marker => value.Contains(marker, StringComparison.OrdinalIgnoreCase));

    private static string SafeString(Func<string?> read)
    {
        try { return read() ?? ""; }
        catch { return ""; }
    }
}
