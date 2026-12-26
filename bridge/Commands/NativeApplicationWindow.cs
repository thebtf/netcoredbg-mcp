using System.Diagnostics;
using System.Runtime.InteropServices;

namespace FlaUIBridge.Commands;

internal static class NativeApplicationWindow
{
    internal readonly record struct Window(uint ProcessId, uint ThreadId, bool Visible, bool IsRoot, bool Owned, bool? Titled)
    {
        internal bool Eligible(uint pid) => ProcessId == pid && ThreadId != 0 && Visible && IsRoot && !Owned;
    }

    internal delegate bool EnumWindowsCallback(IntPtr hwnd, IntPtr parameter);

    internal static IntPtr Resolve(Process process) =>
        Select(process.MainWindowHandle, (uint)process.Id, Inspect, EnumWindows);

    internal static IntPtr Select(IntPtr main, uint pid, Func<IntPtr, uint, Window> inspect,
        Func<EnumWindowsCallback, IntPtr, bool> enumerate)
    {
        if (main == IntPtr.Zero) return IntPtr.Zero;
        var original = inspect(main, pid);
        if (!original.Eligible(pid) || original.Titled is null) return IntPtr.Zero;
        if (original.Titled.Value) return inspect(main, pid) == original ? main : IntPtr.Zero;

        // An untitled overlay can precede the application in desktop order.
        return SelectSibling(main, pid, original, inspect, enumerate);
    }

    private static IntPtr SelectSibling(IntPtr main, uint pid, Window original, Func<IntPtr, uint, Window> inspect,
        Func<EnumWindowsCallback, IntPtr, bool> enumerate)
    {
        var selected = main;
        var snapshot = original;
        var complete = enumerate((hwnd, _) =>
        {
            if (hwnd == main) return true;
            var candidate = inspect(hwnd, pid);
            if (!candidate.Eligible(pid) || candidate.Titled == false) return true;
            if (candidate.Titled is null || selected != main) return false;
            selected = hwnd;
            snapshot = candidate;
            return true;
        }, IntPtr.Zero);

        if (!complete || inspect(main, pid) != original) return IntPtr.Zero;
        return selected == main || inspect(selected, pid) == snapshot ? selected : IntPtr.Zero;
    }

    private static Window Inspect(IntPtr hwnd, uint pid)
    {
        const uint gaRoot = 2, gwOwner = 4;
        var thread = GetWindowThreadProcessId(hwnd, out var ownerPid);
        if (thread == 0 || ownerPid != pid) return default;
        var window = new Window(ownerPid, thread, IsWindowVisible(hwnd), GetAncestor(hwnd, gaRoot) == hwnd,
            GetWindow(hwnd, gwOwner) != IntPtr.Zero, null);
        if (!window.Eligible(pid)) return window;
        var length = GetWindowTextLengthW(hwnd);
        if (length == 0 && Marshal.GetLastWin32Error() != 0) return window;
        return window with { Titled = length > 0 };
    }

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsCallback callback, IntPtr parameter);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")]
    private static extern IntPtr GetWindow(IntPtr hwnd, uint command);
    [DllImport("user32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern int GetWindowTextLengthW(IntPtr hwnd);
}
