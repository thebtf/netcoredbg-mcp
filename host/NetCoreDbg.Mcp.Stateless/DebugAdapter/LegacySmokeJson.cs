using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

// JSON files may contain a lone escaped UTF-16 code unit even though MCP's UTF-8
// string transport cannot return it. Preserve it while evaluating a selection.
internal static class LegacySmokeJson
{
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    internal static JsonNode? Read(ReadOnlySpan<byte> bytes)
    {
        _ = StrictUtf8.GetCharCount(bytes);
        var reader = new Utf8JsonReader(bytes);
        if (!reader.Read()) throw new JsonException("Empty JSON document.");
        var value = Value(ref reader);
        if (reader.Read()) throw new JsonException("Multiple JSON values.");
        return value;
    }

    private static JsonNode? Value(ref Utf8JsonReader reader)
    {
        switch (reader.TokenType)
        {
            case JsonTokenType.StartObject:
                var obj = new JsonObject();
                while (reader.Read() && reader.TokenType != JsonTokenType.EndObject)
                {
                    if (reader.TokenType != JsonTokenType.PropertyName) throw new JsonException();
                    var key = Text(ref reader);
                    if (!reader.Read()) throw new JsonException();
                    obj[key] = Value(ref reader);
                }
                if (reader.TokenType != JsonTokenType.EndObject) throw new JsonException();
                return obj;
            case JsonTokenType.StartArray:
                var array = new JsonArray();
                while (reader.Read() && reader.TokenType != JsonTokenType.EndArray) array.Add(Value(ref reader));
                if (reader.TokenType != JsonTokenType.EndArray) throw new JsonException();
                return array;
            case JsonTokenType.String: return JsonValue.Create(Text(ref reader));
            case JsonTokenType.Number:
                return reader.TryGetInt64(out var small) ? JsonValue.Create(small) : JsonValue.Create(JsonElement.ParseValue(ref reader));
            case JsonTokenType.True: return JsonValue.Create(true);
            case JsonTokenType.False: return JsonValue.Create(false);
            case JsonTokenType.Null: return null;
            default: throw new JsonException();
        }
    }

    internal static int NonStringBytes(JsonValue value)
    {
        if (value.TryGetValue<JsonElement>(out var raw))
            return System.Runtime.InteropServices.JsonMarshal.GetRawUtf8Value(raw).Length;
        if (value.TryGetValue<bool>(out var flag)) return flag ? 4 : 5;
        Span<byte> digits = stackalloc byte[20];
        if (value.TryGetValue<long>(out var wide) && System.Buffers.Text.Utf8Formatter.TryFormat(wide, digits, out var length)) return length;
        if (value.TryGetValue<int>(out var small) && System.Buffers.Text.Utf8Formatter.TryFormat(small, digits, out length)) return length;
        return Encoding.UTF8.GetByteCount(value.ToJsonString());
    }

    private static string Text(ref Utf8JsonReader reader)
    {
        var raw = reader.ValueSpan;
        if (!reader.ValueIsEscaped || raw.IndexOf("\\u"u8) < 0) return reader.GetString()!;
        var builder = new StringBuilder(raw.Length);
        while (!raw.IsEmpty)
        {
            int escape = raw.IndexOf((byte)'\\');
            if (escape < 0) { builder.Append(StrictUtf8.GetString(raw)); break; }
            if (escape != 0) builder.Append(StrictUtf8.GetString(raw[..escape]));
            raw = raw[(escape + 1)..];
            if (raw[0] == 'u')
            {
                int code = 0;
                foreach (byte hex in raw.Slice(1, 4))
                    code = code * 16 + (hex <= '9' ? hex - '0' : (hex | 32) - 'a' + 10);
                builder.Append((char)code);
                raw = raw[5..];
            }
            else
            {
                builder.Append((char)raw[0] switch { 'b' => '\b', 'f' => '\f', 'n' => '\n', 'r' => '\r', 't' => '\t', var literal => literal });
                raw = raw[1..];
            }
        }
        return builder.ToString();
    }

    // JsonNode may hold a lazy JsonElement: GetString refuses a broken UTF-16 escape before returning text.
    internal static bool InputFitsWire(JsonNode value)
    {
        try { return FitsWire(value); }
        catch (InvalidOperationException) { return false; }
    }

    internal static bool FitsWire(string text)
    {
        for (int i = 0; i < text.Length; i++)
        {
            if (!char.IsSurrogate(text[i])) continue;
            if (!char.IsSurrogatePair(text, i)) return false;
            i++;
        }
        return true;
    }

    internal static bool FitsWire(JsonNode? value) => value switch
    {
        JsonObject obj => obj.All(pair => FitsWire(pair.Key) && FitsWire(pair.Value)),
        JsonArray array => array.All(FitsWire),
        JsonValue scalar when scalar.TryGetValue<string>(out var text) => FitsWire(text),
        _ => true,
    };
}
