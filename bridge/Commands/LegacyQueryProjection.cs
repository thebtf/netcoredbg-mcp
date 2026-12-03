using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class LegacyQueryProjection
{
    internal static readonly IComparer<string> EvidenceOrder = new CodePointOrder();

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

    private static readonly string[] Allowed = ["focus", "selection", "value", "text", "enabled", "visible", "window"];

    internal static JsonObject? InvalidFields(JsonObject arguments)
    {
        var invalid = Fields(arguments).Where(field => !Allowed.Contains(field, StringComparer.Ordinal))
            .OrderBy(field => field, EvidenceOrder).ToArray();
        return invalid.Length == 0 ? null : new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "unknown UI fields",
            ["invalid_fields"] = JsonSerializer.SerializeToNode(invalid),
            ["allowed_fields"] = JsonSerializer.SerializeToNode(Allowed),
        };
    }

    internal static JsonObject Project(JsonObject rawResult, JsonObject arguments)
    {
        if (InvalidFields(arguments) is { } invalid) return invalid;
        if (rawResult["unsupported"]?.GetValue<bool>() == true || rawResult["status"]?.GetValue<string>() is "BLOCKED" or "UNSUPPORTED")
        {
            var blocked = rawResult.DeepClone().AsObject();
            blocked["status"] = "BLOCKED";
            blocked["elements"] = new JsonArray();
            return blocked;
        }
        var fields = Fields(arguments);
        var raw = (rawResult["elements"] as JsonArray)?.OfType<JsonObject>().ToArray() ?? [];
        var limit = Math.Clamp(arguments["max_results"]?.GetValue<int>() ?? 20, 1, 20);
        var output = new JsonArray();
        foreach (var element in raw.Take(limit))
        {
            var projected = new JsonObject { ["element_id"] = FirstText(element, ["element_id", "automation_id", "automationId", "name"]) ?? "element" };
            foreach (var field in fields)
                if (element.TryGetPropertyValue(field, out var value)) projected[field] = value?.DeepClone();
            output.Add(projected);
        }
        var count = rawResult["element_count"] is JsonValue total && total.TryGetValue<int>(out var reported) && reported >= output.Count ? reported : raw.Length;
        var subject = FirstText(arguments, ["automation_id", "name", "control_type", "xpath"]) ?? "root";
        return new JsonObject
        {
            ["status"] = rawResult["status"]?.GetValue<string>() ?? "PASS",
            ["fields"] = JsonSerializer.SerializeToNode(fields),
            ["elements"] = output,
            ["element_count"] = count,
            ["returned_count"] = output.Count,
            ["omitted_count"] = count - output.Count,
            ["evidence_refs"] = new JsonArray(new JsonObject
            {
                ["kind"] = "ui_query",
                ["ref"] = "ui_query:" + subject,
                ["summary"] = $"returned={output.Count} omitted={count - output.Count} fields={string.Join(',', fields)}",
            }),
        };
    }

    private static string[] Fields(JsonObject arguments) => arguments["fields"] is JsonArray fields
        ? fields.Select(field => field?.GetValue<string>() ?? throw new JsonException("Expected a string UI field.")).ToArray()
        : throw new JsonException("Expected an array of UI fields.");

    private static string? FirstText(JsonObject element, string[] keys)
    {
        foreach (var key in keys)
            if (element[key] is JsonValue value && value.TryGetValue<string>(out var text) && text.Length != 0) return text;
        return null;
    }
}
