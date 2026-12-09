using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

internal static class NativeKeySequence
{
    internal const string Tool = "ui_key_sequence";
    internal const string Uncertain = "The scoped key sequence outcome is unknown; do not automatically retry.";
    internal const string Schema = """
        {"properties":{"modifiers":{"items":{"type":"string"},"title":"Modifiers","type":"array"},"keys":{"items":{"type":"string"},"title":"Keys","type":"array"},"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["modifiers","keys"],"title":"ui_key_sequenceArguments","type":"object"}
        """;

    internal static bool HasPublicShape(Dictionary<string, JsonElement> args) => args.ContainsKey("modifiers") && args.ContainsKey("keys") &&
        args.All(p => p.Key is "modifiers" or "keys" || p.Key is "automation_id" or "name" or "control_type" or "root_id" or "xpath" &&
            p.Value.ValueKind is JsonValueKind.String or JsonValueKind.Null);

    internal static bool TryRead(Dictionary<string, JsonElement> args, out JsonObject sequence, out JsonObject invalid)
    {
        sequence = new JsonObject();
        invalid = new JsonObject();
        foreach (var field in new[] { "modifiers", "keys" })
        {
            var values = args[field];
            if (values.ValueKind != JsonValueKind.Array || values.EnumerateArray().Any(v => v.ValueKind != JsonValueKind.String))
            {
                invalid = NonDelivery($"{field} must be a list of strings");
                invalid["invalid_field"] = field;
                return false;
            }
        }
        foreach (var field in new[] { "modifiers", "keys" })
        {
            var normalized = new JsonArray();
            foreach (var value in args[field].EnumerateArray())
            {
                var text = value.GetString()!;
                var clean = text.Trim();
                if (field == "modifiers")
                {
                    clean = clean.ToLowerInvariant();
                    if (ScopedKeyGrammar.ModifierCode(clean) is null)
                    {
                        invalid = NonDelivery("unknown modifier");
                        invalid["invalid_modifier"] = text;
                        return false;
                    }
                    if (normalized.Any(e => (string?)e == clean)) continue;
                }
                else
                {
                    var token = ScopedKeyGrammar.Token(clean);
                    if (token.Length != 1 && !(token.Length == 2 && char.IsSurrogatePair(token, 0)))
                    {
                        if (!ScopedKeyGrammar.Special.ContainsKey(token) && !ScopedKeyGrammar.Keypad.ContainsKey(token))
                        {
                            invalid = NonDelivery("unknown key");
                            invalid["invalid_key"] = text;
                            return false;
                        }
                        clean = token.ToUpperInvariant();
                    }
                }
                normalized.Add(clean);
            }
            sequence[field] = normalized;
        }
        var selector = new JsonObject();
        foreach (var (key, value) in args)
            if (key is not ("modifiers" or "keys") && value.GetString() is { Length: > 0 } text)
                selector[key] = text;
        sequence["selector"] = selector;
        return true;
    }

    internal static JsonObject NonDelivery(string reason) => new()
    {
        ["status"] = "FAIL", ["reason"] = reason, ["sent_count"] = 0, ["final_held_modifiers"] = new JsonArray(),
    };

    internal static JsonObject Refused(string reason) => new() { ["status"] = "failed", ["message"] = reason };
    internal static JsonObject Unknown(string? detail = null) => new() { ["status"] = "unknown", ["message"] = detail is null ? Uncertain : Uncertain + " " + detail };
    internal static JsonObject Unsupported() => new()
    {
        ["status"] = "blocked", ["data"] = new JsonObject
        {
            ["status"] = "BLOCKED", ["unsupported"] = true,
            ["backend"] = "pywinauto",
            ["reason"] = "FlaUI bridge required for scoped key sequence. The pywinauto backend cannot prove held modifiers across keys.",
        },
    };

    internal readonly record struct OwedKey(string Name, SignedKeyboardInput.ScanStroke Stroke);

    internal sealed class Release(List<OwedKey>? known)
    {
        internal bool Clean => known is { Count: 0 };
        internal bool Known => known is not null;
        internal JsonObject Report() => new()
        {
            ["released"] = Clean,
            ["unreleased_keys"] = new JsonArray(known!.Select(key => (JsonNode?)JsonValue.Create(key.Name)).ToArray()),
        };
        internal string Pending => known switch
        {
            null => "Scoped key cleanup is unknown; no release was guessed.",
            { Count: 0 } => "The scoped key helper cleanup could not be confirmed.",
            _ => "Scoped key release remains unconfirmed for " + string.Join(", ", known.Select(key => key.Name)) + ".",
        };

        internal string RecoveryGuidance => Known
            ? "Restore the original window with ui_bring_to_front before sending more input."
            : "Scoped keys can only be retired after the helper has settled and the original receiver is proven gone. Do not guess a key up or retry input.";

        internal async Task RecoverAsync(bool authorized, bool settled, Func<Task<bool>> pinCurrent, Func<bool> foreground,
            Action<string, ushort, bool> sendUp)
        {
            if (!authorized || !settled || known is null) return;
            for (var index = known.Count - 1; index >= 0; index--)
            {
                var key = known[index];
                if (!foreground() || !await pinCurrent().ConfigureAwait(false) || !foreground()) return;
                try { sendUp(key.Name, key.Stroke.Scan, key.Stroke.Extended); }
                catch (InvalidOperationException) { return; }
                known.RemoveAt(index);
            }
        }

        internal NativeHeldModifiers.Retirement Retire(bool settled, bool terminal)
        {
            if (settled && Clean) return default;
            if (!settled || !terminal)
                return new(new(Pending + " " + (Known
                    ? "Restore the original foreground window before changing the session. Do not automatically retry input."
                    : RecoveryGuidance), true), null);
            return new(null, Pending + " The original receiver is gone. No compensating key up was sent to another window.");
        }
    }

    internal static Release ReadDebt(JsonObject sequence, JsonObject window, uint thread, JsonObject reply)
    {
        if (reply["releaseDebt"] is not JsonObject { Count: 3 } debt || !JsonNode.DeepEquals(window, debt["window"]) ||
            debt["threadId"] is not JsonValue threadValue || !threadValue.TryGetValue<long>(out var actualThread) || actualThread != thread ||
            debt["keys"] is not JsonArray { Count: <= 5 } entries || reply["data"] is not JsonObject body ||
            body["unreleased_keys"] is not JsonArray remaining || entries.Count != remaining.Count ||
            body["final_held_modifiers"] is not JsonArray held || sequence["modifiers"] is not JsonArray modifiers ||
            body["sent_keys"] is not JsonArray accepted || held.Count > entries.Count || entries.Count - held.Count > 1)
            return new(null);

        var known = new List<OwedKey>(entries.Count);
        var modifierIndex = 0;
        for (var index = 0; index < entries.Count; index++)
        {
            if (entries[index] is not JsonObject { Count: 3 } item || item["name"] is not JsonValue nameValue ||
                !nameValue.TryGetValue<string>(out var name) || !JsonNode.DeepEquals(nameValue, remaining[index]) ||
                item["scan"] is not JsonValue scan || !scan.TryGetValue<ushort>(out var value) || value == 0 ||
                item["extended"] is not JsonValue extended || !extended.TryGetValue<bool>(out var isExtended)) return new(null);
            ushort? virtualKey;
            if (index < held.Count)
            {
                while (modifierIndex < modifiers.Count && !JsonNode.DeepEquals(nameValue, modifiers[modifierIndex])) modifierIndex++;
                if (modifierIndex++ >= modifiers.Count || !JsonNode.DeepEquals(nameValue, held[index])) return new(null);
                virtualKey = ScopedKeyGrammar.ModifierCode(name);
            }
            else
            {
                if (accepted.Count == 0 || !JsonNode.DeepEquals(nameValue, accepted[^1])) return new(null);
                virtualKey = ScopedKeyGrammar.KeyCode(name);
            }
            var stroke = new SignedKeyboardInput.ScanStroke(value, isExtended);
            if (virtualKey is null || stroke != SignedKeyboardInput.CaptureStroke(virtualKey.Value, name == "NUMPADENTER")) return new(null);
            known.Add(new(name, stroke));
        }
        return new(known);
    }

    internal static bool IsReport(JsonObject request, JsonObject body)
    {
        static string Canonical(JsonNode? node) => ScopedKeyGrammar.Token((string)node!).ToUpperInvariant();
        if (request["keySequence"] is not JsonObject sequence || sequence["keys"] is not JsonArray keys ||
            body["sent_count"] is not JsonValue count || !count.TryGetValue<int>(out var accepted) ||
            body["sent_keys"] is not JsonArray sent || accepted != sent.Count || accepted > keys.Count ||
            !sent.Select(n => (string?)n).SequenceEqual(keys.Take(accepted).Select(Canonical)) ||
            !JsonNode.DeepEquals(sequence["modifiers"], body["held_modifiers_during_sequence"]) ||
            body["focused"] is not JsonObject focus || body["unreleased_keys"] is not JsonArray remaining ||
            body["release_result"] is not JsonObject release || release["released"] is not JsonValue released ||
            !released.TryGetValue<bool>(out var clean) || clean != (remaining.Count == 0) ||
            body["final_held_modifiers"] is not JsonArray held || !JsonNode.DeepEquals(held, release["modifiers"])) return false;
        return (string?)body["status"] switch
        {
            "PASS" => accepted == keys.Count && clean && held.Count == 0 && !body.ContainsKey("reason") &&
                (bool?)focus["focused"] == true && (bool?)focus["foreground_verified"] == true && (bool?)focus["target_focus_verified"] == true,
            "FAIL" => (string?)body["reason"] is { Length: > 0 },
            _ => false,
        };
    }
}
