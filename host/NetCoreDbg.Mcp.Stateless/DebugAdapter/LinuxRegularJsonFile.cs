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
        if (Stat(identity, "", 0x1000 /* AT_EMPTY_PATH */, StatType | StatSize, out var info) != 0)
            throw Error(path);
        if ((info.Mask & (StatType | StatSize)) != (StatType | StatSize) || (info.Mode & 0xf000) != 0x8000)
            throw new NotRegularJsonFileException();
        if (info.Size > (ulong)maximumBytes) throw new IOException($"File exceeds {maximumBytes} bytes.");
        if (FileSystem(identity, out var fs) != 0) throw Error(path);
        if (!LocalVolume(fs.Type))
            throw new IOException("The JSON input file is not on a supported local file system.");
        var descriptor = "/proc/self/fd/" + identity.DangerousGetHandle().ToInt64().ToString(CultureInfo.InvariantCulture);
        resolvedPath = new FileInfo(descriptor).LinkTarget ?? throw new IOException("Could not resolve the open regular file.");
        var reader = OpenDescriptor(descriptor, CloseOnExec);
        try
        {
            return new FileStream(reader, FileAccess.Read, 8192, isAsync: false);
        }
        catch
        {
            reader.Dispose();
            throw;
        }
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
        [FieldOffset(28)] internal ushort Mode;
        [FieldOffset(40)] internal ulong Size;
    }

    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct FsInfo { [FieldOffset(0)] internal long Type; }

    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern int OpenNative([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);

    [DllImport("libc", EntryPoint = "statx", SetLastError = true)]
    private static extern int Stat(SafeFileHandle fd, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags, uint mask, out StatInfo info);

    [DllImport("libc", EntryPoint = "fstatfs", SetLastError = true)]
    private static extern int FileSystem(SafeFileHandle fd, out FsInfo info);
}
