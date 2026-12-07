using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.WindowsAPI;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

internal static class NativeScopedKeys
{
    internal const string Tool = "ui_key_sequence";
    private static readonly TimeSpan FocusDeadline = TimeSpan.FromMilliseconds(350);
    private sealed record Selector(string? RootId, string? XPath, JsonObject Criteria)
    {
        internal static Selector? Parse(JsonObject source)
        {
            var criteria = new JsonObject();
            string? root = null, xpath = null;
            foreach (var (key, node) in source)
            {
                if (node is not JsonValue value || !value.TryGetValue<string>(out var text) || string.IsNullOrWhiteSpace(text)) return null;
                switch (key)
                {
                    case "automation_id": criteria["automationId"] = text; break;
                    case "name": criteria["name"] = text; break;
                    case "control_type": criteria["controlType"] = text; break;
                    case "root_id": root = text; break;
                    case "xpath": xpath = text; break;
                    default: return null;
                }
            }
            return new Selector(root, xpath, criteria);
        }
    }

    private readonly record struct Key(string Name, VirtualKeyShort Code)
    {
        internal bool KeypadEnter => Name == "NUMPADENTER";
    }

    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();
    [DllImport("user32.dll")] private static extern short GetAsyncKeyState(int key);

    internal static async Task ExchangeAsync(JsonObject request, int pid, UIA3Automation automation,
        Func<JsonObject, Task> send, Func<Task<JsonObject?>> read)
    {
        async Task Fail(string reason) => await send(new JsonObject { ["status"] = "failed", ["message"] = reason });
        if (request.Count != 8 || (string?)request["tool"] != Tool || (int?)request["processId"] != pid ||
            (string?)request["processIdentity"] is not { Length: > 0 } birth || (long?)request["hwnd"] is not > 0 ||
            request["selectedWindow"] is not JsonObject window ||
            !NativeUiLegacyDiscoveryCommand.TryReadWindowIdentity(window, out var handle, out var rootId, out _) ||
            request["keySequence"] is not JsonObject sequence || sequence.Count != 3 || sequence["selector"] is not JsonObject rawSelector ||
            Selector.Parse(rawSelector) is not { } selector ||
            request["stealth"] is not JsonValue flag || !flag.TryGetValue<bool>(out var stealth))
        { await Fail("Invalid scoped key request."); return; }
        if (stealth) { await Fail("Scoped key delivery requires verified foreground focus and is unavailable in stealth mode."); return; }

        Key[] modifiers, keys;
        try
        {
            modifiers = Read(sequence["modifiers"], KeySequenceCommands.ParseModifier).Distinct().ToArray();
            keys = Read(sequence["keys"], KeySequenceCommands.ParseKey);
        }
        catch (ArgumentException error) { await Fail(error.Message); return; }

        using var retained = Process.GetProcessById(pid);
        _ = retained.SafeHandle;
        var anchor = new IntPtr((long)request["hwnd"]!);
        var hwnd = new IntPtr(handle);
        var initialForeground = GetForegroundWindow();
        bool Owned() => NativeUiInvokeCommand.IsTargetCurrent(retained, birth, anchor) &&
            ElementCommands.GetWindowThreadProcessId(hwnd, out var owner) != 0 && owner == (uint)pid;
        bool InWindow(AutomationElement element, AutomationElement root, NativeRootBoundary boundary) =>
            ScopedDiscoveryXPath.WithinRoot(element, root, pid, node => !boundary.IsContentOfRoot(node));
        AutomationElement Root()
        {
            var root = automation.FromHandle(hwnd);
            if (!NativeUiInvokeCommand.IsRootBound(root, pid, hwnd) || !NativeUiInvokeCommand.ReadRuntimeId(root).AsSpan().SequenceEqual(rootId))
                throw new InvalidOperationException("The original window changed before key dispatch.");
            return root;
        }
        AutomationElement Resolve(AutomationElement root, out NativeRootBoundary boundary)
        {
            var windows = ElementCommands.GetProcessTopLevelWindows(automation, pid);
            if (!windows.Any(candidate => ElementCommands.SafeHandle(candidate) == hwnd))
                throw new InvalidOperationException("The original window is no longer an owned top-level window.");
            var roots = new NativeRootBoundary(windows, root);
            boundary = roots;
            bool Excluded(AutomationElement element) => !roots.IsContentOfRoot(element);
            AutomationElement Unique(AutomationElement scope, JsonObject criteria)
            {
                var found = ElementCommands.ResolveUniqueBoundElement(scope, criteria, pid, 4096,
                    excluded: Excluded, maximumExcludedRoots: windows.Count);
                return found.Outcome == GuardedSelectorOutcome.Unique ? found.Element! :
                    throw new InvalidOperationException("The scoped key selector did not identify one control in the original window.");
            }
            var scope = selector.RootId is { } requestedRoot && root.AutomationId != requestedRoot && root.Name != requestedRoot
                ? Unique(root, new JsonObject { ["automationId"] = requestedRoot }) : root;
            if (selector.XPath is null) return selector.Criteria.Count == 0 ? scope : Unique(scope, selector.Criteria);
            var matches = ScopedDiscoveryXPath.Select(scope, pid, selector.XPath, Excluded);
            if (selector.Criteria.Count != 0) matches = ElementCommands.MatchGuardedCandidates(matches, selector.Criteria);
            if (matches.Count == 1) return matches[0];
            throw new InvalidOperationException("The scoped key XPath did not identify the requested control.");
        }

        AutomationElement original;
        AutomationElement target;
        NativeRootBoundary preparedBoundary;
        JsonNode? targetId;
        try
        {
            if (!Owned()) { await Fail("The original process or window is no longer available."); return; }
            original = Root();
            target = Resolve(original, out preparedBoundary);
            if (!InWindow(target, original, preparedBoundary) || !Owned()) { await Fail("The scoped key target is outside the original window."); return; }
            targetId = Id(target);
        }
        catch (Exception error) { await Fail(error.Message); return; }
        if (GetForegroundWindow() != initialForeground) { await Fail("Foreground changed during key preparation."); return; }
        var initialFocus = initialForeground == hwnd && automation.FocusedElement() is { } focusedAtPrepare &&
            InWindow(focusedAtPrepare, original, preparedBoundary)
            ? Id(focusedAtPrepare) : null;
        await send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["elementRuntimeId"] = targetId?.DeepClone() });
        if (await read() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
            !JsonNode.DeepEquals(window, commit["window"]) || !JsonNode.DeepEquals(targetId, commit["elementRuntimeId"])) return;

        using var cancelled = new CancellationTokenSource();
        _ = CancelOnFrameOrDisconnectAsync(read, cancelled);
        var token = cancelled.Token;
        var focus = new JsonObject { ["focused"] = false, ["foreground_verified"] = false, ["target_focus_verified"] = false,
            ["method"] = target.Equals(original) ? "Window.Focus" : "UIA.Focus" };
        var accepted = new List<Key>();
        var owed = new List<Key>();
        var failures = new JsonArray();
        string? reason = null;
        bool QuickCheck() => !token.IsCancellationRequested && Owned() && GetForegroundWindow() == hwnd;
        bool ProviderFocusMatches(NativeRootBoundary boundary)
        {
            var root = Root();
            var focused = automation.FocusedElement();
            return focused is not null && JsonNode.DeepEquals(Id(focused), targetId) && InWindow(focused, root, boundary);
        }
        async Task AdmitAsync(NativeRootBoundary boundary)
        {
            token.ThrowIfCancellationRequested();
            if (!QuickCheck() || !await Task.Run(() => ProviderFocusMatches(boundary)).WaitAsync(FocusDeadline, token) || !QuickCheck())
                throw new InvalidOperationException("The original window or exact keyboard focus changed before the next key down.");
        }
        void Down(Key key)
        {
            if (!QuickCheck()) throw new InvalidOperationException("The original window lost admission before key down.");
            KeySequenceCommands.SendSignedKeyDown(key.Code, key.KeypadEnter);
            owed.Add(key);
        }
        void Up(Key key)
        {
            KeySequenceCommands.SendSignedKeyUp(key.Code, key.KeypadEnter);
            owed.RemoveAt(owed.Count - 1);
        }

        AutomationElement FocusOriginalReceiver(out NativeRootBoundary boundary)
        {
            if (!Owned() || GetForegroundWindow() != initialForeground)
                throw new InvalidOperationException("Foreground changed before the key sequence was committed.");
            var currentRoot = Root();
            var pinned = Resolve(currentRoot, out boundary);
            if (!JsonNode.DeepEquals(Id(pinned), targetId) || !InWindow(pinned, currentRoot, boundary) || !Owned() || GetForegroundWindow() != initialForeground)
                throw new InvalidOperationException("The scoped key target or foreground changed before focus.");
            if (initialForeground == hwnd)
            {
                var liveFocus = automation.FocusedElement();
                var liveId = liveFocus is not null && InWindow(liveFocus, currentRoot, boundary) ? Id(liveFocus) : null;
                if (!JsonNode.DeepEquals(initialFocus, liveId) || !QuickCheck())
                    throw new InvalidOperationException("Keyboard focus changed before the sequence was committed.");
            }
            token.ThrowIfCancellationRequested();
            if (initialForeground != hwnd) ClickCommands.EnsureForeground(currentRoot);
            if (!QuickCheck()) throw new InvalidOperationException("The original window could not be verified in foreground.");
            pinned.Focus();
            return pinned;
        }

        try
        {
            var pinned = FocusOriginalReceiver(out var boundary);
            await AdmitAsync(boundary);
            focus["focused"] = true;
            focus["foreground_verified"] = true;
            focus["target_focus_verified"] = true;
            focus["automationId"] = pinned.Properties.AutomationId.ValueOrDefault ?? "";
            focus["name"] = pinned.Properties.Name.ValueOrDefault ?? "";
            foreach (var modifier in modifiers)
            {
                await AdmitAsync(boundary);
                if (GetAsyncKeyState((int)modifier.Code) >= 0) Down(modifier);
            }
            if (owed.Count != 0) await Task.Delay(30, token);
            foreach (var key in keys)
            {
                await AdmitAsync(boundary);
                if (modifiers.Any(modifier => GetAsyncKeyState((int)modifier.Code) >= 0))
                    throw new InvalidOperationException("A requested modifier was released before the next key down.");
                if (GetAsyncKeyState((int)key.Code) < 0)
                    throw new InvalidOperationException($"Key {key.Name} was already down; no input was sent for it.");
                Down(key);
                accepted.Add(key);
                Up(key);
                // Allow the receiver to apply a focus-changing key before admitting another down.
                await Task.Delay(30, token);
            }
            if (owed.Count != 0 && accepted.Count != 0) await Task.Delay(100, token);
        }
        catch (OperationCanceledException) { reason = "Scoped key sequence cancelled; do not replay the accepted prefix."; }
        catch (TimeoutException) { reason = "The exact focus could not be verified before the next key down."; }
        catch (Exception error) { reason = error.Message; }
        finally
        {
            for (var index = owed.Count - 1; index >= 0; index--)
            {
                var key = owed[index];
                try { KeySequenceCommands.SendSignedKeyUp(key.Code, key.KeypadEnter); owed.RemoveAt(index); }
                catch (Exception error) { failures.Add($"{key.Name}: {error.Message}"); }
            }
        }
        var remaining = Names(owed);
        var result = new JsonObject
        {
            ["status"] = reason is null && owed.Count == 0 ? "PASS" : "FAIL",
            ["focused"] = focus,
            ["sent_count"] = accepted.Count,
            ["sent_keys"] = Names(accepted),
            ["held_modifiers_during_sequence"] = Names(modifiers),
            ["release_result"] = new JsonObject { ["released"] = owed.Count == 0, ["modifiers"] = Names(owed.Where(modifiers.Contains)), ["failures"] = failures },
            ["final_held_modifiers"] = Names(owed.Where(modifiers.Contains)),
            ["unreleased_keys"] = remaining,
        };
        if (reason is not null || owed.Count != 0) result["reason"] = reason ?? "Key release was not confirmed.";
        await send(new JsonObject { ["status"] = "complete", ["data"] = result });
    }

    private static async Task CancelOnFrameOrDisconnectAsync(Func<Task<JsonObject?>> read, CancellationTokenSource source)
    {
        try { await read(); }
        catch (Exception) { }
        try { source.Cancel(); }
        catch (ObjectDisposedException) { }
    }

    private static JsonNode? Id(AutomationElement element) => JsonSerializer.SerializeToNode(NativeUiInvokeCommand.ReadRuntimeId(element));
    private static JsonArray Names(IEnumerable<Key> keys) => new(keys.Select(k => (JsonNode?)JsonValue.Create(k.Name)).ToArray());

    private static Key[] Read(JsonNode? node, Func<string, (string Name, VirtualKeyShort Code)> parse)
    {
        if (node is not JsonArray values || values.Any(n => n is not JsonValue v || !v.TryGetValue<string>(out _)))
            throw new ArgumentException("Modifiers and keys must be lists of strings.");
        return values.Select(value => { var parsed = parse(value!.GetValue<string>()); return new Key(parsed.Name, parsed.Code); }).ToArray();
    }
}
