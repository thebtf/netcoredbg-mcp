using System.Globalization;
using System.Runtime.CompilerServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Media;

namespace ProviderAttachFixture;

internal sealed class PromptGridScene
{
    private const string GridId = "CueDataGrid";
    private const int TargetIndex = 150;
    private readonly DataGrid _grid;
    private readonly PointerScene _pointer;
    private readonly GridItem _target;
    private readonly Dictionary<GridItem, int> _itemIds = new(ReferenceEqualityComparer.Instance);
    private readonly ConditionalWeakTable<DataGridRow, ContainerIdentity> _containerIds = new();
    private int _nextContainerId;
    private int _selectionChanges;
    private (long Packet, int Item, int Container, int? Column)? _targetDown;

    internal PromptGridScene(Panel panel, PointerScene pointer)
    {
        _pointer = pointer;
        var items = Enumerable.Range(0, 160).Select(index => new GridItem(index)).ToArray();
        _target = items[TargetIndex];
        _grid = new DataGrid
        {
            AutoGenerateColumns = false,
            CanUserAddRows = false,
            CanUserSortColumns = false,
            IsReadOnly = true,
            EnableRowVirtualization = true,
            SelectionMode = DataGridSelectionMode.Single,
            SelectionUnit = DataGridSelectionUnit.FullRow,
            HeadersVisibility = DataGridHeadersVisibility.Column,
            RowHeight = 24,
            Height = 144,
            Columns =
            {
                new DataGridTextColumn
                {
                    Header = "Name", Binding = new Binding(nameof(GridItem.Name)),
                    Width = new DataGridLength(1, DataGridLengthUnitType.Star),
                },
            },
        };
        ScrollViewer.SetCanContentScroll(_grid, true);
        VirtualizingPanel.SetIsVirtualizing(_grid, true);
        VirtualizingPanel.SetVirtualizationMode(_grid, VirtualizationMode.Recycling);
        AutomationProperties.SetAutomationId(_grid, GridId);
        // WPF also prepares a detached wrapper for a virtual peer's AutomationId lookup.
        _grid.LoadingRow += (_, e) =>
        {
            var item = (GridItem)e.Row.Item;
            AutomationProperties.SetAutomationId(e.Row, item.AutomationId);
            AutomationProperties.SetName(e.Row, item.Name);
        };
        _grid.ItemsSource = items;
        _grid.SelectionChanged += (_, _) => ++_selectionChanges;
        _grid.AddHandler(Mouse.PreviewMouseDownEvent, new MouseButtonEventHandler(OnPointerDown), handledEventsToo: true);
        panel.Children.Add(_grid);
    }

    private void OnPointerDown(object sender, MouseButtonEventArgs e)
    {
        if (_targetDown is not null || e.ChangedButton != MouseButton.Left || e.StylusDevice is not null ||
            _pointer.LeftDownSequence(e.Timestamp) is not long packet || e.OriginalSource is not DependencyObject source)
            return;
        var row = ItemsControl.ContainerFromElement(_grid, source) as DataGridRow;
        if (row is null || !ReferenceEquals(row, TargetContainer()) || !ReferenceEquals(row.Item, _target))
            return;
        int? column = null;
        for (var node = source; node is Visual && node != row; node = VisualTreeHelper.GetParent(node))
        {
            if (node is not DataGridCell cell) continue;
            column = cell.Column.DisplayIndex;
            break;
        }
        _targetDown = (packet, ItemId((GridItem)row.Item), ContainerId(row), column);
    }

    internal JsonObject Observe()
    {
        var row = TargetContainer();
        bool matches = row is not null && ReferenceEquals(row.Item, _target) &&
            ReferenceEquals(_grid.ItemContainerGenerator.ItemFromContainer(row), _target);
        var selected = _grid.SelectedItem as GridItem;
        return new JsonObject
        {
            ["automationId"] = AutomationProperties.GetAutomationId(_grid),
            ["gridInstance"] = 1,
            ["rowCount"] = _grid.Items.Count,
            ["target"] = new JsonObject
            {
                ["rowIndex"] = _grid.Items.IndexOf(_target),
                ["name"] = _target.Name,
                ["itemId"] = ItemId(_target),
                ["containerMatchesItem"] = matches,
                ["visibleInViewport"] = matches && VisibleInViewport(row!),
                ["automationId"] = row is null ? null : AutomationProperties.GetAutomationId(row),
                ["containerId"] = row is null ? null : JsonValue.Create(ContainerId(row)),
            },
            ["selectionChanges"] = _selectionChanges,
            ["selectedRowNames"] = selected is null ? new JsonArray() : new JsonArray(JsonValue.Create(selected.Name)),
            ["selectedItemId"] = selected is null ? null : JsonValue.Create(ItemId(selected)),
            ["targetPointerDown"] = _targetDown is { } down ? new JsonObject
            {
                ["packetSeq"] = down.Packet,
                ["itemId"] = down.Item,
                ["containerId"] = down.Container,
                ["column"] = down.Column,
            } : null,
        };
    }

    private Task<JsonObject>? _pointRead;

    internal async Task<JsonObject?> SamplePointAsync(nint hwnd)
    {
        if (TargetContainer() is not { } row || !ReferenceEquals(row.Item, _target) || !VisibleInViewport(row))
            return null;
        if (_pointRead is { IsCompleted: false })
            return new JsonObject { ["status"] = "previous-read-pending" };
        string rowId = _target.AutomationId;
        // UI Automation must query the fixture off the dispatcher it is reading.
        _pointRead = Task.Run(() => PromptGridPointObservation.Read(hwnd, GridId, rowId));
        try { return await _pointRead.WaitAsync(TimeSpan.FromSeconds(3)); }
        catch (TimeoutException) { return new JsonObject { ["status"] = "timed-out" }; }
    }

    private DataGridRow? TargetContainer() => _grid.ItemContainerGenerator.ContainerFromItem(_target) as DataGridRow;

    private int ItemId(GridItem item)
    {
        if (!_itemIds.TryGetValue(item, out int id))
        {
            id = _itemIds.Count + 1;
            _itemIds.Add(item, id);
        }
        return id;
    }

    private int ContainerId(DataGridRow row)
    {
        if (!_containerIds.TryGetValue(row, out var identity))
        {
            identity = new ContainerIdentity(++_nextContainerId);
            _containerIds.Add(row, identity);
        }
        return identity.Id;
    }

    private static bool VisibleInViewport(DataGridRow row)
    {
        if (!row.IsVisible || PresentationSource.FromVisual(row) is null) return false;
        for (var parent = VisualTreeHelper.GetParent(row); parent is not null; parent = VisualTreeHelper.GetParent(parent))
        {
            if (parent is not ScrollContentPresenter viewport) continue;
            var bounds = row.TransformToAncestor(viewport).TransformBounds(new Rect(row.RenderSize));
            bounds.Intersect(new Rect(viewport.RenderSize));
            return bounds.Width > 0 && bounds.Height > 0;
        }
        return false;
    }

    private sealed class GridItem(int index)
    {
        public string Name { get; } = "Virtual row " + index.ToString(CultureInfo.InvariantCulture);
        internal string AutomationId { get; } = GridId + "_Row_" + index.ToString(CultureInfo.InvariantCulture);
    }

    private sealed record ContainerIdentity(int Id);
}
