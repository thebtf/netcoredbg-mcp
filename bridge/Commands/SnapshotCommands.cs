using System.Text.Json.Nodes;
using FlaUI.Core;
using FlaUI.Core.AutomationElements;
using FlaUI.Core.Definitions;
using FlaUI.UIA3;

namespace FlaUIBridge.Commands;

internal sealed class SnapshotObservationLimitException : Exception { }

public static class SnapshotCommands
{
    private const string FocusField = "focus";
    private const string SelectionField = "selection";

    private static readonly HashSet<string> AllowedFields = new(StringComparer.OrdinalIgnoreCase)
    {
        FocusField,
        SelectionField,
        "value",
        "text",
        "enabled",
        "visible",
        "window",
    };

    internal static int QueryPageSize(JsonNode? supplied)
    {
        if (supplied is null) return 20;
        // JsonNode.GetValue<int>() changed its exception on overflow between runtimes.
        // Parse the wire number as Int32 before clamping, as the released bridge did.
        var value = supplied.AsValue();
        var size = value.TryGetValue<System.Text.Json.JsonElement>(out var number)
            ? number.GetInt32() : value.GetValue<int>();
        return Math.Clamp(size, 1, 20);
    }

    public static JsonNode UiQuery(JsonNode? @params, UIA3Automation automation, AutomationElement? mainWindow)
    {
        if (mainWindow is null)
            throw new InvalidOperationException("Not connected. Call 'connect' first.");

        var selector = @params?["selector"] as JsonObject ?? new JsonObject();
        var fields = ReadFields(@params);
        var maxResults = QueryPageSize(@params?["maxResults"]);
        var elements = ResolveElements(selector, automation, mainWindow, maxResults + 1);
        Dictionary<IntPtr, AutomationElement>? windows = null;
        if (fields.Contains("window"))
        {
            windows = new Dictionary<IntPtr, AutomationElement>();
            try
            {
                foreach (var window in ElementCommands.GetProcessTopLevelWindows(automation))
                {
                    var handle = ElementCommands.SafeHandle(window);
                    if (handle != IntPtr.Zero)
                        windows.Add(handle, window);
                }
            }
            catch
            {
                // Optional metadata must not invent an owner when enumeration is unavailable.
                windows.Clear();
            }
        }

        return BuildQueryResult(fields, maxResults, elements, automation, windows, JsonRpcHandler.ProcessId);
    }

    internal static JsonObject BuildQueryResult(List<string> fields, int maxResults, IReadOnlyList<AutomationElement> elements,
        UIA3Automation automation, Dictionary<IntPtr, AutomationElement>? windows, int boundProcessId, bool snapshot = false)
    {
        var records = new JsonArray();
        foreach (var element in elements.Take(maxResults))
            records.Add(BuildRecord(element, fields, automation, windows, boundProcessId, snapshot));

        return new JsonObject
        {
            ["status"] = "PASS",
            ["fields"] = ToArray(fields),
            ["element_count"] = elements.Count,
            ["returned_count"] = records.Count,
            ["omitted_count"] = Math.Max(0, elements.Count - records.Count),
            ["elements"] = records,
        };
    }

    private static List<AutomationElement> ResolveElements(
        JsonObject selector,
        UIA3Automation automation,
        AutomationElement mainWindow,
        int maxResults)
    {
        var root = ElementCommands.ResolveSearchRoot(mainWindow, selector, automation);
        if (HasSelector(selector))
            return new List<AutomationElement>
            {
                ElementCommands.FindElementCascade(root, selector, automation),
            };

        var elements = new List<AutomationElement> { root };
        foreach (var child in root.FindAllChildren().Take(Math.Max(0, maxResults - 1)))
            elements.Add(child);
        return elements;
    }

    private static bool HasSelector(JsonObject selector)
    {
        return selector.ContainsKey("automationId") ||
               selector.ContainsKey("name") ||
               selector.ContainsKey("controlType") ||
               selector.ContainsKey("xpath");
    }

    internal static List<string> ReadFields(JsonNode? @params)
    {
        var fieldsNode = @params?["fields"] as JsonArray;
        if (fieldsNode is null || fieldsNode.Count == 0)
            return new List<string> { FocusField, SelectionField, "text" };

        var fields = new List<string>();
        foreach (var node in fieldsNode)
        {
            var field = node?.GetValue<string>() ?? "";
            if (!AllowedFields.Contains(field))
                throw new ArgumentException($"Unknown UI field: {field}");
            fields.Add(field);
        }
        return fields;
    }

    private static JsonObject BuildRecord(
        AutomationElement element,
        List<string> fields,
        UIA3Automation automation,
        Dictionary<IntPtr, AutomationElement>? windows,
        int boundProcessId,
        bool snapshot)
    {
        var record = new JsonObject
        {
            ["element_id"] = ElementId(element),
        };
        foreach (var field in fields)
        {
            switch (field)
            {
                case FocusField:
                    record[FocusField] = IsFocused(element, automation);
                    break;
                case SelectionField:
                    record[SelectionField] = SelectionState(element, snapshot);
                    break;
                case "value":
                    record["value"] = ValueState(element, snapshot);
                    break;
                case "text":
                    record["text"] = TextState(element, snapshot);
                    break;
                case "enabled":
                    record["enabled"] = SafeBool(() => element.Properties.IsEnabled.ValueOrDefault);
                    break;
                case "visible":
                    record["visible"] = !SafeBool(() => element.Properties.IsOffscreen.ValueOrDefault);
                    break;
                case "window":
                    record["window"] = WindowState(element, windows, boundProcessId);
                    break;
            }
        }
        return record;
    }

    internal static string? ReadWholeRange(ITextRange range, int limit)
    {
        if (limit < 0) return range.GetText(limit);
        var text = NativeTextObservation.Complete(range.GetText(limit));
        if (text is null) return null;
        if (text.Length == 0) return range.CompareEndpoints(TextPatternRangeEndpoint.Start, range, TextPatternRangeEndpoint.End) == 0 ? text : null;
        var extent = range.FindText(text, false, false);
        return extent is not null && extent.Compare(range) ? text : null;
    }

    internal static JsonObject SelectedTextState(AutomationElement element)
    {
        var selection = SelectionState(element, snapshot: false, bounded: true);
        var state = new JsonObject
        {
            ["status"] = "PASS",
            ["value"] = NativeTextObservation.Complete(ValueState(element, snapshot: false)),
            ["text"] = NativeTextObservation.Complete(TextState(element, snapshot: false, bounded: true)),
            ["source"] = (string?)selection["source"] ?? "ui_query",
            ["selection"] = selection,
            ["enabled"] = SafeBool(() => element.Properties.IsEnabled.ValueOrDefault),
            ["visible"] = !SafeBool(() => element.Properties.IsOffscreen.ValueOrDefault)
        };
        if (element.Properties.HasKeyboardFocus.TryGetValue(out var focus)) state["focus_within"] = focus;
        if (selection["end"] is JsonValue end) state["caret_index"] = end.GetValue<int>();
        return state;
    }

    private static JsonObject SelectionState(AutomationElement element, bool snapshot, bool bounded = false)
    {
        try
        {
            if (element.Patterns.Text.TryGetPattern(out var textPattern))
            {
                var ranges = textPattern.GetSelection();
                if (ranges is not null && ranges.Length > 0)
                {
                    var range = ranges[0];
                    var limit = bounded ? DiscoveryResponseJson.MaximumObservationFrameBytes + 1 : -1;
                    var start = TextOffset(
                        textPattern.DocumentRange,
                        range,
                        TextPatternRangeEndpoint.Start, limit);
                    var end = TextOffset(
                        textPattern.DocumentRange,
                        range,
                        TextPatternRangeEndpoint.End, limit);
                    var selectedText = bounded ? ReadWholeRange(range, limit) : ReadRange(range, snapshot);
                    if (bounded) return NativeTextObservation.Range(start, end, selectedText, ranges.Length);
                    return new JsonObject
                    {
                        ["supported"] = true,
                        ["source"] = "TextPattern",
                        ["start"] = start ?? 0,
                        ["end"] = end ?? 0,
                        ["length"] = Math.Max(0, (end ?? 0) - (start ?? 0)),
                        ["selected_text"] = selectedText ?? "",
                        ["caret_index"] = end ?? 0,
                        ["range_count"] = ranges.Length,
                    };
                }
            }
        }
        catch (Exception error) when ((!snapshot || !IsAcquisitionLimit(error)) &&
            (!bounded || error is not NativeTextLimitException))
        { /* unsupported */ }

        try
        {
            if (element.Patterns.SelectionItem.TryGetPattern(out var pattern))
                return new JsonObject { ["selected"] = pattern.IsSelected.Value };
        }
        catch (Exception error) when (!snapshot || !IsAcquisitionLimit(error)) { /* unsupported */ }
        return new JsonObject { ["supported"] = false };
    }

    private static int? TextOffset(
        ITextRange documentRange,
        ITextRange targetRange,
        TextPatternRangeEndpoint targetEndpoint, int limit)
    {
        var prefix = documentRange.Clone();
        prefix.MoveEndpointByRange(
            TextPatternRangeEndpoint.End,
            targetRange,
            targetEndpoint);
        if (limit >= 0) return ReadWholeRange(prefix, limit)?.Length;
        // A prefix is not returned on the wire. The isolated snapshot job bounds this read.
        return (prefix.GetText(-1) ?? "").Length;
    }

    private static string ReadRange(ITextRange range, bool snapshot)
    {
        const int maximumCharacters = DiscoveryResponseJson.MaximumSnapshotFrameBytes;
        var text = range.GetText(snapshot ? maximumCharacters + 1 : -1) ?? "";
        if (snapshot && text.Length > maximumCharacters)
            throw new SnapshotObservationLimitException();
        return text;
    }

    private static bool IsAcquisitionLimit(Exception error) =>
        error is SnapshotObservationLimitException || error.GetBaseException().HResult == unchecked((int)0x8007000E);

    private static string? ValueState(AutomationElement element, bool snapshot)
    {
        try
        {
            if (element.Patterns.Value.TryGetPattern(out var pattern))
                return pattern.Value.ValueOrDefault;
        }
        catch (Exception error) when (!snapshot || !IsAcquisitionLimit(error)) { /* unsupported */ }
        return null;
    }

    private static string TextState(AutomationElement element, bool snapshot, bool bounded = false)
    {
        try
        {
            if (element.Patterns.Text.TryGetPattern(out var pattern))
                return bounded
                    ? ReadWholeRange(pattern.DocumentRange, DiscoveryResponseJson.MaximumObservationFrameBytes + 1) ?? throw new InvalidOperationException("Text extent is unknown.")
                    : ReadRange(pattern.DocumentRange, snapshot);
        }
        catch (Exception error) when ((!snapshot || !IsAcquisitionLimit(error)) &&
            (!bounded || error is not NativeTextLimitException))
        { /* fallback to name */ }
        return SafeString(() => element.Name);
    }

    private static JsonObject WindowState(
        AutomationElement element, Dictionary<IntPtr, AutomationElement>? windows, int boundProcessId)
    {
        var state = new JsonObject
        {
            ["title"] = "",
            ["automation_id"] = "",
        };
        if (windows is null ||
            !ElementCommands.TryResolveOwningTopLevelHwnd(element, windows.Keys, out var handle) ||
            !windows.TryGetValue(handle, out var window) ||
            ElementCommands.GetWindowThreadProcessId(handle, out var nativeProcessId) == 0 ||
            nativeProcessId != (uint)boundProcessId)
            return state;

        state["title"] = SafeString(() => window.Name);
        state["automation_id"] = SafeString(() => window.AutomationId);
        return state;
    }

    private static bool IsFocused(AutomationElement element, UIA3Automation automation)
    {
        try
        {
            var focused = automation.FocusedElement();
            if (focused is null)
                return false;
            var focusedRuntimeId = RuntimeId(focused);
            var elementRuntimeId = RuntimeId(element);
            return focusedRuntimeId is not null &&
                   elementRuntimeId is not null &&
                   focusedRuntimeId.SequenceEqual(elementRuntimeId);
        }
        catch
        {
            return false;
        }
    }

    private static int[]? RuntimeId(AutomationElement element)
    {
        try { return element.Properties.RuntimeId.ValueOrDefault; }
        catch { return null; }
    }

    private static string ElementId(AutomationElement element)
    {
        var automationId = SafeString(() => element.AutomationId);
        if (!string.IsNullOrWhiteSpace(automationId))
            return automationId;
        var name = SafeString(() => element.Name);
        if (!string.IsNullOrWhiteSpace(name))
            return $"{SafeString(() => element.ControlType.ToString())}:{name}";
        return SafeString(() => element.ControlType.ToString());
    }

    private static JsonArray ToArray(IEnumerable<string> values)
    {
        var array = new JsonArray();
        foreach (var value in values)
            array.Add(value);
        return array;
    }

    private static string SafeString(Func<string?> read)
    {
        try { return read() ?? ""; }
        catch { return ""; }
    }

    private static bool SafeBool(Func<bool> read)
    {
        try { return read(); }
        catch { return false; }
    }
}
