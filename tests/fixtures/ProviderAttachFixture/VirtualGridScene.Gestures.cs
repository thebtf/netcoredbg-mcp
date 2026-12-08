using System.Collections.ObjectModel;
using System.Runtime.CompilerServices;
using System.Text.Json.Nodes;
using System.Windows;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Data;
using System.Windows.Input;
using System.Windows.Media;

namespace ProviderAttachFixture;

internal sealed partial class VirtualGridScene
{
    internal const string GestureProfile = "NATIVE_DISCOVERY_GRID_GESTURES";
    private readonly bool _observeGestures = Environment.GetEnvironmentVariable(GestureProfile) == "1";
    private readonly string? _gestureNonce = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_GESTURE_NONCE");
    private readonly ConditionalWeakTable<object, ContainerIdentity> _gestureIds = new();
    private readonly JsonArray _gestureEvents = new();
    private ContextMenu? _gestureMenu;
    private int _nextGestureId;
    private int _gestureEventsDropped;
    private bool _replacedGestureColumn;
    private double _gestureOffset;
    private bool _gestureTargetVisible;
    private bool _clippedGestureViewport;
    private const int ClippedGestureIndex = 4;

    internal bool ObservesGestures => _observeGestures;

    internal void SeedGestureSelection()
    {
        if (_observeGestures && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_GRID_GESTURE_PRESELECT") == "1")
            _grid.SelectedItem = _rows[ViewportSelectionIndex];
    }

    private void BindGestures(DataGrid grid, ObservableCollection<GridRow> rows)
    {
        if (rows.Count <= TargetIndex)
            throw new InvalidOperationException("The Grid gesture profile cannot be combined with the retained-row profile.");

        grid.Columns[0].Width = new DataGridLength(2, DataGridLengthUnitType.Star);
        grid.Columns[1].Width = new DataGridLength(1, DataGridLengthUnitType.Star);
        grid.Height = 190;
        grid.RowDetailsVisibilityMode = DataGridRowDetailsVisibilityMode.Visible;
        var details = new FrameworkElementFactory(typeof(TextBlock));
        details.SetValue(TextBlock.TextProperty, "Original row details");
        details.SetValue(FrameworkElement.HeightProperty, 15d);
        grid.RowDetailsTemplate = new DataTemplate { VisualTree = details };
        var menu = _gestureMenu = new ContextMenu();
        menu.Items.Add(new MenuItem { Header = "Original Grid cell action" });
        var style = new Style(typeof(DataGridCell));
        style.Setters.Add(new Setter(FrameworkElement.ContextMenuProperty, menu));
        grid.CellStyle = style;
        menu.Opened += (_, _) => RecordGesture("menu-open", CellFact(menu.PlacementTarget as DataGridCell));
        menu.Closed += (_, _) => RecordGesture("menu-close");
        grid.AddHandler(Mouse.PreviewMouseDownEvent, new MouseButtonEventHandler((_, e) =>
        {
            if (e.ChangedButton is not (MouseButton.Left or MouseButton.Right)) return;
            var source = e.OriginalSource as DependencyObject;
            var row = VisualAncestor<DataGridRow>(source);
            var index = row is null ? -1 : grid.ItemContainerGenerator.IndexFromContainer(row);
            var fact = new JsonObject
            {
                ["button"] = e.ChangedButton.ToString(),
                ["clickCount"] = e.ClickCount,
                ["row"] = index >= 0 && index < rows.Count && ReferenceEquals(row!.Item, rows[index])
                    ? GestureRow(index) : null,
                ["cell"] = CellFact(VisualAncestor<DataGridCell>(source)),
            };
            RecordGesture("down", fact);
        }), handledEventsToo: true);
        grid.SelectionChanged += (_, _) => RecordGesture("selection");
        grid.AddHandler(ScrollViewer.ScrollChangedEvent, new ScrollChangedEventHandler((_, e) =>
        {
            if (e.VerticalChange == 0) return;
            _gestureOffset = e.VerticalOffset;
            RecordGesture("scroll", new JsonObject { ["offset"] = _gestureOffset });
        }));
        grid.LayoutUpdated += (_, _) =>
        {
            var visible = grid.ItemContainerGenerator.ContainerFromItem(rows[TargetIndex]) is DataGridRow row &&
                ReferenceEquals(row.Item, rows[TargetIndex]) && VisibleInViewport(row);
            if (visible == _gestureTargetVisible) return;
            _gestureTargetVisible = visible;
            RecordGesture(visible ? "row-120-visible" : "row-120-hidden", GestureRow(TargetIndex));
        };
    }

    internal bool CloseGestureMenu()
    {
        if (_gestureMenu is not { IsOpen: true } menu) return false;
        menu.IsOpen = false;
        return true;
    }

    internal bool ReplaceGestureColumn()
    {
        if (!_observeGestures || _replacedGestureColumn) return false;
        var width = _grid.Columns[1].Width;
        _grid.Columns.RemoveAt(1);
        _grid.Columns.Insert(1, new DataGridTextColumn { Header = "Note", Width = width, Binding = new Binding(nameof(GridRow.Note)) });
        _grid.UpdateLayout();
        _replacedGestureColumn = true;
        return true;
    }

    internal bool ResetGestureViewport()
    {
        if (!_observeGestures) return false;
        _grid.ScrollIntoView(_rows[0]);
        _grid.UpdateLayout();
        return true;
    }

    internal bool ClipGestureViewport()
    {
        if (!_observeGestures || _clippedGestureViewport ||
            _grid.Template?.FindName("DG_ScrollViewer", _grid) is not ScrollViewer scrollHost ||
            scrollHost.Template?.FindName("PART_ScrollContentPresenter", scrollHost) is not ScrollContentPresenter viewport ||
            HorizontalScrollBar(viewport) is not { } chrome) return false;

        var first = _grid.Columns[0];
        var second = _grid.Columns[1];
        var initialHeight = _grid.Height;
        var gridWidth = _grid.ActualWidth;
        var firstActualWidth = first.ActualWidth;
        if (gridWidth <= 0 || firstActualWidth <= 0) return false;

        var firstWidth = first.Width;
        var secondWidth = second.Width;
        var scrollBarProperty = DataGrid.HorizontalScrollBarVisibilityProperty;
        var scrollBarVisibility = _grid.ReadLocalValue(scrollBarProperty);
        var (horizontalOffset, verticalOffset) = (scrollHost.HorizontalOffset, scrollHost.VerticalOffset);
        var item = _rows[ClippedGestureIndex];
        var detailsProperty = DataGridRow.DetailsVisibilityProperty;
        object detailsVisibility = DependencyProperty.UnsetValue;
        DataGridRow? detailsRow = null;

        bool HasClipRow(DataGridRow row) => ReferenceEquals(row.Item, item) &&
            ReferenceEquals(VisualAncestor<ScrollContentPresenter>(row), viewport);

        void RestoreDetails()
        {
            if (detailsRow is not { } row) return;
            detailsRow = null;
            RestoreLocalValue(row, detailsProperty, detailsVisibility);
        }

        // WPF saves local row details state when recycling a container.
        void RestoreUnloadingRow(object? sender, DataGridRowEventArgs e)
        {
            if (ReferenceEquals(e.Row, detailsRow)) RestoreDetails();
        }

        _grid.UnloadingRow += RestoreUnloadingRow;
        try
        {
            _grid.HorizontalScrollBarVisibility = ScrollBarVisibility.Auto;
            first.Width = new DataGridLength(firstActualWidth);
            second.Width = new DataGridLength(gridWidth);
            _grid.Height = initialHeight + _grid.RowHeight;
            _grid.UpdateLayout();
            if (_grid.ItemContainerGenerator.ContainerFromItem(item) is not DataGridRow row ||
                !HasClipRow(row) || !chrome.IsVisible || chrome.Maximum <= 0) return false;

            detailsVisibility = row.ReadLocalValue(detailsProperty);
            detailsRow = row;
            row.DetailsVisibility = Visibility.Collapsed;
            _grid.UpdateLayout();
            if (detailsRow is null || !HasClipRow(row)) return false;
            var rowTop = row.TranslatePoint(new Point(), viewport).Y;
            var clippedHeight = _grid.Height + rowTop + _grid.RowHeight * 0.75 - viewport.ActualHeight;
            if (!double.IsFinite(clippedHeight) || clippedHeight <= 0) return false;

            _grid.Height = clippedHeight;
            _grid.UpdateLayout();
            if (detailsRow is null || !HasClipRow(row) || !chrome.IsVisible || chrome.Maximum <= 0 ||
                !VisibleInViewport(row)) return false;
            rowTop = row.TranslatePoint(new Point(), viewport).Y;
            if (rowTop < 0 || rowTop + row.ActualHeight <= viewport.ActualHeight) return false;

            _clippedGestureViewport = true;
            return true;
        }
        finally
        {
            _grid.UnloadingRow -= RestoreUnloadingRow;
            if (!_clippedGestureViewport)
            {
                RestoreDetails();
                RestoreLocalValue(_grid, scrollBarProperty, scrollBarVisibility);
                first.Width = firstWidth;
                second.Width = secondWidth;
                _grid.Height = initialHeight;
                _grid.UpdateLayout();
                if (scrollHost.HorizontalOffset != horizontalOffset) scrollHost.ScrollToHorizontalOffset(horizontalOffset);
                if (scrollHost.VerticalOffset != verticalOffset) scrollHost.ScrollToVerticalOffset(verticalOffset);
                _grid.UpdateLayout();
            }
        }
    }

    private static void RestoreLocalValue(DependencyObject owner, DependencyProperty property, object value)
    {
        if (value == DependencyProperty.UnsetValue) owner.ClearValue(property);
        else owner.SetValue(property, value);
    }

    private static ScrollBar? HorizontalScrollBar(ScrollContentPresenter viewport) =>
        viewport.TemplatedParent is ScrollViewer host
            ? host.Template.FindName("PART_HorizontalScrollBar", host) as ScrollBar : null;

    private JsonObject ObserveGestures()
    {
        var rows = new JsonArray(GestureRow(1), GestureRow(2), GestureRow(TargetIndex));
        var observation = new JsonObject
        {
            ["nonce"] = _gestureNonce,
            ["offset"] = _gestureOffset,
            ["menuOpen"] = _gestureMenu?.IsOpen == true,
            ["menuTarget"] = _gestureMenu is { IsOpen: true } menu ? CellFact(menu.PlacementTarget as DataGridCell) : null,
            ["eventsDropped"] = _gestureEventsDropped,
            ["events"] = _gestureEvents.DeepClone(),
            ["rows"] = rows,
        };
        if (_clippedGestureViewport)
        {
            rows.Add(GestureRow(ClippedGestureIndex));
            var row = _grid.ItemContainerGenerator.ContainerFromItem(_rows[ClippedGestureIndex]);
            if (VisualAncestor<ScrollContentPresenter>(row) is { } viewport)
            {
                observation["clipGrid"] = ScreenBounds(_grid);
                observation["clipViewport"] = ScreenBounds(viewport);
                if (HorizontalScrollBar(viewport) is { Maximum: > 0 } chrome)
                    observation["clipHorizontalScrollBar"] = ScreenBounds(chrome);
            }
        }
        return observation;
    }

    private void RecordGesture(string kind, JsonObject? detail = null)
    {
        if (_gestureEvents.Count == 128)
        {
            _gestureEvents.RemoveAt(0);
            ++_gestureEventsDropped;
        }
        _gestureEvents.Add(new JsonObject
        {
            ["kind"] = kind,
            ["selectionChanges"] = _selectionChanges,
            ["selected"] = SelectedNames(_grid),
            ["detail"] = detail,
        });
    }

    private JsonObject GestureRow(int index)
    {
        var row = ObserveRow(index);
        row["itemId"] = GestureId(_rows[index]);
        if (_grid.ItemContainerGenerator.ContainerFromItem(_rows[index]) is not DataGridRow container ||
            !ReferenceEquals(container.Item, _rows[index])) return row;
        row["bounds"] = ScreenBounds(container);
        var cells = new JsonArray();
        VisitCells(container, cells);
        row["cells"] = cells;
        return row;
    }

    private void VisitCells(DependencyObject visual, JsonArray cells)
    {
        for (int i = 0; i < VisualTreeHelper.GetChildrenCount(visual); ++i)
        {
            var child = VisualTreeHelper.GetChild(visual, i);
            if (child is DataGridCell cell)
            {
                if (CellFact(cell) is { } fact) cells.Add(fact);
            }
            else VisitCells(child, cells);
        }
    }

    private JsonObject? CellFact(DataGridCell? cell)
    {
        if (cell?.Column is not { } column || VisualAncestor<DataGridRow>(cell) is not { Item: GridRow item } row ||
            !ReferenceEquals(_grid.ItemContainerGenerator.ContainerFromItem(item), row)) return null;
        return new JsonObject
        {
            ["rowIndex"] = _grid.ItemContainerGenerator.IndexFromContainer(row),
            ["itemId"] = GestureId(item),
            ["containerId"] = GetContainerId(row),
            ["columnId"] = GestureId(column),
            ["cellId"] = GestureId(cell),
            ["column"] = column.Header as string,
            ["bounds"] = ScreenBounds(cell),
        };
    }

    private int GestureId(object value) => _gestureIds.GetValue(value, _ => new ContainerIdentity(++_nextGestureId)).Id;

    private static JsonObject? ScreenBounds(FrameworkElement element)
    {
        if (PresentationSource.FromVisual(element) is null || !element.IsVisible) return null;
        var start = element.PointToScreen(new Point());
        var end = element.PointToScreen(new Point(element.ActualWidth, element.ActualHeight));
        return new JsonObject { ["left"] = start.X, ["top"] = start.Y, ["right"] = end.X, ["bottom"] = end.Y };
    }

    private static T? VisualAncestor<T>(DependencyObject? value) where T : DependencyObject
    {
        while (value is Visual)
        {
            if (value is T result) return result;
            value = VisualTreeHelper.GetParent(value);
        }
        return null;
    }
}
