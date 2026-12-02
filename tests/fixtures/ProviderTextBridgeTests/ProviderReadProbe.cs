using System.Runtime.InteropServices;
using System.Text.Json;
using FlaUI.Core.AutomationElements;
using FlaUI.UIA3;
using FlaUIBridge.Commands;

internal static class ProviderReadProbe
{
    internal static void Inspect(int pid)
    {
        using var automation = new UIA3Automation();
        NativeProviderTextSession.ConfigureAutomation(automation);
        var walker = automation.TreeWalkerFactory.GetRawViewWalker();
        var windows = new List<nint>();
        EnumWindows((window, _) =>
        {
            if (GetWindowThreadProcessId(window, out var owner) != 0 && owner == (uint)pid)
                windows.Add(window);
            return true;
        }, 0);
        foreach (var window in windows)
        {
            var queue = new Queue<AutomationElement>();
            queue.Enqueue(automation.FromHandle(window));
            for (var i = 0; queue.Count > 0 && i < 100; i++)
            {
                var item = queue.Dequeue();
                var p = item.Properties;
                Console.WriteLine(JsonSerializer.Serialize(new
                {
                    node = i,
                    pid = Attempt(() => p.ProcessId.TryGetValue(out var value) && value == pid),
                    runtime = Attempt(() => p.RuntimeId.TryGetValue(out var value) && value is { Length: > 0 }),
                    hwnd = Attempt(() => p.NativeWindowHandle.TryGetValue(out _)),
                    automationId = Attempt(() => p.AutomationId.TryGetValue(out _)),
                    name = Attempt(() => p.Name.TryGetValue(out _)),
                    controlType = Attempt(() => p.ControlType.TryGetValue(out _)),
                    isTarget = Attempt(() => p.AutomationId.ValueOrDefault == "providerAttachTarget"),
                    productionRead = Attempt(() => new NativeProviderTextNode(item, walker).Read().Pid == pid),
                }));
                for (var child = walker.GetFirstChild(item); child is not null;
                    child = walker.GetNextSibling(child))
                    queue.Enqueue(child);
            }
        }
    }

    private static string Attempt(Func<bool> read)
    {
        try { return read() ? "observed" : "unavailable"; }
        catch (Exception error) { return $"{error.GetType().Name}:0x{error.HResult:X8}"; }
    }

    private delegate bool EnumWindowsCallback(nint hwnd, nint parameter);
    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsCallback callback, nint parameter);
    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(nint hwnd, out uint processId);
}
