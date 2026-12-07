using System.Text.Json;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>
/// The JSON depth of a discovery response. A tree writes one object and one children
/// array per level, so the advertised <c>max_depth=32</c> is sixty-four levels of
/// nesting before any envelope: the framework default of 64 cannot carry it and a
/// serializer left at that default fails the whole observation. The bound covers the
/// response side only; request, byte, node and depth limits keep their own values.
/// </summary>
internal static class DiscoveryResponseJson
{
    // 32 levels x (object + children array) = 64, plus the nested rectangle object of a
    // node, plus the private envelope, its response object and the data wrapper.
    internal const int MaximumDepth = 96;

    internal static readonly JsonSerializerOptions SerializerOptions = new() { MaxDepth = MaximumDepth };

    internal static readonly JsonDocumentOptions DocumentOptions = new() { MaxDepth = MaximumDepth };

    internal static byte[] SerializeToUtf8Bytes<T>(T value) =>
        JsonSerializer.SerializeToUtf8Bytes(value, SerializerOptions);

    internal const int MaximumObservationFrameBytes = 262_144;
    internal const int MaximumSnapshotFrameBytes = 1_048_576;
    internal const string SnapshotPipePrefix = "native-ui-snapshot-";

    internal static byte[] SerializeObservation(string nonce, string correlationId, JsonObject observation, bool snapshot)
    {
        var limit = snapshot ? MaximumSnapshotFrameBytes : MaximumObservationFrameBytes;
        var bytes = SerializeToUtf8Bytes(new { nonce, correlationId, response = observation });
        if (bytes.Length > limit && observation.Remove(NativeGestureObservation.Key))
            bytes = SerializeToUtf8Bytes(new { nonce, correlationId, response = observation });
        return bytes.Length <= limit ? bytes : SerializeToUtf8Bytes(new
        {
            nonce,
            correlationId,
            response = new { status = "refused", code = "UI_DISCOVERY_LIMIT_EXCEEDED" },
        });
    }

    internal static string Serialize<T>(T value) => JsonSerializer.Serialize(value, SerializerOptions);

    internal static JsonNode? Parse(byte[] payload) =>
        JsonNode.Parse(payload.AsSpan(), documentOptions: DocumentOptions);
}
