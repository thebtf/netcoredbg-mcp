using System.Buffers.Binary;
using System.ComponentModel;
using System.Diagnostics;
using System.Text;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LinuxFileObservationTimeoutException(string message) : IOException(message);

internal sealed class LinuxFileObservationUnavailableException(string message) : IOException(message);

internal static class FileJsonDiagnosticAlias
{
    private const string Latest = "diagnostic-latest.json";

    internal static bool Matches(string path) => Path.GetFileName(path) == Latest;

    internal static FileStream Open(string path, int maximumBytes, CancellationToken token, out string resolved)
    {
        var parent = Path.GetDirectoryName(path)!;
        if (OperatingSystem.IsLinux() && parent.Split('/').Any(static part => part is "." or ".."))
            throw new IOException("The diagnostic alias requires an ordinary local directory.");
        token.ThrowIfCancellationRequested();
        using var root = PinnedFrameSourceRoot.TryOpen(parent)
            ?? throw new IOException("The diagnostic alias directory could not be safely accessed.");
        parent = Path.TrimEndingDirectorySeparator(Path.GetFullPath(parent));
        resolved = Path.Combine(parent, Latest);
        try { return root.OpenFile(resolved, maximumBytes); }
        catch (IOException exception) when (exception is FileNotFoundException ||
            OperatingSystem.IsWindows() && exception.InnerException is Win32Exception { NativeErrorCode: 2 })
        {
            token.ThrowIfCancellationRequested();
            var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
            var selected = root.FindNewestDiagnostic(parent, name => name != Latest &&
                name.StartsWith("diagnostic-", comparison) && name.EndsWith(".json", comparison),
                since: null, maximumBytes, open: true, token);
            if (selected is not { } winner) throw new FileNotFoundException("JSON file not found.", resolved);
            resolved = winner.Path;
            return winner.File!;
        }
    }
}

/// <summary>
/// A path lookup, metadata read or file read on Unix can block inside the kernel where no
/// managed deadline reaches it. The bounded observation of a single regular file therefore
/// runs in a child of this same executable: same assembly, private
/// pipes, one fixed operation. The parent keeps ownership of that child and reports cleanup as
/// unconfirmed until it observes the exit. A session starts its child on the first probe, so one
/// runtime smoke run with several file probes pays for one process, not one per expression.
/// </summary>
internal static class LinuxFileObservationWire
{
    internal static bool Supported => LinuxRegularJsonFile.Supported || DarwinRegularJsonFile.Supported;

    internal const string WorkerArgument = "--linux-file-observation-worker";
    internal const int MaximumFileBytes = 16 * 1024 * 1024;
    internal const int MaximumPathBytes = 8192;
    internal const int MaximumMessageBytes = 512;

    internal const byte Ok = 0;
    internal const byte NotRegular = 1;
    internal const byte Missing = 2;
    internal const byte MissingDirectory = 3;
    internal const byte Failed = 4;
    private const byte InvalidProjectPath = 5;
    private const byte InvalidPlanPath = 6;
    private const int TimestampSize = 16;
    internal const int ArtifactPresence = 0;

    internal static byte[] Request(string path, int maximumBytes) => WriteRequest(path, maximumBytes, null);

    internal static byte[] WriteRequest(string path, int maximumBytes, string? project)
    {
        // The byte count is checked before the frame exists, so a path that cannot fit the wire
        // allocates nothing on either side of the exchange.
        int projectLength = project is null ? 0 : Encoding.UTF8.GetByteCount(project) + 1;
        int pathLength = Encoding.UTF8.GetByteCount(path);
        if (pathLength == 0 || pathLength + projectLength > MaximumPathBytes ||
            project is not null && (projectLength == 1 || project.Contains('\0') || path.Contains('\0')))
            throw new IOException("The JSON path exceeds the file observation frame bound.");
        // The budget is part of the frame: refusing it here keeps it from becoming a request the
        // worker drops, which would only surface later as an unanswered reply.
        if (maximumBytes is < 0 or > MaximumFileBytes || maximumBytes == ArtifactPresence && project is null)
            throw new IOException("The JSON file budget exceeds the file observation frame bound.");
        int total = pathLength + projectLength;
        var frame = new byte[8 + total];
        // Negative length tags the scoped operation. It never falls back to the absolute-path reader.
        BinaryPrimitives.WriteInt32LittleEndian(frame, project is null ? total : -total);
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(4), maximumBytes);
        if (project is not null) Encoding.UTF8.GetBytes(project, frame.AsSpan(8, projectLength - 1));
        Encoding.UTF8.GetBytes(path, frame.AsSpan(8 + projectLength));
        return frame;
    }

    internal static Task<Reply> ReadReplyAsync(Stream replies, int maximumBytes, CancellationToken cancellationToken) =>
        ReadResponseAsync(replies, maximumBytes, scoped: false, cancellationToken);

    internal static async Task<Reply> ReadResponseAsync(Stream replies, int maximumBytes, bool scoped, CancellationToken cancellationToken)
    {
        var header = new byte[5];
        await replies.ReadExactlyAsync(header, cancellationToken).ConfigureAwait(false);
        var status = header[0];
        int length = BinaryPrimitives.ReadInt32LittleEndian(header.AsSpan(1));
        if (length < 0)
            throw new IOException("The file observation reply exceeded its bound.");
        if (status != Ok)
        {
            // A failure reply carries only its bounded message, so its cap is the message cap and
            // not the file bound: a claimed length above it is refused before anything is allocated.
            if (length > MaximumMessageBytes)
                throw new IOException("The file observation reply exceeded its message bound.");
            var message = new byte[length];
            if (length != 0) await replies.ReadExactlyAsync(message, cancellationToken).ConfigureAwait(false);
            return new Reply(status, [], message);
        }
        int prefixSize = 4 + (scoped ? TimestampSize : 0);
        if (length < prefixSize + 1 || length > prefixSize + MaximumPathBytes + maximumBytes)
            throw new IOException("The file observation reply exceeded its bound.");
        // Sized from the declared lengths before allocation: one array per piece, no body copy.
        var prefix = new byte[prefixSize];
        await replies.ReadExactlyAsync(prefix, cancellationToken).ConfigureAwait(false);
        int resolvedLength = BinaryPrimitives.ReadInt32LittleEndian(prefix);
        if (resolvedLength is <= 0 or > MaximumPathBytes || resolvedLength > length - prefixSize)
            throw new IOException("The file observation reply carried an invalid path.");
        int contentLength = length - prefixSize - resolvedLength;
        // The content is bounded on its own, not only through its sum with the path, so a file of
        // exactly maximumBytes passes both checks and one byte above it fails the second.
        if (contentLength > maximumBytes)
            throw new IOException("The file observation reply exceeded its content bound.");
        var resolved = new byte[resolvedLength];
        await replies.ReadExactlyAsync(resolved, cancellationToken).ConfigureAwait(false);
        var content = new byte[contentLength];
        if (content.Length != 0) await replies.ReadExactlyAsync(content, cancellationToken).ConfigureAwait(false);
        if (!scoped) return new Reply(status, resolved, content);
        var modified = new DarwinRegularJsonFile.DiagnosticTimestamp(BinaryPrimitives.ReadInt64LittleEndian(prefix.AsSpan(4)),
            BinaryPrimitives.ReadInt64LittleEndian(prefix.AsSpan(12)));
        if (modified.Nanoseconds is < 0 or >= 1_000_000_000)
            throw new IOException("The diagnostic observation reply carried an invalid modification time.");
        return new Reply(status, resolved, content) { Modified = modified };
    }

    internal static Exception Failure(Reply reply, string path) => reply.Status switch
    {
        NotRegular => new NotRegularJsonFileException(),
        Missing => new FileNotFoundException("JSON file not found.", path),
        MissingDirectory => new DirectoryNotFoundException("JSON input directory not found."),
        InvalidPlanPath => new ArgumentException(Encoding.UTF8.GetString(reply.Message)),
        InvalidProjectPath => new ArgumentException(LinuxRegularJsonFile.Supported
            ? "project root is not available for scoped reads"
            : "The diagnostic path or project root is not available for a scoped read."),
        _ => new IOException(reply.Message.Length is > 0 and <= MaximumMessageBytes
            ? Encoding.UTF8.GetString(reply.Message)
            : "Could not open the JSON file."),
    };

    /// <summary>The worker body: bounded frames over the inherited pipes, exit when the parent closes them.</summary>
    internal static async Task RunAsync()
    {
        using var input = Console.OpenStandardInput();
        using var output = Console.OpenStandardOutput();
        await RunWorkerBodyAsync(input, output).ConfigureAwait(false);
    }

    /// <summary>The worker body: one bounded frame in, one bounded frame out, exit on parent shutdown or EOF.</summary>
    internal static async Task RunWorkerBodyAsync(Stream input, Stream output)
    {
        var header = new byte[8];
        PinnedFrameSourceRoot? diagnosticRoot = null;
        string? diagnosticProject = null;
        try
        {
            while (true)
            {
                if (!await TryReadAsync(input, header).ConfigureAwait(false)) return;
                int length = BinaryPrimitives.ReadInt32LittleEndian(header);
                int maximumBytes = BinaryPrimitives.ReadInt32LittleEndian(header.AsSpan(4));
                if (length == 0 || length < -MaximumPathBytes || length > MaximumPathBytes ||
                    maximumBytes is < 0 or > MaximumFileBytes || maximumBytes == ArtifactPresence && length > 0) return;
                var pathBytes = new byte[Math.Abs(length)];
                await input.ReadExactlyAsync(pathBytes).ConfigureAwait(false);
                string target = Encoding.UTF8.GetString(pathBytes);
                var observed = length < 0 ? ObserveScoped(target, maximumBytes, ref diagnosticProject, ref diagnosticRoot)
                    : Observe(target, maximumBytes);
                int prefixSize = observed.Resolved.Length == 0 ? 0 : 4 + (length < 0 ? TimestampSize : 0);
                int bodyLength = prefixSize + observed.Resolved.Length + observed.Content.Length;
                var reply = new byte[5];
                reply[0] = observed.Status;
                BinaryPrimitives.WriteInt32LittleEndian(reply.AsSpan(1), bodyLength);
                await output.WriteAsync(reply).ConfigureAwait(false);
                if (prefixSize != 0)
                {
                    var prefix = new byte[prefixSize];
                    BinaryPrimitives.WriteInt32LittleEndian(prefix, observed.Resolved.Length);
                    if (length < 0)
                    {
                        BinaryPrimitives.WriteInt64LittleEndian(prefix.AsSpan(4), observed.Modified.Seconds);
                        BinaryPrimitives.WriteInt64LittleEndian(prefix.AsSpan(12), observed.Modified.Nanoseconds);
                    }
                    await output.WriteAsync(prefix).ConfigureAwait(false);
                    await output.WriteAsync(observed.Resolved).ConfigureAwait(false);
                }
                if (observed.Content.Length != 0) await output.WriteAsync(observed.Content).ConfigureAwait(false);
                await output.FlushAsync().ConfigureAwait(false);
            }
        }
        finally { diagnosticRoot?.Dispose(); }
    }

    private static async Task<bool> TryReadAsync(Stream input, byte[] buffer)
    {
        int read = await input.ReadAtLeastAsync(buffer, buffer.Length, throwOnEndOfStream: false).ConfigureAwait(false);
        if (read == 0) return false;
        if (read != buffer.Length) throw new InvalidDataException("The file observation request was truncated.");
        return true;
    }

    private static Reply ObserveScoped(string target, int maximumBytes, ref string? diagnosticProject,
        ref PinnedFrameSourceRoot? diagnosticRoot)
    {
        if (!Supported) return FailedReply("Scoped file observation is not supported on this platform.");
        int separator = target.IndexOf('\0');
        if (separator <= 0 || separator == target.Length - 1 || target.AsSpan(separator + 1).Contains('\0'))
            return new Reply(InvalidProjectPath, [], []);
        string project = target[..separator];
        string path = target[(separator + 1)..];
        if (diagnosticProject is not null && diagnosticProject != project) return new Reply(InvalidProjectPath, [], []);
        try
        {
            if (maximumBytes == ArtifactPresence)
            {
                if (diagnosticRoot is null || !LinuxRegularJsonFile.Supported) return new Reply(InvalidProjectPath, [], []);
                return diagnosticRoot.HasDiagnosticArtifact(Path.GetFullPath(path, project))
                    ? new Reply(Ok, Encoding.UTF8.GetBytes(path), []) : new Reply(Missing, [], []);
            }
            diagnosticRoot ??= PinnedFrameSourceRoot.TryOpen(project, allowOverlay: LinuxRegularJsonFile.Supported);
            if (diagnosticRoot is null) return new Reply(InvalidProjectPath, [], []);
            diagnosticProject = project;
            if (LinuxRegularJsonFile.Supported)
            {
                using var source = diagnosticRoot.OpenFile(Path.GetFullPath(path, project), maximumBytes);
                var length = source.Length;
                if (length > maximumBytes) return FailedReply("Scoped file exceeds the read limit.");
                var (seconds, nanos) = LinuxRegularJsonFile.ReadModificationTime(source.SafeFileHandle);
                var bytes = new byte[(int)length];
                source.ReadExactly(bytes);
                if (source.ReadByte() != -1 || LinuxRegularJsonFile.ReadModificationTime(source.SafeFileHandle) != (seconds, nanos))
                    return FailedReply("Scoped file changed during the read.");
                return new Reply(Ok, Encoding.UTF8.GetBytes(path), bytes) { Modified = new(seconds, nanos) };
            }
            var (content, modified) = diagnosticRoot.ReadDarwinDiagnostic(path, maximumBytes);
            return new Reply(Ok, Encoding.UTF8.GetBytes(path), content) { Modified = modified };
        }
        catch (NotRegularJsonFileException) { return new Reply(NotRegular, [], []); }
        catch (FileNotFoundException) { return new Reply(Missing, [], []); }
        catch (DirectoryNotFoundException) { return new Reply(MissingDirectory, [], []); }
        catch (ArgumentException error) when (LinuxRegularJsonFile.Supported)
        { return new Reply(InvalidPlanPath, [], Encoding.UTF8.GetBytes(error.Message)); }
        catch (ArgumentException) { return new Reply(InvalidProjectPath, [], []); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or NotSupportedException or EntryPointNotFoundException)
        {
            return FailedReply(exception.Message);
        }
    }

    private static Reply Observe(string path, int maximumBytes)
    {
        // The parent validates the path form before it writes the frame; this is the worker's
        // own guard against observing anything but one absolute local path name.
        if (path.Length is 0 or > MaximumPathBytes || path[0] != '/' || path.StartsWith("//", StringComparison.Ordinal)
            || path.Contains('\0'))
            return FailedReply("The file observation path is not an absolute local Linux path.");
        if (!Supported) return FailedReply("Regular file observation is not supported on this platform.");
        try
        {
            string resolved;
            using var stream = OperatingSystem.IsMacOS()
                ? DarwinRegularJsonFile.Open(path, out resolved)
                : FileJsonDiagnosticAlias.Matches(path)
                    ? FileJsonDiagnosticAlias.Open(path, maximumBytes, CancellationToken.None, out resolved)
                    : LinuxRegularJsonFile.Open(path, maximumBytes, out resolved);
            var resolvedBytes = Encoding.UTF8.GetBytes(resolved);
            if (resolvedBytes.Length > MaximumPathBytes)
                return FailedReply("The resolved JSON path exceeded its bound.");
            if (!TryReadBounded(stream, maximumBytes, out var content, out var refusal))
                return FailedReply(refusal);
            return new Reply(Ok, resolvedBytes, content);
        }
        catch (NotRegularJsonFileException) { return new Reply(NotRegular, [], []); }
        catch (FileNotFoundException) { return new Reply(Missing, [], []); }
        catch (DirectoryNotFoundException) { return new Reply(MissingDirectory, [], []); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or ArgumentException
            or NotSupportedException or InvalidOperationException or DecoderFallbackException or EntryPointNotFoundException)
        {
            return FailedReply(exception.Message);
        }
    }

    /// <summary>
    /// Reads the file to EOF inside the budget. The size is sampled once and used only as the
    /// first capacity, so a file that changes after the sample is still observed for what it
    /// really holds: appending bytes below the budget is content, and only a real length above
    /// the budget is an oversized file.
    /// </summary>
    internal static bool TryReadBounded(Stream stream, int maximumBytes, out byte[] content, out string refusal)
    {
        content = [];
        refusal = string.Empty;
        // One sample, and it is checked before it is used as an allocation size.
        long sampled = stream.Length;
        if (sampled > maximumBytes)
        {
            refusal = $"File exceeds {maximumBytes} bytes.";
            return false;
        }
        var buffer = new byte[sampled];
        int read = Fill(stream, buffer);
        if (read < buffer.Length)
        {
            // The file shrank after the sample: the bytes it held are the whole content.
            Array.Resize(ref buffer, read);
            content = buffer;
            return true;
        }
        // The sampled length was consumed in full. An unchanged file ends here with the single
        // allocation above and no copy; one byte that is actually present means it grew.
        int probe = stream.ReadByte();
        if (probe < 0)
        {
            content = buffer;
            return true;
        }
        if (read == maximumBytes)
        {
            refusal = $"File exceeds {maximumBytes} bytes.";
            return false;
        }
        // Growth after the sample is the only path that copies, and it copies once per resize.
        Array.Resize(ref buffer, (int)Math.Min(maximumBytes, Math.Max(4096L, (long)read * 2)));
        buffer[read++] = (byte)probe;
        while (true)
        {
            if (read == maximumBytes)
            {
                // At the budget, a single byte decides between "exactly full" and "oversized".
                if (stream.ReadByte() >= 0)
                {
                    refusal = $"File exceeds {maximumBytes} bytes.";
                    return false;
                }
                content = buffer;
                return true;
            }
            if (read == buffer.Length)
                Array.Resize(ref buffer, (int)Math.Min(maximumBytes, (long)read * 2));
            int count = stream.Read(buffer, read, buffer.Length - read);
            if (count <= 0)
            {
                if (read != buffer.Length) Array.Resize(ref buffer, read);
                content = buffer;
                return true;
            }
            read += count;
        }
    }

    private static int Fill(Stream stream, byte[] buffer)
    {
        int read = 0;
        while (read < buffer.Length)
        {
            int count = stream.Read(buffer, read, buffer.Length - read);
            if (count <= 0) break;
            read += count;
        }
        return read;
    }

    private static Reply FailedReply(string message)
    {
        var bytes = Encoding.UTF8.GetBytes(message);
        return new Reply(Failed, [], bytes.Length <= MaximumMessageBytes ? bytes : bytes[..MaximumMessageBytes]);
    }

    internal readonly record struct Reply(byte Status, byte[] Resolved, byte[] Content)
    {
        internal DarwinRegularJsonFile.DiagnosticTimestamp Modified { get; init; }
        /// <summary>The bounded failure text; empty for a successful reply.</summary>
        internal byte[] Message => Resolved.Length == 0 ? Content : [];
    }
}

/// <summary>
/// Host-level ownership of a worker whose exit was not observed. One unresolved worker is
/// possible per host: creating another is refused until the retained exit settles and its
/// process and streams are released.
/// </summary>
internal sealed class LinuxFileObservationOwnership
{
    internal static LinuxFileObservationOwnership Shared { get; } = new();

    private readonly object _gate = new();
    private readonly HashSet<Retained> _pending = [];

    internal string? UnresolvedReason
    {
        get { lock (_gate) return _pending.FirstOrDefault()?.Reason; }
    }

    /// <summary>
    /// Keeps the exact owned process and streams alive until the exit task settles, then releases
    /// them. Returns true when this entry is what now gates new worker creation.
    /// </summary>
    internal bool Retain(string reason, Task? exit, Action release)
    {
        var retained = new Retained(reason, release);
        bool first;
        lock (_gate)
        {
            first = _pending.Count == 0;
            _pending.Add(retained);
        }
        if (exit is not null)
            _ = exit.ContinueWith(done =>
            {
                if (done.IsCompletedSuccessfully) Complete(retained);
                else _ = done.Exception; // Failure to observe an exit is not an observed exit.
            }, CancellationToken.None, TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);
        return first;
    }

    private void Complete(Retained retained)
    {
        lock (_gate)
        {
            retained.Release();
            _pending.Remove(retained);
        }
    }

    private sealed class Retained(string reason, Action release)
    {
        internal string Reason { get; } = reason;
        private int _released;

        internal void Release()
        {
            if (Interlocked.Exchange(ref _released, 1) != 0) return;
            try { release(); }
            catch (Exception exception) when (exception is InvalidOperationException or IOException
                or ObjectDisposedException or NotSupportedException)
            { }
        }
    }
}

internal sealed class LinuxFileObservationSession : IAsyncDisposable
{
    private static string WorkerName => OperatingSystem.IsMacOS() ? "Darwin file observation worker" : "Linux file observation worker";

    // An explicit plan deadline wins if it arrives first; an unbudgeted plan still bounds each file read.
    private static readonly TimeSpan DefaultObservationDeadline = TimeSpan.FromSeconds(5);
    private static readonly TimeSpan DefaultCleanupDeadline = TimeSpan.FromMilliseconds(500);

    private readonly SemaphoreSlim _gate = new(1, 1);
    private readonly TimeSpan _observationDeadline;
    private readonly TimeSpan _cleanupDeadline;
    private readonly Func<Task>? _terminate;
    private readonly Action? _releaseOwned;
    private readonly LinuxFileObservationOwnership _ownership;
    private Process? _worker;
    private Stream? _requests;
    private Stream? _replies;
    private Task? _exit;
    private Task? _drain;
    private Exception? _startFailure;
    private string? _cleanupFailure;
    private bool _unavailable;
    private bool _disposed;
    private int _released;

    internal LinuxFileObservationSession() : this(LinuxFileObservationOwnership.Shared) { }

    internal LinuxFileObservationSession(LinuxFileObservationOwnership ownership)
        : this(null, null, null, null, null, ownership, DefaultObservationDeadline, DefaultCleanupDeadline)
    { }

    /// <summary>
    /// The observation contract with its process seam. Production passes the child it owns; the
    /// managed tests pass synthetic waiters, so the deadline, the failure mapping and the retained
    /// ownership rule are exercised without starting any process.
    /// </summary>
    internal LinuxFileObservationSession(Stream? requests, Stream? replies, Task? exit, Func<Task>? terminate,
        Action? release, LinuxFileObservationOwnership ownership, TimeSpan observationDeadline, TimeSpan cleanupDeadline)
    {
        _requests = requests;
        _replies = replies;
        _exit = exit;
        _terminate = terminate;
        _releaseOwned = release;
        _ownership = ownership;
        _observationDeadline = observationDeadline;
        _cleanupDeadline = cleanupDeadline;
    }

    /// <summary>Null while this session's worker is released or never supplied; otherwise why it is retained.</summary>
    internal string? CleanupFailure => Volatile.Read(ref _cleanupFailure);

    internal async Task<(byte[] Bytes, string ResolvedPath)> ObserveAsync(string path, int maximumBytes, CancellationToken cancellationToken)
    {
        var reply = await ObserveCoreAsync(path, maximumBytes, null, null, cancellationToken).ConfigureAwait(false);
        return (reply.Content, Encoding.UTF8.GetString(reply.Resolved));
    }

    internal async Task<byte[]> ObservePlanAsync(string path, int maximumBytes, string project, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        var relative = Path.GetRelativePath(project, path);
        var reply = await ObserveCoreAsync(relative, maximumBytes, project, null, token).ConfigureAwait(false);
        return reply.Content;
    }

    internal async Task<(byte[] Bytes, decimal Modified)> ObserveDiagnosticAsync(string path, int maximumBytes,
        string project, TimeSpan? remaining, CancellationToken cancellationToken)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var target = LinuxRegularJsonFile.Supported ? Path.GetRelativePath(project, path) : path;
        var reply = await ObserveCoreAsync(target, maximumBytes, project, remaining, cancellationToken).ConfigureAwait(false);
        return (reply.Content, reply.Modified.TotalNanoseconds);
    }

    internal Task RequireDiagnosticArtifactAsync(string path, string project, CancellationToken token) =>
        ObserveCoreAsync(Path.GetRelativePath(project, path), LinuxFileObservationWire.ArtifactPresence, project, null, token);

    private async Task<LinuxFileObservationWire.Reply> ObserveCoreAsync(string path, int maximumBytes, string? project,
        TimeSpan? remaining, CancellationToken cancellationToken)
    {
        // The caller's cancellation is checked before any path work is dispatched.
        cancellationToken.ThrowIfCancellationRequested();
        long started = remaining is null ? 0 : Stopwatch.GetTimestamp();
        await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            ObjectDisposedException.ThrowIf(_disposed, this);
            if (_ownership.UnresolvedReason is string unresolved)
                throw new LinuxFileObservationUnavailableException(
                    $"No {WorkerName} can be created while an earlier one is still owned: {unresolved}");
            if (_unavailable) throw Unavailable(_startFailure);
            // The frame is settled before any worker exists and outside the transport handler
            // below: a path that cannot be a request must not abandon a worker that is still able
            // to serve the next, ordinary probe.
            var request = LinuxFileObservationWire.WriteRequest(path, maximumBytes, project);
            if (_replies is null) StartChild();
            cancellationToken.ThrowIfCancellationRequested();
            var deadline = _observationDeadline;
            if (remaining is { } time)
            {
                time -= Stopwatch.GetElapsedTime(started);
                if (time <= TimeSpan.Zero)
                    throw new LinuxFileObservationTimeoutException("The diagnostic observation deadline expired before a request was sent.");
                if (time < deadline) deadline = time;
            }
            // The wait for the reply is bounded by racing it, not by asking a blocked pipe read
            // to notice a token: a kernel-side wait cannot be interrupted from managed code.
            var exchange = ExchangeAsync(request, maximumBytes, project is not null);
            try
            {
                await exchange.WaitAsync(deadline, cancellationToken).ConfigureAwait(false);
            }
            catch (TimeoutException)
            {
                await AbandonAsync().ConfigureAwait(false);
                Observe(exchange);
                throw new LinuxFileObservationTimeoutException(_cleanupFailure is null
                    ? "The file observation deadline expired and its worker exited; no value was returned."
                    : "The file observation deadline expired and its worker exit was not confirmed; no value was returned.");
            }
            catch (OperationCanceledException)
            {
                await AbandonAsync().ConfigureAwait(false);
                Observe(exchange);
                throw;
            }
            catch (Exception exception) when (exception is IOException or ObjectDisposedException)
            {
                await AbandonAsync().ConfigureAwait(false);
                throw new LinuxFileObservationUnavailableException($"The {WorkerName} failed: {exception.Message}");
            }
            var reply = await exchange.ConfigureAwait(false);
            if (reply.Status != LinuxFileObservationWire.Ok)
                throw LinuxFileObservationWire.Failure(reply, path);
            return reply;
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task<LinuxFileObservationWire.Reply> ExchangeAsync(byte[] request, int maximumBytes, bool scoped)
    {
        await _requests!.WriteAsync(request).ConfigureAwait(false);
        await _requests.FlushAsync().ConfigureAwait(false);
        return await LinuxFileObservationWire.ReadResponseAsync(_replies!, maximumBytes, scoped, CancellationToken.None).ConfigureAwait(false);
    }

    // An abandoned exchange can still fault when the pipe closes; its result is discarded here.
    private static void Observe(Task task) => _ = task.ContinueWith(static finished => _ = finished.Exception,
        CancellationToken.None, TaskContinuationOptions.ExecuteSynchronously, TaskScheduler.Default);

    public async ValueTask DisposeAsync()
    {
        await _gate.WaitAsync().ConfigureAwait(false);
        try
        {
            if (_disposed) return;
            _disposed = true;
            if (_replies is null || Volatile.Read(ref _released) != 0 || _cleanupFailure is not null) return;
            CloseRequests();
            // Closing the request pipe is the parent shutdown signal; the child exits on EOF.
            if (await WaitForExitAsync().ConfigureAwait(false) || await TerminateAsync().ConfigureAwait(false))
            {
                ReleaseOwned();
                await DrainAsync().ConfigureAwait(false);
                return;
            }
            // Unconfirmed: the exact process and its streams stay owned by the host until the
            // exit settles. They are never released early and never looked up again by identity.
            string reason = $"the {WorkerName} did not report exit after it was signalled";
            _cleanupFailure = _ownership.Retain(reason, _exit, ReleaseOwned)
                ? reason
                : reason + "; an earlier unconfirmed worker is still owned";
        }
        finally
        {
            _gate.Release();
        }
    }

    private void StartChild()
    {
        if (_ownership.UnresolvedReason is string unresolved)
            throw new LinuxFileObservationUnavailableException(
                $"No {WorkerName} can be created while an earlier one is still owned: {unresolved}");
        var assemblyPath = typeof(LinuxFileObservationSession).Assembly.Location;
        if (string.IsNullOrWhiteSpace(assemblyPath))
            throw SetUnavailable(new InvalidOperationException("The stateless worker assembly path is unavailable."));
        var appHost = Path.ChangeExtension(assemblyPath, extension: null);
        var useAppHost = File.Exists(appHost);
        var dotnetHost = Environment.GetEnvironmentVariable("DOTNET_HOST_PATH");
        var startInfo = new ProcessStartInfo
        {
            FileName = useAppHost ? appHost : string.IsNullOrWhiteSpace(dotnetHost) ? "dotnet" : dotnetHost,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        if (!useAppHost) startInfo.ArgumentList.Add(assemblyPath);
        startInfo.ArgumentList.Add(LinuxFileObservationWire.WorkerArgument);
        Process worker;
        try
        {
            worker = Process.Start(startInfo)
                ?? throw new InvalidOperationException($"Could not start the {WorkerName}.");
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or IOException or UnauthorizedAccessException)
        {
            throw SetUnavailable(exception);
        }
        _worker = worker;
        _requests = worker.StandardInput.BaseStream;
        _replies = worker.StandardOutput.BaseStream;
        _exit = worker.WaitForExitAsync();
        _drain = DiscardAsync(worker.StandardError.BaseStream);
    }

    private LinuxFileObservationUnavailableException SetUnavailable(Exception cause)
    {
        _unavailable = true;
        _startFailure = cause;
        return new LinuxFileObservationUnavailableException($"Could not start the {WorkerName}: {cause.Message}");
    }

    private static LinuxFileObservationUnavailableException Unavailable(Exception? cause) => new(cause is null
        ? $"The {WorkerName} is not available."
        : $"Could not use the {WorkerName}: {cause.Message}");

    private async Task AbandonAsync()
    {
        _unavailable = true;
        // Signal first, then observe the exit once. An uninterruptible child may not leave until
        // its kernel wait returns, so this wait is bounded and an unseen exit is recorded as such.
        if (await TerminateAsync().ConfigureAwait(false))
        {
            ReleaseOwned();
            return;
        }
        string reason = $"the {WorkerName} did not report exit after it was signalled";
        if (_ownership.Retain(reason, _exit, ReleaseOwned))
            _cleanupFailure = reason;
        else
            _cleanupFailure = reason + "; an earlier unconfirmed worker is still owned";
    }

    // Only the retained handle of this child is signalled; no image name and no scanned process id.
    private async Task<bool> TerminateAsync()
    {
        try
        {
            if (_worker is not null) _worker.Kill();
            else if (_terminate is not null) await _terminate().ConfigureAwait(false);
            else return await WaitForExitAsync().ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or NotSupportedException or IOException)
        {
            // An already-exited child rejects the signal; the exit check below decides the outcome.
        }
        return await WaitForExitAsync().ConfigureAwait(false);
    }

    private async Task<bool> WaitForExitAsync()
    {
        if (_exit is null) return false;
        try
        {
            await _exit.WaitAsync(_cleanupDeadline).ConfigureAwait(false);
            return true;
        }
        catch (Exception exception) when (exception is TimeoutException or InvalidOperationException or IOException or ObjectDisposedException)
        {
            return false;
        }
    }

    private void CloseRequests()
    {
        try { _requests?.Dispose(); }
        catch (Exception exception) when (exception is IOException or ObjectDisposedException) { }
    }

    // Deterministic release of the exact owned process and both pipes, once, after confirmed exit.
    private void ReleaseOwned()
    {
        if (Interlocked.Exchange(ref _released, 1) != 0) return;
        CloseRequests();
        try { _replies?.Dispose(); }
        catch (Exception exception) when (exception is IOException or ObjectDisposedException) { }
        try { _worker?.Dispose(); }
        catch (Exception exception) when (exception is InvalidOperationException or NotSupportedException or IOException) { }
        _releaseOwned?.Invoke();
    }

    private async Task DrainAsync()
    {
        try
        {
            if (_drain is not null) await _drain.WaitAsync(_cleanupDeadline).ConfigureAwait(false);
        }
        catch (Exception exception) when (exception is TimeoutException or IOException or OperationCanceledException or ObjectDisposedException) { }
    }

    private static async Task DiscardAsync(Stream stream)
    {
        try
        {
            var buffer = new byte[8192];
            while (await stream.ReadAsync(buffer).ConfigureAwait(false) != 0) { }
        }
        catch (Exception exception) when (exception is IOException or ObjectDisposedException) { }
    }
}
