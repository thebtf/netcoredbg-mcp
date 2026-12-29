using System.Text.Json;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

internal static class NativeUiGridContract
{
    internal const string ToolGrid = "ui_grid";
    internal const string DescriptionGrid = "Read, select, or assert WPF DataGrid row evidence.";
    internal const string SchemaGrid =
        """{"properties":{"action":{"title":"Action","type":"string"},"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"column":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Column"},"columns":{"anyOf":[{"items":{"type":"string"},"type":"array"},{"type":"null"}],"default":null,"title":"Columns"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"end_index":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"End Index"},"ensure_visible":{"default":false,"title":"Ensure Visible","type":"boolean"},"expect":{"anyOf":[{"additionalProperties":true,"type":"object"},{"type":"null"}],"default":null,"title":"Expect"},"identity":{"anyOf":[{"additionalProperties":true,"type":"object"},{"type":"null"}],"default":null,"title":"Identity"},"max_scrolls":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Max Scrolls"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"phase":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Phase"},"probe_name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Probe Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"row_index":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Row Index"},"row_key":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Row Key"},"rows":{"anyOf":[{"additionalProperties":true,"type":"object"},{"type":"null"}],"default":null,"title":"Rows"},"scroll_settle_ms":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Scroll Settle Ms"},"start_index":{"anyOf":[{"type":"integer"},{"type":"null"}],"default":null,"title":"Start Index"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["action"],"title":"ui_gridArguments","type":"object"}""";

    private static readonly string[] AcceptedActions =
    [
        "visible_rows", "rows", "snapshot", "cells", "cell_values", "selected_rows", "selected", "selection",
        "ensure_visible", "viewport", "select_range", "select_row", "click_row", "right_click_row", "double_click_row",
        "assert_range", "get_state", "state",
    ];

    private static readonly Dictionary<string, string> Aliases = new(StringComparer.Ordinal)
    {
        ["rows"] = "visible_rows",
        ["cells"] = "snapshot",
        ["cell_values"] = "snapshot",
        ["selected"] = "selected_rows",
        ["selection"] = "selected_rows",
        ["state"] = "get_state",
    };

    private const string ViewportExpectation = "selected_payload_preserved";
    internal const int DefaultMaxScrolls = 40;
    internal const int DefaultScrollSettleMs = 80;
    internal const int MaximumScrolls = 250;
    internal const int MaximumScrollSettleMs = 2_000;

    internal const string SelectSet = "select_set";

    internal const int MaximumProjectedViewBytes = 1024 * 1024;
    internal const int MaximumScanEvidenceBytes = 1024 * 1024;

    // A single-row response can contain the entire range mismatch (three copies of the
    // selected rows), two viewport snapshots, a full visible row and a compact resolution.
    // The remaining allowance covers the envelope, indices, and bounded request echoes.
    internal const int MaximumActionResponseBytes = 7 * MaximumProjectedViewBytes + MaximumScanEvidenceBytes + 128 * 1024;

    internal static TimeSpan? RowActionBudget(JsonObject arguments)
    {
        var action = Text(arguments, "action");
        if (action is not ("ensure_visible" or "select_row" or "select_range" or SelectSet) && !IsGesture(action)) return null;
        if (action is "select_range" or SelectSet || action != "ensure_visible" && arguments["ensure_visible"]?.GetValue<bool>() != true)
            return TimeSpan.FromSeconds(15);
        var moves = arguments["max_scrolls"]?.GetValue<int>() ?? DefaultMaxScrolls;
        var settle = arguments["scroll_settle_ms"]?.GetValue<int>() ?? DefaultScrollSettleMs;
        // Two downward legs, a rewind with up to twice the leg length, and ScrollItem.
        // Each move can settle twice. Target rebinding and final confirmation can reread three more times.
        return TimeSpan.FromMilliseconds(15_000 + ((4 * moves + 2) * 2 + 3) * settle);
    }

    internal static bool ValidArgument(string key, JsonElement value, Func<JsonElement, bool> isInteger) => key switch
    {
        "action" => value.ValueKind == JsonValueKind.String,
        "automation_id" or "name" or "control_type" or "root_id" or "xpath" or "row_key" or "column" or
            "phase" or "probe_name" => value.ValueKind is JsonValueKind.String or JsonValueKind.Null,
        "start_index" or "end_index" or "row_index" or "max_scrolls" or "scroll_settle_ms" =>
            value.ValueKind == JsonValueKind.Null || isInteger(value),
        "rows" or "identity" or "expect" => value.ValueKind is JsonValueKind.Object or JsonValueKind.Null,
        "columns" => value.ValueKind == JsonValueKind.Null || value.ValueKind == JsonValueKind.Array &&
            value.EnumerateArray().All(static item => item.ValueKind == JsonValueKind.String),
        "ensure_visible" => value.ValueKind is JsonValueKind.True or JsonValueKind.False,
        _ => false,
    };

    internal static string CanonicalAction(string action) => Aliases.GetValueOrDefault(action, action);

    private static bool IsReadAction(string action) => action is
        "visible_rows" or "snapshot" or "selected_rows" or "get_state" or "assert_range" or "viewport";

    internal static JsonObject? Refusal(string action, JsonObject args, long? start, long? end, long? rowIndex)
    {
        if (string.IsNullOrEmpty(Text(args, "automation_id")) && string.IsNullOrEmpty(Text(args, "name")) &&
            string.IsNullOrEmpty(Text(args, "control_type")) && string.IsNullOrEmpty(Text(args, "root_id")) &&
            string.IsNullOrEmpty(Text(args, "xpath")))
            return new JsonObject { ["status"] = "FAIL", ["reason"] = "invalid selector" };

        if (!AcceptedActions.Contains(action, StringComparer.Ordinal))
            return new JsonObject
            {
                ["status"] = "FAIL",
                ["reason"] = "unknown grid action",
                ["action"] = action,
                ["accepted_actions"] = Strings(AcceptedActions),
                ["aliases"] = JsonSerializer.SerializeToNode(Aliases),
                ["next_step"] = "Use one of the accepted ui_grid actions.",
            };

        var canonical = CanonicalAction(action);
        if (IsWriteAction(canonical) && !HasEffectiveWriteSelector(args))
            return WithActions(new JsonObject
            {
                ["status"] = "BLOCKED",
                ["reason"] = "grid writes need an effective grid selector and do not support XPath",
            }, action);
        if (canonical == "viewport" && args["expect"] is JsonObject expect)
        {
            var unsupported = expect.Select(static pair => pair.Key).Where(static key => key != ViewportExpectation)
                .Order(StringComparer.Ordinal).ToArray();
            if (unsupported.Length != 0)
                return WithActions(new JsonObject
                {
                    ["status"] = "FAIL",
                    ["reason"] = "unsupported viewport expectations for direct ui_grid helper",
                    ["requested"] = new JsonObject
                    {
                        ["expect"] = expect.DeepClone(),
                        ["unsupported_expectations"] = Strings(unsupported),
                    },
                    ["accepted"] = new JsonObject
                    {
                        ["direct_expectations"] = new JsonArray(ViewportExpectation),
                        ["comparison_route"] = "runtime_smoke_run_probe ui.grid.viewport",
                    },
                    ["next_step"] = "Use runtime_smoke_run_probe or runtime_smoke_run_plan with kind='ui.grid.viewport' for before/after comparison expectations.",
                }, action);
        }

        if (canonical is "ensure_visible" or "select_row" or "click_row" or "right_click_row" or "double_click_row")
        {
            var key = Text(args, "row_key");
            if (rowIndex is null && string.IsNullOrEmpty(key))
                return RowRefusal(action, rowIndex, key, missing: true);
            if (rowIndex is < 0 or > int.MaxValue)
                return RowRefusal(action, rowIndex, key, missing: false);
        }
        if (canonical is not ("assert_range" or "select_range"))
            return IsReadAction(canonical) || IsWriteAction(canonical) ? null : WithActions(new JsonObject
            {
                ["status"] = "BLOCKED",
                ["reason"] = "grid action is not available through the owned provider",
            }, action);

        var error = (start, end) switch
        {
            (null, _) or (_, null) => "start_index and end_index are required for range actions",
            ( < 0, _) or (_, < 0) => "start_index and end_index must be non-negative",
            _ when end < start => "end_index must be greater than or equal to start_index",
            _ when start > int.MaxValue || end > int.MaxValue => "start_index and end_index must fit the native grid index range",
            _ => null,
        };
        return error is null ? null : new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "invalid grid request",
            ["error"] = error,
        };
    }

    private static JsonObject RowRefusal(string action, long? index, string? key, bool missing) => WithActions(new JsonObject
    {
        ["status"] = "BLOCKED",
        ["reason"] = missing ? "grid row request missing" : "grid row is not visible",
        ["requested"] = new JsonObject { ["row_index"] = index, ["row_key"] = key },
        ["accepted"] = new JsonObject { ["row"] = missing ? "visible row_index or row_key" : "currently visible row index or unique row key" },
        ["next_step"] = missing ? "Provide row_index for a visible logical row or row_key for a unique visible row identity."
            : "Scroll the grid or choose a currently visible row before acting.",
    }, action);

    internal static JsonObject Observation(string action, JsonObject args, long? start, long? end, long? rowIndex,
        long? maxScrolls, long? scrollSettle)
    {
        var canonical = CanonicalAction(action);
        var gesture = IsGesture(canonical);
        var observation = new JsonObject { ["action"] = canonical };
        foreach (var key in new[] { "automation_id", "name", "control_type", "root_id" })
            if (Text(args, key) is { Length: > 0 } text) observation[key] = text;
        // ResolveGrid never applies XPath. It counts for the public selector check but does not narrow the grid search.
        if ((gesture || canonical is "snapshot" or "selected_rows" or "get_state" or "select_range" or "ensure_visible" or "select_row") && args["columns"] is { } columns)
            observation["columns"] = columns.DeepClone();
        if ((gesture || canonical is "get_state" or "viewport" or "ensure_visible" or "select_row") && args["identity"] is { } identity)
            observation["identity"] = identity.DeepClone();
        if (canonical == "viewport")
        {
            foreach (var key in new[] { "phase", "probe_name" })
                if (Text(args, key) is { } text) observation[key] = text;
            if (args["expect"] is JsonObject expect && expect[ViewportExpectation] is JsonValue flag &&
                flag.TryGetValue<bool>(out var required) && required)
                observation["expect"] = new JsonObject { [ViewportExpectation] = true };
        }
        if (gesture || canonical is "ensure_visible" or "select_row")
        {
            if (gesture && Text(args, "column") is { } column && !string.IsNullOrWhiteSpace(column))
                observation["column"] = column;
            if (rowIndex is long index) observation["row_index"] = (int)index;
            if (Text(args, "row_key") is { } key) observation["row_key"] = key;
            if (maxScrolls is long max) observation["max_scrolls"] = (int)Math.Clamp(max, 0, MaximumScrolls);
            if (scrollSettle is long settle) observation["scroll_settle_ms"] = (int)Math.Clamp(settle, 0, MaximumScrollSettleMs);
            if ((gesture || canonical == "select_row") && args["ensure_visible"] is JsonValue flag && flag.TryGetValue<bool>(out var reveal) && reveal)
                observation["ensure_visible"] = true;
        }
        if (canonical is "assert_range" or "select_range")
        {
            observation["start_index"] = (int)start!.Value;
            observation["end_index"] = (int)end!.Value;
        }
        return observation;
    }

    internal static bool IsReadObservation(JsonObject arguments) =>
        Text(arguments, "action") is { } action && IsReadAction(action) && ValidProviderArguments(arguments, action);

    internal static bool IsGesture(string? action) => action is "click_row" or "right_click_row" or "double_click_row";

    private static bool IsWriteAction(string action) => IsGesture(action) || action is "select_range" or "ensure_visible" or "select_row";

    private static bool HasEffectiveWriteSelector(JsonObject args) => string.IsNullOrEmpty(Text(args, "xpath")) &&
        (!string.IsNullOrWhiteSpace(Text(args, "automation_id")) || !string.IsNullOrWhiteSpace(Text(args, "name")) ||
         !string.IsNullOrWhiteSpace(Text(args, "control_type")) || !string.IsNullOrWhiteSpace(Text(args, "root_id")));

    internal static bool TryGetWriteKind(JsonObject arguments, out UiActionKind kind)
    {
        kind = Text(arguments, "action") switch
        {
            "select_range" => UiActionKind.GridRange,
            SelectSet => UiActionKind.GridSelectSet,
            "ensure_visible" => UiActionKind.GridVisibility,
            "select_row" => UiActionKind.GridSingle,
            "click_row" => UiActionKind.GridClick,
            "right_click_row" => UiActionKind.GridRightClick,
            "double_click_row" => UiActionKind.GridDoubleClick,
            _ => default,
        };
        return NativeUiActionContract.IsGridAction(kind) && HasEffectiveWriteSelector(arguments) &&
            ValidProviderArguments(arguments, Text(arguments, "action")!);
    }

    private static bool ValidProviderArguments(JsonObject arguments, string action)
    {
        if (action is ("assert_range" or "select_range") && (!TryIndex(arguments["start_index"], out var start) ||
            !TryIndex(arguments["end_index"], out var end) || start < 0 || end < start)) return false;
        var selectSet = action == SelectSet;
        if (selectSet && !ValidSelectionSet(arguments)) return false;
        var gesture = IsGesture(action);
        var byRow = gesture || action is "ensure_visible" or "select_row";
        if (byRow && arguments["row_index"] is null && string.IsNullOrEmpty(Text(arguments, "row_key"))) return false;
        return arguments.All(pair => pair.Key switch
        {
            "action" => true,
            "automation_id" or "name" or "control_type" or "root_id" =>
                pair.Value is JsonValue value && value.TryGetValue<string>(out var text) && text.Length != 0,
            "column" => gesture && pair.Value is JsonValue cell && cell.TryGetValue<string>(out var columnName) && !string.IsNullOrWhiteSpace(columnName),
            "columns" => (selectSet || gesture || action is "snapshot" or "selected_rows" or "get_state" or "select_range" or "ensure_visible" or "select_row") && pair.Value is JsonArray columns &&
                columns.All(static column => column is JsonValue item && item.TryGetValue<string>(out _)),
            "identity" => (selectSet || byRow || action is "get_state" or "viewport") && pair.Value is JsonObject,
            "rows" => selectSet && pair.Value is JsonObject,
            "indices" or "row_identities" => selectSet,
            "row_index" => byRow && TryIndex(pair.Value, out var row) && row >= 0,
            "row_key" => byRow && pair.Value is JsonValue key && key.TryGetValue<string>(out _),
            "max_scrolls" => byRow && TryIndex(pair.Value, out var maximum) && maximum is >= 0 and <= MaximumScrolls,
            "scroll_settle_ms" => byRow && TryIndex(pair.Value, out var settle) && settle is >= 0 and <= MaximumScrollSettleMs,
            "ensure_visible" => (gesture || action == "select_row") && pair.Value is JsonValue reveal && reveal.TryGetValue<bool>(out var revealRow) && revealRow,
            "phase" or "probe_name" => action == "viewport" && pair.Value is JsonValue textValue && textValue.TryGetValue<string>(out _),
            "smoke_viewport" => action == "viewport" && pair.Value?.GetValueKind() == JsonValueKind.True,
            "expect" => action == "viewport" && pair.Value is JsonObject { Count: 1 } expected &&
                expected[ViewportExpectation] is JsonValue requested && requested.TryGetValue<bool>(out var preserve) && preserve,
            "start_index" or "end_index" => action is "assert_range" or "select_range",
            _ => false,
        });
    }

    private static bool ValidSelectionSet(JsonObject arguments)
    {
        if (arguments.ContainsKey("indices") == arguments.ContainsKey("row_identities")) return false;
        if (arguments["indices"] is JsonArray { Count: > 0 } indices)
        {
            var seen = new HashSet<int>();
            return indices.All(node => TryIndex(node, out var index) && index >= 0 && seen.Add(index));
        }
        if (arguments["row_identities"] is not JsonArray { Count: > 0 } identities) return false;
        var names = new HashSet<string>(StringComparer.Ordinal);
        return identities.All(node => node is JsonValue value && value.TryGetValue<string>(out var text) &&
            text.Length != 0 && text == text.Trim() && names.Add(text));
    }

    internal const string RevealReady = "reveal_ready";
    internal const string RevealCommit = "reveal_grid_row";
    internal const string RowWitness = "row_witness";
    internal const string RevealWitness = "reveal_witness";

    internal static string Digest(JsonNode value) => Convert.ToHexString(
        System.Security.Cryptography.SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(value.ToJsonString())));

    internal static bool ValidGestureWitness(JsonObject witness, JsonObject request, bool reveal)
    {
        if (request["selector"] is not JsonObject selector || request["expectedTarget"] is not JsonObject target ||
            Text(witness, "gesture") != Text(selector, "action") || !Number(witness["selectedHwnd"], out var hwnd) || hwnd <= 0 ||
            !JsonNode.DeepEquals(witness["selectedHwnd"], request["hwnd"]) ||
            !JsonNode.DeepEquals(witness["rootRuntimeId"], target["rootRuntimeId"]) || !Id(witness["rootRuntimeId"]) ||
            !Id(witness["searchRootRuntimeId"]) || !Id(witness["gridRuntimeId"])) return false;
        if (reveal)
            return witness.Count == 6 && selector["ensure_visible"]?.GetValue<bool>() == true &&
                Text(witness, "lookupDigest") == Digest(selector);
        if (witness.Count != (witness.ContainsKey("logicalIndex") ? 16 : 15) || !Id(witness["rowRuntimeId"]) ||
            !Id(witness["hitRuntimeId"]) || !Number(witness["receiverHwnd"], out var receiver) || receiver <= 0 ||
            !Index(witness["visibleOrdinal"]) || !Index(witness["dpi"], 1) ||
            Text(witness, "rowIdentityDigest") is not { Length: 64 } digest || !digest.All(Uri.IsHexDigit) ||
            witness.ContainsKey("logicalIndex") && !Index(witness["logicalIndex"]) ||
            selector["row_index"] is { } requestedIndex && !JsonNode.DeepEquals(requestedIndex, witness["logicalIndex"]) ||
            witness["point"] is not JsonObject { Count: 2 } point || !Coordinate(point["x"], out var x) || !Coordinate(point["y"], out var y) ||
            !Inside(witness["targetBounds"], x, y) || !Inside(witness["windowBounds"], x, y) ||
            !witness.ContainsKey("column")) return false;
        var column = Text(selector, "column");
        var doubleClick = Text(selector, "action") == "double_click_row";
        if (!doubleClick && column is null) return witness["column"] is null;
        return witness["column"] is JsonObject { Count: 4 } cell && cell.ContainsKey("requested") &&
            JsonNode.DeepEquals(cell["requested"], selector["column"]) &&
            Text(cell, "actual") is { Length: > 0 } actual && (column is null || actual == column) &&
            Index(cell["gridColumn"]) && Id(cell["cellRuntimeId"]) &&
            (!doubleClick || AtInteriorCenter((JsonObject)witness["targetBounds"]!, x, y));

        static bool Id(JsonNode? node) => NativeUiActionContract.ReadPreparedRuntimeId(node).Length != 0;
        static bool Number(JsonNode? node, out long n) { n = 0; return node is JsonValue value && value.TryGetValue(out n); }
        static bool Coordinate(JsonNode? node, out int n) { n = 0; return node is JsonValue value && value.TryGetValue(out n); }
        static bool Index(JsonNode? node, int minimum = 0) => Coordinate(node, out var n) && n >= minimum;
        static bool Inside(JsonNode? node, int x, int y) => node is JsonObject { Count: 4 } rect &&
            Coordinate(rect["left"], out var l) && Coordinate(rect["top"], out var t) &&
            Coordinate(rect["right"], out var r) && Coordinate(rect["bottom"], out var b) && x >= l && x < r && y >= t && y < b;
        static bool AtInteriorCenter(JsonObject rect, int x, int y)
        {
            var left = rect["left"]!.GetValue<int>();
            var top = rect["top"]!.GetValue<int>();
            var width = (long)rect["right"]!.GetValue<int>() - left;
            var height = (long)rect["bottom"]!.GetValue<int>() - top;
            return width >= 4 && height >= 4 && x == left + width / 2 && y == top + height / 2;
        }
    }

    internal static string GestureIdentityDigest(JsonObject row)
    {
        var semantics = new JsonObject();
        foreach (var key in new[] { "automation_id", "name", "control_type", "cells", "cell_values" })
            semantics[key] = row[key]?.DeepClone();
        return Digest(semantics);
    }

    internal static bool TryAdmitGestureResult(JsonObject witness, JsonObject result)
    {
        if (Text(result, "status") != "PASS" || result["clicked"]?.GetValue<bool>() != true ||
            !JsonNode.DeepEquals(result["row_index"], witness["visibleOrdinal"]) ||
            result["row"] is not JsonObject row || !JsonNode.DeepEquals(row["index"], witness["visibleOrdinal"]) ||
            GestureIdentityDigest(row) != Text(witness, "rowIdentityDigest") ||
            result["resolved_row"] is not JsonObject resolved || !JsonNode.DeepEquals(resolved["row_index"], witness["logicalIndex"]) ||
            result["click_result"] is not JsonObject { Count: 3 } click || witness["point"] is not JsonObject point ||
            !JsonNode.DeepEquals(result["x"], point["x"]) || !JsonNode.DeepEquals(result["y"], point["y"]) ||
            !JsonNode.DeepEquals(click["x"], point["x"]) || !JsonNode.DeepEquals(click["y"], point["y"]) ||
            !JsonNode.DeepEquals(result["column"], witness["column"]?["requested"]) ||
            !JsonNode.DeepEquals(result["actual_column"], witness["column"]?["requested"] is null ? null : witness["column"]?["actual"])) return false;
        var gesture = Text(witness, "gesture");
        var needsOriginalFlags = gesture == "double_click_row";
        if (!MatchesFlag("pointer_submitted", true) || !MatchesFlag("application_delivery_confirmed", false) ||
            (result.ContainsKey("target_evidence") && Text(result, "target_evidence") != "pre_dispatch")) return false;
        var acknowledged = gesture switch
        {
            "click_row" => click["clicked"]?.GetValue<bool>() == true,
            "right_click_row" => Text(result, "click_kind") == "right" &&
                result["right_clicked"]?.GetValue<bool>() == true && click["rightClicked"]?.GetValue<bool>() == true,
            "double_click_row" => Text(result, "click_kind") == "double" &&
                result["double_clicked"]?.GetValue<bool>() == true && click["doubleClicked"]?.GetValue<bool>() == true,
            _ => false,
        };
        if (!acknowledged) return false;

        // A configured bridge can acknowledge the original gesture without the additive
        // fields. Correlated packet submission still does not establish application delivery.
        result["pointer_submitted"] ??= true;
        result["application_delivery_confirmed"] ??= false;
        result["target_evidence"] ??= "pre_dispatch";
        return true;

        bool MatchesFlag(string name, bool expected) => result.TryGetPropertyValue(name, out var node)
            ? node is JsonValue value && value.TryGetValue<bool>(out var flag) && flag == expected
            : !needsOriginalFlags;
    }

    internal static JsonObject Project(JsonObject data, string action)
    {
        StripUnboundedEvidence(data);
        return WithActions(data, action);
    }

    private static readonly string[] GestureEffectFields =
    [
        "status", "action_skipped", "viewport_effect_unconfirmed", "pointer_effect_unconfirmed",
        "pointer_submitted", "application_delivery_confirmed", "click_kind", "release_accepted",
        "clicked", "right_clicked", "double_clicked", "x", "y",
        "foreground_activation_requested", "foreground_changed", "cursor_moved", "cursor_effect_unconfirmed",
    ];

    internal static JsonObject EffectReceipt(JsonObject data)
    {
        // Retain effects from the original request without copying target or viewport records.
        var receipt = new JsonObject();
        foreach (var key in GestureEffectFields)
            if (data[key] is JsonValue value) receipt[key] = value.DeepClone();
        if (data["pointer_submitted"] is JsonValue submitted && submitted.TryGetValue<bool>(out var sent) && sent &&
            data["click_result"] is JsonObject click)
        {
            var clickReceipt = new JsonObject();
            CopyScalar("x"); CopyScalar("y");
            CopyScalar("clicked"); CopyScalar("rightClicked"); CopyScalar("doubleClicked");
            receipt["click_result"] = clickReceipt;

            void CopyScalar(string key)
            {
                if (click[key] is JsonValue value) clickReceipt[key] = value.DeepClone();
            }
        }
        if (data["ensure_visible_result"] is JsonObject visibility &&
            visibility["viewport_delta"] is JsonObject delta && delta["comparison"] is JsonObject comparison &&
            comparison["viewport_moved"] is JsonValue observed && observed.TryGetValue<bool>(out var moved))
            receipt["viewport_moved"] = moved;
        return receipt;
    }

    private static void StripUnboundedEvidence(JsonNode? node)
    {
        if (node is JsonObject obj)
        {
            obj.Remove("full_tree");
            obj.Remove("raw_tree");
            obj.Remove("ui_tree");
            obj.Remove("window_tree");
            foreach (var property in obj) StripUnboundedEvidence(property.Value);
        }
        else if (node is JsonArray array)
        {
            foreach (var item in array) StripUnboundedEvidence(item);
        }
    }

    private static JsonObject WithActions(JsonObject data, string action)
    {
        data["requested_action"] = action;
        data["canonical_action"] = CanonicalAction(action);
        return data;
    }

    internal static string? Text(JsonObject args, string key) =>
        args[key] is JsonValue value && value.TryGetValue<string>(out var text) ? text : null;

    private static bool TryIndex(JsonNode? node, out int value)
    {
        value = 0;
        return node is JsonValue number && number.TryGetValue<int>(out value);
    }

    private static JsonArray Strings(IEnumerable<string> values) => new(values.Select(static value => (JsonNode?)value).ToArray());
}
