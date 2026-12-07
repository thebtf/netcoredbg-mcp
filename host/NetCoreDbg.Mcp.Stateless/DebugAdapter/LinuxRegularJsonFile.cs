using System.ComponentModel;
using System.Globalization;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class NotRegularJsonFileException() : IOException("Path is not a regular file.");

internal static class LinuxRegularJsonFile
{
    internal static bool Supported => OperatingSystem.IsLinux() &&
        RuntimeInformation.ProcessArchitecture is Architecture.X64 or Architecture.Arm64;

    // O_PATH acquires a reference without opening a FIFO or device for I/O. Only
    // after classifying that inode do we open it for reading, through our own fd.
    private const int PathOnly = 0x200000;
    private const int CloseOnExec = 0x80000;
    private const uint StatType = 0x1;
    private const uint StatSize = 0x200;

    internal static FileStream Open(string path, int maximumBytes, out string resolvedPath)
    {
        using var identity = OpenDescriptor(path, PathOnly | CloseOnExec);
        RequireRegular(identity, path, maximumBytes, singleLink: false);
        RequireLocalVolume(identity, path);
        var descriptor = DescriptorName(identity);
        resolvedPath = new FileInfo(descriptor).LinkTarget ?? throw new IOException("Could not resolve the open regular file.");
        return OpenReader(descriptor, null, maximumBytes);
    }

    internal static SafeFileHandle OpenScopedDirectory(string path)
    {
        var directoryFlag = RuntimeInformation.ProcessArchitecture == Architecture.Arm64 ? 0x4000UL : 0x10000UL;
        var directory = OpenScopedDescriptor(-100, path, directoryFlag, NoSymlinks);
        try { RequireLocalVolume(directory, path); return directory; }
        catch { directory.Dispose(); throw; }
    }

    internal static FileStream OpenScopedSource(SafeFileHandle directory, string relative, int maximumBytes)
    {
        var retain = false;
        SafeFileHandle identity;
        try
        {
            directory.DangerousAddRef(ref retain);
            identity = OpenScopedDescriptor(directory.DangerousGetHandle().ToInt32(), relative, 0, Beneath | NoSymlinks | NoMounts);
        }
        finally { if (retain) directory.DangerousRelease(); }
        using (identity)
        {
            var admitted = RequireRegular(identity, relative, maximumBytes, singleLink: true);
            return OpenReader(DescriptorName(identity), admitted, maximumBytes);
        }
    }

    private static FileStream OpenReader(string descriptor, StatInfo? admitted, int maximumBytes)
    {
        var reader = OpenDescriptor(descriptor, CloseOnExec);
        try
        {
            if (admitted is { } expected)
            {
                var actual = RequireRegular(reader, descriptor, maximumBytes, singleLink: true);
                if (actual.Inode != expected.Inode || actual.Device != expected.Device)
                    throw new IOException("The admitted source no longer identifies the readable file.");
            }
            return new FileStream(reader, FileAccess.Read, 8192, isAsync: false);
        }
        catch { reader.Dispose(); throw; }
    }

    private static string DescriptorName(SafeFileHandle identity) =>
        "/proc/self/fd/" + identity.DangerousGetHandle().ToInt64().ToString(CultureInfo.InvariantCulture);

    private static StatInfo RequireRegular(SafeFileHandle identity, string path, int maximumBytes, bool singleLink)
    {
        var required = StatType | StatSize | (singleLink ? StatInode | StatLinks : 0);
        if (Stat(identity, "", 0x1000 /* AT_EMPTY_PATH */, required, out var info) != 0)
            throw Error(path);
        if ((info.Mask & required) != required || (info.Mode & 0xf000) != 0x8000 || (singleLink && info.Links != 1))
            throw new NotRegularJsonFileException();
        if (info.Size > (ulong)maximumBytes) throw new IOException($"File exceeds {maximumBytes} bytes.");
        return info;
    }

    private static void RequireLocalVolume(SafeFileHandle identity, string path)
    {
        if (FileSystem(identity, out var fs) != 0) throw Error(path);
        if (!LocalVolume(fs.Type)) throw new IOException("The JSON input file is not on a supported local file system.");
    }

    private const uint StatInode = 0x100;
    private const uint StatLinks = 0x4;
    private const ulong NoMounts = 0x1;
    private const ulong NoSymlinks = 0x4;
    private const ulong Beneath = 0x8;

    private static SafeFileHandle OpenScopedDescriptor(int directory, string path, ulong flags, ulong resolve)
    {
        // openat2 has the same syscall number on the supported Linux x64 and arm64 hosts.
        var how = new OpenHow { Flags = PathOnly | CloseOnExec | flags, Mode = 0, Resolve = resolve };
        var fd = OpenAt2(437, directory, path, in how, 24);
        if (fd < 0) throw Error(path);
        return new SafeFileHandle(fd, ownsHandle: true);
    }

    private static SafeFileHandle OpenDescriptor(string path, int flags)
    {
        var fd = OpenNative(path, flags);
        if (fd < 0) throw Error(path);
        return new SafeFileHandle(new IntPtr(fd), ownsHandle: true);
    }

    private static IOException Error(string path)
    {
        var code = Marshal.GetLastPInvokeError();
        return code switch
        {
            2 => new FileNotFoundException("JSON file not found.", path),
            20 => new DirectoryNotFoundException("JSON input directory not found."),
            _ => new IOException("Could not open the JSON file.", new Win32Exception(code)),
        };
    }

    // Filesystem type describes the mount, not the physical block device. Stacked,
    // network, clustered, pseudo and unknown mount types are not admitted for data I/O.
    private static bool LocalVolume(long type) => type switch
    {
        // ext2/ext3/ext4 (fs/ext4), xfs, btrfs, f2fs, reiserfs, nilfs2, bcachefs
        0xEF53 or 0x58465342 or 0x9123683E or 0xF2F52010 or 0x52654973 or 0x3434 => true,
        0xca451a4e => true,
        // msdos/vfat, exfat, isofs, udf, efs, adfs, affs, hpfs, cramfs, jffs2
        0x4d44 or 0x2011BAB0 or 0x9660 or 0x15013346 or 0x414A53 or 0xadf5 or 0xadff => true,
        0xf995e849 or 0x28cd3d45 or 0x72b6 => true,
        // minix v1/v2/v3
        0x137F or 0x138F or 0x2468 or 0x2478 or 0x4d5a => true,
        // squashfs, erofs, tmpfs, ramfs
        0x73717368 or 0xE0F5E1E2 or 0x01021994 or 0x858458f6 => true,
        // Local file systems whose numbers live in the driver, not in magic.h:
        // fs/jfs/jfs_incore.h JFS_SUPER_MAGIC, fs/ntfs3/super.c sb->s_magic,
        // fs/ufs/ufs_fs.h UFS_MAGIC.
        0x3153464a or 0x7366746e or 0x00011954 => true,
        _ => false,
    };

    // linux/uapi/linux/stat.h: struct statx has a fixed layout, independent of libc.
    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct StatInfo
    {
        [FieldOffset(0)] internal uint Mask;
        [FieldOffset(16)] internal uint Links;
        [FieldOffset(28)] internal ushort Mode;
        [FieldOffset(32)] internal ulong Inode;
        [FieldOffset(40)] internal ulong Size;
        [FieldOffset(136)] internal ulong Device;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct OpenHow { internal ulong Flags, Mode, Resolve; }

    [DllImport("libc", EntryPoint = "syscall", SetLastError = true)]
    private static extern nint OpenAt2(nint syscall, int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path,
        in OpenHow how, nuint size);

    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct FsInfo { [FieldOffset(0)] internal long Type; }

    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern int OpenNative([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);

    [DllImport("libc", EntryPoint = "statx", SetLastError = true)]
    private static extern int Stat(SafeFileHandle fd, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags, uint mask, out StatInfo info);

    [DllImport("libc", EntryPoint = "fstatfs", SetLastError = true)]
    private static extern int FileSystem(SafeFileHandle fd, out FsInfo info);
}
