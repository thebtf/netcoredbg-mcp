using System.Buffers;
using System.Globalization;
using System.Text;

namespace NetCoreDbg.Mcp.CodeSearch.Core;

/// <summary>CPython <c>re.error</c> equivalent: message, offending pattern and pattern offset.</summary>
public sealed class PythonRegexException : ArgumentException
{
    internal PythonRegexException(string reason) : base(reason) { Reason = reason; }

    private PythonRegexException(string reason, string pattern, int position, string description) : base(description)
    {
        Reason = reason;
        Pattern = pattern;
        Position = position;
    }

    public string Reason { get; }
    public string? Pattern { get; }
    public int? Position { get; }

    internal static PythonRegexException At(string reason, string pattern, int unitOffset)
    {
        int point = 0, line = 1, column = 1;
        for (int i = 0; i < Math.Min(unitOffset, pattern.Length); point++)
        {
            if (pattern[i] == '\n') { line++; column = 1; } else { column++; }
            i += char.IsSurrogatePair(pattern, i) ? 2 : 1;
        }
        var detail = FormattableString.Invariant($"{reason} at position {point}");
        if (pattern.Contains('\n')) detail += FormattableString.Invariant($" (line {line}, column {column})");
        return new(reason, pattern, point, detail);
    }
}

internal enum PythonRegexOp
{
    Failure,
    Any,
    Assert,
    AssertNot,
    AtomicGroup,
    Branch,
    Category,
    GroupRef,
    GroupReferenceExists,
    In,
    Literal,
    NotLiteral,
    MaxRepeat,
    MinRepeat,
    PossessiveRepeat,
    Range,
    SubPattern,
    At,
}

internal enum PythonRegexCategory
{
    Digit,
    Space,
    Word,
}

internal enum PythonRegexAnchor
{
    Beginning,
    BeginningString,
    Boundary,
    NonBoundary,
    End,
    EndString,
}

internal sealed class PythonRegexNode
{
    internal PythonRegexNode(PythonRegexOp op)
    {
        Op = op;
    }

    internal PythonRegexOp Op { get; set; }

    internal int Value { get; set; }
    internal long Minimum { get; set; }
    internal long Maximum { get; set; }
    /// <summary>True when a repeat has no finite upper bound, so the width is the unbounded ceiling.</summary>
    internal bool Unbounded { get; set; }
    /// <summary>Width of a backreference or lookbehind body; <see cref="PythonRegexProgram.MaxWidth" /> when unbounded.</summary>
    internal long MinimumWidth { get; set; }
    internal long MaximumWidth { get; set; }
    /// <summary>Distinguishes a lookbehind assertion from a lookahead one, including a zero-width body.</summary>
    internal bool LookBehind { get; set; }
    /// <summary>Effective flags where this node is matched, resolved at parse time as CPython does.</summary>
    internal int Flags { get; set; }
    internal PythonRegexCategory Category { get; set; }
    internal PythonRegexAnchor Anchor { get; set; }
    internal bool Negated { get; set; }
    internal int Group { get; set; }
    internal int Condition { get; set; }
    internal int AddFlags { get; set; }
    internal int RemoveFlags { get; set; }
    internal PythonRegexNode? Yes { get; set; }
    internal PythonRegexNode? No { get; set; }
    internal List<PythonRegexNode> Items { get; } = new();
    internal List<PythonRegexNode> Branches { get; } = new();
    internal List<PythonRegexNode> Set { get; } = new();

    /// <summary>Mirrors <c>SubPattern.getwidth()</c>: the (min, max) width of this node.</summary>
    internal (long Minimum, long Maximum) Width(Action? budget = null)
    {
        budget?.Invoke();
        switch (Op)
        {
            case PythonRegexOp.Branch:
                {
                    var low = PythonRegexProgram.MaxWidth;
                    var high = 0L;
                    foreach (var branch in Branches)
                    {
                        var (branchLow, branchHigh) = branch.Width(budget);
                        low = Math.Min(low, branchLow);
                        high = Math.Max(high, branchHigh);
                    }

                    return (Branches.Count == 0 ? 0 : low, high);
                }
            case PythonRegexOp.SubPattern:
                {
                    var low = 0L;
                    var high = 0L;
                    foreach (var item in Items)
                    {
                        var (itemLow, itemHigh) = item.Width(budget);
                        low = Add(low, itemLow);
                        high = Add(high, itemHigh);
                    }

                    return (low, high);
                }
            case PythonRegexOp.AtomicGroup:
                {
                    var low = 0L;
                    var high = 0L;
                    foreach (var item in Items)
                    {
                        var (itemLow, itemHigh) = item.Width(budget);
                        low = Add(low, itemLow);
                        high = Add(high, itemHigh);
                    }

                    return (low, high);
                }
            case PythonRegexOp.MaxRepeat:
            case PythonRegexOp.MinRepeat:
            case PythonRegexOp.PossessiveRepeat:
                {
                    var (bodyLow, bodyHigh) = Items[0].Width(budget);
                    var low = Multiply(bodyLow, Minimum);
                    var high = Unbounded && bodyHigh > 0
                        ? PythonRegexProgram.MaxWidth
                        : Multiply(bodyHigh, Maximum);
                    return (low, high);
                }
            case PythonRegexOp.GroupRef:
                return (MinimumWidth, MaximumWidth);
            case PythonRegexOp.GroupReferenceExists:
                {
                    var (yesLow, yesHigh) = Yes!.Width(budget);
                    if (No is not null)
                    {
                        var (noLow, noHigh) = No.Width(budget);
                        yesLow = Math.Min(yesLow, noLow);
                        yesHigh = Math.Max(yesHigh, noHigh);
                    }
                    else
                    {
                        yesLow = 0;
                    }

                    return (yesLow, yesHigh);
                }
            case PythonRegexOp.Any:
            case PythonRegexOp.Category:
            case PythonRegexOp.In:
            case PythonRegexOp.Literal:
            case PythonRegexOp.NotLiteral:
            case PythonRegexOp.Range:
                return (1, 1);
            default:
                return (0, 0);
        }
    }

    private static long Add(long left, long right) => Math.Min(left + right, PythonRegexProgram.MaxWidth);

    private static long Multiply(long value, long factor)
    {
        if (value == 0 || factor == 0)
        {
            return 0;
        }

        return value > PythonRegexProgram.MaxWidth / factor ? PythonRegexProgram.MaxWidth : value * factor;
    }
}

/// <summary>Flags mirrored from CPython <c>re</c>; values match <c>re._constants</c>.</summary>
public static class PythonRegexFlags
{
    public const int None = 0;
    public const int IgnoreCase = 2;
    public const int Multiline = 8;
    public const int DotAll = 16;
    public const int Verbose = 64;
    public const int Ascii = 256;

    internal const int Locale = 4;
    internal const int Unicode = 32;
    internal const int Template = 1;
    internal const int Debug = 128;
    internal const int TypeFlags = Ascii | Locale | Unicode;
    internal const int Global = Debug | Template;
}

internal sealed class PythonRegexProgram
{
    /// <summary>Mirrors CPython <c>re._parser.MAXREPEAT</c>, the sentinel a star or plus repeat stores.</summary>
    internal const long MaxRepeat = 0xFFFFFFFF;
    internal const int MaxGroups = 0x3FFFFFFF;
    /// <summary>Mirrors CPython <c>re._parser</c>: the largest accepted repeat bound, one less than <c>MAXREPEAT</c>.</summary>
    internal const long MaxRepeatBound = MaxRepeat - 1;
    /// <summary>Mirrors CPython <c>re._parser.MAXWIDTH</c>: the ceiling <c>getwidth()</c> clamps every sum to.</summary>
    internal const long MaxWidth = long.MaxValue / 2;

    internal PythonRegexProgram(PythonRegexNode root, int groups, int flags,
        Dictionary<string, int> groupIndex, Dictionary<int, int> groupReferencePositions)
    {
        Root = root;
        Groups = groups;
        Flags = flags;
        GroupIndex = groupIndex;
        GroupReferencePositions = groupReferencePositions;
    }

    internal PythonRegexNode Root { get; }
    internal int Groups { get; }
    internal int Flags { get; }
    internal Dictionary<string, int> GroupIndex { get; }
    internal Dictionary<int, int> GroupReferencePositions { get; }
}

/// <summary>
/// Parser for the Python string-pattern dialect used by source and output search.
/// </summary>
internal sealed class PythonRegexParser
{
    /// <summary>Mirrors CPython <c>re._compiler.MAXCODE</c>: the ceiling a fixed lookbehind width may not exceed.</summary>
    private const long MaxCode = 0xFFFFFFFF;

    private const string AsciiLetters = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ";
    private const string SpecialCharacters = @".\[{()*+?^$|";
    private const string DecimalDigits = "0123456789";
    private const string HexDigits = "0123456789abcdefABCDEF";
    private const string OctalDigits = "01234567";
    private const string Whitespace = " \t\n\r\v\f";

    private static readonly Dictionary<string, (PythonRegexOp Op, int Value)> LiteralEscapes = new(StringComparer.Ordinal)
    {
        [@"\a"] = (PythonRegexOp.Literal, '\a'),
        [@"\b"] = (PythonRegexOp.Literal, '\b'),
        [@"\f"] = (PythonRegexOp.Literal, '\f'),
        [@"\n"] = (PythonRegexOp.Literal, '\n'),
        [@"\r"] = (PythonRegexOp.Literal, '\r'),
        [@"\t"] = (PythonRegexOp.Literal, '\t'),
        [@"\v"] = (PythonRegexOp.Literal, '\v'),
        [@"\\"] = (PythonRegexOp.Literal, '\\'),
    };

    private static readonly Dictionary<string, PythonRegexAnchor> AnchorEscapes = new(StringComparer.Ordinal)
    {
        [@"\A"] = PythonRegexAnchor.BeginningString,
        [@"\b"] = PythonRegexAnchor.Boundary,
        [@"\B"] = PythonRegexAnchor.NonBoundary,
        [@"\Z"] = PythonRegexAnchor.EndString,
    };

    private static readonly Dictionary<string, (PythonRegexCategory Category, bool Negated)> CategoryEscapes =
        new(StringComparer.Ordinal)
        {
            [@"\d"] = (PythonRegexCategory.Digit, false),
            [@"\D"] = (PythonRegexCategory.Digit, true),
            [@"\s"] = (PythonRegexCategory.Space, false),
            [@"\S"] = (PythonRegexCategory.Space, true),
            [@"\w"] = (PythonRegexCategory.Word, false),
            [@"\W"] = (PythonRegexCategory.Word, true),
        };

    private static readonly Dictionary<char, int> FlagLetters = new()
    {
        ['i'] = PythonRegexFlags.IgnoreCase,
        ['L'] = PythonRegexFlags.Locale,
        ['m'] = PythonRegexFlags.Multiline,
        ['s'] = PythonRegexFlags.DotAll,
        ['x'] = PythonRegexFlags.Verbose,
        ['a'] = PythonRegexFlags.Ascii,
        ['t'] = PythonRegexFlags.Template,
        ['u'] = PythonRegexFlags.Unicode,
    };

    private readonly string _pattern;
    private readonly State _state = new();
    private readonly PythonUnicodeTables _unicode = PythonUnicodeTables.Instance;
    private readonly long _deadline;
    private int _index;
    private readonly Action _traversalTick;
    private int _budgetSteps;
    private string? _next;

    private PythonRegexParser(string pattern, TimeSpan timeout)
    {
        _pattern = pattern;
        _traversalTick = CheckTraversalBudget;
        _deadline = timeout == Timeout.InfiniteTimeSpan
            ? long.MaxValue
            : Environment.TickCount64 + Math.Max(1L, (long)timeout.TotalMilliseconds);
        Advance();
    }

    internal static PythonRegexProgram Parse(string pattern, int flags, TimeSpan timeout)
    {
        ArgumentNullException.ThrowIfNull(pattern);
        var parser = new PythonRegexParser(pattern, timeout);
        parser._state.Flags = flags;
        var root = parser.ParseSub((flags & PythonRegexFlags.Verbose) != 0, 0);
        if (parser._next is not null)
        {
            throw PythonRegexException.At("unbalanced parenthesis", pattern, parser.Tell());
        }

        foreach (var (group, position) in parser._state.GroupReferencePositions)
        {
            if (group >= parser._state.Groups)
            {
                throw PythonRegexException.At($"invalid group reference {group}", pattern, position);
            }
        }

        var effective = FixFlags(parser._state.Flags);
        parser.ApplyFlags(root, effective);
        parser.CheckBudget();
        return new PythonRegexProgram(root, parser._state.Groups - 1, effective,
            new Dictionary<string, int>(parser._state.GroupNames, StringComparer.Ordinal),
            new Dictionary<int, int>(parser._state.GroupReferencePositions));
    }

    /// <summary>Resolves the flags in force for every node, exactly as CPython's compiler combines them.</summary>
    private void ApplyFlags(PythonRegexNode node, int flags)
    {
        CheckTraversalBudget();
        node.Flags = flags;
        switch (node.Op)
        {
            case PythonRegexOp.SubPattern:
            case PythonRegexOp.AtomicGroup:
                var inner = (node.AddFlags & PythonRegexFlags.TypeFlags) != 0
                    ? (flags & ~PythonRegexFlags.TypeFlags) | node.AddFlags
                    : flags | node.AddFlags;
                inner &= ~node.RemoveFlags;
                foreach (var item in node.Items)
                {
                    ApplyFlags(item, inner);
                }

                return;

            case PythonRegexOp.Branch:
                foreach (var branch in node.Branches)
                {
                    ApplyFlags(branch, flags);
                }

                return;

            case PythonRegexOp.MaxRepeat:
            case PythonRegexOp.MinRepeat:
            case PythonRegexOp.PossessiveRepeat:
                foreach (var item in node.Items)
                {
                    ApplyFlags(item, flags);
                }

                return;

            case PythonRegexOp.Assert:
            case PythonRegexOp.AssertNot:
                // The release validates lookbehind width only after the full pattern parsed.
                if (node.LookBehind)
                {
                    var (minimum, maximum) = node.Items[0].Width(_traversalTick);
                    if (minimum > MaxCode) throw new PythonRegexException("looks too much behind");
                    if (minimum != maximum) throw new PythonRegexException("look-behind requires fixed-width pattern");
                    node.Maximum = maximum;
                }
                foreach (var item in node.Items)
                {
                    ApplyFlags(item, flags);
                }

                return;

            case PythonRegexOp.GroupReferenceExists:
                if (node.Yes is not null)
                {
                    ApplyFlags(node.Yes, flags);
                }

                if (node.No is not null)
                {
                    ApplyFlags(node.No, flags);
                }

                return;

            case PythonRegexOp.In:
            case PythonRegexOp.NotLiteral:
                foreach (var item in node.Set)
                {
                    ApplyFlags(item, flags);
                }

                return;
        }
    }

    private static int FixFlags(int flags)
    {
        if ((flags & PythonRegexFlags.Ascii) != 0)
        {
            if ((flags & PythonRegexFlags.Unicode) != 0)
            {
                throw new PythonRegexException("ASCII and UNICODE flags are incompatible");
            }

            return flags & ~PythonRegexFlags.Unicode;
        }

        return flags | PythonRegexFlags.Unicode;
    }

    private int Tell() => _index - (_next?.Length ?? 0);

    private void CheckBudget()
    {
        if (Environment.TickCount64 > _deadline)
        {
            throw new PythonRegexTimeoutException();
        }
    }

    private void CheckTraversalBudget()
    {
        if ((++_budgetSteps & 255) == 0) CheckBudget();
    }

    private void Advance()
    {
        CheckTraversalBudget();
        if (_index >= _pattern.Length)
        {
            _next = null;
            return;
        }

        var character = _pattern[_index];
        if (character == '\\')
        {
            if (_index + 1 >= _pattern.Length)
            {
                throw PythonRegexException.At("bad escape (end of pattern)", _pattern, _pattern.Length - 1);
            }

            var escaped = _pattern[_index + 1];
            if (char.IsHighSurrogate(escaped) && _index + 2 < _pattern.Length
                && char.IsLowSurrogate(_pattern[_index + 2]))
            {
                _next = _pattern.Substring(_index, 3);
                _index += 3;
                return;
            }

            _next = _pattern.Substring(_index, 2);
            _index += 2;
            return;
        }

        _next = char.IsHighSurrogate(character) && _index + 1 < _pattern.Length
            && char.IsLowSurrogate(_pattern[_index + 1])
                ? _pattern.Substring(_index, 2)
                : character.ToString();
        _index += _next.Length;
    }

    private bool Match(string character)
    {
        if (_next != character)
        {
            return false;
        }

        Advance();
        return true;
    }

    private string Get()
    {
        var current = _next ?? throw PythonRegexException.At("unexpected end of pattern", _pattern, Tell());
        Advance();
        return current;
    }

    private string GetWhile(int count, string charset)
    {
        var result = new StringBuilder();
        for (var index = 0; index < count; index++)
        {
            if (_next is null || _next.Length != 1 || !charset.Contains(_next[0]))
            {
                break;
            }

            result.Append(_next);
            Advance();
        }

        return result.ToString();
    }

    private string GetUntil(string terminator, string name)
    {
        var result = new StringBuilder();
        while (true)
        {
            if (_next is null)
            {
                throw Error(result.Length == 0
                    ? "missing " + name
                    : $"missing {terminator}, unterminated name", result.Length);
            }

            var current = _next;
            Advance();
            if (current == terminator)
            {
                if (result.Length == 0)
                {
                    throw Error("missing " + name, 1);
                }

                return result.ToString();
            }

            result.Append(current);
        }
    }

    private PythonRegexException Error(string message, int offset = 0) =>
        PythonRegexException.At(message, _pattern, Math.Max(0, Tell() - offset));

    private bool IsIdentifier(string name)
    {
        if (name.Length == 0)
        {
            return false;
        }

        var rest = name.AsSpan();
        var first = true;
        while (!rest.IsEmpty)
        {
            if (Rune.DecodeFromUtf16(rest, out var rune, out var consumed) != OperationStatus.Done)
            {
                return false;
            }

            if (rune.Value != '_')
            {
                var allowed = first
                    ? _unicode.IsIdentifierStart(rune.Value)
                    : _unicode.IsIdentifierContinue(rune.Value);
                if (!allowed)
                {
                    return false;
                }
            }

            first = false;
            rest = rest[consumed..];
        }

        return true;
    }

    private void CheckGroupName(string name, int offset)
    {
        if (!IsIdentifier(name))
        {
            throw Error($"bad character in group name '{name}'", name.Length + offset);
        }
    }

    private (PythonRegexOp Op, int Value) ClassEscape(string escape)
    {
        if (LiteralEscapes.TryGetValue(escape, out var literal))
        {
            return literal;
        }

        if (CategoryEscapes.TryGetValue(escape, out var category))
        {
            return (PythonRegexOp.Category, (int)category.Category | (category.Negated ? 0x100 : 0));
        }

        if (escape.Length > 2)
        {
            return (PythonRegexOp.Literal, EscapeCodePoint(escape));
        }

        var kind = escape.Length > 1 ? escape[1] : '\0';
        switch (kind)
        {
            case 'x':
                return LiteralHex(escape, 2, 4);
            case 'u':
                return LiteralHex(escape, 4, 6);
            case 'U':
                return LiteralHex(escape, 8, 10);
            case 'N':
                return LiteralNamed(escape);
            case >= '0' and <= '7':
                {
                    escape += GetWhile(2, OctalDigits);
                    var octal = Convert.ToInt32(escape[1..], 8);
                    if (octal > 0xFF)
                    {
                        throw Error($"octal escape value {escape} outside of range 0-0o377", escape.Length);
                    }

                    return (PythonRegexOp.Literal, octal);
                }
            case >= '8' and <= '9':
                throw Error($"bad escape {escape}", escape.Length);
        }

        if (escape.Length == 2)
        {
            if (AsciiLetters.Contains(escape[1]))
            {
                throw Error($"bad escape {escape}", escape.Length);
            }

            return (PythonRegexOp.Literal, escape[1]);
        }

        throw Error($"bad escape {escape}", escape.Length);
    }

    private (PythonRegexOp Op, int Value) LiteralHex(string escape, int digits, int expectedLength)
    {
        escape += GetWhile(digits, HexDigits);
        if (escape.Length != expectedLength)
        {
            throw Error($"incomplete escape {escape}", escape.Length);
        }

        var value = Convert.ToUInt32(escape[2..], 16);
        if (value > 0x10FFFF)
        {
            throw Error($"bad escape {escape}", escape.Length);
        }

        return (PythonRegexOp.Literal, (int)value);
    }

    private (PythonRegexOp Op, int Value) LiteralNamed(string escape)
    {
        if (!Match("{"))
        {
            throw Error("missing {");
        }

        var name = GetUntil("}", "character name");
        if (!_unicode.TryLookup(name, out var codePoint))
        {
            throw Error($"undefined character name '{name}'", name.Length + 4);
        }

        return (PythonRegexOp.Literal, codePoint);
    }

    private PythonRegexNode Escape(string escape)
    {
        if (AnchorEscapes.TryGetValue(escape, out var anchor))
        {
            return new PythonRegexNode(PythonRegexOp.At) { Anchor = anchor };
        }

        if (CategoryEscapes.TryGetValue(escape, out var category))
        {
            var node = new PythonRegexNode(category.Negated ? PythonRegexOp.NotLiteral : PythonRegexOp.In)
            {
                Negated = category.Negated,
                Category = category.Category,
            };
            node.Set.Add(new PythonRegexNode(PythonRegexOp.Category) { Category = category.Category });
            return node;
        }

        if (LiteralEscapes.TryGetValue(escape, out var literal))
        {
            return new PythonRegexNode(PythonRegexOp.Literal) { Value = literal.Value };
        }

        if (escape.Length > 2)
        {
            return new PythonRegexNode(PythonRegexOp.Literal) { Value = EscapeCodePoint(escape) };
        }

        var kind = escape.Length > 1 ? escape[1] : '\0';
        return kind switch
        {
            'x' => new PythonRegexNode(PythonRegexOp.Literal) { Value = LiteralHex(escape, 2, 4).Value },
            'u' => new PythonRegexNode(PythonRegexOp.Literal) { Value = LiteralHex(escape, 4, 6).Value },
            'U' => new PythonRegexNode(PythonRegexOp.Literal) { Value = LiteralHex(escape, 8, 10).Value },
            'N' => new PythonRegexNode(PythonRegexOp.Literal) { Value = LiteralNamed(escape).Value },
            '0' => new PythonRegexNode(PythonRegexOp.Literal)
            {
                Value = Convert.ToInt32((escape + GetWhile(2, OctalDigits))[1..], 8),
            },
            >= '1' and <= '9' => GroupReferenceEscape(escape),
            _ => SingletonEscape(escape),
        };
    }

    /// <summary>The code point a one-character escape denotes; a non-BMP payload arrives as a surrogate pair.</summary>
    private static int EscapeCodePoint(string escape) => escape.Length == 2
        ? escape[1]
        : char.ConvertToUtf32(escape[1], escape[2]);

    private PythonRegexNode SingletonEscape(string escape)
    {
        if (escape.Length == 2)
        {
            if (AsciiLetters.Contains(escape[1]))
            {
                throw Error($"bad escape {escape}", escape.Length);
            }

            return new PythonRegexNode(PythonRegexOp.Literal) { Value = escape[1] };
        }

        throw Error($"bad escape {escape}", escape.Length);
    }

    private PythonRegexNode GroupReferenceEscape(string escape)
    {
        if (_next is { Length: 1 } following && DecimalDigits.Contains(following[0]))
        {
            escape += Get();
            var threeOctal = OctalDigits.Contains(escape[1]) && OctalDigits.Contains(escape[2])
                && _next is { Length: 1 } third && OctalDigits.Contains(third[0]);
            if (threeOctal)
            {
                escape += Get();
                var octal = Convert.ToInt32(escape[1..], 8);
                if (octal > 0xFF)
                {
                    throw Error($"octal escape value {escape} outside of range 0-0o377", escape.Length);
                }

                return new PythonRegexNode(PythonRegexOp.Literal) { Value = octal };
            }
        }

        var group = int.Parse(escape[1..], CultureInfo.InvariantCulture);
        if (group < _state.Groups)
        {
            if (!_state.CheckGroup(group))
            {
                throw Error("cannot refer to an open group", escape.Length);
            }

            CheckLookBehindGroup(group);
            return _state.GroupReference(group);
        }

        throw Error($"invalid group reference {group}", escape.Length - 1);
    }

    private void CheckLookBehindGroup(int group)
    {
        if (_state.LookBehindGroups is null)
        {
            return;
        }

        if (!_state.CheckGroup(group))
        {
            throw Error("cannot refer to an open group");
        }

        if (group >= _state.LookBehindGroups)
        {
            throw Error("cannot refer to group defined in the same lookbehind subpattern");
        }
    }

    private PythonRegexNode ParseSub(bool verbose, int nested)
    {
        CheckBudget();
        var items = new List<PythonRegexNode>();
        while (true)
        {
            items.Add(Parse(verbose, nested + 1, nested == 0 && items.Count == 0));
            if (!Match("|"))
            {
                break;
            }

            if (nested == 0)
            {
                verbose = (_state.Flags & PythonRegexFlags.Verbose) != 0;
            }
        }

        if (items.Count == 1)
        {
            return items[0];
        }

        if (TrySharedPrefix(items, out var prefix))
        {
            var reduced = new PythonRegexNode(PythonRegexOp.Branch);
            reduced.Branches.AddRange(items);
            if (prefix is not null)
            {
                var sequence = new PythonRegexNode(PythonRegexOp.SubPattern);
                sequence.Items.Add(prefix);
                sequence.Items.Add(reduced);
                return sequence;
            }

            return reduced;
        }

        var branch = new PythonRegexNode(PythonRegexOp.Branch);
        branch.Branches.AddRange(items);
        return branch;
    }

    /// <summary>
    /// Mirrors the CPython branch folding that changes observable acceptance: an alternation whose
    /// items all start with the same node, or that is a pure character set, collapses.
    /// </summary>
    private static bool TrySharedPrefix(List<PythonRegexNode> items, out PythonRegexNode? prefix)
    {
        prefix = null;
        while (true)
        {
            PythonRegexNode? candidate = null;
            var shared = true;
            foreach (var item in items)
            {
                var head = First(item);
                if (head is null)
                {
                    shared = false;
                    break;
                }

                if (candidate is null)
                {
                    candidate = head;
                }
                else if (!ReferenceEquals(candidate, head))
                {
                    shared = false;
                    break;
                }
            }

            if (!shared || candidate is null)
            {
                return prefix is not null;
            }

            foreach (var item in items)
            {
                RemoveFirst(item);
            }

            prefix = candidate;
            return true;
        }
    }

    private static PythonRegexNode? First(PythonRegexNode node) =>
        node.Op == PythonRegexOp.SubPattern && node.Items.Count > 0 ? node.Items[0] : null;

    private static void RemoveFirst(PythonRegexNode node)
    {
        if (node.Items.Count > 0)
        {
            node.Items.RemoveAt(0);
        }
    }

    private PythonRegexNode Parse(bool verbose, int nested, bool first)
    {
        // Both alternation and conditional branches enter here before descending again.
        if (!System.Runtime.CompilerServices.RuntimeHelpers.TryEnsureSufficientExecutionStack())
            throw Error("maximum recursion depth exceeded");
        CheckBudget();
        var nodes = new List<PythonRegexNode>();
        while (true)
        {
            var current = _next;
            if (current is null || current is "|" or ")")
            {
                break;
            }

            Get();
            if (verbose)
            {
                if (current.Length == 1 && Whitespace.Contains(current[0]))
                {
                    continue;
                }

                if (current == "#")
                {
                    while (true)
                    {
                        if (_next is null)
                        {
                            break;
                        }

                        var skipped = Get();
                        if (skipped == "\n")
                        {
                            break;
                        }
                    }

                    continue;
                }
            }

            if (current[0] == '\\')
            {
                nodes.Add(Escape(current));
            }
            else if (!SpecialCharacters.Contains(current[0]))
            {
                nodes.Add(new PythonRegexNode(PythonRegexOp.Literal) { Value = CodePoint(current) });
            }
            else
            {
                switch (current[0])
                {
                    case '[':
                        nodes.Add(ParseSet());
                        break;
                    case '*' or '+' or '?' or '{':
                        ParseRepeat(nodes, current);
                        break;
                    case '.':
                        nodes.Add(new PythonRegexNode(PythonRegexOp.Any));
                        break;
                    case '(':
                        verbose = ParseGroup(nodes, verbose, nested, first) ?? verbose;
                        break;
                    case '^':
                        nodes.Add(new PythonRegexNode(PythonRegexOp.At) { Anchor = PythonRegexAnchor.Beginning });
                        break;
                    case '$':
                        nodes.Add(new PythonRegexNode(PythonRegexOp.At) { Anchor = PythonRegexAnchor.End });
                        break;
                    default:
                        throw new InvalidOperationException($"Unsupported special character '{current}'.");
                }
            }
        }

        var sequence = new PythonRegexNode(PythonRegexOp.SubPattern);
        sequence.Items.AddRange(nodes);
        return sequence;
    }

    private PythonRegexNode ParseSet()
    {
        var start = Tell() - 1;
        var negated = Match("^");
        var items = new List<PythonRegexNode>();
        while (true)
        {
            var current = _next;
            if (current is null)
            {
                throw Error("unterminated character set", Tell() - start);
            }

            Get();
            if (current == "]" && items.Count > 0)
            {
                break;
            }

            ParseSetMember(items, current, start, out var stop);
            if (stop)
            {
                break;
            }
        }

        var distinct = Distinct(items);
        if (distinct.Count == 1 && distinct[0].Op == PythonRegexOp.Literal)
        {
            return negated
                ? new PythonRegexNode(PythonRegexOp.NotLiteral) { Value = distinct[0].Value }
                : distinct[0];
        }

        if (negated)
        {
            var negate = new PythonRegexNode(PythonRegexOp.In) { Negated = true };
            negate.Set.AddRange(distinct);
            return negate;
        }

        var set = new PythonRegexNode(PythonRegexOp.In);
        set.Set.AddRange(distinct);
        return set;
    }

    private void ParseSetMember(List<PythonRegexNode> items, string current, int start, out bool stop)
    {
        stop = false;
        if (current[0] == '\\')
        {
            var escaped = ClassEscape(current);
            if (!Match("-"))
            {
                items.Add(CategoryOrLiteral(escaped));
                return;
            }

            ParseRangeTail(items, current, escaped, start, out stop);
            return;
        }

        var first = (Op: PythonRegexOp.Literal, Value: CodePoint(current));
        if (!Match("-"))
        {
            items.Add(new PythonRegexNode(PythonRegexOp.Literal) { Value = first.Value });
            return;
        }

        ParseRangeTail(items, current, first, start, out stop);
    }

    private void ParseRangeTail(List<PythonRegexNode> items, string current,
        (PythonRegexOp Op, int Value) first, int start, out bool stop)
    {
        stop = false;
        var upper = _next;
        if (upper is null)
        {
            throw Error("unterminated character set", Tell() - start);
        }

        Get();
        if (upper == "]")
        {
            items.Add(CategoryOrLiteral(first));
            items.Add(new PythonRegexNode(PythonRegexOp.Literal) { Value = '-' });
            stop = true;
            return;
        }

        var second = upper[0] == '\\'
            ? ClassEscape(upper)
            : (Op: PythonRegexOp.Literal, Value: CodePoint(upper));
        if (first.Op != PythonRegexOp.Literal || second.Op != PythonRegexOp.Literal)
        {
            throw Error($"bad character range {current}-{upper}", current.Length + 1 + upper.Length);
        }

        if (second.Value < first.Value)
        {
            throw Error($"bad character range {current}-{upper}", current.Length + 1 + upper.Length);
        }

        var range = new PythonRegexNode(PythonRegexOp.Range) { Value = first.Value };
        range.Minimum = first.Value;
        range.Maximum = second.Value;
        items.Add(range);
    }

    private static PythonRegexNode CategoryOrLiteral((PythonRegexOp Op, int Value) escaped)
    {
        if (escaped.Op == PythonRegexOp.Category)
        {
            var encoded = escaped.Value;
            return new PythonRegexNode(PythonRegexOp.Category)
            {
                Category = (PythonRegexCategory)(encoded & 0xFF),
                Negated = (encoded & 0x100) != 0,
            };
        }

        return new PythonRegexNode(PythonRegexOp.Literal) { Value = escaped.Value };
    }

    /// <summary>The code point a tokenizer token denotes (<c>ord(token)</c> in CPython).</summary>
    private static int CodePoint(string token) =>
        token.Length == 1 ? token[0] : char.ConvertToUtf32(token[0], token[1]);

    private static List<PythonRegexNode> Distinct(List<PythonRegexNode> items)
    {
        var result = new List<PythonRegexNode>(items.Count);
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var item in items)
        {
            if (seen.Add(Signature(item)))
            {
                result.Add(item);
            }
        }

        return result;
    }

    private static string Signature(PythonRegexNode node) => node.Op switch
    {
        PythonRegexOp.Literal or PythonRegexOp.NotLiteral => $"L{node.Value}",
        PythonRegexOp.Range => $"R{node.Minimum}:{node.Maximum}",
        PythonRegexOp.Category => $"C{(int)node.Category}:{node.Negated}",
        _ => node.Op.ToString(),
    };

    private void ParseRepeat(List<PythonRegexNode> nodes, string current)
    {
        var start = Tell();
        long minimum;
        long maximum;
        var unbounded = false;
        switch (current[0])
        {
            case '?':
                minimum = 0;
                maximum = 1;
                break;
            case '*':
                minimum = 0;
                maximum = PythonRegexProgram.MaxRepeat;
                unbounded = true;
                break;
            case '+':
                minimum = 1;
                maximum = PythonRegexProgram.MaxRepeat;
                unbounded = true;
                break;
            default:
                if (_next == "}")
                {
                    nodes.Add(new PythonRegexNode(PythonRegexOp.Literal) { Value = '{' });
                    return;
                }

                var lower = new StringBuilder();
                var upper = new StringBuilder();
                while (_next is { Length: 1 } low && DecimalDigits.Contains(low[0]))
                {
                    lower.Append(Get());
                }

                if (Match(","))
                {
                    while (_next is { Length: 1 } high && DecimalDigits.Contains(high[0]))
                    {
                        upper.Append(Get());
                    }
                }
                else
                {
                    upper.Append(lower);
                }

                if (!Match("}"))
                {
                    nodes.Add(new PythonRegexNode(PythonRegexOp.Literal) { Value = '{' });
                    _index = start;
                    Advance();
                    return;
                }

                minimum = 0;
                maximum = PythonRegexProgram.MaxRepeat;
                unbounded = true;
                if (lower.Length > 0)
                {
                    minimum = ParseRepeatBound(lower);
                }

                if (upper.Length > 0)
                {
                    maximum = ParseRepeatBound(upper);
                    unbounded = false;

                    if (maximum < minimum)
                    {
                        throw Error("min repeat greater than max repeat", Tell() - start);
                    }
                }

                break;
        }

        if (nodes.Count == 0)
        {
            throw Error("nothing to repeat", Tell() - start + current.Length);
        }

        var target = nodes[^1];
        if (target.Op == PythonRegexOp.At)
        {
            throw Error("nothing to repeat", Tell() - start + current.Length);
        }

        if (target.Op is PythonRegexOp.MaxRepeat or PythonRegexOp.MinRepeat or PythonRegexOp.PossessiveRepeat)
        {
            throw Error("multiple repeat", Tell() - start + current.Length);
        }

        var body = target;
        if (target.Op == PythonRegexOp.SubPattern && target.Group == 0
            && target.AddFlags == 0 && target.RemoveFlags == 0 && target.Items.Count == 1)
        {
            body = target.Items[0];
        }

        if (Match("?"))
        {
            nodes[^1] = Wrap(PythonRegexOp.MinRepeat, minimum, maximum, unbounded, body);
        }
        else if (Match("+"))
        {
            nodes[^1] = Wrap(PythonRegexOp.PossessiveRepeat, minimum, maximum, unbounded, body);
        }
        else
        {
            nodes[^1] = Wrap(PythonRegexOp.MaxRepeat, minimum, maximum, unbounded, body);
        }
    }

    /// <summary>
    /// Parses one decimal repeat bound. CPython accepts any bound below <c>MAXREPEAT</c> (4294967295) and raises an
    /// unpositioned <c>OverflowError</c> at or above it, so this raises the same message without a pattern position.
    /// </summary>
    private static long ParseRepeatBound(StringBuilder digits)
    {
        if (!long.TryParse(digits.ToString(), NumberStyles.None, CultureInfo.InvariantCulture, out var value)
            || value > PythonRegexProgram.MaxRepeatBound)
        {
            throw new PythonRegexException("the repetition number is too large");
        }

        return value;
    }

    private static PythonRegexNode Wrap(PythonRegexOp op, long minimum, long maximum, bool unbounded,
        PythonRegexNode body)
    {
        var node = new PythonRegexNode(op) { Minimum = minimum, Maximum = maximum, Unbounded = unbounded };
        node.Items.Add(body);
        return node;
    }

    private bool? ParseGroup(List<PythonRegexNode> nodes, bool verbose, int nested, bool first)
    {
        var start = Tell() - 1;
        var capture = true;
        var atomic = false;
        string? name = null;
        var addFlags = 0;
        var removeFlags = 0;
        if (Match("?"))
        {
            var kind = _next;
            if (kind is null)
            {
                throw Error("unexpected end of pattern");
            }

            Get();
            switch (kind[0])
            {
                case 'P':
                    name = ParsePythonExtension(nodes, name);
                    if (name is null)
                    {
                        return null;
                    }

                    break;

                case ':':
                    capture = false;
                    break;

                case '#':
                    while (true)
                    {
                        if (_next is null)
                        {
                            throw Error("missing ), unterminated comment", Tell() - start);
                        }

                        if (Get() == ")")
                        {
                            return null;
                        }
                    }

                case '=':
                case '!':
                    nodes.Add(ParseAssertion(kind[0] == '=', 1, verbose, nested, start));
                    return null;

                case '<':
                    {
                        var direction = _next;
                        if (direction is null)
                        {
                            throw Error("unexpected end of pattern");
                        }

                        Get();
                        if (direction is not ("=" or "!"))
                        {
                            throw Error("unknown extension ?<" + direction, direction.Length + 2);
                        }

                        nodes.Add(ParseAssertion(direction == "=", -1, verbose, nested, start));
                        return null;
                    }

                case '(':
                    ParseConditional(nodes, verbose, nested, start);
                    return null;

                case '>':
                    capture = false;
                    atomic = true;
                    break;

                default:
                    {
                        if (!FlagLetters.ContainsKey(kind[0]) && kind[0] != '-')
                        {
                            throw Error("unknown extension ?" + kind, kind.Length + 1);
                        }

                        var parsed = ParseFlags(kind);
                        if (parsed is null)
                        {
                            if (!first || nodes.Count > 0)
                            {
                                throw Error("global flags not at the start of the expression", Tell() - start);
                            }

                            return (_state.Flags & PythonRegexFlags.Verbose) != 0;
                        }

                        (addFlags, removeFlags) = parsed.Value;
                        capture = false;
                        break;
                    }
            }
        }

        int group = 0;
        if (capture)
        {
            if (name is not null && _state.GroupNames.TryGetValue(name, out var existing))
            {
                throw Error(
                    $"redefinition of group name '{name}' as group {_state.Groups}; was group {existing}",
                    name.Length + 1);
            }

            group = _state.OpenGroup(name);
        }

        var subVerbose = (verbose || (addFlags & PythonRegexFlags.Verbose) != 0)
            && (removeFlags & PythonRegexFlags.Verbose) == 0;
        var body = ParseSub(subVerbose, nested + 1);
        if (!Match(")"))
        {
            throw Error("missing ), unterminated subpattern", Tell() - start);
        }

        if (capture)
        {
            _state.CloseGroup(group, body, _traversalTick);
        }

        if (atomic)
        {
            var node = new PythonRegexNode(PythonRegexOp.AtomicGroup);
            node.Items.Add(body);
            nodes.Add(node);
            return null;
        }

        var sub = new PythonRegexNode(PythonRegexOp.SubPattern)
        {
            Group = group,
            AddFlags = addFlags,
            RemoveFlags = removeFlags,
        };
        sub.Items.Add(body);
        nodes.Add(sub);
        return null;
    }

    private string? ParsePythonExtension(List<PythonRegexNode> nodes, string? name)
    {
        if (Match("<"))
        {
            name = GetUntil(">", "group name");
            CheckGroupName(name, 1);
            return name;
        }

        if (Match("="))
        {
            name = GetUntil(")", "group name");
            CheckGroupName(name, 1);
            if (!_state.GroupNames.TryGetValue(name, out var group))
            {
                throw Error($"unknown group name '{name}'", name.Length + 1);
            }

            if (!_state.CheckGroup(group))
            {
                throw Error("cannot refer to an open group", name.Length + 1);
            }

            CheckLookBehindGroup(group);
            nodes.Add(_state.GroupReference(group));
            return null;
        }

        var unknown = _next;
        if (unknown is null)
        {
            throw Error("unexpected end of pattern");
        }

        Get();
        throw Error("unknown extension ?P" + unknown, unknown.Length + 2);
    }

    private PythonRegexNode ParseAssertion(bool positive, int direction, bool verbose, int nested, int start)
    {
        var previousLookBehind = _state.LookBehindGroups;
        if (direction < 0 && _state.LookBehindGroups is null)
        {
            _state.LookBehindGroups = _state.Groups;
        }

        var body = ParseSub(verbose, nested + 1);
        if (direction < 0 && previousLookBehind is null)
        {
            _state.LookBehindGroups = null;
        }

        if (!Match(")"))
        {
            throw Error("missing ), unterminated subpattern", Tell() - start);
        }

        var node = new PythonRegexNode(positive ? PythonRegexOp.Assert : PythonRegexOp.AssertNot)
        {
            LookBehind = direction < 0,
        };
        node.Items.Add(body);
        return node;
    }

    private void ParseConditional(List<PythonRegexNode> nodes, bool verbose, int nested, int start)
    {
        var condition = GetUntil(")", "group name");
        int group;
        if (IsAsciiDecimal(condition))
        {
            if (!long.TryParse(condition, NumberStyles.None, CultureInfo.InvariantCulture, out var numeric)
                || numeric >= PythonRegexProgram.MaxGroups)
            {
                throw Error($"invalid group reference {condition}", condition.Length + 1);
            }

            group = (int)numeric;
            if (group == 0)
            {
                throw Error("bad group number", condition.Length + 1);
            }

            _state.GroupReferencePositions.TryAdd(group, Tell() - condition.Length - 1);
        }
        else
        {
            CheckGroupName(condition, 1);
            if (!_state.GroupNames.TryGetValue(condition, out group))
            {
                throw Error($"unknown group name '{condition}'", condition.Length + 1);
            }
        }

        CheckLookBehindGroup(group);
        var yes = Parse(verbose, nested + 1, false);
        PythonRegexNode? no = null;
        if (Match("|"))
        {
            no = Parse(verbose, nested + 1, false);
            if (_next == "|")
            {
                throw Error("conditional backref with more than two branches");
            }
        }

        if (!Match(")"))
        {
            throw Error("missing ), unterminated subpattern", Tell() - start);
        }

        nodes.Add(new PythonRegexNode(PythonRegexOp.GroupReferenceExists)
        {
            Condition = group,
            Yes = yes,
            No = no,
        });
    }

    private static bool IsAsciiDecimal(string value)
    {
        if (value.Length == 0)
        {
            return false;
        }

        foreach (var character in value)
        {
            if (character is < '0' or > '9')
            {
                return false;
            }
        }

        return true;
    }

    private (int Add, int Remove)? ParseFlags(string start)
    {
        var add = 0;
        var remove = 0;
        var character = start;
        if (character != "-")
        {
            while (true)
            {
                var flag = FlagLetters[character[0]];
                if (character == "L")
                {
                    throw Error("bad inline flags: cannot use 'L' flag with a str pattern");
                }

                add |= flag;
                if ((flag & PythonRegexFlags.TypeFlags) != 0
                    && (add & PythonRegexFlags.TypeFlags) != flag)
                {
                    throw Error("bad inline flags: flags 'a', 'u' and 'L' are incompatible");
                }

                var next = _next;
                if (next is null)
                {
                    throw Error("missing -, : or )");
                }

                Get();
                if (next is ")" or "-" or ":")
                {
                    character = next;
                    break;
                }

                if (!FlagLetters.ContainsKey(next[0]))
                {
                    throw Error(IsAsciiAlpha(next[0]) ? "unknown flag" : "missing -, : or )", next.Length);
                }

                character = next;
            }
        }

        if (character == ")")
        {
            _state.Flags |= add;
            return null;
        }

        if ((add & PythonRegexFlags.Global) != 0)
        {
            throw Error("bad inline flags: cannot turn on global flag", 1);
        }

        if (character == "-")
        {
            var next = _next;
            if (next is null)
            {
                throw Error("missing flag");
            }

            Get();
            if (!FlagLetters.ContainsKey(next[0]))
            {
                throw Error(IsAsciiAlpha(next[0]) ? "unknown flag" : "missing flag", next.Length);
            }

            character = next;
            while (true)
            {
                var flag = FlagLetters[character[0]];
                if ((flag & PythonRegexFlags.TypeFlags) != 0)
                {
                    throw Error("bad inline flags: cannot turn off flags 'a', 'u' and 'L'");
                }

                remove |= flag;
                var following = _next;
                if (following is null)
                {
                    throw Error("missing :");
                }

                Get();
                if (following == ":")
                {
                    break;
                }

                if (!FlagLetters.ContainsKey(following[0]))
                {
                    throw Error(IsAsciiAlpha(following[0]) ? "unknown flag" : "missing :", following.Length);
                }

                character = following;
            }
        }

        if ((remove & PythonRegexFlags.Global) != 0)
        {
            throw Error("bad inline flags: cannot turn off global flag", 1);
        }

        if ((add & remove) != 0)
        {
            throw Error("bad inline flags: flag turned on and off", 1);
        }

        return (add, remove);
    }

    private static bool IsAsciiAlpha(char character) =>
        character is >= 'a' and <= 'z' or >= 'A' and <= 'Z';

    private sealed class State
    {
        internal int Flags;
        internal readonly List<(long Minimum, long Maximum)?> GroupWidths = new() { null };
        internal readonly Dictionary<string, int> GroupNames = new(StringComparer.Ordinal);
        internal readonly Dictionary<int, int> GroupReferencePositions = new();
        internal int? LookBehindGroups;

        internal int Groups => GroupWidths.Count;

        internal int OpenGroup(string? name)
        {
            var group = Groups;
            GroupWidths.Add(null);
            if (name is not null)
            {
                if (GroupNames.TryGetValue(name, out var existing))
                {
                    throw new PythonRegexException(
                        $"redefinition of group name '{name}' as group {group}; was group {existing}");
                }

                GroupNames[name] = group;
            }

            return group;
        }

        internal void CloseGroup(int group, PythonRegexNode body, Action budget) => GroupWidths[group] = body.Width(budget);

        internal bool CheckGroup(int group) => group < Groups && GroupWidths[group] is not null;

        internal PythonRegexNode GroupReference(int group) => new(PythonRegexOp.GroupRef)
        {
            Group = group,
            MinimumWidth = GroupWidths[group]!.Value.Minimum,
            MaximumWidth = GroupWidths[group]!.Value.Maximum,
        };
    }
}
