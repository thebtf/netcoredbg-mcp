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
    /// <summary>Released <c>sorted()</c> order over strings: code points, not UTF-16 code units.</summary>
    internal static readonly IComparer<string> EvidenceOrder = new CodePointOrder();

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

    private static IEnumerable<string> Ordered(IEnumerable<string> keys) => keys.OrderBy(static key => key, EvidenceOrder);

    private static string? Text(JsonObject value, string name) =>
        value[name] is JsonValue field && field.TryGetValue<string>(out var text) ? text : null;

    private sealed class CodePointOrder : IComparer<string>
    {
        public int Compare(string? left, string? right)
        {
            if (ReferenceEquals(left, right))
                return 0;
            if (left is null)
                return -1;
            if (right is null)
                return 1;
            using var leftRunes = left.EnumerateRunes().GetEnumerator();
            using var rightRunes = right.EnumerateRunes().GetEnumerator();
            while (true)
            {
                var hasLeft = leftRunes.MoveNext();
                var hasRight = rightRunes.MoveNext();
                if (!hasLeft || !hasRight)
                    return hasLeft ? 1 : hasRight ? -1 : 0;
                var comparison = leftRunes.Current.Value.CompareTo(rightRunes.Current.Value);
                if (comparison != 0)
                    return comparison;
            }
        }
    }
}

/// <summary>
/// Session-scoped, bounded snapshot storage. Every value enters and leaves as a copy,
/// so a caller cannot reach retained evidence and change a later diff.
/// </summary>
internal sealed class LegacyUiSnapshotStore
{
    private readonly Dictionary<string, JsonObject> _snapshots = new(StringComparer.Ordinal);
    private readonly Queue<string> _order = new();

    internal bool Contains(string name)
    {
        lock (_snapshots)
            return _snapshots.ContainsKey(name);
    }

    /// <summary>Released <c>names()</c>: sorted, so a refusal lists them in one order.</summary>
    internal string[] Names()
    {
        lock (_snapshots)
            return [.. _snapshots.Keys.OrderBy(static name => name, LegacyUiSnapshotProjection.EvidenceOrder)];
    }

    internal JsonObject? Get(string name)
    {
        lock (_snapshots)
            return _snapshots.TryGetValue(name, out var snapshot) ? snapshot.DeepClone().AsObject() : null;
    }

    /// <summary>Stores one named capture; an existing name is never replaced.</summary>
    internal bool TrySave(JsonObject snapshot, int maximum)
    {
        if (snapshot["snapshot"] is not JsonValue value || !value.TryGetValue<string>(out var name))
            return false;
        lock (_snapshots)
        {
            if (_snapshots.ContainsKey(name))
                return false;
            while (_snapshots.Count >= maximum && _order.Count != 0)
                _snapshots.Remove(_order.Dequeue());
            _snapshots[name] = snapshot.DeepClone().AsObject();
            _order.Enqueue(name);
            return true;
        }
    }
}
