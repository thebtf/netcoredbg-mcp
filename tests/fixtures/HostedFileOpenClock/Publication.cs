using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using Microsoft.Diagnostics.Tracing;
using Microsoft.Win32.SafeHandles;

internal static partial class OpenClock
{
    private const string FileProviderName = "Microsoft-Windows-Kernel-File";
    private const int PublicationJournalLimit = 128 * 1024 * 1024;
    private const int PublicationEvidenceLimit = 131072;
    private static readonly Guid FileProvider = new("edd08927-9cc4-4e65-b970-c2560fb5c289");
    private static readonly JsonSerializerOptions PublicationJson = new(JsonSerializerDefaults.Web);

    private static async Task<int> RunPublication(string[] args)
    {
        if (args.Length != 7 || !uint.TryParse(args[1], out var pid) || pid == 0 ||
            !long.TryParse(args[2], out var birth) || birth <= 0 ||
            !long.TryParse(args[3], out var window) || window <= 0 ||
            args[4] is not ("plain" or "positive" or "stale" or "missing" or "conflict" or "ordinary-fail" or "held" or "fresh"))
            throw new ArgumentException("Expected a publication phase, original window lifetime and two owned JSON paths.");
        var phase = args[4];
        var hwnd = (nint)window;
        var paths = args[5..];
        var runner = Path.TrimEndingDirectorySeparator(Path.GetFullPath(Env("RUNNER_TEMP")!));
        var folder = Path.GetDirectoryName(paths[0])!;
        if (Path.GetDirectoryName(paths[1]) != folder || folder == runner || paths[0].Equals(paths[1], StringComparison.OrdinalIgnoreCase) ||
            paths.Any(path => path != Path.GetFullPath(path) || !path.StartsWith(runner + Path.DirectorySeparatorChar,
                StringComparison.OrdinalIgnoreCase) || Path.GetExtension(path) != ".json" || !File.Exists(path) || File.Exists(path + ".tmp")))
            throw new ArgumentException("Expected two existing, separate files in one owned runner directory without temporary files.");

        using var root = OpenDirectory(folder);
        using var runnerRoot = OpenDirectory(runner);
        var nativeRoot = NativePath(root);
        var rootInfo = Information(root);
        if ((rootInfo.Attributes & FileAttributes.ReparsePoint) != 0 || FileId(rootInfo) == 0 ||
            !PathEquals(nativeRoot, NativePath(runnerRoot) + folder[runner.Length..]))
            throw new IOException("The publication directory does not identify the original runner directory.");

        using var process = OpenProcess(ProcessQueryAndWait, false, pid);
        if (process.IsInvalid || !GetProcessTimes(process, out var actualBirth, out _, out _, out _))
            throw new Win32Exception(Marshal.GetLastPInvokeError());
        var tid = GetWindowThreadProcessId(hwnd, out var owner);
        using var thread = OpenThread(0x00100800, false, tid); // SYNCHRONIZE | THREAD_QUERY_LIMITED_INFORMATION
        if (owner != pid || actualBirth != birth || thread.IsInvalid || GetProcessIdOfThread(thread) != pid ||
            WaitForSingleObject(process, 0) != WaitTimeout || WaitForSingleObject(thread, 0) != WaitTimeout)
            throw new InvalidOperationException("The original window, PID, birth and UI thread did not agree.");

        var instance = Guid.NewGuid();
        var name = $"ncd009-publication-{instance:N}";
        using var scratch = new FileStream(Path.Combine(runner, name + ".bin"), FileMode.CreateNew,
            FileAccess.ReadWrite, FileShare.None, 256 * 1024, FileOptions.DeleteOnClose);
        var names = paths.Select(path => nativeRoot + "\\" + Path.GetFileName(path))
            .SelectMany(path => new[] { path, path + ".tmp" }).ToArray();
        using var journal = new PublicationJournal(scratch, names);
        var handle = Start(name, instance, publication: true);
        var stopped = false;
        try
        {
            // FileIo, operation completion, create, read, write, delete, rename/link paths.
            var status = EnableTraceEx2(handle, FileProvider, 1, 5, 0xfe0, 0, 0, 0);
            if (status != 0) throw new Win32Exception((int)status, "Enable owned kernel file publication trace failed.");
            using var listener = new ETWTraceEventSource(name, TraceEventSourceType.Session);
            var start = Stopwatch.GetTimestamp();
            var stop = long.MaxValue;
            listener.Dynamic.AddCallbackForProviderEvents((provider, _) => provider == FileProviderName
                ? EventFilterResponse.AcceptEvent : EventFilterResponse.RejectProvider, data =>
            {
                if (!journal.Overflow && ReadEvent(data) is { } row && start < row.Qpc && row.Qpc < Volatile.Read(ref stop))
                    journal.Add(row);
            });
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(45));
            var worker = Task.Run(listener.Process);
            EmitPublication(new { kind = "publication-ready", pid, birth, hwnd = window, phase });
            var command = Console.In.ReadLineAsync(deadline.Token).AsTask();
            if (await Task.WhenAny(worker, command) == worker || worker.IsCompleted)
            {
                await DrainPublicationSource(worker);
                throw new InvalidDataException("Publication trace source ended before stop.");
            }
            if (await command != "stop")
                throw new InvalidOperationException("Publication input closed without the stop command.");

            var before = Stopwatch.GetTimestamp();
            using var live = OpenSnapshot(paths[0]);
            var liveFile = ReadSnapshot(live, paths[0], nativeRoot, rootInfo.Volume, before);
            before = Stopwatch.GetTimestamp();
            using var conflict = OpenSnapshot(paths[1]);
            var conflictFile = ReadSnapshot(conflict, paths[1], nativeRoot, rootInfo.Volume, before);
            Volatile.Write(ref stop, Stopwatch.GetTimestamp());
            var stopStatus = ControlStatus(handle, null, StopTrace, out var counters);
            if (stopStatus != 0)
                throw new InvalidDataException($"Publication trace stop failed (status={stopStatus}).");
            stopped = true;
            await DrainPublicationSource(worker);
            var sessionStatus = ControlStatus(0, name, QueryTrace, out _);
            var sourceEventsLost = listener.EventsLost;
            RequireCompletePublication(journal.Overflow, counters, sourceEventsLost, sessionStatus);
            if (WaitForSingleObject(process, 0) != WaitTimeout || WaitForSingleObject(thread, 0) != WaitTimeout ||
                GetWindowThreadProcessId(hwnd, out owner) != tid || owner != pid ||
                !PathEquals(NativePath(root), nativeRoot))
                throw new InvalidOperationException("The original file directory or window lifetime did not survive the complete trace.");
            var events = journal.Relevant(start, stop);
            EmitPublication(new { kind = "publication", pid, birth, hwnd = window, tid, phase, observerPid = Environment.ProcessId,
                start, stop, nativeRoot, rootId = FileId(rootInfo), rootInfo.Volume, counters.EventsLost, counters.LogBuffersLost,
                counters.RealTimeBuffersLost, sourceEventsLost, stopped,
                files = new { live = liveFile, conflict = conflictFile }, events });
            return 0;
        }
        finally
        {
            if (!stopped)
            {
                var cleanupStatus = ControlStatus(handle, null, StopTrace, out _);
                if (cleanupStatus != 0 && cleanupStatus != 4201)
                    Console.Error.WriteLine($"Publication trace cleanup failed (status={cleanupStatus}).");
            }
        }
    }

    private static async Task DrainPublicationSource(Task<bool> worker)
    {
        bool reachedEnd;
        try
        {
            reachedEnd = await worker.WaitAsync(TimeSpan.FromSeconds(8));
        }
        catch (TimeoutException) when (!worker.IsFaulted)
        {
            throw new InvalidDataException("Publication trace source did not drain after stop.");
        }
        catch (PublicationJournalException)
        {
            throw;
        }
        catch (Exception error)
        {
            throw new InvalidDataException($"Publication trace source failed (HRESULT=0x{error.HResult:X8}).");
        }
        if (!reachedEnd)
            throw new InvalidDataException("Publication trace source did not reach the end of the stream.");
    }

    private static void RequireCompletePublication(bool overflow, Properties counters, int sourceEventsLost, uint sessionStatus)
    {
        if (overflow || counters.EventsLost != 0 || counters.LogBuffersLost != 0 || counters.RealTimeBuffersLost != 0 ||
            sourceEventsLost != 0 || sessionStatus != 4201)
            throw new InvalidDataException($"Publication trace incomplete (journalOverflow={overflow}, " +
                $"eventsLost={counters.EventsLost}, logBuffersLost={counters.LogBuffersLost}, " +
                $"realTimeBuffersLost={counters.RealTimeBuffersLost}, sourceEventsLost={sourceEventsLost}, sessionStatus={sessionStatus}).");
    }

    private static int CheckPublicationRetention()
    {
        const string dest = @"\Device\owned\live.json";
        const string temp = dest + ".tmp";
        const long start = 10, stop = 30;
        using var scratch = new MemoryStream();
        using var journal = new PublicationJournal(scratch, new[] { dest, temp });
        FileEvent[] expected =
        [
            new("write", 15, 4, 17, 100, 25, 30, null, 4096, 0, 0, 2),
            new("end", 16, 0, 0, 0, 0, 30, null, 0, 0, 0, 0),
            new("open", 12, 42, 19, 101, 0, 31, temp, 0, 0, 2, 0),
            new("end", 13, 0, 0, 0, 0, 31, null, 0, 0, 0, 0),
            new("write", 14, 42, 19, 101, 25, 32, null, 42, 0, 0, 0),
            new("end", 17, 0, 0, 0, 0, 32, null, 0, 0, 0, 0),
            new("end", 18, 0, 0, 0, 0, 32, null, 0, 0, 0xC0000034, 0),
            new("open", 20, 43, 21, 102, 0, 33, dest, 0, 0, 1, 0),
            new("end", 21, 0, 0, 0, 0, 33, null, 0, 0, 0, 0),
            new("read", 22, 43, 21, 102, 25, 34, null, 42, 0, 0, 0),
            new("end", 23, 0, 0, 0, 0, 34, null, 0, 0, 0, 0),
        ];
        journal.Add(expected[0]);
        for (var i = 0; i <= 131072; i++)
        {
            journal.Add(new("write", 19, 55, 22, 200, 201, 202, null, 10, 0, 0, 0));
            journal.Add(new("end", 20, 0, 0, 0, 0, 202, null, 0, 0, 0, 0));
        }
        journal.Add(expected[0] with { Qpc = start });
        foreach (var row in expected[1..]) journal.Add(row);
        journal.Add(expected[0] with { Qpc = stop });
        if (!journal.Relevant(start, stop).SequenceEqual(expected))
            throw new InvalidDataException("Publication retention changed the scoped event stream.");
        using var tooSmall = new MemoryStream();
        using var saturated = new PublicationJournal(tooSmall, new[] { dest, temp }, byteLimit: 1);
        saturated.Add(expected[0]);
        MustRefuse(() => saturated.Relevant(start, stop), "journal overflowed");
        RequireCompletePublication(false, default, 0, 4201);
        MustRefuse(() => RequireCompletePublication(true, default, 0, 4201), "journalOverflow=True");
        MustRefuse(() => RequireCompletePublication(false, new Properties { EventsLost = 1 }, 0, 4201), "eventsLost=1");
        MustRefuse(() => RequireCompletePublication(false, new Properties { LogBuffersLost = 1 }, 0, 4201), "logBuffersLost=1");
        MustRefuse(() => RequireCompletePublication(false, new Properties { RealTimeBuffersLost = 1 }, 0, 4201), "realTimeBuffersLost=1");
        MustRefuse(() => RequireCompletePublication(false, default, 1, 4201), "sourceEventsLost=1");
        MustRefuse(() => RequireCompletePublication(false, default, 0, 0), "sessionStatus=0");
        Console.WriteLine("Publication retention passed.");
        return 0;

        static void MustRefuse(Action inspect, string reason)
        {
            try
            {
                inspect();
            }
            catch (InvalidDataException error) when (error.Message.Contains(reason, StringComparison.Ordinal))
            {
                return;
            }
            throw new InvalidDataException($"Expected publication trace refusal for {reason}.");
        }
    }

    private static FileEvent? ReadEvent(TraceEvent data)
    {
        if (data.ProviderGuid != FileProvider) return null;
        var kind = (int)data.ID switch
        {
            12 => "open", 15 => "read", 16 => "write", 17 => "change", 18 or 26 => "delete",
            19 or 29 => "rename", 24 => "end", 27 => "rename-path", 28 => "link-path", _ => null
        };
        if (kind is null) return null;
#pragma warning disable CS0618
        var qpc = data.TimeStampQPC;
#pragma warning restore CS0618
        if (kind == "end")
            return new(kind, qpc, data.ProcessID, 0, 0, 0, Number(data, "Irp"), null, 0, 0, Number(data, "Status"), 0);
        var info = kind switch
        {
            "open" => Number(data, "CreateOptions") >> 24,
            "change" => Number(data, "InfoClass"),
            _ => 0UL,
        };
        var path = kind == "open" ? (string)data.PayloadByName("FileName")! :
            (int)data.ID is 26 or 27 or 28 ? (string)data.PayloadByName("FilePath")! : null;
        var io = kind is "read" or "write";
        return new(kind, qpc, data.ProcessID,
            Number(data, data.Version == 0 ? "ThreadId" : "IssuingThreadId"), Number(data, "FileObject"),
            kind == "open" ? 0 : Number(data, "FileKey"), Number(data, "Irp"), path,
            io ? Number(data, "IOSize") : 0, io ? Number(data, "ByteOffset") : 0, info,
            io ? Number(data, "IOFlags") : 0);
    }

    private static ulong Number(TraceEvent data, string name) => data.PayloadByName(name) switch
    {
        ulong value => value,
        long value => unchecked((ulong)value),
        uint value => value,
        int value => unchecked((uint)value),
        UIntPtr value => value.ToUInt64(),
        IntPtr value => unchecked((ulong)value.ToInt64()),
        _ => throw new InvalidDataException($"Missing kernel file event field {name} for event {(int)data.ID}.")
    };

    private sealed class PublicationJournal(Stream scratch, string[] names, long byteLimit = PublicationJournalLimit) : IDisposable
    {
        private readonly BinaryWriter writer = new(scratch, Encoding.Unicode, leaveOpen: true);

        public bool Overflow { get; private set; }

        public void Add(FileEvent row)
        {
            if (Overflow) return;
            try
            {
                writer.Write(row.Kind);
                writer.Write(row.Qpc);
                writer.Write(row.Pid);
                writer.Write(row.Tid);
                writer.Write(row.FileObject);
                writer.Write(row.Key);
                writer.Write(row.Irp);
                writer.Write(row.Path is not null);
                if (row.Path is not null) writer.Write(row.Path);
                writer.Write(row.Size);
                writer.Write(row.Offset);
                writer.Write(row.Info);
                writer.Write(row.Flags);
                Overflow = scratch.Position > byteLimit;
            }
            catch (IOException error)
            {
                throw new PublicationJournalException(error.HResult);
            }
        }

        public FileEvent[] Relevant(long start, long stop)
        {
            if (Overflow) throw new InvalidDataException("Publication trace journal overflowed.");
            writer.Flush();
            var length = scratch.Length;
            var ownedPaths = names.ToHashSet(StringComparer.OrdinalIgnoreCase);
            bool IsNamed(FileEvent row) => row.Path is not null && ownedPaths.Contains(row.Path);

            // File keys and IRPs can be found after their associated rows arrived on another CPU.
            // Replay the full phase for each dependency without keeping unrelated rows in memory.
            var objects = Ids(Rows().Where(IsNamed).Select(row => row.FileObject));
            var keys = Ids(Rows().Where(row => objects.Contains(row.FileObject)).Select(row => row.Key));
            bool IsRelevant(FileEvent row) => IsNamed(row) || objects.Contains(row.FileObject) || keys.Contains(row.Key);
            var requests = Ids(Rows().Where(IsRelevant).Select(row => row.Irp));
            var events = Rows().Where(row => IsRelevant(row) || (row.Kind == "end" && requests.Contains(row.Irp)))
                .Take(PublicationEvidenceLimit + 1).ToArray();
            if (events.Length > PublicationEvidenceLimit)
                throw new InvalidDataException("Publication trace scoped evidence overflowed.");
            return events;

            IEnumerable<FileEvent> Rows()
            {
                scratch.Position = 0;
                using var reader = new BinaryReader(scratch, Encoding.Unicode, leaveOpen: true);
                while (scratch.Position < length)
                {
                    var row = new FileEvent(reader.ReadString(), reader.ReadInt64(), reader.ReadInt32(),
                        reader.ReadUInt64(), reader.ReadUInt64(), reader.ReadUInt64(), reader.ReadUInt64(),
                        reader.ReadBoolean() ? reader.ReadString() : null, reader.ReadUInt64(), reader.ReadUInt64(),
                        reader.ReadUInt64(), reader.ReadUInt64());
                    if (start < row.Qpc && row.Qpc < stop) yield return row;
                }
            }
        }

        private static HashSet<ulong> Ids(IEnumerable<ulong> candidates)
        {
            var ids = new HashSet<ulong>();
            foreach (var id in candidates)
                if (id != 0 && ids.Add(id) && ids.Count > PublicationEvidenceLimit)
                    throw new InvalidDataException("Publication trace scoped evidence overflowed.");
            return ids;
        }

        public void Dispose() => writer.Dispose();
    }

    private sealed class PublicationJournalException(int code) : IOException($"Publication trace journal I/O failed (HRESULT=0x{code:X8}).")
    {
    }

    private static SafeFileHandle OpenDirectory(string path)
    {
        var handle = CreateFileW(path, 0x80, FileShare.ReadWrite, 0, 3, 0x02200000, 0);
        if (handle.IsInvalid) throw new Win32Exception(Marshal.GetLastPInvokeError());
        return handle;
    }

    private static FileStream OpenSnapshot(string file) => new(file, FileMode.Open, FileAccess.Read, FileShare.Read, 1);

    private static object ReadSnapshot(FileStream stream, string path, string root, uint volume, long before)
    {
        var handle = stream.SafeFileHandle;
        var info = Information(handle);
        if (info.Volume != volume || FileId(info) == 0 || info.Links != 1 ||
            (info.Attributes & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != 0 ||
            !PathEquals(NativePath(handle), root + "\\" + Path.GetFileName(path)) || stream.Length is <= 0 or > 32768)
            throw new IOException("The independent snapshot was not an ordinary file under the pinned root.");
        var bytes = new byte[stream.Length];
        stream.ReadExactly(bytes);
        return new { path, inode = FileId(info), volume, length = bytes.Length,
            sha256 = Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant(), before, after = Stopwatch.GetTimestamp() };
    }

    private static FileInformation Information(SafeFileHandle handle) => GetFileInformationByHandle(handle, out var info)
        ? info : throw new Win32Exception(Marshal.GetLastPInvokeError());
    private static ulong FileId(FileInformation info) => ((ulong)info.IndexHigh << 32) | info.IndexLow;
    private static bool PathEquals(string left, string right) => left.Equals(right, StringComparison.OrdinalIgnoreCase);
    private static string NativePath(SafeFileHandle handle)
    {
        var buffer = new StringBuilder(1024);
        var size = GetFinalPathNameByHandleW(handle, buffer, (uint)buffer.Capacity, 2);
        if (size == 0 || size >= buffer.Capacity) throw new IOException("Cannot resolve the pinned native file path.");
        return buffer.ToString();
    }

    private static void EmitPublication<T>(T row) => Console.WriteLine(JsonSerializer.Serialize(row, PublicationJson));
    private readonly record struct FileEvent(string Kind, long Qpc, int Pid, ulong Tid, ulong FileObject, ulong Key,
        ulong Irp, string? Path, ulong Size, ulong Offset, ulong Info, ulong Flags);

    [StructLayout(LayoutKind.Sequential)]
    private struct FileInformation
    {
        internal FileAttributes Attributes;
        internal System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
        internal uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    [LibraryImport("advapi32.dll")]
    private static partial uint EnableTraceEx2(ulong handle, in Guid provider, uint control, byte level,
        ulong anyKeyword, ulong allKeyword, uint timeout, nint parameters);
    [LibraryImport("kernel32.dll", SetLastError = true)]
    private static partial SafeProcessHandle OpenThread(uint access, [MarshalAs(UnmanagedType.Bool)] bool inherit, uint tid);
    [LibraryImport("kernel32.dll")]
    private static partial uint GetProcessIdOfThread(SafeProcessHandle thread);
    [LibraryImport("user32.dll")]
    private static partial uint GetWindowThreadProcessId(nint hwnd, out uint pid);
    [LibraryImport("kernel32.dll", StringMarshalling = StringMarshalling.Utf16, SetLastError = true)]
    private static partial SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        nint security, uint disposition, uint flags, nint template);
    [DllImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle handle, out FileInformation info);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern uint GetFinalPathNameByHandleW(SafeFileHandle handle, StringBuilder path, uint size, uint flags);
}
