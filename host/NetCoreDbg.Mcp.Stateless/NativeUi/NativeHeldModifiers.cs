using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal sealed class NativeHeldModifiers(Func<bool> canReceive, Func<ushort, bool> isDown, Action<ushort, bool> send,
    Func<bool> recipientGone)
{
    internal const string Hold = "ui_hold_modifiers", Read = "ui_get_held_modifiers", Release = "ui_release_modifiers";
    internal const string HoldSchema = """{"properties":{"modifiers":{"items":{"type":"string"},"title":"Modifiers","type":"array"}},"required":["modifiers"],"title":"ui_hold_modifiersArguments","type":"object"}""";
    internal const string ReadSchema = """{"properties":{},"title":"ui_get_held_modifiersArguments","type":"object"}""";
    internal const string ReleaseSchema = """{"properties":{"modifiers":{"anyOf":[{"items":{"type":"string"},"type":"array"},{"type":"string"}],"title":"Modifiers"}},"required":["modifiers"],"title":"ui_release_modifiersArguments","type":"object"}""";

    private static readonly (string Name, ushort Key, ushort StateKey, ushort OtherStateKey)[] Keys =
        [("alt", 0xA4, 0x12, 0), ("ctrl", 0xA2, 0x11, 0), ("shift", 0xA0, 0x10, 0), ("win", 0x5B, 0x5B, 0x5C)];
    private readonly List<ushort> _owned = new(Keys.Length);
    private const string LostReceiver = "The original keyboard recipient is not in foreground.";

    internal sealed record Failure(string Message, bool Uncertain = false);
    internal readonly record struct Retirement(Failure? Blocker, string? Warning);
    internal bool HasOwnedKeys => _owned.Count != 0;
    internal bool CanReceive() => canReceive();

    internal static bool IsTool(string name) => name is Hold or Read or Release;

    internal static bool HasPublicShape(string name, Dictionary<string, JsonElement> args) => name == Read ? args.Count == 0 :
        args.Count == 1 && args.TryGetValue("modifiers", out var value) &&
        (name == Release && value.ValueKind == JsonValueKind.String ||
         value.ValueKind == JsonValueKind.Array && value.EnumerateArray().All(item => item.ValueKind == JsonValueKind.String));

    internal static Failure? Parse(string name, Dictionary<string, JsonElement> args, out ushort[]? requested)
    {
        requested = null;
        if (name == Read) return null;
        var value = args["modifiers"];
        if (value.ValueKind == JsonValueKind.String)
            return value.GetString()!.Trim().Equals("all", StringComparison.OrdinalIgnoreCase) ? null :
                new("release_modifiers expects either the string 'all' or a list of modifier names");
        var keys = new List<ushort>(Keys.Length);
        List<string>? invalid = null;
        foreach (var item in value.EnumerateArray())
        {
            var original = item.GetString()!;
            var key = Array.Find(Keys, entry => entry.Name.Equals(original.Trim(), StringComparison.OrdinalIgnoreCase)).Key;
            if (key == 0) (invalid ??= []).Add(original);
            else if (!keys.Contains(key)) keys.Add(key);
        }
        if (invalid is not null)
        {
            invalid.Sort(StringComparer.Ordinal);
            return new($"Unknown modifier names: {string.Join(", ", invalid)}. Accepted values: alt, ctrl, shift, win");
        }
        requested = keys.ToArray();
        return null;
    }

    internal static JsonObject Empty(string operation) => Reply(operation, null);
    internal JsonObject Snapshot(string operation) => Reply(operation, _owned);

    private static JsonObject Reply(string operation, List<ushort>? owned)
    {
        var mods = new JsonArray();
        if (owned is not null)
            foreach (var key in Keys)
                if (owned.Contains(key.Key)) mods.Add(key.Name);
        var data = new JsonObject { ["modifiers"] = mods };
        if (operation == Hold) data["held"] = true;
        if (operation == Release) data["released"] = true;
        return data;
    }

    internal static NativeHeldModifiers ForWindows(Func<bool> canReceive, Func<bool> recipientGone) => new(canReceive,
        key => SignedKeyboardInput.IsDown(new(key)), (key, up) => SignedKeyboardInput.Send(new(key), up), recipientGone);

    internal Retirement Retire()
    {
        var incomplete = ReleaseOwned(selected: null);
        if (incomplete is null) return default;
        if (!recipientGone()) return new(incomplete, null);
        var modifiers = string.Join(", ", _owned.Select(static key => KeyFor(key).Name));
        _owned.Clear();
        return new(null, $"Held modifier cleanup is unconfirmed ({modifiers}). The original window closed; no release was sent to another window. Clear the affected keys before using further UI input.");
    }

    internal Failure? Acquire(ushort[] requested, Func<bool> current)
    {
        if (!current() || !canReceive()) return new(LostReceiver);
        foreach (var key in requested)
            if (!_owned.Contains(key) && AlreadyDown(key)) return ForeignKey(key);

        var prior = _owned.Count;
        Failure? failure = null;
        try
        {
            foreach (var key in requested)
            {
                if (_owned.Contains(key)) continue;
                if (!current() || !canReceive()) { failure = new(LostReceiver); break; }
                if (AlreadyDown(key)) { failure = ForeignKey(key); break; }
                if (!current() || !canReceive()) { failure = new(LostReceiver); break; }
                send(key, false);
                _owned.Add(key);
            }
        }
        catch (InvalidOperationException error) { failure = new(error.Message); }
        if (failure is null && (!current() || !canReceive())) failure = new(LostReceiver);
        if (failure is null || prior == _owned.Count) return failure;

        var cleanup = ReleaseOwned(selected: null, from: prior);
        return cleanup is null ? new($"{failure.Message} The inserted modifiers were released; do not automatically repeat the hold.", true) :
            new($"{failure.Message} Modifier cleanup is unconfirmed: {cleanup.Message} Do not automatically repeat the hold.", true);
    }

    internal Failure? ReleaseOwned(ushort[]? selected, Func<bool>? current = null, int from = 0)
    {
        var changed = false;
        var length = selected?.Length ?? _owned.Count;
        for (var index = length - 1; index >= (selected is null ? from : 0); index--)
        {
            var ownedIndex = selected is null ? index : _owned.IndexOf(selected[index]);
            if (ownedIndex < 0) continue;
            if (!(current?.Invoke() ?? true) || !canReceive()) return new(LostReceiver, changed);
            try { send(_owned[ownedIndex], true); }
            catch (InvalidOperationException error) { return new(error.Message, changed); }
            _owned.RemoveAt(ownedIndex);
            changed = true;
        }
        return null;
    }

    private bool AlreadyDown(ushort key)
    {
        var entry = KeyFor(key);
        return isDown(entry.StateKey) || entry.OtherStateKey != 0 && isDown(entry.OtherStateKey);
    }

    private static Failure ForeignKey(ushort key) => new($"Modifier '{KeyFor(key).Name}' is already down outside this session.");
    private static (string Name, ushort Key, ushort StateKey, ushort OtherStateKey) KeyFor(ushort key) =>
        Array.Find(Keys, entry => entry.Key == key);
}
