using System.Text.Json.Nodes;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeUiAction;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacySmokeUiProbe
{
    internal static bool Supports(string? kind) => kind is "ui.property" or "ui.text" or "ui.grid" or "ui.grid.viewport";

    internal sealed record Viewport(JsonNode Recipient, JsonObject Snapshot);

    internal static async Task<JsonObject> ObserveAsync(JsonObject probe, LegacySmokeUiBinding? binding, bool after,
        Dictionary<(string Path, string? Source), Viewport> viewports, (string Path, string? Source) key, CancellationToken token)
    {
        var kind = Text(probe["kind"])!;
        var property = kind == "ui.property" ? PropertyName(probe) : null;
        var result = new JsonObject
        {
            ["kind"] = kind, ["name"] = Text(probe["name"]) is { Length: > 0 } name ? name : property ?? kind,
            ["status"] = "BLOCKED", ["value"] = null,
        };
        JsonObject Finish(string status, string? reason = null)
        {
            result["status"] = status;
            if (reason is not null) result["reason"] = reason;
            return result;
        }
        if (SelectorFrom(probe["selector"]) is not { Count: > 0 } selector) return Finish("BLOCKED", "invalid selector");
        if (binding is null) return Finish("BLOCKED", "owned native UI observation service is unavailable");
        var textAction = kind == "ui.text" ? Text(probe["action"]) switch
        { "get_state" => "get_state", "read" => "read", "assert_selection" => "assert_selection", _ => "assert" } : null;
        var selection = probe["selection"] as JsonObject;
        long? start = null, end = null;
        if (textAction == "assert_selection")
        {
            start = Integer(selection is null ? probe["selection_start"] : selection["start"]);
            end = Integer(selection is null ? probe["selection_end"] : selection["end"]);
            if (start is null || end is null) return Finish("FAIL", "selection.start and selection.end are required");
        }
        var command = kind switch
        {
            "ui.property" => LegacySmokeUiCommand.Property,
            "ui.text" when textAction is "get_state" or "assert_selection" => LegacySmokeUiCommand.TextState,
            "ui.text" => LegacySmokeUiCommand.TextRead,
            _ => LegacySmokeUiCommand.Grid,
        };
        var arguments = kind switch
        {
            "ui.property" when property is not null => Property(selector, property),
            "ui.grid" => Grid("snapshot", selector, probe),
            "ui.grid.viewport" => Grid("viewport", selector, probe),
            _ => selector,
        };
        var expectedRows = probe["rows"] as JsonArray;
        if (kind == "ui.grid" && expectedRows is { Count: > 0 } && arguments["columns"] is not JsonArray { Count: > 0 })
            arguments["columns"] = new JsonArray(expectedRows.OfType<JsonObject>().SelectMany(row =>
                (row["contains"] as JsonObject)?.Select(cell => cell.Key) ?? []).Distinct(StringComparer.Ordinal)
                .Select(column => (JsonNode?)JsonValue.Create(column)).ToArray());
        if (kind == "ui.grid.viewport")
        {
            arguments["smoke_viewport"] = true;
            arguments["phase"] = after ? "after" : "before";
            arguments["probe_name"] = result["name"]!.DeepClone();
            if (probe["expect"] is JsonObject viewportRequirements && viewportRequirements.Any(pair => pair.Key.StartsWith("selected_", StringComparison.Ordinal)))
                arguments["expect"] = new JsonObject { ["selected_payload_preserved"] = true };
        }
        if (kind == "ui.property" && property is null) return Finish("BLOCKED", "property is required");
        var reply = await binding((dispatch, ct) => dispatch(command, arguments, ct), token).ConfigureAwait(false);
        if (reply.Delivery == LegacySmokeUiDelivery.Unknown)
        {
            result["outcome_unknown"] = true;
            return Finish("IMPASSE", reply.Reason);
        }
        if (command == LegacySmokeUiCommand.Property && reply.Delivery == LegacySmokeUiDelivery.Refused &&
            reply.Reason == "selector not found" && (bool?)reply.Data?["found"] == false)
            reply = LegacySmokeUiReply.Completed(new JsonObject { ["value"] = null });
        var status = Status(reply);
        if (status != "PASS" || reply.Data is not { } data)
        {
            return Finish(status == "PASS" ? "BLOCKED" : status, reply.Reason ?? Text(reply.Data?["reason"]) ?? "UI observation unavailable");
        }
        if (kind == "ui.grid.viewport")
        {
            if (data["snapshot"] is not JsonObject snapshot || reply.Recipient is null)
                return Finish("BLOCKED", "owned Grid viewport identity or snapshot unavailable");
            snapshot = snapshot.DeepClone().AsObject();
            FilterRows(snapshot, probe["rows"] as JsonObject);
            result["value"] = snapshot;
            if (!after)
            {
                viewports[key] = new(reply.Recipient, snapshot);
                return Finish("PASS");
            }
            var expected = probe["expect"] as JsonObject;
            if (!viewports.TryGetValue(key, out var before))
                return expected is { Count: > 0 } ? Finish("BLOCKED", "before snapshot unavailable") : Finish("PASS");
            if (!JsonNode.DeepEquals(before.Recipient, reply.Recipient)) return Finish("BLOCKED", "the original Grid viewport recipient changed");
            var comparison = Compare(before.Snapshot, snapshot);
            result["comparison"] = comparison;
            if (expected is not { Count: > 0 }) return Finish("PASS");
            result["expected"] = expected.DeepClone();
            if (expected.Any(pair => comparison.ContainsKey(pair.Key) && comparison[pair.Key] is null && pair.Value is not null))
                return Finish("BLOCKED", "requested Grid viewport evidence unavailable");
            return expected.All(pair => comparison.ContainsKey(pair.Key) && Equal(comparison[pair.Key], pair.Value))
                ? Finish("PASS") : Finish("FAIL", "grid viewport expectation failed");
        }
        if (kind == "ui.grid")
        {
            var snapshot = (data["snapshot"] as JsonObject ?? data).DeepClone().AsObject();
            if (expectedRows is not { Count: > 0 }) FilterRows(snapshot, probe["row_window"] as JsonObject);
            if (snapshot["visible_rows"] is not JsonArray rows) return Finish("BLOCKED", "visible row evidence unavailable");
            result["value"] = rows.DeepClone();
            if (expectedRows is not { Count: > 0 }) return Finish("PASS");
            result["expected"] = expectedRows.DeepClone();
            foreach (var assertion in expectedRows)
            {
                if (assertion is not JsonObject row || Integer(row["index"]) is not { } index || row["contains"] is not JsonObject cells)
                    return Finish("FAIL", "row assertions require index and contains");
                var actual = rows.OfType<JsonObject>().FirstOrDefault(item => Integer(item["index"]) == index)?["cells"] as JsonObject;
                if (actual is null || cells.Any(cell => !actual.ContainsKey(cell.Key) ||
                    !Equal(actual[cell.Key], cell.Value)))
                    return Finish("FAIL", "grid assertion failed");
            }
            return Finish("PASS");
        }
        if (start is { } from && end is { } to)
        {
            var assertion = FlaUIBridge.Commands.NativeTextObservation.AssertSelection(data, from, to);
            foreach (var field in new[] { "matched", "expected_selection", "actual_selection" })
                if (assertion.ContainsKey(field)) result[field] = assertion[field]?.DeepClone();
            result["value"] = assertion["matched"]?.DeepClone();
            return Finish(Text(assertion["status"])!, Text(assertion["reason"]));
        }
        var value = command == LegacySmokeUiCommand.Property ? data["value"] : data["text"] ?? data["value"];
        foreach (var field in new[] { "selection", "caret_index", "focus_within", "enabled", "visible", "source" })
            if (data.ContainsKey(field)) result[field] = data[field]?.DeepClone();
        if (textAction == "assert")
        {
            if (Text(value) is not { } text) return Finish("FAIL", "text evidence unavailable");
            if ((!probe.ContainsKey("must_exist") || LegacyRuntimeSmokeV2.Truth(probe["must_exist"])) && text.Length == 0)
                return Finish("FAIL", "text target did not exist or had no text");
            if (probe["contains"] is { } required && !text.Contains(LegacyRuntimeSmokeV2.PyString(required), StringComparison.Ordinal) ||
                probe["equals"] is { } equal && text != LegacyRuntimeSmokeV2.PyString(equal)) return Finish("FAIL", "text assertion failed");
        }
        result["value"] = value?.DeepClone();
        if (probe.TryGetPropertyValue("expected", out var expectation))
        {
            result["expected"] = expectation?.DeepClone();
            if (after && !Equal(value, expectation)) return Finish("FAIL", "expected value did not match");
        }
        return Finish("PASS");
    }

    private static JsonObject Compare(JsonObject before, JsonObject after)
    {
        var oldFirst = Integer(before["first_visible_index"]);
        var newFirst = Integer(after["first_visible_index"]);
        var oldLast = Integer(before["last_visible_index"]);
        var newLast = Integer(after["last_visible_index"]);
        bool? firstChanged = oldFirst.HasValue && newFirst.HasValue ? oldFirst != newFirst : null;
        bool? lastChanged = oldLast.HasValue && newLast.HasValue ? oldLast != newLast : null;
        var displacement = (newFirst - oldFirst) is { } first && first != 0 ? first : newLast - oldLast;
        var oldVisible = Identities(before["visible_rows"]);
        var newVisible = Identities(after["visible_rows"]);
        var oldSelected = Identities(before["selected_rows"]);
        var newSelected = Identities(after["selected_rows"]);
        var duplicates = Duplicates(oldSelected).Concat(Duplicates(newSelected)).Distinct(StringComparer.Ordinal).ToArray();
        var lost = Difference(oldSelected, newSelected);
        var unexpected = Difference(newSelected, oldSelected);
        var oldCount = Integer(before["row_count"]);
        var newCount = Integer(after["row_count"]);
        return new JsonObject
        {
            ["first_visible_index_changed"] = firstChanged, ["last_visible_index_changed"] = lastChanged,
            ["viewport_moved"] = firstChanged == true || lastChanged == true ? true : firstChanged.HasValue || lastChanged.HasValue ? false : null,
            ["direction"] = displacement is null ? null : displacement > 0 ? "down" : displacement < 0 ? "up" : "unchanged",
            ["before_order"] = Strings(oldVisible), ["after_order"] = Strings(newVisible),
            ["identity_order_preserved"] = oldVisible is { Length: > 0 } && newVisible is { Length: > 0 } ? oldVisible.SequenceEqual(newVisible) : null,
            ["selected_before"] = Strings(oldSelected), ["selected_after"] = Strings(newSelected),
            ["selected_duplicate_identities"] = Strings(duplicates), ["selected_lost_identities"] = Strings(lost),
            ["selected_unexpected_identities"] = Strings(unexpected),
            ["selected_payload_preserved"] = oldSelected is { Length: > 0 } && newSelected is { Length: > 0 }
                ? duplicates.Length == 0 && lost is { Length: 0 } && unexpected is { Length: 0 } : null,
            ["before_row_count"] = oldCount, ["after_row_count"] = newCount,
            ["row_count_preserved"] = oldCount.HasValue && newCount.HasValue ? oldCount == newCount : null,
        };
    }

    private static string[]? Identities(JsonNode? node)
    {
        if (node is not JsonArray rows) return null;
        var ids = new string[rows.Count];
        for (var i = 0; i < ids.Length; i++)
        {
            if (rows[i] is not JsonObject row || row["identity"] is not { } identity) return null;
            ids[i] = LegacyRuntimeSmokeV2.PyString(identity);
        }
        return ids;
    }
    private static JsonArray? Strings(string[]? values) => values is null ? null : new JsonArray(values.Select(value => (JsonNode?)JsonValue.Create(value)).ToArray());
    private static IEnumerable<string> Duplicates(string[]? values)
    {
        var seen = new HashSet<string>(StringComparer.Ordinal);
        return (values ?? []).Where(value => !seen.Add(value));
    }
    private static string[]? Difference(string[]? left, string[]? right)
    {
        if (left is null || right is null) return null;
        var remaining = right.ToList();
        return left.Where(value => !remaining.Remove(value)).ToArray();
    }
}
