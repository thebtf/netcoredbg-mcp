using System.Buffers.Binary;
using System.IO;
using System.Text;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

// This private stream can transfer text only. It has no selector, invocation, executable or fallback parameter.
internal sealed class OwnedClipboardTargetLostException : Exception { }

internal static class OwnedClipboardWire
{
    internal const string Mode = "--owned-clipboard-stdio";
    private static readonly byte[] Ready = "netcoredbg.clipboard.v1\n"u8.ToArray();
    private static readonly UTF8Encoding Utf8 = new(false, true);
    private const int MaxBytes = 96 * 1024 * 1024;
    private const byte Read = 1, Write = 2, NoText = 3, Text = 4, Written = 5, Busy = 6, Refused = 7;
    private const int RequestHeader = 33, ReplyHeader = 21;

    internal static async Task<JsonObject> ExchangeAsync(Stream input, Stream output, int pid, long birth, string? value,
        Func<Action, CancellationToken, Task<bool>> grant, Func<string, JsonObject> interrupted, CancellationToken token)
    {
        var banner = new byte[Ready.Length];
        await output.ReadExactlyAsync(banner, token).ConfigureAwait(false);
        if (!banner.AsSpan().SequenceEqual(Ready)) return ProviderTextWire.Blocked("provider_helper_unavailable");
        int count;
        try { count = value is null ? 0 : Utf8.GetByteCount(value); }
        catch (EncoderFallbackException) { return ProviderTextWire.Blocked("invalid_text"); }
        if (count > MaxBytes) return ProviderTextWire.Blocked("clipboard_frame_too_large");
        var frame = new byte[RequestHeader + count];
        var nonce = Guid.NewGuid();
        nonce.TryWriteBytes(frame);
        frame[16] = value is null ? Read : Write;
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(17), pid);
        BinaryPrimitives.WriteInt64LittleEndian(frame.AsSpan(21), birth);
        BinaryPrimitives.WriteInt32LittleEndian(frame.AsSpan(29), count);
        if (value is not null) Utf8.GetBytes(value, frame.AsSpan(RequestHeader));
        await input.WriteAsync(frame, token).ConfigureAwait(false);
        await input.FlushAsync(token).ConfigureAwait(false);
        if (!await grant(() => input.WriteByte((byte)'\n'), token).ConfigureAwait(false)) return interrupted("provider_session_changed");
        input.Dispose();
        var header = new byte[ReplyHeader];
        await output.ReadExactlyAsync(header, token).ConfigureAwait(false);
        if (new Guid(header.AsSpan(0, 16)) != nonce) return interrupted("provider_unavailable");
        var length = BinaryPrimitives.ReadInt32LittleEndian(header.AsSpan(17));
        if (length < 0 || length > MaxBytes) return interrupted("provider_unavailable");
        JsonObject result;
        switch (header[16])
        {
            case NoText when value is null && length == 0:
                result = new JsonObject { ["has_text"] = false, ["text"] = "" }; break;
            case Text when value is null:
                var bytes = new byte[length];
                await output.ReadExactlyAsync(bytes, token).ConfigureAwait(false);
                result = new JsonObject { ["has_text"] = true, ["text"] = Utf8.GetString(bytes) }; break;
            case Written when value is not null && length == value.Length:
                result = new JsonObject { ["written"] = true, ["length"] = length }; break;
            case Busy when length == 0:
                result = new JsonObject { [value is null ? "success" : "written"] = false, ["reason"] = "clipboard busy" }; break;
            case Refused when length == 0:
                result = ProviderTextWire.Blocked("provider_unavailable"); break;
            default: return interrupted("provider_unavailable");
        }
        if (await output.ReadAsync(header.AsMemory(0, 1), token).ConfigureAwait(false) != 0) return interrupted("provider_unavailable");
        return result.ContainsKey("effect_state") ? result : new JsonObject { ["effect_state"] = "completed", ["data"] = result };
    }

    internal static void Serve(Stream input, Stream output, Func<int, long, string?, JsonObject> clipboard)
    {
        output.Write(Ready);
        output.Flush();
        Span<byte> request = stackalloc byte[RequestHeader];
        input.ReadExactly(request);
        var op = request[16];
        var pid = BinaryPrimitives.ReadInt32LittleEndian(request[17..]);
        var birth = BinaryPrimitives.ReadInt64LittleEndian(request[21..]);
        var size = BinaryPrimitives.ReadInt32LittleEndian(request[29..]);
        if (op is not (Read or Write) || pid <= 0 || birth <= 0 || size < 0 || size > MaxBytes || op == Read && size != 0) return;
        var bytes = size == 0 ? Array.Empty<byte>() : new byte[size];
        input.ReadExactly(bytes);
        if (input.ReadByte() != '\n' || input.ReadByte() != -1) return;
        var value = op == Read ? null : Utf8.GetString(bytes);
        JsonObject result;
        try { result = clipboard(pid, birth, value); }
        catch (OwnedClipboardTargetLostException) { result = new JsonObject(); } // Identity refusal before touching the clipboard.
        Span<byte> header = stackalloc byte[ReplyHeader];
        request[..16].CopyTo(header);
        byte kind; int length = 0;
        byte[] payload = [];
        if ((string?)result["reason"] == "clipboard busy") kind = Busy;
        else if (op == Write && (bool?)result["written"] == true && (int?)result["length"] == value!.Length) { kind = Written; length = value.Length; }
        else if (op == Read && result["has_text"] is JsonValue has && has.TryGetValue<bool>(out var contains) && result["text"] is JsonValue content && content.TryGetValue<string>(out var text) && (contains || text.Length == 0))
        {
            if (Utf8.GetByteCount(text) > MaxBytes) return;
            kind = contains ? Text : NoText;
            payload = Utf8.GetBytes(text); length = payload.Length;
        }
        else kind = Refused;
        header[16] = kind;
        BinaryPrimitives.WriteInt32LittleEndian(header[17..], length);
        output.Write(header);
        output.Write(payload);
        output.Flush();
    }
}
