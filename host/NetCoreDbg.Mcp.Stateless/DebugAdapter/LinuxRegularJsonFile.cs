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
        // Virtual kernel control files can report themselves as regular files.
        if (fs.Type is 0x9fa0 or 0x62656572 or 0x73636673 or 0x64626720 or 0x74726163 or 0x27e0eb or 0x63677270)
            throw new IOException("Kernel interfaces are not regular JSON input files.");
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
