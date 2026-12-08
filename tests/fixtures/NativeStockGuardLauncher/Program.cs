using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Text;

internal static class Program
{
    private static int Main(string[] args)
    {
        var stock = Environment.GetEnvironmentVariable("NCD044_GUARD_STOCK");
        var log = Environment.GetEnvironmentVariable("NCD044_GUARD_ENGINE_LOG");
        if (!OperatingSystem.IsWindows() || stock is null || log is null ||
            !Path.IsPathFullyQualified(stock) || !Path.IsPathFullyQualified(log) ||
            !args.SequenceEqual(new[] { "--interpreter=vscode" }))
            return 2;

        nint[] ports = [GetStdHandle(-10), GetStdHandle(-11), GetStdHandle(-12)];
        foreach (var port in ports)
            Check(port != 0 && port != -1 && SetHandleInformation(port, 1, 1));
        var inherited = ports.Distinct().ToArray();
        nuint size = 0;
        InitializeProcThreadAttributeList(0, 1, 0, ref size);
        Check(size > 0);
        nint attributes = Marshal.AllocHGlobal((nint)size);
        GCHandle pinned = GCHandle.Alloc(inherited, GCHandleType.Pinned);
        try
        {
            Check(InitializeProcThreadAttributeList(attributes, 1, 0, ref size));
            try
            {
                Check(UpdateProcThreadAttribute(attributes, 0, 0x00020002, pinned.AddrOfPinnedObject(),
                    (nuint)(IntPtr.Size * inherited.Length), 0, 0));
                var startup = new StartupInfoEx
                {
                    Info = new StartupInfo { Size = Marshal.SizeOf<StartupInfoEx>(), Flags = 0x100,
                        Stdin = ports[0], Stdout = ports[1], Stderr = ports[2] },
                    Attributes = attributes,
                };
                var command = new StringBuilder($"\"{stock}\" \"--engineLogging={log}\" {args[0]}");
                // The private Job is inherited. Only the original three streams are passed to stock.
                Check(CreateProcessW(stock, command, 0, 0, true, 0x00080000 | 0x08000000,
                    0, 0, ref startup, out var child));
                CloseHandle(child.Thread);
                foreach (var port in inherited)
                    CloseHandle(port);
                try
                {
                    Check(WaitForSingleObject(child.Process, uint.MaxValue) == 0);
                    Check(GetExitCodeProcess(child.Process, out uint exit));
                    return unchecked((int)exit);
                }
                finally { CloseHandle(child.Process); }
            }
            finally { DeleteProcThreadAttributeList(attributes); }
        }
        finally
        {
            pinned.Free();
            Marshal.FreeHGlobal(attributes);
        }
    }

    private static void Check(bool success)
    {
        if (!success) throw new Win32Exception(Marshal.GetLastWin32Error());
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct StartupInfo
    {
        public int Size;
        public nint Reserved, Desktop, Title;
        public int X, Y, XSize, YSize, XChars, YChars, Fill, Flags;
        public short Show, ReservedSize;
        public nint ReservedData, Stdin, Stdout, Stderr;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct StartupInfoEx
    {
        public StartupInfo Info;
        public nint Attributes;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ProcessInfo
    {
        public nint Process, Thread;
        public int ProcessId, ThreadId;
    }

    [DllImport("kernel32.dll", SetLastError = true)] private static extern nint GetStdHandle(int handle);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool SetHandleInformation(nint handle, uint mask, uint flags);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool InitializeProcThreadAttributeList(nint list, int count, int flags, ref nuint size);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool UpdateProcThreadAttribute(nint list, uint flags, nuint attribute, nint value, nuint size, nint previous, nint returned);
    [DllImport("kernel32.dll")] private static extern void DeleteProcThreadAttributeList(nint list);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern bool CreateProcessW(string image, StringBuilder command, nint processAttributes, nint threadAttributes,
        bool inheritHandles, uint flags, nint environment, nint directory, ref StartupInfoEx info, out ProcessInfo child);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern uint WaitForSingleObject(nint handle, uint timeout);
    [DllImport("kernel32.dll", SetLastError = true)] private static extern bool GetExitCodeProcess(nint handle, out uint code);
    [DllImport("kernel32.dll")] private static extern bool CloseHandle(nint handle);
}
