using System.Buffers.Binary;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class DarwinRegularJsonFile
{
    // Older kernels need not enforce the openat resolution flags.
    internal static bool Supported => OperatingSystem.IsMacOSVersionAtLeast(15, 5) &&
        RuntimeInformation.ProcessArchitecture is Architecture.X64 or Architecture.Arm64;

    private const int CurrentDirectory = -2; // AT_FDCWD
    private const int OpenBeneath = 0x1000; // O_RESOLVE_BENEATH
    private const int OpenDirectory = 0x40100000; // O_SEARCH (O_EXEC | O_DIRECTORY)
    private const int OpenFlags = 0x01000000 | 0x20000000 | 0x00020000 | 0x4; // CLOEXEC, NOFOLLOW_ANY, NOCTTY, NONBLOCK
    private const nuint NoFollow = 0x1, NoFollowAny = 0x800, RealDevice = 0x200; // FSOPT_*
    private const uint Regular = 1, Directory = 2; // VREG, VDIR
    private const uint IdentityAttributes = 0x80000000 | 0x2 | 0x8 | 0x200 | 0x02000000;
    private const int MetadataSize = 56, MaximumPathBytes = 1024;
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    internal static FileStream Open(string path, out string resolvedPath)
    {
        if (!Supported) throw new PlatformNotSupportedException("Darwin file observation requires macOS 15.5 or later on x64 or arm64.");
        int slash = path.LastIndexOf('/');
        string name = path[(slash + 1)..];
        if (name.Length == 0 || name is "." or "..") throw new NotRegularJsonFileException();
        string requestedParent = slash == 0 ? "/" : path[..slash];
        var original = MetadataAt(CurrentDirectory, path, NoFollow);
        RequireRegular(original);
        var originalParent = MetadataAt(CurrentDirectory, requestedParent, 0);
        if (originalParent.Type != Directory || original.Device != originalParent.Device)
            throw new IOException("The JSON file is not on its parent directory's file system.");

        // Resolve parent aliases such as /tmp without following the final file name. The
        // directory open rejects symlinks in the resolved path and must match the original parent.
        using var parent = OpenDescriptor(CurrentDirectory, CanonicalParent(requestedParent), OpenDirectory);
        var pinnedParent = DescriptorMetadata(parent, requestedParent);
        if (!SameObject(originalParent, pinnedParent)) throw new IOException("The JSON input directory changed before it could be pinned.");
        var attributes = new byte[12 + MaximumPathBytes];
        RequireLocalApfs(parent, attributes);

        int parentFd = parent.DangerousGetHandle().ToInt32();
        var before = MetadataAt(parentFd, name, NoFollow | NoFollowAny);
        RequireRegular(before);
        if (!SameObject(original, before)) throw new IOException("The JSON file changed before it could be opened.");

        // Darwin cannot make this metadata check and open atomic. The nonblocking open may
        // reach a replacement's open routine, but only the original regular object can be read.
        var file = OpenDescriptor(parentFd, name, OpenBeneath);
        try
        {
            var opened = DescriptorMetadata(file, path);
            RequireRegular(opened);
            if (!SameObject(before, opened)) throw new IOException("The opened JSON file is not the inspected object.");
            RequireLocalApfs(file, attributes);
            resolvedPath = DescriptorPath(file, attributes);
            return new FileStream(file, FileAccess.Read, 8192, isAsync: false);
        }
        catch { file.Dispose(); throw; }
    }

    internal static (byte[] Content, DiagnosticTimestamp Modified) ReadScopedDiagnostic(SafeFileHandle root,
        uint device, string relative, int maximumBytes)
    {
        var attributes = new byte[12 + MaximumPathBytes];
        RequireLocalApfs(root, attributes);
        int rootFd = root.DangerousGetHandle().ToInt32();
        var original = MetadataAt(rootFd, relative, NoFollow | NoFollowAny);
        RequireRegular(original);
        if (original.Device != device) throw new IOException("The diagnostic file is not on its project directory's file system.");

        // The metadata check and open are not atomic on Darwin. Check the original object again before reading.
        using var file = OpenDescriptor(rootFd, relative, OpenBeneath);
        var opened = DescriptorMetadata(file, relative);
        RequireRegular(opened);
        if (!SameObject(original, opened)) throw new IOException("The opened diagnostic file is not the inspected object.");
        RequireLocalApfs(file, attributes);
        var before = ReadVersion(file, relative);
        if (before.Links != 1) throw new IOException("The diagnostic file has more than one directory entry.");

        using var stream = new FileStream(file, FileAccess.Read, 8192, isAsync: false);
        if (!LinuxFileObservationWire.TryReadBounded(stream, maximumBytes, out var content, out var refusal))
            throw new IOException(refusal);
        if (before != ReadVersion(file, relative) || before.Size != content.Length ||
            !SameObject(opened, MetadataAt(rootFd, relative, NoFollow | NoFollowAny)))
            throw new IOException("Diagnostic JSON changed during the read.");
        return (content, new(before.ModifiedSeconds, before.ModifiedNanoseconds));
    }

    private static DiagnosticVersion ReadVersion(SafeFileHandle file, string path)
    {
        var request = new AttributeList { BitmapCount = 5, Common = 0xC00, File = 0x201 }; // MODTIME, CHGTIME, LINKCOUNT, DATALENGTH
        const int size = 48;
        if (GetDescriptorVersion(file, in request, out var version, size, 0) != 0) throw IoError(path);
        if (version.Length != size || version.ModifiedNanoseconds is < 0 or >= 1_000_000_000)
            throw new IOException("Darwin returned invalid diagnostic modification metadata.");
        return version;
    }

    internal readonly record struct DiagnosticTimestamp(long Seconds, long Nanoseconds)
    {
        internal decimal TotalNanoseconds => (decimal)Seconds * 1_000_000_000 + Nanoseconds;
    }

    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    private readonly record struct DiagnosticVersion
    {
        internal readonly uint Length;
        internal readonly long ModifiedSeconds, ModifiedNanoseconds, ChangedSeconds, ChangedNanoseconds;
        internal readonly uint Links;
        internal readonly long Size;
    }

    [DllImport("libc", EntryPoint = "fgetattrlist", SetLastError = true)]
    private static extern int GetDescriptorVersion(SafeFileHandle file, in AttributeList list, out DiagnosticVersion result,
        nuint size, nuint options);

    private static Identity MetadataAt(int directory, string path, nuint options)
    {
        var request = new AttributeList { BitmapCount = 5, Common = IdentityAttributes };
        if (GetAttributesAt(directory, path, in request, out var metadata, MetadataSize, RealDevice | options) != 0)
            throw IoError(path);
        return RequireIdentity(metadata);
    }

    private static Identity DescriptorMetadata(SafeFileHandle file, string path)
    {
        var request = new AttributeList { BitmapCount = 5, Common = IdentityAttributes };
        if (GetDescriptorAttributes(file, in request, out var metadata, MetadataSize, RealDevice) != 0) throw IoError(path);
        return RequireIdentity(metadata);
    }

    private static Identity RequireIdentity(Identity metadata)
    {
        if (metadata.Length != MetadataSize || metadata.Common != IdentityAttributes || metadata.FileId == 0)
            throw new IOException("The file system did not report a Darwin object identity.");
        return metadata;
    }

    private static void RequireRegular(Identity metadata)
    {
        if (metadata.Type != Regular) throw new NotRegularJsonFileException();
    }

    private static bool SameObject(Identity first, Identity second) => first.Type == second.Type &&
        first.Device == second.Device && first.FileId == second.FileId &&
        first.BirthSeconds == second.BirthSeconds && first.BirthNanoseconds == second.BirthNanoseconds;

    private static void RequireLocalApfs(SafeFileHandle file, byte[] attributes)
    {
        var request = new AttributeList { BitmapCount = 5, Volume = 0x80000000 | 0x4000 | 0x100000 }; // INFO, MOUNTFLAGS, FSTYPENAME
        if (GetDescriptorBuffer(file, in request, attributes, (nuint)attributes.Length, 0) != 0 ||
            (BinaryPrimitives.ReadUInt32LittleEndian(attributes.AsSpan(4)) & 0x1000 /* MNT_LOCAL */) == 0 ||
            !AttributeString(attributes, referenceOffset: 8).SequenceEqual("apfs"u8))
            throw new IOException("The JSON file is not on a supported local Darwin file system.");
    }

    private static string DescriptorPath(SafeFileHandle file, byte[] attributes)
    {
        // Unlike a variadic fcntl call, fgetattrlist has the same calling convention on both Darwin ABIs.
        var request = new AttributeList { BitmapCount = 5, Common = 0x08000000 }; // ATTR_CMN_FULLPATH
        if (GetDescriptorBuffer(file, in request, attributes, (nuint)attributes.Length, 0) != 0)
            throw new IOException("Could not resolve the opened Darwin JSON file.");
        var path = AttributeString(attributes, referenceOffset: 4);
        if (path.Length == 0 || path[0] != (byte)'/') throw new IOException("The opened Darwin JSON file has no absolute path.");
        return StrictUtf8.GetString(path);
    }

    private static ReadOnlySpan<byte> AttributeString(byte[] attributes, int referenceOffset)
    {
        // The attrreference offset is relative to its own address, and length includes the NUL.
        int size = BinaryPrimitives.ReadInt32LittleEndian(attributes);
        int offset = BinaryPrimitives.ReadInt32LittleEndian(attributes.AsSpan(referenceOffset));
        int length = BinaryPrimitives.ReadInt32LittleEndian(attributes.AsSpan(referenceOffset + 4));
        if (size > attributes.Length || size < referenceOffset + 8 || offset < 8 || offset > size - referenceOffset ||
            length <= 0 || length > size - referenceOffset - offset)
            throw new IOException("Darwin returned an invalid file attribute string.");
        var bytes = attributes.AsSpan(referenceOffset + offset, length);
        if (bytes[^1] != 0 || bytes[..^1].Contains((byte)0)) throw new IOException("Darwin returned an invalid file attribute string.");
        return bytes[..^1];
    }

    internal static SafeFileHandle OpenFixtureDirectory(SafeFileHandle? root, string path)
    {
        var fd = root?.DangerousGetHandle().ToInt32() ?? CurrentDirectory;
        var directory = OpenDescriptor(fd, path, root is null ? OpenDirectory : OpenDirectory | OpenBeneath);
        try
        {
            var metadata = DescriptorMetadata(directory, path);
            if (metadata.Type != Directory || root is not null && DescriptorMetadata(root, path).Device != metadata.Device)
                throw new IOException("Fixture directory is not on the project volume.");
            RequireLocalApfs(directory, new byte[12 + MaximumPathBytes]);
            return directory;
        }
        catch { directory.Dispose(); throw; }
    }

    internal static SafeFileHandle? PinFixture(SafeFileHandle parent, string name)
    {
        int fd = parent.DangerousGetHandle().ToInt32();
        Identity first;
        try { first = MetadataAt(fd, name, NoFollow | NoFollowAny); }
        catch (FileNotFoundException) { return null; }
        RequireRegular(first);
        var pin = OpenDescriptor(fd, name, OpenBeneath);
        try
        {
            VerifyFixture(parent, name, pin, first);
            return pin;
        }
        catch { pin.Dispose(); throw; }
    }

    private static void VerifyFixture(SafeFileHandle parent, string name, SafeFileHandle file, Identity expected)
    {
        RequireRegular(expected);
        if (expected.Device != DescriptorMetadata(parent, name).Device ||
            !SameObject(expected, DescriptorMetadata(file, name)) || ReadVersion(file, name).Links != 1 ||
            !SameObject(expected, MetadataAt(parent.DangerousGetHandle().ToInt32(), name, NoFollow | NoFollowAny)))
            throw new IOException("Fixture file identity or link count changed.");
    }

    internal static FileStream OpenFixtureDestination(SafeFileHandle parent, string name, ref SafeFileHandle? pin)
    {
        const int write = 1, createExclusive = 0x0200 | 0x0800;
        int fd = parent.DangerousGetHandle().ToInt32();
        if (pin is not null)
        {
            var expected = DescriptorMetadata(pin, name);
            VerifyFixture(parent, name, pin, expected);
            var file = OpenDescriptor(fd, name, OpenBeneath | write);
            try
            {
                VerifyFixture(parent, name, file, expected);
                return new FileStream(file, FileAccess.Write);
            }
            catch { file.Dispose(); throw; }
        }

        const int flags = OpenFlags | OpenBeneath | write | createExclusive;
        const int mode = 0x180; // 0600 before umask
        // Darwin arm64 passes the variadic mode on the stack, not in the fourth register.
        int created = RuntimeInformation.ProcessArchitecture == Architecture.Arm64
            ? CreateAtArm64(fd, name, flags, 0, 0, 0, 0, 0, mode)
            : CreateAt(fd, name, flags, mode);
        if (created < 0) throw IoError(name);
        var writer = new SafeFileHandle(created, ownsHandle: true);
        try
        {
            var expected = DescriptorMetadata(writer, name);
            pin = PinFixture(parent, name) ?? throw new IOException("New fixture disappeared before writing.");
            VerifyFixture(parent, name, pin, expected);
            return new FileStream(writer, FileAccess.Write);
        }
        catch (Exception error)
        {
            writer.Dispose();
            pin?.Dispose();
            pin = null;
            throw new LegacyFixtureWriteUnconfirmedException("Fixture creation could not be confirmed; do not retry automatically.", error);
        }
    }

    [DllImport("libc", EntryPoint = "openat", SetLastError = true)]
    private static extern int CreateAt(int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags, int mode);

    [DllImport("libc", EntryPoint = "openat", SetLastError = true)]
    private static extern int CreateAtArm64(int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags,
        nint x3, nint x4, nint x5, nint x6, nint x7, int mode);

    private static SafeFileHandle OpenDescriptor(int directory, string path, int flags)
    {
        int fd = OpenAt(directory, path, OpenFlags | flags);
        if (fd < 0) throw IoError(path);
        return new SafeFileHandle(fd, ownsHandle: true);
    }

    private static string CanonicalParent(string path)
    {
        var resolved = RealPath(path, IntPtr.Zero);
        if (resolved == IntPtr.Zero) throw IoError(path);
        try { return Marshal.PtrToStringUTF8(resolved) ?? throw new IOException("Could not resolve the Darwin JSON input directory."); }
        finally { Free(resolved); }
    }

    private static IOException IoError(string path)
    {
        int error = Marshal.GetLastPInvokeError();
        return error switch
        {
            2 => new FileNotFoundException("JSON file not found.", path),
            20 => new DirectoryNotFoundException("JSON input directory not found."),
            62 => new NotRegularJsonFileException(), // ELOOP: no-follow lookup rejected a symlink.
            _ => new IOException("Could not inspect or open the Darwin JSON file.", new Win32Exception(error)),
        };
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct AttributeList
    {
        internal ushort BitmapCount, Reserved;
        internal uint Common, Volume, Directory, File, Fork;
    }

    // XNU packs the length, returned attribute_set_t, dev/type, timespec and 64-bit file ID on four-byte boundaries.
    [StructLayout(LayoutKind.Sequential, Pack = 4)]
    private struct Identity
    {
        internal uint Length, Common, Volume, Directory, File, Fork, Device, Type;
        internal long BirthSeconds, BirthNanoseconds;
        internal ulong FileId;
    }

    [DllImport("libc", EntryPoint = "getattrlistat", SetLastError = true)]
    private static extern int GetAttributesAt(int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path,
        in AttributeList list, out Identity result, nuint size, nuint options);

    [DllImport("libc", EntryPoint = "fgetattrlist", SetLastError = true)]
    private static extern int GetDescriptorAttributes(SafeFileHandle file, in AttributeList list, out Identity result, nuint size, nuint options);

    [DllImport("libc", EntryPoint = "fgetattrlist", SetLastError = true)]
    private static extern int GetDescriptorBuffer(SafeFileHandle file, in AttributeList list, [Out] byte[] result, nuint size, nuint options);

    [DllImport("libc", EntryPoint = "openat", SetLastError = true)]
    private static extern int OpenAt(int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);

    [DllImport("libc", EntryPoint = "realpath", SetLastError = true)]
    private static extern IntPtr RealPath([MarshalAs(UnmanagedType.LPUTF8Str)] string path, IntPtr buffer);

    [DllImport("libc", EntryPoint = "free")]
    private static extern void Free(IntPtr pointer);
}
