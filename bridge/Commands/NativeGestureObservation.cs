using System.Text.Json;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class NativeGestureObservation
{
    internal const string Key = "gestureCache";

    internal readonly record struct Bounds(int Left, int Top, int Right, int Bottom)
    {
        internal bool IsUsable => Right > Left && Bottom > Top;
        internal (int X, int Y) CacheCenter => ((int)(((long)Left + Right) >> 1), (int)(((long)Top + Bottom) >> 1));
    }

    internal static void Observe(JsonObject cache, JsonObject element, Func<int[]?> readRuntimeId)
    {
        if (element["automationId"] is not JsonValue id || !id.TryGetValue<string>(out var key) || string.IsNullOrEmpty(key)) return;
        if (cache.ContainsKey(key)) { cache[key] = null; return; }
        var rect = element["rectangle"] as JsonObject;
        int[]? ids = null;
        Bounds bounds = default;
        if (rect is not null && ReadInt(rect, "left", out var left) && ReadInt(rect, "top", out var top) &&
            ReadInt(rect, "right", out var right) && ReadInt(rect, "bottom", out var bottom))
            bounds = new(left, top, right, bottom);
        else if (element["rect"] is JsonObject box && ReadInt(box, "x", out var x) && ReadInt(box, "y", out var y) &&
            ReadInt(box, "width", out var width) && ReadInt(box, "height", out var height) &&
            (long)x + width is >= int.MinValue and <= int.MaxValue && (long)y + height is >= int.MinValue and <= int.MaxValue)
            bounds = new(x, y, x + width, y + height);
        if (bounds.IsUsable) ids = readRuntimeId();
        cache[key] = ids is null ? null : new JsonObject
        {
            ["runtimeId"] = JsonSerializer.SerializeToNode(ids),
            ["left"] = bounds.Left, ["top"] = bounds.Top, ["right"] = bounds.Right, ["bottom"] = bounds.Bottom,
        };
    }

    internal static bool TryRead(JsonNode? node, out Bounds bounds, out int[] runtimeId)
    {
        bounds = default;
        runtimeId = [];
        if (node is not JsonObject { Count: 5 } entry || !ReadInt(entry, "left", out var left) || !ReadInt(entry, "top", out var top) ||
            !ReadInt(entry, "right", out var right) || !ReadInt(entry, "bottom", out var bottom)) return false;
        bounds = new(left, top, right, bottom);
        runtimeId = NativeUiActionContract.ReadPreparedRuntimeId(entry["runtimeId"]);
        return bounds.IsUsable && runtimeId.Length > 0;
    }

    private static bool ReadInt(JsonObject node, string key, out int number)
    {
        number = 0;
        return node[key] is JsonValue value && value.TryGetValue(out number);
    }
}
