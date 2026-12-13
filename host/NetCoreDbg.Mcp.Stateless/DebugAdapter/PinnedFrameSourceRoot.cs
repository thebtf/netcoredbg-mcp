using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;
using NetCoreDbg.Mcp.CodeSearch.Core;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class PinnedFrameSourceRoot(string prefix, SafeFileHandle directory, uint darwinDevice = 0) : IDisposable
{
    private const int MaximumSourceBytes = 1024 * 1024;

    internal static PinnedFrameSourceRoot? TryOpen(string path, bool allowOverlay = false)
    {
        try
        {
            if (!Path.IsPathFullyQualified(path)) return null;
            var full = Path.TrimEndingDirectorySeparator(Path.GetFullPath(path));
            var volume = Path.GetPathRoot(full)!;
            if (volume.Length == full.Length || !OrdinaryComponents(full.AsSpan(volume.Length))) return null;
            var prefix = full + Path.DirectorySeparatorChar;
            if (OperatingSystem.IsWindows())
                return new PinnedFrameSourceRoot(prefix, NativeShimStage.OpenScopedSourceDirectory(full));
            if (LinuxRegularJsonFile.Supported)
                return new PinnedFrameSourceRoot(prefix, LinuxRegularJsonFile.OpenScopedDirectory(full, allowOverlay));
            // Old Darwin kernels may ignore unrecognized open flags. Do not use a weaker fall-through.
            if (!OperatingSystem.IsMacOSVersionAtLeast(15, 5)) return null;
            var root = OpenDarwin(DarwinCurrentDirectory, full, DarwinDirectory);
            try
            {
                var metadata = DarwinMetadata(root, directory: true);
                return new PinnedFrameSourceRoot(prefix, root, metadata.Device);
            }
            catch { root.Dispose(); throw; }
        }
        catch (Exception exception) when (Unavailable(exception)) { return null; }
    }

    internal IReadOnlyList<FrameSourceLine>? TryRead(string? path, long line, CancellationToken token)
    {
        if (path is null || line is < 1 or > MaximumSourceBytes) return null;
        token.ThrowIfCancellationRequested();
        try
        {
            if (!Path.IsPathFullyQualified(path) || Path.GetPathRoot(path) is not { } volume
                || !OrdinaryComponents(path.AsSpan(volume.Length))) return null;
            var full = Path.GetFullPath(path);
            if (!IsSourceExtension(Path.GetExtension(full.AsSpan()))) return null;
            using var source = OpenFile(full, MaximumSourceBytes);
            return FrameSourceWindow.Read(source, line, token);
        }
        catch (Exception exception) when (Unavailable(exception)) { return null; }
    }

    internal FileStream OpenFile(string full, int maximumBytes)
    {
        var relative = RelativeWorkspacePath(full);
        return OperatingSystem.IsWindows() ? NativeShimStage.OpenScopedSourceFile(directory, relative)
            : OperatingSystem.IsLinux() ? LinuxRegularJsonFile.OpenScopedSource(directory, relative, maximumBytes)
            : OpenDarwinSource(relative);
    }

    internal (byte[] Content, DarwinRegularJsonFile.DiagnosticTimestamp Modified) ReadDarwinDiagnostic(string full, int maximumBytes) =>
        DarwinRegularJsonFile.ReadScopedDiagnostic(directory, darwinDevice, RelativeWorkspacePath(full), maximumBytes);

    internal bool HasDiagnosticArtifact(string full)
    {
        var relative = RelativeWorkspacePath(full);
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux())
        {
            using var source = OpenDarwinSource(relative);
            return true;
        }
        using var identity = OperatingSystem.IsWindows()
            ? NativeShimStage.PinScopedDiagnosticFile(directory, relative, exactName: false)
            : LinuxRegularJsonFile.PinScopedDiagnosticFile(directory, relative);
        return identity is not null;
    }

    internal readonly record struct DiagnosticFileVersion(ulong Device, ulong Low, ulong High, ulong Size, decimal Modified);

    internal static DiagnosticFileVersion ReadDiagnosticFileVersion(SafeFileHandle file)
    {
        var (device, low, high, size) = ReadDiagnosticIdentity(file);
        return new(device, low, high, size, DiagnosticWriteNanoseconds(file));
    }

    internal (ulong Device, ulong Low, ulong High) ReadDiagnosticDirectoryIdentity(string full)
    {
        full = Path.TrimEndingDirectorySeparator(full);
        if (full == prefix[..^1]) return DirectoryIdentity(directory);
        if (OperatingSystem.IsWindows() && full.Equals(prefix[..^1], StringComparison.OrdinalIgnoreCase))
        {
            NativeShimStage.VerifyScopedSourceDirectoryAlias(directory, full);
            return DirectoryIdentity(directory);
        }
        using var folder = OperatingSystem.IsWindows()
            ? NativeShimStage.OpenScopedDiagnosticDirectory(directory, RelativeWorkspacePath(full))
            : LinuxRegularJsonFile.OpenScopedDiagnosticDirectory(directory, RelativeWorkspacePath(full));
        return DirectoryIdentity(folder);
    }

    private static (ulong, ulong, ulong) DirectoryIdentity(SafeFileHandle handle)
    {
        var (device, low, high, _) = ReadDiagnosticIdentity(handle);
        return (device, low, high);
    }

    private static (ulong Device, ulong Low, ulong High, ulong Size) ReadDiagnosticIdentity(SafeFileHandle handle) =>
        OperatingSystem.IsWindows() ? NativeShimStage.ReadDiagnosticIdentity(handle) : LinuxRegularJsonFile.ReadDiagnosticIdentity(handle);

    internal (FileStream? File, string Path, decimal Modified)? FindNewestDiagnostic(string full, Func<string, bool> matches,
        (decimal Modified, string Name)? since, int maximumBytes, bool open, CancellationToken token,
        Func<SafeFileHandle, bool>? eligible = null, (ulong Device, ulong Low, ulong High)? expectedDirectory = null)
    {
        full = Path.TrimEndingDirectorySeparator(full);
        SafeFileHandle? folder = null;
        SafeFileHandle? winner = null;
        try
        {
            string? explicitName = null;
            string parent = full;
            var rootPath = prefix[..^1];
            string? relativeParent = null;
            if (OperatingSystem.IsWindows() && string.Equals(full, rootPath, StringComparison.OrdinalIgnoreCase))
            {
                folder = NativeShimStage.OpenScopedSourceDirectory(full, list: true);
                NativeShimStage.VerifyDiagnosticDirectoryIdentity(directory, folder);
            }
            else if (full != rootPath)
            {
                try
                {
                    relativeParent = RelativeWorkspacePath(full);
                    folder = OpenDirectory(relativeParent);
                }
                catch (Exception error) when (error is DirectoryNotFoundException ||
                    error is IOException { InnerException: Win32Exception { NativeErrorCode: 267 } })
                {
                    parent = Path.GetDirectoryName(full)!;
                    explicitName = Path.GetFileName(full);
                    string relative = RelativeWorkspacePath(full);
                    int lastSeparator = relative.Length - explicitName.Length - 1;
                    relativeParent = lastSeparator < 0 ? null : relative[..lastSeparator];
                }
            }
            var parentHandle = folder ?? directory;
            if (expectedDirectory is { } expected && DirectoryIdentity(parentHandle) != expected)
                throw new IOException("The diagnostic directory changed before enumeration.");
            IEnumerable<string> names = explicitName is not null ? [explicitName] : OperatingSystem.IsWindows()
                ? NativeShimStage.EnumerateScopedDiagnosticNames(parentHandle)
                : LinuxRegularJsonFile.EnumerateScopedDiagnosticNames(parentHandle);
            var best = since;
            foreach (var name in names)
            {
                token.ThrowIfCancellationRequested();
                if (!OrdinaryComponents(name) || (explicitName is null && !matches(name))) continue;
                string entry = relativeParent is null ? name : Path.Combine(relativeParent, name);
                var candidate = OperatingSystem.IsWindows() ? NativeShimStage.PinScopedDiagnosticFile(directory, entry)
                    : LinuxRegularJsonFile.PinScopedDiagnosticFile(directory, entry);
                if (candidate is null) continue;
                try
                {
                    if (eligible is not null && !eligible(candidate)) continue;
                    decimal modified = DiagnosticWriteNanoseconds(candidate);
                    if (best is { } boundary && (modified < boundary.Modified ||
                        modified == boundary.Modified && CompareDiagnosticNames(name, boundary.Name) <= 0)) continue;
                    winner?.Dispose();
                    winner = candidate;
                    candidate = null;
                    best = (modified, name);
                }
                finally { candidate?.Dispose(); }
            }
            if (winner is null || best is not { } selected) return null;
            token.ThrowIfCancellationRequested();
            string selectedEntry = relativeParent is null ? selected.Name : Path.Combine(relativeParent, selected.Name);
            if (folder is not null && relativeParent is not null)
            {
                using var current = OpenDirectory(relativeParent);
                if (OperatingSystem.IsWindows()) NativeShimStage.VerifyDiagnosticDirectoryIdentity(folder, current);
                else LinuxRegularJsonFile.VerifyDiagnosticDirectoryIdentity(folder, current);
            }
            if (!open) return (null, Path.Combine(parent, selected.Name), selected.Modified);
            var file = OperatingSystem.IsWindows() ? NativeShimStage.OpenScopedDiagnosticFile(directory, selectedEntry, winner)
                : LinuxRegularJsonFile.OpenPinnedDiagnosticFile(winner, selectedEntry, maximumBytes);
            try
            {
                if (DiagnosticWriteNanoseconds(file.SafeFileHandle) != selected.Modified)
                    throw new IOException("Diagnostic artifact changed during selection.");
                return (file, Path.Combine(parent, selected.Name), selected.Modified);
            }
            catch { file.Dispose(); throw; }
        }
        finally { winner?.Dispose(); folder?.Dispose(); }

        SafeFileHandle OpenDirectory(string relative) => OperatingSystem.IsWindows()
            ? NativeShimStage.OpenScopedDiagnosticDirectory(directory, relative)
            : LinuxRegularJsonFile.OpenScopedDiagnosticDirectory(directory, relative);
    }

    internal static decimal DiagnosticWriteNanoseconds(SafeFileHandle file) => OperatingSystem.IsLinux()
        ? LinuxRegularJsonFile.DiagnosticWriteNanoseconds(file)
        : ((decimal)File.GetLastWriteTimeUtc(file).Ticks - DateTime.UnixEpoch.Ticks) * 100;

    internal void RequireDiagnosticPathWithinProject(string full)
    {
        if (full != prefix[..^1]) _ = RelativeWorkspacePath(full);
    }

    internal static int CompareDiagnosticNames(string left, string right)
    {
        var a = left.EnumerateRunes();
        var b = right.EnumerateRunes();
        while (a.MoveNext())
        {
            if (!b.MoveNext()) return 1;
            int order = a.Current.Value - b.Current.Value;
            if (order != 0) return order;
        }
        return b.MoveNext() ? -1 : 0;
    }

    private string RelativeWorkspacePath(string full)
    {
        if (!Path.IsPathFullyQualified(full) || Path.GetPathRoot(full) is not { } volume ||
            !OrdinaryComponents(full.AsSpan(volume.Length)) || full.Length <= prefix.Length)
            throw new ArgumentException("Path does not identify an ordinary workspace file.");
        if (!full.StartsWith(prefix, StringComparison.Ordinal))
        {
            if (!OperatingSystem.IsWindows() || !full.StartsWith(prefix, StringComparison.OrdinalIgnoreCase))
                throw new ArgumentException("Plan path outside project root");
            try { NativeShimStage.VerifyScopedSourceDirectoryAlias(directory, full[..(prefix.Length - 1)]); }
            catch (IOException exception) { throw new ArgumentException("Plan path outside project root", exception); }
        }
        return full[prefix.Length..];
    }

    public void Dispose() => directory.Dispose();

    private static bool IsSourceExtension(ReadOnlySpan<char> extension) =>
        extension.Equals(".cs", StringComparison.OrdinalIgnoreCase) || extension.Equals(".fs", StringComparison.OrdinalIgnoreCase)
        || extension.Equals(".fsx", StringComparison.OrdinalIgnoreCase) || extension.Equals(".vb", StringComparison.OrdinalIgnoreCase)
        || extension.Equals(".razor", StringComparison.OrdinalIgnoreCase) || extension.Equals(".cshtml", StringComparison.OrdinalIgnoreCase);

    private static bool OrdinaryComponents(ReadOnlySpan<char> relative)
    {
        var windows = OperatingSystem.IsWindows();
        while (!relative.IsEmpty)
        {
            var end = windows ? relative.IndexOfAny('\\', '/') : relative.IndexOf('/');
            var component = end < 0 ? relative : relative[..end];
            if (component.IsEmpty || component is "." or ".." || component.Contains('\0')
                || (windows && (component[^1] is ' ' or '.' || component.Contains(':')))) return false;
            if (end < 0) return true;
            relative = relative[(end + 1)..];
        }
        return false;
    }

    private static bool Unavailable(Exception exception) =>
        exception is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException or EntryPointNotFoundException;

    private FileStream OpenDarwinSource(string relative)
    {
        var retain = false;
        SafeFileHandle source;
        try
        {
            directory.DangerousAddRef(ref retain);
            source = OpenDarwin(directory.DangerousGetHandle().ToInt32(), relative, DarwinBeneath);
        }
        finally { if (retain) directory.DangerousRelease(); }
        try
        {
            var metadata = DarwinMetadata(source, directory: false);
            if (metadata.Device != darwinDevice || metadata.Links != 1)
                throw new IOException("Workspace source is not an admitted regular file.");
            return new FileStream(source, FileAccess.Read, 8192, isAsync: false);
        }
        catch { source.Dispose(); throw; }
    }

    private const int DarwinCurrentDirectory = -2; // AT_FDCWD
    private const int DarwinDirectory = 0x00100000; // O_DIRECTORY
    private const int DarwinBeneath = 0x00001000; // O_RESOLVE_BENEATH
    private const int DarwinOpenFlags = 0x01000000 | 0x20000000 | 0x00020000 | 0x4; // CLOEXEC, NOFOLLOW_ANY, NOCTTY, NONBLOCK

    private static SafeFileHandle OpenDarwin(int relativeTo, string path, int flags)
    {
        var fd = DarwinOpenAt(relativeTo, path, DarwinOpenFlags | flags);
        if (fd < 0) throw new IOException("Could not open the scoped workspace path.");
        return new SafeFileHandle(fd, ownsHandle: true);
    }

    private static DarwinMetadataResult DarwinMetadata(SafeFileHandle fd, bool directory)
    {
        var request = new DarwinAttributeList
        {
            BitmapCount = 5,
            Common = 0x2 | 0x8, // ATTR_CMN_DEVID | ATTR_CMN_OBJTYPE
            File = directory ? 0u : 0x1u, // ATTR_FILE_LINKCOUNT
        };
        var expectedSize = directory ? 12u : 16u;
        if (DarwinGetAttributes(fd, in request, out var metadata, 16, 0x200 /* FSOPT_RETURN_REALDEV */) != 0
            || metadata.Length != expectedSize || metadata.Type != (directory ? 2u : 1u)) // VDIR / VREG
            throw new IOException("Could not verify the scoped workspace object.");
        return metadata;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct DarwinAttributeList
    {
        internal ushort BitmapCount, Reserved;
        internal uint Common, Volume, Directory, File, Fork;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct DarwinMetadataResult { internal uint Length, Device, Type, Links; }

    [DllImport("libc", EntryPoint = "openat", SetLastError = true)]
    private static extern int DarwinOpenAt(int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);

    [DllImport("libc", EntryPoint = "fgetattrlist", SetLastError = true)]
    private static extern int DarwinGetAttributes(SafeFileHandle file, in DarwinAttributeList list,
        out DarwinMetadataResult result, nuint size, nuint options);
}
