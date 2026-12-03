using System.Buffers.Binary;
using System.Diagnostics;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Text;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// The Linux observation worker boundary, driven without starting any process: the reply pipe,
/// the exit waiter and the terminate action are synthetic. What is pinned here is the parent's
/// side of the contract — one bounded request frame, the current wire outcomes, a deadline that
/// is enforced before the reply is trusted, and cleanup that stays unconfirmed until the exit is
/// observed.
/// </summary>
public sealed class LinuxFileObservationWorkerTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;

    private static readonly Assembly Production = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    private static readonly Type Wire = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationWire", throwOnError: true)!;

    private static readonly Type Session = Production.GetType(
        "NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationSession", throwOnError: true)!;

    [Fact]
    public void RequestFrameCarriesTheBoundPathAndBudget()
    {
        var frame = (byte[])Wire.GetMethod("Request", Static)!.Invoke(null, ["/tmp/state.json", 4096])!;
        var path = Encoding.UTF8.GetBytes("/tmp/state.json");
        Assert.Equal(8 + path.Length, frame.Length);
        Assert.Equal(path.Length, BinaryPrimitives.ReadInt32LittleEndian(frame));
        Assert.Equal(4096, BinaryPrimitives.ReadInt32LittleEndian(frame.AsSpan(4)));
        Assert.Equal(path, frame[8..]);
    }

    [Theory]
    [InlineData(1, "NetCoreDbg.Mcp.Stateless.DebugAdapter.NotRegularJsonFileException", "Path is not a regular file.")]
    [InlineData(2, "System.IO.FileNotFoundException", "JSON file not found.")]
    [InlineData(3, "System.IO.DirectoryNotFoundException", "JSON input directory not found.")]
    [InlineData(4, "System.IO.IOException", "Could not open the JSON file.")]
    public void WireOutcomesKeepTheirExistingMeaning(int status, string exceptionType, string message)
    {
        var failure = (Exception)Wire.GetMethod("Failure", Static)!
            .Invoke(null, [(byte)status, Encoding.UTF8.GetBytes(message), "/tmp/state.json"])!;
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
            TimeSpan.FromSeconds(5),
            TimeSpan.FromSeconds(1));

        var (bytes, path) = await Observe(session, "/dev/shm/native-json.json", 4096, CancellationToken.None);

        Assert.Equal("""{"state":1}"""u8.ToArray(), bytes);
        Assert.Equal(resolved, path);
        var written = requests.Captured.ToArray();
        Assert.Equal(8 + Encoding.UTF8.GetByteCount("/dev/shm/native-json.json"), written.Length);
        Assert.Equal(4096, BinaryPrimitives.ReadInt32LittleEndian(written.AsSpan(4)));
        Assert.Null(ReadCleanupFailure(session));
        await DisposeAsync(session);
    }

    [Fact]
    public async Task TheSameSessionServesEveryProbeOfOnePlan()
    {
        var requests = new CaptureStream();
        var first = OkReply("/dev/shm/a.json", "1"u8);
        var replies = new QueueStream([.. first, .. OkReply("/dev/shm/b.json", "2"u8)]);
        var session = CreateSession(requests, replies, new TaskCompletionSource().Task, null,
            TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1));

        Assert.Equal("1"u8.ToArray(), (await Observe(session, "/dev/shm/a.json", 4096, CancellationToken.None)).Bytes);
        Assert.Equal("2"u8.ToArray(), (await Observe(session, "/dev/shm/b.json", 4096, CancellationToken.None)).Bytes);
        await DisposeAsync(session);
    }

    [Fact]
    public async Task DeadlineAtAnInertWaitReturnsNoValueAndTerminatesOnlyTheRetainedChild()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var terminated = 0;
        var session = CreateSession(
            requests,
            new InertStream(),
            exit.Task,
            () =>
            {
                Interlocked.Increment(ref terminated);
                exit.TrySetResult();
                return Task.CompletedTask;
            },
            TimeSpan.FromMilliseconds(250),
            TimeSpan.FromSeconds(1));

        var clock = Stopwatch.StartNew();
        var failure = await Assert.ThrowsAnyAsync<Exception>(() => Observe(session, "/dev/shm/blocked.json", 4096, CancellationToken.None));
        clock.Stop();

        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationTimeoutException", failure.GetType().FullName);
        Assert.Contains("no value was returned", failure.Message, StringComparison.Ordinal);
        Assert.Equal(1, Volatile.Read(ref terminated));
        Assert.InRange(clock.ElapsedMilliseconds, 1, 5000);
        // The exit was observed, so this ownership is closed rather than merely abandoned.
        Assert.Null(ReadCleanupFailure(session));
        await DisposeAsync(session);
    }

    [Fact]
    public async Task CancellationBeforePathWorkSendsNoRequest()
    {
        var requests = new CaptureStream();
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        requests.OnDispose = () => exit.TrySetResult();
        var session = CreateSession(requests, new InertStream(), exit.Task, null,
            TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1));
        using var cancelled = new CancellationTokenSource();
        cancelled.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Observe(session, "/dev/shm/state.json", 4096, cancelled.Token));
        Assert.Empty(requests.Captured.ToArray());
        await DisposeAsync(session);
    }

    [Fact]
    public async Task UnexpectedWorkerExitMakesThePathUnobservableWithoutAValue()
    {
        var requests = new CaptureStream();
        var session = CreateSession(requests, new EndOfStreamReply(), Task.CompletedTask, null,
            TimeSpan.FromSeconds(2), TimeSpan.FromSeconds(1));

        var failure = await Assert.ThrowsAnyAsync<Exception>(() => Observe(session, "/dev/shm/state.json", 4096, CancellationToken.None));
        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxFileObservationUnavailableException", failure.GetType().FullName);
        await DisposeAsync(session);
    }

    [Fact]
    public async Task ParentShutdownClosesThePipeAndConfirmsTheExitWithoutSignalling()
    {
        var exit = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var requests = new CaptureStream { OnDispose = () => exit.TrySetResult() };
        var signalled = false;
        var session = CreateSession(requests, new InertStream(), exit.Task,
            terminate: () => { signalled = true; return Task.CompletedTask; },
            TimeSpan.FromSeconds(5), TimeSpan.FromSeconds(1));

        await DisposeAsync(session).WaitAsync(TimeSpan.FromSeconds(5));
        Assert.True(requests.Disposed);
        Assert.False(signalled);
        Assert.Null(ReadCleanupFailure(session));
    }

    [Fact]
    public async Task AnExitThatIsNeverObservedIsReportedAsUnconfirmedAndDoesNotHangDisposal()
    {
        var requests = new CaptureStream();
        var session = CreateSession(requests, new InertStream(), new TaskCompletionSource().Task,
            terminate: () => Task.CompletedTask, TimeSpan.FromSeconds(2), TimeSpan.FromMilliseconds(200));

        var clock = Stopwatch.StartNew();
        await DisposeAsync(session).WaitAsync(TimeSpan.FromSeconds(5));
        clock.Stop();

        Assert.Contains("did not report exit", ReadCleanupFailure(session) ?? "", StringComparison.Ordinal);
        Assert.InRange(clock.ElapsedMilliseconds, 1, 3000);
        GC.KeepAlive(session);
    }

    [Fact]
    public async Task TheWorkerBodyRefusesAPathItWasNotGivenAsAbsolute()
    {
        await using var input = new MemoryStream(Frame("relative.json", 4096));
        await using var output = new MemoryStream();
        await InvokeWorkerBody(input, output);

        Assert.Equal(4, output.ToArray()[0]);
        var payload = output.ToArray()[1..];
        Assert.Equal(payload.Length - 4, BinaryPrimitives.ReadInt32LittleEndian(payload));
        Assert.Contains("not an absolute local Linux path", Encoding.UTF8.GetString(payload, 4, payload.Length - 4),
            StringComparison.Ordinal);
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

    private static async Task InvokeWorkerBody(Stream input, Stream output) =>
        await (Task)Wire.GetMethod("RunWorkerBodyAsync", Static)!.Invoke(null, [input, output])!;

    private static byte[] Frame(string path, int maximumBytes) => (byte[])Wire
        .GetMethod("Request", Static)!.Invoke(null, [path, maximumBytes])!;

    private static byte[] OkReply(string resolvedPath, ReadOnlySpan<byte> content)
    {
        var resolved = Encoding.UTF8.GetBytes(resolvedPath);
        var payload = new byte[4 + resolved.Length + content.Length];
        BinaryPrimitives.WriteInt32LittleEndian(payload, resolved.Length);
        resolved.CopyTo(payload, 4);
        content.CopyTo(payload.AsSpan(4 + resolved.Length));
        var frame = new byte[5 + payload.Length];
        frame[0] = 0;
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(1), payload.Length);
        payload.CopyTo(frame, 5);
        return frame;
    }

    private static object CreateSession(Stream requests, Stream replies, Task exit, Func<Task>? terminate,
        TimeSpan observationDeadline, TimeSpan cleanupDeadline) =>
        Activator.CreateInstance(Session, Instance, null,
            [requests, replies, exit, terminate, observationDeadline, cleanupDeadline], null)!;

    private static async Task DisposeAsync(object session)
    {
        var disposal = Session.GetMethod("DisposeAsync", BindingFlags.Instance | BindingFlags.Public)!
            .Invoke(session, null)!;
        await ((ValueTask)disposal).ConfigureAwait(false);
    }

    private static string? ReadCleanupFailure(object session) =>
        (string?)Session.GetProperty("CleanupFailure", Instance)!.GetValue(session);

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

    /// <summary>Captures the parent's requests; disposing it is the shutdown signal a real child sees as EOF.</summary>
    private sealed class CaptureStream : Stream
    {
        private readonly MemoryStream _written = new();

        internal Action? OnDispose { get; set; }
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
        public override void Write(byte[] buffer, int offset, int count) => _written.Write(buffer, offset, count);
        public override void Write(ReadOnlySpan<byte> buffer) => _written.Write(buffer);
        public override Task WriteAsync(byte[] buffer, int offset, int count, CancellationToken cancellationToken)
        { _written.Write(buffer, offset, count); return Task.CompletedTask; }
        public override ValueTask WriteAsync(ReadOnlyMemory<byte> buffer, CancellationToken cancellationToken = default)
        { _written.Write(buffer.Span); return ValueTask.CompletedTask; }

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
