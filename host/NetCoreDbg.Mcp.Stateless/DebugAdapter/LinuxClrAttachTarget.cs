using System.Buffers;
using System.ComponentModel;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LinuxClrAttachTarget : IDisposable
{
    internal const int PathOnly = 0x200000;
    internal const int CloseOnExec = 0x80000;
    internal static readonly int DirectoryOnly = RuntimeInformation.ProcessArchitecture == Architecture.Arm64 ? 0x4000 : 0x10000;
    internal static readonly int NoFollow = RuntimeInformation.ProcessArchitecture == Architecture.Arm64 ? 0x8000 : 0x20000;
    private const int Nonblock = 0x800;
    private const int EmptyPath = 0x1000;
    internal const int SymlinkNoFollow = 0x100;
    private const uint IdentityMask = 0x1101; // STATX_MNT_ID | STATX_INO | STATX_TYPE
    internal const ushort DirectoryMode = 0x4000;
    internal const ushort RegularMode = 0x8000;
    private const ushort SymlinkMode = 0xA000;
    private const long ProcFsMagic = 0x9FA0;
    private const short PollIn = 0x1;
    private const short PollHangup = 0x10;
    private const int MaximumProcTextBytes = 64 * 1024;
    private const int MaximumEnvironmentBytes = 256 * 1024;
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    private readonly SafeFileHandle _pidfd;
    private readonly SafeFileHandle _processDirectory;
    private readonly SafeFileHandle _processRoot;
    private readonly FileIdentity _processDirectoryIdentity;
    private readonly ProcessScope _scope;
    private readonly uint _uid;

    private LinuxClrAttachTarget(int processId, SafeFileHandle pidfd, SafeFileHandle directory,
        SafeFileHandle root, FileIdentity directoryIdentity, ProcessScope scope, uint uid,
        ulong startTicks, string tempDirectory)
    {
        ProcessId = processId;
        KernelStartTicks = startTicks;
        ClrTempDirectory = tempDirectory;
        _pidfd = pidfd;
        _processDirectory = directory;
        _processRoot = root;
        _processDirectoryIdentity = directoryIdentity;
        _scope = scope;
        _uid = uid;
    }

    internal int ProcessId { get; }
    internal ulong KernelStartTicks { get; }
    internal string ClrTempDirectory { get; }
    internal bool IsExited => HasExited(_pidfd);

    internal static bool Supported => OperatingSystem.IsLinux() &&
        RuntimeInformation.ProcessArchitecture is Architecture.X64 or Architecture.Arm64;

    internal static LinuxClrAttachTarget Open(int processId)
    {
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(processId);
        if (!Supported)
            throw new PlatformNotSupportedException("Linux CLR target attestation requires Linux x64 or arm64.");

        SafeFileHandle? pidfd = null;
        SafeFileHandle? directory = null;
        SafeFileHandle? root = null;
        try
        {
            // Opening the pidfd first and polling it after procfs reads rules out PID reuse
            // while the proc directory was being acquired. openat then stays on that life.
            pidfd = RequireDescriptor(OpenPidfd(434, processId, 0));
            if (HasExited(pidfd)) throw Refused();
            uint uid = GetEffectiveUid();
            using var proc = OpenProc();
            var procIdentity = ReadIdentity(proc, DirectoryMode);
            using var self = OpenSelf(proc, procIdentity.Mount);
            directory = OpenChild(proc, ProcessName(processId), PathOnly | DirectoryOnly | NoFollow);
            var directoryIdentity = ReadIdentity(directory, DirectoryMode);
            if (directoryIdentity.Mount != procIdentity.Mount) throw Refused();

            var stat = ReadProcessStat(directory, directoryIdentity.Mount, processId);
            RequireUid(directory, directoryIdentity.Mount, uid);
            root = OpenProcRoot(directory, directoryIdentity.Mount);
            var scope = ReadScope(directory, directoryIdentity.Mount, root);
            using var selfRoot = OpenProcRoot(self, procIdentity.Mount);
            if (scope != ReadScope(self, procIdentity.Mount, selfRoot)) throw Refused();
            string tempDirectory = ReadTempDirectory(directory, directoryIdentity.Mount, stat.EnvironmentLength);

            var target = new LinuxClrAttachTarget(processId, pidfd, directory, root, directoryIdentity,
                scope, uid, stat.StartTicks, tempDirectory);
            if (!target.IsCurrent()) throw Refused();
            pidfd = directory = root = null;
            return target;
        }
        catch (Exception ex) when (ex is EntryPointNotFoundException or DllNotFoundException)
        {
            throw new IOException("Linux CLR target attestation is unavailable.");
        }
        finally
        {
            root?.Dispose();
            directory?.Dispose();
            pidfd?.Dispose();
        }
    }

    internal bool IsCurrent()
    {
        try
        {
            if (IsExited || GetEffectiveUid() != _uid) return false;
            using var proc = OpenProc();
            var procMount = ReadIdentity(proc, DirectoryMode).Mount;
            if (procMount != _processDirectoryIdentity.Mount) return false;
            using var self = OpenSelf(proc, procMount);
            using var numeric = OpenChild(proc, ProcessName(ProcessId), PathOnly | DirectoryOnly | NoFollow);
            if (ReadIdentity(numeric, DirectoryMode) != _processDirectoryIdentity) return false;

            var stat = ReadProcessStat(_processDirectory, procMount, ProcessId);
            if (stat.StartTicks != KernelStartTicks) return false;
            RequireUid(_processDirectory, procMount, _uid);
            using var root = OpenProcRoot(_processDirectory, procMount);
            using var selfRoot = OpenProcRoot(self, procMount);
            return ReadScope(_processDirectory, procMount, root) == _scope &&
                ReadIdentity(_processRoot, DirectoryMode) == _scope.Root &&
                ReadScope(self, procMount, selfRoot) == _scope &&
                StringComparer.Ordinal.Equals(ReadTempDirectory(_processDirectory, procMount, stat.EnvironmentLength), ClrTempDirectory) &&
                ReadProcessStat(_processDirectory, procMount, ProcessId) == stat &&
                GetEffectiveUid() == _uid && !IsExited;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or ObjectDisposedException
            or EntryPointNotFoundException or DllNotFoundException)
        {
            return false;
        }
    }

    internal ulong? CaptureWorkingSetBytes()
    {
        try
        {
            if (!IsCurrent()) return null;
            var bytes = ParseWorkingSetBytes(ReadProcText(_processDirectory, _processDirectoryIdentity.Mount, "status"));
            return IsCurrent() ? bytes : null;
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or ObjectDisposedException
            or EntryPointNotFoundException or DllNotFoundException or DecoderFallbackException)
        {
            return null;
        }
    }

    internal static ulong? ParseWorkingSetBytes(string status)
    {
        ulong? bytes = null;
        var rows = status.AsSpan();
        while (!rows.IsEmpty)
        {
            int end = rows.IndexOf('\n');
            var row = end < 0 ? rows : rows[..end];
            rows = end < 0 ? default : rows[(end + 1)..];
            if (!row.StartsWith("VmRSS:", StringComparison.Ordinal)) continue;
            if (bytes.HasValue) return null;

            var fields = row[6..].Trim(" \t");
            int separator = fields.IndexOfAny(' ', '\t');
            if (separator <= 0 || !fields[separator..].Trim(" \t").SequenceEqual("kB")) return null;
            var number = fields[..separator];
            if (number.IndexOfAnyExceptInRange('0', '9') >= 0 ||
                !ulong.TryParse(number, NumberStyles.None, CultureInfo.InvariantCulture, out ulong kilobytes) ||
                kilobytes > ulong.MaxValue / 1024) return null;
            bytes = checked(kilobytes * 1024);
        }
        return bytes;
    }

    public void Dispose()
    {
        _processRoot.Dispose();
        _processDirectory.Dispose();
        _pidfd.Dispose();
    }

    internal static SafeFileHandle OpenProc()
    {
        var proc = RequireDescriptor(OpenNative("/proc", PathOnly | DirectoryOnly | CloseOnExec | NoFollow));
        try
        {
            if (FileSystem(proc, out var info) != 0 || info.Type != ProcFsMagic) throw Refused();
            return proc;
        }
        catch
        {
            proc.Dispose();
            throw;
        }
    }

    internal static SafeFileHandle OpenSelf(SafeFileHandle proc, ulong procMount)
    {
        using var numericSelf = OpenChild(proc, ProcessName(Environment.ProcessId), PathOnly | DirectoryOnly | NoFollow);
        RequireProcLink(proc, procMount, "self");
        var self = OpenChild(proc, "self", PathOnly | DirectoryOnly);
        try
        {
            var identity = ReadIdentity(self, DirectoryMode);
            // /proc may be mounted for an ancestor PID namespace. Its numeric view must
            // agree with the namespace in which pidfd_open interpreted the request.
            if (identity.Mount != procMount || identity != ReadIdentity(numericSelf, DirectoryMode)) throw Refused();
            return self;
        }
        catch
        {
            self.Dispose();
            throw;
        }
    }

    internal static SafeFileHandle OpenProcRoot(SafeFileHandle directory, ulong procMount)
    {
        RequireProcLink(directory, procMount, "root");
        return OpenChild(directory, "root", PathOnly | DirectoryOnly);
    }

    internal static ProcessScope ReadScope(SafeFileHandle directory, ulong procMount, SafeFileHandle root) => new(
        ReadIdentity(root, DirectoryMode), ReadNamespace(directory, procMount, "ns/pid"),
        ReadNamespace(directory, procMount, "ns/user"), ReadNamespace(directory, procMount, "ns/mnt"));

    private static FileIdentity ReadNamespace(SafeFileHandle directory, ulong procMount, string child)
    {
        RequireProcLink(directory, procMount, child);
        using var linkTarget = OpenChild(directory, child, PathOnly);
        return ReadIdentity(linkTarget, RegularMode);
    }

    private static void RequireProcLink(SafeFileHandle directory, ulong procMount, string child)
    {
        if (ReadIdentity(directory, SymlinkMode, child, SymlinkNoFollow).Mount != procMount) throw Refused();
    }

    private static ProcessStat ReadProcessStat(SafeFileHandle directory, ulong procMount, int processId) =>
        ParseProcessStat(ReadProcText(directory, procMount, "stat"), processId);

    internal static void RequireUid(SafeFileHandle directory, ulong procMount, uint uid)
    {
        if (!UidsMatch(ReadProcText(directory, procMount, "status"), uid)) throw Refused();
    }

    internal static string ReadProcText(SafeFileHandle directory, ulong procMount, string child)
    {
        var buffer = ArrayPool<byte>.Shared.Rent(MaximumProcTextBytes);
        try
        {
            int length = ReadProcBytes(directory, procMount, child, buffer.AsSpan(0, MaximumProcTextBytes));
            return Encoding.Latin1.GetString(buffer, 0, length);
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(buffer);
        }
    }

    private static string ReadTempDirectory(SafeFileHandle directory, ulong procMount, int expectedLength)
    {
        var buffer = ArrayPool<byte>.Shared.Rent(expectedLength + 1);
        try
        {
            int length = ReadProcBytes(directory, procMount, "environ", buffer.AsSpan(0, expectedLength + 1));
            // Procfs can report EOF on unreadable environment pages rather than an error.
            if (length != expectedLength) throw Refused();
            return ParseTempDirectory(buffer, length);
        }
        finally
        {
            ArrayPool<byte>.Shared.Return(buffer, clearArray: true);
        }
    }

    private static int ReadProcBytes(SafeFileHandle directory, ulong procMount, string child, Span<byte> destination)
    {
        var identity = ReadIdentity(directory, RegularMode, child, SymlinkNoFollow);
        if (identity.Mount != procMount) throw Refused();
        using var file = OpenChild(directory, child, NoFollow | Nonblock);
        if (ReadIdentity(file, RegularMode) != identity) throw Refused();
        using var stream = new FileStream(file, FileAccess.Read, bufferSize: 1);
        int length = stream.ReadAtLeast(destination, destination.Length, throwOnEndOfStream: false);
        if (length == destination.Length) throw Refused();
        return length;
    }

    private static ProcessStat ParseProcessStat(string stat, int processId)
    {
        int open = stat.IndexOf(" (", StringComparison.Ordinal);
        int close = stat.LastIndexOf(')');
        if (open < 1 || close <= open + 1 || close + 2 >= stat.Length || stat[close + 1] != ' ' ||
            !int.TryParse(stat.AsSpan(0, open), NumberStyles.None, CultureInfo.InvariantCulture, out int observedPid) ||
            observedPid != processId)
            throw Refused();

        // comm can contain whitespace, newlines, and either parenthesis. The suffix
        // following its last closing parenthesis starts at proc stat field 3.
        var fields = stat.AsSpan(close + 2);
        var state = NextField(ref fields);
        if (state.Length != 1 || state[0] is not ('R' or 'S' or 'D' or 'T' or 't' or 'W' or 'K' or 'P' or 'I'))
            throw Refused();
        ulong ticks = 0, envStart = 0, envEnd = 0;
        for (int field = 4; field <= 51; field++)
        {
            var number = NextField(ref fields);
            switch (field)
            {
                case 22: ticks = RequireUnsigned(number); break;
                case 50: envStart = RequireUnsigned(number); break;
                case 51: envEnd = RequireUnsigned(number); break;
                default:
                    if (!number.IsEmpty && number[0] == '-') number = number[1..];
                    if (number.IsEmpty || number.IndexOfAnyExceptInRange('0', '9') >= 0) throw Refused();
                    break;
            }
        }
        if (ticks == 0 || envStart == 0 || envEnd < envStart || envEnd - envStart >= MaximumEnvironmentBytes)
            throw Refused();
        return new ProcessStat(ticks, envStart, envEnd);
    }

    private static bool UidsMatch(string status, uint uid)
    {
        bool found = false;
        var rows = status.AsSpan();
        while (!rows.IsEmpty)
        {
            int end = rows.IndexOf('\n');
            var row = end < 0 ? rows : rows[..end];
            rows = end < 0 ? default : rows[(end + 1)..];
            if (!row.StartsWith("Uid:", StringComparison.Ordinal)) continue;
            if (found) return false;
            found = true;
            var fields = row[4..];
            for (int i = 0; i < 4; i++)
            {
                if (!uint.TryParse(NextField(ref fields), NumberStyles.None, CultureInfo.InvariantCulture,
                        out uint observedUid) || observedUid != uid) return false;
            }
            if (!NextField(ref fields).IsEmpty) return false;
        }
        return found;
    }

    private static ulong RequireUnsigned(ReadOnlySpan<char> number) =>
        ulong.TryParse(number, NumberStyles.None, CultureInfo.InvariantCulture, out ulong value) ? value : throw Refused();

    private static ReadOnlySpan<char> NextField(ref ReadOnlySpan<char> fields)
    {
        fields = fields.TrimStart();
        int split = fields.IndexOfAny(' ', '\t', '\n');
        if (split < 0) split = fields.Length;
        var field = fields[..split];
        fields = fields[split..];
        return field;
    }

    private static string ParseTempDirectory(byte[] buffer, int length)
    {
        ReadOnlySpan<byte> entries = buffer.AsSpan(0, length);
        ReadOnlySpan<byte> value = default;
        bool found = false;
        while (!entries.IsEmpty)
        {
            int end = entries.IndexOf((byte)0);
            if (end < 0) throw Refused();
            var entry = entries[..end];
            entries = entries[(end + 1)..];
            if (!entry.StartsWith("TMPDIR="u8)) continue;
            if (found) throw Refused();
            found = true;
            value = entry[7..];
        }

        // CoreCLR v8.0.34 PAL GetTempPathA only reads TMPDIR and uses /tmp/
        // for both absent and empty values. An absolute path never depends on cwd.
        if (value.IsEmpty) return "/tmp";
        if (value[0] != (byte)'/') throw Refused();
        if (value.Length > 1 && value[^1] == (byte)'/')
        {
            if (value[^2] == (byte)'/') throw Refused();
            value = value[..^1];
        }
        if (value.Length == 1) return "/";
        var components = value[1..];
        while (true)
        {
            int separator = components.IndexOf((byte)'/');
            var component = separator < 0 ? components : components[..separator];
            if (component.IsEmpty || component.SequenceEqual("."u8) || component.SequenceEqual(".."u8)) throw Refused();
            if (separator < 0) break;
            components = components[(separator + 1)..];
        }
        try { return StrictUtf8.GetString(value); }
        catch (DecoderFallbackException) { throw Refused(); }
    }

    internal static bool HasExited(SafeFileHandle pidfd)
    {
        bool acquired = false;
        try
        {
            pidfd.DangerousAddRef(ref acquired);
            var descriptor = new PollDescriptor { FileDescriptor = pidfd.DangerousGetHandle().ToInt32(), Events = PollIn };
            int result = Poll(ref descriptor, 1, 0);
            if (result == 0 && descriptor.ReturnedEvents == 0) return false;
            const short exitEvents = PollIn | PollHangup;
            if (result == 1 && descriptor.ReturnedEvents != 0 && (descriptor.ReturnedEvents & ~exitEvents) == 0) return true;
            throw new IOException("Could not determine whether the retained Linux process exited.");
        }
        finally
        {
            if (acquired) pidfd.DangerousRelease();
        }
    }

    internal static FileIdentity ReadIdentity(SafeFileHandle handle, ushort expectedMode, string path = "",
        int flags = EmptyPath | SymlinkNoFollow)
    {
        if (Stat(handle, path, flags, IdentityMask, out var stat) != 0 ||
            (stat.Mask & IdentityMask) != IdentityMask || (stat.Mode & 0xF000) != expectedMode ||
            stat.Inode == 0 || stat.MountId == 0) throw Refused();
        return new FileIdentity(stat.DeviceMajor, stat.DeviceMinor, stat.Inode, stat.MountId);
    }

    internal static (ushort Mode, uint Owner) ReadModeOwner(SafeFileHandle file)
    {
        const uint typeModeAndUid = 0x0B;
        if (Stat(file, "", EmptyPath | SymlinkNoFollow, typeModeAndUid, out var stat) != 0 ||
            (stat.Mask & typeModeAndUid) != typeModeAndUid) throw Refused();
        return (stat.Mode, stat.Uid);
    }

    internal static SafeFileHandle OpenChild(SafeFileHandle directory, string child, int flags) =>
        RequireDescriptor(OpenAt(directory, child, CloseOnExec | flags));

    internal static SafeFileHandle RequireDescriptor(nint fd)
    {
        if (fd < 0) throw new IOException("Linux CLR target metadata is unavailable.", new Win32Exception(Marshal.GetLastPInvokeError()));
        return new SafeFileHandle(fd, ownsHandle: true);
    }

    internal static string ProcessName(int processId) => processId.ToString(CultureInfo.InvariantCulture);
    private static IOException Refused() => new("Could not attest the Linux CLR attach target.");

    private readonly record struct ProcessStat(ulong StartTicks, ulong EnvironmentStart, ulong EnvironmentEnd)
    {
        internal int EnvironmentLength => (int)(EnvironmentEnd - EnvironmentStart);
    }

    internal readonly record struct FileIdentity(uint DeviceMajor, uint DeviceMinor, ulong Inode, ulong Mount);
    internal readonly record struct ProcessScope(FileIdentity Root, FileIdentity PidNamespace,
        FileIdentity UserNamespace, FileIdentity MountNamespace);

    [StructLayout(LayoutKind.Sequential)]
    private struct PollDescriptor
    {
        internal int FileDescriptor;
        internal short Events;
        internal short ReturnedEvents;
    }

    // Fixed linux/uapi/linux/stat.h layout. Device is stx_dev, not stx_rdev.
    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct StatInfo
    {
        [FieldOffset(0)] internal uint Mask;
        [FieldOffset(20)] internal uint Uid;
        [FieldOffset(28)] internal ushort Mode;
        [FieldOffset(32)] internal ulong Inode;
        [FieldOffset(136)] internal uint DeviceMajor;
        [FieldOffset(140)] internal uint DeviceMinor;
        [FieldOffset(144)] internal ulong MountId;
    }

    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct FsInfo { [FieldOffset(0)] internal long Type; }

    [DllImport("libc", EntryPoint = "syscall", SetLastError = true)]
    internal static extern nint OpenPidfd(nint number, int pid, uint flags);

    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    internal static extern int OpenNative([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);

    [DllImport("libc", EntryPoint = "openat", SetLastError = true)]
    private static extern int OpenAt(SafeFileHandle directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);

    [DllImport("libc", EntryPoint = "statx", SetLastError = true)]
    private static extern int Stat(SafeFileHandle directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path,
        int flags, uint mask, out StatInfo info);

    [DllImport("libc", EntryPoint = "fstatfs", SetLastError = true)]
    private static extern int FileSystem(SafeFileHandle handle, out FsInfo info);

    [DllImport("libc", EntryPoint = "geteuid")]
    internal static extern uint GetEffectiveUid();

    [DllImport("libc", EntryPoint = "poll", SetLastError = true)]
    private static extern int Poll(ref PollDescriptor descriptor, nuint count, int timeout);
}
