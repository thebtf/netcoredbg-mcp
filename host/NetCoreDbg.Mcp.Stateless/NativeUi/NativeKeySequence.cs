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
