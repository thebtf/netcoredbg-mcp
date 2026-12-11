using System.Globalization;
using System.Windows.Forms;
using NativeDiscoveryFixture;

namespace SmokeTestApp;

/// <summary>
/// Opt-in self-driving discovery scene for NCD-028. Active only when
/// <c>NATIVE_DISCOVERY_ORACLE_DIR</c> is set; every other scenario is unchanged.
/// With <c>NATIVE_DISCOVERY_ROLE=decoy</c> the same binary hosts a foreign decoy window.
///
/// WinForms derives a control's UI Automation id from <see cref="Control.Name"/> and its
/// accessible name from <see cref="Control.AccessibleName"/>, so the marker keeps the shared
/// <c>ScopedMarker</c> id while each window carries a distinct name.
/// </summary>
internal sealed class DiscoveryScene
{
    private readonly string _directory;
    private readonly DiscoveryObservationWriter _writer;
    private readonly System.Windows.Forms.Timer _timer;
    private readonly List<string> _appliedActions = new();
    private readonly List<DiscoveryWindowFact> _closedWindows = new();
    private readonly List<DiscoveryRejection> _rejections = new();
    private readonly DiscoveryInputTracker _input = new();
    private readonly DecoySceneState? _decoy;
    private ComposedCapture? _capture;
    private Label? _captureMarker;
    private TextBox? _captureEditor;
    private PatternScene? _patterns;
    private Form? _patternSibling;
    private PatternScene? _siblingControls;

    private string _rejectionReason = string.Empty;

    private DiscoveryPostResult? _post;

    private long _sequence;
    private bool _exitRequested;
    private Form? _main;
    private Label? _emptyReadMarker;
    private Form? _modal;
    private Form? _popup;
    private string? _mainHandle;
    private string? _modalHandle;
    private string? _popupHandle;

    private DiscoveryScene(string directory, bool decoy)
    {
        _directory = directory;
        if (decoy)
            _decoy = new DecoySceneState();
        _writer = new DiscoveryObservationWriter(
            directory,
            decoy ? DiscoveryContract.DecoyObservationFileName : null);
        _timer = new System.Windows.Forms.Timer
        {
            Interval = DiscoveryContract.PollIntervalMilliseconds,
        };
        _timer.Tick += OnTick;
    }

    public static void Run(string directory, bool decoy)
    {
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        var scene = new DiscoveryScene(directory, decoy);
        scene.Start();
        Application.Run();
    }

    private void Start()
    {
        _main = _decoy is null
            ? CreateWindow("main", DiscoveryContract.MainTitle, 520, 320)
            : CreateDecoyWindow(_decoy);
        _main.Show();
        _timer.Start();
        Publish(force: true);
    }

    private Form CreateWindow(string role, string title, int width, int height)
        => Populate(new Form(), role, title, width, height);

    /// <summary>
    /// The modal window is a form that overrides <see cref="Control.WndProc(ref Message)"/>, so
    /// the scoped Enter is observed during dispatch to this form's own HWND without requiring
    /// keyboard focus.
    /// </summary>
    private Form CreateModalForm()
        => Populate(new ScopedModalForm(this), "modal", DiscoveryContract.ModalTitle, 380, 220);

    private Form Populate(Form window, string role, string title, int width, int height)
    {
        var marker = CreateMarker(DiscoveryContract.MarkerName(role));
        var root = CreateRoot(role, marker);
        if (role == "main" && Environment.GetEnvironmentVariable(DiscoveryContract.EmptyReadMarkerVariable) == "1")
        {
            _emptyReadMarker = new Label
            {
                Name = DiscoveryContract.EmptyReadMarkerAutomationId,
                Text = "",
                AccessibleName = "",
                Location = new System.Drawing.Point(290, 30),
                Size = new System.Drawing.Size(120, 18),
            };
            root.Controls.Add(_emptyReadMarker);
        }
        if (role == "main" && Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERNS") == "1")
        {
            _patterns = new PatternScene();
            root.Controls.Add(_patterns.Root);
            height = 380;
        }

        if (role == "main" && ComposedCapture.Enabled)
        {
            _capture = new ComposedCapture();
            _captureEditor = new TextBox
            {
                Name = ComposedCapture.Editor, AccessibleName = ComposedCapture.EditorName,
                TabStop = false, Left = 20, Top = 60, Width = 180,
            };
            _captureMarker = new Label
            {
                Left = 204, Top = 132, Width = 112, Height = 44,
                BackColor = System.Drawing.Color.FromArgb(ComposedCapture.Red, ComposedCapture.Green, ComposedCapture.Blue),
            };
            root.Controls.Add(_captureEditor);
            root.Controls.Add(_captureMarker);
            var keys = new ComposedKeyFilter(window, _captureEditor, _capture);
            Application.AddMessageFilter(keys);
            window.FormClosed += (_, _) => Application.RemoveMessageFilter(keys);
        }

        window.Text = title;
        window.Name = DiscoveryContract.WindowAutomationId(role);
        window.Width = width;
        window.Height = height;
        window.StartPosition = FormStartPosition.Manual;
        window.Location = new System.Drawing.Point(240, 240);
        window.Controls.Add(root);
        window.HandleCreated += (_, _) => CaptureHandle(role, window);
        return window;
    }

    private sealed class ComposedKeyFilter(Form window, TextBox editor, ComposedCapture capture) : IMessageFilter
    {
        public bool PreFilterMessage(ref Message message)
        {
            if (window.IsHandleCreated)
                capture.ObserveKey(window.Handle, message.HWnd, (uint)message.Msg, message.WParam, message.LParam,
                    editor.IsHandleCreated && message.HWnd == editor.Handle);
            return false;
        }
    }

    private sealed class ScopedModalForm : Form
    {
        private readonly DiscoveryScene _scene;

        public ScopedModalForm(DiscoveryScene scene) => _scene = scene;

        protected override void WndProc(ref Message message)
        {
            base.WndProc(ref message);
            _scene.ObserveKeyMessage(this, message.Msg, message.WParam);
        }
    }

    /// <summary>
    /// Records one key message that reached the modal form and, when it is the scoped Enter,
    /// opens the owned popup. <c>WM_KEYUP</c> and <c>WM_CHAR</c> are recorded without opening
    /// anything, so the observation distinguishes the trigger from the follow-up messages.
    /// </summary>
    private void ObserveKeyMessage(Form window, int messageId, nint parameter)
    {
        if (messageId is not (DiscoveryInputFact.MessageKeyDownId
            or DiscoveryInputFact.MessageKeyUpId or DiscoveryInputFact.MessageCharId))
            return;

        if (parameter < 0 || parameter > ushort.MaxValue) return;
        var virtualKey = (int)parameter;
        var recipient = DiscoveryContract.HandleText(window.Handle);
        if (!_input.ReportKey(DiscoveryInputFact.CaptureWinFormsWndProc, messageId, virtualKey,
                recipient, _sequence, out _))
            return;

        // Creating a window inside another window's WndProc re-enters the modal message loop,
        // so the popup is created on the next message instead.
        window.BeginInvoke((Action)(() =>
        {
            OpenPopup();
            Publish(force: true);
        }));
    }

    private Form CreateDecoyWindow(DecoySceneState state)
    {
        var marker = CreateMarker(state.MarkerText);
        marker.AccessibleName = DiscoveryContract.DecoyMarkerName;
        marker.Location = new System.Drawing.Point(20, 24);

        var action = new Button
        {
            Name = DiscoveryContract.DecoyActionAutomationId,
            Text = "Decoy action",
            AccessibleName = "Decoy action",
            Location = new System.Drawing.Point(20, 56),
            Width = 140,
            Height = 28,
        };
        action.Click += (_, _) => Interlocked.Increment(ref state.InvokeCount);

        var root = CreateRoot(DiscoveryContract.RoleDecoy, marker);
        root.Controls.Add(action);

        var window = new Form
        {
            Text = DiscoveryContract.DecoyTitle,
            Name = DiscoveryContract.DecoyWindowAutomationId,
            Width = 320,
            Height = 200,
            StartPosition = FormStartPosition.Manual,
            Location = new System.Drawing.Point(800, 240),
        };
        window.Controls.Add(root);
        window.HandleCreated += (_, _) => CaptureHandle("main", window);
        window.Activated += (_, _) => Interlocked.Increment(ref state.ActivatedCount);
        window.KeyPreview = true;
        window.KeyDown += (_, _) => Interlocked.Increment(ref state.KeyCount);
        window.MouseDown += (_, _) => Interlocked.Increment(ref state.MouseCount);
        window.GotFocus += (_, _) => Interlocked.Increment(ref state.FocusCount);

        // The window counters cannot answer for a control: a caller that focuses or
        // clicks the decoy's child must move a child counter, so it cannot hide behind
        // an activation the window reports for any reason.
        foreach (var child in new Control[] { root, marker, action })
        {
            child.GotFocus += (_, _) => Interlocked.Increment(ref state.ChildFocusCount);
            child.MouseDown += (_, _) => Interlocked.Increment(ref state.ChildMouseCount);
        }
        return window;
    }

    private static Label CreateMarker(string name)
    {
        var marker = new Label
        {
            Name = DiscoveryContract.MarkerAutomationId,
            Text = name,
            AccessibleName = name,
            AutoSize = true,
            Location = new System.Drawing.Point(20, 30),
        };
        return marker;
    }

    private static GroupBox CreateRoot(string role, Label marker)
    {
        var root = new GroupBox
        {
            Name = DiscoveryContract.RootAutomationId,
            Text = role,
            AccessibleName = DiscoveryContract.RootAutomationId,
            Dock = DockStyle.Fill,
        };
        root.Controls.Add(marker);
        return root;
    }

    private void CaptureHandle(string role, Form window)
    {
        var text = window.Handle.ToInt64().ToString(CultureInfo.InvariantCulture);
        switch (role)
        {
            case "main": _mainHandle = text; break;
            case "modal":
                _modalHandle = text;
                _input.Arm(text, Environment.ProcessId);
                break;
            case "popup": _popupHandle = text; break;
        }
    }

    private void OnTick(object? sender, EventArgs e)
    {
        if (_exitRequested)
            return;

        var decoy = _decoy is not null;
        var command = DiscoveryCommands.TryRead(_directory, _sequence, decoy);
        if (command is null)
        {
            Publish();
            return;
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
    /// Applies one command. Returns false when the fixture refuses it, leaving every
    /// window exactly as it was; the reason is in <see cref="_rejectionReason"/>.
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
                Publish(force: true);
                return true;
            }

            Interlocked.Exchange(ref _decoy.Sequence, command.Sequence);
            if (command.Action != DiscoveryContract.Exit)
                return Refuse("the decoy host only honours exit");
            Exit();
            return true;
        }

        switch (command.Action)
        {
            case DiscoveryContract.SnapshotSample when _capture is not null:
                return true;
            case ComposedCapture.Protect:
                return _capture is not null && _main is { Visible: true } captureWindow &&
                    ComposedCapture.ProtectWindow(captureWindow.Handle) || Refuse("capture protection failed");
            case DiscoveryContract.OpenModal:
                if (_modal is not null)
                    return Refuse("a modal dialog is already open");
                OpenModal();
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
            case DiscoveryContract.HidePatternRoot:
            case DiscoveryContract.ShowPatternSibling:
                if (_patterns is null || _main is null || _patternSibling is not null) return Refuse("no unique original pattern window");
                _siblingControls = new PatternScene();
                _patternSibling = new Form { Text = "Pattern sibling", Name = "PatternSibling", Width = 520, Height = 380 };
                _patternSibling.Controls.Add(_siblingControls.Root);
                _patternSibling.Show();
                if (command.Action == DiscoveryContract.HidePatternRoot) _main.Hide();
                return true;
            case DiscoveryContract.OpenPatternDropdown:
                return _patterns?.OpenDropdown() == true || Refuse("no closed pattern dropdown");
            case DiscoveryContract.ReplacePatternButton:
                return _patterns?.ReplaceButton() == true || Refuse("no original button to replace");
            case DiscoveryContract.PatternSample:
                return _patterns is not null || Refuse("pattern controls are not enabled");
            case DiscoveryContract.CloseChild:
                return CloseChild();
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

    private void OpenModal()
    {
        if (_modal is not null || _main is null)
            return;

        var modal = CreateModalForm();
        modal.StartPosition = FormStartPosition.CenterParent;
        _modal = modal;
        try
        {
            // Same-process modal: ShowDialog blocks this message loop until it closes.
            modal.ShowDialog(_main);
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
        popup.Location = new System.Drawing.Point(280, 280);
        popup.FormClosed += (_, _) =>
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
        popup.Show(_main);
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
        _timer.Stop();

        _patternSibling?.Close();
        _patternSibling = null;
        _popup?.Close();
        _modal?.Close();
        _main?.Close();
        _popup = null;
        _modal = null;
        _main = null;
        Publish(force: true);

        Application.ExitThread();
    }

    private static DiscoveryWindowFact Fact(string role, string title, string? handle)
        => new(role, title, handle, Visible: false, OwnerHandle: null,
            PlatformHandleDescriptor: null, DiscoveryContract.MarkerName(role));

    private void Publish(bool force = false)
    {
        if (_decoy is not null)
        {
            _writer.Write(_decoy.Snapshot(_mainHandle, _main?.Visible ?? false, _exitRequested), force);
            return;
        }

        var live = new List<DiscoveryWindowFact>();
        if (_main is not null)
            live.Add(new DiscoveryWindowFact("main", _main.Text, _mainHandle, _main.Visible, null,
                null, DiscoveryContract.MarkerName("main")));
        if (_modal is not null)
            live.Add(new DiscoveryWindowFact("modal", _modal.Text, _modalHandle, _modal.Visible,
                _mainHandle, null, DiscoveryContract.MarkerName("modal")));
        if (_popup is not null)
            live.Add(new DiscoveryWindowFact("popup", _popup.Text, _popupHandle, _popup.Visible,
                _mainHandle, null, DiscoveryContract.MarkerName("popup")));

        var observation = DiscoveryObservation.Create(
            _sequence, live, _closedWindows, _appliedActions, _exitRequested, _rejections, _input.Snapshot(), _post);
        if (_patterns is not null)
        {
            observation["patternControls"] = _patterns.Observe();
            if (Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_SELECTION_WITNESS") == "1" && _main?.Visible == true)
            {
                observation["nativeListSelection"] = _patterns.ReadNativeSelection();
                observation["winFormsAssemblyMajor"] = typeof(ListBox).Assembly.GetName().Version!.Major;
            }
        }
        if (_main is not null && _emptyReadMarker is not null)
            observation["emptyReadMarker"] = new System.Text.Json.Nodes.JsonObject
            {
                ["automationId"] = _emptyReadMarker.Name,
                ["text"] = _emptyReadMarker.Text,
            };
        if (_capture is not null && _captureMarker is not null && _main is { Visible: true } captureWindow)
        {
            var center = _captureMarker.PointToScreen(new System.Drawing.Point(_captureMarker.Width / 2, _captureMarker.Height / 2));
            observation["composedCapture"] = _capture.Snapshot(captureWindow.Handle, center.X, center.Y,
                _captureEditor!.Focused, _captureEditor.Text);
        }
        if (_patternSibling is not null && _siblingControls is not null)
            observation["patternSibling"] = new System.Text.Json.Nodes.JsonObject
            {
                ["handle"] = DiscoveryContract.HandleText(_patternSibling.Handle),
                ["visible"] = _patternSibling.Visible,
                ["controls"] = _siblingControls.Observe()
            };
        _writer.Write(observation, force);
    }
}
