using System.Text;
using System.Text.Json.Nodes;

namespace FlaUIBridge.Commands;

/// <summary>
/// One ordered text strategy of the released multi-strategy reader. The order and the
/// CLR-name substitution are data, so both backends execute the same rule and a test can
/// replay it without a provider.
/// </summary>
internal readonly record struct TextStrategy(string Source, bool SubstitutesDescendantsForClrName);

/// <summary>
/// The two read-only provider tools as the installed release publishes them:
/// <c>ui_property</c> and <c>ui_read_text</c>. This file holds the published schema, the
/// argument shape, the named property map, the ordered text strategies and the exact
/// released payloads. Every member is pure — no UI Automation call, no window, no
/// process — so the same file is compiled into the bridge, the standalone host and the
/// contract tests.
///
/// Nothing here reflects over an arbitrary member: a property name outside
/// <see cref="FieldNames"/> is answered with a null value, exactly as the release answers
/// a key the element dictionary does not publish.
/// </summary>
internal static class NativeUiPropertyContract
{
    internal const string ToolProperty = "ui_property";
    internal const string ToolText = "ui_read_text";
    internal const string ReadAction = "read";

    /// <summary>The released selector bound: characters, not UTF-16 units.</summary>
    internal const int MaximumScalars = 256;

    internal const string SchemaProperty = """{"properties":{"action":{"title":"Action","type":"string"},"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"control_type":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Control Type"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"property":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Property"},"property_name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Property Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"required":["action"],"title":"ui_propertyArguments","type":"object"}""";

    internal const string SchemaText = """{"properties":{"automation_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Automation Id"},"name":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Name"},"root_id":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Root Id"},"xpath":{"anyOf":[{"type":"string"},{"type":"null"}],"default":null,"title":"Xpath"}},"title":"ui_read_textArguments","type":"object"}""";

    internal const string DescriptionProperty =
        "Read bounded UI property evidence without mutation side effects.";

    /// <summary>The released docstring, line for line.</summary>
    internal const string DescriptionText = """
        Read text content from a UI element using multi-strategy extraction.

                Tries 5 strategies in order: ValuePattern → TextPattern → Name →
                LegacyIAccessible → visible text descendants. The response includes
                which strategy provided the text (source field).

                When the primary text looks like a CLR type name (e.g., "Namespace.Class"),
                automatically falls back to visible descendant text.

                Args:
                    automation_id: AutomationId property
                    name: Element's Name/Title property
                    root_id: Optional AutomationId to scope search to a subtree
                    xpath: Optional XPath expression (FlaUI backend only)
                
        """;

    internal const string SelectorMissReason = "selector not found";
    internal const string SelectorNextStep = "Inspect the fixture UI tree and update the selector.";
    internal const string InvalidPropertyNextStep = "Provide property or property_name to read.";
    internal const string UnknownActionNextStep =
        "Use ui_property(action=\"read\") for read-only property evidence.";

    /// <summary>The released <c>_accepted_property_names()</c> list, in order.</summary>
    internal static readonly string[] AcceptedPropertyNames =
        ["AutomationId", "Name", "ControlType", "ClassName", "Text", "Value", "ValueText"];

    /// <summary>The released <c>_TEXT_PROPERTY_NAMES</c>: answered by the text strategies.</summary>
    internal static readonly string[] TextPropertyNames = ["text", "value", "valuetext"];

    /// <summary>
    /// The published selector keys, in the released <c>_selector_blocked</c> order.
    /// </summary>
    internal static readonly string[] SelectorKeys = ["automation_id", "name", "control_type", "root_id", "xpath"];

    /// <summary>
    /// FlaUI profile order — released <c>ExtractText</c>: ValuePattern, TextPattern, Name
    /// (with the CLR type-name substitution), LegacyIAccessible, visible text descendants.
    /// </summary>
    internal static readonly TextStrategy[] BridgeStrategies =
    [
        new("ValuePattern", false),
        new("TextPattern", false),
        new("Name", true),
        new("LegacyIAccessible.Name", false),
        new("LegacyIAccessible.Value", false),
        new("TextDescendants", false),
    ];

    /// <summary>
    /// pywinauto profile order — released <c>extract_text</c>: ValuePattern, Name,
    /// WindowText, LegacyIAccessible, visible text descendants. The release does not try
    /// TextPattern on this backend, so this profile never reads a document range.
    /// <see cref="FallbackWindowTextUnavailable"/> records the one label this route does
    /// not emit.
    /// </summary>
    internal static readonly TextStrategy[] FallbackStrategies =
    [
        new("ValuePattern", false),
        new("Name", false),
        new("LegacyIAccessible.Name", false),
        new("LegacyIAccessible.Value", false),
        new("TextDescendants", false),
    ];

    /// <summary>
    /// The released pywinauto reader asks the wrapper for its window text, which is the
    /// Win32 text of the element's own handle. This route reads only UIA properties: a
    /// WM_GETTEXT send would be a cross-process message to the debuggee, which the read
    /// path does not do. Where an element's window text differs from its UIA Name this
    /// route therefore reports the Name strategy instead of inventing a second value.
    /// </summary>
    internal const string FallbackWindowTextUnavailable = "WindowText";

    /// <summary>
    /// The named read-only property map: the keys the published element dictionary
    /// carries. A property is resolved through its released alias and then read by name —
    /// exact first, then case-insensitively — and every other name has no value.
    /// </summary>
    internal static readonly string[] FieldNames =
    [
        "found", "automationId", "name", "controlType", "className", "rect",
        "rectangle", "isEnabled", "isVisible", "hasKeyboardFocus", "childCount", "patterns",
    ];

    private static readonly string[] PropertyArguments =
    [
        "action", "property", "property_name", "automation_id", "name", "control_type", "root_id", "xpath",
    ];

    private static readonly string[] TextArguments = ["automation_id", "name", "root_id", "xpath"];

    /// <summary>
    /// The released <c>ui_property</c> argument names, in schema order. The host admits
    /// exactly these keys, so a client cannot reach an unpublished argument.
    /// </summary>
    internal static IReadOnlyList<string> PropertyArgumentNames => PropertyArguments;

    /// <summary>The released <c>ui_read_text</c> argument names. It has no control_type.</summary>
    internal static IReadOnlyList<string> TextArgumentNames => TextArguments;

    /// <summary>
    /// The published argument surface of one read tool. <c>ui_read_text</c> does not
    /// publish <c>control_type</c>, so an admission check built on this list refuses it
    /// instead of dropping it silently.
    /// </summary>
    internal static IReadOnlyList<string> ArgumentNames(string tool) =>
        string.Equals(tool, ToolProperty, StringComparison.Ordinal) ? PropertyArguments : TextArguments;

    internal static bool Publishes(string tool, string argument) =>
        ArgumentNames(tool).Contains(argument, StringComparer.Ordinal);

    internal static bool TryReadArguments(string tool, JsonObject arguments, out PropertyRequest property,
        out TextRequest text)
    {
        property = default;
        text = default;
        if (string.Equals(tool, ToolProperty, StringComparison.Ordinal))
            return TryReadPropertyArguments(arguments, out property);
        return string.Equals(tool, ToolText, StringComparison.Ordinal) &&
               TryReadTextArguments(arguments, out text);
    }

    /// <summary>
    /// Reads the <c>ui_property</c> argument bag. A value is accepted exactly where the
    /// released model accepts it: an optional textual argument may be absent, null or a
    /// string (including an empty one, which the release then treats as not supplied);
    /// only <c>action</c> must be present.
    /// </summary>
    internal static bool TryReadPropertyArguments(JsonObject arguments, out PropertyRequest request)
    {
        request = default;
        if (!Whitelist(arguments, PropertyArguments) ||
            !OptionalScalar(arguments, "action", out var action) || action is null ||
            !OptionalScalar(arguments, "property", out var property) ||
            !OptionalScalar(arguments, "property_name", out var propertyName) ||
            !OptionalScalar(arguments, "automation_id", out var automationId) ||
            !OptionalScalar(arguments, "name", out var name) ||
            !OptionalScalar(arguments, "control_type", out var controlType) ||
            !OptionalScalar(arguments, "root_id", out var rootId) ||
            !OptionalScalar(arguments, "xpath", out var xpath))
        {
            return false;
        }

        request = new PropertyRequest(action, First(propertyName, property), automationId, name, controlType,
            rootId, xpath);
        return true;
    }

    internal static bool TryReadTextArguments(JsonObject arguments, out TextRequest request)
    {
        request = default;
        if (!Whitelist(arguments, TextArguments) ||
            !OptionalScalar(arguments, "automation_id", out var automationId) ||
            !OptionalScalar(arguments, "name", out var name) ||
            !OptionalScalar(arguments, "root_id", out var rootId) ||
            !OptionalScalar(arguments, "xpath", out var xpath))
        {
            return false;
        }

        request = new TextRequest(automationId, name, rootId, xpath);
        return true;
    }

    /// <summary>
    /// The released order of the three pre-backend refusals: an action that is not
    /// <c>read</c>, then an empty property, then a selector with no criterion. Each is a
    /// <c>FAIL</c> data payload, never an exception. Returns null when the read may run.
    /// </summary>
    internal static JsonObject? PropertyInputPayload(JsonObject arguments) =>
        TryReadPropertyArguments(arguments, out var request) ? PropertyInputPayload(request) : null;

    internal static JsonObject? PropertyInputPayload(PropertyRequest request)
    {
        if (request.Action is null || !string.Equals(request.Action, ReadAction, StringComparison.Ordinal))
            return UnknownAction(request.Action ?? string.Empty);
        if (string.IsNullOrEmpty(request.Property))
            return InvalidProperty();
        return HasCriterion(request.AutomationId, request.Name, request.ControlType, request.RootId, request.XPath)
            ? null
            : InvalidSelector();
    }

    internal static JsonObject UnknownAction(string action) => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "unknown property action",
        ["action"] = action,
        ["accepted_actions"] = new JsonArray(ReadAction),
        ["next_step"] = UnknownActionNextStep,
    };

    internal static JsonObject InvalidProperty()
    {
        var accepted = new JsonArray();
        foreach (var name in AcceptedPropertyNames)
            accepted.Add(name);
        return new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "invalid property",
            ["accepted_properties"] = accepted,
            ["next_step"] = InvalidPropertyNextStep,
        };
    }

    internal static JsonObject InvalidSelector() => new()
    {
        ["status"] = "FAIL",
        ["reason"] = "invalid selector",
    };

    /// <summary>The released <c>_selector()</c> bag: only the criteria actually supplied.</summary>
    internal static JsonObject Selector(PropertyRequest request) => Selector(request.AutomationId, request.Name,
        request.ControlType, request.RootId, request.XPath);

    internal static JsonObject Selector(TextRequest request) => Selector(request.AutomationId, request.Name, null,
        request.RootId, request.XPath);

    internal static JsonObject Selector(string? automationId, string? name, string? controlType, string? rootId,
        string? xpath)
    {
        var selector = new JsonObject();
        if (!string.IsNullOrEmpty(automationId))
            selector["automation_id"] = automationId;
        if (!string.IsNullOrEmpty(name))
            selector["name"] = name;
        if (!string.IsNullOrEmpty(controlType))
            selector["control_type"] = controlType;
        if (!string.IsNullOrEmpty(rootId))
            selector["root_id"] = rootId;
        if (!string.IsNullOrEmpty(xpath))
            selector["xpath"] = xpath;
        return selector;
    }

    /// <summary>
    /// One bounded <c>ui_property</c> payload: the bounded backend result, then the
    /// requested property, the value read for it, its source when the text strategies
    /// answered, and the selector that was requested.
    /// </summary>
    internal static JsonObject PropertyResult(JsonObject selector, string property, JsonNode? value,
        string? source, JsonObject? backend = null)
    {
        var result = backend is null ? new JsonObject() : Bounded(backend);
        if (!result.ContainsKey("status"))
            result["status"] = "PASS";
        result["property"] = property;
        result["value"] = value?.DeepClone();
        if (source is not null)
            result["source"] = source;
        result["selector"] = selector.DeepClone();
        return result;
    }

    /// <summary>The released <c>ui_read_text</c> payload: the backend text and its source, nothing else.</summary>
    internal static JsonObject ReadTextPayload(string text, string source) => new()
    {
        ["text"] = text,
        ["source"] = source,
    };

    /// <summary>
    /// The released <c>_selector_blocked</c> payload: a miss the release reports as
    /// <c>BLOCKED</c> with no evidence instead of an empty element. The nested result is
    /// the bounded backend row, so it differs by profile exactly as the release does.
    /// </summary>
    internal static JsonObject SelectorBlocked(JsonObject selector, JsonObject backendRow)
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
            ["next_step"] = SelectorNextStep,
            ["result"] = Bounded(backendRow),
        };
    }

    internal static bool IsTextProperty(string property)
    {
        foreach (var candidate in TextPropertyNames)
        {
            if (string.Equals(candidate, property, StringComparison.OrdinalIgnoreCase))
                return true;
        }

        return false;
    }

    /// <summary>
    /// The released <c>_PROPERTY_KEY_ALIASES</c> projection: an accepted name resolves to
    /// the element field it reads. A name outside the map resolves to nothing, so a row
    /// key this tool does not publish can never be reached.
    /// </summary>
    internal static string? FieldName(string property)
    {
        var field = property.ToLowerInvariant() switch
        {
            "automationid" or "automation_id" => "automationId",
            "controltype" or "control_type" => "controlType",
            "classname" or "class_name" => "className",
            _ => property,
        };
        foreach (var name in FieldNames)
        {
            if (string.Equals(name, field, StringComparison.OrdinalIgnoreCase))
                return name;
        }

        return null;
    }

    /// <summary>
    /// One property value from a published element dictionary: the released
    /// <c>_property_value</c> lookup, exact key first and then case-insensitively, over
    /// the closed set of row keys this tool publishes. A name outside that set has no
    /// value — no arbitrary member is ever read, and nothing is fabricated.
    /// </summary>
    internal static JsonNode? PublishedValue(JsonObject element, string property)
    {
        if (FieldName(property) is not { } field)
            return null;
        if (element.TryGetPropertyValue(field, out var exact))
            return exact?.DeepClone();
        foreach (var pair in element)
        {
            if (string.Equals(pair.Key, field, StringComparison.OrdinalIgnoreCase))
                return pair.Value?.DeepClone();
        }

        return null;
    }

    /// <summary>
    /// Executes one ordered strategy list. The first non-empty answer wins; a name that
    /// looks like a CLR type name is replaced by the element's visible descendant text
    /// when that text exists, exactly as the release does. An element with no text at all
    /// is the released empty result with source <c>None</c>, not a failure.
    /// </summary>
    internal static (string Text, string Source) ReadFirstText(IReadOnlyList<TextStrategy> strategies,
        Func<string, string?> read, Func<string?> readDescendants)
    {
        foreach (var strategy in strategies)
        {
            var value = string.Equals(strategy.Source, DescendantsSource, StringComparison.Ordinal)
                ? readDescendants()
                : read(strategy.Source);
            if (string.IsNullOrEmpty(value))
                continue;
            if (strategy.SubstitutesDescendantsForClrName && IsLikelyClrTypeName(value))
            {
                var descendants = readDescendants();
                if (!string.IsNullOrEmpty(descendants))
                    return (descendants, DescendantsSource);
            }

            return (value, strategy.Source);
        }

        return (string.Empty, "None");
    }

    internal static string ReadDescendantText<T>(T root, Func<T, T[]> children, Predicate<T> inScope, Func<T, string?> readText)
    {
        var pending = new Stack<T>();
        PushChildren(root);
        var texts = new List<string>();
        while (pending.TryPop(out var node))
        {
            if (!inScope(node)) continue;
            if (readText(node) is { Length: > 0 } text) texts.Add(text);
            PushChildren(node);
        }
        return string.Join(" ", texts);

        void PushChildren(T parent)
        {
            var siblings = children(parent);
            for (int index = siblings.Length - 1; index >= 0; --index)
                pending.Push(siblings[index]);
        }
    }

    /// <summary>The released source label for text joined from visible Text descendants.</summary>
    internal const string DescendantsSource = "TextDescendants";

    /// <summary>The released <c>IsLikelyCLRTypeName</c> rule.</summary>
    internal static bool IsLikelyClrTypeName(string text)
    {
        if (string.IsNullOrWhiteSpace(text) || text.Contains(' ') || !text.Contains('.'))
            return false;
        var segments = text.Split('.');
        if (segments.Length < 2)
            return false;
        foreach (var segment in segments)
        {
            if (segment.Length == 0 || !char.IsUpper(segment[0]))
                return false;
            foreach (var character in segment)
            {
                if (!char.IsLetterOrDigit(character) && character != '_')
                    return false;
            }
        }

        return true;
    }

    internal static bool HasCriterion(string? automationId, string? name, string? controlType, string? rootId,
        string? xpath) =>
        !string.IsNullOrEmpty(automationId) || !string.IsNullOrEmpty(name) ||
        !string.IsNullOrEmpty(controlType) || !string.IsNullOrEmpty(rootId) || !string.IsNullOrEmpty(xpath);

    /// <summary>
    /// The released selector bound: at most <see cref="MaximumScalars"/> characters and
    /// no control character. Counting UTF-16 units would refuse a long but legal selector.
    /// </summary>
    internal static bool FitsText(string value)
    {
        var scalars = 0;
        foreach (var rune in value.EnumerateRunes())
        {
            if (++scalars > MaximumScalars || Rune.IsControl(rune))
                return false;
        }

        return true;
    }

    /// <summary>
    /// The released <c>_bounded_property_backend_result</c>: only these keys survive from
    /// a backend row, so no whole-tree key can reach a client through this tool.
    /// </summary>
    internal static JsonObject Bounded(JsonObject backend)
    {
        var bounded = new JsonObject();
        foreach (var key in new[]
                 {
                     "status", "found", "reason", "error", "matched", "unsupported", "backend", "requested",
                     "accepted", "next_step", "source",
                 })
        {
            if (backend.TryGetPropertyValue(key, out var value))
                bounded[key] = value?.DeepClone();
        }

        return bounded;
    }

    private static string? First(string? preferred, string? fallback) =>
        string.IsNullOrEmpty(preferred) ? fallback : preferred;

    private static bool Whitelist(JsonObject arguments, string[] names) =>
        arguments.All(property => names.Contains(property.Key, StringComparer.Ordinal));

    private static bool OptionalScalar(JsonObject arguments, string name, out string? value)
    {
        value = null;
        if (!arguments.TryGetPropertyValue(name, out var node) || node is null)
            return true;
        if (node is not JsonValue scalar || !scalar.TryGetValue<string>(out var text) || !FitsText(text))
            return false;
        value = text;
        return true;
    }
}

/// <summary>One <c>ui_property</c> read, already within the released argument bounds.</summary>
internal readonly record struct PropertyRequest(
    string Action,
    string? Property,
    string? AutomationId,
    string? Name,
    string? ControlType,
    string? RootId,
    string? XPath);

/// <summary>One <c>ui_read_text</c> read, already within the released argument bounds.</summary>
internal readonly record struct TextRequest(
    string? AutomationId,
    string? Name,
    string? RootId,
    string? XPath);
