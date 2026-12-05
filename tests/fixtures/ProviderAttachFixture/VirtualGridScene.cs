using System.Globalization;
using System.Runtime.CompilerServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Data;

namespace ProviderAttachFixture;

internal sealed class VirtualGridScene
{
    private const string GridAutomationId = "DiscoveryVirtualGrid";
    private const int RowCount = 160;
    private const int TargetIndex = 120;

    private readonly Panel _host;
    private readonly ConditionalWeakTable<DataGridRow, ContainerIdentity> _containerIds = new();
    private DataGrid _grid;
    private GridRow[] _rows;
    private int _gridInstance = 1;
    private int _nextContainerId;

    internal VirtualGridScene(Panel host)
    {
        _host = host;
        (_grid, _rows) = CreateGrid();
        _host.Children.Add(_grid);
    }

    internal JsonObject? Replacement { get; private set; }

    internal JsonObject Observe() => new()
    {
        ["automationId"] = GridAutomationId,
        ["gridInstance"] = _gridInstance,
        ["rowCount"] = _grid.Items.Count,
        ["generatorStatus"] = _grid.ItemContainerGenerator.Status.ToString(),
        ["target"] = ObserveRow(TargetIndex),
        ["anchor"] = ObserveRow(0),
        ["selectedRowNames"] = new JsonArray(_grid.SelectedItems.Cast<GridRow>()
            .Select(row => (JsonNode?)JsonValue.Create(row.Name)).ToArray()),
    };

    internal void Replace(long sequence)
    {
        var before = Observe();
        var oldGrid = _grid;
        bool targetWasPresent = before["target"]?["containerMatchesItem"]?.GetValue<bool>() == true;
        var slot = _host.Children.IndexOf(oldGrid);
        _host.Children.RemoveAt(slot);
        (_grid, _rows) = CreateGrid();
        ++_gridInstance;
        _host.Children.Insert(slot, _grid);
        _host.UpdateLayout();
        if (targetWasPresent)
        {
            // Preserve the target's eligibility by name while replacing its actual visual row.
            _grid.ScrollIntoView(_rows[TargetIndex]);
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

    private JsonObject ObserveRow(int index)
    {
        var item = _rows[index];
        var generator = _grid.ItemContainerGenerator;
        var container = generator.ContainerFromItem(item) as DataGridRow;
        // A detached UIA name wrapper is never in the generator's map. The reverse
        // reference checks distinguish this exact item from another row in a recycled visual.
        bool matches = container is not null && ReferenceEquals(container.Item, item) &&
            ReferenceEquals(generator.ItemFromContainer(container), item);
        return new JsonObject
        {
            ["rowIndex"] = index,
            ["name"] = item.Name,
            ["automationId"] = matches ? AutomationProperties.GetAutomationId(container!) : null,
            ["containerId"] = container is null ? null : JsonValue.Create(GetContainerId(container)),
            ["containerMatchesItem"] = matches,
        };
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

    private static (DataGrid Grid, GridRow[] Rows) CreateGrid()
    {
        var rows = Enumerable.Range(0, RowCount).Select(index => new GridRow(index)).ToArray();
        var grid = new DataGrid
        {
            AutoGenerateColumns = false,
            CanUserAddRows = false,
            CanUserSortColumns = false,
            IsReadOnly = true,
            EnableRowVirtualization = true,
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
        ScrollViewer.SetCanContentScroll(grid, true);
        VirtualizingPanel.SetIsVirtualizing(grid, true);
        VirtualizingPanel.SetVirtualizationMode(grid, VirtualizationMode.Recycling);
        AutomationProperties.SetAutomationId(grid, GridAutomationId);
        AutomationProperties.SetName(grid, GridAutomationId);
        // WPF also prepares the detached wrapper it uses to read a virtual data peer's Name.
        grid.LoadingRow += (_, e) =>
        {
            var item = (GridRow)e.Row.Item;
            AutomationProperties.SetName(e.Row, item.Name);
            AutomationProperties.SetAutomationId(e.Row, item.AutomationId);
        };
        grid.ItemsSource = rows;
        return (grid, rows);
    }

    private sealed class GridRow(int index)
    {
        public string Name { get; } = "Virtual row " + index.ToString(CultureInfo.InvariantCulture);
        internal string AutomationId { get; } = "VirtualRow" + index.ToString(CultureInfo.InvariantCulture);
        public string Note { get; } = index % 3 == 0 ? string.Empty : "Note " + index.ToString(CultureInfo.InvariantCulture);
        public override string ToString() => Name;
    }

    private sealed record ContainerIdentity(int Id);
}
