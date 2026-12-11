using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless;

internal static class UnixShimFile
{
    private const int FileTypeMask = 0xf000;
    private const int RegularFile = 0x8000;

    internal static FileStream Open(string path)
    {
        if (LStat(path, out var before) != 0) throw IoError(path);
        if ((before.Mode & FileTypeMask) != RegularFile) throw new IOException($"'{path}' is not a regular file.");

        // O_RDONLY | O_CLOEXEC | O_NONBLOCK | O_NOFOLLOW | O_NOCTTY. ARM64 Linux uses
        // a different O_NOFOLLOW bit from x64. Never wait for a writer if the path changed.
        int flags = OperatingSystem.IsMacOS() ? 0x01000000 | 0x4 | 0x100 | 0x20000
            : 0x80000 | 0x800 | 0x100 | (RuntimeInformation.ProcessArchitecture == Architecture.Arm64 ? 0x8000 : 0x20000);
        int fd = OpenReadOnly(path, flags);
        if (fd < 0) throw IoError(path);
        var handle = new SafeFileHandle((IntPtr)fd, ownsHandle: true);
        try
        {
            if (FStat(handle, out var opened) != 0) throw IoError(path);
            if ((opened.Mode & FileTypeMask) != RegularFile || opened.Dev != before.Dev || opened.Inode != before.Inode)
                throw new IOException($"'{path}' changed before its contents could be read.");
            return new FileStream(handle, FileAccess.Read);
        }
        catch
        {
            handle.Dispose();
            throw;
        }
    }

    internal static bool TryInspect(string path, out FileStatus status)
    {
        if (LStat(path, out status) == 0) return true;
        if (Marshal.GetLastPInvokeError() == 2) return false;
        throw IoError(path);
    }

    private static IOException IoError(string path) => new($"Could not inspect or open '{path}'.", new Win32Exception(Marshal.GetLastPInvokeError()));

    // System.Native's FileStatus (dotnet/runtime, pal_io.h) has the same layout on all
    // four supported Unix RIDs in both the ordinary .NET 8 and bundled .NET 10 hosts.
    [StructLayout(LayoutKind.Sequential)]
    internal struct FileStatus
    {
        internal int Flags, Mode;
        internal uint Uid, Gid;
        internal long Size, ATime, ATimeNsec, MTime, MTimeNsec, CTime, CTimeNsec, BirthTime, BirthTimeNsec;
        internal long Dev, RDev, Inode;
        internal uint UserFlags;
    }

    [DllImport("System.Native", EntryPoint = "SystemNative_LStat", SetLastError = true)]
    private static extern int LStat([MarshalAs(UnmanagedType.LPUTF8Str)] string path, out FileStatus result);

    [DllImport("System.Native", EntryPoint = "SystemNative_FStat", SetLastError = true)]
    private static extern int FStat(SafeFileHandle handle, out FileStatus result);

    [DllImport("libc", EntryPoint = "open", SetLastError = true)]
    private static extern int OpenReadOnly([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags);
}
