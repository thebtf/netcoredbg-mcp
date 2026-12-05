using System.ComponentModel;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LinuxClrAttachPipeLease : IDisposable
{
    private const int AtCurrentDirectory = -100;
    private const int AtSymlinkFollow = 0x400;
    private const int AtRemoveDirectory = 0x200;
    private const int AtEmptyPath = 0x1000;
    private const int NoSuchEntry = 2;
    private const ulong PathOnly = 0x200000;
    private const ulong CloseOnExec = 0x80000;
    private const ulong NoMounts = 0x1;
    private const ulong NoSymlinks = 0x4;
    private const ulong Beneath = 0x8;
    private const uint RequiredStat = 0x10f; // Type, mode, link count, UID, inode.
    private const ushort DirectoryType = 0x4000;
    private const ushort FifoType = 0x1000;
    private const ushort OwnerOnly = 0x1c0; // 0700
    private const ushort OwnerReadWrite = 0x180; // 0600
    private const ushort SharedStickyTemp = 0x3ff; // 01777
    private const ushort OtherWrite = 0x12; // 0022
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    private readonly object gate = new();
    private readonly string[] sourceComponents;
    private readonly string directoryName;
    private readonly uint uid;
    private readonly SafeFileHandle source;
    private readonly StatInfo sourceIdentity;
    private readonly Endpoint input;
    private readonly Endpoint output;
    private SafeFileHandle? destination;
    private bool createdDirectory;
    private bool disposed;

    private LinuxClrAttachPipeLease(string path, string[] components, string prefix, uint uid,
        SafeFileHandle source, StatInfo sourceIdentity)
    {
        sourceComponents = components;
        directoryName = $"netcoredbg-clr-{Guid.NewGuid():N}";
        TemporaryDirectory = Path.Combine(path, directoryName);
        this.uid = uid;
        this.source = source;
        this.sourceIdentity = sourceIdentity;
        input = new Endpoint(prefix + "-in");
        output = new Endpoint(prefix + "-out");
    }

    internal string TemporaryDirectory { get; }

    internal static LinuxClrAttachPipeLease Open(string attestedClrTempDirectory, int processId, ulong kernelStartTicks,
        Action<string>? beforeAdmissionRecheckForTest = null)
    {
        if (!LinuxRegularJsonFile.Supported)
            throw new PlatformNotSupportedException("The CLR FIFO lease requires Linux x64 or arm64.");
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(processId);
        ArgumentOutOfRangeException.ThrowIfZero(kernelStartTicks);
        var components = ParseSourcePath(attestedClrTempDirectory);
        var uid = EffectiveUserId();
        var prefix = FormattableString.Invariant($"clr-debug-pipe-{processId}-{kernelStartTicks}");
        var source = OpenSourceDirectory(components, uid, out var sourceIdentity);
        var lease = new LinuxClrAttachPipeLease(attestedClrTempDirectory, components, prefix, uid, source, sourceIdentity);
        try
        {
            lease.CreateLinks();
            beforeAdmissionRecheckForTest?.Invoke(lease.TemporaryDirectory);
            if (!lease.OriginalsAndLinksMatch())
                throw new IOException("The original CLR FIFOs or their private links changed during admission.");
            return lease;
        }
        catch (Exception failure)
        {
            try { lease.Dispose(); }
            catch (Exception cleanup)
            {
                throw new LinuxClrAttachPipeAdmissionCleanupException(lease, cleanup, failure);
            }
            throw;
        }
    }

    internal bool OriginalsAndLinksMatch()
    {
        lock (gate)
        {
            if (disposed || destination is not { } directory) return false;
            try
            {
                using var currentSource = OpenSourceDirectory(sourceComponents, uid, out var currentSourceIdentity);
                if (!currentSourceIdentity.SameInode(sourceIdentity)) return false;
                using var currentDirectory = OpenChild(currentSource, directoryName);
                var directoryIdentity = ReadStat(currentDirectory);
                return IsPrivateDirectory(directoryIdentity) && directoryIdentity.SameInode(ReadStat(directory)) &&
                    MatchesPairEntry(currentSource, currentDirectory, input) &&
                    MatchesPairEntry(currentSource, currentDirectory, output);
            }
            catch (IOException) { return false; }
        }
    }

    public void Dispose()
    {
        lock (gate)
        {
            if (disposed) return;
            List<IOException>? failures = null;
            try
            {
                if (createdDirectory)
                {
                    if (destination is not { } directory)
                        throw new IOException("The newly created CLR FIFO lease directory could not be pinned for cleanup.");
                    RemoveLink(directory, input, ref failures);
                    RemoveLink(directory, output, ref failures);
                    if (failures is null) RemoveDirectory(directory);
                }
            }
            catch (IOException failure) { (failures ??= []).Add(failure); }
            if (failures is not null)
                throw new IOException("CLR FIFO lease cleanup was incomplete.", new AggregateException(failures));
            ReleaseHandles();
        }
    }

    private void ReleaseHandles()
    {
        disposed = true;
        destination?.Dispose();
        input.Handle?.Dispose();
        output.Handle?.Dispose();
        source.Dispose();
    }

    private void CreateLinks()
    {
        Pin(input);
        Pin(output);
        if (input.Identity.SameInode(output.Identity))
            throw new IOException("The two CLR FIFO names identify the same inode.");

        if (MakeDirectory(source, directoryName, OwnerOnly) != 0)
            throw NativeError("Could not create the private CLR FIFO lease directory.");
        createdDirectory = true;
        var directory = OpenChild(source, directoryName);
        destination = directory;
        var identity = ReadStat(directory);
        if (!IsPrivateDirectory(identity) || !identity.SameDevice(sourceIdentity))
            throw new IOException("The CLR FIFO lease directory is not private on the source filesystem.");
        Link(input, directory);
        Link(output, directory);
    }

    private void Pin(Endpoint endpoint)
    {
        var file = OpenChild(source, endpoint.Name);
        endpoint.Handle = file;
        endpoint.Identity = ReadStat(file);
        if (!IsFifo(endpoint.Identity) || endpoint.Identity.Links != 1)
            throw new IOException("An original CLR FIFO has an unsafe type, owner, mode, filesystem or link count.");
    }

    private static void Link(Endpoint endpoint, SafeFileHandle directory)
    {
        // linkat(2) documents following our own procfs fd as the capability-free alternative to AT_EMPTY_PATH.
        var original = endpoint.Handle!;
        var descriptor = "/proc/self/fd/" + original.DangerousGetHandle().ToInt64().ToString(CultureInfo.InvariantCulture);
        var result = LinkAt(AtCurrentDirectory, descriptor, directory, endpoint.Name, AtSymlinkFollow);
        GC.KeepAlive(original);
        if (result != 0) throw NativeError("Could not link an original CLR FIFO into the private directory.");
        endpoint.Linked = true;
    }

    private bool MatchesPairEntry(SafeFileHandle currentSource, SafeFileHandle currentDirectory, Endpoint endpoint)
    {
        using var original = OpenChild(currentSource, endpoint.Name);
        using var link = OpenChild(currentDirectory, endpoint.Name);
        return Matches(ReadStat(original)) && Matches(ReadStat(link));

        bool Matches(StatInfo current) => IsFifo(current) && current.Links == 2 &&
            current.Mode == endpoint.Identity.Mode && current.SameInode(endpoint.Identity);
    }

    private void RemoveLink(SafeFileHandle directory, Endpoint endpoint, ref List<IOException>? failures)
    {
        if (!endpoint.Linked) return;
        try
        {
            if (!IsPrivateDirectory(ReadStat(directory)))
                throw new IOException("The CLR FIFO lease directory is no longer private enough to remove a link safely.");
            SafeFileHandle current;
            try { current = OpenChild(directory, endpoint.Name); }
            catch (IOException failure) when (failure.InnerException is Win32Exception { NativeErrorCode: NoSuchEntry })
            {
                return; // The exact lease name is already absent.
            }
            using (current)
            {
                if (!ReadStat(current).SameInode(endpoint.Identity))
                    throw new IOException("A CLR FIFO lease link was replaced. The replacement was preserved.");
                if (UnlinkAt(directory, endpoint.Name, 0) != 0 && Marshal.GetLastPInvokeError() != NoSuchEntry)
                    throw NativeError("Could not remove an owned CLR FIFO lease link.");
            }
        }
        catch (IOException failure) { (failures ??= []).Add(failure); }
    }

    private void RemoveDirectory(SafeFileHandle directory)
    {
        if (!IsSafeSource(ReadStat(source), uid))
            throw new IOException("The CLR FIFO source directory no longer permits safe lease cleanup.");
        var pinned = ReadStat(directory);
        using var current = OpenChild(source, directoryName);
        if (pinned.Type != DirectoryType || pinned.Uid != uid || !ReadStat(current).SameInode(pinned))
            throw new IOException("The CLR FIFO lease directory was replaced. The replacement was preserved.");
        if (UnlinkAt(source, directoryName, AtRemoveDirectory) != 0)
            throw NativeError("Could not remove the owned CLR FIFO lease directory.");
    }

    private bool IsFifo(StatInfo info) => info.Type == FifoType && info.Uid == uid &&
        info.Permissions is OwnerOnly or OwnerReadWrite && info.SameDevice(sourceIdentity);

    private bool IsPrivateDirectory(StatInfo info) =>
        info.Type == DirectoryType && info.Uid == uid && info.Permissions == OwnerOnly;

    private static bool IsSharedTemp(StatInfo info) => info.Uid == 0 && info.Permissions == SharedStickyTemp;

    private static bool IsSafeSource(StatInfo info, uint uid) => info.Type == DirectoryType &&
        (IsSharedTemp(info) || (info.Uid == uid && (info.Permissions & OwnerOnly) == OwnerOnly &&
            (info.Permissions & OtherWrite) == 0));

    private static SafeFileHandle OpenSourceDirectory(string[] components, uint uid, out StatInfo info)
    {
        var current = OpenPath(AtCurrentDirectory, "/", NoSymlinks);
        try
        {
            foreach (var component in components)
            {
                var ancestor = ReadStat(current);
                if (ancestor.Type != DirectoryType || (!IsSharedTemp(ancestor) &&
                    ((ancestor.Uid != 0 && ancestor.Uid != uid) || (ancestor.Permissions & OtherWrite) != 0)))
                    throw new IOException("An ancestor of the CLR FIFO source directory is unsafe.");
                var next = OpenChild(current, component, allowMount: true);
                current.Dispose();
                current = next;
            }
            info = ReadStat(current);
            if (!IsSafeSource(info, uid))
                throw new IOException("The CLR FIFO source directory has an unsafe type, owner or mode.");
            return current;
        }
        catch { current.Dispose(); throw; }
    }

    private static string[] ParseSourcePath(string path)
    {
        if (string.IsNullOrEmpty(path) || path[0] != '/' || path.Contains('\0'))
            throw InvalidSourcePath();
        try { _ = StrictUtf8.GetByteCount(path); }
        catch (EncoderFallbackException) { throw InvalidSourcePath(); }
        if (path.Length == 1) return [];
        var components = path[1..].Split('/');
        foreach (var component in components)
            if (component is "" or "." or "..") throw InvalidSourcePath();
        return components;
    }

    private static ArgumentException InvalidSourcePath() =>
        new("The CLR FIFO source must be an absolute, lexically canonical Linux path.", "attestedClrTempDirectory");

    private static SafeFileHandle OpenChild(SafeFileHandle parent, string name, bool allowMount = false)
    {
        var child = OpenPath(parent.DangerousGetHandle().ToInt32(), name,
            NoSymlinks | Beneath | (allowMount ? 0 : NoMounts));
        GC.KeepAlive(parent);
        return child;
    }

    private static SafeFileHandle OpenPath(int parent, string name, ulong resolve)
    {
        // Same Linux x64/arm64 openat2 ABI as LinuxRegularJsonFile. O_PATH never opens a FIFO for I/O.
        var how = new OpenHow { Flags = PathOnly | CloseOnExec, Mode = 0, Resolve = resolve };
        var fd = OpenAt2(437, parent, name, in how, 24);
        if (fd < 0) throw NativeError("Could not pin a CLR FIFO lease path.");
        return new SafeFileHandle(fd, ownsHandle: true);
    }

    private static StatInfo ReadStat(SafeFileHandle file)
    {
        if (Stat(file, "", AtEmptyPath, RequiredStat, out var info) != 0)
            throw NativeError("Could not identify a pinned CLR FIFO lease inode.");
        if ((info.Mask & RequiredStat) != RequiredStat || info.Inode == 0)
            throw new IOException("The filesystem did not report the required CLR FIFO inode metadata.");
        return info;
    }

    private static IOException NativeError(string message) => new(message, new Win32Exception(Marshal.GetLastPInvokeError()));

    private sealed class Endpoint(string name)
    {
        internal string Name { get; } = name;
        internal SafeFileHandle? Handle;
        internal StatInfo Identity;
        internal bool Linked;
    }

    // linux/uapi/linux/stat.h: statx has a fixed layout, independent of libc.
    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct StatInfo
    {
        [FieldOffset(0)] internal uint Mask;
        [FieldOffset(16)] internal uint Links;
        [FieldOffset(20)] internal uint Uid;
        [FieldOffset(28)] internal ushort Mode;
        [FieldOffset(32)] internal ulong Inode;
        [FieldOffset(136)] internal uint DeviceMajor;
        [FieldOffset(140)] internal uint DeviceMinor;

        internal ushort Type => (ushort)(Mode & 0xf000);
        internal ushort Permissions => (ushort)(Mode & 0xfff);
        internal bool SameDevice(StatInfo other) => DeviceMajor == other.DeviceMajor && DeviceMinor == other.DeviceMinor;
        internal bool SameInode(StatInfo other) => Inode == other.Inode && SameDevice(other);
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct OpenHow { internal ulong Flags, Mode, Resolve; }

    [DllImport("libc", EntryPoint = "syscall", SetLastError = true)]
    private static extern nint OpenAt2(nint syscall, int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path,
        in OpenHow how, nuint size);

    [DllImport("libc", EntryPoint = "statx", SetLastError = true)]
    private static extern int Stat(SafeFileHandle fd, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags,
        uint mask, out StatInfo info);

    [DllImport("libc", EntryPoint = "geteuid")]
    private static extern uint EffectiveUserId();

    [DllImport("libc", EntryPoint = "mkdirat", SetLastError = true)]
    private static extern int MakeDirectory(SafeFileHandle parent, [MarshalAs(UnmanagedType.LPUTF8Str)] string name, uint mode);

    [DllImport("libc", EntryPoint = "linkat", SetLastError = true)]
    private static extern int LinkAt(int oldDirectory, [MarshalAs(UnmanagedType.LPUTF8Str)] string oldPath,
        SafeFileHandle newDirectory, [MarshalAs(UnmanagedType.LPUTF8Str)] string newPath, int flags);

    [DllImport("libc", EntryPoint = "unlinkat", SetLastError = true)]
    private static extern int UnlinkAt(SafeFileHandle parent, [MarshalAs(UnmanagedType.LPUTF8Str)] string name, int flags);
}

internal sealed class LinuxClrAttachPipeAdmissionCleanupException(
    LinuxClrAttachPipeLease lease, Exception rollbackFailure, Exception? admissionFailure = null)
    : IOException("CLR FIFO lease cleanup was incomplete.", admissionFailure is null ? rollbackFailure :
        new AggregateException(admissionFailure, rollbackFailure))
{
    internal LinuxClrAttachPipeLease Lease { get; } = lease;
}
