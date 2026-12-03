using System.Globalization;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal enum LegacyJsonPathErrorKind
{
    /// <summary>The reference raises <c>JsonPathLexerError</c>; the probe reports a failed evaluation.</summary>
    Lexer,

    /// <summary>The reference raises <c>JsonPathParserError</c>; the probe reports a failed evaluation.</summary>
    Parser,

    /// <summary>The reference raises something else, so the probe has no defined result to match.</summary>
    Evaluation
}

internal sealed class LegacyJsonPathException(LegacyJsonPathErrorKind kind, string errorType, string message) : Exception(message)
{
    internal LegacyJsonPathErrorKind Kind { get; } = kind;

    internal string ErrorType { get; } = errorType;
}

/// <summary>
/// Raised when the native engine stops at a bound the reference does not have. It is never
/// reported as a match, a miss or a reference error: the probe refuses explicitly instead.
/// </summary>
internal sealed class LegacyJsonPathBoundException(string resource, int limit)
    : Exception($"JSONPath {resource} exceeded the native bound of {limit}")
{
    internal string Resource { get; } = resource;

    internal int Limit { get; } = limit;
}

/// <summary>
/// The base parser of jsonpath-ng 1.8.0 (not the <c>ext</c> dialect) with the evaluation rules
/// of that release. Indices count Unicode code points as CPython does; lone surrogates stay
/// single code units. Recursion, traversal work and result size are bounded, and every step
/// observes the caller's cancellation token.
/// </summary>
internal static class LegacyJsonPath
{
    internal const int MaxExpressionLength = 4096;
    internal const int MaxMatches = 4096;
    private const int MaxVisits = 500_000;
    private const int MaxDepth = 256;

    internal static IReadOnlyList<JsonNode?> Select(string expression, JsonNode? document, CancellationToken cancellationToken)
    {
        if (expression.Length > MaxExpressionLength) throw new LegacyJsonPathBoundException("expression length", MaxExpressionLength);
        Node root = new Parser(expression).Parse();
        var budget = new Budget(cancellationToken);
        List<Datum?> matches = Find(root, new Datum(document, null), budget, 0);
        var values = new List<JsonNode?>(matches.Count);
        foreach (Datum? match in matches)
        {
            budget.Step();
            if (match is null) throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "AttributeError",
                "'NoneType' object has no attribute 'value'");
            if (match.Wrapped) budget.ReserveOutput(null); // The synthetic array itself.
            budget.ReserveOutput(match.Value);
            var value = match.Value?.DeepClone();
            values.Add(match.Wrapped ? new JsonArray(value) : value);
        }
        return values;
    }

    private static List<Datum?> Find(Node node, Datum? datum, Budget budget, int depth)
    {
        budget.Enter(depth);
        switch (node)
        {
            case RootNode:
                {
                    Datum? top = datum;
                    while (top?.Parent is not null) top = top.Parent;
                    return [top ?? new Datum(null, null)];
                }
            case ThisNode:
                return [datum ?? new Datum(null, null)];
            case ParentNode:
                // The reference returns its context unchanged, so a root-level `parent` yields
                // None and only fails when something reads `.value` from it.
                return [datum?.Parent];
            case FieldsNode fields:
                return FindFields(fields.Fields, datum ?? new Datum(null, null), budget);
            case IndexNode index:
                return FindIndex(index.Indices, datum ?? new Datum(null, null), budget);
            case SliceNode slice:
                return FindSlice(slice, datum ?? new Datum(null, null), budget);
            case ChildNode child:
                {
                    var matches = new List<Datum?>();
                    foreach (Datum? left in Find(child.Left, datum, budget, depth + 1))
                        Append(matches, Find(child.Right, left, budget, depth + 1));
                    return matches;
                }
            case UnionNode union:
                {
                    List<Datum?> matches = Find(union.Left, datum, budget, depth + 1);
                    Append(matches, Find(union.Right, datum, budget, depth + 1));
                    return matches;
                }
            case IntersectNode:
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "NotImplementedError", "");
            case WhereNode where:
                {
                    var matches = new List<Datum?>();
                    foreach (Datum? candidate in Find(where.Left, datum, budget, depth + 1))
                    {
                        bool hit = Find(where.Right, candidate, budget, depth + 1).Count > 0;
                        if (hit != where.Negate) matches.Add(candidate);
                    }
                    return matches;
                }
            case DescendantsNode descendants:
                {
                    var matches = new List<Datum?>();
                    foreach (Datum? start in Find(descendants.Left, datum, budget, depth + 1))
                        Descend(descendants.Right, start, matches, budget, depth + 1);
                    return matches;
                }
            default:
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "NotImplementedError", "");
        }
    }

    private static void Descend(Node right, Datum? datum, List<Datum?> matches, Budget budget, int depth)
    {
        budget.Enter(depth);
        // The reference evaluates the right side first and only then reads datum.value, so a
        // missing parent (None, distinct from a Datum wrapping JSON null) raises AttributeError
        // after, not instead of, any error the right side raises.
        Append(matches, Find(right, datum, budget, depth + 1));
        if (datum is null)
            throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "AttributeError",
                "'NoneType' object has no attribute 'value'");
        if (datum.Wrapped)
        {
            Descend(right, new Datum(datum.Value, datum), matches, budget, depth + 1);
            return;
        }
        switch (datum.Value)
        {
            case JsonArray array:
                for (int i = 0; i < array.Count; i++)
                    Descend(right, new Datum(array[i], datum), matches, budget, depth + 1);
                break;
            case JsonObject obj:
                foreach (var property in obj)
                    Descend(right, new Datum(property.Value, datum), matches, budget, depth + 1);
                break;
        }
    }

    private static void Append(List<Datum?> matches, List<Datum?> addition)
    {
        if (addition.Count > MaxMatches - matches.Count) throw new LegacyJsonPathBoundException("match count", MaxMatches);
        matches.AddRange(addition);
    }

    private static List<Datum?> FindFields(string[] fields, Datum datum, Budget budget)
    {
        if (datum.Wrapped || datum.Value is not JsonObject obj) return [];
        if (Array.IndexOf(fields, "*") >= 0)
        {
            if (obj.Count > MaxMatches) throw new LegacyJsonPathBoundException("match count", MaxMatches);
            var all = new List<Datum?>(obj.Count);
            foreach (var property in obj) { budget.Step(); all.Add(new Datum(property.Value, datum)); }
            return all;
        }
        var matches = new List<Datum?>(fields.Length);
        foreach (string field in fields)
        {
            budget.Step();
            if (obj.TryGetPropertyValue(field, out var value)) matches.Add(new Datum(value, datum));
        }
        return matches;
    }

    private static List<Datum?> FindIndex(Number[] indices, Datum datum, Budget budget)
    {
        if (!datum.Wrapped && !IsTruthy(datum.Value)) return [];
        if (!datum.Wrapped && datum.Value is JsonValue scalar && scalar.TryGetValue<string>(out string? text))
            return FindStringIndex(text, indices, datum, budget);
        if (!datum.IsSequence)
        {
            // The reference indexes the mapping itself, so any index below its length is a
            // missing key rather than an out-of-range position.
            int count = Length(datum.Value);
            var hits = new List<Datum?>(indices.Length);
            foreach (Number index in indices)
            {
                budget.Step();
                if (index.Overflow ? index.Negative : index.Value < count)
                    throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "KeyError", index.Canonical);
            }
            return hits;
        }
        int length = datum.SequenceLength;
        var matches = new List<Datum?>(indices.Length);
        foreach (Number index in indices)
        {
            budget.Step();
            if (index.Overflow)
            {
                if (!index.Negative) continue;
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "IndexError",
                    "cannot fit 'int' into an index-sized integer");
            }
            if (length <= index.Value) continue;
            if (index.Value < -(long)length)
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "IndexError", "list index out of range");
            matches.Add(new Datum(datum.Item(index.Value < 0 ? length + (int)index.Value : (int)index.Value), datum));
        }
        return matches;
    }

    /// <summary>
    /// Resolves every requested code point position in one pass over the string instead of
    /// rescanning from the start per index, which made the work grow with indices x length.
    /// Skips, duplicates and the order of the requested indices are preserved, and the first
    /// negative index beyond the string raises where the reference raises it.
    /// </summary>
    private static List<Datum?> FindStringIndex(string text, Number[] indices, Datum datum, Budget budget)
    {
        int length = CodePointCount(text, budget);
        var ordinals = new int[indices.Length];
        var pending = new HashSet<int>();
        for (int i = 0; i < indices.Length; i++)
        {
            budget.Step();
            ordinals[i] = -1;
            Number index = indices[i];
            if (index.Overflow)
            {
                if (!index.Negative) continue;
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "IndexError",
                    "cannot fit 'int' into an index-sized integer");
            }
            if (index.Value >= length) continue;
            if (index.Value < -(long)length)
                throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "IndexError", "string index out of range");
            ordinals[i] = index.Value < 0 ? length + (int)index.Value : (int)index.Value;
            pending.Add(ordinals[i]);
        }
        var values = new Dictionary<int, string>(pending.Count);
        int ordinal = 0;
        for (int position = 0; position < text.Length && pending.Count > 0; position++, ordinal++)
        {
            bool pair = char.IsHighSurrogate(text[position]) && position + 1 < text.Length && char.IsLowSurrogate(text[position + 1]);
            if ((ordinal & 0xFFF) == 0) budget.Step();
            if (pending.Remove(ordinal)) values[ordinal] = pair ? text.Substring(position, 2) : text.Substring(position, 1);
            if (pair) position++;
        }
        var matches = new List<Datum?>(indices.Length);
        foreach (int wanted in ordinals)
        {
            if (wanted < 0) continue;
            matches.Add(new Datum(JsonValue.Create(values[wanted]), datum));
        }
        return matches;
    }

    private static List<Datum?> FindSlice(SliceNode slice, Datum datum, Budget budget)
    {
        if (datum.Value is null) return [];
        // The reference wraps a dictionary or scalar into a one-element list and recurses on that
        // list, so each match keeps the value but is parented by the synthetic wrapper, whose own
        // context is the sliced datum's context.
        bool sequence = datum.IsSequence;
        int length = sequence ? datum.SequenceLength : 1;
        var matches = new List<Datum?>();
        long stride = slice.Step is not Number step ? 1 : step.Overflow
            ? (step.Negative ? long.MinValue : long.MaxValue) : step.Value;
        if (stride == 0) throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "ValueError", "slice step cannot be zero");
        // No legal index is more than length steps away. Clamping the stride keeps
        // i + stride representable even for a Python arbitrary-precision slice.
        stride = Math.Clamp(stride, -(long)length - 1, (long)length + 1);
        Datum? wrapper = null;
        foreach (int i in SliceIndices(length, slice.Start, slice.End, stride))
        {
            budget.Step();
            if (matches.Count == MaxMatches) throw new LegacyJsonPathBoundException("match count", MaxMatches);
            if (sequence)
            {
                matches.Add(new Datum(datum.Item(i), datum));
                continue;
            }
            wrapper ??= new Datum(datum.Value, datum.Parent, Wrapped: true);
            matches.Add(new Datum(datum.Value, wrapper));
        }
        return matches;
    }

    private static IEnumerable<int> SliceIndices(int length, Number? start, Number? end, long step)
    {
        long lower = step < 0 ? -1 : 0;
        long upper = step < 0 ? length - 1 : length;
        long from = start is Number rawStart
            ? Normalize(rawStart, length, lower, upper)
            : step < 0 ? length - 1 : 0;
        long to = end is Number rawEnd
            ? Normalize(rawEnd, length, lower, upper)
            : step < 0 ? -1 : length;
        if (step > 0)
            for (long i = from; i < to; i += step) yield return (int)i;
        else
            for (long i = from; i > to; i += step) yield return (int)i;
    }

    private static long Normalize(Number number, int length, long lower, long upper)
    {
        if (number.Overflow) return number.Negative ? lower : upper;
        long raw = number.Value;
        if (raw < 0) return raw < -(long)length - 1 ? lower : Math.Max(raw + length, lower);
        return Math.Min(raw, upper);
    }

    private static int Length(JsonNode? value)
    {
        switch (value)
        {
            case JsonArray array:
                return array.Count;
            case JsonObject obj:
                return obj.Count;
            default:
                {
                    var scalar = (JsonValue)value!;
                    if (scalar.TryGetValue<bool>(out _))
                        throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "TypeError",
                            "object of type 'bool' has no len()");
                    if (scalar.TryGetValue<int>(out _) || scalar.TryGetValue<long>(out _) ||
                        (scalar.TryGetValue<System.Text.Json.JsonElement>(out var raw) &&
                         raw.GetRawText().AsSpan().IndexOfAny('.', 'e', 'E') < 0))
                        throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "TypeError",
                            "object of type 'int' has no len()");
                    throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Evaluation, "TypeError",
                        "object of type 'float' has no len()");
                }
        }
    }

    private static bool IsTruthy(JsonNode? value)
    {
        switch (value)
        {
            case null:
                return false;
            case JsonArray array:
                return array.Count > 0;
            case JsonObject obj:
                return obj.Count > 0;
            default:
                {
                    var scalar = (JsonValue)value!;
                    if (scalar.TryGetValue<bool>(out bool flag)) return flag;
                    if (scalar.TryGetValue<string>(out string? text)) return text.Length != 0;
                    if (scalar.TryGetValue<int>(out int integer)) return integer != 0;
                    if (scalar.TryGetValue<long>(out long wide)) return wide != 0;
                    return scalar.TryGetValue<double>(out double number) && number != 0;
                }
        }
    }

    private static int CodePointCount(ReadOnlySpan<char> text)
    {
        int count = 0;
        for (int i = 0; i < text.Length; i++, count++)
            if (char.IsHighSurrogate(text[i]) && i + 1 < text.Length && char.IsLowSurrogate(text[i + 1])) i++;
        return count;
    }

    /// <summary>
    /// Counts code points while charging the traversal budget, so a long string cannot make the
    /// selector work grow with the number of requested indices instead of the text it reads.
    /// </summary>
    private static int CodePointCount(string text, Budget budget)
    {
        int count = 0;
        for (int i = 0; i < text.Length; i++, count++)
        {
            if ((count & 0xFFF) == 0) budget.Step();
            if (char.IsHighSurrogate(text[i]) && i + 1 < text.Length && char.IsLowSurrogate(text[i + 1])) i++;
        }
        return count;
    }

    private const int MaxOutputUnits = 1024 * 1024;

    private sealed class Budget(CancellationToken cancellationToken, int outputUnits = MaxOutputUnits)
    {
        private int _visits;
        private long _remainingOutput = outputUnits;

        internal void ReserveOutput(JsonNode? value)
        {
            Step();
            if (--_remainingOutput < 0) throw new LegacyJsonPathBoundException("output size", outputUnits);
            if (value is JsonArray array) foreach (var child in array) ReserveOutput(child);
            else if (value is JsonObject obj) foreach (var pair in obj)
            {
                if ((_remainingOutput -= pair.Key.Length) < 0) throw new LegacyJsonPathBoundException("output size", outputUnits);
                ReserveOutput(pair.Value);
            }
            else if (value is JsonValue scalar) ChargeScalar(scalar);
        }

        private void ChargeScalar(JsonValue scalar)
        {
            var length = scalar.TryGetValue<string>(out var text) ? text.Length : LegacySmokeJson.NonStringBytes(scalar);
            if ((_remainingOutput -= length) < 0) throw new LegacyJsonPathBoundException("output size", outputUnits);
        }

        internal void Step()
        {
            cancellationToken.ThrowIfCancellationRequested();
            if (++_visits > MaxVisits) throw new LegacyJsonPathBoundException("evaluation steps", MaxVisits);
        }

        internal void Enter(int depth)
        {
            if (depth > MaxDepth) throw new LegacyJsonPathBoundException("evaluation depth", MaxDepth);
            Step();
        }
    }

    /// <summary>
    /// A match together with the context the reference would attach to it. A slice of a
    /// dictionary or scalar matches the value itself but its context is the synthetic
    /// one-element list the reference wraps the value in. Keep that list as a view until output.
    /// </summary>
    private sealed record Datum(JsonNode? Value, Datum? Parent, bool Wrapped = false)
    {
        internal bool IsSequence => Wrapped || Value is JsonArray;
        internal int SequenceLength => Wrapped ? 1 : ((JsonArray)Value!).Count;
        internal JsonNode? Item(int index) => Wrapped ? Value : ((JsonArray)Value!)[index];
    }

    private readonly record struct Number(string Canonical, long Value, bool Negative, bool Overflow);

    private abstract class Node;

    private sealed class RootNode : Node;

    private sealed class ThisNode : Node;

    private sealed class ParentNode : Node;

    private sealed class FieldsNode(string[] fields) : Node
    {
        internal string[] Fields { get; } = fields;
    }

    private sealed class IndexNode(Number[] indices) : Node
    {
        internal Number[] Indices { get; } = indices;
    }

    private sealed class SliceNode(Number? start, Number? end, Number? step) : Node
    {
        internal Number? Start { get; } = start;

        internal Number? End { get; } = end;

        internal Number? Step { get; } = step;
    }

    private sealed class ChildNode(Node left, Node right) : Node
    {
        internal Node Left { get; } = left;

        internal Node Right { get; } = right;
    }

    private sealed class DescendantsNode(Node left, Node right) : Node
    {
        internal Node Left { get; } = left;

        internal Node Right { get; } = right;
    }

    private sealed class UnionNode(Node left, Node right) : Node
    {
        internal Node Left { get; } = left;

        internal Node Right { get; } = right;
    }

    private sealed class IntersectNode : Node;

    private sealed class WhereNode(Node left, Node right, bool negate) : Node
    {
        internal Node Left { get; } = left;

        internal Node Right { get; } = right;

        internal bool Negate { get; } = negate;
    }

    private enum TokenKind
    {
        End,
        Root,
        Dot,
        DoubleDot,
        Star,
        LeftBracket,
        RightBracket,
        LeftParen,
        RightParen,
        Comma,
        Colon,
        Pipe,
        Amp,
        Tilde,
        Number,
        Identifier,
        Where,
        WhereNot,
        Named
    }

    private readonly record struct Token(TokenKind Kind, string Text, Number Number, int Line, int Position, int Column)
    {
        internal string TypeName => Kind switch
        {
            TokenKind.Root => "$",
            TokenKind.Dot => ".",
            TokenKind.DoubleDot => "DOUBLEDOT",
            TokenKind.Star => "*",
            TokenKind.LeftBracket => "[",
            TokenKind.RightBracket => "]",
            TokenKind.LeftParen => "(",
            TokenKind.RightParen => ")",
            TokenKind.Comma => ",",
            TokenKind.Colon => ":",
            TokenKind.Pipe => "|",
            TokenKind.Amp => "&",
            TokenKind.Tilde => "~",
            TokenKind.Number => "NUMBER",
            TokenKind.Identifier => "ID",
            TokenKind.Where => "WHERE",
            TokenKind.WhereNot => "WHERENOT",
            _ => "NAMED_OPERATOR"
        };

        internal string Display => Kind is TokenKind.Number ? Number.Canonical : Text;
    }

    /// <summary>
    /// Recursive descent with the precedence table of the reference: <c>..</c> binds loosest,
    /// then <c>.</c>, <c>|</c>, <c>&amp;</c>, <c>where</c>, <c>wherenot</c>. A bracket carries no
    /// precedence, so a pending operator always reduces before it and the bracket applies to the
    /// whole expression built so far. That reproduces the LALR trees of the release.
    /// </summary>
    private sealed class Parser
    {
        private const int MaxNesting = 256;
        private readonly string _expression;
        private int _position, _measured, _offset, _latestNewline, _depth;
        private int _line = 1;
        private Token _current;

        internal Parser(string expression)
        {
            _expression = expression;
            _current = NextToken();
        }

        private Token Take()
        {
            var token = _current;
            _current = NextToken();
            return token;
        }

        internal Node Parse()
        {
            Node root = ParseExpression(0);
            if (_current.Kind is not TokenKind.End) throw ParseError(_current);
            return root;
        }

        private Node ParseExpression(int minimumPrecedence)
        {
            if (++_depth > MaxNesting) throw new LegacyJsonPathBoundException("expression nesting", MaxNesting);
            Node left = ParseOperand();
            while (true)
            {
                Token token = _current;
                int precedence = Precedence(token.Kind);
                if (token.Kind is TokenKind.End || precedence < minimumPrecedence)
                {
                    _depth--;
                    return left;
                }
                if (token.Kind is TokenKind.LeftBracket)
                {
                    left = new ChildNode(left, ParseBracket());
                    continue;
                }
                Take();
                Node right = ParseExpression(precedence + 1);
                left = token.Kind switch
                {
                    TokenKind.Dot => new ChildNode(left, right),
                    TokenKind.DoubleDot => new DescendantsNode(left, right),
                    TokenKind.Pipe => new UnionNode(left, right),
                    TokenKind.Amp => new IntersectNode(),
                    TokenKind.Where => new WhereNode(left, right, negate: false),
                    _ => new WhereNode(left, right, negate: true)
                };
            }
        }

        private static int Precedence(TokenKind kind) => kind switch
        {
            TokenKind.LeftBracket => 0,
            TokenKind.DoubleDot => 2,
            TokenKind.Dot => 3,
            TokenKind.Pipe => 4,
            TokenKind.Amp => 5,
            TokenKind.Where => 6,
            TokenKind.WhereNot => 7,
            _ => -1
        };

        private Node ParseOperand()
        {
            Token token = _current;
            switch (token.Kind)
            {
                case TokenKind.Root:
                    Take();
                    return new RootNode();
                case TokenKind.Identifier:
                    Take();
                    return new FieldsNode(ParseFieldList(token.Text));
                case TokenKind.Number:
                    Take();
                    return new FieldsNode([token.Number.Canonical]);
                case TokenKind.Star:
                    Take();
                    return new FieldsNode(["*"]);
                case TokenKind.Named:
                    Take();
                    // The released grammar reduces a named operator only on this follow set.
                    if (Precedence(_current.Kind) < 0 && _current.Kind is not (TokenKind.End or TokenKind.RightParen))
                        throw ParseError(_current);
                    return token.Text switch
                    {
                        "this" => new ThisNode(),
                        "parent" => new ParentNode(),
                        _ => throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Parser, "JsonPathParserError",
                            $"Unknown named operator `{token.Text}` at {token.Line}:{token.Position}")
                    };
                case TokenKind.LeftParen:
                    {
                        Take();
                        Node inner = ParseExpression(0);
                        Expect(TokenKind.RightParen);
                        return inner;
                    }
                case TokenKind.LeftBracket:
                    return ParseBracket();
                default:
                    throw ParseError(token);
            }
        }

        private Node ParseBracket()
        {
            Take();
            Token token = _current;
            if (token.Kind is TokenKind.Star)
            {
                Take();
                Expect(TokenKind.RightBracket);
                return new SliceNode(null, null, null);
            }
            Number? start = token.Kind is TokenKind.Number ? ConsumeNumber() : null;
            if (_current.Kind is TokenKind.Colon)
            {
                Take();
                Number? end = _current.Kind is TokenKind.Number ? ConsumeNumber() : null;
                Number? step = null;
                if (_current.Kind is TokenKind.Colon)
                {
                    Take();
                    if (_current.Kind is TokenKind.Number) step = ConsumeNumber();
                }
                Expect(TokenKind.RightBracket);
                return new SliceNode(start, end, step);
            }
            if (start is Number index)
            {
                var indices = new List<Number> { index };
                while (_current.Kind is TokenKind.Comma)
                {
                    Take();
                    if (_current.Kind is not TokenKind.Number) throw ParseError(_current);
                    indices.Add(ConsumeNumber());
                }
                Expect(TokenKind.RightBracket);
                return new IndexNode([.. indices]);
            }
            if (_current.Kind is not TokenKind.Identifier) throw ParseError(_current);
            var fields = new List<string> { Take().Text };
            while (_current.Kind is TokenKind.Comma)
            {
                Take();
                if (_current.Kind is not TokenKind.Identifier) throw ParseError(_current);
                fields.Add(Take().Text);
            }
            Expect(TokenKind.RightBracket);
            return new FieldsNode([.. fields]);
        }

        /// <summary>
        /// The reference grammar allows a comma-separated field list wherever a bare field is
        /// accepted, and the list binds at the comma precedence, below <c>.</c> and <c>..</c>.
        /// Any other element after the comma is a parse error at that token, as in the release.
        /// </summary>
        private string[] ParseFieldList(string first)
        {
            var fields = new List<string> { first };
            while (_current.Kind is TokenKind.Comma)
            {
                Take();
                if (_current.Kind is not TokenKind.Identifier) throw ParseError(_current);
                fields.Add(Take().Text);
            }
            return [.. fields];
        }

        private Number ConsumeNumber() => Take().Number;

        private void Expect(TokenKind kind)
        {
            if (_current.Kind != kind) throw ParseError(_current);
            Take();
        }

        private LegacyJsonPathException ParseError(Token token) => token.Kind is TokenKind.End
            ? new LegacyJsonPathException(LegacyJsonPathErrorKind.Parser, "JsonPathParserError",
                "Parse error near the end of string!")
            : new LegacyJsonPathException(LegacyJsonPathErrorKind.Parser, "JsonPathParserError",
                $"Parse error at {token.Line}:{token.Column} near token {token.Display} ({token.TypeName})");

        private int ScalarOffset(int end)
        {
            _offset += CodePointCount(_expression.AsSpan(_measured, end - _measured));
            _measured = end;
            return _offset;
        }

        private Token NextToken()
        {
            var expression = _expression;
            while (_position < expression.Length)
            {
                char current = expression[_position];
                if (current is ' ' or '\t')
                {
                    _position++;
                    continue;
                }
                if (current is '\n')
                {
                    _line++;
                    _latestNewline = ScalarOffset(_position);
                    _position++;
                    continue;
                }
                int startOffset = ScalarOffset(_position);
                int column = startOffset - _latestNewline;
                if (current == '.' && _position + 1 < expression.Length && expression[_position + 1] == '.')
                {
                    _position += 2;
                    return new Token(TokenKind.DoubleDot, "..", default, _line, startOffset, column);
                }
                if (current is '\'' or '"' or '`')
                {
                    (string value, int next, int closing) = ReadQuoted(expression, _position, current, _line, column);
                    _position = next;
                    return new Token(current is '`' ? TokenKind.Named : TokenKind.Identifier, value, default, _line, ScalarOffset(closing),
                        _offset - _latestNewline);
                }
                if (IsIdentifierStart(expression, _position))
                {
                    int start = _position;
                    _position += char.IsSurrogatePair(expression, _position) ? 2 : 1;
                    while (_position < expression.Length && IsIdentifierPart(expression, _position))
                        _position += char.IsSurrogatePair(expression, _position) ? 2 : 1;
                    string identifier = expression[start.._position];
                    return new Token(identifier switch
                    {
                        "where" => TokenKind.Where,
                        "wherenot" => TokenKind.WhereNot,
                        _ => TokenKind.Identifier
                    }, identifier, default, _line, startOffset, column);
                }
                if (current is '-' || TryDigit(expression, _position, out _, out _))
                {
                    bool negative = current is '-';
                    if (negative) _position++;
                    if (_position >= expression.Length || !TryDigit(expression, _position, out int digit, out int width))
                        throw LexerError(_line, column, "-");
                    var canonical = new StringBuilder();
                    canonical.Append((char)('0' + digit));
                    _position += width;
                    while (_position < expression.Length && TryDigit(expression, _position, out digit, out width))
                    {
                        canonical.Append((char)('0' + digit));
                        _position += width;
                    }
                    return new Token(TokenKind.Number, "", MakeNumber(negative, canonical.ToString()), _line, startOffset, column);
                }
                var kind = current switch
                {
                    '$' => TokenKind.Root,
                    '.' => TokenKind.Dot,
                    '*' => TokenKind.Star,
                    '[' => TokenKind.LeftBracket,
                    ']' => TokenKind.RightBracket,
                    '(' => TokenKind.LeftParen,
                    ')' => TokenKind.RightParen,
                    ',' => TokenKind.Comma,
                    ':' => TokenKind.Colon,
                    '|' => TokenKind.Pipe,
                    '&' => TokenKind.Amp,
                    '~' => TokenKind.Tilde,
                    _ => throw LexerError(_line, column, expression.Substring(_position, char.IsSurrogatePair(expression, _position) ? 2 : 1))
                };
                _position++;
                return new Token(kind, current.ToString(), default, _line, startOffset, column);
            }
            return new Token(TokenKind.End, "", default, _line, ScalarOffset(expression.Length), _offset - _latestNewline);
        }

        /// <summary>
        /// The reference lexes numbers with <c>-?\d+</c> and converts with CPython <c>int()</c>, so a
        /// decimal digit of any script is accepted and re-rendered as its ASCII value.
        /// </summary>
        private static bool TryDigit(string expression, int position, out int value, out int width)
        {
            char current = expression[position];
            if (char.IsHighSurrogate(current) && position + 1 < expression.Length && char.IsLowSurrogate(expression[position + 1]))
            {
                value = CharUnicodeInfo.GetDecimalDigitValue(expression, position);
                width = 2;
                return value >= 0;
            }
            value = char.IsAsciiDigit(current) ? current - '0' : CharUnicodeInfo.GetDecimalDigitValue(expression, position);
            width = 1;
            return value >= 0;
        }

        private static (string Value, int Next, int Closing) ReadQuoted(string expression, int position, char quote, int line, int column)
        {
            string state = quote switch
            {
                '\'' => "singlequoted field",
                '"' => "doublequoted field",
                _ => "backquoted operator"
            };
            var value = new StringBuilder();
            int index = position + 1;
            while (index < expression.Length)
            {
                char current = expression[index];
                if (current == '\\')
                {
                    // The released escape rule is `\\.`, and `.` never matches a line feed, so a
                    // backslash before LF or at the end of the expression leaves the escape
                    // unmatched and the quoted-state error rule reports the backslash itself.
                    if (index + 1 >= expression.Length || expression[index + 1] is '\n')
                        throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Lexer, "JsonPathLexerError",
                            $"Error on line {line}, col {column + CodePointCount(expression.AsSpan(position, index - position))} while lexing {state}: Unexpected character: \\ ");
                    value.Append(expression[index + 1]);
                    index += 2;
                    continue;
                }
                if (current == quote) return (value.ToString(), index + 1, index);
                value.Append(current);
                index++;
            }
            throw new LegacyJsonPathException(LegacyJsonPathErrorKind.Lexer, "JsonPathLexerError",
                "Unexpected EOF in string literal or identifier");
        }

        private static LegacyJsonPathException LexerError(int line, int column, string unexpected) =>
            new(LegacyJsonPathErrorKind.Lexer, "JsonPathLexerError",
                $"Error on line {line}, col {column}: Unexpected character: {unexpected} ");

        /// <summary>
        /// Builds the reference number from ASCII-rendered digits. Leading zeros disappear as they do
        /// through <c>int()</c>, <c>-0</c> prints as <c>0</c>, and a value beyond <see cref="long" />
        /// keeps its full text because the reference keeps arbitrary precision.
        /// </summary>
        private static Number MakeNumber(bool negative, string digits)
        {
            int offset = 0;
            while (offset < digits.Length - 1 && digits[offset] == '0') offset++;
            ReadOnlySpan<char> significant = digits.AsSpan(offset);
            bool zero = significant.Length == 1 && significant[0] == '0';
            string canonical = negative && !zero ? "-" + significant.ToString() : significant.ToString();
            bool fits = long.TryParse(canonical, NumberStyles.AllowLeadingSign, CultureInfo.InvariantCulture, out long value);
            return new Number(canonical, value, negative, !fits);
        }

        private static bool IsIdentifierStart(string expression, int position)
        {
            char value = expression[position];
            if (char.IsAsciiLetter(value) || value is '_' or '@' || IsCjk(value)) return true;
            return char.IsHighSurrogate(value) && position + 1 < expression.Length
                && char.IsLowSurrogate(expression[position + 1]) && IsEmojiScalar(char.ConvertToUtf32(value, expression[position + 1]));
        }

        private static bool IsIdentifierPart(string expression, int position)
        {
            char value = expression[position];
            if (char.IsAsciiLetterOrDigit(value) || value is '_' or '@' or '-' || IsCjk(value)) return true;
            return char.IsHighSurrogate(value) && position + 1 < expression.Length
                && char.IsLowSurrogate(expression[position + 1]) && IsEmojiScalar(char.ConvertToUtf32(value, expression[position + 1]));
        }

        private static bool IsCjk(char value) => value is >= '\u4E00' and <= '\u9FA5';

        private static bool IsEmojiScalar(int scalar) => scalar is >= 0x1F600 and <= 0x1F64F;
    }
}
