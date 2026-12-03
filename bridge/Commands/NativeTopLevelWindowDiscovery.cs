using System.Globalization;
using System.Runtime.InteropServices;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Conditions;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

/// <summary>
/// The decisions of native window discovery, kept free of UIA and Win32 calls so
/// they can be checked without a desktop: which live window is a discovery root,
/// and whether a control read while walking one root belongs to another.
/// </summary>
internal static class NativeRootOwnership
{
    /// <summary>
    /// GA_ROOT follows parentage, not ownership: a visible modal dialog has its own root HWND.
    /// </summary>
    internal static bool IsRootCandidate(
        bool visible,
        uint ownerProcessId,
        int boundProcessId,
        long handle,
        long rootAncestor,
        bool sized,
        int width,
        int height) =>
        visible && handle != 0 && ownerProcessId == (uint)boundProcessId && rootAncestor == handle &&
        sized && width > 0 && height > 0;

    /// <summary>
    /// True when an element is another enumerated live top-level window of the bound
    /// process. Such a window owns its own discovery root even when UIA nests it
    /// inside another window's control tree, so it is never content of that root.
    /// </summary>
    internal static bool IsSeparateRoot(
        long elementHandle,
        string? elementRuntimeKey,
        long rootHandle,
        string? rootRuntimeKey,
        IReadOnlySet<long> rootHandles,
        IReadOnlySet<string> rootRuntimeKeys)
    {
        if (elementHandle != 0)
            return elementHandle != rootHandle && rootHandles.Contains(elementHandle);
        return elementRuntimeKey is not null &&
               !string.Equals(elementRuntimeKey, rootRuntimeKey, StringComparison.Ordinal) &&
               rootRuntimeKeys.Contains(elementRuntimeKey);
    }

    /// <summary>
    /// The comparable form of a UIA runtime identity: a window whose own handle UIA
    /// does not expose is still identified by the identity the enumeration recorded.
    /// </summary>
    internal static string? RuntimeKey(IReadOnlyList<int>? runtimeId) =>
        runtimeId is { Count: >= 1 and <= 64 }
            ? string.Join(",", runtimeId.Select(value => value.ToString(CultureInfo.InvariantCulture)))
            : null;
}

/// <summary>
/// Enumerates the bound process's live top-level windows from Win32 instead of from
/// the desktop's UIA children. A Win32-owned dialog (a WinForms modal form, an
/// Avalonia modal window) is a real top-level window of that process, but UIA may
/// present it as a child of the window that owns it; a desktop walk then loses it
/// and the owning window appears to contain the dialog's controls.
/// </summary>
internal static class NativeTopLevelWindowDiscovery
{
    private const uint RootAncestor = 2;
    private const int MaximumEnumeratedWindows = 1_024;

    internal static List<AutomationElement> Enumerate(UIA3Automation automation, int boundProcessId)
    {
        var handles = new List<long>();
        var seen = new HashSet<long>();
        var enumerated = 0;
        var complete = EnumWindows((hwnd, _) =>
        {
            if (GetWindowThreadProcessId(hwnd, out var owner) == 0 || owner != (uint)boundProcessId)
                return true;
            if (++enumerated > MaximumEnumeratedWindows)
                return false;
            var handle = hwnd.ToInt64();
            var sized = TryReadWindowSize(hwnd, out var width, out var height);
            if (!NativeRootOwnership.IsRootCandidate(IsWindowVisible(hwnd), owner, boundProcessId, handle,
                    GetAncestor(hwnd, RootAncestor).ToInt64(), sized, width, height))
            {
                return true;
            }

            if (seen.Add(handle))
                handles.Add(handle);
            return true;
        }, IntPtr.Zero);
        if (!complete)
        {
            throw new InvalidOperationException(
                $"Live top-level window enumeration for process {boundProcessId} was incomplete.");
        }

        // Display order stays the enumeration order of the desktop's top-level
        // windows, so every root keeps the position it has on screen.
        var exposed = handles.Count > 1 ? MapProviderRoots(automation, boundProcessId, seen) : null;
        var result = new List<AutomationElement>(handles.Count);
        foreach (var handle in handles)
        {
            var native = new IntPtr(handle);
            if (GetWindowThreadProcessId(native, out var pid) == 0 || pid != (uint)boundProcessId)
                throw new NativeWindowReadException(WindowReadStage.NativeOwner);
            AutomationElement element;
            if (exposed is not null && exposed.TryGetValue(handle, out var providerRoot)) element = providerRoot;
            else
            {
                try { element = automation.FromHandle(native); }
                catch (Exception error) { throw new NativeWindowReadException(WindowReadStage.ElementFromHandle, error); }
            }
            VerifyRoot(element, boundProcessId, native);

            result.Add(element);
        }

        return result;
    }

    // A provider can already expose an owned modal below its main window even when
    // obtaining the provider afresh via ElementFromHandle times out. Reconcile those
    // elements against the native snapshot; names, titles and tree position confer no authority.
    private static Dictionary<long, AutomationElement> MapProviderRoots(
        UIA3Automation automation, int pid, HashSet<long> handles)
    {
        var cf = new ConditionFactory(automation.PropertyLibrary);
        var owned = cf.ByProcessId(pid);
        var window = new AndCondition(owned, cf.ByControlType(ControlType.Window));
        var mapped = new Dictionary<long, AutomationElement>(handles.Count);
        var pending = new Queue<AutomationElement>();
        void Admit(AutomationElement element)
        {
            if (!element.Properties.ProcessId.TryGetValue(out var processId) || processId != pid ||
                !element.Properties.NativeWindowHandle.TryGetValue(out var hwnd) || !handles.Contains(hwnd.ToInt64())) return;
            var handle = hwnd.ToInt64();
            if (mapped.ContainsKey(handle)) return;
            VerifyRoot(element, pid, hwnd);
            mapped.Add(handle, element);
            pending.Enqueue(element);
        }
        foreach (var item in automation.GetDesktop().FindAllChildren(owned)) Admit(item);
        while (mapped.Count < handles.Count && pending.TryDequeue(out var root))
            foreach (var child in root.FindAllChildren(window)) Admit(child);
        return mapped;
    }

    /// <summary>
    /// The element UIA returns for a handle must itself be this process's root
    /// control for that window, with a readable runtime identity, before any
    /// property of it is read as an observation.
    /// </summary>
    private static void VerifyRoot(AutomationElement element, int boundProcessId, IntPtr handle)
    {
        var stage = WindowReadStage.RootPid;
        try
        {
            if (!element.Properties.ProcessId.TryGetValue(out var pid) || pid != boundProcessId)
                throw new NativeWindowReadException(stage);
            stage = WindowReadStage.RootHwnd;
            if (!element.Properties.NativeWindowHandle.TryGetValue(out var native) || native != handle)
                throw new NativeWindowReadException(stage);
            stage = WindowReadStage.RootRuntime;
            if (!element.Properties.RuntimeId.TryGetValue(out var id) || id is not { Length: >= 1 and <= 64 })
                throw new NativeWindowReadException(stage);
        }
        catch (Exception error) when (error is not NativeWindowReadException)
        { throw new NativeWindowReadException(stage, error); }
    }

    private static bool TryReadWindowSize(IntPtr hwnd, out int width, out int height)
    {
        width = 0;
        height = 0;
        if (!GetWindowRect(hwnd, out var rect))
            return false;
        width = rect.Right - rect.Left;
        height = rect.Bottom - rect.Top;
        return true;
    }

    private delegate bool EnumWindowsCallback(IntPtr hwnd, IntPtr parameter);

    [DllImport("user32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool EnumWindows(EnumWindowsCallback callback, IntPtr parameter);

    [DllImport("user32.dll", SetLastError = true)]
    private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);

    [DllImport("user32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool IsWindowVisible(IntPtr hwnd);

    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);

    [DllImport("user32.dll", SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetWindowRect(IntPtr hwnd, out NativeRect rect);

    [StructLayout(LayoutKind.Sequential)]
    private struct NativeRect
    {
        public int Left;
        public int Top;
        public int Right;
        public int Bottom;
    }
}

/// <summary>
/// The live top-level windows of the bound process, as one selection boundary seen
/// from one root. Tree position cannot decide which root owns a control: UIA may
/// present a separate top-level window as a child of the window that owns it, so
/// every root is identified by its native handle and by its runtime identity.
/// </summary>
internal sealed class NativeRootBoundary
{
    private readonly HashSet<long> _handles = [];
    private readonly HashSet<string> _runtimeKeys = new(StringComparer.Ordinal);
    private readonly long _rootHandle;
    private readonly string? _rootRuntimeKey;

    internal NativeRootBoundary(IEnumerable<AutomationElement> windows, AutomationElement root)
    {
        foreach (var window in windows)
        {
            var handle = ElementCommands.SafeHandle(window);
            if (handle != IntPtr.Zero)
                _handles.Add(handle.ToInt64());
            if (KeyOf(window) is { } key)
                _runtimeKeys.Add(key);
        }

        _rootHandle = ElementCommands.SafeHandle(root).ToInt64();
        _rootRuntimeKey = KeyOf(root);
    }

    /// <summary>
    /// True when the element is another live top-level window of the bound process.
    /// Such a window owns its own discovery root and is never content of this one,
    /// even when UIA nests it inside this root's control tree.
    /// </summary>
    internal bool IsOtherRoot(AutomationElement element) =>
        NativeRootOwnership.IsSeparateRoot(ElementCommands.SafeHandle(element).ToInt64(), KeyOf(element),
            _rootHandle, _rootRuntimeKey, _handles, _runtimeKeys);

    private static string? KeyOf(AutomationElement element)
    {
        try
        {
            return element.Properties.RuntimeId.TryGetValue(out var runtimeId) && runtimeId is not null
                ? NativeRootOwnership.RuntimeKey(runtimeId)
                : null;
        }
        catch (Exception)
        {
            return null;
        }
    }
}
