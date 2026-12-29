using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NativeDiscoveryFixture;

/// <summary>
/// Wire contract shared by the WPF (<c>ProviderAttachFixture</c>), WinForms
/// (<c>SmokeTestApp</c>) and Avalonia (<c>AvaloniaSmokeApp</c>) discovery fixtures.
/// A consumer writes <c>command.json</c> into the directory named by
/// <c>NATIVE_DISCOVERY_ORACLE_DIR</c>; the fixture answers with
/// <c>observation.json</c>. Nothing else crosses the boundary: no keyboard,
/// no UI Automation calls and no window handles are passed in.
///
/// The same binaries run a foreign <em>decoy</em> process when
/// <c>NATIVE_DISCOVERY_ROLE=decoy</c>: it owns one window with the same
/// <c>ScopedMarker</c> AutomationId but a distinct name and its own automation id,
/// and publishes <c>decoy.json</c> with its own view of every activation, focus and
/// input event, so a refused call can be shown to have left it untouched.
/// </summary>
public static class DiscoveryContract
{
    public const string DirectoryVariable = "NATIVE_DISCOVERY_ORACLE_DIR";
    public const string RoleVariable = "NATIVE_DISCOVERY_ROLE";
    public const string CommandFileName = "command.json";
    public const string ObservationFileName = "observation.json";
    public const string DecoyCommandFileName = "decoy.command.json";
    public const string DecoyObservationFileName = "decoy.json";

    public const string RoleDecoy = "decoy";

    public const string RootAutomationId = "ScopedRoot";
    public const string MarkerAutomationId = "ScopedMarker";
    public const string EmptyReadMarkerAutomationId = "EmptyReadMarker";
    public const string EmptyReadMarkerVariable = "NATIVE_DISCOVERY_EMPTY_READ";
    public const string RootControlType = "Group";
    public const string MarkerControlType = "Text";
    public const string DecoyActionAutomationId = "DecoyAction";

    public const string MainTitle = "Discovery Main";
    public const string ModalTitle = "Discovery Modal";
    public const string PopupTitle = "Discovery Popup";
    public const string DecoyTitle = "Discovery Decoy";

    public const string MainWindowAutomationId = "DiscoveryMainWindow";
    public const string ModalWindowAutomationId = "DiscoveryModalWindow";
    public const string PopupWindowAutomationId = "DiscoveryPopupWindow";
    public const string DecoyWindowAutomationId = "DiscoveryDecoyWindow";

    public const string MainMarkerName = "Main marker";
    public const string ModalMarkerName = "Modal marker";
    public const string PopupMarkerName = "Popup marker";
    public const string DecoyMarkerName = "Decoy marker";

    public const string OpenModal = "open-modal";
    public const string OpenPopup = "open-popup";
    public const string PostEnter = "post-enter";
    public const string CloseChild = "close-child";
    public const string PatternSample = "pattern-sample";
    public const string AddPatternDuplicate = "add-pattern-duplicate";
    public const string AddAmbiguousRead = "add-ambiguous-read";
    public const string ShareToggleName = "share-toggle-name";
    public const string RestoreToggleName = "restore-toggle-name";
    public const string ArmSelectorFault = "arm-selector-fault";
    public const string DisarmSelectorFault = "disarm-selector-fault";
    public const string ExpandDuplicateBranches = "expand-duplicate-branches";
    public const string ReplacePatternButton = "replace-pattern-button";
    public const string OpenPatternDropdown = "open-pattern-dropdown";
    public const string HidePatternRoot = "hide-pattern-root";
    public const string ShowPatternSibling = "show-pattern-sibling";
    public const string SnapshotSample = "snapshot-sample";
    public const string KeyboardSiblingForeground = "keyboard-sibling-foreground";
    public const string SnapshotFocusChanged = "snapshot-focus-changed";
    public const string SnapshotFocusKept = "snapshot-focus-kept";
    public const string SnapshotChange = "snapshot-change";
    public const string SnapshotRestore = "snapshot-restore";
    public const string VirtualGridVariable = "NATIVE_DISCOVERY_VIRTUAL_GRID";
    public const string VirtualGridSample = "virtual-grid-sample";
    public const string CloseVirtualGridMenu = "close-virtual-grid-menu";
    public const string ReplaceVirtualGridCell = "replace-virtual-grid-cell";
    public const string ResetVirtualGridGestureViewport = "reset-virtual-grid-gesture-viewport";
    public const string ClipVirtualGridGestureViewport = "clip-virtual-grid-gesture-viewport";
    public const string SelectVirtualGridViewportRow = "select-virtual-grid-viewport-row";
    public const string ScrollVirtualGridViewport = "scroll-virtual-grid-viewport";
    public const string SelectVirtualGridViewportTarget = "select-virtual-grid-viewport-target";
    public const string ReplaceVirtualGrid = "replace-virtual-grid";
    public const string ReplaceVirtualGridLaterRow = "replace-virtual-grid-later-row";
    public const string RestoreVirtualGridLaterRow = "restore-virtual-grid-later-row";
    public const string WrapVirtualGrid = "wrap-virtual-grid";
    public const string ReplaceVirtualGridScope = "replace-virtual-grid-scope";
    public const string Exit = "exit";

    /// <summary>
    /// NCD-029 focus scene. Opted into with <c>NATIVE_DISCOVERY_FOCUS=1</c>: the owned
    /// fixture then owns a second top-level window and moves keyboard focus between its
    /// own controls on command, publishing what it observes. Nothing outside this
    /// process's two windows is activated or inspected.
    /// </summary>
    public const string FocusVariable = "NATIVE_DISCOVERY_FOCUS";

    public const string FocusControlA = "focus-control-a";
    public const string FocusControlA2 = "focus-control-a2";
    public const string FocusControlB = "focus-control-b";
    public const string FocusSample = "focus-sample";
    public const string PointerSample = "pointer-sample";
    public const string PointerMinimize = "pointer-minimize";
    public const string ClosePointerMenu = "close-pointer-menu";
    public const string PromptGridSample = "virtual-grid-sample";
    public const string RenamePointerReceiver = "rename-pointer-receiver";
    public const string DeferFocusField = "defer-control-a2";
    public const string ClipFocusField = "clip-control-a2";


    public const string FocusControlType = "Edit";
    public const string FocusWindowTitleB = "Discovery Focus Second";
    public const string FocusWindowAutomationIdB = "DiscoveryFocusSecondWindow";
    public const string FocusRootAutomationIdB = "ScopedFocusRootB";
    public const string FocusControlAAutomationId = "FocusControlA";
    public const string FocusControlA2AutomationId = "FocusControlA2";
    public const string FocusControlBAutomationId = "FocusControlB";
    public const string FocusControlNameA = "Focus control A";
    public const string FocusControlNameA2 = "Focus control A2";
    public const string FocusControlNameB = "Focus control B";
    public const string FocusControlValueA = "focus control A value";
    public const string FocusControlValueA2 = "focus control A2 value";
    public const string FocusControlValueB = "focus control B value";

    /// <summary>
    /// A private freshness probe the foreign <em>decoy</em> alone honours. It opens,
    /// closes, reads and activates nothing: it republishes the decoy's own observation at
    /// the sequence the caller names, so a consumer can bind the state it compares to a
    /// moment it chose instead of trusting whatever is already on disk. The exit sequence
    /// is reserved at <c>2**31</c>, so a sample always stays below it.
    /// </summary>
    public const string Sample = "sample";

    /// <summary>The reserved exit sequence; a sample must stay strictly below it.</summary>
    public const long ExitSequence = 1L << 31;

    public const string PhaseMain = "main";
    public const string PhaseModal = "modal";
    public const string PhasePopup = "popup";
    public const string PhaseExited = "exited";

    public const int SchemaVersion = 1;
    public const int PollIntervalMilliseconds = 100;

    /// <summary>Returns the discovery directory, or null when discovery mode is not opted into.</summary>
    public static string? TryGetDirectory()
    {
        var value = Environment.GetEnvironmentVariable(DirectoryVariable);
        if (string.IsNullOrWhiteSpace(value))
            return null;
        if (!OperatingSystem.IsWindows() || Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true" ||
            Environment.GetEnvironmentVariable("RUNNER_ENVIRONMENT") != "github-hosted" ||
            Environment.GetEnvironmentVariable("GITHUB_REPOSITORY") != "thebtf/netcoredbg-mcp")
        {
            Console.Error.WriteLine("Discovery fixtures require this repository's isolated hosted Windows runner.");
            Environment.Exit(2); // Do not fall through to the fixture's normal UI or an exception dialog.
        }
        var directory = Path.GetFullPath(value);
        Directory.CreateDirectory(directory);
        return directory;
    }

    public static bool IsDecoy()
        => string.Equals(
            Environment.GetEnvironmentVariable(RoleVariable)?.Trim(),
            RoleDecoy,
            StringComparison.OrdinalIgnoreCase);

    /// <summary>
    /// True only when this process was asked for the NCD-029 focus scene. The ordinary
    /// discovery scene and the decoy keep their existing behaviour without it.
    /// </summary>
    public static bool IsFocusScene()
        => string.Equals(
            Environment.GetEnvironmentVariable(FocusVariable)?.Trim(),
            "1",
            StringComparison.Ordinal);

    public static string WindowAutomationId(string role) => role switch
    {
        "main" => MainWindowAutomationId,
        "modal" => ModalWindowAutomationId,
        "popup" => PopupWindowAutomationId,
        RoleDecoy => DecoyWindowAutomationId,
        _ => throw new ArgumentOutOfRangeException(nameof(role), role, "Unknown discovery window role."),
    };

    public static string MarkerName(string role) => role switch
    {
        "main" => MainMarkerName,
        "modal" => ModalMarkerName,
        "popup" => PopupMarkerName,
        RoleDecoy => DecoyMarkerName,
        _ => throw new ArgumentOutOfRangeException(nameof(role), role, "Unknown discovery window role."),
    };

    public static string ProcessStartTicks()
    {
        using var process = System.Diagnostics.Process.GetCurrentProcess();
        return process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture);
    }

    /// <summary>Decimal HWND exactly as it is published, so comparisons stay string-equal.</summary>
    public static string HandleText(IntPtr handle)
        => handle.ToInt64().ToString(CultureInfo.InvariantCulture);
}

/// <summary>
/// What the fixture observed about a scoped input stimulus: the Win32 message that
/// reached a window the fixture itself owns, which window received it, which key it
/// carried and where the capture happened. <see cref="Scoped"/> is true only when the
/// recipient is the retained modal HWND this window published, so a message that
/// landed anywhere else cannot be reported as a scoped Enter.
/// </summary>
public sealed record DiscoveryInputFact(
    string? Trigger,
    string? Capture,
    string? Message,
    int MessageId,
    string? Key,
    int VirtualKey,
    string? RecipientHandle,
    string? ExpectedHandle,
    int Count,
    long AtSeq,
    bool OpenedPopup,
    bool AwaitingScopedEnter,
    int Generation = 0,
    long? PostSeq = null,
    int ExpectedPid = 0)
{
    public const string TriggerNone = "none";
    public const string TriggerWindowKey = "window-key";

    public const string CaptureWpfHook = "wpf-hwndsource-hook";
    public const string CaptureWinFormsWndProc = "winforms-wndproc";
    public const string CaptureAvaloniaHook = "avalonia-win32-wndproc-hook";

    public const string MessageKeyDown = "WM_KEYDOWN";
    public const int MessageKeyDownId = 0x0100;
    public const int MessageKeyUpId = 0x0101;
    public const int MessageCharId = 0x0102;
    public const int VirtualKeyReturn = 0x0D;

    /// <summary>
    /// True only for a key message the armed modal received in this process. The handle
    /// must be the armed one, and the expectation must belong to a modal this process
    /// itself owns: a handle recorded in another process is never a scoped target, so a
    /// window that merely carries the same number cannot be credited for the Enter.
    /// </summary>
    public bool Scoped
        => RecipientHandle is not null &&
           string.Equals(RecipientHandle, ExpectedHandle, StringComparison.Ordinal) &&
           ExpectedPid != 0 && ExpectedPid == Environment.ProcessId;

    /// <summary>
    /// True only when this key answered the <c>post-enter</c> issued for this modal
    /// generation at <see cref="PostSeq"/>. Input the fixture did not post — for example a
    /// keystroke that reached the armed modal from outside — opens the popup but is never
    /// post-enter evidence.
    /// </summary>
    public bool AnswersPost => OpenedPopup && PostSeq is not null;

    public static DiscoveryInputFact Waiting(string? expectedHandle)
        => new(TriggerNone, null, null, 0, null, 0, null, expectedHandle, 0, -1, false, true);

    public JsonObject ToJson() => new()
    {
        ["trigger"] = Trigger,
        ["capture"] = Capture,
        ["message"] = Message,
        ["messageId"] = MessageId,
        ["key"] = Key,
        ["virtualKey"] = VirtualKey,
        ["recipientHandle"] = RecipientHandle,
        ["expectedHandle"] = ExpectedHandle,
        ["expectedPid"] = ExpectedPid,
        ["generation"] = Generation,
        ["scoped"] = Scoped,
        ["count"] = Count,
        ["atSeq"] = AtSeq,
        ["postSeq"] = PostSeq,
        ["answersPost"] = AnswersPost,
        ["openedPopup"] = OpenedPopup,
        ["awaitingScopedEnter"] = AwaitingScopedEnter,
    };
}

/// <summary>
/// Shared recorder for the scoped-Enter stimulus of AC-028-2. The modal window arms the
/// tracker with its own HWND; the framework-specific capture point then reports every key
/// message that window really received. Only a <c>WM_KEYDOWN</c> carrying VK_RETURN
/// addressed to the armed HWND of the current generation counts as scoped, and only that
/// one opens the owned popup.
///
/// The expectation belongs to one modal generation, not to the last recorded input: a new
/// modal arms a new generation, which drops the previous modal's latch and its pending
/// post, so a later Enter to the closed modal can never be read as this modal's. A scoped
/// Enter observed without a post issued for this generation still opens the popup — it is
/// real input — but it is not post-enter evidence and carries no <see cref="DiscoveryInputFact.PostSeq"/>.
/// </summary>
public sealed class DiscoveryInputTracker
{
    private readonly object _gate = new();
    private DiscoveryInputFact _fact;
    private int _generation;
    private bool _earnedPopup;
    private bool _popupOpen;
    private long? _pendingPostSequence;

    public DiscoveryInputTracker() => _fact = DiscoveryInputFact.Waiting(null);

    /// <summary>
    /// True once a real scoped Enter has opened the popup for the modal that is armed now.
    /// It is the evidence that lets a later <c>open-popup</c> reopen that popup instead of
    /// substituting for the input path, and starts false for every new modal generation.
    /// </summary>
    public bool EverOpenedPopup => _earnedPopup;

    /// <summary>
    /// Arms a new modal generation: from now on only this HWND, owned by
    /// <paramref name="owningProcessId"/>, can supply the scoped Enter, and neither the
    /// previous modal's earned popup nor its pending post survives.
    /// </summary>
    public void Arm(string expectedHandle, int owningProcessId)
    {
        lock (_gate)
        {
            _generation++;
            _earnedPopup = false;
            _popupOpen = false;
            _pendingPostSequence = null;
            _fact = _fact with
            {
                ExpectedHandle = expectedHandle,
                ExpectedPid = owningProcessId,
                Generation = _generation,
                OpenedPopup = false,
                AwaitingScopedEnter = true,
                PostSeq = null,
            };
        }
    }

    /// <summary>
    /// Drops the expectation when the modal that owned it closes: the generation advances
    /// with no armed handle and no owning process, so nothing a closed modal still
    /// receives can be scoped.
    /// </summary>
    public void Disarm()
    {
        lock (_gate)
        {
            _generation++;
            _earnedPopup = false;
            _popupOpen = false;
            _pendingPostSequence = null;
            _fact = _fact with
            {
                ExpectedHandle = null,
                ExpectedPid = 0,
                Generation = _generation,
                OpenedPopup = false,
                AwaitingScopedEnter = false,
                PostSeq = null,
            };
        }
    }

    /// <summary>
    /// Clears the "popup is open" state once the popup it opened is gone, so the same
    /// modal generation can supply a second scoped Enter. The earned latch, the
    /// generation and the recorded counts are kept: they are evidence about what this
    /// fixture really received.
    /// </summary>
    public void PopupShown()
    {
        lock (_gate)
        {
            _popupOpen = true;
            _pendingPostSequence = null;
            _fact = _fact with { AwaitingScopedEnter = false };
        }
    }

    public void Rearm()
    {
        lock (_gate)
        {
            if (!_popupOpen)
                return;
            _popupOpen = false;
            _pendingPostSequence = null;
            _fact = _fact with
            {
                OpenedPopup = false,
                AwaitingScopedEnter = _fact.ExpectedHandle is not null,
                PostSeq = null,
            };
        }
    }

    /// <summary>
    /// Opens the correlation window for one synchronous dispatch to the armed modal.
    /// </summary>
    public void ExpectPosted(long sequence)
    {
        lock (_gate)
        {
            if (_fact.ExpectedHandle is null || _popupOpen)
                return;
            _pendingPostSequence = Math.Max(sequence, _fact.AtSeq + 1);
        }
    }

    /// <summary>
    /// Ends correlation when dispatch returns, whether or not the modal answered.
    /// </summary>
    public void ForgetPosted()
    {
        lock (_gate)
            _pendingPostSequence = null;
    }

    public DiscoveryInputFact Snapshot()
    {
        lock (_gate)
            return _fact;
    }

    /// <summary>
    /// Records one key message that reached <paramref name="recipientHandle"/>.
    /// Returns true only when this message is the scoped Enter and the popup still
    /// has to be opened because of it.
    /// </summary>
    public bool ReportKey(
        string capture,
        int messageId,
        int virtualKey,
        string recipientHandle,
        long sequence,
        out DiscoveryInputFact recorded)
    {
        lock (_gate)
        {
            if (_popupOpen)
            {
                recorded = _fact = _fact with { Count = _fact.Count + 1 };
                return false;
            }
            var candidate = _fact with
            {
                Trigger = DiscoveryInputFact.TriggerWindowKey,
                Capture = capture,
                Message = messageId == DiscoveryInputFact.MessageKeyDownId
                    ? DiscoveryInputFact.MessageKeyDown
                    : $"0x{messageId:X4}",
                MessageId = messageId,
                Key = virtualKey switch
                {
                    DiscoveryInputFact.VirtualKeyReturn => "Enter",
                    _ => $"VK_{virtualKey:X2}",
                },
                VirtualKey = virtualKey,
                RecipientHandle = recipientHandle,
                Count = _fact.Count + 1,
                AtSeq = sequence,
                Generation = _generation,
            };
            var scoped = candidate.Scoped;
            var opens = scoped
                && virtualKey == DiscoveryInputFact.VirtualKeyReturn
                && messageId == DiscoveryInputFact.MessageKeyDownId;

            if (opens)
            {
                _earnedPopup = true;
                _popupOpen = true;
            }
            var answeredPost = opens && _pendingPostSequence is { } pending && sequence >= pending;
            var postSeq = answeredPost ? _pendingPostSequence : null;

            // Only the scoped Enter consumes the expectation: a follow-up key message or a
            // message for another window must not cancel a post that is still unanswered.
            if (opens)
                _pendingPostSequence = null;

            _fact = candidate with
            {
                AwaitingScopedEnter = _fact.ExpectedHandle is not null && !opens,
                OpenedPopup = opens,
                PostSeq = postSeq,
            };
            recorded = _fact;
            return opens;
        }
    }
}

/// <summary>
/// The only place a scoped Enter is produced. It posts a real <c>WM_KEYDOWN</c> carrying
/// VK_RETURN to one handle, and refuses unless that handle is the modal this same process
/// still owns: same process id, still a window, and identical to the expected modal handle.
/// It never opens the popup — only the framework handler that receives the message does.
/// </summary>
public static class DiscoveryScopedInput
{
    private const uint WmKeyDown = 0x0100;
    private const int VkReturn = 0x0D;
    private const int KeyDownLParam = 0x001C0001;

    [System.Runtime.InteropServices.DllImport("user32.dll", EntryPoint = "SendMessageW")]
    private static extern IntPtr SendOwnedMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern bool IsWindow(IntPtr window);

    [System.Runtime.InteropServices.DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

    [System.Runtime.InteropServices.DllImport("kernel32.dll")]
    private static extern uint GetCurrentThreadId();

    // Deliver only to the retained modal on this fixture UI thread. Its window procedure
    // runs inside this call; a separately queued Enter cannot answer the command later.
    public static DiscoveryPostResult PostEnter(DiscoveryInputTracker tracker, string? modalHandle, long sequence)
    {
        var expected = tracker.Snapshot();
        DiscoveryPostResult Refuse(string why) => DiscoveryPostResult.Rejected(modalHandle, expected.ExpectedHandle, why);
        if (!long.TryParse(modalHandle, out var raw) || raw <= 0) return Refuse("no live modal handle");
        if (modalHandle != expected.ExpectedHandle) return Refuse("the live modal is not the armed scoped target");
        if (!OperatingSystem.IsWindows()) return Refuse("window identity is unavailable on this platform");
        var window = new IntPtr(raw);
        if (!IsWindow(window)) return Refuse("the modal handle is no longer a window");
        var thread = GetWindowThreadProcessId(window, out var pid);
        if (pid != Environment.ProcessId || expected.ExpectedPid != Environment.ProcessId || thread != GetCurrentThreadId())
            return Refuse("the modal is not on the owning fixture UI thread");
        if (!expected.AwaitingScopedEnter) return Refuse("an owned popup is already open");
        tracker.ExpectPosted(sequence);
        try
        {
            _ = SendOwnedMessage(window, WmKeyDown, new IntPtr(VkReturn), new IntPtr(KeyDownLParam));
            var observed = tracker.Snapshot();
            if (!observed.AnswersPost || observed.Generation != expected.Generation || observed.PostSeq != sequence)
                return Refuse("the modal did not observe the scoped Enter during dispatch");
            return new DiscoveryPostResult(true, null, modalHandle, expected.ExpectedHandle, (int)pid,
                DiscoveryInputFact.MessageKeyDownId, VkReturn, KeyDownLParam, sequence, observed.Generation);
        }
        finally { tracker.ForgetPosted(); }
    }
}

/// <summary>What a <see cref="DiscoveryScopedInput.PostEnter"/> call really did, with raw identity.</summary>
public sealed record DiscoveryPostResult(
    bool Dispatched,
    string? Reason,
    string? RecipientHandle,
    string? ExpectedHandle,
    int RecipientPid,
    int MessageId,
    int VirtualKey,
    int LParam,
    long Sequence = 0,
    int Generation = 0)
{
    public static DiscoveryPostResult Rejected(string? modalHandle, string? expectedHandle, string reason)
        => new(false, reason, modalHandle, expectedHandle, 0, 0, 0, 0);

    public JsonObject ToJson() => new()
    {
        ["dispatched"] = Dispatched,
        ["delivery"] = "own-ui-thread",
        ["refused"] = !Dispatched,
        ["reason"] = Reason,
        ["recipientHandle"] = RecipientHandle,
        ["expectedHandle"] = ExpectedHandle,
        ["recipientPid"] = RecipientPid,
        ["processId"] = Environment.ProcessId,
        ["messageId"] = MessageId,
        ["virtualKey"] = VirtualKey,
        ["lParam"] = LParam,
        ["sequence"] = Sequence,
        ["generation"] = Generation,
    };
}

/// <summary>
/// A command the fixture refused to act on, with the reason. Kept separate from
/// <c>appliedActions</c> so the consumer can tell "processed" from "refused".
/// </summary>
public sealed record DiscoveryRejection(long Sequence, string Action, string Reason);

public sealed record DiscoveryCommand(long Sequence, string Action);

public static class DiscoveryCommands
{
    private static readonly string[] KnownActions =
    {
        DiscoveryContract.OpenModal,
        DiscoveryContract.OpenPopup,
        DiscoveryContract.PostEnter,
        DiscoveryContract.CloseChild,
        DiscoveryContract.PatternSample,
        DiscoveryContract.AddPatternDuplicate,
        DiscoveryContract.AddAmbiguousRead,
        DiscoveryContract.ShareToggleName,
        DiscoveryContract.RestoreToggleName,
        DiscoveryContract.ArmSelectorFault,
        DiscoveryContract.DisarmSelectorFault,
        DiscoveryContract.ExpandDuplicateBranches,
        DiscoveryContract.ReplacePatternButton,
        DiscoveryContract.OpenPatternDropdown,
        DiscoveryContract.HidePatternRoot,
        DiscoveryContract.ShowPatternSibling,
        DiscoveryContract.SnapshotSample,
        ComposedCapture.Protect,
        DiscoveryContract.KeyboardSiblingForeground,
        DiscoveryContract.SnapshotFocusChanged,
        DiscoveryContract.SnapshotFocusKept,
        DiscoveryContract.SnapshotChange,
        DiscoveryContract.SnapshotRestore,
        DiscoveryContract.VirtualGridSample,
        DiscoveryContract.CloseVirtualGridMenu,
        DiscoveryContract.ReplaceVirtualGridCell,
        DiscoveryContract.ResetVirtualGridGestureViewport,
        DiscoveryContract.ClipVirtualGridGestureViewport,
        DiscoveryContract.SelectVirtualGridViewportRow,
        DiscoveryContract.ScrollVirtualGridViewport,
        DiscoveryContract.SelectVirtualGridViewportTarget,
        DiscoveryContract.ReplaceVirtualGrid,
        DiscoveryContract.ReplaceVirtualGridLaterRow,
        DiscoveryContract.RestoreVirtualGridLaterRow,
        DiscoveryContract.WrapVirtualGrid,
        DiscoveryContract.ReplaceVirtualGridScope,
        DiscoveryContract.Exit,
        DiscoveryContract.Sample,
        DiscoveryContract.FocusControlA,
        DiscoveryContract.FocusControlA2,
        DiscoveryContract.FocusControlB,
        DiscoveryContract.FocusSample,
        DiscoveryContract.PointerSample,
        DiscoveryContract.PointerMinimize,
        DiscoveryContract.ClosePointerMenu,
        DiscoveryContract.PromptGridSample,
        DiscoveryContract.RenamePointerReceiver,
        DiscoveryContract.DeferFocusField,
        DiscoveryContract.ClipFocusField,

    };

    /// <summary>
    /// Reads the newest unconsumed command. Returns null when the file is absent,
    /// half-written, malformed or already applied; the caller retries on its next tick.
    ///
    /// <paramref name="decoy"/> admits the private <c>sample</c> probe for the foreign
    /// decoy only: the owned fixture never honours it, and the decoy never honours any UI
    /// action, so neither host can be driven through the other's file.
    /// </summary>
    public static DiscoveryCommand? TryRead(string directory, long appliedSequence, bool decoy = false)
    {
        var fileName = decoy ? DiscoveryContract.DecoyCommandFileName : DiscoveryContract.CommandFileName;
        var command = Read(Path.Combine(directory, fileName), appliedSequence);
        if (command is null || Array.IndexOf(KnownActions, command.Action) < 0)
            return null;

        // Only the decoy may sample at all, and never at the reserved exit sequence.
        if (decoy ? command.Action is not (DiscoveryContract.Sample or DiscoveryContract.Exit)
                  : command.Action == DiscoveryContract.Sample)
            return null;
        return command.Sequence == DiscoveryContract.ExitSequence && command.Action != DiscoveryContract.Exit
            ? null : command;
    }

    internal static DiscoveryCommand? Read(string path, long appliedSequence, bool rejectReparsePoint = false)
    {
        string text;
        try
        {
            if (rejectReparsePoint && (File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
                return null;
            // The producer atomically replaces the published command while this handle is open.
            using var source = new FileStream(path, FileMode.Open,
                FileAccess.Read, FileShare.Read | FileShare.Delete);
            using var reader = new StreamReader(source);
            text = reader.ReadToEnd();
        }
        catch (IOException)
        {
            return null;
        }
        catch (UnauthorizedAccessException)
        {
            return null;
        }

        try
        {
            using var document = JsonDocument.Parse(text);
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object ||
                !root.TryGetProperty("seq", out var seqProperty) ||
                seqProperty.ValueKind != JsonValueKind.Number ||
                !seqProperty.TryGetInt64(out var sequence) ||
                !root.TryGetProperty("action", out var actionProperty) ||
                actionProperty.ValueKind != JsonValueKind.String)
                return null;

            var action = actionProperty.GetString();
            return action is null || sequence <= appliedSequence ? null : new DiscoveryCommand(sequence, action);
        }
        catch (JsonException)
        {
            return null;
        }
    }
}

/// <summary>
/// One top-level window of the fixture, reported with the identity the fixture itself owns:
/// the raw HWND, the real UI Automation id of the window, and — for frameworks that keep a
/// separate marker root — the root/marker pair inside it.
/// </summary>
public sealed record DiscoveryWindowFact(
    string Role,
    string Title,
    string? Handle,
    bool Visible,
    string? OwnerHandle,
    string? PlatformHandleDescriptor,
    string MarkerName,
    string? RootControlType = DiscoveryContract.RootControlType,
    string? RootAutomationId = DiscoveryContract.RootAutomationId,
    string? AutomationId = null)
{
    public const string IdentityKind = "hwnd";

    public string WindowAutomationId => AutomationId ?? DiscoveryContract.WindowAutomationId(Role);

    public JsonObject ToJson() => new()
    {
        ["role"] = Role,
        ["title"] = Title,
        ["automationId"] = WindowAutomationId,
        ["handle"] = Handle,
        ["visible"] = Visible,
        ["identityKind"] = IdentityKind,
        ["ownerHandle"] = OwnerHandle,
        ["platformHandleDescriptor"] = PlatformHandleDescriptor,
        ["root"] = new JsonObject
        {
            ["automationId"] = RootAutomationId,
            ["controlType"] = RootControlType,
        },
        ["marker"] = new JsonObject
        {
            ["automationId"] = DiscoveryContract.MarkerAutomationId,
            ["name"] = MarkerName,
            ["controlType"] = DiscoveryContract.MarkerControlType,
        },
    };
}

public static class DiscoveryObservation
{
    /// <summary>
    /// Phase is derived from what is actually on screen, never from the command
    /// that was requested: a window that is created but not yet rendered does not
    /// promote the phase. <paramref name="exitRequested"/> wins and reports "exited".
    /// </summary>
    public static string Phase(IReadOnlyList<DiscoveryWindowFact> liveWindows, bool exitRequested)
    {
        if (exitRequested)
            return DiscoveryContract.PhaseExited;
        if (liveWindows.Any(window => window.Role == "popup" && window.Visible))
            return DiscoveryContract.PhasePopup;
        if (liveWindows.Any(window => window.Role == "modal" && window.Visible))
            return DiscoveryContract.PhaseModal;
        return DiscoveryContract.PhaseMain;
    }

    public static JsonObject Create(
        long sequence,
        IReadOnlyList<DiscoveryWindowFact> liveWindows,
        IReadOnlyList<DiscoveryWindowFact> closedWindows,
        IReadOnlyList<string> appliedActions,
        bool exitRequested,
        IReadOnlyList<DiscoveryRejection>? rejections = null,
        DiscoveryInputFact? input = null,
        DiscoveryPostResult? post = null,
        JsonObject? focus = null)
    {
        string? titleFor(string role)
            => liveWindows.FirstOrDefault(window => window.Role == role)?.Title;

        var windows = new JsonArray();
        var markers = new JsonArray();
        foreach (var window in liveWindows)
        {
            windows.Add(window.ToJson());
            markers.Add(new JsonObject
            {
                ["windowRole"] = window.Role,
                ["automationId"] = DiscoveryContract.MarkerAutomationId,
                ["name"] = window.MarkerName,
                ["controlType"] = DiscoveryContract.MarkerControlType,
            });
        }

        var closed = new JsonArray();
        foreach (var window in closedWindows)
            closed.Add(window.ToJson());

        var actions = new JsonArray();
        foreach (var action in appliedActions)
            actions.Add(action);

        var refused = new JsonArray();
        foreach (var rejection in rejections ?? Array.Empty<DiscoveryRejection>())
        {
            refused.Add(new JsonObject
            {
                ["seq"] = rejection.Sequence,
                ["action"] = rejection.Action,
                ["reason"] = rejection.Reason,
            });
        }

        var observation = new JsonObject
        {
            ["schemaVersion"] = DiscoveryContract.SchemaVersion,
            ["seq"] = sequence,
            ["phase"] = Phase(liveWindows, exitRequested),
            ["pid"] = Environment.ProcessId,
            ["processStartTicks"] = DiscoveryContract.ProcessStartTicks(),
            ["mainTitle"] = titleFor("main"),
            ["modalTitle"] = titleFor("modal"),
            ["popupTitle"] = titleFor("popup"),
            ["rootAutomationId"] = DiscoveryContract.RootAutomationId,
            ["markerAutomationId"] = DiscoveryContract.MarkerAutomationId,
            ["markerNames"] = new JsonObject
            {
                ["main"] = DiscoveryContract.MainMarkerName,
                ["modal"] = DiscoveryContract.ModalMarkerName,
                ["popup"] = DiscoveryContract.PopupMarkerName,
            },
            ["windows"] = windows,
            ["markers"] = markers,
            ["closedWindows"] = closed,
            ["appliedActions"] = actions,
            ["rejections"] = refused,
            ["input"] = (input ?? DiscoveryInputFact.Waiting(null)).ToJson(),
            ["post"] = post?.ToJson(),
            ["exitRequested"] = exitRequested,
            ["cleanup"] = exitRequested ? "closed-all" : "none",
        };
        // Absent, never null, outside the focus scene: the NCD-028 observation stays
        // byte-identical for every cell that did not ask for focus.
        if (focus is not null)
            observation["focus"] = focus.DeepClone();
        return observation;
    }
}

/// <summary>
/// What the decoy process itself observed. Every counter starts at zero; a refused
/// candidate call must leave all of them unchanged and <see cref="MarkerText"/> intact.
/// </summary>
public sealed class DecoySceneState
{
    public long Sequence;
    public int ActivatedCount;
    public int FocusCount;
    public int KeyCount;
    public int MouseCount;
    public int InvokeCount;

    /// <summary>
    /// The sequence of the last private <c>sample</c> this decoy answered, or -1 before the
    /// first. A consumer compares its two observations of a refused call only when each is
    /// the acknowledgement of the sequence it asked for, so an observation left from an
    /// earlier moment can never be read as the state after the refusal.
    /// </summary>
    private long _sampled = -1;

    /// <summary>The last sampled sequence, or -1 when no sample was answered yet.</summary>
    public long SampledSequence => Interlocked.Read(ref _sampled);

    /// <summary>
    /// Answers one freshness probe: the sequence advances and is published as the
    /// acknowledgement, and nothing about the window, its marker or its counters changes.
    /// </summary>
    public void AcknowledgeSample(long sequence)
    {
        Interlocked.Exchange(ref Sequence, sequence);
        Interlocked.Exchange(ref _sampled, sequence);
    }

    /// <summary>
    /// Focus a child control of the decoy window really received. Kept apart from
    /// <see cref="ActivatedCount"/> and <see cref="FocusCount"/>, which describe the window:
    /// a caller that focuses a control must not be able to hide behind window-level counters,
    /// and a framework that reports activation alone cannot answer for a child.
    /// </summary>
    public int ChildFocusCount;

    /// <summary>Mouse-down a child control of the decoy window really received.</summary>
    public int ChildMouseCount;

    public JsonObject Snapshot(string? handle, bool visible, bool exitRequested) => new()
    {
        ["schemaVersion"] = DiscoveryContract.SchemaVersion,
        ["role"] = DiscoveryContract.RoleDecoy,
        ["seq"] = Interlocked.Read(ref Sequence),
        ["pid"] = Environment.ProcessId,
        ["processStartTicks"] = DiscoveryContract.ProcessStartTicks(),
        ["title"] = DiscoveryContract.DecoyTitle,
        ["automationId"] = DiscoveryContract.DecoyWindowAutomationId,
        ["handle"] = handle,
        ["visible"] = visible,
        ["root"] = new JsonObject
        {
            ["automationId"] = DiscoveryContract.RootAutomationId,
            ["controlType"] = DiscoveryContract.RootControlType,
        },
        ["marker"] = new JsonObject
        {
            ["automationId"] = DiscoveryContract.MarkerAutomationId,
            ["name"] = DiscoveryContract.DecoyMarkerName,
            ["controlType"] = DiscoveryContract.MarkerControlType,
            ["text"] = MarkerText,
        },
        ["events"] = new JsonObject
        {
            ["activated"] = Volatile.Read(ref ActivatedCount),
            ["focus"] = Volatile.Read(ref FocusCount),
            ["key"] = Volatile.Read(ref KeyCount),
            ["mouse"] = Volatile.Read(ref MouseCount),
            ["invoke"] = Volatile.Read(ref InvokeCount),
        },
        ["childEvents"] = new JsonObject
        {
            ["focus"] = Volatile.Read(ref ChildFocusCount),
            ["mouse"] = Volatile.Read(ref ChildMouseCount),
        },
        ["sampledSeq"] = SampledSequence,
        ["exitRequested"] = exitRequested,
    };

    private string _markerText = DiscoveryContract.DecoyMarkerName;

    public string MarkerText
    {
        get => Volatile.Read(ref _markerText);
        set => Volatile.Write(ref _markerText, value);
    }
}

/// <summary>Atomic writer: write a sibling temp file, then rename over the target.</summary>
public sealed class DiscoveryObservationWriter
{
    private static readonly JsonSerializerOptions Format = new()
    {
        WriteIndented = true,
        TypeInfoResolver = new System.Text.Json.Serialization.Metadata.DefaultJsonTypeInfoResolver(),
    };

    private readonly string _path;
    private string _last = string.Empty;

    public DiscoveryObservationWriter(string directory, string? fileName = null)
        => _path = System.IO.Path.Combine(directory, fileName ?? DiscoveryContract.ObservationFileName);

    /// <summary>The target this writer publishes to, so a caller can name it in a failure.</summary>
    public string Path => _path;

    /// <summary>
    /// Last write problem that left the previous observation in place, or null when the
    /// newest observation is on disk. A caller must not report a final state from the file
    /// while this is set: the file still holds the older one.
    /// </summary>
    public string? LastFailure { get; private set; }

    /// <summary>
    /// Publishes one observation. Returns false when the rename never succeeded; the
    /// failure is then reported through <see cref="LastFailure"/> and a sibling
    /// <c>.failed.json</c> file, so a consumer sees an exhausted write instead of reading
    /// a stale final state as if it were the outcome.
    /// </summary>
    public bool Write(JsonObject observation, bool force = false)
    {
        var text = observation.ToJsonString(Format);
        if (!force && text == _last && LastFailure is null)
            return true;

        Exception? last = null;
        var temporary = _path + ".tmp";
        var recovered = LastFailure is not null;
        for (var attempt = 0; attempt < 10; attempt++)
        {
            try
            {
                File.WriteAllText(temporary, text);
                File.Move(temporary, _path, overwrite: true);
                if (recovered)
                    File.Delete(_path + ".failed.json");
                _last = text;
                LastFailure = null;
                return true;
            }
            catch (IOException error)
            {
                last = error;
                Thread.Sleep(20);
            }
            catch (UnauthorizedAccessException error)
            {
                last = error;
                Thread.Sleep(20);
            }
        }

        LastFailure = $"{last?.GetType().Name}: {last?.Message}";
        Report(text, last);
        return false;
    }


    /// <summary>
    /// Leaves the observation that could not be published beside the stale one. This is
    /// best effort: if even that write fails the message still reaches stderr below.
    /// </summary>
    private void Report(string text, Exception? error)
    {
        var failure = new JsonObject
        {
            ["schemaVersion"] = DiscoveryContract.SchemaVersion,
            ["failedObservation"] = true,
            ["target"] = _path,
            ["reason"] = LastFailure,
            ["pendingObservation"] = System.Text.Json.Nodes.JsonNode.Parse(text),
        };
        try
        {
            File.WriteAllText(_path + ".failed.json", failure.ToJsonString(Format));
        }
        catch (Exception reportError)
        {
            Console.Error.WriteLine($"Discovery observation could not be published to {_path}: " +
                                    $"{LastFailure} (failure record also failed: {reportError.GetType().Name}). " +
                                    $"Pending observation: {text}");
        }

        if (error is not null)
            Console.Error.WriteLine($"Discovery observation write to {_path} exhausted its retries: {LastFailure}");
    }
}
