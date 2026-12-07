using System.ComponentModel;
using System.IO.Pipes;
using System.Runtime.InteropServices;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class UnixProcessGroup
{
    private const int SigKill = 9;
    private const int NoSuchProcess = 3;
    private const int StandardOutput = 1;

    public static void BecomeOwnProcessGroup()
    {
        if (SetProcessGroup(0, 0) != 0)
        {
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not create the debugger process group.");
        }
    }

    public static void TerminateOwnProcessGroup()
    {
        if (Kill(-Environment.ProcessId, SigKill) != 0 && Marshal.GetLastWin32Error() != NoSuchProcess)
        {
            throw new Win32Exception(Marshal.GetLastWin32Error(), "Could not terminate the debugger process group.");
        }
    }

    public static void AdoptAdapterStandardOutput(string handle)
    {
        using var output = new AnonymousPipeClientStream(PipeDirection.Out, handle);
        var descriptor = output.SafePipeHandle.DangerousGetHandle().ToInt32();
        const int interrupted = 4;
        while (DuplicateTo(descriptor, StandardOutput) < 0)
        {
            var error = Marshal.GetLastWin32Error();
            if (error != interrupted)
                throw new Win32Exception(error, "Could not transfer the debugger stdout pipe.");
        }
    }

    public static void ReleaseInheritedStandardOutput() => _ = Close(StandardOutput);

    [DllImport("libc", EntryPoint = "dup2", SetLastError = true)]
    private static extern int DuplicateTo(int descriptor, int destination);

    [DllImport("libc", EntryPoint = "close")]
    private static extern int Close(int descriptor);

    [DllImport("libc", SetLastError = true, EntryPoint = "setpgid")]
    private static extern int SetProcessGroup(int processId, int processGroupId);

    [DllImport("libc", SetLastError = true, EntryPoint = "kill")]
    private static extern int Kill(int processId, int signal);
}
