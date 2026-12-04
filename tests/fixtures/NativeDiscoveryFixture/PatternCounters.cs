using System.Text.Json.Nodes;

namespace NativeDiscoveryFixture;

public sealed class PatternCounters
{
    private int _checked, _unchecked, _expanded, _collapsed, _valueChanges, _selectionChanges, _invocations, _pointerPresses, _replacementInvocations;

    public static bool EdgeSceneEnabled => Environment.GetEnvironmentVariable("NATIVE_DISCOVERY_PATTERN_EDGES") == "1";

    public static JsonObject EdgeState(bool? triState, int transitions, double readOnlyValue, int pointerDown, int keyDown) => new()
    {
        ["triState"] = triState switch { true => "On", false => "Off", null => "Indeterminate" },
        ["triTransitions"] = transitions,
        ["readOnlyValue"] = readOnlyValue,
        ["pointerDown"] = pointerDown,
        ["keyDown"] = keyDown,
    };

    public void ToggleChanged(bool value) { if (value) ++_checked; else ++_unchecked; }
    public void ExpansionChanged(bool value) { if (value) ++_expanded; else ++_collapsed; }
    public void ValueChanged() => ++_valueChanges;
    public void SelectionChanged() => ++_selectionChanges;
    public void Invoked() => ++_invocations;
    public void ReplacementInvoked() => ++_replacementInvocations;
    public void PointerPressed() => ++_pointerPresses;

    public JsonObject Observe(bool checkedValue, bool expanded, double value, IEnumerable<int> selectedIndices)
    {
        var selected = new JsonArray();
        foreach (var index in selectedIndices) selected.Add(index);
        return new JsonObject
        {
            ["checked"] = checkedValue,
            ["expanded"] = expanded,
            ["value"] = value,
            ["selected"] = selected,
            ["checkedCount"] = _checked,
            ["uncheckedCount"] = _unchecked,
            ["expandedCount"] = _expanded,
            ["collapsedCount"] = _collapsed,
            ["valueChangedCount"] = _valueChanges,
            ["selectionChangedCount"] = _selectionChanges,
            ["invokeCount"] = _invocations,
            ["buttonPointerCount"] = _pointerPresses,
            ["replacementInvokeCount"] = _replacementInvocations,
        };
    }
}
