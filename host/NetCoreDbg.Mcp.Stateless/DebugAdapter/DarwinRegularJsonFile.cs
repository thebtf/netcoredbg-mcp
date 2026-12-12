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
