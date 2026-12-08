namespace NetCoreDbg.Mcp.CodeSearch.Core;

/// <summary>A participating group with half-open Python code-point offsets.</summary>
public sealed record PythonRegexGroup(int Index, int End, string Value);
public sealed record PythonRegexMatch(int Index, int End, string Value,
    IReadOnlyList<PythonRegexGroup?> Groups, IReadOnlyDictionary<string, PythonRegexGroup?> NamedGroups);

public sealed class PythonRegexTimeoutException : TimeoutException
{
    internal PythonRegexTimeoutException() : base("Python-compatible regex exceeded its timeout.") { }
}

internal sealed class PythonRegexMatcher
{
    private readonly PythonRegexCode _code;
    private readonly string _text;
    private readonly int _length;
    private readonly int[]? _offsets;
    private readonly long _started = System.Diagnostics.Stopwatch.GetTimestamp();
    private readonly TimeSpan _limit;
    private int _ticks;
    private readonly Capture[] _slots;
    private readonly List<(int Group, Capture Before)> _undo = [];
    private readonly List<Choice> _choices = [];
    private readonly record struct Capture(int Open, int Start, int End, bool Participated);
    private sealed record Repeat(long Count, int OptionalStart, Repeat? Parent);
    private sealed record Scope(int Choices, int Undo, int Pos, Repeat? Repeat, Scope? Parent);
    private readonly record struct Choice(int Pc, int Pos, int Undo, Repeat? Repeat, Scope? Scope, int Floor = -1);
    private static PythonUnicodeTables Unicode => PythonUnicodeTables.Instance;

    internal PythonRegexMatcher(PythonRegexCode code, int groups, string text, TimeSpan limit)
    {
        _code = code;
        _text = text;
        _limit = limit;
        _slots = groups == 0 ? [] : new Capture[groups + 1];
        var points = 0;
        for (var unit = 0; unit < text.Length; points++)
        {
            Tick();
            bool pair = char.IsSurrogatePair(text, unit);
            if (pair && _offsets == null)
            {
                _offsets = new int[text.Length + 1];
                for (int before = 0; before < points; before++) { Tick(); _offsets[before] = before; }
            }
            if (_offsets != null) _offsets[points] = unit;
            unit += pair ? 2 : 1;
        }
        _length = points;
        if (_offsets != null) _offsets[points] = text.Length;
    }

    private int Unit(int pos) => _offsets == null ? pos : _offsets[pos];
    private int Point(int pos) => _offsets == null ? _text[pos] : Scalar(_text, _offsets[pos]);
    private static int Scalar(string s, int i) => char.IsSurrogatePair(s, i) ? char.ConvertToUtf32(s, i) : s[i];
    private void Tick() { if ((++_ticks & 255) == 0) Check(); }
    private void Check()
    {
        if (_limit != Timeout.InfiniteTimeSpan && System.Diagnostics.Stopwatch.GetElapsedTime(_started) >= _limit)
            throw new PythonRegexTimeoutException();
    }

    internal bool TryFind(int from, out int start, out int end)
    {
        Check();
        for (start = Math.Clamp(from, 0, _length); start <= _length; start++)
        {
            Tick();
            if (Run(start, out end)) { Check(); return true; }
            Rollback(0);
        }
        end = -1;
        Check();
        return false;
    }

    internal PythonRegexMatch? Find(int from, IReadOnlyDictionary<string, int> names)
    {
        if (!TryFind(from, out var start, out var end)) return null;
        var groups = _slots.Length == 0 ? Array.Empty<PythonRegexGroup?>() : new PythonRegexGroup?[_slots.Length - 1];
        for (int i = 0; i < groups.Length; i++)
        {
            Tick();
            var saved = _slots[i + 1];
            if (saved.Participated) groups[i] = new(saved.Start, saved.End, _text[Unit(saved.Start)..Unit(saved.End)]);
        }
        var named = new Dictionary<string, PythonRegexGroup?>(names.Count, StringComparer.Ordinal);
        foreach (var (name, number) in names) { Tick(); named.Add(name, groups[number - 1]); }
        var match = new PythonRegexMatch(start, end, _text[Unit(start)..Unit(end)], groups, named);
        Check();
        return match;
    }

    private void Set(int group, Capture value)
    {
        _undo.Add((group, _slots[group]));
        _slots[group] = value;
    }
    private void Rollback(int mark)
    {
        for (int i = _undo.Count - 1; i >= mark; i--) { Tick(); var (g, before) = _undo[i]; _slots[g] = before; }
        if (_undo.Count != mark) _undo.RemoveRange(mark, _undo.Count - mark);
    }

    private bool Run(int start, out int end)
    {
        int pc = _code.Entry, pos = start;
        Repeat? repeat = null;
        Scope? scope = null;
        var ops = _code.Instructions;
        void Push(int target, int at, int floor = -1) => _choices.Add(new(target, at, _undo.Count, repeat, scope, floor));
        while (true)
        {
            Tick();
            var op = ops[pc];
            switch (op.Opcode)
            {
                case PythonRegexOpcode.Accept: end = pos; return true;
                case PythonRegexOpcode.Split: Push(op.Y, pos); pc = op.X; continue;
                case PythonRegexOpcode.Open: Set(op.Group, _slots[op.Group] with { Open = pos }); break;
                case PythonRegexOpcode.Close: Set(op.Group, new(_slots[op.Group].Open, _slots[op.Group].Open, pos, true)); break;
                case PythonRegexOpcode.Conditional: pc = _slots[op.Group].Participated ? op.X : op.Y; continue;
                case PythonRegexOpcode.Backreference:
                    var saved = _slots[op.Group];
                    if (!saved.Participated || saved.End - saved.Start > _length - pos) goto Failed;
                    for (int a = saved.Start; a < saved.End; a++, pos++)
                    {
                        Tick();
                        int l = Point(a), r = Point(pos);
                        if (l != r && ((op.Flags & PythonRegexFlags.IgnoreCase) == 0 || Lower(l, op.Flags) != Lower(r, op.Flags))) goto Failed;
                    }
                    break;
                case PythonRegexOpcode.LiteralRun:
                    var literal = op.Text!;
                    if (literal.Length > 2L * (_length - pos)) goto Failed;
                    for (int i = 0; i < literal.Length;)
                    {
                        Tick();
                        var cp = Scalar(literal, i);
                        if (pos == _length || !Equal(cp, Point(pos++), op.Flags)) goto Failed;
                        i += cp > 0xffff ? 2 : 1;
                    }
                    break;
                case PythonRegexOpcode.Anchor:
                    if (!Anchor(op.Anchor, pos, op.Flags)) goto Failed;
                    break;
                case PythonRegexOpcode.AtomicEnter: scope = new(_choices.Count, _undo.Count, pos, repeat, scope); break;
                case PythonRegexOpcode.AtomicEnd:
                    _choices.RemoveRange(scope!.Choices, _choices.Count - scope.Choices); scope = scope.Parent; break;
                case PythonRegexOpcode.AssertBegin:
                    bool negative = PythonRegexAssertion.IsNegative(op.Assertion);
                    if (pos < op.Width) { if (!negative) goto Failed; pc = op.Z; continue; }
                    var entering = new Scope(_choices.Count, _undo.Count, pos, repeat, scope);
                    Push(negative ? op.Z : -1, pos);
                    scope = entering; pos -= (int)op.Width; break;
                case PythonRegexOpcode.AssertEnd:
                    var assertion = scope!;
                    if (PythonRegexAssertion.IsLookBehind(op.Assertion) && pos != assertion.Pos) goto Failed;
                    _choices.RemoveRange(assertion.Choices, _choices.Count - assertion.Choices);
                    pos = assertion.Pos; repeat = assertion.Repeat; scope = assertion.Parent;
                    if (PythonRegexAssertion.IsNegative(op.Assertion)) { Rollback(assertion.Undo); goto Failed; }
                    break;
                case PythonRegexOpcode.RepeatEnter:
                    if (op.Y >= 0 && op.Greedy)
                    {
                        int begin = pos;
                        var leaf = ops[op.Y];
                        while (pos < _length && pos - begin < op.Maximum && Consumes(leaf, Point(pos))) { Tick(); pos++; }
                        if (pos - begin < op.Minimum) goto Failed;
                        if (pos - begin > op.Minimum) Push(op.Z, pos - 1, begin + (int)op.Minimum);
                        pc = op.Z; continue;
                    }
                    repeat = new(0, -1, repeat); break;
                case PythonRegexOpcode.RepeatDecide:
                    if (repeat!.Count < op.Minimum) break;
                    if (repeat.Count >= op.Maximum || repeat.OptionalStart == pos) { pc = op.Z; continue; }
                    Push(op.Greedy ? op.Z : op.Y, pos); pc = op.Greedy ? op.Y : op.Z; continue;
                case PythonRegexOpcode.RepeatIterate: repeat = repeat! with { OptionalStart = pos }; break;
                case PythonRegexOpcode.RepeatEnd: repeat = repeat! with { Count = repeat.Count + 1 }; break;
                case PythonRegexOpcode.RepeatDrop: repeat = repeat!.Parent; break;
                case PythonRegexOpcode.Failure: goto Failed;
                default:
                    if (pos >= _length || !Consumes(op, Point(pos))) goto Failed;
                    pos++; break;
            }
            pc = op.Next; continue;
        Failed:
            do
            {
                Tick();
                if (_choices.Count == 0) { end = -1; return false; }
                var choice = _choices[^1];
                if (choice.Floor >= 0 && choice.Pos > choice.Floor) _choices[^1] = choice with { Pos = choice.Pos - 1 };
                else _choices.RemoveAt(_choices.Count - 1);
                Rollback(choice.Undo);
                pc = choice.Pc; pos = choice.Pos; repeat = choice.Repeat; scope = choice.Scope;
            } while (pc < 0);
        }
    }

    private bool Consumes(PythonRegexInstruction op, int cp) => op.Opcode switch
    {
        PythonRegexOpcode.Character => Equal(op.Value, cp, op.Flags),
        PythonRegexOpcode.NotCharacter => !Equal(op.Value, cp, op.Flags),
        PythonRegexOpcode.Any => cp != '\n' || (op.Flags & PythonRegexFlags.DotAll) != 0,
        PythonRegexOpcode.Category => Category(op.Category, cp, op.Flags) != op.Negated,
        PythonRegexOpcode.Class => InSet(op.Set!, cp, op.Flags) != op.Negated,
        PythonRegexOpcode.Range => InRange((int)op.Minimum, (int)op.Maximum, cp, op.Flags),
        _ => throw new InvalidOperationException("Not a character instruction."),
    };

    private bool Anchor(PythonRegexAnchor anchor, int pos, int flags)
    {
        bool multi = (flags & PythonRegexFlags.Multiline) != 0;
        return anchor switch
        {
            PythonRegexAnchor.BeginningString => pos == 0,
            PythonRegexAnchor.Beginning => pos == 0 || (multi && Point(pos - 1) == '\n'),
            PythonRegexAnchor.EndString => pos == _length,
            PythonRegexAnchor.End => pos == _length || ((multi || pos == _length - 1) && Point(pos) == '\n'),
            _ => _length != 0 && ((pos > 0 && Category(PythonRegexCategory.Word, Point(pos - 1), flags)) !=
                    (pos < _length && Category(PythonRegexCategory.Word, Point(pos), flags))) == (anchor == PythonRegexAnchor.Boundary),
        };
    }
    private bool InSet(PythonRegexNode set, int cp, int flags)
    {
        foreach (var n in set.Set)
        {
            Tick();
            if (n.Op switch
            {
                PythonRegexOp.Literal => Equal(n.Value, cp, flags),
                PythonRegexOp.Range => InRange((int)n.Minimum, (int)n.Maximum, cp, flags),
                PythonRegexOp.Category => Category(n.Category, cp, flags) != n.Negated,
                _ => false
            }) return true;
        }
        return false;
    }
    private bool InRange(int lo, int hi, int cp, int flags)
    {
        if (lo <= cp && cp <= hi) return true;
        if ((flags & PythonRegexFlags.IgnoreCase) == 0) return false;
        int lower = Lower(cp, flags);
        if ((flags & PythonRegexFlags.Ascii) != 0)
            return lower is >= 'a' and <= 'z' && ((lo <= lower && lower <= hi) || (lo <= lower - 32 && lower - 32 <= hi));
        return Unicode.RangeContainsCase(lo, hi, lower);
    }
    private static int Lower(int cp, int flags) => cp <= 0x7f || (flags & PythonRegexFlags.Ascii) != 0
        ? (cp is >= 'A' and <= 'Z' ? cp + ('a' - 'A') : cp)
        : Unicode.ToLower(cp);
    private static bool Equal(int a, int b, int flags)
    {
        if (a == b) return true;
        if ((flags & PythonRegexFlags.IgnoreCase) == 0) return false;
        int x = Lower(a, flags), y = Lower(b, flags);
        return x == y || ((a > 0x7f || b > 0x7f) && (flags & PythonRegexFlags.Ascii) == 0 &&
            Array.IndexOf(Unicode.CaseExtras(x), y) >= 0);
    }
    private static bool Category(PythonRegexCategory kind, int cp, int flags) => kind switch
    {
        PythonRegexCategory.Word => (flags & PythonRegexFlags.Ascii) != 0 ? cp is >= 'A' and <= 'Z' or >= 'a' and <= 'z' or >= '0' and <= '9' or '_' : Unicode.IsWord(cp),
        PythonRegexCategory.Space => (flags & PythonRegexFlags.Ascii) != 0 ? cp is ' ' or '\t' or '\n' or '\r' or '\v' or '\f' : Unicode.IsSpace(cp),
        PythonRegexCategory.Digit => (flags & PythonRegexFlags.Ascii) != 0 ? cp is >= '0' and <= '9' : Unicode.IsDigit(cp),
        _ => false,
    };
}
