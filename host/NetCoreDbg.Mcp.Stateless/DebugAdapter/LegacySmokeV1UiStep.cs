using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeUiAction;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeUiCommand;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeV2;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal abstract record LegacySmokeV1UiStep(string Phase, string Name) : LegacySmokeV1Step(Phase, Name)
{
    private sealed record Local(string Phase, string Name, string? Refusal = null) : LegacySmokeV1UiStep(Phase, Name);
    private sealed record Bound(string Phase, string Name, LegacySmokeUiWork Work) : LegacySmokeV1UiStep(Phase, Name);
    private sealed record ProviderText(string Phase, JsonObject Input) : LegacySmokeV1UiStep(Phase, "ui.text.set_text");

    internal static bool Supports(string name) => name is "ui.ensure_connected" or "ui.disconnect" or "ui_key_sequence" or "ui_grid" or "ui.key_sequence" or
        "ui.grid.get_state" or "ui.grid.snapshot" or "ui.grid.viewport" or "ui.grid.ensure_visible" or "ui.grid.select_indices" or
        "ui.grid.select_identities" or "ui.grid.select_range" or "ui.grid.assert_range" or "ui.grid.select_row" or "ui.grid.click_row" or
        "ui.grid.right_click_row" or "ui.grid.double_click_row" or "ui.grid.assert_rows" or "ui.list.invoke_item" or
        "ui.list.toggle_item_child" or "ui.focus.assert" or "ui.text.assert" or "ui.text.read" or "ui.text.get_state" or
        "ui.text.assert_selection" or "ui.text.set_text" or "ui.get_property" or "ui.click" or "ui.right_click" or
        "ui.double_click" or "ui.find_element" or "ui.hover" or "ui.set_focus" or "ui.send_keys_focused" or "ui.invoke" or "ui.drag";

    internal static bool UsesUi(JsonObject step) => (Text(step["op"]) ?? Text(step["name"])) switch
    {
        null or "ui.text.set_text" => false,
        var name => name is "ui_key_sequence" or "ui_grid" || name.StartsWith("ui.", StringComparison.Ordinal),
    };

    internal static LegacySmokeV1UiStep Prepare(string phase, string name, JsonObject input)
    {
        if (name is "ui_key_sequence" or "ui_grid") return new Local(phase, name, "ui backend unsupported");
        if (name == "ui.key_sequence") return new Local(phase, name, "unsupported runtime smoke operation");
        if (name is "ui.ensure_connected" or "ui.disconnect") return new Local(phase, name);
        if (name == "ui.text.set_text") return new ProviderText(phase, input);
        if (name == "ui.drag") return Action(name, input);
        if (name == "ui.send_keys_focused")
        {
            var keys = Truth(input["keys"]) ? PyString(input["keys"]) : "";
            return Command(FocusedKeys, new JsonObject { ["keys"] = keys });
        }
        if (SelectorFrom(input["selector"]) is not { Count: > 0 } selector) return Refuse("invalid selector");
        switch (name)
        {
            case "ui.invoke":
                return new Bound(phase, name, (dispatch, token) => InvokeAsync(dispatch, selector, input["fallback_key_sequence"], token));
            case "ui.click":
                return new Bound(phase, name, async (dispatch, token) =>
                {
                    var reply = await dispatch(Invoke, selector, token).ConfigureAwait(false);
                    if (Status(reply) != "PASS") return reply;
                    if (Flag(reply.Data?["invoked"]) != true) return LegacySmokeUiReply.Refused("click activation evidence failed", reply.Data);
                    var data = reply.Data!;
                    var result = data.DeepClone().AsObject();
                    result["clicked"] = true;
                    result["result"] = data;
                    return LegacySmokeUiReply.Completed(result);
                });
            case "ui.right_click": return Command(RightClick, selector);
            case "ui.double_click": return Command(DoubleClick, selector);
            case "ui.find_element": return Command(Find, selector);
            case "ui.hover": return Action(name, input);
            case "ui.set_focus": return Command(LegacySetFocus, selector);
            case "ui.focus.assert": return Command(FocusAssert, selector);
            case "ui.get_property":
                var property = Text(input["property_name"]) is { Length: > 0 } alias ? alias : Text(input["property"]);
                if (string.IsNullOrEmpty(property)) return Refuse("property is required");
                return new Bound(phase, name, async (dispatch, token) =>
                {
                    var reply = await dispatch(LegacyProperty, LegacySmokeUiAction.Property(selector, property), token).ConfigureAwait(false);
                    if (Status(reply) == "PASS" && reply.Data is { } data) data["property"] = property;
                    return reply;
                });
            case "ui.text.read": return Command(TextRead, selector);
            case "ui.text.get_state": return Command(TextState, selector);
            case "ui.text.assert":
                return new Bound(phase, name, async (dispatch, token) =>
                {
                    var reply = await dispatch(TextRead, selector, token).ConfigureAwait(false);
                    if (Status(reply) != "PASS") return reply;
                    var data = reply.Data!;
                    var actual = Text(data["text"]) ?? "";
                    if ((!input.ContainsKey("must_exist") || Truth(input["must_exist"])) && actual.Length == 0)
                        return LegacySmokeUiReply.Completed(new JsonObject { ["status"] = "FAIL", ["matched"] = false,
                            ["reason"] = "text target did not exist or had no text", ["result"] = data });
                    if (input["contains"] is { } required && !actual.Contains(PyString(required), StringComparison.Ordinal))
                        return TextMismatch("contain", PyString(required), actual);
                    if (input["equals"] is { } equal && actual != PyString(equal)) return TextMismatch("equal", PyString(equal), actual);
                    return LegacySmokeUiReply.Completed(new JsonObject { ["matched"] = true, ["text"] = actual, ["result"] = data });
                });
            case "ui.text.assert_selection":
                if (!JsonIntegerInput.TryRead(input["selection_start"], out long start) || !JsonIntegerInput.TryRead(input["selection_end"], out long end))
                    return CommandFailure("selection_start and selection_end are required");
                return new Bound(phase, name, async (dispatch, token) =>
                {
                    var reply = await dispatch(TextState, selector, token).ConfigureAwait(false);
                    return Status(reply) == "PASS" ? LegacySmokeUiReply.Completed(NativeTextObservation.AssertSelection(reply.Data!, start, end)) : reply;
                });
            case "ui.list.invoke_item": case "ui.list.toggle_item_child":
                if (input["item"] is not JsonObject item || SelectorFrom(item) is not { } itemSelector) return CommandFailure("invalid list item");
                if (item.ContainsKey("index"))
                {
                    if (Integer(item["index"]) is not { } index || index is < 0 or > int.MaxValue) return CommandFailure("invalid list item index");
                    itemSelector["index"] = (int)index;
                }
                var list = new JsonObject { ["selector"] = selector, ["item"] = itemSelector };
                if (name == "ui.list.invoke_item")
                {
                    list["invoke"] = Text(input["invoke"]) ?? "default";
                    return Command(ListInvoke, list);
                }
                if (SelectorFrom(input["child"]) is not { Count: > 0 } child) return CommandFailure("invalid list child selector");
                list["child"] = child;
                if (Text(input["target_state"]) is { } target) list["target_state"] = target;
                return Command(ListToggle, list);
            case "ui.grid.select_indices":
                input.Remove("row_identities");
                return Action("ui.grid.select", input);
            case "ui.grid.select_identities":
                input.Remove("indices");
                return Action("ui.grid.select", input);
            case "ui.grid.snapshot": case "ui.grid.get_state": case "ui.grid.viewport": case "ui.grid.assert_rows": case "ui.grid.select_range":
                var operation = name[8..];
                var request = LegacySmokeUiAction.Grid(operation == "assert_rows" ? "snapshot" : operation, selector, input);
                if (operation == "select_range")
                {
                    if (Integer(input["start_index"]) is not { } first || first is < 0 or > int.MaxValue ||
                        Integer(input["end_index"]) is not { } last || last is < 0 or > int.MaxValue || last < first)
                        return CommandFailure("invalid grid range");
                    request["start_index"] = (int)first;
                    request["end_index"] = (int)last;
                }
                if (operation == "viewport")
                {
                    request["smoke_viewport"] = true;
                    foreach (var label in new[] { "phase", "probe_name" })
                        if (Text(input[label]) is { } value) request[label] = value;
                    if (input["expect"] is JsonObject expected && Flag(expected["selected_payload_preserved"]) == true)
                        request["expect"] = new JsonObject { ["selected_payload_preserved"] = true };
                }
                if (operation == "assert_rows")
                {
                    if (input["rows"] is not JsonArray assertions || assertions.Any(row => row is not JsonObject entry ||
                        Integer(entry["index"]) is not (>= 0 and <= int.MaxValue) || entry["contains"] is not JsonObject))
                        return CommandFailure("row assertions require index and contains");
                    if (request["columns"] is not JsonArray { Count: > 0 })
                        request["columns"] = new JsonArray(assertions.SelectMany(row => row!["contains"]!.AsObject().Select(cell => cell.Key))
                            .Distinct(StringComparer.Ordinal).Select(column => (JsonNode?)JsonValue.Create(column)).ToArray());
                    return new Bound(phase, name, (dispatch, token) => AssertRowsAsync(dispatch, request, assertions, token));
                }
                return Command(LegacySmokeUiCommand.Grid, request);
            default: return Action(name, input);
        }

        LegacySmokeV1UiStep Action(string kind, JsonObject args) => LegacySmokeUiAction.Prepare(kind, args, false) switch
        {
            LegacySmokeUiAction prepared => new Bound(phase, name, prepared.ExecuteBoundAsync),
            LegacySmokeUnavailableAction unavailable => Refuse(unavailable.Reason),
            _ => throw new InvalidOperationException("Expected a UI action."),
        };
        Bound Command(LegacySmokeUiCommand command, JsonObject request) =>
            new(phase, name, (dispatch, token) => dispatch(command, request, token));
        Local Refuse(string reason) => new(phase, name, reason);
        Bound CommandFailure(string reason) => new(phase, name, (_, _) => Task.FromResult(LegacySmokeUiReply.Completed(
            new JsonObject { ["status"] = "FAIL", ["reason"] = reason })));
    }

    internal async Task<JsonObject> RunAsync(LegacyRuntimeSmokeEffect? effect, CancellationToken token)
    {
        if (this is ProviderText write)
            return await ReplaceTextAsync(write.Input, effect, token).ConfigureAwait(false);
        LegacySmokeUiReply reply;
        if (this is Local { Refusal: { } refusal }) reply = LegacySmokeUiReply.Refused(refusal);
        else if (Name == "ui.disconnect")
        {
            if (effect?.Ui is { } connection && effect.V1DisconnectUi is { } disconnect)
            {
                var connected = await connection(ConnectAsync, token).ConfigureAwait(false);
                return Status(connected) == "PASS" ? await disconnect().ConfigureAwait(false) ??
                    new JsonObject { ["status"] = "BLOCKED", ["reason"] = "owned native UI service is unavailable" } : Project(connected);
            }
            reply = LegacySmokeUiReply.Refused("owned native UI service is unavailable");
        }
        else if (effect?.Ui is not { } bind) reply = LegacySmokeUiReply.Refused("owned native UI service is unavailable");
        else reply = await bind(this is Bound bound ? (dispatch, ct) => bound.Work(
            (command, args, ct2, drag) => dispatch(command == LegacySmokeUiCommand.Grid ? LegacyGrid : command, args, ct2, drag), ct) : ConnectAsync,
            token).ConfigureAwait(false);
        return Project(reply);
    }

    private static async Task<JsonObject> ReplaceTextAsync(JsonObject input, LegacyRuntimeSmokeEffect? effect, CancellationToken token)
    {
        if (Text(input["replacement_mode"]) != "provider_value") return ProviderTextWire.Blocked("replacement_mode_required");
        if (Text(input["text"]) is not { } text) return ProviderTextWire.Blocked("invalid_text");
        if (input["selector"] is not JsonObject selector) return ProviderTextWire.Blocked("invalid_selector");
        if (!Normalize("automationId", "automation_id") || !Normalize("controlType", "control_type"))
            return ProviderTextWire.Blocked("invalid_selector");
        if (ProviderTextWire.Refusal(selector, text) is { } reason) return ProviderTextWire.Blocked(reason);
        if (effect?.V1ProviderText is not { } replace) return ProviderTextWire.Blocked("provider_session_unavailable");
        var receipt = await replace(selector, text, token).ConfigureAwait(false);
        if (Text(receipt["effect_state"]) == "unknown") receipt["outcome_unknown"] = true;
        return receipt;

        bool Normalize(string alias, string canonical)
        {
            if (!selector.TryGetPropertyValue(alias, out var value)) return true;
            selector.Remove(alias);
            if (selector.TryGetPropertyValue(canonical, out var existing)) return JsonNode.DeepEquals(existing, value);
            selector[canonical] = value;
            return true;
        }
    }

    private static Task<LegacySmokeUiReply> ConnectAsync(LegacySmokeUiDispatch _, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        return Task.FromResult(LegacySmokeUiReply.Completed(new JsonObject { ["reason"] = "ui backend connected" }));
    }

    private JsonObject Project(LegacySmokeUiReply reply)
    {
        var response = reply.Data ?? new JsonObject();
        if (Text(response["status"]) != "UNSUPPORTED" || reply.Delivery == LegacySmokeUiDelivery.Unknown)
            response["status"] = Status(reply);
        response["delivery"] = reply.Delivery.ToString();
        if (reply.Reason is { } reason && !response.ContainsKey("reason")) response["reason"] = reason;
        if (reply.Delivery == LegacySmokeUiDelivery.Unknown) response["outcome_unknown"] = true;
        if (!response.ContainsKey("operation")) response["operation"] = Name;
        return response;
    }

    private static async Task<LegacySmokeUiReply> InvokeAsync(LegacySmokeUiDispatch dispatch, JsonObject selector, JsonNode? fallback, CancellationToken token)
    {
        var primary = await dispatch(Invoke, selector, token).ConfigureAwait(false);
        if (fallback is null || !primary.CanFallback) return primary;
        if (fallback is not JsonObject options || SelectorFrom(options["selector"] ?? options) is not { Count: > 0 } target ||
            options["modifiers"] is not (null or JsonArray) || options["keys"] is not (null or JsonArray))
            return LegacySmokeUiReply.Completed(new JsonObject { ["status"] = "FAIL", ["reason"] = "invalid fallback_key_sequence", ["primary_error"] = primary.Reason });
        var arguments = new JsonObject { ["selector"] = target, ["modifiers"] = options["modifiers"]?.DeepClone() ?? new JsonArray(),
            ["keys"] = options["keys"]?.DeepClone() ?? new JsonArray() };
        var fallbackResult = await dispatch(InvokeFallback, arguments, token).ConfigureAwait(false);
        return new(fallbackResult.Delivery, new JsonObject
        {
            ["status"] = Status(fallbackResult), ["invoked"] = Status(fallbackResult) == "PASS", ["method"] = "fallback_key_sequence",
            ["primary_error"] = primary.Reason, ["fallback"] = fallbackResult.Data,
        }, fallbackResult.Reason);
    }

    private static LegacySmokeUiReply TextMismatch(string test, string expected, string actual) => LegacySmokeUiReply.Completed(new JsonObject
    {
        ["status"] = "FAIL", ["matched"] = false, ["reason"] = $"text did not {test} expected value", ["expected"] = expected, ["actual"] = actual,
    });

    private static async Task<LegacySmokeUiReply> AssertRowsAsync(LegacySmokeUiDispatch dispatch, JsonObject request, JsonArray assertions,
        CancellationToken token)
    {
        var reply = await dispatch(LegacySmokeUiCommand.Grid, request, token).ConfigureAwait(false);
        if (Status(reply) != "PASS") return reply;
        var snapshot = reply.Data!;
        var rows = (snapshot["snapshot"] as JsonObject ?? snapshot)["visible_rows"] as JsonArray;
        if (rows is null) return LegacySmokeUiReply.Completed(new JsonObject { ["status"] = "FAIL", ["asserted"] = false,
            ["reason"] = "row evidence unavailable", ["failed_rows"] = assertions.DeepClone() });
        var matched = new JsonArray();
        var failed = new JsonArray();
        foreach (var assertion in assertions.OfType<JsonObject>())
        {
            var index = Integer(assertion["index"])!.Value;
            var row = rows.OfType<JsonObject>().FirstOrDefault(item => Integer(item["index"]) == index);
            var cells = row?["cells"] as JsonObject;
            if (cells is not { Count: > 0 })
            {
                failed.Add(new JsonObject { ["index"] = index, ["reason"] = row is null ? "row not found" : "row cell evidence unavailable" });
                continue;
            }
            var missing = new JsonObject();
            foreach (var (column, expected) in assertion["contains"]!.AsObject())
                if ((cells.TryGetPropertyValue(column, out var actual) ? PyString(actual) : "") != PyString(expected)) missing[column] = expected?.DeepClone();
            if (missing.Count == 0) matched.Add(index);
            else failed.Add(new JsonObject { ["index"] = index, ["reason"] = "row cell assertion failed", ["missing"] = missing, ["actual_cells"] = cells.DeepClone() });
        }
        var pass = failed.Count == 0;
        return LegacySmokeUiReply.Completed(new JsonObject
        {
            ["status"] = pass ? "PASS" : "FAIL", ["asserted"] = pass,
            ["reason"] = pass ? "row assertions passed" : failed.Any(row => Text(row?["reason"]) == "row cell evidence unavailable")
                ? "row cell evidence unavailable" : "row cell assertion failed",
            ["matched_rows"] = matched, ["failed_rows"] = failed, ["visible_rows"] = rows.DeepClone(),
        });
    }
}
