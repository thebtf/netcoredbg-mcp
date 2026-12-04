using System.IO.MemoryMappedFiles;
using FlaUIBridge.Commands;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.NativeUi;

/// <summary>
/// Released named-snapshot evidence over one already bounded <c>ui_query</c> payload.
/// A capture adds no second traversal of the bound window, and a diff compares stored
/// payloads by the element ids those payloads reported.
/// </summary>
internal static class LegacyUiSnapshotProjection
{
    /// <summary>Released refusal for a name this session already holds.</summary>
    internal static JsonObject Duplicate(string name, LegacyUiSnapshotStore store) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "snapshot name already exists",
        ["snapshot"] = name,
        ["available_snapshots"] = JsonSerializer.SerializeToNode(store.Names()),
    };

    /// <summary>Released refusal when either side of a diff is not stored.</summary>
    internal static JsonObject Missing(string before, string after, LegacyUiSnapshotStore store) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "snapshot not found",
        ["before"] = before,
        ["after"] = after,
        ["available_snapshots"] = JsonSerializer.SerializeToNode(store.Names()),
    };

    /// <summary>Released <c>_selector</c>: only the nonempty selector strings are recorded.</summary>
    internal static JsonObject Selector(JsonObject arguments)
    {
        var selector = new JsonObject();
        foreach (var key in new[] { "automation_id", "name", "control_type", "root_id", "xpath" })
            if (arguments[key] is JsonValue value && value.TryGetValue<string>(out var text) && text.Length != 0)
                selector[key] = text;
        return selector;
    }

    /// <summary>Released field list of an already validated request.</summary>
    internal static string[] Fields(JsonObject arguments)
    {
        var fields = new List<string>();
        if (arguments["fields"] is JsonArray array)
            foreach (var field in array)
                fields.Add(field?.GetValue<string>() ?? string.Empty);
        return [.. fields];
    }

    /// <summary>Released <c>capture_ui_snapshot</c>: the successful query payload plus its name and selector.</summary>
    internal static JsonObject Snapshot(JsonObject queryResult, string name, JsonObject selector)
    {
        var snapshot = queryResult.DeepClone().AsObject();
        snapshot["snapshot"] = name;
        snapshot["selector"] = selector.DeepClone();
        return snapshot;
    }

    /// <summary>
    /// Released <c>diff_ui_snapshots</c>: records are matched by the reported
    /// <c>element_id</c>, only the named fields are compared, and unchanged fields are
    /// omitted from <c>changed</c>.
    /// </summary>
    internal static JsonObject Diff(JsonObject before, JsonObject after, string beforeName, string afterName,
        string[] fields)
    {
        var beforeElements = ById(before["elements"]);
        var afterElements = ById(after["elements"]);

        var added = new JsonArray();
        foreach (var key in Ordered(afterElements.Keys.Where(key => !beforeElements.ContainsKey(key))))
            added.Add(Project(afterElements[key], fields));

        var removed = new JsonArray();
        foreach (var key in Ordered(beforeElements.Keys.Where(key => !afterElements.ContainsKey(key))))
            removed.Add(Project(beforeElements[key], fields));

        var changed = new JsonArray();
        foreach (var key in Ordered(beforeElements.Keys.Where(afterElements.ContainsKey)))
        {
            var changes = new JsonObject();
            foreach (var field in fields)
            {
                beforeElements[key].TryGetPropertyValue(field, out var oldValue);
                afterElements[key].TryGetPropertyValue(field, out var newValue);
                if (JsonNode.DeepEquals(oldValue, newValue))
                    continue;
                changes[field] = new JsonObject
                {
                    ["before"] = oldValue?.DeepClone(),
                    ["after"] = newValue?.DeepClone(),
                };
            }

            if (changes.Count != 0)
                changed.Add(new JsonObject { ["element_id"] = key, ["changes"] = changes });
        }

        return new JsonObject
        {
            ["status"] = "PASS",
            ["before"] = beforeName,
            ["after"] = afterName,
            ["fields"] = JsonSerializer.SerializeToNode(fields),
            ["added"] = added,
            ["removed"] = removed,
            ["changed"] = changed,
            ["evidence_refs"] = new JsonArray(new JsonObject
            {
                ["kind"] = "ui_diff",
                ["ref"] = "ui_diff:" + beforeName + "->" + afterName,
                ["summary"] = $"added={added.Count} removed={removed.Count} changed={changed.Count}",
            }),
        };
    }

    /// <summary>Released <c>_by_id</c>: only a nonempty reported id forms a record, and a repeat keeps the last.</summary>
    private static Dictionary<string, JsonObject> ById(JsonNode? elements)
    {
        var result = new Dictionary<string, JsonObject>(StringComparer.Ordinal);
        if (elements is not JsonArray array)
            return result;
        foreach (var element in array)
        {
            if (element is not JsonObject record || Text(record, "element_id") is not { Length: > 0 } elementId)
                continue;
            result[elementId] = record;
        }

        return result;
    }

    private static JsonObject Project(JsonObject element, string[] fields)
    {
        var projected = new JsonObject { ["element_id"] = Text(element, "element_id") ?? "unknown" };
        foreach (var field in fields)
            if (element.TryGetPropertyValue(field, out var value))
                projected[field] = value?.DeepClone();
        return projected;
    }

    private static IEnumerable<string> Ordered(IEnumerable<string> keys) => keys.OrderBy(static key => key, LegacyQueryProjection.EvidenceOrder);

    private static string? Text(JsonObject value, string name) =>
        value[name] is JsonValue field && field.TryGetValue<string>(out var text) ? text : null;


}

/// <summary>Names live for the owner scope. Bytes past its managed payload budget use private,
/// unnamed OS-backed pages; no snapshot is evicted and no named capture file is created.</summary>
internal sealed class LegacyUiSnapshotStore : IDisposable
{
    internal const int ResidentPayloadBudget = 16 * 1024 * 1024;
    internal const int MappedPayloadBudget = 48 * 1024 * 1024;
    private const int ChunkBytes = 1024 * 1024;
    private readonly Dictionary<string, Entry> _snapshots = new(StringComparer.Ordinal);
    private readonly List<MemoryMappedFile> _chunks = [];
    private int _residentRemaining;
    private int _mappedRemaining;
    private int _chunkOffset;
    private int _chunkCapacity;
    private bool _retired;

    private readonly record struct Entry(byte[]? Bytes, MemoryMappedFile? Chunk, int Offset, int Length);

    internal LegacyUiSnapshotStore(int residentBudget = ResidentPayloadBudget, int mappedBudget = MappedPayloadBudget)
    {
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(residentBudget);
        ArgumentOutOfRangeException.ThrowIfNegative(mappedBudget);
        _residentRemaining = residentBudget;
        _mappedRemaining = mappedBudget;
    }

    internal bool Contains(string name)
    {
        lock (_snapshots) return _snapshots.ContainsKey(name);
    }

    internal string[] Names()
    {
        lock (_snapshots) return [.. _snapshots.Keys.OrderBy(static name => name, LegacyQueryProjection.EvidenceOrder)];
    }

    internal JsonObject? Get(string name)
    {
        lock (_snapshots)
        {
            if (!_snapshots.TryGetValue(name, out var entry)) return null;
            if (entry.Bytes is { } bytes) return JsonNode.Parse(bytes)!.AsObject();
            using var view = entry.Chunk!.CreateViewStream(entry.Offset, entry.Length, MemoryMappedFileAccess.Read);
            return JsonNode.Parse(view)!.AsObject();
        }
    }

    // The caller transfers the serialized capture from an already admitted UI observation.
    internal LegacyUiSnapshotSave Save(string name, byte[] bytes, Func<bool> isCurrent)
    {
        lock (_snapshots)
        {
            if (_retired || !isCurrent()) return LegacyUiSnapshotSave.Retired;
            if (_snapshots.ContainsKey(name)) return LegacyUiSnapshotSave.Duplicate;
            if (bytes.Length > _residentRemaining) return SaveMapped(name, bytes, isCurrent);

            _snapshots.Add(name, new(bytes, null, 0, bytes.Length));
            _residentRemaining -= bytes.Length;
            return LegacyUiSnapshotSave.Saved;
        }
    }

    private LegacyUiSnapshotSave SaveMapped(string name, byte[] bytes, Func<bool> isCurrent)
    {
        MemoryMappedFile? pending = null;
        var capacity = 0;
        var offset = _chunkOffset;
        if (_chunks.Count == 0 || bytes.Length > _chunkCapacity - offset)
        {
            var pageSize = Environment.SystemPageSize;
            var minimum = ((long)bytes.Length + pageSize - 1) / pageSize * pageSize;
            if (minimum > _mappedRemaining) return LegacyUiSnapshotSave.CapacityExceeded;
            capacity = Math.Max(Math.Min(ChunkBytes, _mappedRemaining), (int)minimum);
            pending = MemoryMappedFile.CreateNew(null, capacity, MemoryMappedFileAccess.ReadWrite);
            offset = 0;
        }

        try
        {
            var chunk = pending ?? _chunks[^1];
            using (var view = chunk.CreateViewStream(offset, bytes.Length, MemoryMappedFileAccess.Write))
                view.Write(bytes);
            if (!isCurrent()) return LegacyUiSnapshotSave.Retired;
            if (pending is not null)
            {
                _chunks.Add(pending);
                pending = null;
                _mappedRemaining -= capacity;
                _chunkCapacity = capacity;
                _chunkOffset = 0;
            }
            _snapshots.Add(name, new(null, chunk, offset, bytes.Length));
            _chunkOffset = offset + bytes.Length;
            return LegacyUiSnapshotSave.Saved;
        }
        finally { pending?.Dispose(); }
    }

    public void Dispose()
    {
        lock (_snapshots)
        {
            _retired = true;
            _snapshots.Clear();
            foreach (var chunk in _chunks) chunk.Dispose();
            _chunks.Clear();
        }
    }
}

internal enum LegacyUiSnapshotSave { Saved, Duplicate, Retired, CapacityExceeded }
