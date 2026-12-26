using System.Diagnostics;
using System.Runtime.InteropServices;

namespace FlaUIBridge.Commands;

internal static class NativeApplicationWindow
{
    private const int WsExToolWindow = 0x00000080;
    private const int WsExAppWindow = 0x00040000;
    private const int WsExNoActivate = 0x08000000;

    internal readonly record struct Window(uint ProcessId, uint ThreadId, bool Visible, bool IsRoot, bool Owned, int? ExtendedStyle)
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
        if (!original.Eligible(pid) || original.ExtendedStyle is not int style) return IntPtr.Zero;
        if ((style & WsExNoActivate) == 0 || (style & WsExAppWindow) != 0)
            return inspect(main, pid) == original ? main : IntPtr.Zero;

        return SelectSibling(main, pid, original, inspect, enumerate);
    }

    private static IntPtr SelectSibling(IntPtr main, uint pid, Window original, Func<IntPtr, uint, Window> inspect,
        Func<EnumWindowsCallback, IntPtr, bool> enumerate)
    {
        var matches = 0;
        var selected = IntPtr.Zero;
        var snapshot = default(Window);
        var complete = enumerate((hwnd, _) =>
        {
            if (hwnd == main) return true;
            var candidate = inspect(hwnd, pid);
            if (!candidate.Eligible(pid)) return true;
            if (candidate.ExtendedStyle is not int style) return false;
            if ((style & WsExAppWindow) == 0 || (style & (WsExNoActivate | WsExToolWindow)) != 0) return true;
            if (++matches == 1)
            {
                selected = hwnd;
                snapshot = candidate;
            }
            return true;
        }, IntPtr.Zero);

        if (!complete || inspect(main, pid) != original) return IntPtr.Zero;
        if (matches != 1) return main;
        return inspect(selected, pid) == snapshot ? selected : IntPtr.Zero;
    }

    private static Window Inspect(IntPtr hwnd, uint pid)
    {
        const uint gaRoot = 2, gwOwner = 4;
        var thread = GetWindowThreadProcessId(hwnd, out var ownerPid);
        if (thread == 0 || ownerPid != pid) return default;
        var window = new Window(ownerPid, thread, IsWindowVisible(hwnd), GetAncestor(hwnd, gaRoot) == hwnd,
            GetWindow(hwnd, gwOwner) != IntPtr.Zero, null);
        if (!window.Eligible(pid)) return window;
        const int gwlExStyle = -20;
        var style = GetWindowLongW(hwnd, gwlExStyle);
        if (style == 0 && Marshal.GetLastWin32Error() != 0) return window;
        return window with { ExtendedStyle = style };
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
    private static extern int GetWindowLongW(IntPtr hwnd, int index);
}
