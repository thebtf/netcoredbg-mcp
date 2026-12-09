using System.Collections.ObjectModel;
using System.Globalization;
using System.Runtime.CompilerServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Data;
using System.Windows.Media;

namespace ProviderAttachFixture;

internal sealed partial class VirtualGridScene
{
    private const string GridAutomationId = "DiscoveryVirtualGrid";
    private const string ScopeAutomationId = "DiscoveryVirtualGridScope";
    private const int RowCount = 160;
    private const int TargetIndex = 120;
    private const int ViewportSelectionIndex = 2;
    private const int UnbindableIndex = TargetIndex + 1;

    private readonly bool _observeViewport =
        Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_VIEWPORT_WITNESS") == "1";
    private readonly bool _observeDetachedSelection =
        Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_DETACHED_SELECTION") == "1";
    private readonly bool _observeWriteFence =
        Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_WRITE_FENCE") == "1";
    private readonly bool _retainRows =
        Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_RETAIN_ROWS") == "1";

    private readonly Panel _host;
    private readonly ConditionalWeakTable<DataGridRow, ContainerIdentity> _containerIds = new();
    private DataGrid _grid;
    private ObservableCollection<GridRow> _rows;
    private GridRow? _originalLaterRow;
    private GroupBox? _scope;
    private int _scopeInstance;
    private int _gridInstance = 1;
    private int _nextContainerId;
    private DataGrid? _detachedGrid;
    private int _selectionChanges;
    private bool _preparedDetachedExtra;
    private readonly JsonArray _writeFenceEvents = new();
    private bool _writeFenceReplacementApplied;

    internal VirtualGridScene(Panel host)
    {
        _host = host;
        (_grid, _rows) = CreateGrid();
        _host.Children.Add(_grid);
    }

    internal JsonObject? Replacement { get; private set; }
    internal JsonObject? LaterRowReplacement { get; private set; }
    internal JsonObject? ScopeReplacement { get; private set; }

    internal JsonObject Observe()
    {
        var observation = new JsonObject
        {
            ["automationId"] = GridAutomationId,
            ["gridInstance"] = _gridInstance,
            ["scopeInstance"] = _scopeInstance,
            ["scopeAutomationId"] = _scope is null ? null : AutomationProperties.GetAutomationId(_scope),
            ["rowCount"] = _grid.Items.Count,
            ["generatorStatus"] = _grid.ItemContainerGenerator.Status.ToString(),
            ["target"] = ObserveRow(ViewportTargetIndex),
            ["anchor"] = ObserveRow(0),
            ["rangeRows"] = new JsonArray(ObserveRow(1), ObserveRow(ViewportSelectionIndex)),
            ["selectionChanges"] = _selectionChanges,
            ["selectedRowNames"] = SelectedNames(_grid),
            ["detachedSelection"] = _detachedGrid is null ? null : SelectedNames(_detachedGrid),
        };
        if (_observeViewport)
        {
            observation["primarySelectedRowName"] = (_grid.SelectedItem as GridRow)?.Name;
            var visible = new JsonArray();
            var visibleKeys = _observeWriteFence ? new JsonArray() : null;
            for (var index = 0; index < _rows.Count; index++)
            {
                if (_grid.ItemContainerGenerator.ContainerFromIndex(index) is DataGridRow row &&
                    ReferenceEquals(row.Item, _rows[index]) && VisibleInViewport(row))
                {
                    visible.Add(index);
                    visibleKeys?.Add(_rows[index].OrderId);
                }
            }
            observation["visibleIndices"] = visible;
            if (visibleKeys is not null)
            {
                observation["visibleOrderIds"] = visibleKeys;
                observation["writeFenceRow"] = ObserveRow(3);
                observation["writeFenceEvents"] = _writeFenceEvents.DeepClone();
                observation["writeFenceReplacementApplied"] = _writeFenceReplacementApplied;
            }
        }
        if (_observeGestures) observation["gestures"] = ObserveGestures();
        if (_observeDetachedSelection)
        {
            observation["selectedOrderIds"] = new JsonArray(_grid.SelectedItems.Cast<GridRow>()
                .Select(row => (JsonNode?)JsonValue.Create(row.OrderId)).ToArray());
            observation["primarySelectedOrderId"] = (_grid.SelectedItem as GridRow)?.OrderId;
            observation["unbindableExtra"] = ObserveRow(UnbindableIndex);
        }
        return observation;
    }

    internal bool SelectViewportRow()
    {
        if (!_observeViewport || _grid.SelectedItems.Count != 0) return false;
        _grid.SelectedItem = _rows[ViewportSelectionIndex];
        _grid.UpdateLayout();
        return true;
    }

    internal bool ScrollViewport()
    {
        if (!_observeViewport || (_retainRows ? _grid.SelectedItem is not null :
            !ReferenceEquals(_grid.SelectedItem, _rows[ViewportSelectionIndex]))) return false;
        _grid.ScrollIntoView(_rows[ViewportTargetIndex]);
        _grid.UpdateLayout();
        return true;
    }

    internal bool AddViewportSelection()
    {
        if (_observeDetachedSelection) return PrepareDetachedExtra();
        if (!_observeViewport || _grid.SelectedItems.Count != 1 ||
            !ReferenceEquals(_grid.SelectedItem, _rows[ViewportSelectionIndex]) ||
            _grid.ItemContainerGenerator.ContainerFromItem(_rows[ViewportSelectionIndex]) is not null ||
            _grid.ItemContainerGenerator.ContainerFromItem(_rows[ViewportTargetIndex]) is not DataGridRow target ||
            !ReferenceEquals(target.Item, _rows[ViewportTargetIndex]) || !VisibleInViewport(target))
            return false;
        _grid.SelectedItems.Add(_rows[ViewportTargetIndex]);
        _grid.UpdateLayout();
        return true;
    }

    private bool PrepareDetachedExtra()
    {
        var primary = _rows[ViewportSelectionIndex];
        if (!_observeViewport || !ReferenceEquals(_grid.SelectedItem, primary)) return false;
        if (!_preparedDetachedExtra)
        {
            _grid.ScrollIntoView(_rows[0]);
            _grid.UpdateLayout();
        }
        var extra = _rows[_preparedDetachedExtra ? UnbindableIndex : TargetIndex];
        if (_grid.ItemContainerGenerator.ContainerFromItem(primary) is not DataGridRow row ||
            !ReferenceEquals(row.Item, primary) || !VisibleInViewport(row) ||
            _grid.ItemContainerGenerator.ContainerFromItem(extra) is not null)
            return false;
        if (_preparedDetachedExtra && _grid.SelectedItems.Contains(_rows[TargetIndex]))
            _grid.SelectedItems.Remove(_rows[TargetIndex]);
        _grid.SelectedItems.Add(extra);
        _grid.UpdateLayout();
        _preparedDetachedExtra = true;
        return true;
    }

    internal void Replace(long sequence)
    {
        var before = Observe();
        var oldGrid = _grid;
        bool targetWasPresent = before["target"]?["containerMatchesItem"]?.GetValue<bool>() == true;
        var slot = _host.Children.IndexOf(oldGrid);
        if (_scope is null)
            _host.Children.RemoveAt(slot);
        else
            _scope.Content = null;
        _detachedGrid = oldGrid;
        (_grid, _rows) = CreateGrid();
        ++_gridInstance;
        if (_scope is null)
            _host.Children.Insert(slot, _grid);
        else
            _scope.Content = _grid;
        _host.UpdateLayout();
        if (targetWasPresent)
        {
            // Preserve the target's eligibility by name while replacing its actual visual row.
            _grid.ScrollIntoView(_rows[ViewportTargetIndex]);
            _grid.UpdateLayout();
        }
        Replacement = new JsonObject
        {
            ["seq"] = sequence,
            ["before"] = before,
            ["after"] = Observe(),
            ["oldGridDetached"] = PresentationSource.FromVisual(oldGrid) is null,
        };
    }

    internal bool ReplaceLaterRow(long sequence)
    {
        if (LaterRowReplacement is not null) return false;
        var before = Observe();
        var firstRow = _rows[1];
        var oldRow = _originalLaterRow = _rows[2];
        _rows[2] = new GridRow(2, replacement: true);
        _grid.UpdateLayout();
        LaterRowReplacement = new JsonObject
        {
            ["seq"] = sequence,
            ["before"] = before,
            ["after"] = Observe(),
            ["firstItemUnchanged"] = ReferenceEquals(firstRow, _grid.Items[1]),
            ["laterItemRemoved"] = !_grid.Items.Contains(oldRow),
            ["replacementAtSameIndex"] = ReferenceEquals(_rows[2], _grid.Items[2]),
        };
        return true;
    }

    internal bool RestoreLaterRow()
    {
        if (_originalLaterRow is not { } row) return false;
        _rows[2] = row;
        _originalLaterRow = null;
        _grid.UpdateLayout();
        return true;
    }

    internal bool Wrap()
    {
        if (_scope is not null) return false;
        var slot = _host.Children.IndexOf(_grid);
        _host.Children.RemoveAt(slot);
        _scope = CreateScope(slot);
        _host.UpdateLayout();
        return true;
    }

    internal bool ReplaceScope(long sequence)
    {
        if (_scope is null || ScopeReplacement is not null) return false;
        var before = Observe();
        var oldScope = _scope;
        var oldGrid = _grid;
        var slot = _host.Children.IndexOf(oldScope);
        oldScope.Content = null;
        _host.Children.RemoveAt(slot);
        _scope = CreateScope(slot);
        _host.UpdateLayout();
        ScopeReplacement = new JsonObject
        {
            ["seq"] = sequence,
            ["before"] = before,
            ["after"] = Observe(),
            ["oldScopeDetached"] = PresentationSource.FromVisual(oldScope) is null && oldScope.Content is null,
            ["sameGridReparented"] = ReferenceEquals(oldGrid, _scope.Content),
        };
        return true;
    }

    private GroupBox CreateScope(int slot)
    {
        var scope = new GroupBox { Padding = new Thickness(0), BorderThickness = new Thickness(0), Content = _grid };
        AutomationProperties.SetAutomationId(scope, ScopeAutomationId);
        AutomationProperties.SetName(scope, ScopeAutomationId);
        ++_scopeInstance;
        _host.Children.Insert(slot, scope);
        return scope;
    }

    private JsonObject ObserveRow(int index)
    {
        var item = _rows[index];
        var generator = _grid.ItemContainerGenerator;
        var container = generator.ContainerFromItem(item) as DataGridRow;
        // A detached UIA name wrapper is never in the generator's map. The reverse
        // reference checks distinguish this exact item from another row in a recycled visual.
        bool matches = container is not null && ReferenceEquals(container.Item, item) &&
            ReferenceEquals(generator.ItemFromContainer(container), item);
        var observation = new JsonObject
        {
            ["rowIndex"] = index,
            ["name"] = item.Name,
            ["automationId"] = matches ? AutomationProperties.GetAutomationId(container!) : null,
            ["containerId"] = container is null ? null : JsonValue.Create(GetContainerId(container)),
            ["containerMatchesItem"] = matches,
            ["visibleInViewport"] = matches && VisibleInViewport(container!),
        };
        if (_observeDetachedSelection)
        {
            observation["orderId"] = item.OrderId;
            observation["providerName"] = item.ProviderName;
        }
        return observation;
    }

    private static bool VisibleInViewport(DataGridRow row)
    {
        if (!row.IsVisible || PresentationSource.FromVisual(row) is null) return false;
        for (var ancestor = VisualTreeHelper.GetParent(row); ancestor is not null; ancestor = VisualTreeHelper.GetParent(ancestor))
        {
            if (ancestor is not ScrollContentPresenter viewport) continue;
            var bounds = row.TransformToAncestor(viewport).TransformBounds(new Rect(row.RenderSize));
            bounds.Intersect(new Rect(viewport.RenderSize));
            return bounds.Width > 0 && bounds.Height > 0;
        }
        return false;
    }

    private int GetContainerId(DataGridRow container)
    {
        if (!_containerIds.TryGetValue(container, out var identity))
        {
            identity = new ContainerIdentity(++_nextContainerId);
            _containerIds.Add(container, identity);
        }
        return identity.Id;
    }

    private static JsonArray SelectedNames(DataGrid grid) => RowNames(grid.SelectedItems.Cast<GridRow>());

    private static JsonArray RowNames(IEnumerable<GridRow> rows) => new(rows
        .Select(row => (JsonNode?)JsonValue.Create(row.Name)).ToArray());

    private int ViewportTargetIndex => _retainRows ? 20 : TargetIndex;

    private (DataGrid Grid, ObservableCollection<GridRow> Rows) CreateGrid()
    {
        var largeEvidence = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_LARGE_EVIDENCE") == "1";
        var rows = new ObservableCollection<GridRow>(Enumerable.Range(0, _retainRows ? 24 : RowCount)
            .Select(index => new GridRow(index, largeNote: largeEvidence && index is 1 or 2,
                noProviderIdentity: _observeDetachedSelection && index == UnbindableIndex)));
        var grid = new DataGrid
        {
            AutoGenerateColumns = false,
            CanUserAddRows = false,
            CanUserSortColumns = false,
            IsReadOnly = true,
            EnableRowVirtualization = !_retainRows,
            SelectionMode = DataGridSelectionMode.Extended,
            SelectionUnit = DataGridSelectionUnit.FullRow,
            RowHeight = 24,
            Height = 144,
            Margin = new Thickness(0, 8, 0, 0),
            Columns =
            {
                new DataGridTextColumn { Header = "Name", Binding = new Binding(nameof(GridRow.Name)) },
                new DataGridTextColumn { Header = "Note", Binding = new Binding(nameof(GridRow.Note)) },
            },
        };
        if (_observeDetachedSelection)
            grid.Columns.Insert(1, new DataGridTextColumn { Header = "OrderId", Binding = new Binding(nameof(GridRow.OrderId)) });
        if (largeEvidence) grid.ColumnWidth = new DataGridLength(1, DataGridLengthUnitType.Star);
        ScrollViewer.SetCanContentScroll(grid, true);
        VirtualizingPanel.SetIsVirtualizing(grid, !_retainRows);
        VirtualizingPanel.SetVirtualizationMode(grid, VirtualizationMode.Recycling);
        AutomationProperties.SetAutomationId(grid, GridAutomationId);
        AutomationProperties.SetName(grid, GridAutomationId);
        // WPF also prepares the detached wrapper it uses to read a virtual data peer's Name.
        grid.LoadingRow += (_, e) =>
        {
            var item = (GridRow)e.Row.Item;
            AutomationProperties.SetName(e.Row, item.ProviderName);
            AutomationProperties.SetAutomationId(e.Row, item.AutomationId);
        };
        grid.ItemsSource = rows;
        grid.SelectionChanged += (_, _) => ++_selectionChanges;
        if (_observeWriteFence)
        {
            rows.CollectionChanged += (_, e) => _writeFenceEvents.Add(new JsonObject
            {
                ["kind"] = e.Action.ToString(),
                ["index"] = e.NewStartingIndex,
                ["old"] = (e.OldItems?[0] as GridRow)?.Name,
                ["new"] = (e.NewItems?[0] as GridRow)?.Name,
            });
            grid.SelectionChanged += (_, e) =>
            {
                _writeFenceEvents.Add(new JsonObject
                {
                    ["kind"] = "SelectionChanged",
                    ["added"] = RowNames(e.AddedItems.Cast<GridRow>()),
                    ["removed"] = RowNames(e.RemovedItems.Cast<GridRow>()),
                    ["selected"] = SelectedNames(grid),
                });
                // Replace the third prepared item synchronously inside Select, leaving the next Add target intact.
                if (e.AddedItems.Count == 1 && ReferenceEquals(e.AddedItems[0], rows[1]) &&
                    e.RemovedItems.Count == 1 && ReferenceEquals(e.RemovedItems[0], rows[2]) &&
                    _writeFenceEvents.Count == 2)
                {
                    var previous = rows[3];
                    var nextTarget = rows[2];
                    var replacement = new GridRow(3, replacement: true);
                    rows[3] = replacement;
                    grid.UpdateLayout();
                    _writeFenceReplacementApplied = !grid.Items.Contains(previous) &&
                        ReferenceEquals(grid.Items[3], replacement) && ReferenceEquals(grid.Items[2], nextTarget);
                }
            };
        }
        if (_observeGestures) BindGestures(grid, rows);
        return (grid, rows);
    }

    private sealed class GridRow(int index, bool replacement = false, bool largeNote = false, bool noProviderIdentity = false)
    {
        public string Name { get; } = "Virtual row " + index.ToString(CultureInfo.InvariantCulture) + (replacement ? " replacement" : string.Empty);
        internal string AutomationId { get; } = "VirtualRow" + index.ToString(CultureInfo.InvariantCulture) + (replacement ? "Replacement" : string.Empty);
        public string Note { get; } = largeNote ? $"Row {index}: " + new string((char)('a' + index), 18_000) :
            index % 3 == 0 ? string.Empty : "Note " + index.ToString(CultureInfo.InvariantCulture);
        public string OrderId => "ORDER-" + index.ToString("D4", CultureInfo.InvariantCulture);
        internal string ProviderName => noProviderIdentity ? "System.Object" : Name;
        public override string ToString() => ProviderName;
    }

    private sealed record ContainerIdentity(int Id);
}
