using System.Collections;
using System.Globalization;
using System.Reflection;
using System.Runtime.Loader;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.CodeSearch.Core.Tests;

namespace NetCoreDbg.Mcp.ExpressionProbe;

/// <summary>Raised when the installed engine cannot produce a row the reference dialect can describe.</summary>
internal sealed class ProbeFailure(string message) : Exception(message);

/// <summary>
/// Replays the pinned expression corpus against the shipped managed engines taken from an installed
/// package directory. Nothing is compiled against those engines: both assemblies are loaded by path and
/// every symbol is reached through reflection, so the probe cannot silently test a copy of its own.
/// </summary>
internal static class Program
{
    private const string CoreName = "NetCoreDbg.Mcp.CodeSearch.Core";
    private const string StatelessName = "NetCoreDbg.Mcp.Stateless";

    private static readonly UTF8Encoding StrictUtf8 = new(false, true);

    private static int Main(string[] arguments)
    {
        if (arguments.Length != 3)
        {
            Console.Error.WriteLine("usage: dotnet NativeExpressionProbe.dll INSTALLED_DIR CORPUS_JSON OUTPUT_JSON");
            return 2;
        }

        try
        {
            Run(arguments[0], arguments[1], arguments[2]);
            return 0;
        }
        catch (ProbeFailure failure)
        {
            Console.Error.WriteLine("PROBE_FAILED: " + failure.Message);
            return 1;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine("PROBE_CRASHED: " + error);
            return 1;
        }
    }

    private static void Run(string installedDirectory, string corpusPath, string outputPath)
    {
        var installed = RequireDirectory(installedDirectory, "installed package");
        var corpusFile = RequireFile(corpusPath, "corpus");
        var source = File.ReadAllBytes(corpusFile);
        var text = Decode(source);

        // Dependencies of the installed components must come from the installed package too, so the
        // probe cannot mix the package's engine with a different build of the same library.
        AssemblyLoadContext.Default.Resolving += (context, name) =>
        {
            var candidate = Path.Combine(installed, name.Name + ".dll");
            return File.Exists(candidate) ? context.LoadFromAssemblyPath(candidate) : null;
        };

        var core = LoadComponent(installed, CoreName);
        var stateless = LoadComponent(installed, StatelessName);

        Dictionary<string, object?> corpus;
        try
        {
            corpus = JsonLite.Object(JsonLite.Parse(text));
        }
        catch (FormatException error)
        {
            throw new ProbeFailure($"corpus '{corpusFile}' is not a JSON object: {error.Message}");
        }

        var documents = JsonPathDocuments(source);
        var pathCases = Cases(corpus, "jsonpath").ToList();
        if (documents.Count != pathCases.Count)
        {
            throw new ProbeFailure(
                $"corpus has {pathCases.Count} jsonpath cases but {documents.Count} document values");
        }

        var regex = new RegexEngine(core.Assembly);
        var jsonPath = new JsonPathEngine(stateless.Assembly);

        var regexRows = new SortedDictionary<string, JsonNode?>(StringComparer.Ordinal);
        foreach (var item in Cases(corpus, "regex"))
        {
            var entry = JsonLite.Object(item);
            var id = RequireId(entry, "regex");
            if (!regexRows.TryAdd(id, regex.Observe(id, entry)))
            {
                throw new ProbeFailure($"corpus repeats the regex case id '{id}'");
            }
        }

        var jsonPathRows = new SortedDictionary<string, JsonNode?>(StringComparer.Ordinal);
        for (var index = 0; index < pathCases.Count; index++)
        {
            var entry = JsonLite.Object(pathCases[index]);
            var id = RequireId(entry, "jsonpath");
            var (rawId, rawDocument) = documents[index];
            if (!string.Equals(rawId, id, StringComparison.Ordinal))
            {
                throw new ProbeFailure(
                    $"jsonpath case {index} reads as '{id}' but its raw corpus text reads as '{rawId}'");
            }

            if (!jsonPathRows.TryAdd(id, jsonPath.Observe(id, entry, rawDocument)))
            {
                throw new ProbeFailure($"corpus repeats the jsonpath case id '{id}'");
            }
        }

        var output = new JsonObject
        {
            ["sourceSha256"] = JsonValue.Create(SourceDigest(source)),
            ["assemblies"] = new JsonObject
            {
                ["core"] = Manifest(core),
                ["stateless"] = Manifest(stateless),
            },
            ["regex"] = Rows(regexRows),
            ["jsonpath"] = Rows(jsonPathRows),
        };

        var destination = Path.GetFullPath(outputPath);
        var directory = Path.GetDirectoryName(destination);
        if (!string.IsNullOrEmpty(directory))
        {
            Directory.CreateDirectory(directory);
        }

        File.WriteAllText(destination, JsonText.Render(output) + "\n", new UTF8Encoding(false));
        Console.Out.WriteLine($"PROBE_OK regex={regexRows.Count} jsonpath={jsonPathRows.Count}");
    }

    /// <summary>
    /// Each jsonpath case's id and its <c>document</c> as the raw corpus text. <see cref="JsonDocument" />
    /// validates and locates the value without decoding escapes, so an escaped lone surrogate and the
    /// original number text reach the engine exactly as the reference parser read them.
    /// </summary>
    private static List<(string? Id, string Document)> JsonPathDocuments(byte[] source)
    {
        JsonDocument document;
        try
        {
            document = JsonDocument.Parse(source);
        }
        catch (JsonException error)
        {
            throw new ProbeFailure($"corpus is not readable JSON: {error.Message}");
        }

        using (document)
        {
            if (document.RootElement.ValueKind != JsonValueKind.Object ||
                !document.RootElement.TryGetProperty("jsonpath", out var cases) ||
                cases.ValueKind != JsonValueKind.Array)
            {
                throw new ProbeFailure("corpus has no 'jsonpath' array");
            }

            var values = new List<(string? Id, string Document)>(cases.GetArrayLength());
            foreach (var item in cases.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Object)
                {
                    throw new ProbeFailure("a jsonpath case is not a JSON object");
                }

                var id = item.TryGetProperty("id", out var name) && name.ValueKind == JsonValueKind.String
                    ? name.GetString()
                    : null;
                if (!item.TryGetProperty("document", out var value))
                {
                    throw new ProbeFailure($"jsonpath case '{id}' has no 'document'");
                }

                values.Add((id, value.GetRawText()));
            }

            return values;
        }
    }

    /// <summary>SHA-256 of the corpus with CRLF folded to LF, as <c>native_expression_reference.py</c> does.</summary>
    private static string SourceDigest(byte[] source)
    {
        var normalized = source;
        if (Array.IndexOf(source, (byte)'\r') >= 0)
        {
            var folded = new List<byte>(source.Length);
            for (var index = 0; index < source.Length; index++)
            {
                if (source[index] == '\r' && index + 1 < source.Length && source[index + 1] == '\n')
                {
                    continue;
                }

                folded.Add(source[index]);
            }

            normalized = folded.ToArray();
        }

        return Convert.ToHexStringLower(SHA256.HashData(normalized));
    }

    private static JsonObject Manifest(Component component) => new()
    {
        ["name"] = JsonValue.Create(Path.GetFileName(component.Path)),
        ["sha256"] = JsonValue.Create(Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(component.Path)))),
    };

    private static string Decode(byte[] bytes)
    {
        try
        {
            return StrictUtf8.GetString(bytes);
        }
        catch (DecoderFallbackException error)
        {
            throw new ProbeFailure($"corpus is not valid UTF-8: {error.Message}");
        }
    }

    private static IEnumerable<object?> Cases(Dictionary<string, object?> corpus, string family) =>
        corpus.TryGetValue(family, out var value)
            ? JsonLite.Array(value)
            : throw new ProbeFailure($"corpus has no '{family}' array");

    private static string RequireId(Dictionary<string, object?> entry, string family) =>
        entry.TryGetValue("id", out var value) && value is string id && id.Length > 0
            ? id
            : throw new ProbeFailure($"a {family} case has no nonempty string 'id'");

    private static string RequireString(Dictionary<string, object?> entry, string name, string family, string id) =>
        entry.TryGetValue(name, out var value) && value is string text
            ? text
            : throw new ProbeFailure($"{family} case '{id}' has no string '{name}'");

    private static JsonObject Rows(SortedDictionary<string, JsonNode?> rows)
    {
        var node = new JsonObject();
        foreach (var pair in rows)
        {
            node[pair.Key] = pair.Value;
        }

        return node;
    }

    private static string RequireDirectory(string path, string description)
    {
        var full = Path.GetFullPath(path);
        return Directory.Exists(full)
            ? full
            : throw new ProbeFailure($"{description} directory is missing: {full}");
    }

    private static string RequireFile(string path, string description)
    {
        var full = Path.GetFullPath(path);
        return File.Exists(full)
            ? full
            : throw new ProbeFailure($"{description} file is missing: {full}");
    }

    private static Component LoadComponent(string installedDirectory, string name)
    {
        var path = Path.Combine(installedDirectory, name + ".dll");
        if (!File.Exists(path))
        {
            throw new ProbeFailure($"installed component assembly is missing: {path}");
        }

        Assembly assembly;
        try
        {
            assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
        }
        catch (Exception error) when (error is IOException or BadImageFormatException or FileLoadException)
        {
            throw new ProbeFailure($"installed component assembly '{path}' did not load: {error.Message}");
        }

        var location = assembly.Location;
        if (!IsInside(installedDirectory, location))
        {
            throw new ProbeFailure($"component '{name}' loaded from '{location}', not from '{installedDirectory}'");
        }

        if (!string.Equals(assembly.GetName().Name, name, StringComparison.Ordinal))
        {
            throw new ProbeFailure($"component file '{path}' declares assembly '{assembly.GetName().Name}'");
        }

        return new Component(path, assembly);
    }

    private static bool IsInside(string directory, string path)
    {
        if (path.Length == 0)
        {
            return false;
        }

        var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(directory)) + Path.DirectorySeparatorChar;
        return Path.GetFullPath(path).StartsWith(
            root, OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal);
    }

    private static Type RequireType(Assembly assembly, string name) =>
        assembly.GetType(name, throwOnError: false)
        ?? throw new ProbeFailure($"symbol '{name}' is missing from '{assembly.Location}'");

    private static MethodInfo RequireMethod(Type type, string name, params Type[] parameters) =>
        type.GetMethods(BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static | BindingFlags.Instance)
            .FirstOrDefault(method => method.Name == name && Signature(method, parameters))
        ?? throw new ProbeFailure(
            $"symbol '{type.FullName}.{name}({string.Join(", ", parameters.Select(parameter => parameter.Name))})' is missing");

    private static bool Signature(MethodInfo method, Type[] parameters)
    {
        var actual = method.GetParameters();
        if (actual.Length != parameters.Length)
        {
            return false;
        }

        for (var index = 0; index < parameters.Length; index++)
        {
            if (actual[index].ParameterType != parameters[index])
            {
                return false;
            }
        }

        return true;
    }

    private static object? Read(object instance, string name) =>
        (instance.GetType().GetProperty(name, BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance)
         ?? throw new ProbeFailure($"symbol '{instance.GetType().FullName}.{name}' is missing"))
        .GetValue(instance);

    private static object EnumMember(Type options, string name) =>
        Enum.GetNames(options).Contains(name, StringComparer.Ordinal)
            ? Enum.Parse(options, name)
            : throw new ProbeFailure($"'{options.FullName}' has no '{name}' member");

    private sealed record Component(string Path, Assembly Assembly);

    /// <summary>
    /// Public <c>PythonRegex</c> surface: <c>Compile(pattern, options, timeout)</c> and
    /// <c>Search(input, startIndex, timeout)</c>. A compile error becomes the reference "invalid" row; a
    /// search that throws or exceeds the bound has no reference row at all and fails the probe.
    /// </summary>
    private sealed class RegexEngine
    {
        private readonly MethodInfo _compile;
        private readonly MethodInfo _search;
        private readonly Type _refusal;
        private readonly object _none;
        private readonly object _ignoreCase;
        private readonly object _budget = TimeSpan.FromSeconds(30);

        internal RegexEngine(Assembly core)
        {
            var regex = RequireType(core, "NetCoreDbg.Mcp.CodeSearch.Core.PythonRegex");
            var options = RequireType(core, "NetCoreDbg.Mcp.CodeSearch.Core.PythonRegexOptions");
            _refusal = RequireType(core, "NetCoreDbg.Mcp.CodeSearch.Core.PythonRegexException");
            _compile = RequireMethod(regex, "Compile", typeof(string), options, typeof(TimeSpan?));
            _search = RequireMethod(regex, "Search", typeof(string), typeof(int), typeof(TimeSpan?));
            _none = EnumMember(options, "None");
            _ignoreCase = EnumMember(options, "IgnoreCase");
        }

        internal JsonObject Observe(string id, Dictionary<string, object?> entry)
        {
            var pattern = RequireString(entry, "pattern", "regex", id);
            var text = RequireString(entry, "text", "regex", id);
            var ignoreCase = false;
            if (entry.TryGetValue("ignoreCase", out var flag))
            {
                if (flag is not bool value)
                {
                    throw new ProbeFailure($"regex case '{id}' has a non-boolean 'ignoreCase'");
                }

                ignoreCase = value;
            }

            object compiled;
            try
            {
                compiled = _compile.Invoke(null, [pattern, ignoreCase ? _ignoreCase : _none, _budget])
                    ?? throw new ProbeFailure($"PythonRegex.Compile returned null for case '{id}'");
            }
            catch (TargetInvocationException wrapper) when (wrapper.InnerException is { } inner)
            {
                return Invalid(id, inner);
            }

            object? match;
            try
            {
                match = _search.Invoke(compiled, [text, 0, _budget]);
            }
            catch (TargetInvocationException wrapper) when (wrapper.InnerException is { } inner)
            {
                throw new ProbeFailure(
                    $"PythonRegex.Search failed for case '{id}': {inner.GetType().FullName}: {inner.Message}");
            }

            return match is null
                ? new JsonObject { ["status"] = "no_match" }
                : Matched(id, compiled, match);
        }

        private JsonObject Invalid(string id, Exception error)
        {
            if (!_refusal.IsInstanceOfType(error))
            {
                throw new ProbeFailure(
                    $"PythonRegex.Compile threw {error.GetType().FullName} for case '{id}': {error.Message}");
            }

            // The reference row carries CPython's exc.msg verbatim, not str(exc), which appends
            // "at position N" and a line/column suffix. Position is a code point offset.
            var reason = Read(error, "Reason") as string
                ?? throw new ProbeFailure($"PythonRegexException.Reason is not a string for case '{id}'");
            var position = Read(error, "Position");
            return new JsonObject
            {
                ["status"] = "invalid",
                ["message"] = JsonValue.Create(reason),
                ["position"] = position is int offset ? JsonValue.Create(offset) : null,
            };
        }

        private static JsonObject Matched(string id, object compiled, object match)
        {
            if (Read(compiled, "Groups") is not int declared)
            {
                throw new ProbeFailure($"PythonRegex.Groups is not an int for case '{id}'");
            }

            var groups = Items(Read(match, "Groups"), id);
            if (groups.Count != declared)
            {
                throw new ProbeFailure(
                    $"case '{id}' declares {declared} capturing groups but returned {groups.Count} captures");
            }

            var values = new JsonArray();
            var spans = new JsonArray();
            foreach (var group in groups)
            {
                if (group is null)
                {
                    values.Add(null);
                    spans.Add(new JsonArray(JsonValue.Create(-1), JsonValue.Create(-1)));
                    continue;
                }

                values.Add(JsonValue.Create(Text(group, "Value", id)));
                spans.Add(new JsonArray(
                    JsonValue.Create(Number(group, "Index", id)), JsonValue.Create(Number(group, "End", id))));
            }

            var named = new JsonObject();
            foreach (var pair in Pairs(Read(match, "NamedGroups"), id))
            {
                named[pair.Key] = pair.Value is null ? null : JsonValue.Create(Text(pair.Value, "Value", id));
            }

            return new JsonObject
            {
                ["status"] = "match",
                ["text"] = JsonValue.Create(Text(match, "Value", id)),
                ["span"] = new JsonArray(
                    JsonValue.Create(Number(match, "Index", id)), JsonValue.Create(Number(match, "End", id))),
                ["groups"] = values,
                ["groupSpans"] = spans,
                ["named"] = named,
            };
        }

        private static List<object?> Items(object? collection, string id)
        {
            if (collection is not IEnumerable sequence)
            {
                throw new ProbeFailure($"captures of case '{id}' are not enumerable");
            }

            var items = new List<object?>();
            foreach (var item in sequence)
            {
                items.Add(item);
            }

            return items;
        }

        private static List<KeyValuePair<string, object?>> Pairs(object? dictionary, string id)
        {
            if (dictionary is not IEnumerable sequence)
            {
                throw new ProbeFailure($"named groups of case '{id}' are not enumerable");
            }

            var pairs = new List<KeyValuePair<string, object?>>();
            foreach (var item in sequence)
            {
                if (item is null)
                {
                    throw new ProbeFailure($"named groups of case '{id}' contain a null entry");
                }

                var type = item.GetType();
                var key = type.GetProperty("Key")?.GetValue(item) as string
                    ?? throw new ProbeFailure($"a named group of case '{id}' has no string key");
                pairs.Add(new KeyValuePair<string, object?>(key, type.GetProperty("Value")?.GetValue(item)));
            }

            return pairs;
        }

        private static int Number(object instance, string name, string id) =>
            Read(instance, name) is int value
                ? value
                : throw new ProbeFailure($"'{instance.GetType().FullName}.{name}' is not an int for case '{id}'");

        private static string Text(object instance, string name, string id) =>
            Read(instance, name) as string
            ?? throw new ProbeFailure($"'{instance.GetType().FullName}.{name}' is not a string for case '{id}'");
    }

    /// <summary>
    /// Internal <c>LegacyJsonPath.Select(expression, document, token)</c> over a document parsed by the
    /// shipped <c>LegacySmokeJson.Read(ReadOnlySpan&lt;byte&gt;)</c>, which keeps an escaped lone surrogate
    /// and the original number text. Lexer and parser refusals become the reference "invalid" row; a bound
    /// the reference does not have, or an evaluation error it would have propagated, fails the probe.
    /// </summary>
    private sealed class JsonPathEngine
    {
        private readonly MethodInfo _select;
        private readonly Reader _read;

        internal JsonPathEngine(Assembly stateless)
        {
            var path = RequireType(stateless, "NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyJsonPath");
            _select = RequireMethod(path, "Select", typeof(string), typeof(JsonNode), typeof(CancellationToken));

            var json = RequireType(stateless, "NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeJson");
            var read = RequireMethod(json, "Read", typeof(ReadOnlySpan<byte>));
            // A by-ref-like parameter cannot travel through MethodInfo.Invoke; an exactly matching delegate can.
            Reader bound;
            try
            {
                bound = read.CreateDelegate<Reader>();
            }
            catch (ArgumentException error)
            {
                throw new ProbeFailure($"symbol '{json.FullName}.Read' cannot be bound: {error.Message}");
            }

            _read = bound;
        }

        internal JsonObject Observe(string id, Dictionary<string, object?> entry, string rawDocument)
        {
            var expression = RequireString(entry, "expression", "jsonpath", id);
            var document = ParseDocument(id, rawDocument);

            object? selected;
            try
            {
                selected = _select.Invoke(null, [expression, document, CancellationToken.None]);
            }
            catch (TargetInvocationException wrapper) when (wrapper.InnerException is { } inner)
            {
                return Refused(id, inner);
            }

            if (selected is not IEnumerable sequence)
            {
                throw new ProbeFailure($"LegacyJsonPath.Select returned no sequence for case '{id}'");
            }

            var matches = new List<JsonNode?>();
            foreach (var item in sequence)
            {
                matches.Add(item switch
                {
                    null => null,
                    JsonNode node => node,
                    _ => throw new ProbeFailure(
                        $"LegacyJsonPath.Select returned {item.GetType().FullName} for case '{id}'"),
                });
            }

            var array = new JsonArray();
            foreach (var match in matches)
            {
                array.Add(match?.DeepClone());
            }

            JsonNode? value = matches.Count switch
            {
                0 => null,
                1 => matches[0]?.DeepClone(),
                _ => new JsonArray(matches.Select(static match => match?.DeepClone()).ToArray()),
            };

            return new JsonObject { ["status"] = "selected", ["matches"] = array, ["value"] = value };
        }

        private JsonNode? ParseDocument(string id, string rawDocument)
        {
            var bytes = StrictUtf8.GetBytes(rawDocument);
            try
            {
                return _read(bytes);
            }
            catch (JsonException error)
            {
                throw new ProbeFailure($"jsonpath case '{id}' document is not readable JSON: {error.Message}");
            }
            catch (Exception error) when (error is FormatException or DecoderFallbackException)
            {
                throw new ProbeFailure($"jsonpath case '{id}' document could not be read: {error.Message}");
            }
        }

        private static JsonObject Refused(string id, Exception error)
        {
            switch (error.GetType().Name)
            {
                case "LegacyJsonPathException":
                    {
                        var kind = Read(error, "Kind")?.ToString();
                        if (kind is not ("Lexer" or "Parser" or "Evaluation"))
                        {
                            throw new ProbeFailure(
                                $"jsonpath case '{id}' raised a {kind ?? "unknown"} evaluation error the reference does not return: {error.Message}");
                        }

                        var errorType = Read(error, "ErrorType") as string
                            ?? throw new ProbeFailure($"jsonpath case '{id}' raised a refusal without 'ErrorType'");
                        return new JsonObject
                        {
                            ["status"] = "invalid",
                            ["errorType"] = JsonValue.Create(errorType),
                            ["message"] = JsonValue.Create(error.Message),
                        };
                    }
                case "LegacyJsonPathBoundException":
                    throw new ProbeFailure(
                        $"jsonpath case '{id}' reached a native bound the reference does not have: {error.Message}");
                default:
                    throw new ProbeFailure(
                        $"jsonpath case '{id}' failed with {error.GetType().FullName}: {error.Message}");
            }
        }
    }

    private delegate JsonNode? Reader(ReadOnlySpan<byte> bytes);

    /// <summary>
    /// ASCII-only JSON writer. <see cref="Utf8JsonWriter" /> transcodes to UTF-8 and replaces an unpaired
    /// surrogate with U+FFFD, so every code unit outside printable ASCII is emitted as its own legal
    /// <c>\uXXXX</c> escape; a lone surrogate then stays recoverable and the text matches the reference
    /// capture, which was produced with <c>ensure_ascii=True</c>. Numbers that wrap a parsed element keep
    /// their original text, so <c>1.0</c> does not collapse to <c>1</c>.
    /// </summary>
    private static class JsonText
    {
        internal static string Render(JsonNode? node)
        {
            var builder = new StringBuilder(4096);
            Write(builder, node);
            return builder.ToString();
        }

        private static void Write(StringBuilder builder, JsonNode? node)
        {
            switch (node)
            {
                case null:
                    builder.Append("null");
                    return;
                case JsonObject members:
                    {
                        builder.Append('{');
                        var first = true;
                        foreach (var pair in members)
                        {
                            if (!first)
                            {
                                builder.Append(',');
                            }

                            first = false;
                            WriteString(builder, pair.Key);
                            builder.Append(':');
                            Write(builder, pair.Value);
                        }

                        builder.Append('}');
                        return;
                    }
                case JsonArray items:
                    {
                        builder.Append('[');
                        for (var index = 0; index < items.Count; index++)
                        {
                            if (index > 0)
                            {
                                builder.Append(',');
                            }

                            Write(builder, items[index]);
                        }

                        builder.Append(']');
                        return;
                    }
                case JsonValue scalar:
                    WriteScalar(builder, scalar);
                    return;
                default:
                    throw new ProbeFailure($"cannot render {node.GetType().FullName} as JSON");
            }
        }

        private static void WriteScalar(StringBuilder builder, JsonValue value)
        {
            switch (value.GetValueKind())
            {
                case JsonValueKind.String:
                    WriteString(builder, value.GetValue<string>());
                    return;
                case JsonValueKind.True:
                    builder.Append("true");
                    return;
                case JsonValueKind.False:
                    builder.Append("false");
                    return;
                case JsonValueKind.Null:
                    builder.Append("null");
                    return;
                case JsonValueKind.Number:
                    WriteNumber(builder, value);
                    return;
                default:
                    throw new ProbeFailure($"cannot render a JSON value of kind {value.GetValueKind()}");
            }
        }

        private static void WriteNumber(StringBuilder builder, JsonValue value)
        {
            if (value.TryGetValue<JsonElement>(out var element) && element.ValueKind == JsonValueKind.Number)
            {
                builder.Append(element.GetRawText());
                return;
            }

            if (value.TryGetValue<int>(out var small))
            {
                builder.Append(small.ToString(CultureInfo.InvariantCulture));
                return;
            }

            if (value.TryGetValue<long>(out var integer))
            {
                builder.Append(integer.ToString(CultureInfo.InvariantCulture));
                return;
            }

            if (value.TryGetValue<double>(out var number))
            {
                builder.Append(number.ToString("R", CultureInfo.InvariantCulture));
                return;
            }

            throw new ProbeFailure("a JSON number cannot be rendered");
        }

        private static void WriteString(StringBuilder builder, string text)
        {
            builder.Append('"');
            foreach (var character in text)
            {
                switch (character)
                {
                    case '"': builder.Append("\\\""); break;
                    case '\\': builder.Append("\\\\"); break;
                    case '\b': builder.Append("\\b"); break;
                    case '\f': builder.Append("\\f"); break;
                    case '\n': builder.Append("\\n"); break;
                    case '\r': builder.Append("\\r"); break;
                    case '\t': builder.Append("\\t"); break;
                    default:
                        if (character is >= ' ' and <= '~')
                        {
                            builder.Append(character);
                        }
                        else
                        {
                            builder.Append("\\u")
                                .Append(((int)character).ToString("x4", CultureInfo.InvariantCulture));
                        }

                        break;
                }
            }

            builder.Append('"');
        }
    }
}
