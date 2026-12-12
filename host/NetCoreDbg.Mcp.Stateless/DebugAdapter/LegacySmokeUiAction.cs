using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal enum LegacySmokeUiCommand { Find, Focus, Invoke, Click, RightClick, DoubleClick, Hover, Drag, Keys, Property, TextRead, TextState, Grid,
    LegacySetFocus, FocusAssert, FocusedKeys, ListInvoke, ListToggle, InvokeFallback, LegacyGrid, LegacyProperty }
internal enum LegacySmokeUiDelivery { Refused, Completed, Unknown }

internal readonly record struct LegacySmokeUiReply(LegacySmokeUiDelivery Delivery, JsonObject? Data = null, string? Reason = null,
    JsonNode? Recipient = null)
{
    internal bool CanFallback { get; init; }
    internal static LegacySmokeUiReply Refused(string reason, JsonObject? data = null) => new(LegacySmokeUiDelivery.Refused, data, reason);
    internal static LegacySmokeUiReply Completed(JsonObject data, JsonNode? recipient = null) => new(LegacySmokeUiDelivery.Completed, data, Recipient: recipient);
    internal static LegacySmokeUiReply Unknown(string reason, JsonObject? data = null) => new(LegacySmokeUiDelivery.Unknown, data, reason);
}

internal delegate Task<LegacySmokeUiReply> LegacySmokeUiDispatch(LegacySmokeUiCommand command, JsonObject arguments,
    CancellationToken token, LegacySmokeDragPlan? drag = null);
internal delegate Task<LegacySmokeUiReply> LegacySmokeUiWork(LegacySmokeUiDispatch dispatch, CancellationToken token);
internal delegate Task<LegacySmokeUiReply> LegacySmokeUiBinding(LegacySmokeUiWork work, CancellationToken token);

internal abstract record LegacySmokeAction(bool NoGlobalInput);
internal sealed record LegacySmokeNoop(bool Protected) : LegacySmokeAction(Protected);
internal sealed record LegacySmokeWait(System.Numerics.BigInteger Milliseconds, bool Protected) : LegacySmokeAction(Protected);
internal sealed record LegacySmokeInvalidWait(JsonNode? Requested, bool Protected) : LegacySmokeAction(Protected);
internal sealed record LegacySmokeUnavailableAction(string Kind, bool Protected) : LegacySmokeAction(Protected)
{
    internal string Reason { get; init; } = "owned native action is not available";
}
internal sealed record LegacySmokeUiAction(string Route, JsonObject Selector, LegacySmokeUiAction.Operation Action, bool Protected) : LegacySmokeAction(Protected)
{
    internal abstract record Operation;
    private sealed record Single(LegacySmokeUiCommand Command, JsonObject Arguments, JsonObject? Rows = null) : Operation;
    private sealed record Target(bool Visible, bool Enabled, bool Focus) : Operation;
    private sealed record Drag(LegacySmokeDragPlan Plan) : Operation;
    private sealed record VerifiedClick(LegacySmokeUiCommand Command, JsonObject Property, JsonNode? Expected) : Operation;
    private sealed record Keyboard(string Keys, string? Replacement) : Operation;

    internal string Classification => Action switch
    {
        Single { Command: LegacySmokeUiCommand.Invoke or LegacySmokeUiCommand.Click } => "APP_DISPATCH_SAFE",
        Target { Focus: false } => "BACKGROUND_SAFE",
        Single { Command: LegacySmokeUiCommand.Grid, Arguments: var args } when !NativeUiGridContract.IsGesture(Text(args["action"])) => "BACKGROUND_SAFE",
        _ => "REQUIRES_GLOBAL_INPUT",
    };

    internal static LegacySmokeAction Prepare(string kind, JsonObject input, bool noGlobalInput)
    {
        if (kind == "ui.drag") return LegacySmokeDragPlan.TryParse(input, out var drag, out var error)
            ? new LegacySmokeUiAction("drag", new JsonObject(), new Drag(drag), noGlobalInput)
            : new LegacySmokeUnavailableAction(kind, noGlobalInput) { Reason = error ?? "invalid drag action" };
        var selector = SelectorFrom(input["selector"]);
        if (selector is null || kind == "ui.text.type_replace_selection" && input["selector"] is not JsonObject)
            return new LegacySmokeUnavailableAction(kind, noGlobalInput) { Reason = "invalid selector payload" };
        var route = kind[3..].Replace('.', '_');
        string? refusal = null;
        Operation? operation = kind switch
        {
            "ui.invoke" => new Single(LegacySmokeUiCommand.Invoke, selector),
            "ui.click" => new Single(noGlobalInput ? LegacySmokeUiCommand.Invoke : LegacySmokeUiCommand.Click, selector),
            "ui.hover" => Hover(input, selector),
            "ui.input.ensure_target" => Requirements(input["require"]),
            "ui.click_verified" => Postcondition(input, selector, LegacySmokeUiCommand.Click),
            "ui.right_click_verified" => Postcondition(input, selector, LegacySmokeUiCommand.RightClick),
            "ui.double_click_verified" => Postcondition(input, selector, LegacySmokeUiCommand.DoubleClick),
            "ui.key_sequence" => new Keyboard(Keys(input["keys"]), null),
            "ui.text.type_replace_selection" when Text(input["text"]) is { } text => new Keyboard(ReplacementKeys(text), text),
            "ui.grid.select" => GridSelection(input, selector, out refusal),
            "ui.grid.get_state" or "ui.grid.assert_range" or "ui.grid.ensure_visible" or "ui.grid.select_row" or
                "ui.grid.click_row" or "ui.grid.right_click_row" or "ui.grid.double_click_row" => GridOperation(kind[8..], input, selector),
            _ => null,
        };
        if (operation is null) return new LegacySmokeUnavailableAction(kind, noGlobalInput) { Reason = refusal ?? "invalid action arguments" };
        return new LegacySmokeUiAction(kind switch
        {
            "ui.input.ensure_target" => "ensure_target", "ui.text.type_replace_selection" => "text_type_replace_selection", _ => route,
        }, selector, operation, noGlobalInput);
    }

    internal async Task<JsonObject> ExecuteAsync(LegacySmokeUiBinding? bind, CancellationToken token,
        LegacySmokeMediaReceipt? receipt = null, LegacySmokeMediaTransition? media = null)
    {
        var started = Stopwatch.GetTimestamp();
        var classification = Classification;
        var reply = NoGlobalInput && classification == "REQUIRES_GLOBAL_INPUT"
            ? LegacySmokeUiReply.Refused("action requires global input")
            : Selector.Count == 0 && Action is not Drag ? LegacySmokeUiReply.Refused("invalid selector")
            : bind is null ? LegacySmokeUiReply.Refused("owned native UI service is unavailable")
            : await bind(media is null ? ExecuteBoundAsync : receipt is null ? DispatchWithTraceAsync :
                (dispatch, ct) => receipt.ObserveAsync(dispatch, ExecuteBoundAsync, media, ct), token).ConfigureAwait(false);

        async Task<LegacySmokeUiReply> DispatchWithTraceAsync(LegacySmokeUiDispatch dispatch, CancellationToken ct)
        {
            await media!.MarkBeforeDispatchAsync(ct).ConfigureAwait(false);
            return await ExecuteBoundAsync(dispatch, ct).ConfigureAwait(false);
        }
        var result = new JsonObject
        {
            ["status"] = Status(reply), ["route"] = Route, ["delivery"] = reply.Delivery.ToString(),
            ["selector"] = Selector.DeepClone(), ["duration_ms"] = (long)Stopwatch.GetElapsedTime(started).TotalMilliseconds,
        };
        if (reply.Reason is not null) result["reason"] = reply.Reason;
        if (reply.Data is { } data)
        {
            foreach (var key in Action is Drag ? new[] { "source", "path", "drop", "modifiers", "cancel", "identity", "route_evidence", "ensure_visible",
                "ensure_visible_result", "drop_ensure_visible_result", "selected_payload", "dispatch_outcome", "cleanup", "replayable", "no_op" }
                : new[] { "target", "postcondition", "verified", "keys", "selection_keys", "input_keys", "precondition", "text", "expected", "actual", "indices", "row_identities", "columns", "rows", "identity" })
                if (data.ContainsKey(key)) result[key] = data[key]?.DeepClone();
            result["result"] = data;
        }
        if (reply.Delivery == LegacySmokeUiDelivery.Unknown) result["outcome_unknown"] = true;
        if (NoGlobalInput)
        {
            result["input_policy"] = new JsonObject { ["no_global_input"] = true };
            result["operator_isolated"] = true;
            result["input_classification"] = classification;
            result["physical_fallback_attempted"] = false;
        }
        return result;
    }

    internal async Task<LegacySmokeUiReply> ExecuteBoundAsync(LegacySmokeUiDispatch dispatch, CancellationToken token)
    {
        switch (Action)
        {
            case Single single:
                var result = await dispatch(single.Command, single.Arguments, token).ConfigureAwait(false);
                if (single.Rows is not null && result.Data is { } grid) FilterRows(grid, single.Rows);
                if (Text(single.Arguments["action"]) == NativeUiGridContract.SelectSet && result.Data is { } selected)
                    foreach (string field in new[] { "indices", "row_identities", "columns", "rows", "identity" })
                        if (single.Arguments[field] is { } value) selected[field] = value.DeepClone();
                return result;
            case Drag drag:
                return await dispatch(LegacySmokeUiCommand.Drag, Selector, token, drag.Plan).ConfigureAwait(false);
            case Target required:
                return await EnsureTargetAsync(required, dispatch, token).ConfigureAwait(false);
            case VerifiedClick click:
                var target = await EnsureTargetAsync(new(true, true, true), dispatch, token).ConfigureAwait(false);
                if (Status(target) != "PASS") return target;
                var activation = await dispatch(click.Command, Selector, token).ConfigureAwait(false);
                if (Status(activation) != "PASS") return AfterCompletedStep(activation, new JsonObject
                {
                    ["target"] = target.Data?["target"]?.DeepClone(), ["click_result"] = activation.Data,
                });
                var readback = await dispatch(LegacySmokeUiCommand.Property, click.Property, token).ConfigureAwait(false);
                var actual = readback.Data?["value"];
                var matched = Status(readback) == "PASS" && Equal(actual, click.Expected);
                var evidence = new JsonObject
                {
                    ["status"] = matched ? "PASS" : Status(readback) == "PASS" ? "FAIL" : Status(readback),
                    ["target"] = target.Data?["target"]?.DeepClone(), ["click_result"] = activation.Data,
                    ["postcondition"] = new JsonObject
                    {
                        ["op"] = "ui.get_property", ["property"] = click.Property["property"]?.DeepClone(),
                        ["selector"] = new JsonObject(click.Property.Where(pair => pair.Key != "property")
                            .Select(pair => KeyValuePair.Create(pair.Key, pair.Value?.DeepClone()))),
                        ["expected"] = click.Expected?.DeepClone(), ["actual"] = actual?.DeepClone(),
                        ["verified"] = matched, ["result"] = readback.Data,
                    },
                };
                return new(LegacySmokeUiDelivery.Completed, evidence,
                    matched ? null : readback.Reason ?? "click postcondition mismatch");
            case Keyboard keyboard:
                return await ExecuteKeyboardAsync(keyboard, dispatch, token).ConfigureAwait(false);
            default:
                throw new InvalidOperationException("Unknown prepared UI smoke action.");
        }
    }

    private async Task<LegacySmokeUiReply> EnsureTargetAsync(Target required, LegacySmokeUiDispatch dispatch, CancellationToken token)
    {
        var lookup = await FindAsync(dispatch, 5, token).ConfigureAwait(false);
        if (Status(lookup) != "PASS") return lookup;
        var target = lookup.Data!;
        if (Flag(target["found"]) != true) return LegacySmokeUiReply.Refused("selector not found", target);
        if (required.Visible && Flag(target["visible"] ?? target["isVisible"]) != true ||
            required.Enabled && Flag(target["enabled"] ?? target["isEnabled"]) != true)
            return LegacySmokeUiReply.Refused("target does not meet visible or enabled requirements", target);
        if (required.Focus)
        {
            var focus = await dispatch(LegacySmokeUiCommand.Focus, Selector, token).ConfigureAwait(false);
            if (Status(focus) != "PASS") return focus;
            target["focus"] = focus.Data;
        }
        target["verified"] = true;
        return LegacySmokeUiReply.Completed(new JsonObject { ["target"] = target, ["verified"] = true });
    }

    private async Task<LegacySmokeUiReply> ExecuteKeyboardAsync(Keyboard keyboard, LegacySmokeUiDispatch dispatch, CancellationToken token)
    {
        var found = await FindAsync(dispatch, keyboard.Replacement is null ? 3 : 1, token).ConfigureAwait(false);
        if (Status(found) != "PASS") return found;
        if (keyboard.Replacement is not null && Flag(found.Data?["found"]) != true)
            return LegacySmokeUiReply.Refused("selector not found", found.Data);
        var focus = await dispatch(LegacySmokeUiCommand.Focus, Selector, token).ConfigureAwait(false);
        if (Status(focus) != "PASS") return focus;
        Task<LegacySmokeUiReply> Send(string keys) => dispatch(LegacySmokeUiCommand.Keys, new JsonObject
        {
            ["selector"] = Selector.DeepClone(), ["keys"] = keys, ["recipient"] = focus.Recipient?.DeepClone(),
        }, token);
        if (keyboard.Replacement is null)
        {
            var sent = await Send(keyboard.Keys).ConfigureAwait(false);
            return AfterCompletedStep(sent, new JsonObject { ["keys"] = keyboard.Keys, ["focus"] = focus.Data, ["keyboard_result"] = sent.Data });
        }

        var select = await Send("^a").ConfigureAwait(false);
        if (Status(select) != "PASS") return AfterCompletedStep(select, new JsonObject { ["focus"] = focus.Data, ["keyboard_result"] = select.Data });
        var receiver = Selector.DeepClone().AsObject();
        receiver["_smokeRuntimeId"] = focus.Recipient?.DeepClone();
        var state = await dispatch(LegacySmokeUiCommand.TextState, receiver, token).ConfigureAwait(false);
        var detail = new JsonObject { ["keys"] = "^a" + keyboard.Keys, ["selection_keys"] = "^a", ["input_keys"] = keyboard.Keys };
        if (Status(state) != "PASS") return new(LegacySmokeUiDelivery.Completed, Failed(detail, Status(state)), state.Reason);
        var precondition = SelectionProof(state.Data!);
        detail["precondition"] = precondition;
        if (Flag(precondition["selected"]) != true)
            return new(LegacySmokeUiDelivery.Completed, Failed(detail, "BLOCKED"), "select-all precondition failed");
        var replace = await Send(keyboard.Keys).ConfigureAwait(false);
        if (Status(replace) != "PASS")
        {
            detail["keyboard_result"] = replace.Data;
            return new(replace.Delivery == LegacySmokeUiDelivery.Unknown ? replace.Delivery : LegacySmokeUiDelivery.Completed,
                Failed(detail, Status(replace)), replace.Reason);
        }
        var read = await dispatch(LegacySmokeUiCommand.TextRead, receiver, token).ConfigureAwait(false);
        if (Status(read) != "PASS") return new(LegacySmokeUiDelivery.Completed, Failed(detail, Status(read)), read.Reason);
        string? actual = Text(read.Data?["text"] ?? read.Data?["value"]);
        detail["text_result"] = read.Data;
        detail["expected"] = keyboard.Replacement;
        detail["actual"] = actual;
        if (actual != keyboard.Replacement)
            return new(LegacySmokeUiDelivery.Completed, Failed(detail, "FAIL"), "post-read text mismatch");
        detail["text"] = actual;
        detail["verified"] = true;
        return LegacySmokeUiReply.Completed(detail);
    }

    private async Task<LegacySmokeUiReply> FindAsync(LegacySmokeUiDispatch dispatch, int attempts, CancellationToken token)
    {
        while (true)
        {
            var found = await dispatch(LegacySmokeUiCommand.Find, Selector, token).ConfigureAwait(false);
            if (--attempts == 0 || Status(found) != "PASS" || Flag(found.Data?["found"]) != false) return found;
            await Task.Delay(1200, token).ConfigureAwait(false);
        }
    }

    private static Single? Hover(JsonObject action, JsonObject selector)
    {
        var timeout = action.ContainsKey("timeout_ms") ? Integer(action["timeout_ms"]) : 5000;
        if (timeout is not (>= 1 and <= 30000)) return null;
        var request = selector.DeepClone().AsObject();
        request["timeout_ms"] = (int)timeout;
        return new(LegacySmokeUiCommand.Hover, request);
    }

    private static Target? Requirements(JsonNode? input)
    {
        if (input is null) return new(false, false, false);
        if (input is not JsonObject require || new[] { "visible", "enabled", "focus" }.Any(key => require.ContainsKey(key) && Flag(require[key]) is null)) return null;
        return new(Flag(require["visible"]) == true, Flag(require["enabled"]) == true, Flag(require["focus"]) == true);
    }

    private static VerifiedClick? Postcondition(JsonObject input, JsonObject selector, LegacySmokeUiCommand command)
    {
        if (input["postcondition"] is not JsonObject post || Text(post["op"]) != "ui.get_property" ||
            !post.TryGetPropertyValue("equals", out var expected) || PropertyName(post) is not { } property ||
            (post["selector"] is null ? selector : SelectorFrom(post["selector"])) is not { Count: > 0 } target) return null;
        return new(command, Property(target, property), expected);
    }

    private static Single? GridSelection(JsonObject input, JsonObject selector, out string? refusal)
    {
        refusal = null;
        JsonObject request;
        if (input.TryGetPropertyValue("row_identities", out var raw))
        {
            if (raw is not JsonArray { Count: > 0 } ids) return null;
            request = Grid(NativeUiGridContract.SelectSet, selector, input);
            var rows = new JsonArray();
            var seen = new HashSet<string>(StringComparer.Ordinal);
            foreach (var entry in ids)
            {
                string id = LegacyRuntimeSmokeV2.Truth(entry) ? LegacyRuntimeSmokeV2.PyString(entry).Trim() : "";
                if (id.Length == 0) return null;
                if (!seen.Add(id))
                {
                    refusal = "grid identity selection contains duplicate identities";
                    return null;
                }
                rows.Add(id);
            }
            request["row_identities"] = rows;
            if (input["rows"] is JsonObject window) request["rows"] = window.DeepClone();
        }
        else
        {
            if (input["indices"] is not JsonArray { Count: > 0 } indices) return null;
            request = Grid(NativeUiGridContract.SelectSet, selector, new JsonObject());
            var rows = new JsonArray();
            var seen = new HashSet<int>();
            foreach (var value in indices)
            {
                if (Integer(value, true) is not { } index || index is < 0 or > int.MaxValue) return null;
                if (seen.Add((int)index)) rows.Add((int)index);
            }
            request["indices"] = rows;
        }
        return new(LegacySmokeUiCommand.Grid, request);
    }

    private static Single? GridOperation(string action, JsonObject input, JsonObject selector)
    {
        var request = Grid(action, selector, input);
        if (action == "assert_range")
        {
            if (Integer(input["start_index"]) is not { } start || start is < 0 or > int.MaxValue ||
                Integer(input["end_index"]) is not { } end || end is < 0 or > int.MaxValue || end < start) return null;
            request["start_index"] = (int)start;
            request["end_index"] = (int)end;
        }
        else if (action != "get_state")
        {
            if (input["row"] is not JsonObject row) return null;
            if (row["index"] is not null)
            {
                if (Integer(row["index"]) is not { } index || index is < 0 or > int.MaxValue) return null;
                request["row_index"] = (int)index;
            }
            else if (Text(row["identity"] ?? row["key"])?.Trim() is { Length: > 0 } key) request["row_key"] = key;
            else return null;
            if (action != "ensure_visible" && Flag(input["ensure_visible"]) == true) request["ensure_visible"] = true;
            if (NativeUiGridContract.IsGesture(action) && input["column"] is { } column &&
                LegacyRuntimeSmokeV2.PyString(column).Trim() is { Length: > 0 } columnName) request["column"] = columnName;
            foreach (var key in new[] { "max_scrolls", "scroll_settle_ms" })
                if (input[key] is { } raw)
                {
                    if (Integer(raw) is not { } value) return null;
                    request[key] = (int)Math.Clamp(value, 0, key == "max_scrolls" ? NativeUiGridContract.MaximumScrolls : NativeUiGridContract.MaximumScrollSettleMs);
                }
        }
        return new(LegacySmokeUiCommand.Grid, request, action == "get_state" ? input["rows"] as JsonObject : null);
    }

    internal static JsonObject Grid(string action, JsonObject selector, JsonObject input)
    {
        var request = selector.DeepClone().AsObject();
        request["action"] = action;
        if (action is not ("assert_range" or "viewport") && input["columns"] is JsonArray columns)
            request["columns"] = new JsonArray(columns.Where(LegacyRuntimeSmokeV2.Truth)
                .Select(item => (JsonNode?)JsonValue.Create(LegacyRuntimeSmokeV2.PyString(item))).ToArray());
        if (action is not ("assert_range" or "snapshot") && input["identity"] is JsonObject identity)
        {
            var normalized = new JsonObject();
            if (LegacyRuntimeSmokeV2.Truth(identity["column"])) normalized["column"] = LegacyRuntimeSmokeV2.PyString(identity["column"]);
            if (identity["columns"] is JsonArray values)
                normalized["columns"] = new JsonArray(values.Where(LegacyRuntimeSmokeV2.Truth)
                    .Select(item => (JsonNode?)JsonValue.Create(LegacyRuntimeSmokeV2.PyString(item))).ToArray());
            else if (LegacyRuntimeSmokeV2.Truth(identity["columns"])) normalized["columns"] = LegacyRuntimeSmokeV2.PyString(identity["columns"]);
            request["identity"] = normalized;
        }
        return request;
    }

    internal static JsonObject? SelectorFrom(JsonNode? node)
    {
        var selector = new JsonObject();
        if (node is null) return selector;
        if (node is not JsonObject raw) return null;
        foreach (var (key, alias) in new (string, string?)[]
            { ("automation_id", "automationId"), ("name", null), ("control_type", "controlType"), ("root_id", "rootAutomationId"), ("xpath", null) })
        {
            var value = raw[key];
            if (!LegacyRuntimeSmokeV2.Truth(value) && alias is not null) value = raw[alias];
            if (value is null) continue;
            if (Text(value) is not { } criterion) return null;
            if (criterion.Length != 0) selector[key] = criterion;
        }
        return selector;
    }

    internal static string? PropertyName(JsonObject input) => Text(input["property"]) is { Length: > 0 } property
        ? property : Text(input["property_name"]) is { Length: > 0 } alias ? alias : null;

    internal static JsonObject Property(JsonObject selector, string property)
    {
        var request = selector.DeepClone().AsObject();
        request["property"] = property;
        return request;
    }

    internal static void FilterRows(JsonObject snapshot, JsonObject? window)
    {
        if (window is null || snapshot["visible_rows"] is not JsonArray rows) return;
        var start = Integer(window["start_index"]) ?? 0;
        var end = Integer(window["end_index"]) ?? int.MaxValue;
        for (var i = rows.Count - 1; i >= 0; i--)
            if (Integer(rows[i]?["index"]) is not { } index || index < start || index > end) rows.RemoveAt(i);
    }

    internal static JsonObject SelectionProof(JsonObject data)
    {
        var value = Text(data["text"] ?? data["value"]);
        var selection = data["selection"] as JsonObject;
        var start = Integer(selection?["start"] ?? selection?["selection_start"] ?? selection?["selectionStart"], true);
        var end = Integer(selection?["end"] ?? selection?["selection_end"] ?? selection?["selectionEnd"], true);
        var length = Integer(selection?["length"] ?? selection?["selection_length"] ?? selection?["selectionLength"], true);
        end ??= start + length;
        length ??= end - start;
        start ??= end - length;
        var selected = value is not null && Flag(data["focus_within"]) != false && Flag(selection?["supported"]) != false &&
            (selection?["range_count"] is null || Integer(selection["range_count"]) == 1) && start == 0 && end == value.Length && length == value.Length;
        return new JsonObject
        {
            ["selected"] = selected,
            ["expected"] = new JsonObject { ["selection_start"] = 0, ["selection_end"] = value?.Length, ["selection_length"] = value?.Length, ["text_length"] = value?.Length },
            ["actual"] = new JsonObject { ["selection_start"] = start, ["selection_end"] = end, ["selection_length"] = length, ["focus_within"] = data["focus_within"]?.DeepClone() },
        };
    }

    internal static long? Integer(JsonNode? node, bool decimalString = false)
    {
        if (Text(node) is { } text)
        {
            if (long.TryParse(text, NumberStyles.Integer, CultureInfo.InvariantCulture, out var parsed)) return parsed;
            if (decimalString && decimal.TryParse(text, NumberStyles.Float, CultureInfo.InvariantCulture, out var number) &&
                number is >= int.MinValue and <= int.MaxValue && decimal.Truncate(number) == number) return (long)number;
            return null;
        }
        return JsonIntegerInput.TryRead(node, out var value) ? value : null;
    }

    private static string Keys(JsonNode? raw) => raw is JsonArray array ? string.Concat(array.Select(LegacyRuntimeSmokeV2.PyString))
        : LegacyRuntimeSmokeV2.Truth(raw) ? LegacyRuntimeSmokeV2.PyString(raw) : "";
    private static string ReplacementKeys(string text) => text.Length == 0 ? "{BACKSPACE}" :
        string.Concat(text.Select(ch => "+^%{}()~".Contains(ch) ? "{" + ch + "}" : ch.ToString()));
    internal static string Status(LegacySmokeUiReply reply) => reply.Delivery switch
    {
        LegacySmokeUiDelivery.Refused => Text(reply.Data?["status"]) == "FAIL" ? "FAIL" : "BLOCKED",
        LegacySmokeUiDelivery.Unknown => "IMPASSE",
        _ => Text(reply.Data?["status"]) switch
        {
            null or "PASS" or "SUCCESS" or "OK" => "PASS",
            var status when status is "FAIL" or "IMPASSE" => status,
            _ => "BLOCKED",
        },
    };
    internal static string? Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;
    internal static bool? Flag(JsonNode? node) => node is JsonValue value && value.TryGetValue<bool>(out var flag) ? flag : null;
    internal static bool Equal(JsonNode? actual, JsonNode? expected) => JsonNode.DeepEquals(actual, expected);
    private static LegacySmokeUiReply AfterCompletedStep(LegacySmokeUiReply reply, JsonObject data) => new(
        reply.Delivery == LegacySmokeUiDelivery.Unknown ? LegacySmokeUiDelivery.Unknown : LegacySmokeUiDelivery.Completed,
        Failed(data, Status(reply)), reply.Reason);

    private static JsonObject Failed(JsonObject result, string status) { result["status"] = status; return result; }
}
