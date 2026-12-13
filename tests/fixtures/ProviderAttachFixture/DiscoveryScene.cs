using System.Globalization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Controls;
using System.Windows.Input;
using System.Windows.Interop;
using System.Windows.Threading;
using NativeDiscoveryFixture;

namespace ProviderAttachFixture;

/// <summary>
/// Opt-in self-driving scene for NCD-028. Active only when
/// <c>NATIVE_DISCOVERY_ORACLE_DIR</c> is set; the ordinary attach fixture keeps its
/// existing behaviour otherwise. With <c>NATIVE_DISCOVERY_ROLE=decoy</c> the same
/// binary runs a foreign single-window decoy instead.
/// </summary>
internal sealed class DiscoveryScene
{
    private readonly string _directory;
    private readonly DiscoveryObservationWriter _writer;
    private readonly DispatcherTimer _timer;
    private readonly List<string> _appliedActions = new();
    private readonly List<DiscoveryWindowFact> _closedWindows = new();
    private readonly List<DiscoveryRejection> _rejections = new();
    private readonly DiscoveryInputTracker _input = new();
    private readonly DecoySceneState? _decoy;
    private readonly PointerScene? _pointer;
    private readonly bool _physicalClickWitness =
        Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS") == "1";
    private readonly bool _literalPromptGrid =
        Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PROMPT_GRID") == "1";
    private PromptGridScene? _promptGrid;
    private readonly KeyboardScene? _keyboard;
    private ComposedCapture? _capture;
    private Border? _captureMarker;
    private readonly HeldModifierSelection? _heldSelection;
    private readonly DiscoveryObservationWriter? _pointerWriter;
    private PatternScene? _patterns, _otherPatterns;
    private Button? _namedButton;
    private TextBlock? _emptyReadMarker;
    private GroupBox? _ambiguousReadGroup;
    private SelectorFaultButton? _selectorFault;
    private int _namedInvocations, _replacementInvocations, _duplicateInvocations, _namedPointerDown, _namedKeyDown;
    private bool _replacedNamedButton;
    private int _decoyStateChanges;
    private bool? _physicalActivationAllowed;
    private HostedForegroundGuard? _foregroundGuard;
    private FileDialogScene? _fileDialogs;

    private string _rejectionReason = string.Empty;

    // Kept here rather than in the shared protocol file: only the WPF opt-in scene
    // owns grids, and the consumer repeats these two literals.
    private const string SelectedGridAutomationId = "DiscoverySelectedGrid";
    private const string EmptyGridAutomationId = "DiscoveryEmptyGrid";

    private DiscoveryPostResult? _post;
    private SnapshotScene? _snapshotScene;
    private readonly bool _virtualGridEnabled;
    private VirtualGridScene? _virtualGrid;
    private DataGrid? _selectedGrid;
    private object? _originalSelectedGridRow;
    private readonly FocusSceneState? _focus;
    private readonly ThemeScene? _theme;

    private long _sequence;
    private bool _exitRequested;
    private Window? _main;
    private Window? _modal;
    private Window? _popup;
    private string? _mainHandle;
    private string? _modalHandle;
    private string? _popupHandle;

    private DiscoveryScene(string directory, bool decoy, bool focus)
    {
        _directory = directory;
        _virtualGridEnabled = Environment.GetEnvironmentVariable(DiscoveryContract.VirtualGridVariable) == "1";
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_HELD_MODIFIERS") == "1")
        {
            _keyboard = new KeyboardScene();
            _pointer = new PointerScene();
            if (!decoy) _heldSelection = new HeldModifierSelection();
        }
        else if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SCOPED_KEYS") == "1") _keyboard = new KeyboardScene();
        if (Environment.GetEnvironmentVariable(VirtualGridScene.GestureProfile) == "1")
            _pointer = new PointerScene();
        if (decoy)
        {
            _decoy = new DecoySceneState();
            if (_physicalClickWitness && _pointer is null) _pointer = new PointerScene();
        }
        else if (focus)
            _focus = new FocusSceneState();
        else if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_POINTER") == "1")
        {
            _pointer = new PointerScene();
            _pointerWriter = new DiscoveryObservationWriter(directory, "pointer.json");
        }
        if (!decoy && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_OBSERVE_THEME") == "1")
            _theme = new ThemeScene();
        _writer = new DiscoveryObservationWriter(
            directory,
            decoy ? DiscoveryContract.DecoyObservationFileName : null);
        _timer = new DispatcherTimer { Interval = TimeSpan.FromMilliseconds(DiscoveryContract.PollIntervalMilliseconds) };
        _timer.Tick += OnTick;
    }

    public static void Run(string directory, bool decoy, bool focus = false)
        => new DiscoveryScene(directory, decoy, focus).Start(decoy);

    private void Start(bool decoy)
    {
        if (Application.Current is { } application)
            application.ShutdownMode = ShutdownMode.OnExplicitShutdown;

        if (decoy)
        {
            _main = CreateDecoyWindow();
            _main.StateChanged += (_, _) => _decoyStateChanges++;
            _main.Show();
            if (HostedForegroundGuard.Enabled("owner"))
                _foregroundGuard = new HostedForegroundGuard(_main, _directory);
        }
        else
        {
            _main = CreateWindow("main", DiscoveryContract.MainTitle, 520, _virtualGridEnabled ? 520 : 320);
            if (HostedForegroundGuard.Enabled("background-target")) _main.ShowActivated = false;
            if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PHYSICAL_CLICK_BACKGROUND") == "1") _main.ShowActivated = false;
            _main.Show();
            _main.UpdateLayout();
            _virtualGrid?.SeedGestureSelection();
            var scopeLoss = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SCOPED_KEYS_SCOPE_LOSS") == "1";
            if (scopeLoss || Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SCOPED_KEYS_BOUNDARY") == "1")
                _keyboard?.ShowOwnedSibling(_main, scopeLoss);
            _focus?.Start(_main);
            _theme?.Start(_main);
        }

        if (Environment.GetEnvironmentVariable(FileDialogContract.EnableVariable) == "1")
            _fileDialogs = new FileDialogScene(_main, _directory, decoy, OpenPopup, () => _popup);
        _timer.Start();
        Publish(force: true);
    }

    private Window CreateWindow(string role, string title, int width, int height)
    {
        var marker = new TextBlock
        {
            Text = DiscoveryContract.MarkerName(role),
            FontSize = 14,
        };
        AutomationProperties.SetAutomationId(marker, DiscoveryContract.MarkerAutomationId);
        AutomationProperties.SetName(marker, DiscoveryContract.MarkerName(role));

        var content = new StackPanel();
        content.Children.Add(marker);
        if (role == "main" && _focus is not null)
        {
            // NCD-029: two named controls inside one root, so a "focus is somewhere in
            // this window" answer is distinguishable from "focus is on this control".
            _focus.AddMainControls(content);
        }
        if (role == "main" && _heldSelection is not null) content.Children.Add(_heldSelection.List);
        else if (role == "main" && _pointer is not null)
        {
            if (_literalPromptGrid) _promptGrid = new PromptGridScene(content, _pointer);
            else if (_pointerWriter is not null) _pointer.AddControls(content);
        }
        if (role == "main" && _heldSelection is null) _keyboard?.AddControls(content);
        if (role == "main" && ComposedCapture.Enabled)
        {
            _capture = new ComposedCapture();
            _captureMarker = new Border
            {
                Width = 112, Height = 44, Margin = new Thickness(0, 16, 0, 0),
                Background = new System.Windows.Media.SolidColorBrush(System.Windows.Media.Color.FromRgb(
                    ComposedCapture.Red, ComposedCapture.Green, ComposedCapture.Blue)),
            };
            content.Children.Add(_captureMarker);
        }
        if (role == "main" && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERNS") == "1")
        {
            var heldInvoke = Guid.TryParseExact(Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_HELD_INVOKE"), "N", out var token)
                ? token : (Guid?)null;
            _patterns = new PatternScene(_directory, heldInvoke);
            if (Environment.GetEnvironmentVariable(DiscoveryContract.EmptyReadMarkerVariable) == "1")
            {
                _emptyReadMarker = new TextBlock { Text = string.Empty, MinWidth = 120, MinHeight = 18 };
                AutomationProperties.SetAutomationId(_emptyReadMarker, DiscoveryContract.EmptyReadMarkerAutomationId);
                AutomationProperties.SetName(_emptyReadMarker, string.Empty);
                content.Children.Add(_emptyReadMarker);
            }
            if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SELECTOR_FAULT") == "1")
            {
                _selectorFault = new SelectorFaultButton { Content = "Unreadable selector witness", Focusable = false, IsHitTestVisible = false };
                AutomationProperties.SetName(_selectorFault, "Unreadable selector witness");
                content.Children.Add(_selectorFault);
            }
            content.Children.Add(_patterns.Root);
            if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERN_DUPLICATES") == "1")
                AddDuplicatePatterns(content);
        }
        else if (role == "main" && _pointer is null)
        {
            // NCD-028: the released ui_query(fields=["selection"]) route reads a
            // DataGrid's own selected rows, so the opt-in main window owns one grid
            // whose row is selected when the scene is built and one that never is.
            _selectedGrid = CreateDiscoveryGrid(SelectedGridAutomationId, selectedIndex: 0);
            _originalSelectedGridRow = _selectedGrid.Items[0];
            content.Children.Add(_selectedGrid);
            content.Children.Add(CreateDiscoveryGrid(EmptyGridAutomationId, selectedIndex: -1));
            _theme?.Add(content);
        }
        if (role == "main" && _virtualGridEnabled)
            _virtualGrid = new VirtualGridScene(content);
        if (role == "main" && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SNAPSHOTS") == "1")
        {
            _snapshotScene = new SnapshotScene(
                Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SNAPSHOT_LARGE"));
            content.Children.Add(_snapshotScene.Root);
            // Keep the large field outside the monitor group so its default rows stay unchanged.
            if (_snapshotScene.Large is { } large)
                content.Children.Add(large);
        }

        if (role == "main" && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_IDLESS") == "1")
        {
            _namedButton = NamedButton("Named receiver without ID", () => ++_namedInvocations);
            content.Children.Add(_namedButton);
            var competingRoot = new GroupBox { Header = "Scoped without the receiver", Content = new TextBlock { Text = "Other subtree" } };
            AutomationProperties.SetAutomationId(competingRoot, DiscoveryContract.MainTitle);
            content.Children.Add(competingRoot);
            for (int n = 0; n < 2; n++) content.Children.Add(NamedButton("Ambiguous named receiver", () => ++_duplicateInvocations));
        }
        var root = new GroupBox
        {
            Header = role,
            Content = content,
            Padding = new Thickness(12),
            Margin = new Thickness(8),
        };
        AutomationProperties.SetAutomationId(root, DiscoveryContract.RootAutomationId);
        AutomationProperties.SetName(root, DiscoveryContract.RootAutomationId);

        var window = new Window
        {
            Title = title,
            Width = width,
            Height = height,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = 220,
            Top = 220,
            Content = root,
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.WindowAutomationId(role));
        AutomationProperties.SetName(window, title);
        if (role == "main" && _namedButton is not null)
        {
            window.AddHandler(UIElement.PreviewMouseDownEvent, new MouseButtonEventHandler((_, _) => ++_namedPointerDown), true);
            window.AddHandler(UIElement.PreviewKeyDownEvent, new KeyEventHandler((_, _) => ++_namedKeyDown), true);
        }
        if (role == "main" && _heldSelection is { } held)
            window.Loaded += (_, _) => held.List.Focus();
        window.SourceInitialized += (_, _) =>
        {
            CaptureHandle(role, window);
            if (role == "main") _keyboard?.Bind(window);
        };
        return window;
    }

    private static Button NamedButton(string name, Action onInvoke)
    {
        var button = new Button { Content = "Activate named receiver", IsHitTestVisible = false, Focusable = false };
        AutomationProperties.SetName(button, name);
        button.Click += (_, _) => onInvoke();
        return button;
    }

    private void CaptureHandle(string role, Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        if (handle == IntPtr.Zero)
            return;
        var text = handle.ToInt64().ToString(CultureInfo.InvariantCulture);
        switch (role)
        {
            case "main": _mainHandle = text; _pointer?.Bind(window); break;
            case "modal": _modalHandle = text; break;
            case "popup": _popupHandle = text; break;
        }
    }

    /// <summary>
    /// One ordinary WPF DataGrid for the NCD-028 grid-selection route: real rows of a
    /// real item source, and a selection fixed when the scene is built. <paramref
    /// name="selectedIndex"/> -1 leaves the grid with no selection at all, so the two
    /// grids stay distinguishable without any input the fixture would have to send.
    /// </summary>
    private void AddDuplicatePatterns(Panel panel)
    {
        _otherPatterns = new PatternScene();
        AutomationProperties.SetAutomationId(_otherPatterns.Root, "SecondPatternGroup");
        panel.Children.Add(_otherPatterns.Root);
    }

    private static DataGrid CreateDiscoveryGrid(string automationId, int selectedIndex)
    {
        var grid = new DataGrid
        {
            AutoGenerateColumns = false,
            IsReadOnly = true,
            EnableRowVirtualization = false,
            SelectionMode = DataGridSelectionMode.Single,
            SelectionUnit = DataGridSelectionUnit.FullRow,
            Height = 88,
            Margin = new Thickness(0, 8, 0, 0),
            ItemsSource = new[]
            {
                new DiscoveryGridRow($"{automationId} Alpha", "alpha"),
                new DiscoveryGridRow($"{automationId} Beta", "beta"),
                new DiscoveryGridRow($"{automationId} Gamma", "gamma"),
            },
            Columns =
            {
                new DataGridTextColumn
                {
                    Header = "Label",
                    Binding = new System.Windows.Data.Binding(nameof(DiscoveryGridRow.Label)),
                },
                new DataGridTextColumn
                {
                    Header = "Note",
                    Binding = new System.Windows.Data.Binding(nameof(DiscoveryGridRow.Note)),
                },
            },
        };
        AutomationProperties.SetAutomationId(grid, automationId);
        AutomationProperties.SetName(grid, automationId);
        // No click and no key press ever reaches these grids: the one selection that
        // exists is the one written here.
        grid.SelectedIndex = selectedIndex;
        return grid;
    }

    private sealed record DiscoveryGridRow(string Label, string Note);

    private Window CreateDecoyWindow()
    {
        var state = _decoy!;
        var marker = new TextBlock
        {
            Text = state.MarkerText,
            FontSize = 14,
        };
        AutomationProperties.SetAutomationId(marker, DiscoveryContract.MarkerAutomationId);
        AutomationProperties.SetName(marker, DiscoveryContract.DecoyMarkerName);

        var action = new Button
        {
            Content = "Decoy action",
            Width = 120,
            Height = 28,
            Margin = new Thickness(0, 12, 0, 0),
        };
        AutomationProperties.SetAutomationId(action, DiscoveryContract.DecoyActionAutomationId);
        action.Click += (_, _) => Interlocked.Increment(ref state.InvokeCount);

        var stack = new StackPanel();
        stack.Children.Add(marker);
        stack.Children.Add(action);
        if (_literalPromptGrid && _pointer is not null) _promptGrid = new PromptGridScene(stack, _pointer);
        if (_virtualGridEnabled)
            _virtualGrid = new VirtualGridScene(stack);
        if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_ELEMENT_GESTURES") == "1" ||
            Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_OWNED_DRAG") == "1")
            _pointer?.AddControls(stack);

        var root = new GroupBox
        {
            Header = "decoy",
            Content = stack,
            Padding = new Thickness(12),
            Margin = new Thickness(8),
        };
        AutomationProperties.SetAutomationId(root, DiscoveryContract.RootAutomationId);
        AutomationProperties.SetName(root, DiscoveryContract.RootAutomationId);

        var window = new Window
        {
            Title = DiscoveryContract.DecoyTitle,
            Width = 320,
            Height = _virtualGridEnabled ? 320 : 200,
            WindowStartupLocation = WindowStartupLocation.Manual,
            Left = 700,
            Top = 220,
            Content = root,
        };
        AutomationProperties.SetAutomationId(window, DiscoveryContract.DecoyWindowAutomationId);
        AutomationProperties.SetName(window, DiscoveryContract.DecoyTitle);
        window.SourceInitialized += (_, _) =>
        {
            CaptureHandle("main", window);
            _keyboard?.Bind(window);
        };
        window.Activated += (_, _) => Interlocked.Increment(ref state.ActivatedCount);
        window.PreviewKeyDown += (_, _) => Interlocked.Increment(ref state.KeyCount);
        window.AddHandler(Mouse.PreviewMouseDownEvent, new MouseButtonEventHandler((_, e) =>
        {
            Interlocked.Increment(ref state.MouseCount);
            if (!ReferenceEquals(e.OriginalSource, window)) Interlocked.Increment(ref state.ChildMouseCount);
        }), handledEventsToo: true);
        window.AddHandler(Keyboard.GotKeyboardFocusEvent, new KeyboardFocusChangedEventHandler((_, e) =>
        {
            if (!ReferenceEquals(e.NewFocus, window)) Interlocked.Increment(ref state.ChildFocusCount);
        }), handledEventsToo: true);
        window.IsKeyboardFocusWithinChanged += (_, e) =>
        {
            if (e.NewValue is true)
                Interlocked.Increment(ref state.FocusCount);
        };
        return window;
    }

    private bool _samplingPromptGrid;
    private System.Text.Json.Nodes.JsonObject? _promptGridPoint;

    private async void OnTick(object? sender, EventArgs e)
    {
        if (_exitRequested || _samplingPromptGrid)
            return;

        var decoy = _decoy is not null;
        var command = DiscoveryCommands.TryRead(_directory, _sequence, decoy);
        if (command is null)
        {
            Publish();
            return;
        }

        if (!decoy && _promptGrid is not null && command.Action == DiscoveryContract.PromptGridSample &&
            _mainHandle is { } handle && long.TryParse(handle, out long hwnd))
        {
            _samplingPromptGrid = true;
            try
            {
                _promptGridPoint = await _promptGrid.SamplePointAsync((nint)hwnd);
            }
            finally { _samplingPromptGrid = false; }
        }

        _sequence = command.Sequence;
        if (!Apply(command))
        {
            _rejections.Add(new DiscoveryRejection(command.Sequence, command.Action, _rejectionReason));
            Publish(force: true);
            return;
        }
        _appliedActions.Add(command.Action);
        Publish(force: true);
    }

    /// <summary>
    /// Applies one command. Returns false when the fixture refuses it, leaving the
    /// windows exactly as they were; the reason is in <see cref="_rejectionReason"/>.
    /// </summary>
    private bool Apply(DiscoveryCommand command)
    {
        _rejectionReason = string.Empty;
        if (_decoy is not null)
        {
            // The decoy answers the private freshness probe and exit, and refuses every UI
            // action: a sample republishes its own state at the asked sequence without
            // touching a window, a marker or a counter.
            if (command.Action == DiscoveryContract.Sample)
            {
                _decoy.AcknowledgeSample(command.Sequence);
                if (_promptGrid is null && _pointer is not null)
                    _physicalActivationAllowed = _physicalClickWitness && _pointer.AllowFlashActivation();
                Publish(force: true);
                return true;
            }

            Interlocked.Exchange(ref _decoy.Sequence, command.Sequence);
            if (command.Action != DiscoveryContract.Exit)
                return Refuse("the decoy host only honours exit");
            Exit();
            return true;
        }

        if (_heldSelection is not null && command.Action != DiscoveryContract.Exit)
            return command.Action == DiscoveryContract.SnapshotSample || Refuse("the held modifier receiver only honours sampling and exit");

        if (_promptGrid is not null && command.Action != DiscoveryContract.Exit)
            return command.Action == DiscoveryContract.PromptGridSample || Refuse("the prompt grid only honours sampling and exit");

        switch (command.Action)
        {
            case DiscoveryContract.RenamePointerReceiver or DiscoveryContract.PointerSample or DiscoveryContract.PointerMinimize or DiscoveryContract.ClosePointerMenu
                when _pointer is not null && _pointerWriter is not null && _main is { IsVisible: true }:
                bool minimizedClick = Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_MINIMIZED_CLICK") == "1";
                if (command.Action == DiscoveryContract.PointerMinimize)
                {
                    if (!minimizedClick || _main.WindowState != WindowState.Normal)
                        return Refuse("no normal minimized-click receiver");
                    _main.WindowState = WindowState.Minimized;
                }
                if (command.Action == DiscoveryContract.RenamePointerReceiver && !_pointer.RenameReceiver())
                    return Refuse("no selector click receiver to rename");
                if (command.Action == DiscoveryContract.ClosePointerMenu && !_pointer.CloseMenu())
                    return Refuse("no open pointer menu");
                var observation = _pointer.Snapshot(includeOrigin: true);
                if (minimizedClick)
                {
                    observation["iconic"] = _pointer.IsMinimized();
                    observation["windowState"] = _main.WindowState.ToString();
                }
                observation["seq"] = command.Sequence;
                return _pointerWriter!.Write(observation, force: true) || Refuse("could not save the pointer sample");
            case DiscoveryContract.OpenModal:
                if (_modal is not null)
                    return Refuse("a modal dialog is already open");
                _main!.Dispatcher.BeginInvoke(new Action(OpenModal));
                return true;
            case DiscoveryContract.OpenPopup:
                if (_popup is not null)
                    return Refuse("an owned popup is already open");
                if (!_input.EverOpenedPopup)
                    return Refuse("open-popup only reopens: a scoped Enter must open the popup first");
                OpenPopup();
                return true;
            case DiscoveryContract.PostEnter:
                // A refusal never republishes an earlier post's evidence: the answer to
                // this sequence is a fresh refusal naming why no Enter was posted.
                _post = null;
                if (_popup is not null) return Refuse("an owned popup is already open");
                if (_modal is null)
                    return Refuse("no live modal to receive the scoped Enter");
                var posted = DiscoveryScopedInput.PostEnter(_input, _modalHandle, command.Sequence);
                _post = posted;
                if (!posted.Dispatched)
                    return Refuse(posted.Reason ?? "the scoped Enter was not posted");
                return true;
            case DiscoveryContract.ReplacePatternButton:
                if (_replacedNamedButton || _namedButton?.Parent is not Panel panel) return Refuse("no original named receiver");
                panel.Children.Remove(_namedButton);
                _namedButton = NamedButton("Named receiver without ID", () => ++_replacementInvocations);
                panel.Children.Add(_namedButton);
                _replacedNamedButton = true;
                panel.UpdateLayout();
                return true;
            case DiscoveryContract.PatternSample:
                return _patterns is not null || Refuse("pattern controls are not enabled");
            case DiscoveryContract.AddPatternDuplicate:
                if (_otherPatterns is not null || _patterns?.Root.Parent is not Panel patternPanel)
                    return Refuse("no original single pattern group");
                AddDuplicatePatterns(patternPanel);
                patternPanel.UpdateLayout();
                return true;
            case DiscoveryContract.AddAmbiguousRead:
                if (_ambiguousReadGroup is not null || _main?.Content is not GroupBox { Content: Panel readRoot })
                    return Refuse("no empty scoped read fixture");
                var matches = new StackPanel();
                matches.Children.Add(AmbiguousReadMarker("First scoped match"));
                matches.Children.Add(AmbiguousReadMarker("Second scoped match"));
                _ambiguousReadGroup = new GroupBox { Header = "Owned matching children", Content = matches };
                AutomationProperties.SetAutomationId(_ambiguousReadGroup, "AmbiguousReadScope");
                readRoot.Children.Add(AmbiguousReadMarker("Outside requested scope"));
                readRoot.Children.Add(_ambiguousReadGroup);
                readRoot.UpdateLayout();
                return true;
            case DiscoveryContract.ShareToggleName:
            case DiscoveryContract.RestoreToggleName:
                return _patterns?.SetSharedToggleName(command.Action == DiscoveryContract.ShareToggleName) == true
                    || Refuse("no three-state toggle for the name witness");
            case DiscoveryContract.ArmSelectorFault:
                if (_selectorFault is not { Armed: false }) return Refuse("no unarmed selector witness");
                _selectorFault.Armed = true;
                return true;
            case DiscoveryContract.DisarmSelectorFault:
                if (_selectorFault is not { Armed: true }) return Refuse("no armed selector witness");
                _selectorFault.Armed = false;
                return true;
            case DiscoveryContract.ExpandDuplicateBranches:
                if (_patterns is null || _otherPatterns is null)
                    return Refuse("two pattern groups are required");
                _patterns.ExpandBranch();
                _otherPatterns.ExpandBranch();
                return true;
            case DiscoveryContract.CloseVirtualGridMenu:
                return _virtualGrid?.CloseGestureMenu() == true || Refuse("no open grid menu");
            case DiscoveryContract.ReplaceVirtualGridCell:
                return _virtualGrid?.ReplaceGestureColumn() == true || Refuse("no original gesture column");
            case DiscoveryContract.ResetVirtualGridGestureViewport:
                return _virtualGrid?.ResetGestureViewport() == true || Refuse("no gesture viewport");
            case DiscoveryContract.ClipVirtualGridGestureViewport:
                return _virtualGrid?.ClipGestureViewport() == true || Refuse("no realized Grid row to clip");
            case DiscoveryContract.VirtualGridSample:
                return _virtualGrid is not null || Refuse("virtual grid scene not enabled");
            case DiscoveryContract.SelectVirtualGridViewportRow:
                return _virtualGrid?.SelectViewportRow() == true || Refuse("no unselected viewport diagnostic grid");
            case DiscoveryContract.ScrollVirtualGridViewport:
                return _virtualGrid?.ScrollViewport() == true || Refuse("no selected viewport diagnostic row");
            case DiscoveryContract.SelectVirtualGridViewportTarget:
                return _virtualGrid?.AddViewportSelection() == true || Refuse("no visible target beside the selected offscreen row");
            case DiscoveryContract.ReplaceVirtualGrid:
                if (_virtualGrid is null) return Refuse("virtual grid scene not enabled");
                _virtualGrid.Replace(command.Sequence);
                return true;
            case DiscoveryContract.ReplaceVirtualGridLaterRow:
                return _virtualGrid?.ReplaceLaterRow(command.Sequence) == true
                    || Refuse("no original later virtual grid row");
            case DiscoveryContract.RestoreVirtualGridLaterRow:
                return _virtualGrid?.RestoreLaterRow() == true || Refuse("no replaced later virtual grid row");
            case DiscoveryContract.WrapVirtualGrid:
                return _virtualGrid?.Wrap() == true || Refuse("no unwrapped virtual grid");
            case DiscoveryContract.ReplaceVirtualGridScope:
                return _virtualGrid?.ReplaceScope(command.Sequence) == true
                    || Refuse("no original virtual grid scope");
            case DiscoveryContract.KeyboardSiblingForeground:
                return _keyboard?.FocusSibling() == true || Refuse("the keyboard qualification sibling could not take foreground");
            case ComposedCapture.Protect:
                return _captureMarker is not null && _main is { IsVisible: true } captureWindow &&
                    ComposedCapture.ProtectWindow(new WindowInteropHelper(captureWindow).Handle) || Refuse("capture protection failed");
            case DiscoveryContract.SnapshotSample:
                return _snapshotScene is not null || _keyboard is not null || _theme is not null || Refuse("snapshot scene not enabled");
            case DiscoveryContract.SnapshotFocusChanged:
            case DiscoveryContract.SnapshotFocusKept:
                return _snapshotScene is not null && _main?.Activate() == true &&
                    _snapshotScene.FocusButton(command.Action == DiscoveryContract.SnapshotFocusKept)
                    || Refuse("snapshot control could not receive keyboard focus");
            case DiscoveryContract.SnapshotChange:
                return _snapshotScene?.Change() == true || Refuse("no unchanged snapshot scene");
            case DiscoveryContract.SnapshotRestore:
                return _snapshotScene?.Restore() == true || Refuse("the snapshot scene is already at its start");
            case DiscoveryContract.CloseChild:
                return CloseChild();
            case DiscoveryContract.FocusControlA:
            case DiscoveryContract.FocusControlA2:
            case DiscoveryContract.FocusControlB:
                return ApplyFocus(command.Action);

            case DiscoveryContract.ClipFocusField:
                return _focus?.ClipRealizedControl() == true || Refuse("the original field was not clipped");
            case DiscoveryContract.DeferFocusField:
                return _focus?.DeferControlUntilActivated() == true || Refuse("the original field was not deferred in its background window");
            case DiscoveryContract.FocusSample:
                return _focus is not null || Refuse("the focus scene is not enabled");
            case DiscoveryContract.Exit:
                Exit();
                return true;
            default:
                return Refuse("unknown action");
        }
    }

    private bool Refuse(string reason)
    {
        _rejectionReason = reason;
        return false;
    }

    private void AttachInputHook(string role, Window window)
    {
        var handle = new WindowInteropHelper(window).Handle;
        if (handle == IntPtr.Zero)
            return;
        var source = HwndSource.FromHwnd(handle);
        if (source is null)
            return;

        // The scoped expectation is the modal's own HWND: only a message that really
        // arrives at this window proc can satisfy AC-028-2.
        if (role == "modal")
            _input.Arm(DiscoveryContract.HandleText(handle), Environment.ProcessId);

        source.AddHook((IntPtr hwnd, int message, IntPtr wParam, IntPtr lParam, ref bool handled)
            => OnWindowMessage(hwnd, message, wParam));
    }

    /// <summary>
    /// The modal's own window procedure observes the synchronous fixture message without
    /// requiring keyboard focus. Opening the popup here records the actual recipient rather
    /// than assuming WPF will also raise a routed KeyDown.
    /// </summary>
    private IntPtr OnWindowMessage(IntPtr hwnd, int message, IntPtr wParam)
    {
        if (message is not (DiscoveryInputFact.MessageKeyDownId
            or DiscoveryInputFact.MessageKeyUpId or DiscoveryInputFact.MessageCharId))
            return IntPtr.Zero;

        var recipient = DiscoveryContract.HandleText(hwnd);
        if (!_input.ReportKey(DiscoveryInputFact.CaptureWpfHook, message, wParam.ToInt32(),
                recipient, _sequence, out _))
            return IntPtr.Zero;

        _main?.Dispatcher.InvokeAsync(() =>
        {
            OpenPopup();
            Publish(force: true);
        }, DispatcherPriority.Input);
        return IntPtr.Zero;
    }

    private void OpenModal()
    {
        if (_modal is not null || _main is null)
            return;

        var modal = CreateWindow("modal", DiscoveryContract.ModalTitle, 380, 220);
        modal.Owner = _main;
        modal.WindowStartupLocation = WindowStartupLocation.CenterOwner;
        modal.SourceInitialized += (_, _) => AttachInputHook("modal", modal);
        modal.ContentRendered += (_, _) => Publish(force: true);
        _modal = modal;
        try
        {
            // Same-process modal: ShowDialog blocks this dispatcher frame until the
            // dialog closes, which keeps the command loop honest about phase.
            modal.ShowDialog();
        }
        finally
        {
            _input.Disarm();
            if (ReferenceEquals(_modal, modal))
            {
                _closedWindows.Add(Fact("modal", DiscoveryContract.ModalTitle, _modalHandle));
                _modal = null;
            }
        }
    }

    private void OpenPopup()
    {
        if (_popup is not null || _main is null)
            return;

        var popup = CreateWindow("popup", DiscoveryContract.PopupTitle, 320, 200);
        popup.Owner = _main;
        popup.Left += 40;
        popup.Top += 40;
        popup.ContentRendered += (_, _) => Publish(force: true);
        popup.Closed += (_, _) =>
        {
            if (ReferenceEquals(_popup, popup))
            {
                _closedWindows.Add(Fact("popup", DiscoveryContract.PopupTitle, _popupHandle));
                _popup = null;
                _input.Rearm();
                Publish(force: true);
            }
        };
        _input.PopupShown();
        _popup = popup;
        popup.Show();
    }

    /// <summary>
    /// Moves keyboard focus between the fixture's own controls. A refused move is a
    /// published rejection, so no window is reported focused that the desktop did not
    /// actually focus.
    /// </summary>
    private bool ApplyFocus(string action)
    {
        if (_focus is null)
            return Refuse("the focus scene is not enabled for this fixture");
        var key = action switch
        {
            DiscoveryContract.FocusControlA => "A",
            DiscoveryContract.FocusControlA2 => "A2",
            DiscoveryContract.FocusControlB => "B",
            _ => string.Empty,
        };
        if (!_focus.TryFocus(key, out var reason))
            return Refuse(reason);
        Publish(force: true);
        return true;
    }

    /// <summary>
    /// Closes one owned child window. With no popup and no modal there is nothing this
    /// command owns to close, so it refuses: the main window is never a child, and a
    /// command that names a child must not close the window that owns the scene.
    /// </summary>
    private bool CloseChild()
    {
        if (_popup is not null)
        {
            _popup.Close();
            return true;
        }
        if (_modal is not null)
        {
            _modal.Close();
            return true;
        }
        return Refuse("no owned child window to close");
    }

    private void Exit()
    {
        _exitRequested = true;
        _foregroundGuard?.End("exit");
        _timer.Stop();
        if (_fileDialogs is not null)
            _fileDialogs.StopThen(FinishExit);
        else
            FinishExit();
    }

    private void FinishExit()
    {
        _popup?.Close();
        _modal?.Close();
        _focus?.CloseRemainingWindow();
        _main?.Close();
        _popup = null;
        _modal = null;
        _main = null;
        Publish(force: true);

        if (Application.Current is { } application)
            application.Shutdown();
    }

    private static TextBlock AmbiguousReadMarker(string text)
    {
        var marker = new TextBlock { Text = text };
        AutomationProperties.SetAutomationId(marker, "AmbiguousReadMarker");
        AutomationProperties.SetName(marker, text);
        return marker;
    }

    private sealed class SelectorFaultButton : Button
    {
        internal bool Armed { get; set; }
        internal int FaultReads { get; private set; }

        protected override System.Windows.Automation.Peers.AutomationPeer OnCreateAutomationPeer() => new SelectorFaultPeer(this);

        private sealed class SelectorFaultPeer(SelectorFaultButton owner) : System.Windows.Automation.Peers.ButtonAutomationPeer(owner)
        {
            protected override string GetAutomationIdCore()
            {
                if (!owner.Armed) return "ArmableSelectorWitness";
                ++owner.FaultReads;
                throw new ElementNotAvailableException();
            }
        }
    }

    private static DiscoveryWindowFact Fact(string role, string title, string? handle)
        => new(role, title, handle, Visible: false, OwnerHandle: null,
            PlatformHandleDescriptor: null, DiscoveryContract.MarkerName(role));

    private void Publish(bool force = false)
    {
        if (_decoy is not null)
        {
            var snapshot = _decoy.Snapshot(_mainHandle, _main?.IsVisible ?? false, _exitRequested);
            snapshot["visualState"] = _main?.WindowState.ToString();
            snapshot["stateChanges"] = _decoyStateChanges;
            if (_main is { IsVisible: true } window)
            {
                snapshot["rect"] = FocusSceneState.WindowRectOf(window);
                snapshot["dpi"] = FocusSceneState.DpiOf(window);
            }
            if (_foregroundGuard is not null) snapshot["foregroundGuard"] = _foregroundGuard.Observation();
            if (_main is null)
            {
                _writer.Write(snapshot, force);
                return;
            }
            if (_virtualGrid is not null) snapshot["virtualGrid"] = _virtualGrid.Observe();
            if (_pointer is not null)
            {
                var witness = _pointer.Snapshot(includeOrigin: _virtualGrid?.ObservesGestures == true);
                witness["seq"] = snapshot["seq"]!.DeepClone();
                snapshot["pointer"] = witness;
                snapshot["activationAllowed"] = _physicalActivationAllowed;
            }
            if (_keyboard is not null) snapshot["keyboard"] = _keyboard.Snapshot();
            if (_promptGrid is not null) snapshot["virtualGrid"] = _promptGrid.Observe();
            _writer.Write(snapshot, force);
            return;
        }

        var live = new List<DiscoveryWindowFact>();
        if (_main is not null)
            live.Add(new DiscoveryWindowFact("main", _main.Title, _mainHandle, _main.IsVisible, null,
                null, DiscoveryContract.MarkerName("main")));
        if (_modal is not null)
            live.Add(new DiscoveryWindowFact("modal", _modal.Title, _modalHandle, _modal.IsVisible,
                _mainHandle, null, DiscoveryContract.MarkerName("modal")));
        if (_popup is not null)
            live.Add(new DiscoveryWindowFact("popup", _popup.Title, _popupHandle, _popup.IsVisible,
                _mainHandle, null, DiscoveryContract.MarkerName("popup")));

        var observation = DiscoveryObservation.Create(
            _sequence, live, _closedWindows, _appliedActions, _exitRequested, _rejections, _input.Snapshot(), _post,
            _focus?.Snapshot());
        if (_main is null && _exitRequested)
        {
            _writer.Write(observation, force);
            return;
        }
        if (_patterns is not null) observation["patternControls"] = _patterns.Observe();
        if (_main is not null && _emptyReadMarker is not null)
            observation["emptyReadMarker"] = new System.Text.Json.Nodes.JsonObject
            {
                ["automationId"] = AutomationProperties.GetAutomationId(_emptyReadMarker),
                ["text"] = _emptyReadMarker.Text,
            };
        if (_main is not null && _ambiguousReadGroup is { Content: Panel readRoot } readContainer)
        {
            var markers = new System.Text.Json.Nodes.JsonArray();
            foreach (var child in readRoot.Children)
                if (child is TextBlock marker)
                    markers.Add(new System.Text.Json.Nodes.JsonObject
                    {
                        ["automationId"] = AutomationProperties.GetAutomationId(marker),
                        ["name"] = AutomationProperties.GetName(marker),
                        ["text"] = marker.Text,
                    });
            observation["ambiguousRead"] = new System.Text.Json.Nodes.JsonObject
            {
                ["rootId"] = AutomationProperties.GetAutomationId(readContainer),
                ["markers"] = markers,
            };
        }
        if (_selectorFault is not null)
        {
            observation["selectorFaultArmed"] = _selectorFault.Armed;
            observation["selectorFaultReads"] = _selectorFault.FaultReads;
        }
        if (_otherPatterns is not null && !_exitRequested)
        {
            if (!_otherPatterns.Root.IsLoaded) return;
            observation["otherPatternControls"] = _otherPatterns.Observe();
        }
        if (_virtualGrid is not null)
        {
            observation["virtualGrid"] = _virtualGrid.Observe();
            if (_selectedGrid is { } selectedGrid)
            {
                var row = selectedGrid.SelectedItem as DiscoveryGridRow;
                observation["selectedGrid"] = new System.Text.Json.Nodes.JsonObject
                {
                    ["automationId"] = AutomationProperties.GetAutomationId(selectedGrid),
                    ["rowCount"] = selectedGrid.Items.Count,
                    ["selectedIndex"] = selectedGrid.SelectedIndex,
                    ["selectedCount"] = selectedGrid.SelectedItems.Count,
                    ["selectedLabel"] = row?.Label,
                    ["selectedOriginalItem"] = row is not null && ReferenceEquals(row, _originalSelectedGridRow),
                };
            }
            if (_virtualGrid.Replacement is { } replacement)
                observation["virtualGridReplacement"] = replacement.DeepClone();
            if (_virtualGrid.LaterRowReplacement is { } laterRow)
                observation["virtualGridLaterRowReplacement"] = laterRow.DeepClone();
            if (_virtualGrid.ScopeReplacement is { } scope)
                observation["virtualGridScopeReplacement"] = scope.DeepClone();
        }
        if (_snapshotScene is not null)
        {
            observation["snapshotControls"] = _snapshotScene.Observe();
            observation["snapshotFocusedId"] = _snapshotScene.FocusedId;
        }
        if (_snapshotScene?.ObserveLarge() is { } large) observation["snapshotLargeText"] = large;
        if (_namedButton is { IsLoaded: true } button && System.Windows.Automation.Peers.UIElementAutomationPeer.CreatePeerForElement(button) is { } peer)
            observation["namedButton"] = new System.Text.Json.Nodes.JsonObject
            {
                ["name"] = peer.GetName(),
                ["automationId"] = peer.GetAutomationId(),
                ["supportsInvoke"] = peer.GetPattern(System.Windows.Automation.Peers.PatternInterface.Invoke) is System.Windows.Automation.Provider.IInvokeProvider,
                ["hitTestVisible"] = button.IsHitTestVisible,
                ["focusable"] = button.Focusable,
                ["activations"] = _namedInvocations,
                ["replacementActivations"] = _replacementInvocations,
                ["duplicateActivations"] = _duplicateInvocations,
                ["replaced"] = _replacedNamedButton,
                ["pointerDown"] = _namedPointerDown,
                ["keyDown"] = _namedKeyDown,
            };
        else if (_namedButton is not null && !_exitRequested)
        {
            // Acknowledge the fixture command only after WPF exposes the current receiver's peer.
            return;
        }
        if (_promptGrid is not null && _pointer is not null && !_exitRequested)
        {
            observation["virtualGrid"] = _promptGrid.Observe();
            observation["promptGridPoint"] = _promptGridPoint?.DeepClone();
            var pointer = _pointer.Snapshot();
            pointer["seq"] = _sequence;
            observation["pointer"] = pointer;
        }
        else if (_virtualGrid?.ObservesGestures == true && _pointer is not null)
        {
            var witness = _pointer.Snapshot(includeOrigin: true);
            witness["seq"] = _sequence;
            observation["pointer"] = witness;
        }
        if (_heldSelection is not null && _pointer is not null && !_exitRequested)
        {
            observation["heldSelection"] = _heldSelection.Snapshot();
            var pointer = _pointer.Snapshot();
            pointer["seq"] = _sequence;
            observation["pointer"] = pointer;
        }
        if (_capture is not null && _captureMarker is { IsLoaded: true } raster && _main is { IsVisible: true } captureWindow)
        {
            var center = raster.PointToScreen(new Point(raster.ActualWidth / 2, raster.ActualHeight / 2));
            observation["composedCapture"] = _capture.Snapshot(new WindowInteropHelper(captureWindow).Handle,
                (int)center.X, (int)center.Y, focused: false, text: string.Empty);
        }
        if (_theme is not null) observation["theme"] = _theme.Observation();
        if (_keyboard is not null) observation["keyboard"] = _keyboard.Snapshot();
        _writer.Write(observation, force);
    }
}
