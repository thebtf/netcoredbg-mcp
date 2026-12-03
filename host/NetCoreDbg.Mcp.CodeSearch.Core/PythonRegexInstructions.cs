namespace NetCoreDbg.Mcp.CodeSearch.Core;

/// <summary>Opcode of one compiled <see cref="PythonRegexInstruction" />.</summary>
internal enum PythonRegexOpcode
{
    /// <summary>Always fails; only reachable from a parser failure node.</summary>
    Failure,

    /// <summary>Consumes one code point matched by the leaf instruction's operand.</summary>
    Character,
    LiteralRun,

    /// <summary>Consumes one code point not matched by the leaf instruction's operand.</summary>
    NotCharacter,

    /// <summary>Consumes one code point that is not a newline unless <c>Flags</c> has <c>DotAll</c>.</summary>
    Any,

    /// <summary>Consumes one code point inside <c>Minimum..Maximum</c> under <c>Flags</c>.</summary>
    Range,

    /// <summary>Consumes one code point of <c>Category</c>, negated when <c>Negated</c> is set.</summary>
    Category,

    /// <summary>Consumes one code point of the set stored in <c>Set</c>, negated when <c>Negated</c> is set.</summary>
    Class,

    /// <summary>Consumes nothing; requires <c>Anchor</c> at the cursor.</summary>
    Anchor,

    /// <summary>Journals the previous slot of <c>Group</c> and records the opening cursor.</summary>
    Open,

    /// <summary>Journals the previous slot of <c>Group</c> and records the closing cursor.</summary>
    Close,

    /// <summary>Consumes the text captured by <c>Group</c>; fails when it does not participate.</summary>
    Backreference,

    /// <summary>Continues at <c>X</c> when <c>Group</c> participates, otherwise at <c>Y</c>.</summary>
    Conditional,

    /// <summary>Pushes <c>Y</c> as a choice and continues at <c>X</c>: ordered alternation.</summary>
    Split,

    /// <summary>Installs a repeat frame; <c>Next</c> is the decision point.</summary>
    RepeatEnter,

    /// <summary>Chooses the body (<c>Next</c>), an optional iteration (<c>Y</c>) or the exit (<c>Z</c>).</summary>
    RepeatDecide,

    /// <summary>Records the start of an optional iteration and enters the body at <c>Next</c>.</summary>
    RepeatIterate,

    /// <summary>Counts the completed iteration, consumed or empty, and continues at <c>Next</c>.</summary>
    RepeatEnd,

    /// <summary>Drops the current repeat frame back to its parent and continues at <c>Next</c>.</summary>
    RepeatDrop,


    /// <summary>Records the choice watermark that <see cref="AtomicEnd" /> commits at.</summary>
    AtomicEnter,

    /// <summary>Discards only the choices made inside the atomic construct.</summary>
    AtomicEnd,

    /// <summary>Enters the body of assertion <c>Assertion</c>; <c>Width</c> is its lookbehind width.</summary>
    AssertBegin,

    /// <summary>Completes assertion <c>Assertion</c> against the recorded entry cursor.</summary>
    AssertEnd,

    /// <summary>Reports a match at the cursor.</summary>
    Accept,
}

/// <summary>Assertion kinds carried by <see cref="PythonRegexOpcode.AssertBegin" /> and <c>AssertEnd</c>.</summary>
internal static class PythonRegexAssertion
{
    internal const int LookAhead = 0;
    internal const int NegativeLookAhead = 1;
    internal const int LookBehind = 2;
    internal const int NegativeLookBehind = 3;

    internal static bool IsNegative(int kind) => kind is NegativeLookAhead or NegativeLookBehind;

    internal static bool IsLookBehind(int kind) => kind is LookBehind or NegativeLookBehind;
}

/// <summary>
/// One step of the compiled program. Fields are written while the program is lowered and read-only
/// afterwards; <c>Next</c> is the fall-through target and <c>X</c>, <c>Y</c> and <c>Z</c> are explicit targets.
/// </summary>
internal sealed class PythonRegexInstruction
{
    internal PythonRegexInstruction(PythonRegexOpcode opcode)
    {
        Opcode = opcode;
    }

    internal PythonRegexOpcode Opcode { get; }

    internal int Next = -1;
    internal int X = -1;
    internal int Y = -1;
    internal int Z = -1;
    internal int Value;
    internal string? Text;
    internal long Minimum;
    internal long Maximum;
    internal int Flags;
    internal int Group;
    internal long Width;
    internal int Assertion;
    internal bool Negated;
    internal bool Greedy;
    internal PythonRegexCategory Category;
    internal PythonRegexAnchor Anchor;
    internal PythonRegexNode? Set;
}

/// <summary>The immutable lowering of one pattern: the instruction array and its entry index.</summary>
internal sealed class PythonRegexCode
{
    internal PythonRegexCode(PythonRegexInstruction[] instructions, int entry)
    {
        Instructions = instructions;
        Entry = entry;
    }

    internal PythonRegexInstruction[] Instructions { get; }

    internal int Entry { get; }
}

/// <summary>
/// Lowers the parsed <see cref="PythonRegexNode" /> tree to <see cref="PythonRegexInstruction" /> code. Repeat
/// bounds stay operands, so <c>{m,n}</c> never expands into <c>n</c> instructions; alternation becomes an
/// ordered <see cref="PythonRegexOpcode.Split" /> chain, groups become explicit open/close steps and every
/// construct keeps explicit successor targets. The executor therefore runs one dispatch loop, with no host
/// language frame per pattern level or per subject character. Lowering is bounded by one deadline.
/// </summary>
internal static class PythonRegexCompiler
{
    /// <summary>Lowers <paramref name="root" /> into code and its entry index.</summary>
    /// <exception cref="PythonRegexTimeoutException">Lowering exceeded <paramref name="timeout" />.</exception>
    internal static PythonRegexCode Compile(PythonRegexNode root, TimeSpan timeout)
    {
        ArgumentNullException.ThrowIfNull(root);
        var builder = new Builder(timeout);
        var accept = builder.Emit(new PythonRegexInstruction(PythonRegexOpcode.Accept));
        var entry = builder.Compile(root, accept);
        return new PythonRegexCode(builder.ToArray(), entry);
    }

    private sealed class Builder
    {
        private const int BudgetMask = 0xFF;

        private readonly List<PythonRegexInstruction> _code = new();
        private readonly long _deadline;
        private int _steps;

        internal Builder(TimeSpan timeout)
        {
            _deadline = timeout == Timeout.InfiniteTimeSpan
                ? long.MaxValue
                : Environment.TickCount64 + Math.Max(1L, (long)timeout.TotalMilliseconds);
        }

        internal PythonRegexInstruction[] ToArray() => _code.ToArray();

        internal int Emit(PythonRegexInstruction instruction)
        {
            CheckBudget();
            _code.Add(instruction);
            return _code.Count - 1;
        }

        private void CheckBudget()
        {
            if ((++_steps & BudgetMask) != 0)
            {
                return;
            }

            if (Environment.TickCount64 > _deadline)
            {
                throw new PythonRegexTimeoutException();
            }
        }

        /// <summary>Emits a fragment that continues at <paramref name="next" /> and returns its entry index.</summary>
        internal int Compile(PythonRegexNode node, int next)
        {
            CheckBudget();
            switch (node.Op)
            {
                case PythonRegexOp.SubPattern:
                    return node.Group <= 0
                        ? CompileSequence(node.Items, next)
                        : CompileGroup(node, next);

                case PythonRegexOp.AtomicGroup:
                    return CompileAtomic(node, next);

                case PythonRegexOp.Branch:
                    return CompileBranch(node, next);

                case PythonRegexOp.MaxRepeat:
                    return CompileRepeat(node, next, greedy: true, possessive: false);

                case PythonRegexOp.MinRepeat:
                    return CompileRepeat(node, next, greedy: false, possessive: false);

                case PythonRegexOp.PossessiveRepeat:
                    return CompileRepeat(node, next, greedy: true, possessive: true);

                case PythonRegexOp.Assert:
                    return CompileAssertion(node, next, positive: true);

                case PythonRegexOp.AssertNot:
                    return CompileAssertion(node, next, positive: false);

                case PythonRegexOp.GroupRef:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Backreference)
                    {
                        Group = node.Group,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.GroupReferenceExists:
                    return CompileConditional(node, next);

                case PythonRegexOp.Literal:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Character)
                    {
                        Value = node.Value,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.NotLiteral when node.Set.Count > 0:
                    // A negated category escape such as \D or \W reaches this node with its set populated.
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Class)
                    {
                        Set = node,
                        Negated = node.Negated,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.NotLiteral:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.NotCharacter)
                    {
                        Value = node.Value,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.Any:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Any)
                    {
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.Range:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Range)
                    {
                        Minimum = node.Minimum,
                        Maximum = node.Maximum,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.Category:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Category)
                    {
                        Category = node.Category,
                        Negated = node.Negated,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.In:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Class)
                    {
                        Set = node,
                        Negated = node.Negated,
                        Flags = node.Flags,
                        Next = next,
                    });

                case PythonRegexOp.At:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Anchor)
                    {
                        Anchor = node.Anchor,
                        Flags = node.Flags,
                        Next = next,
                    });

                default:
                    return Emit(new PythonRegexInstruction(PythonRegexOpcode.Failure));
            }
        }

        private int CompileSequence(List<PythonRegexNode> items, int next)
        {
            for (var index = items.Count - 1; index >= 0; index--)
            {
                CheckBudget();
                next = Compile(items[index], next);
            }

            return next;
        }

        private int CompileGroup(PythonRegexNode node, int next)
        {
            var close = Emit(new PythonRegexInstruction(PythonRegexOpcode.Close)
            {
                Group = node.Group,
                Next = next,
            });
            var body = CompileSequence(node.Items, close);
            return Emit(new PythonRegexInstruction(PythonRegexOpcode.Open)
            {
                Group = node.Group,
                Next = body,
            });
        }

        private int CompileAtomic(PythonRegexNode node, int next)
        {
            var end = Emit(new PythonRegexInstruction(PythonRegexOpcode.AtomicEnd) { Next = next });
            var body = CompileSequence(node.Items, end);
            return Emit(new PythonRegexInstruction(PythonRegexOpcode.AtomicEnter) { Next = body });
        }

        private int CompileBranch(PythonRegexNode node, int next)
        {
            var rest = -1;
            for (var index = node.Branches.Count - 1; index >= 0; index--)
            {
                CheckBudget();
                var entry = Compile(node.Branches[index], next);
                rest = rest < 0
                    ? entry
                    : Emit(new PythonRegexInstruction(PythonRegexOpcode.Split) { X = entry, Y = rest });
            }

            return rest < 0 ? next : rest;
        }

        private int CompileConditional(PythonRegexNode node, int next)
        {
            if (node.Yes is null)
            {
                return next;
            }

            var yes = Compile(node.Yes, next);
            var no = node.No is null ? next : Compile(node.No, next);
            return Emit(new PythonRegexInstruction(PythonRegexOpcode.Conditional)
            {
                Group = node.Condition,
                X = yes,
                Y = no,
            });
        }

        private int CompileAssertion(PythonRegexNode node, int next, bool positive)
        {
            // The parser marks a lookbehind assertion explicitly and records its fixed width in Maximum, so a
            // zero-width lookbehind stays distinguishable from a lookahead.
            var lookBehind = node.LookBehind;
            var kind = (positive, lookBehind) switch
            {
                (true, false) => PythonRegexAssertion.LookAhead,
                (true, true) => PythonRegexAssertion.LookBehind,
                (false, false) => PythonRegexAssertion.NegativeLookAhead,
                _ => PythonRegexAssertion.NegativeLookBehind,
            };
            var width = lookBehind ? node.Maximum : 0;
            var end = Emit(new PythonRegexInstruction(PythonRegexOpcode.AssertEnd)
            {
                Assertion = kind,
                Width = width,
                Next = next,
            });
            var body = CompileSequence(node.Items, end);
            return Emit(new PythonRegexInstruction(PythonRegexOpcode.AssertBegin)
            {
                Assertion = kind,
                Width = width,
                Next = body,
                Z = next,
            });
        }

        private int CompileRepeat(PythonRegexNode node, int next, bool greedy, bool possessive)
        {
            if ((node.Flags & PythonRegexFlags.Template) != 0)
            {
                // CPython raises this while compiling, not while parsing, and without a pattern offset.
                var op = possessive ? "POSSESSIVE_REPEAT" : greedy ? "MAX_REPEAT" : "MIN_REPEAT";
                throw new PythonRegexException($"internal: unsupported template operator {op}");
            }

            var exit = next;
            if (possessive)
            {
                // The barrier sits outside the greedy repeat's exit choices, so a failing tail cannot give
                // back an iteration the possessive operator already committed.
                exit = Emit(new PythonRegexInstruction(PythonRegexOpcode.AtomicEnd) { Next = next });
            }

            var end = Emit(new PythonRegexInstruction(PythonRegexOpcode.RepeatEnd) { Next = -1 });
            var leaf = IsSingleCodePointStep(node.Items);
            int body;
            if (possessive && !leaf)
            {
                // Each completed iteration is committed on its own: the alternative a matching iteration
                // chose must not be revisited when a later iteration fails.
                var iterationEnd = Emit(new PythonRegexInstruction(PythonRegexOpcode.AtomicEnd) { Next = end });
                var iteration = CompileSequence(node.Items, iterationEnd);
                body = Emit(new PythonRegexInstruction(PythonRegexOpcode.AtomicEnter) { Next = iteration });
            }
            else
            {
                body = CompileSequence(node.Items, end);
            }

            var decide = Emit(new PythonRegexInstruction(PythonRegexOpcode.RepeatDecide)
            {
                Minimum = node.Minimum,
                Maximum = node.Maximum,
                Greedy = greedy,
                Next = body,
            });
            _code[decide].Y = Emit(new PythonRegexInstruction(PythonRegexOpcode.RepeatIterate)
            {
                Next = body,
            });
            _code[decide].Z = Emit(new PythonRegexInstruction(PythonRegexOpcode.RepeatDrop)
            {
                Next = exit,
            });
            _code[end].Next = decide;

            var enter = new PythonRegexInstruction(PythonRegexOpcode.RepeatEnter)
            {
                Minimum = node.Minimum,
                Maximum = node.Maximum,
                Greedy = greedy,
                Next = decide,
                Y = leaf ? body : -1,
                Z = exit,
            };
            var entry = Emit(enter);
            return possessive
                ? Emit(new PythonRegexInstruction(PythonRegexOpcode.AtomicEnter) { Next = entry })
                : entry;
        }

        /// <summary>True when a repeat body is one side-effect-free instruction that consumes one code point.</summary>
        private static bool IsSingleCodePointStep(List<PythonRegexNode> items) => items.Count == 1
            && items[0].Op is PythonRegexOp.Literal or PythonRegexOp.NotLiteral or PythonRegexOp.Any
                or PythonRegexOp.Range or PythonRegexOp.Category or PythonRegexOp.In;
    }
}
