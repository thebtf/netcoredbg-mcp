using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using Interop.UIAutomationClient;
using Key = FlaUIBridge.Commands.SignedKeyboardInput.Key;
using Encoding = FlaUIBridge.Commands.SignedKeyboardInput.Encoding;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class NativeTextKeys
{
    internal const string Targeted = "ui_send_keys", Focused = "ui_send_keys_focused", Batch = "ui_send_keys_batch";
    internal const string Uncertain = "Keyboard delivery may have sent a prefix; do not automatically retry.";
    internal const string BatchTimerRefusal = "The keyboard batch delay exceeds the supported operation timer range.";
    private const int DefaultBatchDelay = 50;
    private const long MaxTimerMilliseconds = uint.MaxValue - 1L;
    internal const string TargetedSchema = """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"keys":{"title":"Keys","type":"string"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["keys"],"title":"ui_send_keysArguments","type":"object"}""";
    internal const string FocusedSchema = """{"properties":{"keys":{"title":"Keys","type":"string"}},"required":["keys"],"title":"ui_send_keys_focusedArguments","type":"object"}""";
    internal const string BatchSchema = """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"delay_ms":{"default":50,"title":"Delay Ms","type":"integer"},"keys":{"items":{"type":"string"},"title":"Keys","type":"array"}},"required":["keys"],"title":"ui_send_keys_batchArguments","type":"object"}""";

    internal sealed record Chord(Key[] Modifiers, Key[] Keys);
    internal sealed record Entry(string Rendered, List<Chord> Chords);
    internal sealed record Plan(string Tool, bool Primary, bool Flash, string[] Source, int Delay, Entry[] Entries)
    {
        internal JsonObject Reply(long flashMs)
        {
            if (!Primary) return Tool switch
            {
                Batch => new() { ["sent"] = true, ["count"] = Source.Length, ["method"] = "pywinauto_sequential" },
                Focused => new() { ["sent"] = Source[0], ["target"] = "focused" },
                _ => new() { ["sent"] = Source[0], ["method"] = "element_search" },
            };
            if (Tool == Focused) return new() { ["sent"] = Source[0], ["target"] = "focused", ["method"] = "bridge" };
            var reply = Tool == Batch
                ? new JsonObject { ["sent"] = true, ["count"] = Entries.Length, ["delay_ms"] = Delay, ["method"] = "bridge_batch" }
                : new JsonObject { ["sent"] = true, ["keys"] = Entries.FirstOrDefault()?.Rendered ?? "", ["method"] = "bridge" };
            if (Flash)
            {
                reply["flash_ms"] = flashMs;
                if (Tool == Targeted) reply["mode"] = "flash-focus";
            }
            return reply;
        }
    }

    internal static bool IsTool(string? tool) => tool is Targeted or Focused or Batch;

    internal static bool HasPublicShape(string tool, Dictionary<string, JsonElement> arguments) =>
        arguments.ContainsKey("keys") && arguments.All(p => p.Key switch
        {
            "keys" when tool == Batch => p.Value.ValueKind == JsonValueKind.Array && p.Value.EnumerateArray().All(v => v.ValueKind == JsonValueKind.String),
            "keys" => p.Value.ValueKind == JsonValueKind.String,
            "delay_ms" => tool == Batch && p.Value.ValueKind == JsonValueKind.Number && p.Value.TryGetInt32(out _),
            "automation_id" => tool != Focused && p.Value.ValueKind is JsonValueKind.Null or JsonValueKind.String,
            "name" or "control_type" or "root_id" or "xpath" => tool == Targeted && p.Value.ValueKind is JsonValueKind.Null or JsonValueKind.String,
            _ => false,
        });

    internal static bool TryGetBatchWait(Dictionary<string, JsonElement> args, TimeSpan baseTimeout, out TimeSpan wait)
    {
        wait = TimeSpan.Zero;
        var delay = BatchDelay(args);
        if (delay <= 0) return true;
        var nonempty = 0;
        foreach (var entry in args["keys"].EnumerateArray())
            if (!entry.ValueEquals(string.Empty)) nonempty++;
        var milliseconds = (long)Math.Max(0, nonempty - 1) * delay;
        if (milliseconds > MaxTimerMilliseconds - baseTimeout.TotalMilliseconds) return false;
        wait = TimeSpan.FromMilliseconds(milliseconds);
        return true;
    }

    private static int BatchDelay(Dictionary<string, JsonElement> args) =>
        args.TryGetValue("delay_ms", out var delay) ? delay.GetInt32() : DefaultBatchDelay;

    internal static JsonObject Arguments(string tool, Dictionary<string, JsonElement> args, bool flash)
    {
        var selector = new JsonObject();
        foreach (var (name, value) in args)
            if (name is not ("keys" or "delay_ms") && value.GetString() is { Length: > 0 } text) selector[name] = text;
        return new JsonObject { ["selector"] = selector, ["keys"] = JsonNode.Parse(args["keys"].GetRawText()),
            ["delay_ms"] = tool == Batch ? BatchDelay(args) : 0, ["flash"] = flash };
    }

    internal static Plan Parse(string tool, bool primary, JsonObject input)
    {
        if (input.Count != 4 || input["delay_ms"] is not JsonValue delayValue || !delayValue.TryGetValue<int>(out var delay) ||
            input["flash"] is not JsonValue flashValue || !flashValue.TryGetValue<bool>(out var flash) ||
            input["selector"] is not JsonObject selector || !NativeControlFocus.Fits(selector))
            throw new ArgumentException("Invalid keyboard delivery request.");
        static string Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var s) ? s :
            throw new ArgumentException("Invalid key string.");
        var source = tool == Batch
            ? input["keys"] is JsonArray array ? array.Select(Text).ToArray() : throw new ArgumentException("Invalid key batch.")
            : new[] { Text(input["keys"]) };
        return new Plan(tool, primary, primary && flash, source, delay,
            source.Where(s => s.Length > 0).Select(s => ParseEntry(s, primary)).ToArray());
    }

    private static Key? Modifier(char key) => key switch { '^' => new Key(0x11), '%' => new Key(0x12), '+' => new Key(0x10), _ => null };

    private static Entry ParseEntry(string keys, bool primary)
    {
        var chords = new List<Chord>();
        var rendered = new StringBuilder(keys.Length);
        for (var i = 0; i < keys.Length;)
        {
            Key[] modifiers = [];
            if (Modifier(keys[i]) is { } first)
            {
                rendered.Append(keys[i++] switch { '^' => "Ctrl+", '%' => "Alt+", _ => "Shift+" });
                if (primary) modifiers = [first];
                else
                {
                    var stacked = new List<Key>(3) { first };
                    while (i < keys.Length && Modifier(keys[i]) is { } other)
                    {
                        if (!stacked.Contains(other)) stacked.Add(other);
                        i++;
                    }
                    modifiers = stacked.ToArray();
                }
                if (i == keys.Length)
                {
                    if (!primary) break;
                    throw new ArgumentException("Modifier at end of string with no target key");
                }
            }
            if (!primary && modifiers.Length != 0 && keys[i] == '(')
            {
                var end = keys.IndexOf(')', i + 1);
                if (end < 0) throw new ArgumentException($"Unclosed parenthesis in key sequence at position {i}");
                chords.Add(new(modifiers, keys[(i + 1)..end].Select(c => Literal(c, shortcut: true)).ToArray()));
                i = end + 1;
                continue;
            }
            if (keys[i] != '{')
            {
                var firstChar = i++;
                if (modifiers.Length == 0)
                    while (i < keys.Length && keys[i] != '{' && Modifier(keys[i]) is null) i++;
                var text = keys[firstChar..i];
                rendered.Append(text);
                chords.Add(new(modifiers, text.Select(c => Literal(c, modifiers.Length != 0)).ToArray()));
                continue;
            }
            if ((modifiers.Length == 0 || !primary) && keys.AsSpan(i).StartsWith("{}}", StringComparison.Ordinal))
            {
                rendered.Append('}');
                chords.Add(new(modifiers, [Literal('}', shortcut: false)]));
                i += 3;
                continue;
            }
            var close = keys.IndexOf('}', i + 1);
            if (close < 0) throw new ArgumentException($"Unclosed brace at position {i}");
            var token = keys[(i + 1)..close];
            i = close + 1;
            var code = Named(token, primary);
            if (code is { } named)
            {
                if (modifiers.Length == 0) rendered.Append('{').Append(token).Append('}');
                else rendered.Append(token);
                chords.Add(new(modifiers, [named]));
            }
            else if (token.Length == 1 && "+^%{}()~".Contains(token[0]) || primary && modifiers.Length != 0)
            {
                rendered.Append(token);
                chords.Add(new(modifiers, token.Select(c => Literal(c, modifiers.Length != 0 && token.Length == 1)).ToArray()));
            }
            else throw new ArgumentException($"Unknown special key: {{{token}}}");
        }
        return new Entry(rendered.ToString(), chords);
    }

    private static Key Literal(char ch, bool shortcut) => shortcut && char.IsAsciiLetterOrDigit(ch)
        ? new(char.ToUpperInvariant(ch)) : new(ch, Encoding.Unicode);

    private static Key? Named(string token, bool primary)
    {
        if (ScopedKeyGrammar.Special.TryGetValue(token, out var code)) return new Key(code);
        if (ScopedKeyGrammar.Keypad.TryGetValue(token, out code)) return new Key(code,
            token.Equals("NUMPADENTER", StringComparison.OrdinalIgnoreCase) ? Encoding.KeypadEnter : Encoding.VirtualKey);
        return primary ? null : token.ToUpperInvariant() switch { "PRIOR" => new Key(0x21), "NEXT" => new Key(0x22),
            "BKSP" or "BS" => new Key(0x08), _ => null };
    }

    [DllImport("user32.dll")] private static extern nint GetForegroundWindow();

    internal static int Exchange(Plan plan, bool targeted, nint hwnd, int pid, JsonObject window,
        Func<IUIAutomationElement> readRoot, Func<IUIAutomationElement, bool> rootBound,
        Func<IUIAutomationElement, bool> inRoot, Func<IUIAutomationElement, IUIAutomationElement?> choose,
        Func<IUIAutomationElement?> readFocus, Func<bool> current, Func<bool> prepareActivation,
        Action<JsonObject> send, Func<JsonObject?> read)
    {
        int Fail(string reason)
        {
            send(new JsonObject { ["status"] = "failed", ["message"] = reason });
            return 0;
        }
        var rootId = window["runtimeId"]!.Deserialize<int[]>()!;
        var foreground = GetForegroundWindow();
        bool HoldsRoot(IUIAutomationElement root) => rootBound(root) && rootId.AsSpan().SequenceEqual(root.GetRuntimeId());
        if (!current() || !HoldsRoot(readRoot())) return Fail("The selected keyboard window changed before preparation.");
        var hasInput = plan.Entries.Any(entry => entry.Chords.Count != 0);
        if (hasInput && !targeted && foreground != hwnd) return Fail("The selected window does not own the current keyboard focus.");
        var initialFocus = foreground == hwnd ? readFocus()?.GetRuntimeId() : null;
        var root = readRoot();
        var receiver = hasInput ? choose(root) : root;
        if (receiver is null || !HoldsRoot(root) || !inRoot(receiver) ||
            hasInput && (receiver.CurrentIsEnabled == 0 || receiver.CurrentIsKeyboardFocusable == 0) || receiver.GetRuntimeId() is not { Length: >= 1 and <= 64 } receiverId ||
            !current() || GetForegroundWindow() != foreground)
            return Fail("The requested control is not a verified keyboard recipient in the selected window.");
        var id = JsonSerializer.SerializeToNode(receiverId);
        send(new JsonObject { ["status"] = "ready", ["window"] = window.DeepClone(), ["elementRuntimeId"] = id?.DeepClone() });
        if (read() is not { Count: 3 } commit || (string?)commit["operation"] != "commit_window_state" ||
            !JsonNode.DeepEquals(window, commit["window"]) || !JsonNode.DeepEquals(id, commit["elementRuntimeId"])) return 1;

        if (!hasInput)
        {
            if (!current() || !HoldsRoot(readRoot())) return Fail("The selected keyboard window changed before dispatch.");
            send(new JsonObject { ["status"] = "complete", ["data"] = plan.Reply(0) });
            return 0;
        }

        using var cancelled = new CancellationTokenSource();
        _ = Task.Run(() =>
        {
            try { read(); }
            catch (IOException) { }
            finally { try { cancelled.Cancel(); } catch (ObjectDisposedException) { } }
        });
        var token = cancelled.Token;
        var flash = plan.Flash && foreground != hwnd;
        using var prior = flash ? NativeForeground.PinnedForeground.TryCapture() : null;
        var activated = false;
        var attemptedInput = false;
        var started = Stopwatch.StartNew();
        bool InFront() => !token.IsCancellationRequested && current() && GetForegroundWindow() == hwnd;
        bool IsReceiver(IUIAutomationElement? element) => element is not null && inRoot(element) &&
            receiverId.AsSpan().SequenceEqual(element.GetRuntimeId()) && element.CurrentIsEnabled != 0 && element.CurrentIsKeyboardFocusable != 0;
        bool HasFocus() => HoldsRoot(readRoot()) && IsReceiver(readFocus());
        bool ObserveFocus() => Task.Run(HasFocus).WaitAsync(TimeSpan.FromMilliseconds(350), token).GetAwaiter().GetResult();
        void Wait(int ms) => Task.Delay(ms, token).GetAwaiter().GetResult();
        void Admit()
        {
            if (!InFront() || !ObserveFocus() || !InFront())
                throw new InvalidOperationException("The original window or control lost keyboard focus before the next key down.");
        }
        string? failure = null;
        try
        {
            token.ThrowIfCancellationRequested();
            var liveRoot = readRoot();
            var pinned = choose(liveRoot);
            if (!current() || !HoldsRoot(liveRoot) || !IsReceiver(pinned) || GetForegroundWindow() != foreground ||
                foreground == hwnd && !SameFocus(initialFocus, readFocus()?.GetRuntimeId()))
                throw new InvalidOperationException("The keyboard recipient changed before dispatch.");
            if (foreground != hwnd)
            {
                if (flash && (prior is null || !prior.IsCurrentForeground(foreground)) || !prepareActivation())
                    throw new InvalidOperationException("The original foreground could not be pinned for keyboard delivery.");
                activated = NativeForeground.Activate(hwnd, foreground, attach: !flash, () =>
                    current() && !token.IsCancellationRequested && GetForegroundWindow() == foreground &&
                    (prior is null || prior.IsCurrentForeground(foreground)));
                var settle = Stopwatch.StartNew();
                while (activated && current() && GetForegroundWindow() == foreground && settle.ElapsedMilliseconds < 750) Wait(10);
            }
            if (!InFront()) throw new InvalidOperationException("The selected window could not be verified in foreground.");
            if (targeted && !ObserveFocus())
            {
                if (!InFront() || !HoldsRoot(readRoot()) || !IsReceiver(pinned)) throw new InvalidOperationException("The keyboard recipient changed before focus.");
                pinned!.SetFocus();
                var settle = Stopwatch.StartNew();
                while (InFront() && !ObserveFocus() && settle.ElapsedMilliseconds < 350) Wait(10);
            }
            Execute(plan, Admit, SignedKeyboardInput.IsDown, (key, up) =>
            {
                if (!up)
                {
                    if (!InFront()) throw new InvalidOperationException("The original window lost keyboard admission.");
                    attemptedInput = true;
                }
                SignedKeyboardInput.Send(key, up);
            }, Wait);
            if (flash) Wait(30);
        }
        catch (Exception error) when (error is not OutOfMemoryException) { failure = error.Message; }
        finally
        {
            if (activated && prior is not null)
            {
                try
                {
                    prior.RestoreFlashFrom(hwnd, pid, current, (destination, endpoints) =>
                        NativeForeground.Activate(destination, hwnd, attach: true, endpoints));
                    if (GetForegroundWindow() == hwnd) failure ??= "The previous foreground was not restored.";
                }
                catch (Exception error) when (error is not OutOfMemoryException) { failure ??= error.Message; }
            }
        }
        if (failure is not null)
        {
            if (!attemptedInput) return Fail(failure);
            send(new JsonObject { ["status"] = "unknown", ["message"] = Uncertain + " " + failure });
            return 0;
        }
        send(new JsonObject { ["status"] = "complete", ["data"] = plan.Reply(started.ElapsedMilliseconds) });
        return 0;
    }

    private static bool SameFocus(int[]? original, int[]? current) => original is null ? current is null :
        current is not null && original.AsSpan().SequenceEqual(current);

    internal static void Execute(Plan plan, Action admit, Func<Key, bool> keyDown, Action<Key, bool> send, Action<int> wait)
    {
        var owed = new List<Key>(4);
        var settleBeforeNext = false;
        void Down(Key key)
        {
                if (settleBeforeNext) wait(30);
            settleBeforeNext = false;
            admit();
            if (keyDown(key)) throw new InvalidOperationException("A requested key is already held; no additional down was sent for it.");
            send(key, false);
            owed.Add(key);
        }
        void Up()
        {
            send(owed[^1], true);
            owed.RemoveAt(owed.Count - 1);
        }
        try
        {
            for (var i = 0; i < plan.Entries.Length; i++)
            {
                if (i > 0 && plan.Delay > 0)
                {
                    wait(settleBeforeNext ? Math.Max(plan.Delay, 30) : plan.Delay);
                    settleBeforeNext = false;
                }
                foreach (var chord in plan.Entries[i].Chords)
                {
                    foreach (var modifier in chord.Modifiers) Down(modifier);
                    foreach (var key in chord.Keys)
                    {
                        Down(key);
                        Up();
                        settleBeforeNext = key.Encoding != Encoding.Unicode;
                    }
                    while (owed.Count != 0) Up();
                }
            }
        }
        finally
        {
            List<Exception>? failures = null;
            for (var i = owed.Count - 1; i >= 0; i--)
                try { send(owed[i], true); }
                catch (Exception error) { (failures ??= []).Add(error); }
            if (failures is not null) throw new AggregateException("Keyboard release could not be confirmed.", failures);
        }
    }
}
