using System.ComponentModel;
using System.Runtime.InteropServices;
using FileStatus = NetCoreDbg.Mcp.Stateless.UnixShimFile.FileStatus;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class DarwinClrAttachPipeLease : IDisposable
{
    private const string StageParent = "/private/tmp";
    private const int DirectoryType = 0x4000, FifoType = 0x1000, Permissions = 0x0fff, Type = 0xf000;
    private const int OwnerDirectory = 0x1c0, OwnerReadWrite = 0x180, StickyTemp = 0x3ff;
    private readonly uint _uid;
    private readonly string _source;
    private readonly FileStatus _sourceIdentity;
    private readonly Endpoint _input, _output;
    private FileStatus? _directory;
    private bool _created;

    private DarwinClrAttachPipeLease(string source, FileStatus sourceIdentity, uint uid, string prefix)
    {
        _source = source;
        _sourceIdentity = sourceIdentity;
        _uid = uid;
        TemporaryDirectory = Path.Combine(StageParent, "ncd-" + Guid.NewGuid().ToString("N")[..16]);
        _input = new(Path.Combine(source, prefix + "-in"), Path.Combine(TemporaryDirectory, prefix + "-in"), uid);
        _output = new(Path.Combine(source, prefix + "-out"), Path.Combine(TemporaryDirectory, prefix + "-out"), uid);
        if (_input.Identity.Dev == _output.Identity.Dev && _input.Identity.Inode == _output.Identity.Inode)
            throw new IOException("The original CLR FIFO endpoints are not distinct.");
    }

    internal string TemporaryDirectory { get; }

    internal sealed class AdmissionCleanupException(DarwinClrAttachPipeLease lease, Exception startup, Exception cleanup)
        : IOException("Cleanup of the refused Darwin CLR FIFO lease is unconfirmed.", new AggregateException(startup, cleanup))
    {
        internal DarwinClrAttachPipeLease Lease { get; } = lease;
    }

    internal static DarwinClrAttachPipeLease Open(DarwinClrAttachTarget target)
    {
        var source = CanonicalPath(target.ClrTempDirectory);
        var uid = EffectiveUid();
        if (!UnixShimFile.TryInspect(source, out var original) || !IsSafeTemp(original, uid) ||
            !UnixShimFile.TryInspect(StageParent, out var parent) || !IsStickyTemp(parent) || parent.Dev != original.Dev || !target.IsCurrent())
            throw new IOException("A safe private Darwin CLR FIFO directory is not available for the original process.");
        var prefix = FormattableString.Invariant($"clr-debug-pipe-{target.ProcessId}-{target.StartSeconds}");
        var lease = new DarwinClrAttachPipeLease(source, original, uid, prefix);
        try
        {
            if (!target.IsCurrent() || MakeDirectory(lease.TemporaryDirectory, OwnerDirectory) != 0)
                throw new IOException("Could not create the private Darwin CLR FIFO directory.");
            lease._created = true;
            // The creation identity is captured before the mode check so a refused admission
            // can still remove the empty directory it provably created.
            if (!UnixShimFile.TryInspect(lease.TemporaryDirectory, out var directory) || !lease.IsOwnedDirectory(directory))
                throw new IOException("Could not identify the created Darwin CLR FIFO directory.");
            lease._directory = directory;
            if (!lease.IsPrivateDirectory(directory))
                throw new IOException("The Darwin CLR FIFO directory is not owner-only.");
            lease._input.Bind();
            lease._output.Bind();
            if (!target.IsCurrent() || !lease.OriginalsAndLinksMatch() || !target.IsCurrent())
                throw new IOException("The original Darwin CLR endpoints changed during preparation.");
            return lease;
        }
        catch (Exception startup)
        {
            try { lease.Dispose(); }
            catch (Exception cleanup) { throw new AdmissionCleanupException(lease, startup, cleanup); }
            throw;
        }
    }

    internal bool OriginalsAndLinksMatch()
    {
        try
        {
            return UnixShimFile.TryInspect(_source, out var current) && IsSafeTemp(current, _uid) && SameInode(_sourceIdentity, current) &&
                DirectoryMatches() && _input.Matches() && _output.Matches();
        }
        catch (IOException) { return false; }
    }

    public void Dispose()
    {
        if (!_created) return;
        if (!UnixShimFile.TryInspect(TemporaryDirectory, out var current))
        {
            _created = false;
            return;
        }
        if (_directory is not { } directory || !IsOwnedDirectory(current) || !SameInode(directory, current))
            throw new IOException("The private Darwin CLR FIFO directory changed and was preserved.");
        _output.Remove();
        _input.Remove();
        if (!UnixShimFile.TryInspect(TemporaryDirectory, out var beforeRemoval))
        {
            _created = false;
            return;
        }
        if (!IsOwnedDirectory(beforeRemoval) || !SameInode(directory, beforeRemoval))
            throw new IOException("The private Darwin CLR FIFO directory changed before removal.");
        // A non-empty directory is not ours to clear: rmdir fails and the entry is retained.
        Directory.Delete(TemporaryDirectory, recursive: false);
        _created = false;
    }

    private bool DirectoryMatches() => _directory is { } original && UnixShimFile.TryInspect(TemporaryDirectory, out var current) &&
        IsPrivateDirectory(current) && SameInode(original, current);

    private bool IsPrivateDirectory(FileStatus current) => IsOwnedDirectory(current) && current.Mode == (DirectoryType | OwnerDirectory);
    private bool IsOwnedDirectory(FileStatus current) => (current.Mode & Type) == DirectoryType && current.Uid == _uid;
    private static bool IsStickyTemp(FileStatus current) => current.Uid == 0 && current.Mode == (DirectoryType | StickyTemp);
    private static bool IsSafeTemp(FileStatus current, uint uid) => IsStickyTemp(current) ||
        (current.Mode & Type) == DirectoryType && current.Uid == uid && (current.Mode & 0x12) == 0;
    private static bool SameInode(FileStatus left, FileStatus right) => left.Dev == right.Dev && left.Inode == right.Inode;

    internal static bool IsOwnedFifo(int mode, uint owner, uint expectedOwner) => owner == expectedOwner &&
        (mode & (Type | Permissions)) is (FifoType | OwnerDirectory) or (FifoType | OwnerReadWrite);

    private sealed class Endpoint
    {
        private readonly string _source, _private;
        private readonly uint _uid;
        private bool _linked;

        internal Endpoint(string source, string path, uint uid)
        {
            _source = source;
            _private = path;
            _uid = uid;
            if (!UnixShimFile.TryInspect(source, out var original) || !IsOwnedFifo(original))
                throw new IOException("An original Darwin CLR endpoint is not an owner-only FIFO.");
            Identity = original;
        }

        internal FileStatus Identity { get; }
        private bool IsOwnedFifo(FileStatus current) => DarwinClrAttachPipeLease.IsOwnedFifo(current.Mode, current.Uid, _uid);
        private bool IsOriginal(FileStatus current) => IsOwnedFifo(current) && SameInode(Identity, current);

        // Removal is bound to the immutable identity taken at bind time: the same FIFO inode
        // stays ours if its access mode later changes, and another inode is never removed.
        private bool IsOriginalFifo(FileStatus current) =>
            (current.Mode & Type) == FifoType && current.Uid == _uid && SameInode(Identity, current);
        internal bool Matches() => _linked && UnixShimFile.TryInspect(_source, out var original) && IsOriginal(original) &&
            UnixShimFile.TryInspect(_private, out var linked) && IsOriginal(linked);

        internal void Bind()
        {
            if (!UnixShimFile.TryInspect(_source, out var current) || !IsOriginal(current) || Link(_source, _private) != 0)
                throw new IOException("Could not bind the original Darwin CLR FIFO.");
            _linked = true;
        }

        internal void Remove()
        {
            if (!_linked) return;
            if (UnixShimFile.TryInspect(_private, out var current))
            {
                if (!IsOriginalFifo(current))
                    throw new IOException("A Darwin CLR FIFO link changed and was preserved.");
                File.Delete(_private);
            }
            _linked = false;
        }
    }

    private static string CanonicalPath(string path)
    {
        var resolved = RealPath(path, IntPtr.Zero);
        if (resolved == IntPtr.Zero)
            throw new IOException("Could not resolve the original Darwin CLR temporary directory.", new Win32Exception(Marshal.GetLastPInvokeError()));
        try { return Marshal.PtrToStringUTF8(resolved) ?? throw new IOException("Invalid Darwin CLR temporary directory."); }
        finally { Free(resolved); }
    }

    [DllImport("libc", EntryPoint = "geteuid")]
    private static extern uint EffectiveUid();

    [DllImport("libc", EntryPoint = "realpath", SetLastError = true)]
    private static extern IntPtr RealPath([MarshalAs(UnmanagedType.LPUTF8Str)] string path, IntPtr buffer);

    [DllImport("libc", EntryPoint = "free")]
    private static extern void Free(IntPtr pointer);

    [DllImport("libc", EntryPoint = "mkdir", SetLastError = true)]
    private static extern int MakeDirectory([MarshalAs(UnmanagedType.LPUTF8Str)] string path, uint mode);

    [DllImport("libc", EntryPoint = "link", SetLastError = true)]
    private static extern int Link([MarshalAs(UnmanagedType.LPUTF8Str)] string source, [MarshalAs(UnmanagedType.LPUTF8Str)] string destination);
}
