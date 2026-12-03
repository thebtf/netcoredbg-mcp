using System.Diagnostics;
using System.Globalization;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

// Preparation resolves a title once inside the debuggee. A commit cannot supply a selector or replace the prepared root.
internal sealed class NativeWindowStateCommand(Process process, string identity, IntPtr anchor, UIA3Automation automation,
    string tool, string? fragment, IntPtr handle, int[] runtimeId) : IDisposable
{
    private int _used;

    private static JsonObject Failure(string message) => new() { ["status"] = "failed", ["message"] = message };
    private static JsonObject Changed() => Failure("The owned window changed before dispatch.");
    private static JsonObject Unknown() => new() { ["status"] = "unknown" };
    private static WindowVisualState State(string name) => name switch
    {
        "ui_maximize_window" => WindowVisualState.Maximized,
        "ui_minimize_window" => WindowVisualState.Minimized,
        "ui_restore_window" => WindowVisualState.Normal,
        _ => throw new ArgumentOutOfRangeException(nameof(name)),
    };

    [DllImport("user32.dll")]
    private static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);

    private static bool Owned(AutomationElement root, int pid, IntPtr hwnd) => hwnd != IntPtr.Zero &&
        GetAncestor(hwnd, 2) == hwnd && ElementCommands.GetWindowThreadProcessId(hwnd, out var owner) != 0 &&
        owner == (uint)pid && NativeUiInvokeCommand.IsRootBound(root, pid, hwnd);

    // A private, read-only connection step; its process exits before an action helper can start.
    internal static JsonObject ObservePrimary(JsonObject request, int boundPid, UIA3Automation automation)
    {
        if (request.Count != 4 || (string?)request["operation"] != "bind_window_state_primary" ||
            (int?)request["processId"] != boundPid || (string?)request["processIdentity"] is not { Length: > 0 } birth ||
            (long?)request["hwnd"] is not > 0) return Changed();
        using var retained = Process.GetProcessById(boundPid);
        _ = retained.SafeHandle;
        var launchWindow = new IntPtr((long)request["hwnd"]!);
        if (!NativeUiInvokeCommand.IsTargetCurrent(retained, birth, launchWindow)) return Changed();
        var primary = ElementCommands.SelectPrimaryWindow(automation.GetDesktop().FindAllChildren(automation.ConditionFactory.ByProcessId(boundPid)));
        if (primary is null) return Changed();
        var actual = ElementCommands.SafeHandle(primary);
        if (!Owned(primary, boundPid, actual)) return Changed();
        var id = NativeUiInvokeCommand.ReadRuntimeId(primary);
        var again = automation.FromHandle(actual);
        if (!Owned(again, boundPid, actual) || !NativeUiInvokeCommand.ReadRuntimeId(again).SequenceEqual(id) ||
            !NativeUiInvokeCommand.IsTargetCurrent(retained, birth, launchWindow)) return Changed();
        return new JsonObject { ["kind"] = "window_state_primary", ["window"] = NativeUiLegacyDiscoveryCommand.WindowIdentity(actual.ToInt64().ToString(CultureInfo.InvariantCulture), id) };
    }

    internal static JsonObject Prepare(JsonObject request, int boundPid, UIA3Automation automation, out NativeWindowStateCommand? command)
    {
        command = null;
        if (request.Count != 7 || !request.ContainsKey("windowTitle") || !request.ContainsKey("selectedWindow") ||
            (string?)request["operation"] != "prepare_window_state" || (int?)request["processId"] != boundPid ||
            (string?)request["tool"] is not ("ui_maximize_window" or "ui_minimize_window" or "ui_restore_window") ||
            (string?)request["processIdentity"] is not { Length: > 0 } identity || (long?)request["hwnd"] is not > 0)
            return Failure("Invalid window-state request.");
        var tool = (string)request["tool"]!;
        var fragment = (string?)request["windowTitle"];
        var selectedHandle = 0L;
        int[] selectedId = [];
        if (request["selectedWindow"] is not null && (fragment is { Length: > 0 } || request["selectedWindow"] is not JsonObject selected ||
            !NativeUiLegacyDiscoveryCommand.TryReadWindowIdentity(selected, out selectedHandle, out selectedId, out _))) return Changed();
        Process? process = null;
        try
        {
            process = Process.GetProcessById(boundPid);
            _ = process.SafeHandle;
            var anchor = new IntPtr((long)request["hwnd"]!);
            if (!NativeUiInvokeCommand.IsTargetCurrent(process, identity, anchor)) return Changed();
            var defaultRoot = automation.FromHandle(anchor);
            if (!Owned(defaultRoot, boundPid, anchor)) return Changed();
            AutomationElement root;
            if (!string.IsNullOrEmpty(fragment))
            {
                var matches = FindNamed(automation.GetDesktop().FindAllChildren(automation.ConditionFactory.ByProcessId(boundPid)), fragment);
                if (matches.Count != 1)
                {
                    var reason = matches.Count == 0 ? $"No window with title containing '{fragment}' found for the connected process." :
                        $"Ambiguous window_title '{fragment}': {matches.Count} windows match — {string.Join("; ", matches.Select(m => $"'{m.Title}' (pid={boundPid})"))}. Provide a more specific title or omit window_title to use the main window.";
                    return Failure("FlaUI bridge error: Internal error: " + reason);
                }
                root = matches[0].Root;
            }
            else if (selectedHandle != 0) root = selectedHandle == anchor.ToInt64() ? defaultRoot : automation.FromHandle(new IntPtr(selectedHandle));
            else return Failure("No initial or explicitly selected window is bound.");
            var hwnd = ElementCommands.SafeHandle(root);
            if (!Owned(root, boundPid, hwnd) || (selectedHandle != 0 && hwnd.ToInt64() != selectedHandle)) return Changed();
            var id = NativeUiInvokeCommand.ReadRuntimeId(root);
            if (selectedId.Length != 0 && !selectedId.SequenceEqual(id)) return Changed();
            command = new(process, identity, anchor, automation, tool, fragment, hwnd, id);
            process = null;
            return new JsonObject { ["status"] = "ready", ["window"] = NativeUiLegacyDiscoveryCommand.WindowIdentity(hwnd.ToInt64().ToString(CultureInfo.InvariantCulture), id) };
        }
        finally { process?.Dispose(); }
    }

    private static List<(AutomationElement Root, string Title)> FindNamed(IEnumerable<AutomationElement> roots, string fragment)
    {
        var matches = new List<(AutomationElement, string)>();
        foreach (var item in roots)
        {
            var title = item.Name ?? string.Empty;
            if (title.Contains(fragment, StringComparison.OrdinalIgnoreCase)) matches.Add((item, title));
        }
        return matches;
    }

    internal JsonObject Commit(JsonObject approved)
    {
        if (Interlocked.Exchange(ref _used, 1) != 0 || !NativeUiLegacyDiscoveryCommand.TryReadWindowIdentity(approved,
            out var hwnd, out var ids, out _) || hwnd != handle.ToInt64() || !runtimeId.SequenceEqual(ids)) return Changed();
        if (!NativeUiInvokeCommand.IsTargetCurrent(process, identity, anchor)) return Changed();
        var root = automation.FromHandle(handle);
        bool Current() => Owned(root, process.Id, handle) && NativeUiInvokeCommand.ReadRuntimeId(root).SequenceEqual(runtimeId);
        if (!Current()) return Changed();
        var title = root.Name ?? string.Empty;
        if (!string.IsNullOrEmpty(fragment))
        {
            var matches = FindNamed(automation.GetDesktop().FindAllChildren(automation.ConditionFactory.ByProcessId(process.Id)), fragment);
            if (matches.Count != 1 || ElementCommands.SafeHandle(matches[0].Root) != handle ||
                !NativeUiInvokeCommand.ReadRuntimeId(matches[0].Root).SequenceEqual(runtimeId) || !title.Contains(fragment, StringComparison.OrdinalIgnoreCase)) return Changed();
        }
        if (!root.Patterns.Window.TryGetPattern(out var pattern)) return Failure("FlaUI bridge error: Internal error: Element does not support WindowPattern");
        var requested = State(tool);
        var flag = requested switch { WindowVisualState.Maximized => "maximized", WindowVisualState.Minimized => "minimized", _ => "restored" };
        JsonObject Result(bool ok, string? reason = null)
        {
            var body = new JsonObject { [flag] = ok, ["window_title"] = title };
            if (reason is not null) body["reason"] = reason;
            return new JsonObject { ["status"] = "complete", ["data"] = body };
        }
        if (requested == WindowVisualState.Maximized)
        {
            if (!pattern.CanMaximize.Value) return Result(false, "window cannot be maximized");
            if (pattern.WindowInteractionState.Value is WindowInteractionState.NotResponding or WindowInteractionState.BlockedByModalWindow)
                return Result(false, "window busy");
        }
        if (!Current() || !NativeUiInvokeCommand.IsTargetCurrent(process, identity, anchor)) return Changed();
        try
        {
            pattern.SetWindowVisualState(requested);
            var until = Stopwatch.StartNew();
            while (!process.HasExited && Current())
            {
                // The released payload names the window selected before dispatch, even if the app later renames it.
                if (pattern.WindowVisualState.Value == requested && Current() && !process.HasExited) return Result(true);
                if (until.ElapsedMilliseconds >= 750) break;
                Thread.Sleep(20); // Observe an asynchronous provider without repeating the mutation.
            }
            return Unknown();
        }
        catch (Exception) { return Unknown(); } // The provider may already have applied the change. Never retry.
    }

    public void Dispose() => process.Dispose();
}
