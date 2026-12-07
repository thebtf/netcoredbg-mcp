using System.Globalization;
using System.Numerics;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using YamlDotNet.Core;
using YamlDotNet.Core.Events;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacyRuntimeSmokeYaml
{
    private const string YamlTag = "tag:yaml.org,2002:";
    private const int MaxDepth = 64;
    private const int MaxEvents = 131_072;
    private const int MaxNodes = 65_536;
    private const int MaxScalarChars = 2 * 1024 * 1024;
    private const int MaxIntegerChars = 4_300;

    private static readonly Regex ImplicitInteger = new(
        @"\A[-+]?(?:0b[01_]+|0[0-7_]+|0|[1-9][0-9_]*|0x[0-9a-fA-F_]+|[1-9][0-9_]*(?::[0-5]?[0-9])+)\z",
        RegexOptions.NonBacktracking | RegexOptions.CultureInvariant);
    private static readonly Regex ImplicitFloat = new(
        @"\A(?:[-+]?[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?|\.[0-9][0-9_]*(?:[eE][-+][0-9]+)?|[-+]?[0-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))\z",
        RegexOptions.NonBacktracking | RegexOptions.CultureInvariant);
    private static readonly Regex ImplicitTimestamp = new(
        @"\A[0-9]{4}-(?:[0-9]{2}-[0-9]{2}|[0-9]{1,2}-[0-9]{1,2}(?:[Tt]|[ \t]+)[0-9]{1,2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]*)?(?:[ \t]*(?:Z|[-+][0-9]{1,2}(?::[0-9]{2})?))?)\z",
        RegexOptions.NonBacktracking | RegexOptions.CultureInvariant);

    internal static JsonNode? Parse(string text, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        using var reader = new StringReader(text);
        return new PlanReader(new Parser(reader), token).ReadDocument();
    }

    private abstract record Node(Expansion Size);
    private sealed record ScalarNode(string? Key, JsonNode? Value, ScalarRole Role, Expansion Size) : Node(Size);
    private sealed record SequenceNode(List<Node> Items, Expansion Size) : Node(Size);
    private sealed record MappingNode(List<(ScalarNode Key, Node Value)> Entries, Expansion Size) : Node(Size);

    private enum ScalarRole { Data, Merge, ValueKey }

    private readonly record struct Expansion(int Nodes, int ScalarChars, int Depth)
    {
        internal Expansion Include(Expansion child)
        {
            var total = new Expansion(Nodes + child.Nodes, ScalarChars + child.ScalarChars, Math.Max(Depth, child.Depth + 1));
            if (total.Nodes > MaxNodes)
                throw new InvalidDataException("YAML exceeds the expanded node limit.");
            if (total.ScalarChars > MaxScalarChars)
                throw new InvalidDataException("YAML exceeds the expanded scalar text limit.");
            if (total.Depth > MaxDepth)
                throw new InvalidDataException("YAML exceeds the expanded depth limit.");
            return total;
        }
    }

    private sealed class PlanReader(Parser parser, CancellationToken token)
    {
        private readonly Dictionary<AnchorName, Node?> anchors = [];
        private int events;

        internal JsonNode? ReadDocument()
        {
            Advance();
            Consume<StreamStart>();
            if (parser.Current is StreamEnd)
                return null;

            Consume<DocumentStart>();
            var root = ReadNode(1);
            Consume<DocumentEnd>();
            if (parser.Current is not StreamEnd)
                throw new InvalidDataException("YAML must contain only one document.");
            return Materialize(root);
        }

        private Node ReadNode(int depth)
        {
            if (depth > MaxDepth)
                throw new InvalidDataException("YAML exceeds the input depth limit.");
            if (parser.Current is AnchorAlias alias)
            {
                if (!anchors.TryGetValue(alias.Value, out var target))
                    throw new InvalidDataException("YAML contains an undefined alias.");
                if (target is null)
                    throw new InvalidDataException("YAML contains a recursive alias.");
                Advance();
                return target;
            }

            if (parser.Current is not NodeEvent node)
                throw new InvalidDataException("YAML expected a scalar, sequence, or mapping.");
            if (!node.Anchor.IsEmpty && !anchors.TryAdd(node.Anchor, null))
                throw new InvalidDataException("YAML contains a duplicate anchor.");

            Advance();
            Node data = node switch
            {
                Scalar scalar => ReadScalar(scalar),
                SequenceStart => ReadSequence(node.Tag, depth),
                MappingStart => ReadMapping(node.Tag, depth),
                _ => throw new InvalidDataException("YAML contains an unsupported node.")
            };
            if (!node.Anchor.IsEmpty)
                anchors[node.Anchor] = data;
            return data;
        }

        private SequenceNode ReadSequence(TagName tag, int depth)
        {
            CheckCollectionTag(tag, "seq");
            var size = new Expansion(1, 0, 1);
            List<Node> items = [];
            while (parser.Current is not SequenceEnd)
            {
                var item = ReadNode(depth + 1);
                size = size.Include(item.Size);
                items.Add(item);
            }
            Consume<SequenceEnd>();
            return new SequenceNode(items, size);
        }

        private MappingNode ReadMapping(TagName tag, int depth)
        {
            CheckCollectionTag(tag, "map");
            var size = new Expansion(1, 0, 1);
            List<(ScalarNode Key, Node Value)> entries = [];
            while (parser.Current is not MappingEnd)
            {
                if (ReadNode(depth + 1) is not ScalarNode key || key.Key is null)
                    throw new InvalidDataException("YAML plan mappings require string keys.");
                var value = ReadNode(depth + 1);
                size = size.Include(key.Size).Include(value.Size);
                entries.Add((key, value));
            }
            Consume<MappingEnd>();
            return new MappingNode(entries, size);
        }

        private void Consume<T>() where T : ParsingEvent
        {
            if (parser.Current is not T)
                throw new InvalidDataException("YAML contains an unexpected document boundary.");
            Advance();
        }

        private void Advance()
        {
            token.ThrowIfCancellationRequested();
            if (++events > MaxEvents)
                throw new InvalidDataException("YAML exceeds the input event limit.");
            _ = parser.MoveNext();
            token.ThrowIfCancellationRequested();
        }

        private JsonNode? Materialize(Node node)
        {
            token.ThrowIfCancellationRequested();
            switch (node)
            {
                case ScalarNode { Role: ScalarRole.Data } scalar:
                    return scalar.Value?.DeepClone();
                case ScalarNode:
                    throw new InvalidDataException("YAML merge and value tags are only supported as mapping keys.");
                case SequenceNode sequence:
                    var array = new JsonArray();
                    foreach (var item in sequence.Items)
                        array.Add(Materialize(item));
                    return array;
                case MappingNode mapping:
                    var obj = new JsonObject();
                    FillMapping(mapping, obj);
                    return obj;
                default:
                    throw new InvalidDataException("YAML contains an unsupported node.");
            }
        }

        private void FillMapping(MappingNode mapping, JsonObject target)
        {
            foreach (var (key, value) in mapping.Entries)
            {
                token.ThrowIfCancellationRequested();
                if (key.Role == ScalarRole.Merge)
                    FillMerge(value, target);
            }
            foreach (var (key, value) in mapping.Entries)
            {
                if (key.Role != ScalarRole.Merge)
                    target[key.Key!] = Materialize(value);
            }
        }

        private void FillMerge(Node source, JsonObject target)
        {
            if (source is MappingNode mapping)
            {
                FillMapping(mapping, target);
                return;
            }
            if (source is SequenceNode sequence)
            {
                // YAML merge gives the first mapping in the sequence priority over later ones.
                for (var i = sequence.Items.Count - 1; i >= 0; i--)
                {
                    token.ThrowIfCancellationRequested();
                    if (sequence.Items[i] is not MappingNode item)
                        throw new InvalidDataException("YAML merge requires a mapping or a sequence of mappings.");
                    FillMapping(item, target);
                }
                return;
            }
            throw new InvalidDataException("YAML merge requires a mapping or a sequence of mappings.");
        }
    }

    private static void CheckCollectionTag(TagName tag, string expected)
    {
        if (!tag.IsEmpty && tag != "!" && tag.Value != YamlTag + expected)
            throw new InvalidDataException("YAML uses an unsupported YAML tag for a collection.");
    }

    private static ScalarNode ReadScalar(Scalar scalar)
    {
        var text = scalar.Value;
        if (text.Length > MaxScalarChars)
            throw new InvalidDataException("YAML exceeds the expanded scalar text limit.");

        var tag = scalar.Tag;
        var type = tag.IsEmpty || tag == "!"
            ? (scalar.IsPlainImplicit ? ResolvePlainScalar(text) : "str")
            : (tag.Value.StartsWith(YamlTag, StringComparison.Ordinal) ? tag.Value[YamlTag.Length..] : null);
        var size = new Expansion(1, text.Length, 1);
        switch (type)
        {
            case "str":
                return new ScalarNode(text, JsonValue.Create(text), ScalarRole.Data, size);
            case "null":
                return new ScalarNode(null, null, ScalarRole.Data, size);
            case "bool":
                var value = text.ToLowerInvariant() switch
                {
                    "true" or "yes" or "on" => true,
                    "false" or "no" or "off" => false,
                    _ => throw new InvalidDataException("YAML contains an invalid boolean.")
                };
                return new ScalarNode(null, JsonValue.Create(value), ScalarRole.Data, size);
            case "int":
            case "float":
                var number = type == "int" ? ReadInteger(text) : ReadFloat(text);
                return new ScalarNode(null, JsonNode.Parse(number), ScalarRole.Data, size with { ScalarChars = Math.Max(text.Length, number.Length) });
            case "merge":
                return new ScalarNode(text, null, ScalarRole.Merge, size);
            case "value":
                return new ScalarNode(text, null, ScalarRole.ValueKey, size);
            case "timestamp":
                throw new InvalidDataException("YAML timestamp values are not JSON plan data. Quote the timestamp to use it as a string.");
            default:
                throw new InvalidDataException("YAML uses an unsupported YAML tag for a scalar.");
        }
    }

    private static string ResolvePlainScalar(string text) => text switch
    {
        "yes" or "Yes" or "YES" or "no" or "No" or "NO" or "true" or "True" or "TRUE" or "false" or "False" or "FALSE"
            or "on" or "On" or "ON" or "off" or "Off" or "OFF" => "bool",
        "" or "~" or "null" or "Null" or "NULL" => "null",
        "<<" => "merge",
        "=" => "value",
        _ when ImplicitFloat.IsMatch(text) => "float",
        _ when ImplicitInteger.IsMatch(text) => "int",
        _ when ImplicitTimestamp.IsMatch(text) => "timestamp",
        _ => "str"
    };

    private static string ReadInteger(string text)
    {
        var clean = text.Replace("_", "", StringComparison.Ordinal);
        if (clean.Length > MaxIntegerChars + 1)
            throw new InvalidDataException("YAML exceeds the integer length limit.");
        var digits = StripSign(clean, out var negative);
        if (digits.Length > MaxIntegerChars)
            throw new InvalidDataException("YAML exceeds the integer length limit.");
        BigInteger number = 0;
        if (digits.StartsWith("0b", StringComparison.Ordinal))
            number = BaseInteger(digits[2..], 2);
        else if (digits.StartsWith("0x", StringComparison.Ordinal))
            number = BaseInteger(digits[2..], 16);
        else if (digits.Length > 1 && digits[0] == '0')
            number = BaseInteger(digits, 8);
        else if (digits.Contains(':'))
        {
            foreach (var part in digits.ToString().Split(':'))
            {
                if (!BigInteger.TryParse(part, NumberStyles.None, CultureInfo.InvariantCulture, out var value))
                    throw new InvalidDataException("YAML contains an invalid integer.");
                number = number * 60 + value;
            }
        }
        else if (!BigInteger.TryParse(digits, NumberStyles.None, CultureInfo.InvariantCulture, out number))
            throw new InvalidDataException("YAML contains an invalid integer.");
        return (negative ? -number : number).ToString(CultureInfo.InvariantCulture);
    }

    private static BigInteger BaseInteger(ReadOnlySpan<char> digits, int radix)
    {
        if (digits.IsEmpty)
            throw new InvalidDataException("YAML contains an invalid integer.");
        BigInteger number = 0;
        foreach (var digit in digits)
        {
            var value = digit switch
            {
                >= '0' and <= '9' => digit - '0',
                >= 'a' and <= 'f' => digit - 'a' + 10,
                >= 'A' and <= 'F' => digit - 'A' + 10,
                _ => radix
            };
            if (value >= radix)
                throw new InvalidDataException("YAML contains an invalid integer.");
            number = number * radix + value;
        }
        return number;
    }

    private static string ReadFloat(string text)
    {
        var clean = text.Replace("_", "", StringComparison.Ordinal);
        var digits = StripSign(clean, out var negative);
        double number;
        if (digits.Equals(".inf", StringComparison.OrdinalIgnoreCase) || digits.Equals(".nan", StringComparison.OrdinalIgnoreCase))
            throw new InvalidDataException("YAML plan floats must be finite.");
        if (digits.Contains(':'))
        {
            var parts = digits.ToString().Split(':');
            number = 0;
            double place = 1;
            for (var i = parts.Length - 1; i >= 0; i--)
            {
                if (!double.TryParse(parts[i], NumberStyles.Float, CultureInfo.InvariantCulture, out var part))
                    throw new InvalidDataException("YAML contains an invalid float.");
                if (part != 0)
                    number += part * place;
                place *= 60;
            }
        }
        else if (!double.TryParse(digits, NumberStyles.Float, CultureInfo.InvariantCulture, out number))
            throw new InvalidDataException("YAML contains an invalid float.");
        if (!double.IsFinite(number))
            throw new InvalidDataException("YAML plan floats must be finite.");
        var result = (negative ? -number : number).ToString("R", CultureInfo.InvariantCulture);
        return result.Contains('.') || result.Contains('E') ? result : result + ".0";
    }

    private static ReadOnlySpan<char> StripSign(string text, out bool negative)
    {
        negative = text.StartsWith('-');
        return negative || text.StartsWith('+') ? text.AsSpan(1) : text.AsSpan();
    }
}
