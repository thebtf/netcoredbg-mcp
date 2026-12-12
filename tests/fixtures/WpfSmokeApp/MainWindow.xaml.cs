using System.Collections.ObjectModel;
using System.ComponentModel;
using System.IO;
using System.Linq;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Threading;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Automation.Peers;
using System.Windows.Controls;
using System.Windows.Controls.Primitives;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Media;
using System.Windows.Threading;
using Microsoft.Win32;

namespace WpfSmokeApp;

public partial class MainWindow : Window
{
    private readonly MainViewModel _viewModel = new();
    private readonly Stack<Action> _undoStack = new();
    private readonly List<object> _keyEvents = new();
    private readonly string? _mutableFile;
    private readonly string? _mediaDiagnosticsPath;
    private readonly string? _mediaBaselinePath;
    private readonly string? _mediaConflictPath;
    private readonly bool _mediaSeed;
    private readonly bool _mediaWorker;
    private const string CanonicalMutableFileBaseline = "baseline";
    private long _galleryGeneration;
    private int _dataGridAnchorIndex;
    private int _nativeDiscoveryCount;
    private int _dataGridCurrentIndex;
    private (Point Start, CueDragPayload Payload)? _pendingCueDrag;
    private CueDragPayload? _capturedCueDrag;
    private string _lastEdgeScrollDirection = "none";
    private int _lastEdgeScrollFirstVisible = -1;
    private int _lastEdgeScrollLastVisible = -1;
    private bool _suppressCharacterSelection;
    private bool _suppressSelectionSync;
    private const int HoverCloseDelayMs = 500;
    private readonly DispatcherTimer _hoverCloseTimer;
    private bool _measurementArmed;
    private bool _hoverSurfaceVisible;
    private string _hoverState = "closed";
    private Point? _guardedChildGestureStart;
    private Point? _guardedChildGestureLast;
    private int _guardedChildPointerDownCount;
    private int _guardedChildPointerMoveCount;
    private int _guardedChildPointerUpCount;
    private bool _guardedChildGestureMoved;
    private double _guardedChildLastDeltaX;
    private double _guardedChildLastDeltaY;
    private int PreviewMouseLeftButtonDownCount { get; set; }
    private int PreviewMouseLeftButtonUpCount { get; set; }
    private int ClickCount { get; set; }
    private int FocusChangeCount { get; set; }
    private readonly string? _captureCalibrationMode =
        Environment.GetEnvironmentVariable("NETCOREDBG_TEST_CAPTURE_CALIBRATION");
    private NativeCalibrationWindow? _captureCalibrationWindow;
    private sealed class CueDragPayload
    {
        public CueDragPayload(CueRow sourceRow, IReadOnlyList<CueRow> rows, string selectionMode)
        {
            SourceRow = sourceRow;
            Rows = rows;
            SelectionMode = selectionMode;
        }

        public CueRow SourceRow { get; }

        public IReadOnlyList<CueRow> Rows { get; }

        public string SelectionMode { get; }
    }

    private sealed class CueDropDiagnostics
    {
        public CueDropDiagnostics(
            Point dropPoint,
            CueRow? originalTarget,
            CueRow? boundsTarget,
            int boundsTargetIndex,
            Rect bounds)
        {
            DropPoint = dropPoint;
            OriginalTarget = originalTarget;
            BoundsTarget = boundsTarget;
            BoundsTargetIndex = boundsTargetIndex;
            Bounds = bounds;
        }

        public Point DropPoint { get; }

        public CueRow? OriginalTarget { get; }

        public CueRow? BoundsTarget { get; }

        public int BoundsTargetIndex { get; }

        public Rect Bounds { get; }
    }

    private IntPtr _keyObservationHwnd;

    protected override void OnSourceInitialized(EventArgs e)
    {
        base.OnSourceInitialized(e);
        _keyObservationHwnd = new WindowInteropHelper(this).Handle;
        ComponentDispatcher.ThreadFilterMessage += ObserveKeyMessages;
    }

    protected override void OnClosed(EventArgs e)
    {
        ComponentDispatcher.ThreadFilterMessage -= ObserveKeyMessages;
        _keyObservationHwnd = IntPtr.Zero;
        base.OnClosed(e);
    }

    private void ObserveKeyMessages(ref MSG message, ref bool handled)
    {
        if (handled || message.hwnd != _keyObservationHwnd ||
            message.message is not (0x0100 or 0x0101 or 0x0104 or 0x0105))
        {
            return;
        }

        var bits = message.lParam.ToInt64();
        _keyEvents.Add(new
        {
            vk = message.wParam.ToInt64(),
            scan = (bits >> 16) & 0xFF,
            extended = (bits & (1L << 24)) != 0,
            down = message.message is 0x0100 or 0x0104,
        });
        if (_keyEvents.Count > 32)
        {
            _keyEvents.RemoveAt(0);
        }
        _viewModel.KeyEventStatusText = JsonSerializer.Serialize(_keyEvents);
    }

    public MainWindow()
    {
        InitializeComponent();
        AutomationProperties.SetAutomationId(NativeDiscoveryActionButton, Guid.NewGuid().ToString("N"));
        DataContext = _viewModel;
        ConfigureGeneratedSmoke();
        _mutableFile = Environment.GetEnvironmentVariable("WPF_SMOKE_MUTABLE_FILE");
        _hoverCloseTimer = new DispatcherTimer
        {
            Interval = TimeSpan.FromMilliseconds(HoverCloseDelayMs),
        };
        _hoverCloseTimer.Tick += HoverCloseTimer_Tick;
        HoverOverlay.AddHandler(
            ButtonBase.ClickEvent,
            new RoutedEventHandler(HoverRegion_Click),
            handledEventsToo: true);
        SetHoverState("closed", surfaceVisible: false);
        UpdateGuardedChildGestureStatus();
        PublishGalleryReadyStatus();
        // Opt-in media evidence: the launched fixture owns the diagnostics path and
        // can run its real media handler once at startup, outside any measured
        // transition, so the consumer gets an independent identity and baseline.
        _mediaDiagnosticsPath = Environment.GetEnvironmentVariable(
            "WPF_SMOKE_MEDIA_DIAGNOSTICS");
        _mediaBaselinePath = Environment.GetEnvironmentVariable(
            "WPF_SMOKE_MEDIA_BASELINE");
        _mediaConflictPath = Environment.GetEnvironmentVariable(
            "WPF_SMOKE_MEDIA_CONFLICT");
        _mediaSeed = Environment.GetEnvironmentVariable("WPF_SMOKE_MEDIA_SEED") == "1";
        if (_mediaSeed)
        {
            PerformMediaAction();
            // Baseline artifact: written once by the app at startup and never
            // rewritten, so a later transition sees a genuinely old app file.
            WriteMediaDiagnosticsFile(_mediaBaselinePath, null);
        }
        _mediaWorker = Environment.GetEnvironmentVariable("WPF_SMOKE_MEDIA_WORKER") == "1";
        if (_mediaWorker)
        {
            // App-owned worker thread. The debugger can stop it on the
            // rendezvous below and get a frame that this assembly owns, so a
            // debugger expression resolves the media identity there. The UI
            // thread keeps pumping, so the measured action still runs.
            Thread worker = new(RunMediaIdentityWorker)
            {
                IsBackground = true,
                Name = "WpfSmokeMediaIdentityWorker",
            };
            worker.Start();
        }
        if (_captureCalibrationMode is "marker" or "black" or "compositor-marker" or "compositor-protected"
            or "compositor-dark-marker")
        {
            ContentRendered += OnCalibrationContentRendered;
            Closed += OnCalibrationClosed;
        }
    }

    private void NativeDiscoveryAction_Click(object sender, RoutedEventArgs e)
    {
        _nativeDiscoveryCount++;
        NativeDiscoveryStatus.Text = $"Native discovery count: {_nativeDiscoveryCount}";
    }

    private void ResetGallery_Click(object sender, RoutedEventArgs e)
    {
        ResetGallery();
    }

    private void ResetGallery()
    {
        _suppressCharacterSelection = true;
        _suppressSelectionSync = true;
        try
        {
            _viewModel.ResetToCanonicalState();
            _keyEvents.Clear();
            ClearGallerySelections();
        }
        finally
        {
            _suppressCharacterSelection = false;
            _suppressSelectionSync = false;
        }

        _undoStack.Clear();
        ResetDragState();
        ResetGuardedChildState();
        StopAndCloseHoverState();
        SubmenuParent.IsSubmenuOpen = false;
        ResetCueGridViewport();
        Keyboard.ClearFocus();
        WriteMutableState(CanonicalMutableFileBaseline);
        PublishGalleryReadyStatus();
    }

    private void ClearGallerySelections()
    {
        CueDataGrid.SelectedItems.Clear();
        CueDataGrid.SelectedItem = null;
        CueDataGrid.SelectedIndex = -1;
        CueDataGrid.CurrentCell = default;
        CharactersListBox.SelectedItem = null;
        CharactersListBox.SelectedIndex = -1;
        ItemsListView.SelectedItem = null;
        ItemsListView.SelectedIndex = -1;
        OptionsComboBox.SelectedIndex = 0;
        _dataGridAnchorIndex = -1;
        _dataGridCurrentIndex = -1;
    }

    private void ResetDragState()
    {
        EndCueCapture();
        _pendingCueDrag = null;
        ResetEdgeScrollEvidence();
    }

    private void ResetGuardedChildState()
    {
        _guardedChildGestureStart = null;
        _guardedChildGestureLast = null;
        _guardedChildPointerDownCount = 0;
        _guardedChildPointerMoveCount = 0;
        _guardedChildPointerUpCount = 0;
        _guardedChildGestureMoved = false;
        _guardedChildLastDeltaX = 0;
        _guardedChildLastDeltaY = 0;
        GuardedChildIdentityDrift.ResetDriftEvidence();
        GuardedChildRectangleDrift.ResetDriftEvidence();
        UpdateGuardedChildGestureStatus();
    }

    private void StopAndCloseHoverState()
    {
        _hoverCloseTimer.Stop();
        _measurementArmed = false;
        PreviewMouseLeftButtonDownCount = 0;
        PreviewMouseLeftButtonUpCount = 0;
        ClickCount = 0;
        FocusChangeCount = 0;
        SetHoverState("closed", surfaceVisible: false);
    }

    private void ResetCueGridViewport()
    {
        CueDataGrid.UpdateLayout();
        if (FindVisualChild<ScrollViewer>(CueDataGrid) is { } scrollViewer)
        {
            scrollViewer.ScrollToHorizontalOffset(0);
            scrollViewer.ScrollToVerticalOffset(0);
        }
    }

    private void PublishGalleryReadyStatus()
    {
        _galleryGeneration = checked(_galleryGeneration + 1);
        _viewModel.GalleryStatusText = JsonSerializer.Serialize(new
        {
            generation = _galleryGeneration,
            state = "ready",
        });
    }


    private void OnCalibrationContentRendered(object? sender, EventArgs e)
    {
        ContentRendered -= OnCalibrationContentRendered;
        Hide();
        _captureCalibrationWindow = new NativeCalibrationWindow(
            drawMarker: _captureCalibrationMode != "black",
            compositorMarker: _captureCalibrationMode is "compositor-marker" or "compositor-dark-marker",
            protectCapture: _captureCalibrationMode == "compositor-protected",
            darkCompositorMarker: _captureCalibrationMode == "compositor-dark-marker");
        _captureCalibrationWindow.Show();
    }

    private void OnCalibrationClosed(object? sender, EventArgs e)
    {
        _captureCalibrationWindow?.Dispose();
        _captureCalibrationWindow = null;
    }
    private void HoverFocusSentinel_GotKeyboardFocus(
        object sender,
        KeyboardFocusChangedEventArgs e)
    {
        ResetAndArmHoverMeasurement();
    }

    private void ResetAndArmHoverMeasurement()
    {
        _hoverCloseTimer.Stop();
        PreviewMouseLeftButtonDownCount = 0;
        PreviewMouseLeftButtonUpCount = 0;
        ClickCount = 0;
        FocusChangeCount = 0;
        _measurementArmed = true;
        SetHoverState("closed", surfaceVisible: false);
    }

    private void HoverTrigger_MouseEnter(object sender, MouseEventArgs e)
    {
        _hoverCloseTimer.Stop();
        SetHoverState("open_trigger", surfaceVisible: true);
    }

    private void HoverTrigger_MouseLeave(object sender, MouseEventArgs e)
    {
        ScheduleHoverClose();
    }

    private void HoverFlyoutSurface_MouseEnter(object sender, MouseEventArgs e)
    {
        _hoverCloseTimer.Stop();
        SetHoverState("open_flyout", surfaceVisible: true);
    }

    private void HoverFlyoutSurface_MouseLeave(object sender, MouseEventArgs e)
    {
        ScheduleHoverClose();
    }

    private void HoverOutsideSentinel_MouseEnter(object sender, MouseEventArgs e)
    {
        ScheduleHoverClose();
    }

    private void ScheduleHoverClose()
    {
        if (!_hoverSurfaceVisible)
        {
            return;
        }

        _hoverCloseTimer.Stop();
        SetHoverState("close_pending", surfaceVisible: true);
        _hoverCloseTimer.Start();
    }

    private void HoverCloseTimer_Tick(object? sender, EventArgs e)
    {
        _hoverCloseTimer.Stop();
        SetHoverState("closed", surfaceVisible: false);
    }

    private void HoverRegion_PreviewGotKeyboardFocus(
        object sender,
        KeyboardFocusChangedEventArgs e)
    {
        if (_measurementArmed)
        {
            FocusChangeCount++;
            UpdateHoverStatus();
        }
    }

    private void HoverRegion_PreviewMouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        if (_measurementArmed)
        {
            PreviewMouseLeftButtonDownCount++;
            UpdateHoverStatus();
        }
    }

    private void HoverRegion_PreviewMouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        if (_measurementArmed)
        {
            PreviewMouseLeftButtonUpCount++;
            UpdateHoverStatus();
        }
    }

    private void HoverRegion_Click(object sender, RoutedEventArgs e)
    {
        if (_measurementArmed)
        {
            ClickCount++;
            UpdateHoverStatus();
        }
    }

    private void SetHoverState(string state, bool surfaceVisible)
    {
        _hoverState = state;
        _hoverSurfaceVisible = surfaceVisible;
        HoverFlyoutSurface.Visibility = surfaceVisible ? Visibility.Visible : Visibility.Collapsed;
        UpdateHoverStatus();
    }

    private void UpdateHoverStatus()
    {
        _viewModel.HoverStatusText = JsonSerializer.Serialize(new
        {
            state = _hoverState,
            closeDelayMs = HoverCloseDelayMs,
            surfaceVisible = _hoverSurfaceVisible,
            previewMouseLeftButtonDownCount = PreviewMouseLeftButtonDownCount,
            previewMouseLeftButtonUpCount = PreviewMouseLeftButtonUpCount,
            clickCount = ClickCount,
            focusChangeCount = FocusChangeCount,
            measurementArmed = _measurementArmed,
        });
    }
    private void GuardedGestureSurface_PreviewMouseLeftButtonDown(
        object sender,
        MouseButtonEventArgs e)
    {
        _guardedChildGestureStart = e.GetPosition(GuardedGestureSurface);
        _guardedChildGestureLast = _guardedChildGestureStart;
        _guardedChildPointerDownCount = 1;
        _guardedChildPointerMoveCount = 0;
        _guardedChildPointerUpCount = 0;
        _guardedChildGestureMoved = false;
        _guardedChildLastDeltaX = 0;
        _guardedChildLastDeltaY = 0;
        UpdateGuardedChildGestureStatus();
    }

    private void GuardedGestureSurface_PreviewMouseMove(object sender, MouseEventArgs e)
    {
        if (e.LeftButton != MouseButtonState.Pressed || _guardedChildGestureStart is not { } start)
        {
            return;
        }

        var current = e.GetPosition(GuardedGestureSurface);
        _guardedChildGestureLast = current;
        _guardedChildPointerMoveCount++;
        _guardedChildLastDeltaX = Math.Round(current.X - start.X, 1);
        _guardedChildLastDeltaY = Math.Round(current.Y - start.Y, 1);
        _guardedChildGestureMoved = _guardedChildGestureMoved ||
            _guardedChildLastDeltaX != 0 || _guardedChildLastDeltaY != 0;
        UpdateGuardedChildGestureStatus();
    }

    private void GuardedGestureSurface_PreviewMouseLeftButtonUp(
        object sender,
        MouseButtonEventArgs e)
    {
        if (_guardedChildGestureStart is not { } start)
        {
            return;
        }

        var current = e.GetPosition(GuardedGestureSurface);
        _guardedChildGestureLast = current;
        _guardedChildPointerUpCount = 1;
        _guardedChildLastDeltaX = Math.Round(current.X - start.X, 1);
        _guardedChildLastDeltaY = Math.Round(current.Y - start.Y, 1);
        _guardedChildGestureMoved = _guardedChildGestureMoved ||
            _guardedChildLastDeltaX != 0 || _guardedChildLastDeltaY != 0;
        _guardedChildGestureStart = null;
        UpdateGuardedChildGestureStatus();
    }

    private void UpdateGuardedChildGestureStatus()
    {
        var state = _guardedChildPointerDownCount == 0
            ? "idle"
            : _guardedChildGestureStart is null ? "completed" : "dragging";
        _viewModel.GuardedChildStatusText = JsonSerializer.Serialize(new
        {
            state,
            sourceAutomationId = "guardedChildSource",
            pointerDownCount = _guardedChildPointerDownCount,
            pointerMoveCount = _guardedChildPointerMoveCount,
            pointerUpCount = _guardedChildPointerUpCount,
            moved = _guardedChildGestureMoved,
            deltaX = _guardedChildLastDeltaX,
            deltaY = _guardedChildLastDeltaY,
        });
    }

    private void BtnInvoke_Click(object sender, RoutedEventArgs e)
    {
        _viewModel.InvokeCount++;
        _viewModel.StatusText = $"Invoked {_viewModel.InvokeCount}x";
    }

    /// <summary>
    /// Owned media action. It toggles playback, publishes its own monotonically
    /// numbered receipt and writes this process's diagnostics file, so every piece
    /// of correlation evidence is produced by the application, never the consumer.
    /// </summary>
    private void PerformMediaAction()
    {
        _viewModel.ToggleMedia();
        WriteMediaDiagnostics();
        _viewModel.MediaReceiptText = _viewModel.FormatMediaReceipt();
        _viewModel.StatusText =
            $"WpfWorkflow Media route=Handler state={MainViewModel.MediaState}";
        Console.WriteLine(_viewModel.StatusText);
    }

    /// <summary>
    /// Idle loop for the app-owned worker. It keeps an application frame on the
    /// stack so a debugger stop lands in this assembly, not in native code.
    /// </summary>
    private static void RunMediaIdentityWorker()
    {
        while (true)
        {
            MediaIdentityRendezvous();
        }
    }

    /// <summary>
    /// Breakpoint rendezvous for debug identity evaluation. The stack here is
    /// entirely owned by this application, so a paused evaluation can resolve
    /// <see cref="MainViewModel.MediaEngineId"/> and
    /// <see cref="MainViewModel.MediaInstanceId"/> with a type-qualified name.
    /// </summary>
    private static void MediaIdentityRendezvous()
    {
        // Keep the application frame below the runtime wait frame without pegging a core.
        _ = MainViewModel.MediaEngineId.Length;
        Thread.Sleep(50);
    }

    /// <summary>
    /// Owned media handler. Only an actual UI invocation runs this, so an armed
    /// tracepoint on its body proves the measured action reached the app handler
    /// rather than the startup seed.
    /// </summary>
    private void MediaPlayPause_Click(object sender, RoutedEventArgs e)
    {
        PerformMediaAction();
    }

    /// <summary>
    /// Atomically publish the current media diagnostics for the launched fixture.
    /// The paths are supplied only to this process, so every byte of evidence is
    /// written by the application that is under measurement.
    /// </summary>
    private void WriteMediaDiagnostics()
    {
        WriteMediaDiagnosticsFile(_mediaDiagnosticsPath, null);
        // A deliberately contradictory report from the same application: its
        // diagnostics claim a different media instance than its live state. This
        // is the genuine conflict control, written by the app, not the consumer.
        WriteMediaDiagnosticsFile(_mediaConflictPath, "previous-media-instance");
    }

    private static void WriteMediaDiagnosticsFile(string? path, string? instanceOverride)
    {
        if (string.IsNullOrEmpty(path))
        {
            return;
        }

        string payload = JsonSerializer.Serialize(new
        {
            schema = "netcoredbg.runtime_smoke.diagnostics.v1",
            app = new { name = "WpfSmokeApp" },
            process = new { process_id = Environment.ProcessId },
            status = "PASS",
            observations = new[] { new { kind = "media.playback", status = "PASS" } },
            redaction = new { omit_fields = Array.Empty<string>() },
            limits = new { max_text_length = 240, max_list_items = 8, max_json_bytes = 32768 },
            correlation = new
            {
                schema = "netcoredbg.runtime_smoke.correlation.v1",
                media_engine_id = MainViewModel.MediaEngineId,
                media_instance_id = instanceOverride ?? MainViewModel.MediaInstanceId,
            },
        });
        string temporary = path + ".tmp";
        File.WriteAllText(temporary, payload);
        File.Move(temporary, path, overwrite: true);
    }

    private void BtnScoped_Click(object sender, RoutedEventArgs e)
    {
        _viewModel.StatusText = "Scoped button clicked";
    }


    private void SubmenuChild_Click(object sender, RoutedEventArgs e)
    {
        _viewModel.StatusText = "WpfWorkflow Submenu child invoked";
    }

    private void ButtonCharlistRemove_Click(object sender, RoutedEventArgs e)
    {
        _viewModel.SelectorSafetyCount++;
        _viewModel.SelectorSafetyStatusText =
            $"Selector side effects: {_viewModel.SelectorSafetyCount}";
    }

    private void BtnOpenFile_Click(object sender, RoutedEventArgs e)
    {
        var dialog = new OpenFileDialog
        {
            Title = "Select a file",
            Filter = "All files (*.*)|*.*",
        };
        if (dialog.ShowDialog() == true)
        {
            _viewModel.StatusText = $"Selected: {dialog.FileName}";
        }
    }

    private void DataGrid_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressSelectionSync || sender is not DataGrid grid || grid.SelectedIndex < 0)
        {
            return;
        }

        _dataGridAnchorIndex = grid.SelectedIndex;
        _dataGridCurrentIndex = grid.SelectedIndex;
    }

    private void DataGrid_PreviewKeyDown(object sender, KeyEventArgs e)
    {
        if (e.Key is not (Key.Down or Key.Up))
        {
            return;
        }

        var grid = (DataGrid)sender;
        var shiftHeld = Keyboard.Modifiers.HasFlag(ModifierKeys.Shift);
        if (shiftHeld)
        {
            var direction = e.Key == Key.Down ? 1 : -1;
            _dataGridCurrentIndex = Math.Clamp(
                _dataGridCurrentIndex + direction,
                0,
                grid.Items.Count - 1);
            ApplySelectionRange(grid, _dataGridAnchorIndex, _dataGridCurrentIndex);
            e.Handled = true;
        }
        else
        {
            var direction = e.Key == Key.Down ? 1 : -1;
            _dataGridCurrentIndex = Math.Clamp(
                _dataGridCurrentIndex + direction,
                0,
                grid.Items.Count - 1);
            _dataGridAnchorIndex = _dataGridCurrentIndex;
        }

        var selectedNames = grid.SelectedItems
            .OfType<CueRow>()
            .Select(row => row.Phrase)
            .ToArray();
        var selected = string.Join(",", selectedNames);
        _viewModel.StatusText = $"DataGridArrow key={e.Key} shift={shiftHeld} selected={selected}";
        Console.WriteLine(_viewModel.StatusText);
    }

    private void CueDataGrid_PreviewMouseLeftButtonDown(object sender, MouseButtonEventArgs e)
    {
        ResetDragState();
        if (Keyboard.Modifiers != ModifierKeys.None) return;

        var point = e.GetPosition(CueDataGrid);
        var source = FindCueRowFromEventSource(e.OriginalSource) ?? FindVisibleCueRowAtPoint(point).Row;
        if (source is null) return;
        _pendingCueDrag = (point, BuildCueDragPayload(source));
        if (CueDataGrid.SelectedItems.Contains(source)) e.Handled = true;
    }

    private void CueDataGrid_PreviewMouseLeftButtonUp(object sender, MouseButtonEventArgs e)
    {
        _pendingCueDrag = null;
        if (_capturedCueDrag is not { } payload || !CueDataGrid.IsMouseCaptured) return;
        var point = e.GetPosition(CueDataGrid);
        var target = CueDataGrid.InputHitTest(point);
        EndCueCapture();
        e.Handled = true;
        if (target is not null) DropCueAt(payload, point, target);
    }

    private void CancelCueDrag(object sender, KeyEventArgs e)
    {
        if (e.Key != Key.Escape) return;
        EndCueCapture();
        e.Handled = true;
    }

    private void LostCueCapture(object sender, MouseEventArgs e)
    {
        if (!CueDataGrid.IsMouseCaptured) EndCueCapture();
    }

    private void EndCueCapture()
    {
        if (_capturedCueDrag is null) return;
        _capturedCueDrag = null;
        PreviewKeyDown -= CancelCueDrag;
        CueDataGrid.LostMouseCapture -= LostCueCapture;
        if (CueDataGrid.IsMouseCaptured) CueDataGrid.ReleaseMouseCapture();
    }

    private void CueDataGrid_PreviewMouseMove(object sender, MouseEventArgs e)
    {
        if (e.LeftButton != MouseButtonState.Pressed) return;
        var current = e.GetPosition(CueDataGrid);
        if (_pendingCueDrag is { } drag)
        {
            if (Math.Abs(current.X - drag.Start.X) < SystemParameters.MinimumHorizontalDragDistance &&
                Math.Abs(current.Y - drag.Start.Y) < SystemParameters.MinimumVerticalDragDistance) return;
            _pendingCueDrag = null;
            if (!CueDataGrid.CaptureMouse()) return;
            _capturedCueDrag = drag.Payload;
            CueDataGrid.LostMouseCapture += LostCueCapture;
            PreviewKeyDown += CancelCueDrag;
        }
        if (_capturedCueDrag is not { } payload) return;
        e.Handled = true;
        if (new Rect(CueDataGrid.RenderSize).Contains(current))
        {
            TrackCueEdge(current, payload);
            return;
        }
        EndCueCapture();
        TransferCueDrag(payload);
    }

    private void TransferCueDrag(CueDragPayload payload)
    {
        Point? last = null;
        void OnFeedback(object sender, GiveFeedbackEventArgs args)
        {
            if (!GetCursorPos(out var screen)) return;
            var point = CueDataGrid.PointFromScreen(new Point(screen.X, screen.Y));
            if (point == last) return;
            last = point;
            TrackCueEdge(point, payload);
        }

        CueDataGrid.GiveFeedback += OnFeedback;
        try { DragDrop.DoDragDrop(CueDataGrid, payload, DragDropEffects.Move); }
        finally { CueDataGrid.GiveFeedback -= OnFeedback; }
    }

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern bool GetCursorPos(out System.Drawing.Point point);

    private void CueDataGrid_DragOver(object sender, DragEventArgs e)
    {
        if (!TryGetCueDragPayload(e, out _)) return;
        e.Effects = DragDropEffects.Move;
        e.Handled = true;
    }

    private void TrackCueEdge(Point point, CueDragPayload payload)
    {
        var direction = ScrollCueGridNearEdge(point);
        if (direction is null)
        {
            return;
        }

        var (firstVisible, lastVisible) = GetVisibleCueRange();
        _lastEdgeScrollDirection = direction;
        _lastEdgeScrollFirstVisible = firstVisible;
        _lastEdgeScrollLastVisible = lastVisible;
        _viewModel.StatusText =
            $"WpfWorkflow DragEdgeScroll direction={direction} sourceIdentity={payload.SourceRow.Phrase} selectedPayloadMode={payload.SelectionMode} firstVisible={firstVisible} lastVisible={lastVisible}";
        Console.WriteLine(_viewModel.StatusText);
    }

    private void CueDataGrid_Drop(object sender, DragEventArgs e)
    {
        if (!TryGetCueDragPayload(e, out var payload))
        {
            return;
        }

        DropCueAt(payload, e.GetPosition(CueDataGrid), e.OriginalSource);
    }

    private void DropCueAt(CueDragPayload payload, Point dropPoint, object source)
    {
        var (boundsTargetRow, boundsTargetIndex, boundsTarget) = FindVisibleCueRowAtPoint(dropPoint);
        var targetRow = FindCueRowFromEventSource(source);
        var diagnostics = new CueDropDiagnostics(
            dropPoint,
            targetRow,
            boundsTargetRow,
            boundsTargetIndex,
            boundsTarget);
        if (targetRow is null)
        {
            _viewModel.StatusText =
                $"WpfWorkflow DragReorder blocked sourceIdentity={payload.SourceRow.Phrase} targetIdentity=<none> " +
                $"dropPoint={Math.Round(diagnostics.DropPoint.X)},{Math.Round(diagnostics.DropPoint.Y)} " +
                $"dropOriginTarget=<none> dropBoundsTarget={boundsTargetRow?.Phrase ?? "<none>"} " +
                $"dropBoundsIndex={boundsTargetIndex} dropBoundsTop={RoundedRectEdge(boundsTarget.Top)} " +
                $"dropBoundsBottom={RoundedRectEdge(boundsTarget.Bottom)}";
            Console.WriteLine(_viewModel.StatusText);
            return;
        }

        MoveCueRows(payload, targetRow, diagnostics);
    }

    private void CharactersListBox_SelectionChanged(object sender, SelectionChangedEventArgs e)
    {
        if (_suppressCharacterSelection || CharactersListBox.SelectedItem is not CharacterRow character)
        {
            return;
        }

        AssignCharacter(character);
    }

    private void CharGender_Checked(object sender, RoutedEventArgs e)
    {
        if (_suppressCharacterSelection || sender is not CheckBox checkbox ||
            checkbox.DataContext is not CharacterRow character)
        {
            return;
        }

        var newValue = checkbox.IsChecked == true;
        var oldValue = !newValue;
        _undoStack.Push(() =>
        {
            _suppressCharacterSelection = true;
            try
            {
                character.IsFemale = oldValue;
            }
            finally
            {
                _suppressCharacterSelection = false;
            }
            _viewModel.GenderStatusText = $"{character.Name} {character.GenderLabel}";
            FocusCueGrid();
        });

        _viewModel.GenderStatusText = $"{character.Name} {character.GenderLabel}";
        _viewModel.StatusText = $"WpfWorkflow ToggleGender character={character.Name} state={character.GenderLabel}";
        Console.WriteLine($"WpfWorkflow ToggleGender character={character.Name} state={character.GenderLabel}");
        WriteMutableState($"gender={character.Name}:{character.GenderLabel}");
    }

    private void Undo_Click(object sender, RoutedEventArgs e)
    {
        UndoLatest();
    }

    private void AssignCharacter(CharacterRow character)
    {
        var selectedRows = CueDataGrid.SelectedItems.OfType<CueRow>().ToArray();
        if (selectedRows.Length == 0 && CueDataGrid.SelectedItem is CueRow current)
        {
            selectedRows = new[] { current };
        }

        if (selectedRows.Length == 0)
        {
            return;
        }

        var before = selectedRows
            .Select(row => (Row: row, Character: row.Character))
            .ToArray();
        _undoStack.Push(() =>
        {
            foreach (var item in before)
            {
                item.Row.Character = item.Character;
            }
            FocusCueGrid();
        });

        foreach (var row in selectedRows)
        {
            row.Character = character.Name;
        }

        _viewModel.StatusText =
            $"WpfWorkflow AssignCharacter route=ListInvoke selectedCount={selectedRows.Length} character={character.Name}";
        Console.WriteLine(_viewModel.StatusText);
        WriteMutableState($"assigned={character.Name};count={selectedRows.Length}");

        txtOutput.Focus();
    }

    private void UndoLatest()
    {
        if (_undoStack.Count == 0)
        {
            _viewModel.StatusText = "WpfWorkflow Undo route=Menu empty=True";
            Console.WriteLine(_viewModel.StatusText);
            FocusCueGrid();
            return;
        }

        _undoStack.Pop().Invoke();
        _viewModel.StatusText = "WpfWorkflow Undo route=Menu";
        Console.WriteLine(_viewModel.StatusText);
        WriteMutableState("undo=latest");
        FocusCueGrid();
    }

    private void FocusCueGrid()
    {
        CueDataGrid.Focus();
        Keyboard.Focus(CueDataGrid);
    }

    private CueDragPayload BuildCueDragPayload(CueRow sourceRow)
    {
        var rows = _viewModel.CueRows;
        var selectedRows = CueDataGrid.SelectedItems
            .OfType<CueRow>()
            .Where(row => rows.Contains(row))
            .Distinct()
            .OrderBy(row => rows.IndexOf(row))
            .ToArray();
        if (selectedRows.Length == 0 || !selectedRows.Contains(sourceRow))
        {
            selectedRows = new[] { sourceRow };
        }

        var selectionMode = selectedRows.Length <= 1
            ? "single"
            : IsContiguousSelection(selectedRows)
                ? "contiguous"
                : "non_contiguous";
        return new CueDragPayload(sourceRow, selectedRows, selectionMode);
    }

    private bool TryGetCueDragPayload(DragEventArgs e, out CueDragPayload payload)
    {
        if (e.Data.GetData(typeof(CueDragPayload)) is CueDragPayload dragPayload)
        {
            payload = dragPayload;
            return true;
        }

        if (e.Data.GetData(typeof(CueRow)) is CueRow sourceRow)
        {
            payload = BuildCueDragPayload(sourceRow);
            return true;
        }

        payload = new CueDragPayload(
            new CueRow(string.Empty, string.Empty, string.Empty, string.Empty),
            Array.Empty<CueRow>(),
            "none");
        return false;
    }

    private bool IsContiguousSelection(IReadOnlyList<CueRow> selectedRows)
    {
        if (selectedRows.Count <= 1)
        {
            return true;
        }

        var rows = _viewModel.CueRows;
        var indices = selectedRows
            .Select(row => rows.IndexOf(row))
            .Where(index => index >= 0)
            .OrderBy(index => index)
            .ToArray();
        return indices.Length == selectedRows.Count &&
            indices[^1] - indices[0] + 1 == selectedRows.Count;
    }

    private void MoveCueRows(
        CueDragPayload payload,
        CueRow targetRow,
        CueDropDiagnostics diagnostics)
    {
        var rows = _viewModel.CueRows;
        var targetIndex = rows.IndexOf(targetRow);
        var payloadRows = payload.Rows
            .Where(row => rows.Contains(row))
            .Distinct()
            .OrderBy(row => rows.IndexOf(row))
            .ToArray();
        if (payloadRows.Length == 0 || targetIndex < 0)
        {
            _viewModel.StatusText =
                $"WpfWorkflow DragReorder blocked sourceIdentity={payload.SourceRow.Phrase} targetIdentity={targetRow.Phrase}";
            Console.WriteLine(_viewModel.StatusText);
            return;
        }

        var selectedPayloadBefore = SelectedPayloadIdentities(payloadRows);
        if (!payloadRows.Contains(targetRow))
        {
            var originalIndices = payloadRows
                .Select(row => rows.IndexOf(row))
                .ToArray();
            var removedBeforeTarget = originalIndices.Count(index => index >= 0 && index < targetIndex);
            foreach (var row in payloadRows)
            {
                rows.Remove(row);
            }

            var insertIndex = targetIndex - removedBeforeTarget;
            if (removedBeforeTarget > 0)
            {
                insertIndex++;
            }
            insertIndex = Math.Clamp(insertIndex, 0, rows.Count);
            foreach (var row in payloadRows)
            {
                rows.Insert(insertIndex, row);
                insertIndex++;
            }
        }

        var edgeScrollDirection = _lastEdgeScrollDirection;
        var edgeFirstVisible = _lastEdgeScrollFirstVisible;
        var edgeLastVisible = _lastEdgeScrollLastVisible;
        ResetEdgeScrollEvidence();

        _suppressSelectionSync = true;
        try
        {
            CueDataGrid.SelectedItems.Clear();
            foreach (var row in payloadRows)
            {
                CueDataGrid.SelectedItems.Add(row);
            }
        }
        finally
        {
            _suppressSelectionSync = false;
        }

        CueDataGrid.ScrollIntoView(payload.SourceRow);
        var selectedPayloadAfter = SelectedPayloadIdentities(payloadRows);
        var orderFingerprint = string.Join(">", rows.Select(row => row.Phrase));
        _viewModel.StatusText =
            $"WpfWorkflow DragReorder sourceIdentity={payload.SourceRow.Phrase} targetIdentity={targetRow.Phrase} " +
            $"selectedPayloadMode={payload.SelectionMode} selectedPayloadBefore={selectedPayloadBefore} " +
            $"selectedPayloadAfter={selectedPayloadAfter} edgeScrollDirection={edgeScrollDirection} " +
            $"edgeFirstVisible={edgeFirstVisible} edgeLastVisible={edgeLastVisible} " +
            $"dropPoint={Math.Round(diagnostics.DropPoint.X)},{Math.Round(diagnostics.DropPoint.Y)} " +
            $"dropOriginTarget={diagnostics.OriginalTarget?.Phrase ?? "<none>"} " +
            $"dropBoundsTarget={diagnostics.BoundsTarget?.Phrase ?? "<none>"} " +
            $"dropBoundsIndex={diagnostics.BoundsTargetIndex} " +
            $"dropBoundsTop={RoundedRectEdge(diagnostics.Bounds.Top)} " +
            $"dropBoundsBottom={RoundedRectEdge(diagnostics.Bounds.Bottom)} " +
            $"orderFingerprint={orderFingerprint}";
        Console.WriteLine(_viewModel.StatusText);
        WriteMutableState($"drag-reorder={payload.SourceRow.Phrase}->{targetRow.Phrase};selected={selectedPayloadAfter};order={orderFingerprint}");
    }

    private static string SelectedPayloadIdentities(IEnumerable<CueRow> rows)
    {
        return string.Join("|", rows.Select(row => row.Phrase));
    }

    private string? ScrollCueGridNearEdge(Point point)
    {
        if (point.X < 0 || point.X >= CueDataGrid.ActualWidth || point.Y < 0 || point.Y >= CueDataGrid.ActualHeight ||
            FindVisualChild<DataGridRowsPresenter>(CueDataGrid) is not IScrollInfo rows)
            return null;

        var height = CueDataGrid.ActualHeight;
        var step = point.Y >= height - Math.Max(20.0, height * 0.18) ? 1 :
            point.Y <= Math.Max(48.0, height * 0.32) ? -1 : 0;
        if (step == 0) return null;
        var before = rows.VerticalOffset;
        var next = Math.Clamp(before + step, 0, Math.Max(0, rows.ExtentHeight - rows.ViewportHeight));
        if (next == before) return null;
        rows.SetVerticalOffset(next);
        CueDataGrid.UpdateLayout();
        if ((rows.VerticalOffset - before) * step <= 0) return null;
        return step > 0 ? "down" : "up";
    }

    private (int First, int Last) GetVisibleCueRange()
    {
        var first = -1;
        var last = -1;
        for (var index = 0; index < CueDataGrid.Items.Count; index++)
        {
            if (CueDataGrid.ItemContainerGenerator.ContainerFromIndex(index) is not DataGridRow row)
            {
                continue;
            }

            try
            {
                var bounds = row
                    .TransformToAncestor(CueDataGrid)
                    .TransformBounds(new Rect(new Size(row.ActualWidth, row.ActualHeight)));
                if (bounds.Bottom < 0 || bounds.Top > CueDataGrid.ActualHeight)
                {
                    continue;
                }
            }
            catch (InvalidOperationException)
            {
                continue;
            }

            if (first < 0)
            {
                first = index;
            }
            last = index;
        }

        return (first, last);
    }

    private (CueRow? Row, int Index, Rect Bounds) FindVisibleCueRowAtPoint(Point point)
    {
        for (var index = 0; index < CueDataGrid.Items.Count; index++)
        {
            if (CueDataGrid.ItemContainerGenerator.ContainerFromIndex(index) is not DataGridRow row ||
                row.Item is not CueRow cueRow)
            {
                continue;
            }

            Rect bounds;
            try
            {
                bounds = row
                    .TransformToAncestor(CueDataGrid)
                    .TransformBounds(new Rect(new Size(row.ActualWidth, row.ActualHeight)));
            }
            catch (InvalidOperationException)
            {
                continue;
            }

            if (bounds.Contains(point))
            {
                return (cueRow, index, bounds);
            }
        }

        return (null, -1, Rect.Empty);
    }

    private static int RoundedRectEdge(double value)
    {
        return double.IsFinite(value) ? (int)Math.Round(value) : -1;
    }

    private void ResetEdgeScrollEvidence()
    {
        _lastEdgeScrollDirection = "none";
        _lastEdgeScrollFirstVisible = -1;
        _lastEdgeScrollLastVisible = -1;
    }

    private static T? FindVisualChild<T>(DependencyObject parent)
        where T : DependencyObject
    {
        for (var index = 0; index < VisualTreeHelper.GetChildrenCount(parent); index++)
        {
            var child = VisualTreeHelper.GetChild(parent, index);
            if (child is T typed)
            {
                return typed;
            }

            var descendant = FindVisualChild<T>(child);
            if (descendant is not null)
            {
                return descendant;
            }
        }

        return null;
    }

    private CueRow? FindCueRowFromEventSource(object source)
    {
        var current = source as DependencyObject;
        while (current is not null)
        {
            if (current is DataGridRow { Item: CueRow cueRow })
            {
                return cueRow;
            }

            current = VisualTreeHelper.GetParent(current);
        }

        return null;
    }

    private void WriteMutableState(string value)
    {
        if (string.IsNullOrWhiteSpace(_mutableFile))
        {
            return;
        }

        try
        {
            File.WriteAllText(_mutableFile, value);
        }
        catch (IOException)
        {
            // The smoke fixture should keep running even when the optional
            // mutable-state file is locked or unavailable.
        }
        catch (UnauthorizedAccessException)
        {
        }
    }

    private void ApplySelectionRange(DataGrid grid, int startIndex, int endIndex)
    {
        var start = Math.Min(startIndex, endIndex);
        var end = Math.Max(startIndex, endIndex);
        _suppressSelectionSync = true;
        try
        {
            grid.SelectedItems.Clear();
            for (var index = start; index <= end; index++)
            {
                grid.SelectedItems.Add(grid.Items[index]);
            }

            if (grid.Columns.Count > 0)
            {
                grid.CurrentCell = new DataGridCellInfo(grid.Items[endIndex], grid.Columns[0]);
            }
            grid.ScrollIntoView(grid.Items[endIndex]);
        }
        finally
        {
            _suppressSelectionSync = false;
        }
    }
}

public enum GuardedChildDriftMode
{
    None,
    Identity,
    Rectangle,
}

public sealed class GuardedChildDriftButton : Button
{
    public static readonly DependencyProperty DriftModeProperty = DependencyProperty.Register(
        nameof(DriftMode),
        typeof(GuardedChildDriftMode),
        typeof(GuardedChildDriftButton),
        new PropertyMetadata(GuardedChildDriftMode.None));

    private int _boundingRectangleReads;

    public GuardedChildDriftMode DriftMode
    {
        get => (GuardedChildDriftMode)GetValue(DriftModeProperty);
        set => SetValue(DriftModeProperty, value);
    }

    protected override AutomationPeer OnCreateAutomationPeer() =>
        new GuardedChildDriftButtonAutomationPeer(this);
    internal void ResetDriftEvidence()
    {
        _boundingRectangleReads = 0;
        if (DriftMode == GuardedChildDriftMode.Identity)
        {
            AutomationProperties.SetAutomationId(this, "guardedChildIdentityDrift");
            AutomationProperties.SetName(this, "Guarded child identity drift");
        }
    }


    internal Rect ReadAutomationBounds(Rect bounds)
    {
        _boundingRectangleReads++;
        if (_boundingRectangleReads == 1 && DriftMode == GuardedChildDriftMode.Identity)
        {
            AutomationProperties.SetAutomationId(this, "guardedChildIdentityDrifted");
            AutomationProperties.SetName(this, "Guarded child identity drifted");
        }

        return DriftMode == GuardedChildDriftMode.Rectangle && _boundingRectangleReads > 1
            ? new Rect(bounds.X + 1, bounds.Y, bounds.Width, bounds.Height)
            : bounds;
    }

    private sealed class GuardedChildDriftButtonAutomationPeer : ButtonAutomationPeer
    {
        private readonly GuardedChildDriftButton _owner;

        internal GuardedChildDriftButtonAutomationPeer(GuardedChildDriftButton owner)
            : base(owner)
        {
            _owner = owner;
        }

        protected override Rect GetBoundingRectangleCore() =>
            _owner.ReadAutomationBounds(base.GetBoundingRectangleCore());
    }
}

public class MainViewModel : INotifyPropertyChanged
{
    private readonly record struct CueRowSeed(
        string Start,
        string End,
        string Character,
        string Phrase);

    private readonly record struct CharacterSeed(string Name, bool IsFemale);

    private static readonly string[] CanonicalItems =
    {
        "Item 1",
        "Item 2",
        "Item 3",
        "Item 4",
        "Item 5",
    };

    private static readonly CueRowSeed[] CanonicalCueRowSeeds =
    {
        new("00:00:01.0", "00:00:03.0", "Narrator", "Fixture cue one"),
        new("00:00:04.0", "00:00:06.0", "Narrator", "Fixture cue two"),
        new("00:00:07.0", "00:00:09.0", "Narrator", "Fixture cue three"),
        new("00:00:10.0", "00:00:12.0", "Narrator", "Fixture cue four"),
        new("00:00:13.0", "00:00:15.0", "Narrator", "Fixture cue five"),
        new("00:00:16.0", "00:00:18.0", "Narrator", "Fixture cue six"),
        new("00:00:19.0", "00:00:21.0", "Narrator", "Fixture cue seven"),
        new("00:00:22.0", "00:00:24.0", "Narrator", "Fixture cue eight"),
        new("00:00:25.0", "00:00:27.0", "Narrator", "Fixture cue nine"),
        new("00:00:28.0", "00:00:30.0", "Narrator", "Fixture cue ten"),
        new("00:00:31.0", "00:00:33.0", "Narrator", "Fixture cue eleven"),
        new("00:00:34.0", "00:00:36.0", "Narrator", "Fixture cue twelve"),
        new("00:00:37.0", "00:00:39.0", "Narrator", "Fixture cue thirteen"),
        new("00:00:40.0", "00:00:42.0", "Narrator", "Fixture cue fourteen"),
        new("00:00:43.0", "00:00:45.0", "Narrator", "Fixture cue fifteen"),
        new("00:00:46.0", "00:00:48.0", "Narrator", "Fixture cue sixteen"),
        new("00:00:49.0", "00:00:51.0", "Narrator", "Fixture cue seventeen"),
        new("00:00:52.0", "00:00:54.0", "Narrator", "Fixture cue eighteen"),
        new("00:00:55.0", "00:00:57.0", "Narrator", "Fixture cue nineteen"),
        new("00:00:58.0", "00:00:60.0", "Narrator", "Fixture cue twenty"),
        new("00:00:61.0", "00:00:63.0", "Narrator", "Fixture cue twenty-one"),
        new("00:00:64.0", "00:00:66.0", "Narrator", "Fixture cue twenty-two"),
        new("00:00:67.0", "00:00:69.0", "Narrator", "Fixture cue twenty-three"),
        new("00:00:70.0", "00:00:72.0", "Narrator", "Fixture cue twenty-four"),
    };

    private static readonly CharacterSeed[] CanonicalCharacterSeeds =
    {
        new("ALICE", IsFemale: false),
        new("BOB", IsFemale: false),
    };

    private string _statusText = "Ready";
    private string _genderStatusText = "No gender change";
    private string _selectorSafetyStatusText = "Selector side effects: 0";
    private string _hoverStatusText = string.Empty;
    private string _guardedChildStatusText = string.Empty;
    private string _galleryStatusText = string.Empty;
    private string _keyEventStatusText = string.Empty;
    private string _mediaReceiptText = string.Empty;
    private bool _isFeatureEnabled;
    private int _invokeCount;
    private int _selectorSafetyCount;
    private int _mediaReceiptSequence;

    /// <summary>
    /// Media engine identity published by this fixture process.
    /// Static and type-qualified on purpose: a debugger expression must resolve
    /// in any paused frame, not only inside a MainWindow instance method.
    /// </summary>
    public static string MediaEngineId { get; } = "wpf-smoke-engine";

    /// <summary>Media instance identity, unique to this process launch.</summary>
    public static string MediaInstanceId { get; } =
        $"wpf-smoke-media-{Guid.NewGuid():N}";

    // A debugger can read this field without calling property getters or String.Concat.
    public static readonly string MediaIdentityPair = $"{MediaEngineId}|{MediaInstanceId}";

    /// <summary>Media state, readable from any frame as a static member.</summary>
    public static string MediaState { get; private set; } = "Paused";

    public string MediaReceiptText
    {
        get => _mediaReceiptText;
        set { _mediaReceiptText = value; OnPropertyChanged(); }
    }

    /// <summary>Advance the media state as the owned handler would.</summary>
    public void ToggleMedia()
    {
        MediaState = MediaState == "Playing" ? "Paused" : "Playing";
        _mediaReceiptSequence++;
    }

    /// <summary>
    /// Serialize the handler's own receipt. The sequence is monotonic per process,
    /// so a consumer can prove it read a receipt written after the request.
    /// </summary>
    public string FormatMediaReceipt()
    {
        return JsonSerializer.Serialize(new
        {
            schema = "netcoredbg.runtime_smoke.correlation.v1",
            sequence = _mediaReceiptSequence,
            media_engine_id = MediaEngineId,
            media_instance_id = MediaInstanceId,
            state = MediaState,
        });
    }

    public MainViewModel()
    {
        ResetToCanonicalState();
    }

    public string StatusText
    {
        get => _statusText;
        set { _statusText = value; OnPropertyChanged(); }
    }

    public bool IsFeatureEnabled
    {
        get => _isFeatureEnabled;
        set { _isFeatureEnabled = value; OnPropertyChanged(); }
    }

    public int InvokeCount
    {
        get => _invokeCount;
        set { _invokeCount = value; OnPropertyChanged(); }
    }

    public string GenderStatusText
    {
        get => _genderStatusText;
        set { _genderStatusText = value; OnPropertyChanged(); }
    }

    public int SelectorSafetyCount
    {
        get => _selectorSafetyCount;
        set { _selectorSafetyCount = value; OnPropertyChanged(); }
    }

    public string SelectorSafetyStatusText
    {
        get => _selectorSafetyStatusText;
        set { _selectorSafetyStatusText = value; OnPropertyChanged(); }
    }

    public string HoverStatusText
    {
        get => _hoverStatusText;
        set { _hoverStatusText = value; OnPropertyChanged(); }
    }

    public string GuardedChildStatusText
    {
        get => _guardedChildStatusText;
        set { _guardedChildStatusText = value; OnPropertyChanged(); }
    }

    public string GalleryStatusText
    {
        get => _galleryStatusText;
        set { _galleryStatusText = value; OnPropertyChanged(); }
    }

    public string KeyEventStatusText
    {
        get => _keyEventStatusText;
        set { _keyEventStatusText = value; OnPropertyChanged(); }
    }


    public ObservableCollection<string> Items { get; } = new();

    public ObservableCollection<CueRow> CueRows { get; } = new();

    public ObservableCollection<CharacterRow> Characters { get; } = new();

    public void ResetToCanonicalState()
    {
        SeedCanonicalCollections();
        StatusText = "Ready";
        GenderStatusText = "No gender change";
        SelectorSafetyStatusText = "Selector side effects: 0";
        HoverStatusText = string.Empty;
        GuardedChildStatusText = string.Empty;
        GalleryStatusText = string.Empty;
        KeyEventStatusText = string.Empty;
        MediaReceiptText = string.Empty;
        MediaState = "Paused";
        IsFeatureEnabled = false;
        InvokeCount = 0;
        SelectorSafetyCount = 0;
    }

    private void SeedCanonicalCollections()
    {
        Items.Clear();
        foreach (var item in CanonicalItems)
        {
            Items.Add(item);
        }

        CueRows.Clear();
        foreach (var seed in CanonicalCueRowSeeds)
        {
            CueRows.Add(new CueRow(seed.Start, seed.End, seed.Character, seed.Phrase));
        }

        Characters.Clear();
        foreach (var seed in CanonicalCharacterSeeds)
        {
            Characters.Add(new CharacterRow(seed.Name, seed.IsFemale));
        }
    }

    public event PropertyChangedEventHandler? PropertyChanged;

    protected void OnPropertyChanged([CallerMemberName] string? name = null)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));
    }
}

public class CueRow : INotifyPropertyChanged
{
    private string _character;

    public CueRow(string start, string end, string character, string phrase)
    {
        Start = start;
        End = end;
        _character = character;
        Phrase = phrase;
    }

    public string Start { get; }

    public string End { get; }

    public string Character
    {
        get => _character;
        set { _character = value; OnPropertyChanged(); }
    }

    public string Phrase { get; }

    public override string ToString() => Phrase;

    public event PropertyChangedEventHandler? PropertyChanged;

    private void OnPropertyChanged([CallerMemberName] string? name = null)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));
    }
}

public class CharacterRow : INotifyPropertyChanged
{
    private bool _isFemale;

    public CharacterRow(string name, bool isFemale)
    {
        Name = name;
        _isFemale = isFemale;
    }

    public string Name { get; }

    public bool IsFemale
    {
        get => _isFemale;
        set
        {
            if (_isFemale == value)
            {
                return;
            }

            _isFemale = value;
            OnPropertyChanged();
            OnPropertyChanged(nameof(GenderLabel));
        }
    }

    public string GenderLabel => IsFemale ? "female" : "male";

    public event PropertyChangedEventHandler? PropertyChanged;

    private void OnPropertyChanged([CallerMemberName] string? name = null)
    {
        PropertyChanged?.Invoke(this, new PropertyChangedEventArgs(name));
    }
}
