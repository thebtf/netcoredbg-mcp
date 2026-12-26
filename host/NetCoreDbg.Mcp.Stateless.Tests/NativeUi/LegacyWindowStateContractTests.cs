using System.Buffers.Binary;
using System.IO.Pipes;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class LegacyWindowStateContractTests
{
    private static readonly Type Client = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless")).GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeBridgeClient", true)!;
    private static JsonObject Window(int id) => new() { ["hwnd"] = "31", ["runtimeId"] = new JsonArray(id) };

    [Theory]
    [InlineData("ui_maximize_window", "{\"maximized\":false,\"reason\":\"window busy\",\"window_title\":\"A\"}", true)]
    [InlineData("ui_maximize_window", "{\"maximized\":false,\"window_title\":\"A\"}", false)]
    [InlineData("ui_minimize_window", "{\"restored\":true,\"window_title\":\"A\"}", false)]
    [InlineData("ui_restore_window", "{\"restored\":true,\"window_title\":\"B\"}", true)]
    [InlineData("ui_restore_window", "{\"restored\":true}", false)]
    public void OnlyTheRequestedOutcomeCanBeReturned(string name, string body, bool expected) =>
        Assert.Equal(expected, (bool)Client.GetMethod("IsWindowStateReply", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [name, JsonNode.Parse(body)])!);

    [Theory]
    [InlineData("ui_move_window", "{\"moved\":true,\"x\":-70,\"y\":23,\"window_title\":\"B\"}", true)]
    [InlineData("ui_move_window", "{\"moved\":true,\"x\":70,\"y\":23,\"window_title\":\"B\"}", false)]
    [InlineData("ui_move_window", "{\"moved\":false,\"reason\":\"window is not movable\",\"window_title\":\"B\"}", true)]
    [InlineData("ui_close_window", "{\"closed\":true,\"window_title\":\"B\"}", true)]
    [InlineData("ui_close_window", "{\"closed\":false,\"window_title\":\"B\"}", false)]
    [InlineData("ui_resize_window", "{\"resized\":true,\"width\":-70,\"height\":23,\"window_title\":\"B\"}", false)]
    public void ConfirmationMustDescribeTheRequestedOperationAndCoordinates(string name, string body, bool expected)
    {
        var req = new JsonObject { ["tool"] = name, ["first"] = -70, ["second"] = 23 };
        Assert.Equal(expected, (bool)Client.GetMethod("IsCommittedWindowReply", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [req, Window(7), JsonNode.Parse(body)])!);
    }

    [Theory]
    [InlineData(true, "{\"scrolled\":true,\"direction\":\"down\",\"amount\":3}", true)]
    [InlineData(false, "{\"scrolled\":true,\"direction\":\"down\",\"amount\":3}", false)]
    [InlineData(true, "{\"scrolled\":true,\"direction\":\"right\",\"amount\":3}", false)]
    [InlineData(true, "{\"scrolled\":true,\"direction\":\"down\",\"amount\":2}", false)]
    [InlineData(true, "{\"scrolled\":false,\"direction\":\"down\",\"amount\":3}", false)]
    public void ScrollReceiptMustMatchThePinnedWindowAndRequestedMovement(bool sameRoot, string body, bool expected)
    {
        var request = new JsonObject
        {
            ["tool"] = "ui_scroll",
            ["selectedWindow"] = Window(7),
            ["scrollSelector"] = new JsonObject { ["automation_id"] = "list", ["direction"] = "down", ["amount"] = 3 }
        };
        Assert.Equal(expected, (bool)Client.GetMethod("IsCommittedWindowReply", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [request, Window(sameRoot ? 7 : 9), JsonNode.Parse(body)])!);
    }

    [Theory]
    [InlineData("{\"automation_id\":\"list\"}", "down", 3L)]
    [InlineData("{\"automation_id\":\"list\",\"direction\":\"left\",\"amount\":2e0}", "left", 2L)]
    [InlineData("{\"automation_id\":\"list\",\"amount\":2.1}", null, 0L)]
    [InlineData("{\"automation_id\":\"list\",\"direction\":\"diagonal\"}", null, 0L)]
    [InlineData("{\"automation_id\":\"list\",\"hwnd\":31}", null, 0L)]
    [InlineData("{\"direction\":\"down\"}", null, 0L)]
    public void ScrollWithoutOptionsMeansThreePagesDownAndNeverAcceptsForeignTargetOverrides(string body, string? direction, long amount)
    {
        var method = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeProviderScroll", true)!
            .GetMethod("TryReadArguments", BindingFlags.NonPublic | BindingFlags.Static)!;
        object?[] parameters = [JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(body), null];
        Assert.Equal(direction is not null, (bool)method.Invoke(null, parameters)!);
        if (direction is null) return;
        var normalized = Assert.IsType<JsonObject>(parameters[1]);
        Assert.Equal(direction, (string?)normalized["direction"]);
        Assert.Equal(amount, (long?)normalized["amount"]);
    }

    [Theory]
    [InlineData(false, "{}", "At least one search criterion must be provided")]
    [InlineData(false, "{\"xpath\":\"//Edit\"}", "At least one search criterion must be provided")]
    [InlineData(false, "{\"root_id\":\"Root\",\"xpath\":\"//Edit\"}", "cannot confirm the requested XPath")]
    [InlineData(true, "{\"automation_id\":\"one\",\"xpath\":\"//Button\"}", "cannot confirm the requested XPath")]
    [InlineData(true, "{\"control_type\":\"Edit\"}", "requires an AutomationId or name")]
    [InlineData(true, "{\"automation_id\":\"one\",\"xpath\":\"//*[@AutomationId='one']\"}", null)]
    [InlineData(false, "{\"automation_id\":\"one\",\"xpath\":\"//*[@Name='first']\"}", null)]
    [InlineData(true, "{\"xpath\":\"//*[@AutomationId='one']\"}", "cannot confirm the requested XPath")]
    [InlineData(true, "{}", null)]
    [InlineData(false, "{\"root_id\":\"Root\"}", null)]
    public void UnsupportedSelectorCannotBecomeAWindowFocus(bool primary, string selector, string? expected)
    {
        var method = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeControlFocus", true)!
            .GetMethod("SelectorRefusal", BindingFlags.Static | BindingFlags.NonPublic)!;
        var result = (string?)method.Invoke(null, [JsonNode.Parse(selector), primary]);
        if (expected is null) Assert.Null(result); else Assert.Contains(expected, result);
    }

    [Theory]
    [InlineData(true, "{}", "{\"focused\":true,\"method\":\"Window.Focus\"}", true)]
    [InlineData(true, "{\"automation_id\":\"one\"}", "{\"focused\":true,\"method\":\"Window.Focus\"}", false)]
    [InlineData(true, "{\"automation_id\":\"one\"}", "{\"focused\":true,\"method\":\"UIA.Focus\",\"automationId\":\"two\",\"name\":null}", false)]
    [InlineData(false, "{\"root_id\":\"one\"}", "{\"focused\":true,\"method\":\"UIA.Focus\"}", true)]
    [InlineData(false, "{\"root_id\":\"one\"}", "{\"focused\":true,\"method\":\"pywinauto\"}", false)]
    public void WindowFocusIsNotControlFocusAndPublicLabelsAreNotExecutionEvidence(bool primary, string selector, string data, bool admitted)
    {
        var request = new JsonObject { ["tool"] = "ui_set_focus", ["primary"] = primary, ["focusSelector"] = JsonNode.Parse(selector) };
        Assert.Equal(admitted, (bool)Client.GetMethod("IsCommittedWindowReply", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [request, Window(7), JsonNode.Parse(data)])!);
    }

    [Theory]
    [InlineData(true, true, false, 1, 1)]
    [InlineData(true, false, true, 1, 0)]
    [InlineData(false, true, true, 0, 0)]
    public void ForegroundRefusalNeverRetriesAndRevocationPreventsDispatch(bool start, bool retained, bool api, int expectedRestore, int expectedCalls)
    {
        var count = 0; var restores = 0; var checks = 0;
        Func<bool> current = () => ++checks == 1 ? start : retained;
        Action restore = () => restores++;
        Func<bool> front = () => { count++; return api; };
        var method = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeForeground", true)!.GetMethod("Request", BindingFlags.NonPublic | BindingFlags.Static)!;
        var actual = (bool?)method.Invoke(null, [current, restore, front]);
        Assert.Equal(expectedRestore, restores); Assert.Equal(expectedCalls, count);
        Assert.Equal(expectedCalls == 1 ? api : (bool?)null, actual);
    }

    [Theory]
    [InlineData(8, 58L, 8, false, false, false)]
    [InlineData(8, 58L, 8, true, false, false)]
    [InlineData(8, 32L, 8, false, true, true)]
    [InlineData(8, null, null, true, null, false)]
    [InlineData(null, 32L, 8, true, null, false)]
    public void ForegroundApiReturnDoesNotProveWhichWindowIsNowInFront(int? observed, long? front, int? owner, bool api, bool? matches, bool activated)
    {
        var t = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeForeground", true)!;
        var result = (JsonObject)t.GetMethod("Project", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [32L, 8, observed, front, owner, true, api, true])!;
        Assert.Equal(activated, (bool?)result["activated"]); Assert.Equal(matches, (bool?)result["foreground_matches_target"]);
        Assert.Equal((bool?)api, (bool?)result["activation_api_result"]);
        var req = new JsonObject { ["hwnd"] = 32L, ["processId"] = 8 };
        var verify = t.GetMethod("IsReport", BindingFlags.NonPublic | BindingFlags.Static)!;
        Assert.True((bool)verify.Invoke(null, [req, result])!);
        result["target"]!["hwnd"] = 58L;
        Assert.False((bool)verify.Invoke(null, [req, result])!);
    }

    [Theory]
    [InlineData("restored", "restored", 1)]
    [InlineData("destination_changed", "destination_changed", 0)]
    [InlineData("foreign_foreground", "foreign_foreground", 0)]
    [InlineData("source_changed", "source_changed", 0)]
    [InlineData("foreign_preempted", "source_changed", 0)]
    [InlineData("revoked", "revoked", 0)]
    [InlineData("not_yet_admitted", null, 0)]
    [InlineData("already_original", null, 0)]
    [InlineData("unchanged_after_dispatch", null, 1)]
    public void StealthRestore_RequiresOriginalDestinationAndExactLiveLaunchSource(string scenario, string? reason, int expectedDispatches)
    {
        (long, int, uint, long) original = (41, 9, 23, 600);
        (long, int, uint, long) debuggee = (42, 10, 24, 601);
        (long, int, uint, long) foreign = (43, 11, 25, 602);
        var samples = 0;
        var currentChecks = 0;
        var destinationChecks = 0;
        var dispatches = 0;
        Func<bool> isCurrent = () => ++currentChecks == 1 || scenario != "revoked";
        Func<bool> originalCurrent = () => ++destinationChecks == 1 || scenario != "destination_changed";
        Func<(long, int, uint, long)> foreground = () => ++samples switch
        {
            1 when scenario == "foreign_foreground" => foreign,
            1 when scenario == "already_original" => original,
            2 when scenario == "source_changed" => (42, 10, 24, 999),
            2 when scenario == "foreign_preempted" => foreign,
            3 when scenario == "restored" => original,
            _ => debuggee,
        };
        Action restore = () => dispatches++;
        var method = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeForeground", true)!
            .GetMethod("RestoreStep", BindingFlags.Static | BindingFlags.NonPublic)!;
        var admitted = scenario != "not_yet_admitted";
        var actual = ((string? Reason, bool Dispatched, (long, int, uint, long) Foreground))method.Invoke(null,
            [original, admitted ? 10 : 0, admitted ? 601L : 0L, isCurrent, originalCurrent, foreground, restore])!;

        Assert.Equal(reason, actual.Reason);
        Assert.Equal(expectedDispatches, dispatches);
        Assert.Equal(expectedDispatches != 0, actual.Dispatched);
    }

    [Theory]
    [InlineData(false, "restored")]
    [InlineData(true, "foreign_foreground")]
    public async Task StealthRestore_ConfirmedSplashDoesNotConsumeMainWindowAdmission(bool interveningForeign, string terminal)
    {
        var foregroundType = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeForeground", true)!;
        const BindingFlags methods = BindingFlags.Static | BindingFlags.NonPublic;
        var restoreStep = foregroundType.GetMethod("RestoreStep", methods)!;
        (long, int, uint, long) original = (41, 9, 23, 600);
        (long, int, uint, long) splash = (42, 10, 24, 601);
        (long, int, uint, long) main = (43, 10, 24, 601);
        (long, int, uint, long) foreign = (44, 11, 25, 602);
        var dispatches = new List<(long, int, uint, long)>();
        var samples = new Queue<(long, int, uint, long)>([splash, original, interveningForeign ? foreign : main]);
        var lastSample = -1;
        Func<int, CancellationToken, Task> wait = (scheduled, _) =>
        {
            Assert.InRange(scheduled, lastSample + 1, 5250);
            lastSample = scheduled;
            return Task.CompletedTask;
        };
        Func<string?> observe = () =>
        {
            var front = samples.TryDequeue(out var next) ? next : original;
            Func<bool> current = () => true;
            Func<(long, int, uint, long)> read = () => front;
            Action restore = () => { dispatches.Add(front); front = original; };
            var sample = ((string? Reason, bool Dispatched, (long, int, uint, long) Foreground))restoreStep.Invoke(null,
                [original, 10, 601L, current, current, read, restore])!;
            return sample.Reason;
        };

        var run = (Task<string?>)foregroundType.GetMethod("RunLaunchRestoreScheduleAsync", methods)!
            .Invoke(null, [wait, observe, CancellationToken.None])!;

        Assert.Equal(terminal, await run);
        Assert.Equal(interveningForeign ? 250 : 5250, lastSample);
        Assert.Equal(interveningForeign ? new[] { splash } : new[] { splash, main }, dispatches.ToArray());
    }

    [Fact]
    public async Task StealthRestore_RevocationDuringDelayDoesNotSampleAgain()
    {
        var foregroundType = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeForeground", true)!;
        using var stop = new CancellationTokenSource();
        var awaitingRetry = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var dispatches = 0;
        Func<string?> sample = () => { dispatches++; return "restored"; };
        Func<int, CancellationToken, Task> wait = async (milliseconds, token) =>
        {
            if (milliseconds == 0) return;
            awaitingRetry.SetResult(true);
            await Task.Delay(Timeout.InfiniteTimeSpan, token);
        };
        var schedule = (Task<string?>)foregroundType.GetMethod("RunLaunchRestoreScheduleAsync", BindingFlags.Static | BindingFlags.NonPublic)!
            .Invoke(null, [wait, sample, stop.Token])!;

        var timeout = TimeSpan.FromSeconds(5);
        await awaitingRetry.Task.WaitAsync(timeout);
        stop.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => schedule.WaitAsync(timeout));
        Assert.Equal(1, dispatches);
    }

    private sealed class WindowsPipeTheoryAttribute : TheoryAttribute
    {
        public WindowsPipeTheoryAttribute() { if (!OperatingSystem.IsWindows()) Skip = "Requires Windows named-pipe peer identity."; }
    }

    [Theory]
    [InlineData(null, true, 7, true)]
    [InlineData("", true, 8, false)]
    [InlineData(null, false, 7, false)]
    [InlineData("abc", false, 8, true)]
    [InlineData("abc", true, 7, false)]
    public void UntitledCommitCanOnlyUseTheCapturedRuntimeIdentity(string? title, bool pinned, int preparedId, bool expected)
    {
        var method = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeSession", true)!
            .GetMethod("MatchesWindowStateRequest", BindingFlags.Static | BindingFlags.NonPublic)!;
        var request = new JsonObject { ["windowTitle"] = title, ["selectedWindow"] = pinned ? Window(7) : null };
        Assert.Equal(expected, (bool)method.Invoke(null, [request, Window(preparedId)])!);
    }

    [Theory]
    [InlineData(101, 101, true, false)]
    [InlineData(101, 202, false, false)]
    [InlineData(202, 202, true, true)]
    [InlineData(202, 303, false, false)]
    [InlineData(null, 202, true, true)]
    public void PhysicalClick_ActivatesOnlyFromTheStealthRestorationSource(int? pinned, int observed, bool admitted, bool activates)
    {
        var type = Client.Assembly.GetType("FlaUIBridge.Commands.OwnedPointerInput", true)!;
        var prepare = type.GetMethod("PrepareForeground", BindingFlags.Static | BindingFlags.NonPublic)!
            .CreateDelegate<Func<nint, nint?, Func<bool>, Func<nint>, Func<nint, bool>, Func<bool>?, bool>>();
        List<nint> activations = [];

        var result = prepare(101, pinned is int hwnd ? (nint)hwnd : null, () => true, () => observed, previous =>
        {
            activations.Add(previous);
            return true;
        }, null);

        Assert.Equal(admitted, result);
        if (activates)
            Assert.Equal((nint)observed, Assert.Single(activations));
        else
            Assert.Empty(activations);
    }

    [Theory]
    [InlineData(true, 101, 101, true, true, false)]
    [InlineData(true, 202, 202, true, true, true)]
    [InlineData(true, 202, 202, false, false, false)]
    [InlineData(true, 303, 303, true, false, false)]
    [InlineData(true, 101, 202, true, false, false)]
    [InlineData(true, 202, 101, true, false, false)]
    [InlineData(true, 202, 303, true, false, false)]
    [InlineData(false, 101, 101, true, false, false)]
    public void PhysicalClick_RestoredForegroundIsAdmittedAfterRecipientValidation(
        bool validRecipient, int afterValidation, int afterSnapshot, bool restoredCurrent, bool admitted, bool activates)
    {
        var type = Client.Assembly.GetType("FlaUIBridge.Commands.OwnedPointerInput", true)!;
        var prepare = type.GetMethod("PrepareForeground", BindingFlags.Static | BindingFlags.NonPublic)!
            .CreateDelegate<Func<nint, nint?, Func<bool>, Func<nint>, Func<nint, bool>, Func<bool>?, bool>>();
        const nint target = 101;
        const nint previous = 202;
        nint foreground = previous;
        List<nint> activations = [];

        var result = prepare(target, null, () =>
        {
            foreground = afterValidation;
            return validRecipient && (foreground == target || foreground == previous);
        }, () => foreground, source =>
        {
            activations.Add(source);
            return true;
        }, () =>
        {
            foreground = afterSnapshot;
            return restoredCurrent && (foreground == target || foreground == previous);
        });

        Assert.Equal(admitted, result);
        if (activates)
            Assert.Equal(previous, Assert.Single(activations));
        else
            Assert.Empty(activations);
    }

    [Theory]
    [InlineData(2U, false, 2U, true, "failed", 0, 0)]
    [InlineData(2U, true, 0U, true, "failed", 1, 0)]
    [InlineData(2U, true, 2U, true, "complete", 1, 0)]
    [InlineData(2U, true, 1U, true, "unknown", 1, 1)]
    [InlineData(2U, true, 1U, false, "unknown", 1, 1)]
    [InlineData(4U, false, 4U, true, "failed", 0, 0)]
    [InlineData(4U, true, 0U, true, "failed", 1, 0)]
    [InlineData(4U, true, 1U, true, "unknown", 1, 1)]
    [InlineData(4U, true, 2U, true, "unknown", 1, 0)]
    [InlineData(4U, true, 3U, true, "unknown", 1, 1)]
    [InlineData(4U, true, 3U, false, "unknown", 1, 1)]
    [InlineData(4U, true, 4U, true, "complete", 1, 0)]
    public void PhysicalClick_OnlyAcceptedDownOwnsASingleRelease(uint size, bool admit, uint accepted, bool released, string outcome, int batches, int releases)
    {
        var type = Client.Assembly.GetType("FlaUIBridge.Commands.OwnedPointerInput", true)!;
        var expected = JsonNode.Parse(size == 2 ? """{"clicked":true,"position":{"x":-2048,"y":56}}""" :
            """{"double_clicked":true,"method":"element_search"}""")!.AsObject();
        Func<JsonObject> complete = () => expected;
        var submitted = 0;
        var releaseAttempts = 0;
        Func<bool> valid = () => admit;
        Func<uint> submit = () => { submitted++; return accepted; };
        Func<bool> release = () => { releaseAttempts++; return released; };
        var result = (JsonObject)type.GetMethod("Dispatch", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [size, valid, submit, release, complete])!;
        Assert.Equal(batches, submitted);
        Assert.Equal(releases, releaseAttempts);
        Assert.Equal(outcome, (string?)result["status"]);
        if (outcome == "complete")
            Assert.True(JsonNode.DeepEquals(expected, result["data"]));
        else
            Assert.Null(result["data"]);
        if (releases > 0) Assert.Equal(released, (bool?)result["releaseAccepted"]);
    }

    [Theory]
    [InlineData("none", true)]
    [InlineData("wrong-runtime-id", false)]
    [InlineData("wrong-position", false)]
    [InlineData("wrong-gesture", false)]
    public void PhysicalClick_CachedGestureRequiresTheOriginalPreparedElementAndPoint(string altered, bool expected)
    {
        var type = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativePhysicalClick", true)!;
        var request = JsonNode.Parse("""{"tool":"ui_right_click","gestureSelector":{"selector":{"automation_id":"Original"},"cache":{"runtimeId":[1,7],"left":-2083,"top":140,"right":-2078,"bottom":164}}}""");
        var ready = JsonNode.Parse("""{"physicalGesture":{"tool":"ui_right_click","receiver":333,"x":-2081,"y":152,"elementRuntimeId":[1,7]}}""")!.AsObject();
        switch (altered)
        {
            case "wrong-runtime-id": ready["physicalGesture"]!["elementRuntimeId"]![1] = 8; break;
            case "wrong-position": ready["physicalGesture"]!["x"] = -2080; break;
            case "wrong-gesture": ready["physicalGesture"]!["tool"] = "ui_double_click"; break;
        }
        Assert.Equal(expected, (bool)type.GetMethod("MatchesPrepared", BindingFlags.Static | BindingFlags.NonPublic)!
            .Invoke(null, [request, ready])!);
    }

    [WindowsPipeTheory]
    [InlineData("wrong-point")]
    [InlineData("wrong-root")]
    [InlineData("nonprimary")]
    [InlineData("stale-before-restore")]
    [InlineData("stale-after-restore")]
    [InlineData("wrong-final-root")]
    [InlineData("wrong-final-point")]
    [InlineData("cancel-before-click")]
    [InlineData("restore-reply-lost")]
    [InlineData("click-reply-lost")]
    [InlineData("foreground-unconfirmed")]
    [InlineData("complete")]
    public async Task PhysicalClick_MinimizedRestoreAndClickRequireIndependentPermission(string scenario)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance,
            null, [key, TimeSpan.FromSeconds(4)], null)!;
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        using var canceled = CancellationTokenSource.CreateLinkedTokenSource(deadline.Token);
        var click = new JsonObject { ["x"] = -300, ["y"] = 29, ["stealth"] = true };
        var request = new JsonObject { ["tool"] = "ui_click_at", ["primary"] = scenario != "nonprimary",
            ["operation"] = "prepare_window_state", ["selectedWindow"] = Window(7), ["physicalClick"] = click.DeepClone() };
        var admissions = 0;
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (_, _) =>
        {
            if (++admissions == 1) return Task.FromResult(scenario != "stale-before-restore");
            if (scenario == "cancel-before-click") canceled.Cancel();
            return Task.FromResult(scenario != "stale-after-restore");
        };
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["minimized-click-nonce", request, authorize, helper, canceled.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var frame = await ReadFrameAsync(server, deadline.Token);
        var prepare = new JsonObject { ["status"] = "click_restore_required", ["window"] = Window(scenario == "wrong-root" ? 8 : 7),
            ["physicalClick"] = click.DeepClone() };
        if (scenario == "wrong-point") prepare["physicalClick"]!["x"] = 300;
        await SendFrameAsync(server, frame, prepare, deadline.Token);
        if (scenario is "wrong-point" or "wrong-root" or "nonprimary" or "stale-before-restore")
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            Assert.Equal(scenario == "stale-before-restore" ? 1 : 0, admissions);
            Assert.DoesNotContain("may already", (string?)(await exchange)["message"]);
            return;
        }
        var restore = await ReadFrameAsync(server, deadline.Token);
        Assert.True(JsonNode.DeepEquals(restore["request"], new JsonObject { ["operation"] = "prepare_click_restore",
            ["window"] = Window(7), ["physicalClick"] = click.DeepClone() }));
        if (scenario != "restore-reply-lost")
        {
            var ready = new JsonObject { ["status"] = "ready",
                ["window"] = Window(scenario == "wrong-final-root" ? 8 : 7), ["physicalClick"] = click.DeepClone() };
            if (scenario == "wrong-final-point") ready["physicalClick"]!["x"] = 300;
            await SendFrameAsync(server, frame, ready, deadline.Token);
            if (scenario is "stale-after-restore" or "wrong-final-root" or "wrong-final-point" or "cancel-before-click")
                Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            else
            {
                var commit = await ReadFrameAsync(server, deadline.Token);
                Assert.True(JsonNode.DeepEquals(commit["request"], new JsonObject { ["operation"] = "commit_window_state",
                    ["window"] = Window(7), ["physicalClick"] = click.DeepClone() }));
                if (scenario is "complete" or "foreground-unconfirmed")
                {
                    var result = scenario == "complete"
                        ? (JsonObject)JsonNode.Parse("""{"status":"complete","data":{"clicked":true,"position":{"x":-300,"y":29}}}""")!
                        : new JsonObject { ["status"] = "unknown", ["message"] = "The click was submitted, but return to the prior foreground was not confirmed; do not automatically retry." };
                    await SendFrameAsync(server, commit, result, deadline.Token);
                    Assert.True(JsonNode.DeepEquals(result, await exchange));
                    return;
                }
            }
        }
        server.Dispose();
        var reply = await exchange;
        Assert.Equal(scenario is "restore-reply-lost" or "wrong-final-root" or "wrong-final-point" ? 1 : 2, admissions);
        var message = (string?)reply["message"];
        Assert.Contains("may already have been restored", message);
        if (scenario == "click-reply-lost")
        {
            Assert.Equal("unknown", (string?)reply["status"]);
            Assert.Contains("click outcome is unknown", message);
        }
        else
        {
            Assert.Equal("failed", (string?)reply["status"]);
            Assert.Contains("No click was authorized", message);
        }
        Assert.Contains("do not automatically retry", message, StringComparison.OrdinalIgnoreCase);
    }

    [WindowsPipeTheory]
    [InlineData("altered-point")]
    [InlineData("altered-mark")]
    [InlineData("missing-mark")]
    [InlineData("coordinate-with-mark")]
    [InlineData("annotation-without-mark")]
    [InlineData("cancel-before-commit")]
    [InlineData("no-reply-after-commit")]
    [InlineData("annotation-no-reply-after-commit")]
    [InlineData("annotation-complete")]
    public async Task PhysicalClick_OnlyTheSamePermitCanCommitAndLostRepliesNeverReplay(string scenario)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        using var aborted = CancellationTokenSource.CreateLinkedTokenSource(deadline.Token);
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance,
            null, [key, TimeSpan.FromSeconds(4)], null)!;
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        var permit = new JsonObject { ["x"] = -300, ["y"] = 29, ["stealth"] = true };
        var annotated = scenario is "altered-mark" or "missing-mark" or "annotation-no-reply-after-commit" or "annotation-complete" or "annotation-without-mark";
        if (annotated && scenario != "annotation-without-mark" || scenario == "coordinate-with-mark")
            permit["annotation"] = JsonNode.Parse("""{"Generation":2,"ProcessId":41,"Hwnd":42,"RuntimeId":[42,7],"Bounds":{"Left":-310,"Top":20,"Right":-289,"Bottom":38},"WindowBounds":{"Left":-500,"Top":10,"Right":50,"Bottom":60},"Dpi":96}""");
        var request = new JsonObject { ["tool"] = annotated ? "ui_click_annotated" : "ui_click_at", ["operation"] = "prepare_window_state",
            ["selectedWindow"] = Window(7), ["physicalClick"] = permit.DeepClone() };
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (window, _) =>
        {
            if (scenario == "cancel-before-commit") aborted.Cancel();
            return Task.FromResult(JsonNode.DeepEquals(window, Window(7)));
        };
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["physical-click-nonce", request, authorize, helper, aborted.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var prepared = await ReadFrameAsync(server, deadline.Token);
        if (scenario == "altered-point") permit["x"] = 300;
        if (scenario == "altered-mark") permit["annotation"]!["RuntimeId"]![1] = 8;
        if (scenario == "missing-mark") permit.Remove("annotation");
        await SendFrameAsync(server, prepared, new JsonObject { ["status"] = "ready", ["window"] = Window(7),
            ["physicalClick"] = permit.DeepClone() }, deadline.Token);
        if (scenario is "no-reply-after-commit" or "annotation-no-reply-after-commit" or "annotation-complete")
        {
            var received = await ReadFrameAsync(server, deadline.Token);
            Assert.True(JsonNode.DeepEquals(prepared["correlationId"], received["correlationId"]));
            Assert.True(JsonNode.DeepEquals(received["request"], new JsonObject { ["operation"] = "commit_window_state",
                ["window"] = Window(7), ["physicalClick"] = permit }));
            if (scenario == "annotation-complete")
            {
                var completed = (JsonObject)JsonNode.Parse("""{"status":"complete","data":{"clicked":true,"position":{"x":-300,"y":29}}}""")!;
                await SendFrameAsync(server, received, completed, deadline.Token);
                Assert.True(JsonNode.DeepEquals(completed, await exchange.WaitAsync(deadline.Token)));
                return;
            }
            server.Dispose();
            var unknown = await exchange.WaitAsync(deadline.Token);
            Assert.Equal("unknown", (string?)unknown["status"]);
            Assert.Contains("do not automatically retry", (string?)unknown["message"]);
        }
        else
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            var refused = await exchange.WaitAsync(deadline.Token);
            Assert.Equal("failed", (string?)refused["status"]);
            Assert.Contains("before dispatch", (string?)refused["message"]);
        }
    }

    [Theory]
    [InlineData("absent", "Absent")]
    [InlineData("present", "Present")]
    [InlineData("wrong-pattern", "Disallowed")]
    [InlineData("provider-refusal", "Disallowed")]
    [InlineData("stale", "Disallowed")]
    public void OwnedSelectorClick_OnlySuccessfulMissingInvokeAllowsPhysicalClick(string observation, string expected)
    {
        var policy = Client.Assembly.GetType("FlaUIBridge.Commands.NativeOwnedPointer")!;
        var query = policy.GetMethod("ReadInvokeCapability", BindingFlags.NonPublic | BindingFlags.Static)!.MakeGenericMethod(typeof(string));
        const string nativePattern = "original pattern";
        var reads = 0;
        object? ReadCurrent()
        {
            reads++;
            return observation switch
            {
                "absent" => null,
                "present" => nativePattern,
                "wrong-pattern" => new object(),
                "provider-refusal" => throw new System.Runtime.InteropServices.COMException("unsupported", unchecked((int)0x80040204)),
                _ => throw new System.Runtime.InteropServices.COMException("stale", unchecked((int)0x80040201)),
            };
        }
        object?[] args = [(Func<object?>)ReadCurrent, null];
        Assert.Equal(expected, query.Invoke(null, args)!.ToString());
        Assert.Equal(expected == "Present" ? nativePattern : null, args[1]);
        Assert.Equal(1, reads);
    }

    [Theory]
    [InlineData(true, true, true, true)]
    [InlineData(true, true, false, false)]
    [InlineData(true, false, true, false)]
    [InlineData(false, true, true, false)]
    public void OwnedSelectorClick_OnlyAdmittedButtonCanPinAnExactInteriorHit(bool button, bool centerMiss, bool exactHit, bool accepted)
    {
        var policy = Client.Assembly.GetType("FlaUIBridge.Commands.NativeOwnedPointer")!;
        var select = policy.GetMethod("PinSelectorPoint", BindingFlags.NonPublic | BindingFlags.Static)!.MakeGenericMethod(typeof(string));
        var bounds = new System.Drawing.Rectangle(-120, 300, 120, 32);
        var center = new System.Drawing.Point(-60, 316);
        (string?, bool) Observe(System.Drawing.Point point)
        {
            Assert.True(bounds.Contains(point));
            if (point == center) return (null, centerMiss);
            return (point.X <= -100 && exactHit ? $"{point.X},{point.Y}" : null, true);
        }
        var selected = (string?)select.Invoke(null, [bounds, center, button,
            (Func<System.Drawing.Point, (string?, bool)>)Observe]);
        if (accepted) Assert.Equal("-105,316", selected);
        else Assert.Null(selected);
    }

    [Theory]
    [InlineData(70, 21)]
    [InlineData(71, 20)]
    public void OwnedSelectorClick_CommitRefusesReceiverDriftAtTheSamePoint(int liveWindow, int liveId)
    {
        var owner = Client.Assembly.GetType("FlaUIBridge.Commands.NativeOwnedPointer")!;
        var point = Activator.CreateInstance(owner.GetNestedType("PhysicalClick", BindingFlags.NonPublic)!, -30, 20);
        var bounds = Activator.CreateInstance(owner.GetNestedType("WindowRect", BindingFlags.NonPublic)!, -50, 10, -10, 40);
        var pin = owner.GetNestedType("Pin", BindingFlags.NonPublic)!;
        var rect = new System.Drawing.Rectangle(-45, 12, 20, 15);
        object Target(int receiver, int id) => Activator.CreateInstance(pin,
            (nint)60, 12, point, rect, new[] { id }, bounds, 96u, (nint)receiver)!;
        var prepared = Target(70, 20);
        var current = Target(liveWindow, liveId);
        var matches = pin.GetMethod("Matches", BindingFlags.NonPublic | BindingFlags.Instance)!;
        Assert.True((bool)matches.Invoke(prepared, [Target(70, 20)])!);
        bool StillResolves() => (bool)matches.Invoke(prepared, [current])!;
        var dispatch = pin.GetMethod("Dispatch", BindingFlags.NonPublic | BindingFlags.Instance)!;
        var outcome = (JsonObject)dispatch.Invoke(prepared, [false, false, (Func<bool>)StillResolves, (Func<bool>)(() => true),
            (Func<bool>)(() => true), (Action)(() => throw new InvalidOperationException("A changed receiver was dispatched."))])!;
        Assert.Equal("failed", (string?)outcome["status"]);
    }

    [Theory]
    [InlineData("11,0,22", 2, 22, 2)]
    [InlineData("0,0,22", 1, 0, 1)]
    [InlineData("0,33,22", 2, 33, 1)]
    [InlineData("33,22", 1, 33, 0)]
    [InlineData("0,22", 0, 0, 0)]
    [InlineData("22,0", 1, 22, 0)]
    public void OwnedSelectorClick_ForegroundWaitAllowsAnUnownedGapButNeverWaitsThroughAnotherWindow(
        string timeline, int remainingPolls, int expected, int expectedPolls)
    {
        var policy = Client.Assembly.GetType("FlaUIBridge.Commands.NativeOwnedPointer")!;
        var wait = policy.GetMethod("WaitForForegroundChange", BindingFlags.NonPublic | BindingFlags.Static)!;
        var samples = Array.ConvertAll(timeline.Split(','), int.Parse);
        var poll = 0;
        var observed = (nint)wait.Invoke(null, [(nint)11, (Func<nint>)(() => samples[poll]),
            (Func<bool>)(() => poll < remainingPolls), (Action)(() => poll++)])!;
        Assert.Equal((nint)expected, observed);
        Assert.Equal(expectedPolls, poll);
    }

    [Theory]
    [InlineData(11, true, true, true, 0)]
    [InlineData(22, true, true, true, 1)]
    [InlineData(22, true, false, false, 1)]
    [InlineData(33, true, true, false, 0)]
    [InlineData(22, false, true, false, 0)]
    public void OwnedSelectorClick_RestoresOnlyFromAnOwnedForegroundAndConfirmsReadback(
        int initial, bool destinationCurrent, bool acceptsRestore, bool expected, int expectedRequests)
    {
        var policy = Client.Assembly.GetType("FlaUIBridge.Commands.NativeOwnedPointer")!;
        var restore = policy.GetMethod("RestoreForeground", BindingFlags.NonPublic | BindingFlags.Static)!;
        nint foreground = initial;
        var requests = 0;
        bool Activate(nint source, Func<bool> current)
        {
            Assert.Equal((nint)22, source);
            if (!current()) return false;
            requests++;
            if (acceptsRestore) foreground = 11;
            return true;
        }
        Assert.Equal(expected, restore.Invoke(null, [(nint)11, (Func<nint>)(() => foreground),
            (Func<bool>)(() => destinationCurrent), (Func<nint, bool>)(source => source == 22),
            (Func<nint, Func<bool>, bool>)Activate, (Action<nint>)(_ => { })]));
        Assert.Equal(expectedRequests, requests);
        Assert.Equal(expected ? (nint)11 : (nint)initial, foreground);
    }

    [Theory]
    [InlineData(11, 0, true, false, true, true, 0)]
    [InlineData(22, 11, true, false, true, true, 1)]
    [InlineData(22, 11, true, false, false, false, 1)]
    [InlineData(22, 0, true, false, true, false, 0)]
    [InlineData(22, 99, true, false, true, false, 0)]
    [InlineData(22, 11, false, false, true, false, 0)]
    [InlineData(22, 11, true, true, true, false, 0)]
    [InlineData(33, 11, true, false, true, false, 0)]
    [InlineData(0, 11, true, false, true, false, 0)]
    public void OwnedSelectorClick_FinalRestoreOnlyUsesTheAttestedOwnedWindow(
        int initial, int bridgePin, bool sourceCurrent, bool foreignAtDispatch, bool acceptsRestore, bool expected, int expectedRequests)
    {
        var policy = Client.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeForeground")!;
        var confirm = policy.GetMethod("ConfirmSelectorRestore", BindingFlags.NonPublic | BindingFlags.Static)!;
        var receipt = bridgePin == 0 ? null : new JsonObject
        {
            ["pinnedHwnd"] = (long)bridgePin,
            ["dispatch"] = new JsonObject { ["hwnd"] = (long)bridgePin },
            ["restored"] = new JsonObject { ["hwnd"] = (long)bridgePin },
            ["restorationConfirmed"] = true,
        };
        nint foreground = initial;
        var requests = 0;
        bool Activate(nint source, Func<bool> current)
        {
            Assert.Equal((nint)22, source);
            if (foreignAtDispatch) foreground = 33;
            if (!current()) return false;
            requests++;
            if (acceptsRestore) foreground = 11;
            return true;
        }
        Assert.Equal(expected, confirm.Invoke(null, [(nint)11, (nint)22, receipt, (Func<nint>)(() => foreground),
            (Func<bool>)(() => true), (Func<bool>)(() => sourceCurrent), (Func<nint, Func<bool>, bool>)Activate,
            (Action<nint>)(_ => { })]));
        Assert.Equal(expectedRequests, requests);
        Assert.Equal(expected ? (nint)11 : foreignAtDispatch ? (nint)33 : (nint)initial, foreground);
    }

    [WindowsPipeTheory]
    [InlineData("lost-reply")]
    [InlineData("altered-selector")]
    [InlineData("switched-route")]
    public async Task OwnedSelectorClick_DroppedInvokeReplyCannotFallBackToPointer(string scenario)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance,
            null, [key, TimeSpan.FromSeconds(4)], null)!;
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        var selector = new JsonObject { ["automation_id"] = "OwnedButton" };
        var request = new JsonObject { ["tool"] = "ui_click", ["operation"] = "prepare_owned_selector_click",
            ["selectedWindow"] = Window(7), ["selector"] = selector.DeepClone(), ["stealth"] = false };
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (window, _) => Task.FromResult(JsonNode.DeepEquals(window, Window(7)));
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["owned-click-nonce", request, authorize, helper, deadline.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var prepared = await ReadFrameAsync(server, deadline.Token);
        var permit = new JsonObject { ["selector"] = selector, ["scopeRuntimeId"] = new JsonArray(7),
            ["elementRuntimeId"] = new JsonArray(20), ["route"] = "invoke", ["point"] = null };
        if (scenario == "altered-selector") selector["automation_id"] = "OtherButton";
        await SendFrameAsync(server, prepared, new JsonObject { ["status"] = "ready", ["window"] = Window(7),
            ["ownedClick"] = permit.DeepClone() }, deadline.Token);
        if (scenario == "altered-selector")
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            Assert.NotEqual("complete", (string?)(await exchange)["status"]);
            return;
        }
        var commit = await ReadFrameAsync(server, deadline.Token);
        Assert.True(JsonNode.DeepEquals(prepared["correlationId"], commit["correlationId"]));
        Assert.True(JsonNode.DeepEquals(commit["request"], new JsonObject { ["operation"] = "commit_window_state",
            ["window"] = Window(7), ["ownedClick"] = permit }));
        if (scenario == "switched-route")
        {
            await SendFrameAsync(server, prepared, JsonNode.Parse("""{"status":"complete","data":{"clicked":true,"automationId":"OwnedButton","method":"MouseClick","x":-30,"y":20}}""")!.AsObject(), deadline.Token);
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
        }
        else server.Dispose();
        var outcome = await exchange.WaitAsync(deadline.Token);
        Assert.Equal("unknown", (string?)outcome["status"]);
        Assert.Contains("do not automatically retry", (string?)outcome["message"]);
        Assert.Null(outcome["data"]);
    }

    [Theory]
    [InlineData(false, "MouseClick", null)]
    [InlineData(true, "flash-focus", "flash-focus")]
    public void OwnedSelectorClick_ReportsTheReleasedPhysicalMode(bool stealth, string method, string? mode)
    {
        var project = Client.Assembly.GetType("FlaUIBridge.Commands.NativeSelectorClickWire", true)!
            .GetMethod("PhysicalResult", BindingFlags.NonPublic | BindingFlags.Static)!;
        var result = (JsonObject)project.Invoke(null, ["OwnedEdit", stealth, -30, 20, 15])!;
        var expected = new JsonObject { ["clicked"] = true, ["automationId"] = "OwnedEdit", ["method"] = method, ["x"] = -30, ["y"] = 20 };
        if (mode is not null) { expected["mode"] = mode; expected["flash_ms"] = 15; }
        Assert.True(JsonNode.DeepEquals(expected, result), result.ToJsonString());
    }

    [WindowsPipeTheory]
    [InlineData("complete", 31, true)]
    [InlineData("unknown", 31, true)]
    [InlineData("complete", 32, false)]
    public async Task OwnedSelectorClick_RetainsOnlyTheCommittedWindowTrace(string status, int targetHwnd, bool retainTrace)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var pipe = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(pipe, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance,
            null, [pipe, TimeSpan.FromSeconds(4)], null)!;
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        var selector = new JsonObject { ["automation_id"] = "OwnedButton" };
        var request = new JsonObject { ["tool"] = "ui_click", ["operation"] = "prepare_owned_selector_click", ["processId"] = helper.Id,
            ["selectedWindow"] = Window(7), ["selector"] = selector.DeepClone(), ["stealth"] = true };
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (window, _) => Task.FromResult(JsonNode.DeepEquals(window, Window(7)));
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["selector-trace-nonce", request, authorize, helper, deadline.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var prepare = await ReadFrameAsync(server, deadline.Token);
        await SendFrameAsync(server, prepare, new JsonObject { ["status"] = "ready", ["window"] = Window(7),
            ["ownedClick"] = new JsonObject { ["selector"] = selector, ["scopeRuntimeId"] = new JsonArray(7),
                ["elementRuntimeId"] = new JsonArray(20), ["route"] = "invoke", ["point"] = null } }, deadline.Token);
        var commit = await ReadFrameAsync(server, deadline.Token);
        var trace = JsonSerializer.SerializeToNode(new { targetHwnd, targetPid = helper.Id, pinnedHwnd = 19,
            dispatch = new { tick = 100, hwnd = 19 }, returned = new { tick = 101, hwnd = 31 },
            restored = new { tick = 115, hwnd = status == "complete" ? 19 : 31 }, restorationConfirmed = status == "complete" });
        var report = new JsonObject { ["status"] = status, ["selectorForeground"] = trace!.DeepClone() };
        if (status == "complete") report["data"] = JsonNode.Parse("""{"clicked":true,"automationId":"OwnedButton","method":"InvokePattern","mode":"stealth"}""");
        await SendFrameAsync(server, commit, report, deadline.Token);
        var result = await exchange.WaitAsync(deadline.Token);
        Assert.Equal(status, (string?)result["status"]);
        Assert.True(JsonNode.DeepEquals(retainTrace ? trace : null, result["selectorForeground"]));
        if (status == "unknown") Assert.Contains("do not automatically retry", (string?)result["message"]);
        else Assert.Equal("InvokePattern", (string?)result["data"]?["method"]);
    }

    [WindowsPipeTheory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task AuthenticatedObservationReturnsTheWindowFromItsOwnRoute(bool snapshot)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance, null,
            [key, TimeSpan.FromSeconds(4)], null)!;
        using var expectedHelper = System.Diagnostics.Process.GetCurrentProcess();
        var operation = snapshot ? "legacy_discovery" : "bind_window_state_primary";
        var kind = snapshot ? "legacy_discovery" : "window_state_primary";
        var method = Client.GetMethod(snapshot ? "ObserveSnapshotAsync" : "ObserveInitialStateWindowAsync",
            BindingFlags.NonPublic | BindingFlags.Instance)!;
        const string nonce = "observation-nonce";
        var exchange = (Task<JsonObject>)method.Invoke(client,
            [nonce, new JsonObject { ["operation"] = operation }, expectedHelper, deadline.Token])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var header = new byte[sizeof(int)];
        await server.ReadExactlyAsync(header, deadline.Token);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        Assert.InRange(length, 1, 8192);
        var request = new byte[length];
        await server.ReadExactlyAsync(request, deadline.Token);
        var frame = JsonNode.Parse(request)!.AsObject();
        Assert.Equal(operation, (string?)frame["request"]?["operation"]);
        var response = new JsonObject { ["kind"] = kind, ["window"] = Window(7) };
        var bytes = JsonSerializer.SerializeToUtf8Bytes(new { nonce, correlationId = (string?)frame["correlationId"], response });
        BinaryPrimitives.WriteInt32LittleEndian(header, bytes.Length);
        await server.WriteAsync(header, deadline.Token);
        await server.WriteAsync(bytes, deadline.Token);
        await server.FlushAsync(deadline.Token);
        Assert.True(JsonNode.DeepEquals(response, await exchange.WaitAsync(deadline.Token)));
    }

    [WindowsPipeTheory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task PipePeerMustBeTheLaunchedProcess(bool sameProcess)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        using var client = new NamedPipeClientStream(".", key, PipeDirection.InOut, PipeOptions.Asynchronous);
        await Task.WhenAll(server.WaitForConnectionAsync(deadline.Token), client.ConnectAsync(deadline.Token));
        var method = Client.GetMethod("IsExpectedPipeServer", BindingFlags.Static | BindingFlags.NonPublic)!;
        Assert.Equal(sameProcess, (bool)method.Invoke(null, [client.SafePipeHandle, sameProcess ? Environment.ProcessId : 0])!);
    }

    [WindowsPipeTheory]
    [InlineData(false, false, false, false)]
    [InlineData(true, true, false, false)]
    [InlineData(true, false, false, false)]
    [InlineData(true, false, true, false)]
    [InlineData(false, false, false, true)]
    public async Task RefusalBeforeCommitDiffersFromUnconfirmedCommit(bool admit, bool sendReply, bool contradictoryFailure, bool revokeAfterPreparation)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance, null, [key, TimeSpan.FromSeconds(4)], null)!;
        Task<JsonObject> Read() => ReadFrameAsync(server, deadline.Token);
        Task Send(JsonObject frame, JsonObject response) => SendFrameAsync(server, frame, response, deadline.Token);
        var prepare = new JsonObject { ["operation"] = "prepare_window_state", ["tool"] = "ui_restore_window" };
        using var expectedHelper = System.Diagnostics.Process.GetCurrentProcess();
        var authorizations = 0;
        if (revokeAfterPreparation)
        {
            prepare["tool"] = "ui_set_focus";
            prepare["primary"] = true;
            prepare["selectedWindow"] = Window(7);
        }
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (actual, _) => Task.FromResult(
            (admit || revokeAfterPreparation && ++authorizations == 1) && JsonNode.DeepEquals(actual, Window(7)));
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["test-nonce", prepare, authorize, expectedHelper, deadline.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var frame = await Read();
        if (revokeAfterPreparation)
        {
            await Send(frame, new JsonObject { ["status"] = "focus_window_required", ["window"] = Window(7) });
            var permission = await Read();
            Assert.True(JsonNode.DeepEquals(permission["request"], new JsonObject { ["operation"] = "prepare_focus_window", ["window"] = Window(7) }));
            await Send(frame, new JsonObject { ["status"] = "ready", ["window"] = Window(7), ["elementRuntimeId"] = new JsonArray(7, 8) });
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token)); // No focus commit followed the window permission.
            var refusal = await exchange;
            Assert.Equal(2, authorizations);
            Assert.Null(refusal["data"]);
            Assert.Contains("window may already have been restored or activated", (string?)refusal["message"]);
            return;
        }
        if (contradictoryFailure)
        {
            await Send(frame, new JsonObject { ["status"] = "failed", ["message"] = "failed to prepare", ["data"] = new JsonObject { ["restored"] = true, ["window_title"] = "Owned" } });
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            var refusal = await exchange;
            Assert.Null(refusal["data"]);
            Assert.Contains("before dispatch", (string?)refusal["message"]);
            return;
        }
        await Send(frame, new JsonObject { ["status"] = "ready", ["window"] = Window(7) });
        if (!admit)
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            Assert.Contains("before dispatch", (string?)(await exchange)["message"]);
            return;
        }
        var commit = await Read();
        Assert.True(JsonNode.DeepEquals(frame["correlationId"], commit["correlationId"]));
        Assert.True(JsonNode.DeepEquals(commit["request"], new JsonObject { ["operation"] = "commit_window_state", ["window"] = Window(7) }));
        if (!sendReply)
        {
            server.Dispose();
            Assert.Contains("do not automatically retry", (string?)(await exchange)["message"]);
            return;
        }
        var changed = new JsonObject { ["restored"] = true, ["window_title"] = "Owned" };
        await Send(frame, new JsonObject { ["status"] = "complete", ["data"] = changed });
        Assert.True(JsonNode.DeepEquals(changed, (await exchange)["data"]));
    }

    [WindowsPipeTheory]
    [InlineData(false, "failed")]
    [InlineData(true, "failed")]
    [InlineData(false, "wrong_window")]
    [InlineData(true, "wrong_window")]
    [InlineData(false, "retired")]
    [InlineData(true, "retired")]
    [InlineData(false, "current")]
    [InlineData(true, "current")]
    public async Task Activation_PreparedWindowRequiresCompletedHandoff(bool focus, string scenario)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance,
            null, [key, TimeSpan.FromSeconds(4)], null)!;
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        var target = new JsonObject { ["hwnd"] = "31", ["processId"] = 19, ["processIdentity"] = "process_19_start_601" };
        var request = new JsonObject { ["hwnd"] = 31L, ["processId"] = 19, ["processIdentity"] = "process_19_start_601" };
        request["operation"] = focus ? "prepare_window_state" : "prepare_owned_foreground";
        request["tool"] = focus ? "ui_set_focus" : "ui_bring_to_front";
        if (focus) request["focusSelector"] = new JsonObject();
        var approved = focus ? Window(7) : target;
        var entered = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var joined = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (candidate, token) =>
        {
            if (!JsonNode.DeepEquals(candidate, approved)) return Task.FromResult(false);
            entered.TrySetResult(true);
            return joined.Task.WaitAsync(token);
        };
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["handoff-nonce", request, authorize, helper, deadline.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var prepare = await ReadFrameAsync(server, deadline.Token);
        JsonObject response;
        if (scenario == "failed") response = new JsonObject { ["status"] = "failed", ["message"] = "Window preparation failed." };
        else
        {
            var window = approved.DeepClone().AsObject();
            if (scenario == "wrong_window") window["hwnd"] = "32";
            response = new JsonObject { ["status"] = "ready", ["window"] = window };
            if (focus) response["elementRuntimeId"] = new JsonArray(7);
        }
        await SendFrameAsync(server, prepare, response, deadline.Token);
        if (scenario is "failed" or "wrong_window")
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            Assert.False(entered.Task.IsCompleted);
            Assert.Null((await exchange)["data"]);
            return;
        }

        await entered.Task.WaitAsync(deadline.Token);
        joined.SetResult(scenario == "current");
        if (scenario == "retired")
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            Assert.Null((await exchange)["data"]);
            return;
        }

        var commit = await ReadFrameAsync(server, deadline.Token);
        Assert.Equal(focus ? "commit_window_state" : "commit_owned_foreground", (string?)commit["request"]?["operation"]);
        Assert.True(JsonNode.DeepEquals(approved, commit["request"]?["window"]));
        server.Dispose();
        await exchange;
    }

    [WindowsPipeTheory]
    [InlineData(null)]
    [InlineData("other-version")]
    [InlineData("guarded-release-debt-v1")]
    public async Task ScopedKeyReady_RequiresGuardedReleaseDebtBeforeCommit(string? capability)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(5));
        var key = Guid.NewGuid().ToString("N");
        using var server = new NamedPipeServerStream(key, PipeDirection.InOut, 1, PipeTransmissionMode.Byte, PipeOptions.Asynchronous);
        await using var client = (IAsyncDisposable)Activator.CreateInstance(Client, BindingFlags.NonPublic | BindingFlags.Instance,
            null, [key, TimeSpan.FromSeconds(4)], null)!;
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        var window = Window(7);
        var request = new JsonObject { ["operation"] = "prepare_scoped_keys", ["tool"] = "ui_key_sequence", ["selectedWindow"] = window.DeepClone(),
            ["keySequence"] = JsonNode.Parse("""{"keys":["F8"],"modifiers":[],"selector":{}}""") };
        var authorizations = 0;
        Func<JsonObject, CancellationToken, Task<bool>> authorize = (candidate, _) =>
        {
            authorizations++;
            return Task.FromResult(JsonNode.DeepEquals(window, candidate));
        };
        var exchange = (Task<JsonObject>)Client.GetMethod("ChangeWindowStateAsync", BindingFlags.NonPublic | BindingFlags.Instance)!
            .Invoke(client, ["key-nonce", request, authorize, helper, deadline.Token, false, null, null])!;
        await server.WaitForConnectionAsync(deadline.Token);
        var prepare = await ReadFrameAsync(server, deadline.Token);
        var ready = new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["elementRuntimeId"] = new JsonArray(7) };
        if (capability is not null) ready["scopedKeyCapability"] = capability;
        await SendFrameAsync(server, prepare, ready, deadline.Token);
        if (capability != "guarded-release-debt-v1")
        {
            Assert.Equal(0, await server.ReadAsync(new byte[1], deadline.Token));
            Assert.Equal(0, authorizations);
            var refused = await exchange;
            Assert.Equal("failed", (string?)refused["status"]);
            Assert.Contains("before dispatch", (string?)refused["message"], StringComparison.Ordinal);
            Assert.Null(refused["data"]);
            return;
        }

        var commit = await ReadFrameAsync(server, deadline.Token);
        Assert.Equal(1, authorizations);
        Assert.Equal((string?)prepare["correlationId"], (string?)commit["correlationId"]);
        Assert.Equal("commit_window_state", (string?)commit["request"]?["operation"]);
        Assert.Equal(capability, (string?)commit["request"]?["scopedKeyCapability"]);
        Assert.True(JsonNode.DeepEquals(window, commit["request"]?["window"]));
        var data = JsonNode.Parse("""
            {"status":"PASS","sent_count":1,"sent_keys":["F8"],"held_modifiers_during_sequence":[],
            "focused":{"focused":true,"foreground_verified":true,"target_focus_verified":true},
            "unreleased_keys":[],"final_held_modifiers":[],"release_result":{"released":true,"modifiers":[]}}
            """)!;
        await SendFrameAsync(server, prepare, new JsonObject { ["status"] = "complete", ["data"] = data,
            ["releaseDebt"] = new JsonObject { ["window"] = window.DeepClone(), ["threadId"] = 17, ["keys"] = new JsonArray() } }, deadline.Token);
        Assert.Equal("complete", (string?)(await exchange)["status"]);
    }

    private static async Task<JsonObject> ReadFrameAsync(Stream stream, CancellationToken token)
    {
        var header = new byte[sizeof(int)];
        await stream.ReadExactlyAsync(header, token);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        Assert.InRange(length, 1, 8192);
        var data = new byte[length];
        await stream.ReadExactlyAsync(data, token);
        return JsonNode.Parse(data)!.AsObject();
    }

    private static async Task SendFrameAsync(Stream stream, JsonObject request, JsonObject response, CancellationToken token)
    {
        var data = JsonSerializer.SerializeToUtf8Bytes(new { nonce = (string?)request["nonce"], correlationId = (string?)request["correlationId"], response });
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, data.Length);
        await stream.WriteAsync(header, token);
        await stream.WriteAsync(data, token);
        await stream.FlushAsync(token);
    }
}
