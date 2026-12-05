using System.Buffers.Binary;
using System.IO;
using System.Text;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

internal static class ClipboardWireChecks
{
    internal static void Run(Action<string, Action> check, Action<bool> require)
    {
        foreach (var writing in new string?[] { null, "", "測試 😀\n" })
            check($"clipboard wire: {(writing is null ? "read" : "write")} preserves {writing?.Length} UTF-16 units", () =>
            {
                using var input = new MemoryStream();
                using var response = new MemoryStream();
                response.Write("netcoredbg.clipboard.v1\n"u8);
                response.Position = 0;
                var count = 0;
                var result = OwnedClipboardWire.ExchangeAsync(input, response, 42, 123, writing, (commit, _) =>
                {
                    JsonObject Witness(int pid, long birth, string? text)
                    {
                        ++count;
                        require(pid == 42 && birth == 123 && text == writing);
                        return text is null ? new JsonObject { ["has_text"] = true, ["text"] = "read 測試😀" } :
                            new JsonObject { ["written"] = true, ["length"] = text.Length };
                    }
                    var pre = input.ToArray();
                    using var discarded = new MemoryStream();
                    OwnedClipboardWire.Serve(new MemoryStream(pre), discarded, Witness);
                    require(count == 0);
                    commit();
                    var framed = input.ToArray();
                    OwnedClipboardWire.Serve(new MemoryStream([.. framed, 0]), discarded, Witness);
                    require(count == 0);
                    using var reply = new MemoryStream();
                    OwnedClipboardWire.Serve(new MemoryStream(framed), reply, Witness);
                    var at = response.Position;
                    response.Write(reply.ToArray().AsSpan("netcoredbg.clipboard.v1\n"u8.Length));
                    response.Position = at;
                    return Task.FromResult(true);
                }, _ => ProviderTextWire.Unknown(), default).GetAwaiter().GetResult();
                require(count == 1 && (string?)result["effect_state"] == "completed");
                var data = result["data"]!;
                require(writing is null ? (string?)data["text"] == "read 測試😀" : (int?)data["length"] == writing.Length && (bool?)data["written"] == true);
            });
        check("clipboard wire: missing grant, stale acknowledgement and extra bytes never verify an effect", () =>
        {
            foreach (var failure in new[] { "cancel", "stale", "extra" })
            {
                using var input = new MemoryStream(); using var response = new MemoryStream();
                response.Write("netcoredbg.clipboard.v1\n"u8); response.Position = 0;
                bool dispatched = false;
                var result = OwnedClipboardWire.ExchangeAsync(input, response, 42, 123, "private", (marker, _) =>
                {
                    if (failure == "cancel") return Task.FromResult(false);
                    marker(); dispatched = true;
                    var at = response.Position; var header = new byte[21];
                    if (failure != "stale") input.ToArray().AsSpan(0, 16).CopyTo(header);
                    header[16] = 5; BinaryPrimitives.WriteInt32LittleEndian(header.AsSpan(17), 7);
                    response.Write(header); if (failure == "extra") response.WriteByte(1); response.Position = at;
                    return Task.FromResult(true);
                }, _ => dispatched ? ProviderTextWire.Unknown() : ProviderTextWire.Blocked("before"), default).GetAwaiter().GetResult();
                require(!result.ContainsKey("data") && (string?)result["effect_state"] == (dispatched ? "unknown" : "not_started"));
            }
        });
    }
}
