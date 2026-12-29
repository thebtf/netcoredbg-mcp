using System.Buffers.Binary;
using System.Diagnostics;
using System.Reflection;
using System.Text;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// The Linux observation worker boundary, driven without starting any process: the reply pipe,
/// the exit waiter and the terminate action are synthetic. What is pinned here is the parent's
/// side of the contract — one bounded request frame, the current wire outcomes, a deadline that
/// is enforced before a reply is trusted, and ownership that is retained until the exit settles
/// instead of being abandoned when a wait expires.
/// </summary>
public sealed class LinuxFileObservationWorkerTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;

    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    private static readonly Type Wire = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationWire", throwOnError: true)!;

    private static readonly Type Ownership = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationOwnership", throwOnError: true)!;

    private static readonly Type Session = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationSession", throwOnError: true)!;

    [Fact]
    public void RequestFrameCarriesTheBoundPathAndBudget()
    {
        var frame = Request("/tmp/state.json", 4096);
        var path = Encoding.UTF8.GetBytes("/tmp/state.json");
        Assert.Equal(8 + path.Length, frame.Length);
        Assert.Equal(path.Length, BinaryPrimitives.ReadInt32LittleEndian(frame));
        Assert.Equal(4096, BinaryPrimitives.ReadInt32LittleEndian(frame.AsSpan(4)));
        Assert.Equal(path, frame[8..]);
    }

    [Fact]
    public void AnEmptyPathIsRefusedBeforeAnyAllocation()
    {
        var failure = Assert.Throws<TargetInvocationException>(() => Request("", 4096));
        Assert.IsType<IOException>(failure.InnerException);
    }

    [Fact]
    public void APathAboveTheFrameBoundIsRefusedBeforeAnyAllocation()
    {
        var failure = Assert.Throws<TargetInvocationException>(() => Request("/" + new string('a', 8192), 4096));
        Assert.IsType<IOException>(failure.InnerException);
    }

    [Theory]
    [InlineData(1, "NetCoreDbg.Mcp.Stateless.DebugAdapter.NotRegularJsonFileException", "Path is not a regular file.")]
    [InlineData(2, "System.IO.FileNotFoundException", "JSON file not found.")]
    [InlineData(3, "System.IO.DirectoryNotFoundException", "JSON input directory not found.")]
    [InlineData(4, "System.IO.IOException", "Could not open the JSON file.")]
    public void WireOutcomesKeepTheirExistingMeaning(int status, string exceptionType, string message)
    {
        var failure = (Exception)Wire.GetMethod("Failure", Static)!
            .Invoke(null, [Reply((byte)status, message), "/tmp/state.json"])!;
        Assert.Equal(exceptionType, failure.GetType().FullName);
        Assert.Contains(message, failure.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task OrdinaryContentRoundTripsThroughOneRequest()
    {
        const string resolved = "/dev/shm/native-json.json";
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        requests.OnDispose = () => exit.TrySetResult();
        var session = CreateSession(
            requests,
            new StaticStream(OkReply(resolved, """{"state":1}"""u8)),
            exit.Task,
            terminate: null,
            () => sessions.DisposeCount++,
            TimeSpan.FromSeconds(5),
            TimeSpan.FromSeconds(1));

        var (bytes, path) = await Observe(session, "/dev/shm/native-json.json", 4096, CancellationToken.None);

        Assert.Equal("""{"state":1}"""u8.ToArray(), bytes);
        Assert.Equal(resolved, path);
        var written = requests.Captured.ToArray();
        Assert.Equal(8 + Encoding.UTF8.GetByteCount("/dev/shm/native-json.json"), written.Length);
        Assert.Equal(4096, BinaryPrimitives.ReadInt32LittleEndian(written.AsSpan(4)));
        await DisposeAsync(session);
        // A confirmed exit releases the owned process and streams exactly once.
        Assert.Null(ReadCleanupFailure(session));
        Assert.True(requests.Disposed);
        Assert.Equal(1, sessions.DisposeCount);
    }

    [Fact]
    public async Task TheSameSessionServesEveryProbeOfOnePlan()
    {
        var requests = new CaptureStream();
        var replies = new QueueStream([.. OkReply("/dev/shm/a.json", "1"u8), .. OkReply("/dev/shm/b.json", "2"u8)]);
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        requests.OnDispose = () => exit.TrySetResult();
        var session = CreateSession(requests, replies, exit.Task, null, () => { },
            TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1));

        Assert.Equal("1"u8.ToArray(), (await Observe(session, "/dev/shm/a.json", 4096, CancellationToken.None)).Bytes);
        Assert.Equal("2"u8.ToArray(), (await Observe(session, "/dev/shm/b.json", 4096, CancellationToken.None)).Bytes);
        await DisposeAsync(session);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ADeadlineOverAnInertWaitReturnsNoValueAndKeepsTheOwnershipUntilExitSettles(bool plan)
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var released = 0;
        var terminated = 0;
        var ownership = NewOwnership();
        var session = CreateSession(
            requests,
            new InertStream(),
            exit.Task,
            () =>
            {
                Interlocked.Increment(ref terminated);
                return Task.CompletedTask;
            },
            () => Interlocked.Increment(ref released),
            TimeSpan.FromMilliseconds(250),
            TimeSpan.FromMilliseconds(50),
            ownership);

        var segment = new string('a', 99);
        var project = Path.Combine(Path.GetTempPath(), string.Join(Path.DirectorySeparatorChar.ToString(), Enumerable.Repeat(segment, 35)));
        var nested = Path.Combine(project, string.Join(Path.DirectorySeparatorChar.ToString(), Enumerable.Repeat(segment, 15)), "blocked.json");
        var clock = Stopwatch.StartNew();
        var failure = await Assert.ThrowsAnyAsync<Exception>(() => plan
            ? (Task)Session.GetMethod("ObservePlanAsync", Instance)!
                .Invoke(session, [nested, 4096, project, CancellationToken.None])!
            : Observe(session, "/dev/shm/blocked.json", 4096, CancellationToken.None));
        clock.Stop();

        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationTimeoutException", failure.GetType().FullName);
        // The signal and the exit were never confirmed, so the message must not claim termination.
        Assert.Contains("no value was returned", failure.Message, StringComparison.Ordinal);
        Assert.DoesNotContain("was terminated", failure.Message, StringComparison.Ordinal);
        Assert.Equal(1, Volatile.Read(ref terminated));
        Assert.Equal(0, Volatile.Read(ref released));
        Assert.NotNull(UnresolvedReason(ownership));
        Assert.InRange(clock.ElapsedMilliseconds, 1, 5000);

        // The retained ownership refuses a second worker for this host.
        var blocked = await Assert.ThrowsAnyAsync<Exception>(() => Observe(session, "/dev/shm/again.json", 4096, CancellationToken.None));
        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationUnavailableException", blocked.GetType().FullName);
        Assert.Contains("still owned", blocked.Message, StringComparison.Ordinal);
        await DisposeAsync(session);

        // The late exit is the only thing that releases it, and it does so exactly once.
        exit.TrySetResult();
        await WaitForReleased(() => released, 1);
        Assert.Null(UnresolvedReason(ownership));
        Assert.Equal(1, Volatile.Read(ref released));
    }

    [Fact]
    public async Task DisposalWithoutAConfirmedExitRetainsTheWorkerAndReportsIt()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var released = 0;
        var ownership = NewOwnership();
        var session = CreateSession(requests, new InertStream(), exit.Task, terminate: null,
            () => Interlocked.Increment(ref released), TimeSpan.FromSeconds(2), TimeSpan.FromMilliseconds(50), ownership);

        await DisposeAsync(session);

        var reason = ReadCleanupFailure(session);
        Assert.NotNull(reason);
        Assert.DoesNotContain("was terminated", reason, StringComparison.Ordinal);
        Assert.Equal(0, Volatile.Read(ref released));
        Assert.NotNull(UnresolvedReason(ownership));

        exit.TrySetResult();
        await WaitForReleased(() => released, 1);
        Assert.Null(UnresolvedReason(ownership));
    }

    [Fact]
    public async Task CancellationAtAnInertWaitRetainsTheWorkerAndSendsNoSecondWorker()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var ownership = NewOwnership();
        var session = CreateSession(requests, new InertStream(), exit.Task, terminate: null, () => { },
            TimeSpan.FromSeconds(30), TimeSpan.FromMilliseconds(50), ownership);
        using var cancelled = new CancellationTokenSource();

        var observation = Observe(session, "/dev/shm/state.json", 4096, cancelled.Token);
        // The signal is raised by CaptureStream after the whole frame has been written, so this
        // test cannot pass when the request was never sent: a missing signal fails here first.
        await requests.Written.Task.WaitAsync(TimeSpan.FromSeconds(5));
        cancelled.Cancel();
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => observation);
        Assert.NotNull(UnresolvedReason(ownership));
        await DisposeAsync(session);
        exit.TrySetResult();
    }

    [Fact]
    public async Task CancellingAnInFlightReadDoesNotReportCleanupWhileItsWorkerIsStillOwned()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var ownership = NewOwnership();
        var released = 0;
        var session = CreateSession(requests, new InertStream(), exit.Task, terminate: null,
            () => Interlocked.Increment(ref released), TimeSpan.FromSeconds(30), TimeSpan.FromMilliseconds(50), ownership);
        Func<JsonObject, CancellationToken, Task<JsonObject>> run = async (_, token) =>
        {
            try
            {
                var (_, path) = await Observe(session, "/dev/shm/state.json", 4096, token);
                return new JsonObject { ["status"] = "PASS", ["path"] = path };
            }
            finally { await DisposeAsync(session); }
        };
        var type = Production.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", true)!;
        var registry = type.GetConstructor(Instance, null, [typeof(Func<JsonObject, CancellationToken, Task<JsonObject>>), Ownership], null)!
            .Invoke([run, ownership]);
        var start = type.GetMethod("Start")!;
        var cleanupContract = type.GetMethod("CleanupContract", Instance)!;
        var admission = (JsonObject)start.Invoke(registry, [new JsonObject(), "owner"])!;
        var runId = (string)admission["run_id"]!;
        try
        {
            await requests.Written.Task.WaitAsync(TimeSpan.FromSeconds(5));
            var stop = (Task<JsonObject>)type.GetMethod("StopAsync")!.Invoke(registry, [runId, "owner", CancellationToken.None])!;
            var stopped = await stop.WaitAsync(TimeSpan.FromSeconds(5));
            var pending = Assert.IsType<string>(UnresolvedReason(ownership));
            Assert.Equal("STOPPED", (string?)stopped["lifecycle_status"]);
            Assert.Equal("FAIL", (string?)stopped["cleanup"]!["status"]);
            Assert.Equal(pending, (string?)stopped["cleanup"]!["pending_file_worker"]);
            var blocked = (JsonObject)start.Invoke(registry, [new JsonObject(), "owner"])!;
            Assert.Equal("BLOCKED", (string?)blocked["status"]);
            Assert.Equal(0, Volatile.Read(ref released));
        }
        finally { exit.TrySetResult(); }
        await WaitForReleased(() => released, 1);
        var clean = (JsonObject)cleanupContract.Invoke(registry, ["owner", null])!;
        Assert.Equal("PASS", (string?)clean["status"]);
    }

    [Fact]
    public async Task CancellationBeforePathWorkSendsNoRequest()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        requests.OnDispose = () => exit.TrySetResult();
        var ownership = NewOwnership();
        var session = CreateSession(requests, new InertStream(), exit.Task, null, () => { },
            TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1), ownership);
        using var cancelled = new CancellationTokenSource();
        cancelled.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Observe(session, "/dev/shm/state.json", 4096, cancelled.Token));
        Assert.Empty(requests.Captured.ToArray());
        await DisposeAsync(session);
        Assert.Null(UnresolvedReason(ownership));
    }

    [Fact]
    public async Task UnexpectedWorkerExitMakesThePathUnobservableWithoutAValue()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var ownership = NewOwnership();
        var session = CreateSession(requests, new EndOfStreamReply(), exit.Task, null, () => { },
            TimeSpan.FromSeconds(2), TimeSpan.FromMilliseconds(50), ownership);

        var failure = await Assert.ThrowsAnyAsync<Exception>(() => Observe(session, "/dev/shm/state.json", 4096, CancellationToken.None));
        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationUnavailableException", failure.GetType().FullName);
        await DisposeAsync(session);
        exit.TrySetResult();
    }

    [Fact]
    public async Task ParentShutdownClosesThePipeAndReleasesWithoutSignalling()
    {
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var requests = new CaptureStream { OnDispose = () => exit.TrySetResult() };
        var released = 0;
        var signalled = false;
        var session = CreateSession(requests, new InertStream(), exit.Task,
            terminate: () => { signalled = true; return Task.CompletedTask; },
            () => Interlocked.Increment(ref released), TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1), NewOwnership());

        await DisposeAsync(session).WaitAsync(TimeSpan.FromSeconds(5));

        Assert.True(requests.Disposed);
        Assert.False(signalled);
        Assert.Null(ReadCleanupFailure(session));
        Assert.Equal(1, Volatile.Read(ref released));
    }

    [Fact]
    public async Task OnlyOneUnresolvedWorkerIsRetainedPerHostAndTheLateExitClearsIt()
    {
        var ownership = NewOwnership();
        var first = 0;
        var second = 0;
        var firstExit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);

        var primary = Retain(ownership, "first worker", firstExit.Task, () => first++);
        Assert.True(primary);
        Assert.Equal("first worker", UnresolvedReason(ownership));

        var secondary = Retain(ownership, "second worker", Task.CompletedTask, () => second++);
        Assert.False(secondary);
        // A late exit that completes immediately never becomes the host gate.
        Assert.Equal(1, second);
        Assert.Equal("first worker", UnresolvedReason(ownership));

        firstExit.TrySetResult();
        await WaitForReleased(() => first, 1);
        Assert.Null(UnresolvedReason(ownership));
        Assert.Equal(1, first);
    }

    [Fact]
    public void CompletionOfOneWaitDoesNotReleaseAnotherUnconfirmedWorker()
    {
        var ownership = NewOwnership();
        var first = new TaskCompletionSource();
        var second = new TaskCompletionSource();
        int releases = 0;
        Retain(ownership, "one", first.Task, () => releases++);
        Retain(ownership, "two", second.Task, () => releases++);
        first.SetResult();
        Assert.Equal("two", UnresolvedReason(ownership));
        Assert.Equal(1, releases);
        second.SetResult();
        Assert.Null(UnresolvedReason(ownership));
        Assert.Equal(2, releases);
    }

    [Theory]
    [InlineData("{\"status\":\"PASS\"}", false)]
    [InlineData("{\"status\":\"FAIL\",\"pending_file_worker\":\"exit pending\",\"failures\":[\"exit pending\"]}", false)]
    [InlineData("{\"status\":\"FAIL\",\"pending_file_worker\":\"exit pending\",\"failures\":[\"evaluation outcome is unconfirmed\",\"exit pending\"]}", true)]
    [InlineData("{\"status\":\"FAIL\"}", true)]
    public void OnlyAnIndependentlyTrackedWorkerFailureCanClearOnLateExit(string json, bool permanent)
    {
        var type = Production.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeRuns", true)!;
        var result = type.GetMethod("NeedsPermanentCleanupHold", Static)!.Invoke(null,
            [System.Text.Json.Nodes.JsonNode.Parse(json)!.AsObject()]);
        Assert.Equal(permanent, result);
    }

    [Fact]
    public void AFailedExitObserverIsNotEvidenceOfExit()
    {
        var ownership = NewOwnership();
        bool released = false;
        Retain(ownership, "unconfirmed", Task.FromException(new IOException("observation unavailable")), () => released = true);
        Assert.False(released);
        Assert.Equal("unconfirmed", UnresolvedReason(ownership));
    }

    [Fact]
    public async Task TheWorkerBodyRefusesAPathItWasNotGivenAsAbsolute()
    {
        await using var input = new MemoryStream(Request("relative.json", 4096));
        await using var output = new MemoryStream();
        await InvokeWorkerBody(input, output);

        var frame = output.ToArray();
        Assert.Equal(4, frame[0]);
        int length = BinaryPrimitives.ReadInt32LittleEndian(frame.AsSpan(1));
        Assert.Equal(frame.Length - 5, length);
        Assert.Contains("not an absolute local Linux path", Encoding.UTF8.GetString(frame, 5, length), StringComparison.Ordinal);
    }

    [Fact]
    public async Task AWorkerFrameAboveThePathBoundIsRefusedRatherThanAllocated()
    {
        var header = new byte[8];
        BinaryPrimitives.WriteInt32LittleEndian(header, 8193);
        BinaryPrimitives.WriteInt32LittleEndian(header.AsSpan(4), 4096);
        await using var input = new MemoryStream(header);
        await using var output = new MemoryStream();
        await InvokeWorkerBody(input, output).WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal(0, output.Length);
    }

    [Fact]
    public void ThePathBoundCountsUtf8BytesNotCharacters()
    {
        // 4097 characters would fit a character bound of 8192; its 8193 UTF-8 bytes do not.
        var refused = Assert.Throws<TargetInvocationException>(() => Request("/" + new string('я', 4096), 4096));
        Assert.IsType<IOException>(refused.InnerException);
        // One multi-byte character fewer stays inside the same bound and still builds a frame.
        var accepted = Request("/" + new string('я', 4095), 4096);
        Assert.Equal(8 + 8191, accepted.Length);
    }

    [Fact]
    public void ABudgetOutsideTheFrameBoundIsRefusedRatherThanSent()
    {
        Assert.IsType<IOException>(Assert.Throws<TargetInvocationException>(() => Request("/tmp/state.json", 0)).InnerException);
        Assert.IsType<IOException>(Assert.Throws<TargetInvocationException>(
            () => Request("/tmp/state.json", 16 * 1024 * 1024 + 1)).InnerException);
    }

    [Fact]
    public void AnUnchangedFileIsReadAtItsSampledSizeWithoutASecondRead()
    {
        var bytes = """{"state":1}"""u8.ToArray();
        var (ok, content, refusal) = ReadBounded(new MemoryStream(bytes), 4096);
        Assert.True(ok);
        Assert.Empty(refusal);
        Assert.Equal(bytes.Length, content.Length);
        Assert.Equal(bytes, content);
    }

    [Fact]
    public void ANewlineAppendedWithinTheBudgetIsContentNotAnOversizedFile()
    {
        // The sampled size is one byte short of what the stream really holds: an ordinary writer
        // appended a newline after the sample. That byte is content, not an oversized file.
        var actual = """{"state":1}\n"""u8.ToArray();
        var (ok, content, _) = ReadBounded(new SampleLengthStream(actual, actual.Length - 1), 4096);
        Assert.True(ok);
        Assert.Equal(actual, content);
    }

    [Fact]
    public void AFileExactlyAtTheBudgetIsAcceptedAndOneByteMoreIsRefused()
    {
        var atBudget = new byte[64];
        Array.Fill(atBudget, (byte)' ');
        var (ok, content, _) = ReadBounded(new MemoryStream(atBudget), 64);
        Assert.True(ok);
        Assert.Equal(atBudget, content);

        // The stream reports the budget but holds one more byte: the extra byte is what decides.
        var (refused, _, refusal) = ReadBounded(new SampleLengthStream(new byte[65], 64), 64);
        Assert.False(refused);
        Assert.Contains("exceeds 64 bytes", refusal, StringComparison.Ordinal);
    }

    [Fact]
    public void AFileThatGrowsAfterTheSampleIsReadToItsRealEnd()
    {
        var grown = new byte[9000];
        Array.Fill(grown, (byte)'x');
        var (ok, content, _) = ReadBounded(new SampleLengthStream(grown, 32), 16384);
        Assert.True(ok);
        Assert.Equal(9000, content.Length);
        Assert.Equal(grown, content);
    }

    [Fact]
    public void ASampledSizeAboveTheBudgetIsRefusedBeforeTheAllocation()
    {
        // The sampled length itself is above the budget, so nothing is allocated for content.
        var (ok, content, refusal) = ReadBounded(new SampleLengthStream(new byte[4097], 4097), 4096);
        Assert.False(ok);
        Assert.Empty(content);
        Assert.Contains("exceeds 4096 bytes", refusal, StringComparison.Ordinal);
    }

    [Fact]
    public async Task AReplyWhoseContentExactlyFillsTheBudgetIsAccepted()
    {
        var content = new byte[64];
        var reply = await ReadReply(new StaticStream(OkReply("/dev/shm/a.json", content)), 64);
        Assert.Equal(0, ReplyStatus(reply));
        Assert.Equal(content, ReplyContent(reply));
    }

    [Fact]
    public async Task AReplyWhoseContentExceedsTheBudgetIsRefusedBeforeItsBodyIsRead()
    {
        // Header and path are present, the body is not: only the content bound can refuse this,
        // so a body read attempted first would surface as a truncated stream instead.
        var failure = await Assert.ThrowsAsync<IOException>(() =>
            ReadReply(new StaticStream(OkHeaderOnly("/dev/shm/a.json", contentLength: 65)), 64));
        Assert.Contains("content bound", failure.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task AFailureMessageIsBoundedByTheMessageCapNotTheFileBudget()
    {
        var accepted = await ReadReply(new StaticStream(FailureReply(new byte[512])), 16 * 1024 * 1024);
        Assert.Equal(4, ReplyStatus(accepted));
        Assert.Equal(512, ReplyMessage(accepted).Length);

        var refused = await Assert.ThrowsAsync<IOException>(() =>
            ReadReply(new StaticStream(FailureReplyHeader(513)), 16 * 1024 * 1024));
        Assert.Contains("message bound", refused.Message, StringComparison.Ordinal);
    }

    [Fact]
    public async Task ARefusedOversizedPathDoesNotPoisonTheNextOrdinaryRead()
    {
        const string resolved = "/dev/shm/state.json";
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        requests.OnDispose = () => exit.TrySetResult();
        var ownership = NewOwnership();
        var session = CreateSession(requests, new StaticStream(OkReply(resolved, """{"state":1}"""u8)), exit.Task,
            terminate: null, () => { }, TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1), ownership);

        var refused = await Assert.ThrowsAnyAsync<Exception>(() =>
            Observe(session, "/" + new string('a', 8192), 4096, CancellationToken.None));
        Assert.Equal("System.IO.IOException", refused.GetType().FullName);
        // The worker was neither written to nor closed by the refused path.
        Assert.Empty(requests.Captured.ToArray());
        Assert.False(requests.Disposed);
        Assert.Null(UnresolvedReason(ownership));

        var (bytes, path) = await Observe(session, resolved, 4096, CancellationToken.None);
        Assert.Equal("""{"state":1}"""u8.ToArray(), bytes);
        Assert.Equal(resolved, path);
        // Exactly one frame reached the pipe, and it was the valid one.
        var written = requests.Captured.ToArray();
        Assert.Equal(8 + Encoding.UTF8.GetByteCount(resolved), written.Length);
        Assert.Null(ReadCleanupFailure(session));
        await DisposeAsync(session);
    }

    [Fact]
    public async Task TheWorkerBodyExitsOnParentShutdownWithoutWritingAValue()
    {
        await using var input = new MemoryStream();
        await using var output = new MemoryStream();
        // The parent closed the request pipe: EOF is the shutdown signal, not an error.
        await InvokeWorkerBody(input, output).WaitAsync(TimeSpan.FromSeconds(5));
        Assert.Equal(0, output.Length);
    }

    private static readonly WorkerReleases sessions = new();

    private static byte[] Request(string path, int maximumBytes) =>
        (byte[])Wire.GetMethod("Request", Static)!.Invoke(null, [path, maximumBytes])!;

    private static object Reply(byte status, string message)
    {
        var type = Wire.GetNestedType("Reply", BindingFlags.NonPublic | BindingFlags.Public)!;
        // A failure reply carries its bounded text and no resolved path.
        return Activator.CreateInstance(type, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
            null, [status, new byte[0], Encoding.UTF8.GetBytes(message)], null)!;
    }

    private static async Task InvokeWorkerBody(Stream input, Stream output) =>
        await (Task)Wire.GetMethod("RunWorkerBodyAsync", Static)!.Invoke(null, [input, output])!;

    private static byte[] OkReply(string resolvedPath, ReadOnlySpan<byte> content)
    {
        var resolved = Encoding.UTF8.GetBytes(resolvedPath);
        var frame = new byte[5 + 4 + resolved.Length + content.Length];
        frame[0] = 0;
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(1), 4 + resolved.Length + content.Length);
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(5), resolved.Length);
        resolved.CopyTo(frame, 9);
        content.CopyTo(frame.AsSpan(9 + resolved.Length));
        return frame;
    }

    private static object NewOwnership() => Activator.CreateInstance(Ownership, nonPublic: true)!;

    /// <summary>Invokes the worker's bounded read directly, so the sampled size and the budget are pinned without a real file.</summary>
    private static (bool Ok, byte[] Content, string Refusal) ReadBounded(Stream stream, int maximumBytes)
    {
        var arguments = new object?[] { stream, maximumBytes, null, null };
        bool ok = (bool)Wire.GetMethod("TryReadBounded", Static)!.Invoke(null, arguments)!;
        return (ok, (byte[])arguments[2]!, (string)arguments[3]!);
    }

    private static async Task<object> ReadReply(Stream replies, int maximumBytes)
    {
        var read = (Task)Wire.GetMethod("ReadReplyAsync", Static)!
            .Invoke(null, [replies, maximumBytes, CancellationToken.None])!;
        await read.ConfigureAwait(false);
        return read.GetType().GetProperty("Result")!.GetValue(read)!;
    }

    private static byte ReplyStatus(object reply) => (byte)ReplyType().GetProperty("Status")!.GetValue(reply)!;

    private static byte[] ReplyContent(object reply) => (byte[])ReplyType().GetProperty("Content")!.GetValue(reply)!;

    private static byte[] ReplyMessage(object reply) => (byte[])ReplyType().GetProperty("Message", Instance)!.GetValue(reply)!;

    private static Type ReplyType() => Wire.GetNestedType("Reply", BindingFlags.NonPublic | BindingFlags.Public)!;

    /// <summary>A success reply header and path with a declared body the stream does not hold.</summary>
    private static byte[] OkHeaderOnly(string resolvedPath, int contentLength)
    {
        var resolved = Encoding.UTF8.GetBytes(resolvedPath);
        var frame = new byte[5 + 4 + resolved.Length];
        frame[0] = 0;
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(1), 4 + resolved.Length + contentLength);
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(5), resolved.Length);
        resolved.CopyTo(frame, 9);
        return frame;
    }

    private static byte[] FailureReply(byte[] message)
    {
        var frame = new byte[5 + message.Length];
        frame[0] = 4;
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(1), message.Length);
        message.CopyTo(frame, 5);
        return frame;
    }

    private static byte[] FailureReplyHeader(int declaredLength)
    {
        var frame = new byte[5];
        frame[0] = 4;
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(1), declaredLength);
        return frame;
    }

    private static string? UnresolvedReason(object ownership) =>
        (string?)Ownership.GetProperty("UnresolvedReason", Instance)!.GetValue(ownership);

    private static bool Retain(object ownership, string reason, Task exit, Action release) =>
        (bool)Ownership.GetMethod("Retain", Instance)!.Invoke(ownership, [reason, exit, release])!;

    private static object CreateSession(Stream requests, Stream replies, Task exit, Func<Task>? terminate,
        Action release, TimeSpan observationDeadline, TimeSpan cleanupDeadline) =>
        CreateSession(requests, replies, exit, terminate, release, observationDeadline, cleanupDeadline, NewOwnership());

    private static object CreateSession(Stream requests, Stream replies, Task exit, Func<Task>? terminate,
        Action release, TimeSpan observationDeadline, TimeSpan cleanupDeadline, object ownership) =>
        Activator.CreateInstance(Session, Instance, null,
            [requests, replies, exit, terminate, release, ownership, observationDeadline, cleanupDeadline], null)!;

    private static string? ReadCleanupFailure(object session) =>
        (string?)Session.GetProperty("CleanupFailure", Instance)!.GetValue(session);

    private static async Task DisposeAsync(object session)
    {
        var disposal = Session.GetMethod("DisposeAsync", BindingFlags.Instance | BindingFlags.Public)!
            .Invoke(session, null)!;
        await ((ValueTask)disposal).ConfigureAwait(false);
    }

    private static async Task<(byte[] Bytes, string ResolvedPath)> Observe(object session, string path, int maximumBytes,
        CancellationToken cancellationToken)
    {
        var exchange = (Task)Session.GetMethod("ObserveAsync", Instance)!
            .Invoke(session, [path, maximumBytes, cancellationToken])!;
        await exchange.ConfigureAwait(false);
        var result = exchange.GetType().GetProperty("Result")!.GetValue(exchange)!;
        var type = result.GetType();
        return ((byte[])type.GetField("Item1")!.GetValue(result)!, (string)type.GetField("Item2")!.GetValue(result)!);
    }

    // Reads through a getter: a captured value would poll a snapshot that never changes.
    private static Task WaitForReleased(Func<int> released, int expected) => WaitForValue(released, expected);

    private static async Task WaitForValue(Func<int> read, int expected)
    {
        var clock = Stopwatch.StartNew();
        while (read() < expected && clock.Elapsed < TimeSpan.FromSeconds(5)) await Task.Delay(10);
        Assert.Equal(expected, read());
    }

    private sealed class WorkerReleases
    {
        internal int DisposeCount;
    }

    /// <summary>Captures the parent's requests; disposing it is the shutdown signal a real child sees as EOF.</summary>
    private sealed class CaptureStream : Stream
    {
        private readonly MemoryStream _written = new();

        internal Action? OnDispose { get; set; }
        /// <summary>Completes once one whole request frame has been written through this pipe.</summary>
        internal TaskCompletionSource Written { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal int DisposeCount { get; private set; }
        internal bool Disposed => DisposeCount != 0;
        internal ReadOnlySpan<byte> Captured => _written.GetBuffer().AsSpan(0, (int)_written.Length);

        public override bool CanRead => false;
        public override bool CanSeek => false;
        public override bool CanWrite => true;
        public override long Length => _written.Length;
        public override long Position { get => _written.Position; set => throw new NotSupportedException(); }
        public override void Flush() { }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count)
        {
            _written.Write(buffer, offset, count);
            Written.TrySetResult();
        }
        public override void Write(ReadOnlySpan<byte> buffer)
        {
            _written.Write(buffer);
            Written.TrySetResult();
        }
        public override Task WriteAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken)
        {
            Write(buffer, offset, count);
            return Task.CompletedTask;
        }
        public override ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default)
        {
            Write(buffer.Span);
            return ValueTask.CompletedTask;
        }

        protected override void Dispose(bool disposing)
        {
            DisposeCount++;
            if (disposing) OnDispose?.Invoke();
            base.Dispose(disposing);
        }
    }

    /// <summary>A reply pipe holding prepared frames; an exhausted pipe ends like a closed child pipe.</summary>
    private sealed class StaticStream(byte[] data) : Stream
    {
        private int _offset;

        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => data.Length;
        public override long Position { get => _offset; set => throw new NotSupportedException(); }
        public override void Flush() { }
        public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));
        public override int Read(Span<byte> buffer)
        {
            int count = Math.Min(buffer.Length, data.Length - _offset);
            if (count <= 0) return 0;
            data.AsSpan(_offset, count).CopyTo(buffer);
            _offset += count;
            return count;
        }
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
            => ValueTask.FromResult(Read(buffer.Span));
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    /// <summary>Several framed replies over one pipe, drained in order.</summary>
    private sealed class QueueStream(byte[] data) : Stream
    {
        private readonly StaticStream _inner = new(data);

        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => _inner.Length;
        public override long Position { get => _inner.Position; set => throw new NotSupportedException(); }
        public override void Flush() { }
        public override int Read(byte[] buffer, int offset, int count) => _inner.Read(buffer.AsSpan(offset, count));
        public override int Read(Span<byte> buffer) => _inner.Read(buffer);
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
            => ValueTask.FromResult(_inner.Read(buffer.Span));
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    /// <summary>
    /// A read-only stream whose reported length is deliberately not the number of bytes it holds,
    /// which is what a file changed between the sample and the read looks like to the reader.
    /// </summary>
    private sealed class SampleLengthStream(byte[] data, long reportedLength) : Stream
    {
        private int _offset;

        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => reportedLength;
        public override long Position { get => _offset; set => throw new NotSupportedException(); }
        public override void Flush() { }
        public override int Read(byte[] buffer, int offset, int count) => Read(buffer.AsSpan(offset, count));
        public override int Read(Span<byte> buffer)
        {
            int count = Math.Min(buffer.Length, data.Length - _offset);
            if (count <= 0) return 0;
            data.AsSpan(_offset, count).CopyTo(buffer);
            _offset += count;
            return count;
        }
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
            => ValueTask.FromResult(Read(buffer.Span));
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    /// <summary>A reply pipe whose read never completes, the managed shape of an inert kernel wait.</summary>
    private sealed class InertStream : Stream
    {
        private readonly TaskCompletionSource _never = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
        public override void Flush() { }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            await _never.Task.ConfigureAwait(false);
            return 0;
        }
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }

    /// <summary>A reply pipe that reports the child's exit as a closed reader.</summary>
    private sealed class EndOfStreamReply : Stream
    {
        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => 0;
        public override long Position { get => 0; set => throw new NotSupportedException(); }
        public override void Flush() { }
        public override int Read(byte[] buffer, int offset, int count) => 0;
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
            => ValueTask.FromResult(0);
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
    }
}
