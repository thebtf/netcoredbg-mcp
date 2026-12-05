// Headless protocol check for the NCD-028 discovery fixtures.
// Exercises command parsing, observation shape and atomic writes without opening a window.
using System.Text.Json.Nodes;
using NativeDiscoveryFixture;

if (args is ["--check-discovery-directory"])
    return DiscoveryContract.TryGetDirectory() is null ? 1 : 0;

var directory = Path.Combine(Path.GetTempPath(), "ncd028-protocol-" + Guid.NewGuid().ToString("N"));
Directory.CreateDirectory(directory);
var failures = 0;

void Check(string name, bool condition, string detail)
{
    if (condition)
    {
        Console.WriteLine($"PASS {name}");
        return;
    }
    failures++;
    Console.WriteLine($"FAIL {name}: {detail}");
}

try
{
    var refusedDirectory = Path.Combine(directory, "must-not-be-created");
    var child = new System.Diagnostics.ProcessStartInfo(Environment.ProcessPath!)
    {
        UseShellExecute = false,
        CreateNoWindow = true,
    };
    if (Path.GetFileNameWithoutExtension(child.FileName).Equals("dotnet", StringComparison.OrdinalIgnoreCase))
        child.ArgumentList.Add(typeof(Program).Assembly.Location);
    child.ArgumentList.Add("--check-discovery-directory");
    child.Environment[DiscoveryContract.DirectoryVariable] = refusedDirectory;
    child.Environment["RUNNER_ENVIRONMENT"] = "self-hosted";
    using (var refusal = System.Diagnostics.Process.Start(child)!)
    {
        if (!refusal.WaitForExit(5000))
        {
            refusal.Kill(entireProcessTree: true);
            throw new TimeoutException("The off-runner discovery check did not exit.");
        }
        Check("off-runner discovery exits before creating its directory", refusal.ExitCode == 2 &&
            !Directory.Exists(refusedDirectory), $"exit={refusal.ExitCode}");
    }

    var writer = new DiscoveryObservationWriter(directory);

    var main = new DiscoveryWindowFact("main", DiscoveryContract.MainTitle, "111", true, null, null,
        DiscoveryContract.MainMarkerName);
    var modal = new DiscoveryWindowFact("modal", DiscoveryContract.ModalTitle, "222", true, "111", null,
        DiscoveryContract.ModalMarkerName);

    var observation = DiscoveryObservation.Create(7, new[] { main, modal }, Array.Empty<DiscoveryWindowFact>(),
        new[] { DiscoveryContract.OpenModal }, exitRequested: false);
    writer.Write(observation, force: true);

    var path = Path.Combine(directory, DiscoveryContract.ObservationFileName);
    var text = File.ReadAllText(path);
    var parsed = JsonNode.Parse(text)!.AsObject();

    Check("observation is valid JSON with schemaVersion",
        parsed["schemaVersion"]?.GetValue<int>() == DiscoveryContract.SchemaVersion, text);
    Check("last applied seq is recorded", parsed["seq"]?.GetValue<long>() == 7, text);
    Check("phase follows the live modal", (string?)parsed["phase"] == DiscoveryContract.PhaseModal, text);
    Check("pid and process identity are published",
        parsed["pid"] is not null && ((string?)parsed["processStartTicks"])?.Length > 0, text);
    Check("per-window titles are lifted",
        (string?)parsed["mainTitle"] == DiscoveryContract.MainTitle &&
        (string?)parsed["modalTitle"] == DiscoveryContract.ModalTitle &&
        parsed["popupTitle"] is null, text);

    var windows = parsed["windows"]!.AsArray();
    Check("both windows are reported", windows.Count == 2, text);
    Check("window automation ids differ from the marker id",
        windows.All(window =>
            (string?)window!["automationId"] is { Length: > 0 } id &&
            id != DiscoveryContract.MarkerAutomationId), text);
    Check("main window automation id matches the contract",
        (string?)windows[0]!["automationId"] == DiscoveryContract.MainWindowAutomationId, text);
    Check("modal keeps the shared ScopedMarker id with its own name",
        (string?)windows[1]!["marker"]!["automationId"] == DiscoveryContract.MarkerAutomationId &&
        (string?)windows[1]!["marker"]!["name"] == DiscoveryContract.ModalMarkerName, text);
    Check("modal reports its owner handle", (string?)windows[1]!["ownerHandle"] == "111", text);
    Check("marker list mirrors the live windows",
        parsed["markers"]!.AsArray().Count == 2, text);
    Check("cleanup is not claimed before exit", (string?)parsed["cleanup"] == "none", text);
    Check("no refusals are invented when every command applied",
        parsed["rejections"] is JsonArray { Count: 0 }, text);

    var withRejection = DiscoveryObservation.Create(8, new[] { main }, Array.Empty<DiscoveryWindowFact>(),
        new[] { DiscoveryContract.OpenModal },
        exitRequested: false,
        rejections: new[] { new DiscoveryRejection(8, DiscoveryContract.OpenPopup, "an owned popup is already open") });
    writer.Write(withRejection, force: true);
    var rejectedParsed = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
    var rejection = rejectedParsed["rejections"]!.AsArray();
    Check("refused commands are reported with seq, action and reason",
        rejection.Count == 1 &&
        (long?)rejection[0]!["seq"] == 8 &&
        (string?)rejection[0]!["action"] == DiscoveryContract.OpenPopup &&
        (string?)rejection[0]!["reason"] == "an owned popup is already open",
        rejectedParsed.ToJsonString());
    Check("a refused command leaves the live windows untouched",
        rejectedParsed["windows"]!.AsArray().Count == 1 &&
        (string?)rejectedParsed["phase"] == DiscoveryContract.PhaseMain,
        rejectedParsed.ToJsonString());

    var exited = DiscoveryObservation.Create(9, Array.Empty<DiscoveryWindowFact>(),
        new[] { main, modal }, new[] { DiscoveryContract.Exit }, exitRequested: true);
    writer.Write(exited, force: true);
    var exitedParsed = JsonNode.Parse(File.ReadAllText(path))!.AsObject();
    Check("exit reports phase exited",
        (string?)exitedParsed["phase"] == DiscoveryContract.PhaseExited, File.ReadAllText(path));
    Check("exit reports cleanup and closed windows",
        (string?)exitedParsed["cleanup"] == "closed-all" &&
        exitedParsed["closedWindows"]!.AsArray().Count == 2, File.ReadAllText(path));

    // Command parsing.
    Check("missing command file yields no command",
        DiscoveryCommands.TryRead(directory, 0) is null, "unexpected command");

    var commandPath = Path.Combine(directory, DiscoveryContract.CommandFileName);
    File.WriteAllText(commandPath, """{"seq": 3, "action": "open-popup"}""");
    var command = DiscoveryCommands.TryRead(directory, 2);
    Check("valid command is read", command is { Action: DiscoveryContract.OpenPopup, Sequence: 3 },
        command?.ToString() ?? "null");
    Check("already applied command is ignored",
        DiscoveryCommands.TryRead(directory, 3) is null, "reapplied");
    if (OperatingSystem.IsWindows())
    {
        using var retiring = new FileStream(commandPath, FileMode.Open, FileAccess.Read,
            FileShare.Read | FileShare.Delete, 4096, FileOptions.DeleteOnClose);
        Check("a Windows command reader shares the retiring file with the publisher",
            DiscoveryCommands.TryRead(directory, 2) is { Action: DiscoveryContract.OpenPopup, Sequence: 3 },
            "reader denied a delete-sharing command handle");
    }
    Check("snapshot restore is a known action",
        Run(() => File.WriteAllText(commandPath, """{"seq": 4, "action": "snapshot-restore"}""")) &&
        DiscoveryCommands.TryRead(directory, 3) is { Action: DiscoveryContract.SnapshotRestore },
        "snapshot-restore was not accepted");
    Check("only the target fixture can add a duplicate group",
        Run(() =>
        {
            File.WriteAllText(commandPath, """{"seq": 4, "action": "add-pattern-duplicate"}""");
            File.WriteAllText(Path.Combine(directory, DiscoveryContract.DecoyCommandFileName),
                """{"seq": 4, "action": "add-pattern-duplicate"}""");
        }) && DiscoveryCommands.TryRead(directory, 3) is { Action: DiscoveryContract.AddPatternDuplicate, Sequence: 4 }
           && DiscoveryCommands.TryRead(directory, 3, decoy: true) is null, "duplicate group admitted in the wrong fixture");
    Check("unknown action is refused",
        Run(() => File.WriteAllText(commandPath, """{"seq": 4, "action": "click"}""")) &&
        DiscoveryCommands.TryRead(directory, 3) is null, "accepted unknown action");
    Check("malformed command is refused",
        Run(() => File.WriteAllText(commandPath, """{"seq": "5", "action": "exit"}""")) &&
        DiscoveryCommands.TryRead(directory, 3) is null, "accepted malformed command");
    Check("half-written command is refused",
        Run(() => File.WriteAllText(commandPath, """{"seq": 6, "action":""")) &&
        DiscoveryCommands.TryRead(directory, 3) is null, "accepted truncated command");

    var decoyPath = Path.Combine(directory, DiscoveryContract.DecoyCommandFileName);
    File.WriteAllText(decoyPath, """{"seq": 2, "action": "exit"}""");
    Check("decoy reads its own command file",
        DiscoveryCommands.TryRead(directory, 0, decoy: true) is { Sequence: 2 },
        "decoy command unread");
    Check("candidate never consumes the decoy command",
        DiscoveryCommands.TryRead(directory, 0) is null, "cross-consumed decoy command");

    var state = new DecoySceneState();
    var snapshot = state.Snapshot("333", true, false);
    Check("decoy publishes pristine counters",
        (int?)snapshot["events"]!["invoke"] == 0 && (int?)snapshot["events"]!["focus"] == 0,
        snapshot.ToJsonString());
    Check("decoy publishes pristine child counters",
        (int?)snapshot["childEvents"]!["focus"] == 0 && (int?)snapshot["childEvents"]!["mouse"] == 0,
        snapshot.ToJsonString());
    Check("decoy keeps its own automation id and marker text",
        (string?)snapshot["automationId"] == DiscoveryContract.DecoyWindowAutomationId &&
        (string?)snapshot["marker"]!["text"] == DiscoveryContract.DecoyMarkerName,
        snapshot.ToJsonString());

    // The private freshness probe: a decoy publishes the sequence it was asked for as its
    // acknowledgement, and nothing else about it moves. A consumer brackets a refused call
    // with two consecutive samples, so it can never compare a state left by an earlier
    // moment with a state left by the refusal.
    Check("a decoy starts without an acknowledged sample",
        state.SampledSequence == -1 && (long?)snapshot["sampledSeq"] == -1, snapshot.ToJsonString());
    state.AcknowledgeSample(41);
    var sampled = state.Snapshot("333", true, false);
    Check("a sample is acknowledged at the sequence it was asked for",
        state.SampledSequence == 41 && (long?)sampled["sampledSeq"] == 41 && (long?)sampled["seq"] == 41,
        sampled.ToJsonString());
    var sampledOnce = sampled.ToJsonString();
    state.AcknowledgeSample(42);
    var resampled = state.Snapshot("333", true, false);
    Check("a sample changes only the acknowledged sequence",
        (long?)resampled["seq"] == 42 && (long?)resampled["sampledSeq"] == 42 &&
        JsonNode.DeepEquals(resampled["events"], sampled["events"]) &&
        JsonNode.DeepEquals(resampled["childEvents"], sampled["childEvents"]) &&
        JsonNode.DeepEquals(resampled["marker"], sampled["marker"]) &&
        (string?)resampled["handle"] == (string?)sampled["handle"] &&
        (bool?)resampled["exitRequested"] == false,
        sampledOnce + " / " + resampled.ToJsonString());

    // sample is the decoy's own probe: the owned fixture never honours it, and neither host
    // may act on a UI action through the other's file. The exit sequence stays reserved.
    var decoyProbePath = Path.Combine(directory, DiscoveryContract.DecoyCommandFileName);
    File.WriteAllText(decoyProbePath, """{"seq": 41, "action": "sample"}""");
    Check("the decoy reads its own sample probe",
        DiscoveryCommands.TryRead(directory, 40, decoy: true) is { Action: DiscoveryContract.Sample, Sequence: 41 },
        "decoy refused to sample");
    File.WriteAllText(commandPath, """{"seq": 41, "action": "sample"}""");
    Check("the owned fixture never honours a sample",
        DiscoveryCommands.TryRead(directory, 40) is null, "the fixture accepted a sample");
    File.WriteAllText(commandPath, """{"seq": 42, "action": "focus-sample"}""");
    Check("a fresh focus sample reaches the owned fixture only",
        DiscoveryCommands.TryRead(directory, 41) is { Action: DiscoveryContract.FocusSample, Sequence: 42 } &&
        DiscoveryCommands.TryRead(directory, 42) is null, "missing or replayed focus sample");
    File.WriteAllText(decoyProbePath, """{"seq": 42, "action": "focus-sample"}""");
    Check("the decoy does not accept a focus-fixture sample",
        DiscoveryCommands.TryRead(directory, 41, decoy: true) is null, "decoy accepted a different fixture's command");
    File.WriteAllText(decoyProbePath, """{"seq": 42, "action": "open-modal"}""");
    Check("the decoy still refuses every UI action",
        DiscoveryCommands.TryRead(directory, 41, decoy: true) is null, "the decoy accepted a UI action");
    File.WriteAllText(decoyProbePath,
        $$"""{"seq": {{DiscoveryContract.ExitSequence}}, "action": "sample"}""");
    Check("the reserved exit sequence is never a sample",
        DiscoveryCommands.TryRead(directory, 41, decoy: true) is null, "the reserved exit sequence was sampled");

    // A child-scoped event must be visible on its own counter: the window counters
    // stay put, so a caller cannot pass a child focus or click off as untouched.
    state.ChildFocusCount++;
    state.ChildMouseCount++;
    var childEventful = state.Snapshot("333", true, false);
    Check("a child focus or press is not hidden behind window activation",
        (int?)childEventful["childEvents"]!["focus"] == 1 &&
        (int?)childEventful["childEvents"]!["mouse"] == 1 &&
        (int?)childEventful["events"]!["activated"] == 0 &&
        (int?)childEventful["events"]!["focus"] == 0 &&
        (int?)childEventful["events"]!["mouse"] == 0,
        childEventful.ToJsonString());
    Check("the decoy event vocabulary is stable for consumers",
        childEventful["events"]!.AsObject().Select(pair => pair.Key).ToHashSet(StringComparer.Ordinal)
            .SetEquals(new[] { "activated", "focus", "key", "mouse", "invoke" }) &&
        childEventful["childEvents"]!.AsObject().Select(pair => pair.Key).ToHashSet(StringComparer.Ordinal)
            .SetEquals(new[] { "focus", "mouse" }),
        childEventful.ToJsonString());

    Check("no window automation id collides with another role",
        new[] { "main", "modal", "popup", DiscoveryContract.RoleDecoy }
            .Select(DiscoveryContract.WindowAutomationId)
            .Distinct(StringComparer.Ordinal)
            .Count() == 4, "duplicate window automation id");
    Check("marker names are distinct per role",
        new[] { DiscoveryContract.MainMarkerName, DiscoveryContract.ModalMarkerName, DiscoveryContract.PopupMarkerName }
            .Distinct(StringComparer.Ordinal).Count() == 3, "duplicate marker name");

    // Scoped-Enter contract for AC-028-2.
    var idle = DiscoveryObservation.Create(7, new[] { main, modal }, Array.Empty<DiscoveryWindowFact>(),
        new[] { DiscoveryContract.OpenModal }, exitRequested: false);
    var idleInput = idle["input"]!;
    Check("an observation always carries the input fact",
        (string?)idleInput["trigger"] == DiscoveryInputFact.TriggerNone &&
        idleInput["openedPopup"]?.GetValue<bool>() == false &&
        idleInput["scoped"]?.GetValue<bool>() == false,
        idle.ToJsonString());

    var tracker = new DiscoveryInputTracker();
    tracker.Arm("222", Environment.ProcessId);
    Check("nothing is scoped before any key arrives",
        !tracker.Snapshot().Scoped &&
        (string?)tracker.Snapshot().ExpectedHandle == "222", Show(tracker.Snapshot()));

    var openedByStranger = tracker.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "999", 7, out var stranger);
    Check("an Enter delivered to another window is not scoped",
        !openedByStranger && !stranger.Scoped && !stranger.OpenedPopup &&
        (string?)stranger.RecipientHandle == "999", Show(stranger));
    Check("a foreign message still counts as an observed message",
        stranger.Count == 1 && (string?)stranger.Trigger == DiscoveryInputFact.TriggerWindowKey,
        Show(stranger));

    var openedByKeyUp = tracker.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageKeyUpId, DiscoveryInputFact.VirtualKeyReturn, "222", 7, out var keyUp);
    Check("only WM_KEYDOWN opens the popup",
        !openedByKeyUp && keyUp.Scoped && !keyUp.OpenedPopup && keyUp.AwaitingScopedEnter,
        Show(keyUp));

    var opened = tracker.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 7, out var scopedEnter);
    Check("the scoped Enter opens the owned popup",
        opened && scopedEnter.Scoped && scopedEnter.OpenedPopup &&
        (string?)scopedEnter.Key == "Enter" &&
        (string?)scopedEnter.Message == DiscoveryInputFact.MessageKeyDown &&
        scopedEnter.VirtualKey == DiscoveryInputFact.VirtualKeyReturn &&
        scopedEnter.AtSeq == 7 &&
        (string?)scopedEnter.RecipientHandle == (string?)scopedEnter.ExpectedHandle,
        Show(scopedEnter));

    var repeat = tracker.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageCharId, DiscoveryInputFact.VirtualKeyReturn, "222", 7, out var followup);
    Check("the follow-up WM_CHAR cannot replace the keydown that opened the popup",
        followup.MessageId == DiscoveryInputFact.MessageKeyDownId && followup.Count == scopedEnter.Count + 1,
        Show(followup));
    Check("the same Enter cannot open a second popup",
        !repeat, "reopened from one message");

    tracker.Rearm();
    var second = tracker.ReportKey(DiscoveryInputFact.CaptureAvaloniaHook,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 8, out var resecond);
    Check("after the popup closes the same modal can supply another scoped Enter",
        second && resecond.Count == 5 && resecond.AtSeq == 8 &&
        (string?)resecond.Capture == DiscoveryInputFact.CaptureAvaloniaHook,
        Show(resecond));

    // An Enter the fixture did not post is real input but is not post-enter evidence.
    Check("input that answered no post is not post-enter evidence",
        resecond.OpenedPopup && !resecond.AnswersPost && resecond.PostSeq is null,
        Show(resecond));

    // post-enter evidence belongs to one modal generation and one command sequence.
    var posted = new DiscoveryInputTracker();
    posted.Arm("222", Environment.ProcessId);
    posted.ExpectPosted(12);
    var answered = posted.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 12, out var answer);
    Check("an Enter received after the issued command answers that post",
        answered && answer.AnswersPost && answer.PostSeq == 12 &&
        (string?)answer.ExpectedHandle == "222", Show(answer));

    var early = new DiscoveryInputTracker();
    early.Arm("222", Environment.ProcessId);
    early.ExpectPosted(12);
    var earlyKey = early.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 11, out var earlyFact);
    Check("an Enter that predates the issued command is not post-enter evidence",
        earlyKey && earlyFact.OpenedPopup && !earlyFact.AnswersPost && earlyFact.PostSeq is null,
        Show(earlyFact));

    var unrelated = new DiscoveryInputTracker();
    unrelated.Arm("222", Environment.ProcessId);
    unrelated.ExpectPosted(12);
    var foreignKey = unrelated.ReportKey(DiscoveryInputFact.CaptureWpfHook,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "999", 12, out var foreignFact);
    Check("an Enter to another window never answers the post",
        !foreignKey && !foreignFact.AnswersPost && !foreignFact.OpenedPopup, Show(foreignFact));

    // A new modal is a new generation: the previous modal's latch and expectation die with it.
    var generations = new DiscoveryInputTracker();
    generations.Arm("222", Environment.ProcessId);
    generations.ReportKey(DiscoveryInputFact.CaptureWinFormsWndProc,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 4, out _);
    Check("the first modal earned its popup", generations.EverOpenedPopup, "the latch never opened");
    generations.Arm("333", Environment.ProcessId);
    Check("a new modal generation starts without the previous latch",
        !generations.EverOpenedPopup &&
        (string?)generations.Snapshot().ExpectedHandle == "333" &&
        !generations.Snapshot().OpenedPopup,
        Show(generations.Snapshot()));
    var staleModal = generations.ReportKey(DiscoveryInputFact.CaptureWinFormsWndProc,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 5, out var staleFact);
    Check("the closed modal can no longer supply a scoped Enter",
        !staleModal && !staleFact.Scoped && !staleFact.OpenedPopup &&
        staleFact.Generation == generations.Snapshot().Generation, Show(staleFact));
    var newModal = generations.ReportKey(DiscoveryInputFact.CaptureWinFormsWndProc,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "333", 6, out var newFact);
    Check("the current modal supplies its own scoped Enter",
        newModal && newFact.Scoped && newFact.OpenedPopup &&
        (string?)newFact.ExpectedHandle == "333", Show(newFact));

    var disarmed = new DiscoveryInputTracker();
    disarmed.Arm("222", Environment.ProcessId);
    disarmed.Disarm();
    var afterDisarm = disarmed.ReportKey(DiscoveryInputFact.CaptureWinFormsWndProc,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 7, out var disarmedFact);
    Check("a disarmed modal is no scoped target even for its own HWND",
        !afterDisarm && !disarmedFact.Scoped && !disarmedFact.OpenedPopup, Show(disarmedFact));

    // A handle recorded in another process is not this fixture's modal, even when the
    // number matches: ownership of the armed window is part of the scoped expectation.
    var foreignOwner = new DiscoveryInputTracker();
    foreignOwner.Arm("222", Environment.ProcessId + 1);
    var foreignOwnerKey = foreignOwner.ReportKey(DiscoveryInputFact.CaptureWinFormsWndProc,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, "222", 8, out var foreignOwnerFact);
    Check("a modal owned by another process is never scoped",
        !foreignOwnerKey && !foreignOwnerFact.Scoped && !foreignOwnerFact.OpenedPopup &&
        foreignOwnerFact.ExpectedPid != Environment.ProcessId, Show(foreignOwnerFact));

    var withInput = DiscoveryObservation.Create(11, new[] { main, modal, new DiscoveryWindowFact(
            "popup", DiscoveryContract.PopupTitle, "333", true, "111", null, DiscoveryContract.PopupMarkerName) },
        Array.Empty<DiscoveryWindowFact>(), new[] { DiscoveryContract.OpenModal },
        exitRequested: false, input: resecond);
    var inputParsed = withInput["input"]!;
    Check("the observation publishes the scoped input with its capture point",
        inputParsed["scoped"]?.GetValue<bool>() == true &&
        inputParsed["openedPopup"]?.GetValue<bool>() == true &&
        (string?)inputParsed["capture"] == DiscoveryInputFact.CaptureAvaloniaHook &&
        (string?)inputParsed["message"] == DiscoveryInputFact.MessageKeyDown,
        withInput.ToJsonString());
    Check("the scoped Enter and the popup it opened agree",
        (string?)withInput["phase"] == DiscoveryContract.PhasePopup &&
        inputParsed["count"]!.GetValue<int>() > 0,
        withInput.ToJsonString());

    // post-enter: the fixture posts the key itself, and only to a modal it still owns.
    File.WriteAllText(commandPath, """{"seq": 12, "action": "post-enter"}""");
    Check("post-enter is a known command",
        DiscoveryCommands.TryRead(directory, 11) is { Action: DiscoveryContract.PostEnter, Sequence: 12 },
        "post-enter was rejected as unknown");

    DiscoveryPostResult TryEnter(string? current, string expected)
    {
        var armed = new DiscoveryInputTracker();
        armed.Arm(expected, Environment.ProcessId);
        return DiscoveryScopedInput.PostEnter(armed, current, 12);
    }
    var noModal = TryEnter(null, "222");
    Check("post-enter refuses without a live modal",
        !noModal.Dispatched && noModal.Reason == "no live modal handle",
        noModal.ToJson().ToJsonString());

    var wrongModal = TryEnter("333", "222");
    Check("post-enter refuses a handle that is not the armed modal",
        !wrongModal.Dispatched && wrongModal.Reason is "the live modal is not the armed scoped target" &&
        (string?)wrongModal.RecipientHandle == "333" && (string?)wrongModal.ExpectedHandle == "222",
        wrongModal.ToJson().ToJsonString());

    // The identity probe needs user32, which exists on Windows alone: elsewhere the
    // call must refuse through the platform branch instead of failing to load it.
    if (OperatingSystem.IsWindows())
    {
        var deadWindow = TryEnter("2147483632", "2147483632");
        Check("post-enter refuses a handle that is not a window",
            !deadWindow.Dispatched && deadWindow.Reason == "the modal handle is no longer a window",
            deadWindow.ToJson().ToJsonString());
    }
    else
    {
        var foreignPlatform = TryEnter("333", "333");
        Check("post-enter refuses a handle it cannot verify off Windows",
            !foreignPlatform.Dispatched && foreignPlatform.Reason == "window identity is unavailable on this platform",
            foreignPlatform.ToJson().ToJsonString());
    }

    var refusedPost = DiscoveryObservation.Create(12, new[] { main, modal },
        Array.Empty<DiscoveryWindowFact>(), new[] { DiscoveryContract.PostEnter },
        exitRequested: false, rejections: new[] { new DiscoveryRejection(12, DiscoveryContract.PostEnter,
            wrongModal.Reason ?? string.Empty) }, post: wrongModal);
    Check("a refused post is published with its raw identity and the reason",
        refusedPost["post"]!["dispatched"]?.GetValue<bool>() == false &&
        (string?)refusedPost["post"]!["reason"] == "the live modal is not the armed scoped target" &&
        (string?)refusedPost["rejections"]![0]!["action"] == DiscoveryContract.PostEnter &&
        (string?)refusedPost["phase"] == DiscoveryContract.PhaseModal,
        refusedPost.ToJsonString());
    Check("a refused post opens nothing",
        refusedPost["windows"]!.AsArray().Count == 2 &&
        refusedPost["input"]!["openedPopup"]?.GetValue<bool>() == false,
        refusedPost.ToJsonString());

    // The refusal is the answer for its own sequence: a stale success cannot survive it.
    var staleAfterRefusal = DiscoveryObservation.Create(13, new[] { main, modal },
        Array.Empty<DiscoveryWindowFact>(), new[] { DiscoveryContract.PostEnter },
        exitRequested: false, rejections: new[] { new DiscoveryRejection(13, DiscoveryContract.PostEnter,
            "no live modal to receive the scoped Enter") }, post: null);
    Check("a refusal publishes no earlier post as its own evidence",
        staleAfterRefusal["post"] is null &&
        (string?)staleAfterRefusal["rejections"]![0]!["reason"] == "no live modal to receive the scoped Enter",
        staleAfterRefusal.ToJsonString());

    // An exhausted write must be observable: the stale file must not read as the outcome.
    // A directory at the target path cannot be replaced by a file, so every rename fails.
    Directory.CreateDirectory(Path.Combine(directory, "blocked-observation.json"));
    var blockedWriter = new DiscoveryObservationWriter(directory, "blocked-observation.json");
    var blockedWrite = blockedWriter.Write(DiscoveryObservation.Create(14, new[] { main },
        Array.Empty<DiscoveryWindowFact>(), Array.Empty<string>(), exitRequested: false), force: true);
    Check("an exhausted observation write reports failure instead of a stale final state",
        !blockedWrite && blockedWriter.LastFailure is { Length: > 0 } &&
        Directory.Exists(blockedWriter.Path),
        blockedWriter.LastFailure ?? "no failure was reported");
    var failureRecord = blockedWriter.Path + ".failed.json";
    Check("an exhausted write leaves the pending observation beside the target",
        File.Exists(failureRecord) &&
        (bool?)JsonNode.Parse(File.ReadAllText(failureRecord))!["failedObservation"] == true &&
        (string?)JsonNode.Parse(File.ReadAllText(failureRecord))!["target"] == blockedWriter.Path &&
        JsonNode.Parse(File.ReadAllText(failureRecord))!["pendingObservation"]!["seq"]?.GetValue<long>() == 14,
        File.Exists(failureRecord) ? File.ReadAllText(failureRecord) : "no failure record");


    // A blocked writer that later finds its target free must recover: the pending record of
    // the exhausted write describes a moment that has passed, so it may not outlive it.
    Directory.Delete(blockedWriter.Path);
    var recoveredWrite = blockedWriter.Write(DiscoveryObservation.Create(16, new[] { main },
        Array.Empty<DiscoveryWindowFact>(), Array.Empty<string>(), exitRequested: false), force: true);
    Check("a writer recovers once its target is publishable again",
        recoveredWrite && blockedWriter.LastFailure is null &&
        JsonNode.Parse(File.ReadAllText(blockedWriter.Path))!["seq"]?.GetValue<long>() == 16,
        blockedWriter.LastFailure ?? "the recovered write did not land");
    Check("a recovered write clears the pending failure record",
        !File.Exists(failureRecord), File.Exists(failureRecord) ? File.ReadAllText(failureRecord) : "gone");

    var postedShape = new DiscoveryPostResult(true, null, "222", "222", Environment.ProcessId,
        DiscoveryInputFact.MessageKeyDownId, DiscoveryInputFact.VirtualKeyReturn, 0x001C0001);
    Check("a posted Enter reports recipient pid and the exact message",
        postedShape.ToJson()["dispatched"]?.GetValue<bool>() == true &&
        (int?)postedShape.ToJson()["recipientPid"] == Environment.ProcessId &&
        (int?)postedShape.ToJson()["messageId"] == DiscoveryInputFact.MessageKeyDownId &&
        (int?)postedShape.ToJson()["virtualKey"] == DiscoveryInputFact.VirtualKeyReturn,
        postedShape.ToJson().ToJsonString());

    var fresh = new DiscoveryInputTracker();
    fresh.Arm("222", Environment.ProcessId);
    Check("a fresh fixture has not earned a reopen yet",
        !fresh.EverOpenedPopup, "the reopen latch started open");
    Check("open-popup is a reopen, so the latch is what gates it",
        !fresh.EverOpenedPopup && tracker.EverOpenedPopup,
        $"{fresh.EverOpenedPopup} / {tracker.EverOpenedPopup}");
}
finally
{
    try { Directory.Delete(directory, recursive: true); } catch (IOException) { }
}

Console.WriteLine(failures == 0 ? "ALL CHECKS PASSED" : $"{failures} CHECK(S) FAILED");
return failures == 0 ? 0 : 1;

static bool Run(Action action)
{
    action();
    return true;
}

static string Show(DiscoveryInputFact fact) => fact.ToJson().ToJsonString();
