using System.Buffers.Binary;
using System.ComponentModel;
using System.Diagnostics;
using System.Text;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LinuxFileObservationTimeoutException(string message) : IOException(message);

internal sealed class LinuxFileObservationUnavailableException(string message) : IOException(message);

/// <summary>
/// A path lookup, metadata read or file read on Linux can block inside the kernel where no
/// managed deadline reaches it. Potentially blocking observation of one already validated
/// regular file therefore runs in a child of this same executable: same assembly, private
/// pipes, one fixed operation. The parent keeps ownership of that child and reports cleanup as
/// unconfirmed until it observes the exit. A session starts its child on the first probe, so one
/// runtime smoke run with several file probes pays for one process, not one per expression.
/// </summary>
internal static class LinuxFileObservationWire
{
    internal const string WorkerArgument = "--linux-file-observation-worker";
    internal const int MaximumFileBytes = 16 * 1024 * 1024;
    internal const int MaximumPathBytes = 8192;
    internal const int MaximumMessageBytes = 512;

    internal const byte Ok = 0;
    internal const byte NotRegular = 1;
    internal const byte Missing = 2;
    internal const byte MissingDirectory = 3;
    internal const byte Failed = 4;

    internal static byte[] Request(string path, int maximumBytes)
    {
        var pathBytes = Encoding.UTF8.GetBytes(path);
        var frame = new byte[8 + pathBytes.Length];
        BinaryPrimitives.WriteInt32LittleEndian(frame, pathBytes.Length);
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(4), maximumBytes);
        pathBytes.CopyTo(frame, 8);
        return frame;
    }

    internal static async Task<(byte Status, byte[] Payload)> ReadReplyAsync(Stream replies, int maximumBytes, CancellationToken cancellationToken)
    {
        var header = new byte[5];
        await replies.ReadExactlyAsync(header, cancellationToken).ConfigureAwait(false);
        int length = BinaryPrimitives.ReadInt32LittleEndian(header.AsSpan(1));
        if (length < 0 || length > 4 + MaximumPathBytes + maximumBytes)
            throw new IOException("The file observation reply exceeded its bound.");
        var payload = new byte[length];
        await replies.ReadExactlyAsync(payload, cancellationToken).ConfigureAwait(false);
        return (header[0], payload);
    }

    internal static (byte[] Bytes, string ResolvedPath) Observation(byte[] payload)
    {
        if (payload.Length < 4) throw new IOException("The file observation reply was truncated.");
        int resolvedLength = BinaryPrimitives.ReadInt32LittleEndian(payload);
        if (resolvedLength <= 0 || resolvedLength > MaximumPathBytes || 4 + resolvedLength > payload.Length)
            throw new IOException("The file observation reply carried an invalid path.");
        return (payload[(4 + resolvedLength)..], Encoding.UTF8.GetString(payload, 4, resolvedLength));
    }

    internal static Exception Failure(byte status, byte[] payload, string path) => status switch
    {
        NotRegular => new NotRegularJsonFileException(),
        Missing => new FileNotFoundException("JSON file not found.", path),
        MissingDirectory => new DirectoryNotFoundException("JSON input directory not found."),
        _ => new IOException(payload.Length is > 0 and <= MaximumMessageBytes
            ? Encoding.UTF8.GetString(payload)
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
        while (true)
        {
            if (!await TryReadAsync(input, header).ConfigureAwait(false)) return;
            int pathLength = BinaryPrimitives.ReadInt32LittleEndian(header);
            int maximumBytes = BinaryPrimitives.ReadInt32LittleEndian(header.AsSpan(4));
            if (pathLength is <= 0 or > MaximumPathBytes || maximumBytes is <= 0 or > MaximumFileBytes) return;
            var pathBytes = new byte[pathLength];
            await input.ReadExactlyAsync(pathBytes).ConfigureAwait(false);
            var (status, payload) = Observe(Encoding.UTF8.GetString(pathBytes), maximumBytes);
            var frame = new byte[5 + payload.Length];
            frame[0] = status;
            BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(1), payload.Length);
            payload.CopyTo(frame, 5);
            await output.WriteAsync(frame).ConfigureAwait(false);
            await output.FlushAsync().ConfigureAwait(false);
        }
    }

    private static async Task<bool> TryReadAsync(Stream input, byte[] buffer)
    {
        int read = await input.ReadAtLeastAsync(buffer, buffer.Length, throwOnEndOfStream: false).ConfigureAwait(false);
        if (read == 0) return false;
        if (read != buffer.Length) throw new InvalidDataException("The file observation request was truncated.");
        return true;
    }

    private static (byte Status, byte[] Payload) Observe(string path, int maximumBytes)
    {
        // The parent validates the path form before it writes the frame; this is the worker's
        // own guard against observing anything but one absolute local path name.
        if (path.Length is 0 or > MaximumPathBytes || path[0] != '/' || path.StartsWith("//", StringComparison.Ordinal)
            || path.Contains('\0'))
            return FailedReply(Encoding.UTF8.GetBytes("The file observation path is not an absolute local Linux path."));
        try
        {
            using var stream = LinuxRegularJsonFile.Open(path, maximumBytes, out var resolved);
            using var content = new MemoryStream();
            var chunk = new byte[8192];
            int count;
            while ((count = stream.Read(chunk, 0, chunk.Length)) > 0)
            {
                if (content.Length + count > maximumBytes)
                    return FailedReply(Encoding.UTF8.GetBytes($"File exceeds {maximumBytes} bytes."));
                content.Write(chunk, 0, count);
            }
            var resolvedBytes = Encoding.UTF8.GetBytes(resolved);
            if (resolvedBytes.Length > MaximumPathBytes)
                return FailedReply(Encoding.UTF8.GetBytes("The resolved JSON path exceeded its bound."));
            var payload = new byte[4 + resolvedBytes.Length + (int)content.Length];
            BinaryPrimitives.WriteInt32LittleEndian(payload, resolvedBytes.Length);
            resolvedBytes.CopyTo(payload, 4);
            content.GetBuffer().AsSpan(0, (int)content.Length).CopyTo(payload.AsSpan(4 + resolvedBytes.Length));
            return (Ok, payload);
        }
        catch (NotRegularJsonFileException) { return (NotRegular, []); }
        catch (FileNotFoundException) { return (Missing, []); }
        catch (DirectoryNotFoundException) { return (MissingDirectory, []); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or ArgumentException
            or NotSupportedException or InvalidOperationException or DecoderFallbackException)
        {
            return FailedReply(Encoding.UTF8.GetBytes(exception.Message));
        }
    }

    private static (byte Status, byte[] Payload) FailedReply(byte[] message) =>
        (Failed, message.Length <= MaximumMessageBytes ? message : message[..MaximumMessageBytes]);
}

internal sealed class LinuxFileObservationSession : IAsyncDisposable
{
    // One second inside the 5 s plan budget: the observation deadline, not the plan budget, is
    // what bounds a blocked Linux path lookup, and the parent keeps time to report its cleanup.
    private static readonly TimeSpan DefaultObservationDeadline = TimeSpan.FromSeconds(4);
    private static readonly TimeSpan DefaultCleanupDeadline = TimeSpan.FromMilliseconds(500);

    private readonly SemaphoreSlim _gate = new(1, 1);
    private readonly TimeSpan _observationDeadline;
    private readonly TimeSpan _cleanupDeadline;
    private readonly Func<Task>? _terminate;
    private Process? _worker;
    private Stream? _requests;
    private Stream? _replies;
    private Task? _exit;
    private Task? _drain;
    private Exception? _startFailure;
    private string? _cleanupFailure;
    private bool _unavailable;
    private bool _disposed;

    internal LinuxFileObservationSession() : this(DefaultObservationDeadline) { }

    private LinuxFileObservationSession(TimeSpan observationDeadline)
        : this(null, null, null, null, observationDeadline, DefaultCleanupDeadline) { }

    /// <summary>
    /// The observation contract with its process seam. Production passes the child it owns; the
    /// managed tests pass synthetic waiters, so the deadline, the failure mapping and the
    /// unconfirmed-cleanup rule are exercised without starting any process.
    /// </summary>
    internal LinuxFileObservationSession(Stream? requests, Stream? replies, Task? exit, Func<Task>? terminate,
        TimeSpan observationDeadline, TimeSpan cleanupDeadline)
    {
        _requests = requests;
        _replies = replies;
        _exit = exit;
        _terminate = terminate;
        _observationDeadline = observationDeadline;
        _cleanupDeadline = cleanupDeadline;
    }

    internal string? CleanupFailure => Volatile.Read(ref _cleanupFailure);

    internal async Task<(byte[] Bytes, string ResolvedPath)> ObserveAsync(string path, int maximumBytes, CancellationToken cancellationToken)
    {
        // The caller's cancellation is checked before any path work is dispatched.
        cancellationToken.ThrowIfCancellationRequested();
        await _gate.WaitAsync(cancellationToken).ConfigureAwait(false);
        try
        {
            ObjectDisposedException.ThrowIf(_disposed, this);
            if (_unavailable) throw Unavailable(_startFailure);
            if (_replies is null) StartChild();
            cancellationToken.ThrowIfCancellationRequested();
            // The wait for the reply is bounded by racing it, not by asking a blocked pipe read
            // to notice a token: a kernel-side wait cannot be interrupted from managed code.
            var exchange = ExchangeAsync(path, maximumBytes);
            try
            {
                await exchange.WaitAsync(_observationDeadline, cancellationToken).ConfigureAwait(false);
            }
            catch (TimeoutException)
            {
                await AbandonAsync().ConfigureAwait(false);
                Observe(exchange);
                throw new LinuxFileObservationTimeoutException(
                    "The file observation deadline expired and its worker was terminated; no value was returned.");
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
                throw new LinuxFileObservationUnavailableException($"The Linux file observation worker failed: {exception.Message}");
            }
            var reply = await exchange.ConfigureAwait(false);
            if (reply.Status != LinuxFileObservationWire.Ok)
                throw LinuxFileObservationWire.Failure(reply.Status, reply.Payload, path);
            return LinuxFileObservationWire.Observation(reply.Payload);
        }
        finally
        {
            _gate.Release();
        }
    }

    private async Task<(byte Status, byte[] Payload)> ExchangeAsync(string path, int maximumBytes)
    {
        await _requests!.WriteAsync(LinuxFileObservationWire.Request(path, maximumBytes)).ConfigureAwait(false);
        await _requests.FlushAsync().ConfigureAwait(false);
        return await LinuxFileObservationWire.ReadReplyAsync(_replies!, maximumBytes, CancellationToken.None).ConfigureAwait(false);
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
            if (_replies is null) return;
            try { _requests?.Dispose(); }
            catch (Exception exception) when (exception is IOException or ObjectDisposedException) { }
            // Closing the request pipe is the parent shutdown signal; the child exits on EOF.
            if (!await WaitForExitAsync().ConfigureAwait(false) && !await TerminateAsync().ConfigureAwait(false))
            {
                _cleanupFailure ??= "the Linux file observation worker did not report exit after it was terminated";
                return;
            }
            try { _replies.Dispose(); }
            catch (Exception exception) when (exception is IOException or ObjectDisposedException) { }
            try
            {
                if (_drain is not null) await _drain.WaitAsync(_cleanupDeadline).ConfigureAwait(false);
            }
            catch (Exception exception) when (exception is TimeoutException or IOException or OperationCanceledException or ObjectDisposedException) { }
        }
        finally
        {
            _gate.Release();
        }
    }

    private void StartChild()
    {
        var assemblyPath = typeof(LinuxFileObservationSession).Assembly.Location;
        if (string.IsNullOrWhiteSpace(assemblyPath))
        {
            SetUnavailable(new InvalidOperationException("The stateless worker assembly path is unavailable."));
            throw Unavailable(_startFailure);
        }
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
                ?? throw new InvalidOperationException("Could not start the Linux file observation worker.");
        }
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or IOException or UnauthorizedAccessException)
        {
            SetUnavailable(exception);
            throw Unavailable(_startFailure);
        }
        _worker = worker;
        _requests = worker.StandardInput.BaseStream;
        _replies = worker.StandardOutput.BaseStream;
        _exit = worker.WaitForExitAsync();
        _drain = DiscardAsync(worker.StandardError.BaseStream);
    }

    private void SetUnavailable(Exception cause)
    {
        _unavailable = true;
        _startFailure = cause;
    }

    private static LinuxFileObservationUnavailableException Unavailable(Exception? cause) => new(cause is null
        ? "The Linux file observation worker is not available."
        : $"Could not use the Linux file observation worker: {cause.Message}");

    private async Task AbandonAsync()
    {
        _unavailable = true;
        // Signal first, then observe the exit once. An uninterruptible child may not leave until
        // its kernel wait returns, so this wait is bounded and failure is recorded, not hidden.
        if (!await TerminateAsync().ConfigureAwait(false))
            _cleanupFailure ??= "the Linux file observation worker did not report exit after it was terminated";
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
        catch (Exception exception) when (exception is InvalidOperationException or Win32Exception or NotSupportedException or IOException) { }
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
