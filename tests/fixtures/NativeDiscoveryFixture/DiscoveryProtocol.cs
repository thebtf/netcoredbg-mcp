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
    public const string Exit = "exit";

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
    bool AwaitingScopedEnter)
{
    public const string TriggerNone = "none";
    public const string TriggerPostedKey = "posted-key";

    public const string CaptureWpfHook = "wpf-hwndsource-hook";
    public const string CaptureWinFormsWndProc = "winforms-wndproc";
    public const string CaptureAvaloniaHook = "avalonia-win32-wndproc-hook";

    public const string MessageKeyDown = "WM_KEYDOWN";
    public const int MessageKeyDownId = 0x0100;
    public const int MessageKeyUpId = 0x0101;
    public const int MessageCharId = 0x0102;
    public const int VirtualKeyReturn = 0x0D;

    public bool Scoped
        => RecipientHandle is not null && string.Equals(RecipientHandle, ExpectedHandle, StringComparison.Ordinal);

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
        ["scoped"] = Scoped,
        ["count"] = Count,
        ["atSeq"] = AtSeq,
        ["openedPopup"] = OpenedPopup,
        ["awaitingScopedEnter"] = AwaitingScopedEnter,
    };
}

/// <summary>
/// Shared recorder for the scoped-Enter stimulus of AC-028-2. The modal window arms the
/// tracker with its own HWND; the framework-specific capture point then reports every key
/// message that window really received. Only a <c>WM_KEYDOWN</c> carrying VK_RETURN
/// addressed to the armed HWND counts as scoped, and only that one opens the owned popup.
/// </summary>
public sealed class DiscoveryInputTracker
{
    private readonly object _gate = new();
    private DiscoveryInputFact _fact;

    public DiscoveryInputTracker() => _fact = DiscoveryInputFact.Waiting(null);

    /// <summary>
    /// True once a real scoped Enter has opened the popup in this process and stays true:
    /// it is the evidence that lets a later <c>open-popup</c> reopen the same popup instead
    /// of substituting for the input path.
    /// </summary>
    public bool EverOpenedPopup { get; private set; }

    /// <summary>Arms the expectation: from now on only this HWND can supply the scoped Enter.</summary>
    public void Arm(string expectedHandle)
    {
        lock (_gate)
        {
            if (_fact.OpenedPopup)
                return;
            _fact = DiscoveryInputFact.Waiting(expectedHandle);
        }
    }

    /// <summary>Drops the expectation when the modal that owned it closes.</summary>
    public void Disarm()
    {
        lock (_gate)
        {
            if (_fact.OpenedPopup)
                return;
            _fact = DiscoveryInputFact.Waiting(null);
        }
    }

    /// <summary>
    /// Clears the "already opened" latch once the popup it opened is gone, so the same
    /// modal can supply a second scoped Enter. The recorded counts are kept: they are
    /// evidence about what this fixture really received.
    /// </summary>
    public void Rearm()
    {
        lock (_gate)
        {
            if (!_fact.OpenedPopup)
                return;
            _fact = _fact with
            {
                OpenedPopup = false,
                AwaitingScopedEnter = _fact.ExpectedHandle is not null,
            };
        }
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
            if (_fact.OpenedPopup)
            {
                recorded = _fact = _fact with { Count = _fact.Count + 1 };
                return false;
            }
            var candidate = _fact with
            {
                Trigger = DiscoveryInputFact.TriggerPostedKey,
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
            };
            var scoped = candidate.Scoped;
            var opens = scoped
                && virtualKey == DiscoveryInputFact.VirtualKeyReturn
                && messageId == DiscoveryInputFact.MessageKeyDownId
                && !_fact.OpenedPopup;

            _fact = candidate with
            {
                AwaitingScopedEnter = !_fact.OpenedPopup && !opens,
                OpenedPopup = _fact.OpenedPopup || opens,
            };
            if (opens)
                EverOpenedPopup = true;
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

    [System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true)]
    private static extern bool PostMessage(IntPtr window, uint message, IntPtr wParam, IntPtr lParam);

    [System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true)]
    private static extern bool IsWindow(IntPtr window);

    [System.Runtime.InteropServices.DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);

    /// <summary>
    /// Posts the scoped Enter. <paramref name="modalHandle"/> is the live modal the scene keeps,
    /// <paramref name="expectedHandle"/> the identity the input tracker armed.
    /// </summary>
    public static DiscoveryPostResult PostEnter(string? modalHandle, string? expectedHandle)
    {
        if (string.IsNullOrWhiteSpace(modalHandle) || !long.TryParse(modalHandle, out var raw) || raw <= 0)
            return DiscoveryPostResult.Rejected(modalHandle, expectedHandle, "no live modal handle");

        if (!string.Equals(modalHandle, expectedHandle, StringComparison.Ordinal))
            return DiscoveryPostResult.Rejected(modalHandle, expectedHandle,
                "the live modal is not the armed scoped target");

        var window = new IntPtr(raw);
        if (!IsWindow(window))
            return DiscoveryPostResult.Rejected(modalHandle, expectedHandle, "the modal handle is no longer a window");

        _ = GetWindowThreadProcessId(window, out var owner);
        if (owner != (uint)Environment.ProcessId)
            return DiscoveryPostResult.Rejected(modalHandle, expectedHandle,
                $"the modal handle belongs to process {owner}, not this fixture");

        var posted = PostMessage(window, WmKeyDown, new IntPtr(VkReturn), new IntPtr(KeyDownLParam));
        return new DiscoveryPostResult(
            posted,
            posted ? null : "PostMessage failed",
            modalHandle,
            expectedHandle,
            (int)owner,
            DiscoveryInputFact.MessageKeyDownId,
            VkReturn,
            KeyDownLParam);
    }
}

/// <summary>What a <see cref="DiscoveryScopedInput.PostEnter"/> call really did, with raw identity.</summary>
public sealed record DiscoveryPostResult(
    bool Posted,
    string? Reason,
    string? RecipientHandle,
    string? ExpectedHandle,
    int RecipientPid,
    int MessageId,
    int VirtualKey,
    int LParam)
{
    public static DiscoveryPostResult Rejected(string? modalHandle, string? expectedHandle, string reason)
        => new(false, reason, modalHandle, expectedHandle, 0, 0, 0, 0);

    public JsonObject ToJson() => new()
    {
        ["posted"] = Posted,
        ["refused"] = !Posted,
        ["reason"] = Reason,
        ["recipientHandle"] = RecipientHandle,
        ["expectedHandle"] = ExpectedHandle,
        ["recipientPid"] = RecipientPid,
        ["processId"] = Environment.ProcessId,
        ["messageId"] = MessageId,
        ["virtualKey"] = VirtualKey,
        ["lParam"] = LParam,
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
        DiscoveryContract.Exit,
    };

    /// <summary>
    /// Reads the newest unconsumed command. Returns null when the file is absent,
    /// half-written, malformed or already applied; the caller retries on its next tick.
    /// </summary>
    public static DiscoveryCommand? TryRead(string directory, long appliedSequence, bool decoy = false)
    {
        var fileName = decoy ? DiscoveryContract.DecoyCommandFileName : DiscoveryContract.CommandFileName;
        string text;
        try
        {
            text = File.ReadAllText(Path.Combine(directory, fileName));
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
            if (action is null || Array.IndexOf(KnownActions, action) < 0 || sequence <= appliedSequence)
                return null;

            return new DiscoveryCommand(sequence, action);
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
        DiscoveryPostResult? post = null)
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

        return new JsonObject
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
        => _path = Path.Combine(directory, fileName ?? DiscoveryContract.ObservationFileName);

    public void Write(JsonObject observation, bool force = false)
    {
        var text = observation.ToJsonString(Format);
        if (!force && text == _last)
            return;

        var temporary = _path + ".tmp";
        for (var attempt = 0; attempt < 10; attempt++)
        {
            try
            {
                File.WriteAllText(temporary, text);
                File.Move(temporary, _path, overwrite: true);
                _last = text;
                return;
            }
            catch (IOException)
            {
                Thread.Sleep(20);
            }
            catch (UnauthorizedAccessException)
            {
                Thread.Sleep(20);
            }
        }
    }
}
