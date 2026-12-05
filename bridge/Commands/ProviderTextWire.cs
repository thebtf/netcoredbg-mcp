using System.Buffers;
using System.Globalization;
using System.IO;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class ProviderTextWire
{
    internal const string Protocol = "netcoredbg.provider-text.v1";
    internal const string Method = "provider_text.set";
    internal const string ReadyLine = "{\"protocol\":\"" + Protocol + "\",\"ready\":true}\n";
    private const int ResponseLimit = 16 * 1024;

    internal static bool ValidLiteral(string value)
    {
        for (var index = 0; index < value.Length; index++)
        {
            var character = value[index];
            if (character == '\0' || char.IsLowSurrogate(character))
                return false;
            if (char.IsHighSurrogate(character) &&
                (++index == value.Length || !char.IsLowSurrogate(value[index])))
                return false;
        }
        return true;
    }

    internal static string? Refusal(JsonObject selector, string text)
    {
        if (!ValidLiteral(text)) return "invalid_text";
        if (selector.Count == 0) return "invalid_selector";
        foreach (var item in selector)
            if (item.Key is not ("automation_id" or "name" or "control_type") || item.Value is not JsonValue v ||
                !v.TryGetValue<string>(out var criterion) || !ValidLiteral(criterion) ||
                criterion.All(c => char.IsWhiteSpace(c) || c is >= '\u001c' and <= '\u001f')) return "invalid_selector";
        return null;
    }

    // No final newline: an incomplete request, even at EOF, cannot dispatch the setter.
    internal static byte[] Encode(string id, int pid, long creationFileTime, JsonObject selector, string text)
    {
        if (Refusal(selector, text) is { } refused) throw new ArgumentException(refused);
        return JsonSerializer.SerializeToUtf8Bytes(new
        {
            jsonrpc = "2.0",
            id,
            method = Method,
            @params = new { pid, creation_time = creationFileTime.ToString(CultureInfo.InvariantCulture), selector, text }
        });
    }

    internal static JsonObject Blocked(string reason) => Result("BLOCKED", "not_started", false, reason);
    internal static JsonObject Unknown() => Result("FAIL", "unknown", false, "provider_outcome_unknown");
    internal static JsonObject Result(string status, string effect, bool verified, string? reason)
    {
        var result = new JsonObject { ["status"] = status, ["effect_state"] = effect, ["verified"] = verified };
        if (reason is not null) result["reason"] = reason;
        return result;
    }

    internal static Task<bool> ReadyAsync(Stream stdout, CancellationToken token) => ReadLineAsync(stdout, false,
        static frame => Fields(frame, ["protocol", "ready"]) && Text(frame, "protocol") == Protocol &&
            frame.GetProperty("ready").ValueKind == JsonValueKind.True, static () => false, token);

    internal static Task<JsonObject> ResponseAsync(Stream stdout, string id, CancellationToken token) =>
        ReadLineAsync(stdout, true, frame => Decode(frame, id), Unknown, token);

    private static JsonObject Decode(JsonElement envelope, string id)
    {
        if (!Fields(envelope, ["jsonrpc", "id", "result"]) || Text(envelope, "jsonrpc") != "2.0" || Text(envelope, "id") != id) return Unknown();
        var data = envelope.GetProperty("result");
        if (!Fields(data, ["status", "effect_state", "verified"], "reason")) return Unknown();
        var status = Text(data, "status");
        var effect = Text(data, "effect_state");
        var verified = data.GetProperty("verified").ValueKind;
        if ((status, effect, verified) is not (("PASS", "completed", JsonValueKind.True) or
            ("FAIL", "completed" or "unknown", JsonValueKind.False) or ("BLOCKED", "not_started", JsonValueKind.False))) return Unknown();
        var reason = Text(data, "reason");
        if (data.TryGetProperty("reason", out _) && (status, effect, reason) is not (
            ("PASS", "completed", "verified") or ("FAIL", "completed", "readback_mismatch") or
            ("FAIL", "unknown", "readback_unavailable" or "setter_failed") or
            ("BLOCKED", "not_started", "invalid_request" or "process_unavailable" or "process_changed" or "target_unavailable" or
                "target_ambiguous" or "target_unreadable" or "tree_limit_exceeded" or "target_changed" or "value_unsupported" or
                "value_read_only" or "target_password" or "target_disabled"))) return Unknown();
        return Result(status!, effect!, verified == JsonValueKind.True, reason ?? (status == "PASS" ? null : "provider_replacement_not_verified"));
    }

    private static string? Text(JsonElement field, string name)
    {
        if (!field.TryGetProperty(name, out var value) || value.ValueKind != JsonValueKind.String) return null;
        try { return value.GetString(); }
        catch (InvalidOperationException) { return null; }
    }

    private static bool Fields(JsonElement value, ReadOnlySpan<string> required, string? optional = null)
    {
        if (value.ValueKind != JsonValueKind.Object) return false;
        var seen = 0;
        foreach (var prop in value.EnumerateObject())
        {
            var index = 0;
            while (index < required.Length && !prop.NameEquals(required[index])) index++;
            if (index == required.Length && (optional is null || !prop.NameEquals(optional))) return false;
            var bit = 1 << index;
            if ((seen & bit) != 0) return false;
            seen |= bit;
        }
        var mask = (1 << required.Length) - 1;
        return (seen & mask) == mask;
    }

    private static async Task<T> ReadLineAsync<T>(Stream input, bool requireEof, Func<JsonElement, T> decode, Func<T> invalid, CancellationToken token)
    {
        var rented = ArrayPool<byte>.Shared.Rent(ResponseLimit);
        try
        {
            var used = 0;
            while (used < ResponseLimit)
            {
                var n = await input.ReadAsync(rented.AsMemory(used, ResponseLimit - used), token).ConfigureAwait(false);
                if (n == 0) return invalid();
                var newline = Array.IndexOf(rented, (byte)'\n', used, n);
                used += n;
                if (newline < 0) continue;
                if (newline != used - 1 || (requireEof && await input.ReadAsync(rented.AsMemory(newline, 1), token).ConfigureAwait(false) != 0)) return invalid();
                try
                {
                    using var frame = JsonDocument.Parse(rented.AsMemory(0, newline), new JsonDocumentOptions { MaxDepth = 8 });
                    return decode(frame.RootElement);
                }
                catch (Exception e) when (e is JsonException or InvalidOperationException) { return invalid(); }
            }
            return invalid();
        }
        finally { ArrayPool<byte>.Shared.Return(rented, clearArray: true); }
    }
}
