using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.Diagnostics.Tracing;
using Microsoft.Win32.SafeHandles;

return await OpenClock.Run(args);

internal static partial class OpenClock
{
    private const uint ClockQpc = 1;
    private const uint StopTrace = 1;
    private const uint QueryTrace = 0;
    private const uint ProcessQueryAndWait = 0x00101000;
    private const uint WaitTimeout = 258;
    private static string? Env(string key) => Environment.GetEnvironmentVariable(key);

    internal static async Task<int> Run(string[] args)
    {
        if (args is ["--check-publication-retention"]) return CheckPublicationRetention();
        var publication = args is ["--publication", ..];
        if (!OperatingSystem.IsWindows() || !Environment.Is64BitProcess || Env("GITHUB_ACTIONS") != "true" ||
            Env("GITHUB_EVENT_NAME") != "workflow_dispatch" || Env("GITHUB_REPOSITORY") != "thebtf/netcoredbg-mcp" ||
            Env("RUNNER_ENVIRONMENT") != "github-hosted" ||
            Env(publication ? "NCD009_MEDIA_PUBLICATION" : "NCD044_FILE_OPEN_CLOCK") != "1")
            throw new InvalidOperationException("The file witness requires the isolated Windows worker.");
        if (publication) return await RunPublication(args);

        if (args.Length != 4 || !uint.TryParse(args[0], out var pid) || pid == 0 ||
            !long.TryParse(args[1], out var birth) || birth <= 0)
            throw new ArgumentException("Expected PID, birth FILETIME and two owned JSON paths.");
        var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(Env("RUNNER_TEMP")!)) + Path.DirectorySeparatorChar;
        var paths = args[2..];
        if (paths[0].Equals(paths[1], StringComparison.OrdinalIgnoreCase) || paths.Any(path =>
            !Path.IsPathFullyQualified(path) || path != Path.GetFullPath(path) ||
            !path.StartsWith(root, StringComparison.OrdinalIgnoreCase) ||
            !Path.GetExtension(path).Equals(".json", StringComparison.OrdinalIgnoreCase) || !File.Exists(path)))
            throw new ArgumentException("Each input must be a distinct, existing absolute JSON file in the owned run scratch.");

        using var process = OpenProcess(ProcessQueryAndWait, false, pid);
        if (process.IsInvalid) throw new Win32Exception(Marshal.GetLastPInvokeError());
        if (!GetProcessTimes(process, out var actualBirth, out _, out _, out _))
            throw new Win32Exception(Marshal.GetLastPInvokeError());
        if (actualBirth != birth || WaitForSingleObject(process, 0) != WaitTimeout)
            throw new InvalidOperationException("The supplied PID no longer names the original live peer.");

        var instance = Guid.NewGuid();
        var name = $"ncd044-open-clock-{instance:N}";
        var handle = Start(name, instance);
        var stopIssued = false;
        try
        {
            using var listener = new ETWTraceEventSource(name, TraceEventSourceType.Session);
            var opens = new FileOpen?[2];
            listener.Kernel.FileIOCreate += data =>
            {
                if (data.ProcessID != pid || data.ThreadID <= 0) return;
                // The fixture and the product need the same absolute clock, not the library's session-relative time.
#pragma warning disable CS0618
                var qpc = data.TimeStampQPC;
#pragma warning restore CS0618
                if (qpc <= 0) return;
                for (var i = 0; i < paths.Length; i++)
                {
                    if (data.FileName.Equals(paths[i], StringComparison.OrdinalIgnoreCase) &&
                        (opens[i] is not { } previous || qpc < previous.Qpc))
                        opens[i] = new FileOpen(data.ProcessID, data.ThreadID, qpc);
                }
            };
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(90));
            var worker = Task.Run(listener.Process);
            Emit(new { kind = "ready", pid, birth, paths, frequency = Stopwatch.Frequency, qpc = Stopwatch.GetTimestamp() });
            var command = Console.In.ReadLineAsync(deadline.Token).AsTask();
            if (await Task.WhenAny(worker, command) != command || await command != "stop")
                throw new InvalidOperationException("The real-time ETW observer ended before its owned sample completed.");
            stopIssued = true;
            var counters = Control(handle, null, StopTrace);
            await worker.WaitAsync(TimeSpan.FromSeconds(8));
            if (WaitForSingleObject(process, 0) != WaitTimeout)
                throw new InvalidOperationException("The original peer did not survive the complete open observation.");
            if (counters.EventsLost != 0 || counters.LogBuffersLost != 0 || counters.RealTimeBuffersLost != 0 ||
                listener.EventsLost != 0 || opens.Any(item => item is null))
                throw new InvalidDataException("The independent file-open observation is incomplete or lossy.");
            if (ControlStatus(0, name, QueryTrace, out _) != 4201)
                throw new InvalidOperationException("The owned trace session is still present after stop.");
            Emit(new { kind = "completed", pid, birth, frequency = Stopwatch.Frequency, counters.EventsLost,
                counters.LogBuffersLost, counters.RealTimeBuffersLost, sourceEventsLost = listener.EventsLost,
                before = opens[0], after = opens[1], stopped = true });
            return 0;
        }
        finally
        {
            if (!stopIssued) Control(handle, null, StopTrace);
        }
    }

    private static void Emit<T>(T row) => Console.WriteLine(JsonSerializer.Serialize(row));

    private sealed record FileOpen(int Pid, int Tid, long Qpc);

    private static unsafe ulong Start(string name, Guid instance, bool publication = false)
    {
        var buffer = stackalloc byte[sizeof(Properties) + 2048];
        new Span<byte>(buffer, sizeof(Properties) + 2048).Clear();
        var options = (Properties*)buffer;
        options->Wnode.Size = (uint)(sizeof(Properties) + 2048);
        options->Wnode.Flags = 0x00020000; // WNODE_FLAG_TRACED_GUID
        options->Wnode.Instance = instance;
        options->Wnode.ClientContext = ClockQpc;
        options->BufferSize = 64;
        options->LogFileMode = publication ? 0x00000100U : 0x02000100U; // The manifest provider uses a normal real-time session.
        options->FlushTimer = 1;
        options->EnableFlags = publication ? 0U : 0x14000003U; // No SysConfig | FileIoInit | Thread | Process.
        options->LoggerNameOffset = (uint)sizeof(Properties);
        var status = StartTraceW(out var handle, name, options);
        if (status != 0) throw new Win32Exception((int)status, "Start owned file-open trace failed.");
        return handle;
    }

    private static Properties Control(ulong handle, string? name, uint code)
    {
        var status = ControlStatus(handle, name, code, out var counters);
        if (status != 0) throw new Win32Exception((int)status, "Control owned file-open trace failed.");
        return counters;
    }

    private static unsafe uint ControlStatus(ulong handle, string? name, uint code, out Properties counters)
    {
        var buffer = stackalloc byte[sizeof(Properties) + 2048];
        new Span<byte>(buffer, sizeof(Properties) + 2048).Clear();
        var options = (Properties*)buffer;
        options->Wnode.Size = (uint)(sizeof(Properties) + 2048);
        options->LoggerNameOffset = (uint)sizeof(Properties);
        var status = ControlTraceW(handle, name, options, code);
        counters = *options;
        return status;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Header
    {
        public uint Size, ProviderId;
        public ulong HistoricalContext, Timestamp;
        public Guid Instance;
        public uint ClientContext, Flags;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Properties
    {
        public Header Wnode;
        public uint BufferSize, MinimumBuffers, MaximumBuffers, MaximumFileSize, LogFileMode, FlushTimer, EnableFlags;
        public int AgeLimit;
        public uint NumberOfBuffers, FreeBuffers, EventsLost, BuffersWritten, LogBuffersLost, RealTimeBuffersLost;
        public nint LoggerThreadId;
        public uint LogFileNameOffset, LoggerNameOffset;
    }

    [LibraryImport("advapi32.dll", StringMarshalling = StringMarshalling.Utf16)]
    private static unsafe partial uint StartTraceW(out ulong handle, string name, Properties* properties);
    [LibraryImport("advapi32.dll", StringMarshalling = StringMarshalling.Utf16)]
    private static unsafe partial uint ControlTraceW(ulong handle, string? name, Properties* properties, uint code);
    [LibraryImport("kernel32.dll", SetLastError = true)]
    private static partial SafeProcessHandle OpenProcess(uint access, [MarshalAs(UnmanagedType.Bool)] bool inherit, uint pid);
    [LibraryImport("kernel32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static partial bool GetProcessTimes(SafeProcessHandle process, out long creation, out long exit, out long kernel, out long user);
    [LibraryImport("kernel32.dll")]
    private static partial uint WaitForSingleObject(SafeProcessHandle handle, uint milliseconds);
}
