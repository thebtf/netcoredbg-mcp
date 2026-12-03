using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>
/// The two released read-only focus observations as data: their names, the accepted
/// read action, the release's reason texts, and the payloads a client sees. Kept free
/// of UI Automation and Win32 so both native backends and the host share one
/// definition, and so the shapes can be checked without a desktop.
///
/// Nothing here moves focus. A focused element belongs to this route's observation only
/// when the caller has already established that it is in the bound process and inside
/// the selected owned root; every other case has one released answer — the empty
/// focused-element payload, or an assert with <c>actual: null</c> — so another process's
/// or another window's control identity has no path to a caller through it.
/// </summary>
internal static class NativeUiFocusObservation
{
    internal const string ToolFocus = "ui_focus";
    internal const string ToolFocusedElement = "ui_get_focused_element";
    internal const string AcceptedAction = "assert";

    internal const string UnknownActionReason = "unknown focus action";
    internal const string UnknownActionNextStep = "Use ui_focus(action=\"assert\") for read-only focus proof.";
    internal const string InvalidSelectorReason = "invalid selector";
    internal const string FocusMatchedReason = "focus matched";
    internal const string FocusOutsideReason = "focus outside selector";
    internal const string SelectorMissReason = "selector not found";
    internal const string SelectorMissNextStep = "Inspect the fixture UI tree and update the selector.";
    internal const string UnsupportedBackend = "pywinauto";
    internal const string UnsupportedAssertReason =
        "FlaUI bridge required for focus assertion evidence. " +
        "The pywinauto backend cannot prove focus containment safely.";

    /// <summary>Released focus selector keys, in the order the release projects them.</summary>
    internal static readonly string[] SelectorKeys = ["automation_id", "name", "control_type", "root_id", "xpath"];

    /// <summary>Released <c>_bounded_focus_result</c> allowlist, in the release's order.</summary>
    private static readonly string[] BoundedKeys =
    [
        "status", "focused", "reason", "unsupported", "backend", "expected", "actual", "requested", "accepted",
        "next_step", "error",
    ];

    /// <summary>Released <c>_strip_unbounded_evidence_value</c> keys.</summary>
    private static readonly string[] UnboundedKeys = ["full_tree", "raw_tree", "ui_tree", "window_tree"];

    /// <summary>Released <c>_is_selector_miss</c> reason markers.</summary>
    private static readonly string[] MissMarkers =
    [
        "not found", "not_found", "no element", "no such element", "no matching element", "selector not found",
        "unable to find",
    ];

    /// <summary>Released <c>IsSameOrDescendant</c> ancestor cap.</summary>
    internal const int MaximumAncestorDepth = 50;

    /// <summary>What one focus read may conclude about a single observed element.</summary>
    internal enum FocusScope
    {
        /// <summary>Proven outside this route's root: answered as absence.</summary>
        Absent,

        /// <summary>Inside the bound process and the selected root: may be published.</summary>
        Admitted,

        /// <summary>
        /// Neither proven nor disproven. Answering "absent" would claim there is no focus
        /// inside the root when there may be, so the observation is refused instead.
        /// </summary>
        Undecidable,
    }

    /// <summary>
    /// The released safety decision, with each witness kept separate so an unread one is
    /// never mistaken for a negative: a proven foreign process or a proven separate root
    /// is absent, a proven bound-and-inside element is admitted, and anything unreadable
    /// on the way is undecidable rather than a quiet absence.
    /// </summary>
    internal static FocusScope ScopeOf(bool? inBoundProcess, bool? contentOfRoot)
    {
        if (inBoundProcess == false || contentOfRoot == false)
            return FocusScope.Absent;
        if (inBoundProcess is null || contentOfRoot is null)
            return FocusScope.Undecidable;
        return FocusScope.Admitted;
    }

    /// <summary>
    /// Released <c>IsSameOrDescendant</c>: the expected runtime identity appears in the
    /// focused element's own ancestor chain. The chain is built and bounded by the caller,
    /// which never walks past the selected root.
    /// </summary>
    internal static bool IsSameOrDescendant(IReadOnlyList<int[]> chain, IReadOnlyList<int> expected)
    {
        foreach (var ancestor in chain)
        {
            if (ancestor.Length == expected.Count && ancestor.AsSpan().SequenceEqual(expected.ToArray()))
                return true;
        }

        return false;
    }

    /// <summary>Released payload for an action outside the one read-only action.</summary>
    internal static JsonObject UnknownAction(string? action) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = UnknownActionReason,
        ["action"] = action ?? string.Empty,
        ["accepted_actions"] = new JsonArray(AcceptedAction),
        ["next_step"] = UnknownActionNextStep,
    };

    /// <summary>Released payload for a call without any selector criterion.</summary>
    internal static JsonObject InvalidSelector() => new()
    {
        ["status"] = "FAIL",
        ["reason"] = InvalidSelectorReason,
    };

    /// <summary>
    /// Released bridge-less assert answer. The fallback backend cannot prove focus
    /// containment, so the assert is refused rather than approximated.
    /// </summary>
    internal static JsonObject UnsupportedAssert() => new()
    {
        ["status"] = "UNSUPPORTED",
        ["unsupported"] = true,
        ["backend"] = UnsupportedBackend,
        ["reason"] = UnsupportedAssertReason,
    };

    /// <summary>
    /// Released assert answer. Nothing is published unless the caller admitted the
    /// focused element: an unadmitted one leaves <c>actual</c> null and the status FAIL,
    /// so a mis-wired caller cannot turn a foreign control into focus evidence.
    /// </summary>
    internal static JsonObject AssertResult(JsonObject expected, JsonObject? admittedActual, bool matched) => new()
    {
        ["status"] = matched ? "PASS" : "FAIL",
        ["focused"] = matched,
        ["reason"] = matched ? FocusMatchedReason : FocusOutsideReason,
        ["expected"] = expected.DeepClone(),
        ["actual"] = admittedActual?.DeepClone(),
    };

    /// <summary>Released focused-element absence shape.</summary>
    internal static JsonObject EmptyFocusedElement() => new()
    {
        ["found"] = false,
        ["focused"] = false,
        ["automationId"] = string.Empty,
        ["name"] = string.Empty,
        ["controlType"] = string.Empty,
        ["className"] = string.Empty,
        ["value"] = string.Empty,
        ["rect"] = new JsonObject
        {
            ["x"] = 0,
            ["y"] = 0,
            ["width"] = 0,
            ["height"] = 0,
        },
    };

    /// <summary>
    /// Released focused-element shape for an admitted element: the element info the
    /// backend already projects, plus the focus flag and the value its provider answered.
    /// </summary>
    internal static JsonObject FocusedElement(JsonObject element, string? value)
    {
        var result = element.DeepClone().AsObject();
        result["focused"] = true;
        result["value"] = value ?? string.Empty;
        return result;
    }

    // The pinned pywinauto path reads iface_value.Value, which the typed COM interface
    // does not expose (it has CurrentValue). The released field stays empty.
    internal static JsonObject FocusedElementFields(string? name, string? automationId, string? controlType) => new()
    {
        ["name"] = name ?? string.Empty,
        ["automationId"] = automationId ?? string.Empty,
        ["controlType"] = controlType ?? string.Empty,
        ["value"] = string.Empty,
    };

    /// <summary>
    /// Released <c>_bounded_focus_result</c>: the allowlisted answer keys, a defaulted
    /// PASS, and the caller's selector. Rebuilt rather than mutated so a backend object
    /// can never carry an unlisted field to a caller.
    /// </summary>
    internal static JsonObject Bounded(JsonObject result, JsonObject? selector)
    {
        var bounded = new JsonObject();
        foreach (var key in BoundedKeys)
        {
            if (result.TryGetPropertyValue(key, out var value))
                bounded[key] = Strip(value);
        }

        if (!bounded.ContainsKey("status"))
            bounded["status"] = "PASS";
        if (selector is not null)
            bounded["selector"] = selector.DeepClone();
        return bounded;
    }

    /// <summary>
    /// Released <c>_selector_blocked</c> envelope for a selector the backend could not
    /// resolve. The backend's own failure is carried as the released inner
    /// <c>{status: BLOCKED, reason}</c>, exactly as the release reports the exception it
    /// raised for a missing element.
    /// </summary>
    internal static JsonObject SelectorMiss(JsonObject selector, string reason)
    {
        var keys = new JsonArray();
        foreach (var key in SelectorKeys)
            keys.Add(key);
        return new JsonObject
        {
            ["status"] = "BLOCKED",
            ["reason"] = SelectorMissReason,
            ["requested"] = new JsonObject { ["selector"] = selector.DeepClone() },
            ["accepted"] = new JsonObject { ["selector_keys"] = keys },
            ["next_step"] = SelectorMissNextStep,
            ["result"] = new JsonObject
            {
                ["status"] = "BLOCKED",
                ["reason"] = reason,
            },
        };
    }

    /// <summary>Released <c>_selector</c>: only the criteria the caller actually supplied.</summary>
    internal static JsonObject Selector(JsonObject arguments)
    {
        var selector = new JsonObject();
        foreach (var key in SelectorKeys)
        {
            if (arguments[key] is JsonValue value && value.TryGetValue<string>(out var text) &&
                !string.IsNullOrEmpty(text))
            {
                selector[key] = text;
            }
        }

        return selector;
    }

    /// <summary>
    /// The released <c>ui_focus</c> argument bag: the one read action plus selector
    /// criteria, with no unknown property and no criterion the backend cannot search by.
    /// </summary>
    internal static bool FitsFocusArguments(JsonObject arguments) =>
        arguments.All(property => SelectorKeys.Contains(property.Key, StringComparer.Ordinal) ||
                                  string.Equals(property.Key, "action", StringComparison.Ordinal)) &&
        arguments["action"] is JsonValue action && action.TryGetValue<string>(out var text) &&
        string.Equals(text, AcceptedAction, StringComparison.Ordinal);

    /// <summary>Released <c>_is_selector_miss</c> reason test.</summary>
    internal static bool IsSelectorMiss(string? reason)
    {
        if (string.IsNullOrEmpty(reason))
            return false;
        var lowered = reason.ToLowerInvariant();
        foreach (var marker in MissMarkers)
        {
            if (lowered.Contains(marker, StringComparison.Ordinal))
                return true;
        }

        return false;
    }

    private static JsonNode? Strip(JsonNode? value)
    {
        switch (value)
        {
            case JsonObject record:
                var copy = new JsonObject();
                foreach (var property in record)
                {
                    if (UnboundedKeys.Contains(property.Key, StringComparer.Ordinal))
                        continue;
                    copy[property.Key] = Strip(property.Value);
                }

                return copy;
            case JsonArray list:
                var items = new JsonArray();
                foreach (var item in list)
                    items.Add(Strip(item));
                return items;
            default:
                return value?.DeepClone();
        }
    }
}
