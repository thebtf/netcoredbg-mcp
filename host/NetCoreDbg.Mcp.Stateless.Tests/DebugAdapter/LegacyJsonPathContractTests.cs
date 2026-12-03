using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

/// <summary>
/// Contract of the native JSONPath selector against CPython 3.12.12 with jsonpath-ng 1.8.0. Every
/// expectation below was observed on that release: a bare comma list of fields is accepted outside
/// brackets and binds below <c>.</c>, a parse error carries the column of its own token, a number
/// accepts any decimal digit of Unicode, and a slice of a dictionary or scalar parents its match by
/// the synthetic one-element list the reference wraps the value in.
/// </summary>
public sealed class LegacyJsonPathContractTests
{
    private const string ProductionAssemblyName = "NetCoreDbg.Mcp.Stateless";
    private const string SelectorTypeName = "NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyJsonPath";
    private const string FailureTypeName = "NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyJsonPathException";

    [Theory]
    [InlineData("first-token-before-lexer", "]?", "{}", "error:Parser:JsonPathParserError:Parse error at 1:0 near token ] (])")]
    [InlineData("lexer-before-grammar", "?]", "{}", "error:Lexer:JsonPathLexerError:Error on line 1, col 0: Unexpected character: ? ")]
    [InlineData("nested-before-lexer", "$[1,]?", "{}", "error:Parser:JsonPathParserError:Parse error at 1:4 near token ] (])")]
    [InlineData("newline-before-lexer", "$.x\n]?", "{}", "error:Parser:JsonPathParserError:Parse error at 2:1 near token ] (])")]
    [InlineData("named-lexer-lookahead", "`oops`?", "{}", "error:Lexer:JsonPathLexerError:Error on line 1, col 6: Unexpected character: ? ")]
    [InlineData("named-parser-lookahead", "`oops`]", "{}", "error:Parser:JsonPathParserError:Parse error at 1:6 near token ] (])")]
    [InlineData("named-reduces-before-later-error", "`oops`.?", "{}", "error:Parser:JsonPathParserError:Unknown named operator `oops` at 1:5")]
    [InlineData("bare-union", "$.a,b", """{"a":1,"b":2}""", "select:[1,2]")]
    [InlineData("bare-union-three", "a,b,c", """{"a":1,"b":2,"c":3}""", "select:[1,2,3]")]
    [InlineData("bare-union-dot", "$.a,b.c", """{"a":1,"b":{"c":{"d":5}}}""", """select:{"d":5}""")]
    [InlineData("bare-union-after-dot", "$.a.b,c", """{"a":1,"b":{"c":{"d":5}}}""", "select:[]")]
    [InlineData("bare-union-paren", "(a,b).c", """{"a":{"c":1},"b":{"c":2}}""", "select:[1,2]")]
    [InlineData("bare-union-bracket", "$.a,b[0]", """{"a":[1],"b":[2]}""", "select:[1,2]")]
    [InlineData("bare-union-pipe-right", "a,b|c", """{"a":1,"b":2,"c":3}""", "select:[1,2,3]")]
    [InlineData("bare-union-pipe-left", "a|b,c", """{"a":1,"b":2,"c":3}""", "select:[1,2,3]")]
    [InlineData("bare-union-descend", "$..a,b", """{"a":1,"b":{"a":7}}""", """select:[1,{"a":7},7]""")]
    [InlineData("bare-union-quoted", "a,'b c'", """{"a":1,"b c":2}""", "select:[1,2]")]
    [InlineData("bare-union-missing", "a,zz", """{"a":1}""", "select:1")]
    [InlineData("bare-union-where-pair", "a,b where c,d", """{"a":1,"b":{"c":{"d":5}},"c":9,"d":10}""", """select:{"c":{"d":5}}""")]
    [InlineData("bare-union-dot-pair", "a,b.c,d", """{"a":1,"b":{"c":{"d":5}},"c":9,"d":10}""", """select:{"d":5}""")]
    [InlineData("bare-union-wherenot-pair", "a,b wherenot c,d", """{"a":1,"b":{"c":{"d":5}},"c":9,"d":10}""", "select:1")]
    [InlineData("bare-union-intersect", "a,b&c", """{"a":1,"b":2,"c":3}""",
        "error:Evaluation:NotImplementedError:")]
    [InlineData("paren-union-then-comma", "(a,b),c", """{"a":1,"b":2,"c":3}""",
        "error:Parser:JsonPathParserError:Parse error at 1:5 near token , (,)")]
    [InlineData("bare-union-paren-right", "a,(b,c)", """{"a":1,"b":2,"c":3}""",
        "error:Parser:JsonPathParserError:Parse error at 1:2 near token ( (()")]
    [InlineData("bare-union-number-right", "$.a,1", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error at 1:4 near token 1 (NUMBER)")]
    [InlineData("bare-union-star-right", "$.a,*", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error at 1:4 near token * (*)")]
    [InlineData("bare-union-named-right", "a,`this`", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error at 1:7 near token this (NAMED_OPERATOR)")]
    [InlineData("bare-union-after-bracket", "$['a'],b", """{"a":1,"b":2}""",
        "error:Parser:JsonPathParserError:Parse error at 1:6 near token , (,)")]
    [InlineData("bare-union-number-left", "$.1,2", """{"1":1}""",
        "error:Parser:JsonPathParserError:Parse error at 1:3 near token , (,)")]
    [InlineData("bare-union-trailing-comma", "$.a,", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error near the end of string!")]
    [InlineData("column-first-line", "$ ]\nx", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error at 1:2 near token ] (])")]
    [InlineData("column-second-line", "$.a\n$ ]", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error at 2:1 near token $ ($)")]
    [InlineData("identifier-start-digit", "a\u0661", """{"a":1}""",
        "error:Parser:JsonPathParserError:Parse error at 1:1 near token 1 (NUMBER)")]
    [InlineData("root-then-digit", "$\u0662", """{"2":9}""",
        "error:Parser:JsonPathParserError:Parse error at 1:1 near token 2 (NUMBER)")]
    [InlineData("digit-arabic-indic", "$[\u0661]", "[10,20]", "select:20")]
    [InlineData("digit-fullwidth", "$[\uff11]", "[10,20]", "select:20")]
    [InlineData("digit-astral", "$[\ud835\udfcf]", "[10,20]", "select:20")]
    [InlineData("digit-mixed-slice", "$[\u0661:\u0662]", "[0,1,2]", "select:1")]
    [InlineData("quoted-raw-lf", "$['a\nb']", """{"a\nb":1}""", "select:1")]
    [InlineData("quoted-raw-lf-double", "$[\"a\nb\"]", """{"a\nb":1}""", "select:1")]
    [InlineData("quoted-raw-cr", "$['a\rb']", """{"a\rb":1}""", "select:1")]
    [InlineData("quoted-raw-crlf", "$['a\r\nb']", """{"a\r\nb":1}""", "select:1")]
    [InlineData("quoted-escape-lf-single", "$['a\\\nb']", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 4 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-double", "$[\"a\\\nb\"]", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 4 while lexing doublequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-backtick", "$.`a\\\nb`", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 4 while lexing backquoted operator: Unexpected character: \\ ")]
    [InlineData("quoted-escape-eof-single", "$['a\\", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 4 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-eof-backtick", "$.`a\\", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 4 while lexing backquoted operator: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-after-astral", "$['\U0001f600\\\nb']", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 4 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-after-astral-prefix", "$['\U0001f600']['a\\\nb']", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 9 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-after-raw-lf", "$['a\n\\\nb']", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 5 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-second-line", "$\n['a\\\nb']", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 2, col 4 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-escape-lf-after-two-raw-lf", "$['a\n\n\\\nb']", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 6 while lexing singlequoted field: Unexpected character: \\ ")]
    [InlineData("quoted-raw-lf-does-not-advance-row", "$['a\nb']\n?", "{}",
        "error:Lexer:JsonPathLexerError:Error on line 2, col 1: Unexpected character: ? ")]
    [InlineData("quoted-eof-single", "$['ab", "{}", "error:Lexer:JsonPathLexerError:Unexpected EOF in string literal or identifier")]
    [InlineData("quoted-eof-backtick", "$.`ab", "{}", "error:Lexer:JsonPathLexerError:Unexpected EOF in string literal or identifier")]
    [InlineData("quoted-escape-quote", "$['a\\'b']", """{"a'b":1}""", "select:1")]
    [InlineData("quoted-single-in-double", """$["a'b"]""", """{"a'b":2}""", "select:2")]
    [InlineData("quoted-escaped-backslash-then-raw-lf", "$['a\\\\\nb']", """{"a\\\nb":3}""", "select:3")]
    [InlineData("quoted-escape-backslash", "$['a\\\\b']", """{"a\\b":1}""", "select:1")]
    [InlineData("quoted-escape-astral", "$['a\\\U0001f600b']", "{\"a\U0001f600b\":1}", "select:1")]
    [InlineData("quoted-escape-tab", "$['a\\\tb']", """{"a\tb":1}""", "select:1")]
    [InlineData("quoted-escape-cr", "$['a\\\rb']", """{"a\rb":1}""", "select:1")]
    [InlineData("quoted-escape-crlf", "$['a\\\r\nb']", """{"a\r\nb":1}""", "select:1")]
    [InlineData("digit-leading-zeros", "$[00012]", "[0,1,2,3,4,5,6,7,8,9,10,11,12]", "select:12")]
    [InlineData("digit-negative-zero", "$[-0]", "[10,20]", "select:10")]
    [InlineData("index-string-order", "$[1,0]", "\"a\U0001f600\"", "select:[\"\U0001f600\",\"a\"]")]
    [InlineData("index-string-duplicate", "$[0,0]", "\"a\U0001f600\"", "select:[\"a\",\"a\"]")]
    [InlineData("index-string-astral", "$[1]", "\"a\U0001f600\"", "select:\"\U0001f600\"")]
    [InlineData("index-string-negative-beyond", "$[-3]", "\"a\U0001f600\"",
        "error:Evaluation:IndexError:string index out of range")]
    [InlineData("huge-negative-index", "$[-99999999999999999999]", "[10,20]",
        "error:Evaluation:IndexError:cannot fit 'int' into an index-sized integer")]
    [InlineData("huge-positive-index", "$[99999999999999999999]", "[10,20]", "select:[]")]
    [InlineData("dict-index-missing", "$[0]", """{"a":1}""", "error:Evaluation:KeyError:0")]
    [InlineData("dict-index-negative", "$[-1]", """{"a":1}""", "error:Evaluation:KeyError:-1")]
    [InlineData("dict-index-huge-positive", "$[99999999999999999999]", """{"a":1}""", "select:[]")]
    [InlineData("index-minimum", "$[-9223372036854775808]", "[1]", "error:Evaluation:IndexError:list index out of range")]
    [InlineData("index-below-minimum", "$[-9223372036854775809]", "[1]", "error:Evaluation:IndexError:cannot fit 'int' into an index-sized integer")]
    [InlineData("big-integer", "$.n[0]", """{"n":9223372036854775808}""", "error:Evaluation:TypeError:object of type 'int' has no len()")]
    [InlineData("exponent", "$.n[0]", """{"n":1e19}""", "error:Evaluation:TypeError:object of type 'float' has no len()")]
    [InlineData("unicode-column", "$.😀 ]", "{}", "error:Parser:JsonPathParserError:Parse error at 1:4 near token ] (])")]
    [InlineData("astral-lexer-token", "$.\U0001F6F0", "{}", "error:Lexer:JsonPathLexerError:Error on line 1, col 2: Unexpected character: \U0001F6F0 ")]
    [InlineData("undefined-intersection", "a & b", "{}", "error:Evaluation:NotImplementedError:")]
    [InlineData("unicode-lexer-column", "$['😀'] ?", "{}", "error:Lexer:JsonPathLexerError:Error on line 1, col 7: Unexpected character: ? ")]
    [InlineData("int-index", "$[0]", "5", "error:Evaluation:TypeError:object of type 'int' has no len()")]
    [InlineData("list-index-negative-beyond", "$[-4]", "[1,2]", "error:Evaluation:IndexError:list index out of range")]
    [InlineData("slice-scalar-parent", """$.x[*].`parent`""", """{"x":7}""", "select:[7]")]
    [InlineData("slice-scalar-root", """$.x[0:2].$""", """{"x":7}""", """select:{"x":7}""")]
    [InlineData("slice-scalar-value", """$.x[0:2]""", """{"x":7}""", "select:7")]
    [InlineData("slice-object-parent", """$.x[*].`parent`""", """{"x":{"a":1}}""", """select:[{"a":1}]""")]
    [InlineData("slice-object-field", """$.x[*].y""", """{"x":{"y":2}}""", "select:2")]
    [InlineData("slice-array-parent", """$.x[*].`parent`""", """{"x":[1,2]}""", "select:[[1,2],[1,2]]")]
    [InlineData("slice-scalar-parent-parent", """$.x[0:2].`parent`.`parent`""", """{"x":7}""", """select:{"x":7}""")]
    [InlineData("slice-object-parent-parent", """$.x[*].`parent`.`parent`""", """{"x":{"a":1}}""", """select:{"x":{"a":1}}""")]
    [InlineData("slice-object-root", """$.x[*].$""", """{"x":{"a":1}}""", """select:{"x":{"a":1}}""")]
    [InlineData("root-slice-parent", """$[0:1].`parent`""", """{"x":1}""", """select:[{"x":1}]""")]
    [InlineData("root-slice-parent-parent", """$[0:1].`parent`.`parent`""", """{"x":1}""",
        "error:Evaluation:AttributeError:'NoneType' object has no attribute 'value'")]
    [InlineData("named-operator-position", "$.a\n.`q`", """{"a":1}""",
        "error:Parser:JsonPathParserError:Unknown named operator `q` at 2:7")]
    [InlineData("named-operator-unknown", "`nope`", """{"a":1}""",
        "error:Parser:JsonPathParserError:Unknown named operator `nope` at 1:5")]
    [InlineData("slice-step-zero", "$.x[1:2:0]", """{"x":[1,2]}""",
        "error:Evaluation:ValueError:slice step cannot be zero")]
    [InlineData("parent-missing-then-descendants", """`parent`..name""", """{"name":"Ada"}""",
        "error:Evaluation:AttributeError:'NoneType' object has no attribute 'value'")]
    [InlineData("descendants-right-parent", """$..`parent`""", """{"a":1}""",
        "error:Evaluation:AttributeError:'NoneType' object has no attribute 'value'")]
    [InlineData("parent-descendants-null-document", """`parent`..a""", "null",
        "error:Evaluation:AttributeError:'NoneType' object has no attribute 'value'")]
    [InlineData("parent-missing-descendants-right-error", """`parent`..(a & b)""", """{"name":"Ada"}""",
        "error:Evaluation:NotImplementedError:")]
    [InlineData("descendants-null-root", "$..name", "null", "select:[]")]
    [InlineData("descendants-scalar-root", "$..name", "\"Ada\"", "select:[]")]
    [InlineData("descendants-array-root", "$..name", """[{"name":"Ada"}]""", "select:\"Ada\"")]
    [InlineData("descendants-json-null-child", "$..a", """{"a":null,"b":{"a":1}}""", "select:[null,1]")]
    [InlineData("descendants-slice-scalar", "$.x[*]..name", """{"x":7}""", "select:[]")]
    public void Selector_MatchesTheReferenceRelease(string id, string expression, string document, string expected)
    {
        var actual = Run(expression, JsonNode.Parse(document));

        Assert.True(SameSelection(expected, actual),
            $"{id}: {expression.Replace("\n", "\\n", StringComparison.Ordinal)} -> {actual}; reference {expected}");
    }

    /// <summary>
    /// A selection is compared as JSON, not as text: the writer escapes a supplementary code point
    /// as its surrogate pair while the reference capture prints it, and both spell the same value.
    /// </summary>
    private static bool SameSelection(string expected, string actual)
    {
        const string prefix = "select:";
        if (!expected.StartsWith(prefix, StringComparison.Ordinal) || !actual.StartsWith(prefix, StringComparison.Ordinal))
            return string.Equals(expected, actual, StringComparison.Ordinal);
        return JsonNode.DeepEquals(JsonNode.Parse(expected[prefix.Length..]), JsonNode.Parse(actual[prefix.Length..]));
    }

    /// <summary>
    /// A batch of string positions is resolved in one pass, so skips, duplicates and the requested
    /// order must survive it exactly, including a supplementary code point that a later index names.
    /// </summary>
    [Fact]
    public void Selector_ResolvesEveryStringIndexInRequestedOrder()
    {
        var document = new JsonObject { ["s"] = new string('x', 4_096) + "\U0001f600yz" };
        var expression = "$.s[" + string.Join(",", Enumerable.Range(0, 8)
            .Select(offset => (4_090 + offset).ToString(System.Globalization.CultureInfo.InvariantCulture))) + "]";

        Assert.Equal(["x", "x", "x", "x", "x", "x", "\U0001f600", "y"],
            Select(expression, document).Select(value => value?.GetValue<string>()));
    }

    [Fact]
    public void Selector_BatchesDuplicateAndSkippedStringIndices()
    {
        var document = new JsonObject { ["s"] = "a\U0001f600b" };

        Assert.Equal(["b", "a", "b"], Select("$.s[2,0,2]", document).Select(value => value?.GetValue<string>()));
        Assert.Equal(["\U0001f600"], Select("$.s[1,9]", document).Select(value => value?.GetValue<string>()));
    }

    [Theory]
    [InlineData("$.items[?(@.id)]", """{"items":[{"id":2}]}""",
        "error:Lexer:JsonPathLexerError:Error on line 1, col 8: Unexpected character: ? ")]
    [InlineData("$.s[0]", """{"s":"ab"}""", "select:\"a\"")]
    [InlineData("$.*", """{"a":1,"b":2}""", "select:[1,2]")]
    [InlineData("$.items[::-1]", """{"items":[1,2,3]}""", "select:[3,2,1]")]
    [InlineData("$['b','a']", """{"a":1,"b":2}""", "select:[2,1]")]
    [InlineData("$.a", """{"a":null}""", "select:null")]
    [InlineData("$.absent", """{"a":1}""", "select:[]")]
    public void Selector_KeepsTheShippedDialect(string expression, string document, string expected)
    {
        Assert.Equal(expected, Run(expression, JsonNode.Parse(document)));
    }

    [Theory]
    [InlineData("$.*", """{"a":1,"b":2}""", "[1,2]")]
    [InlineData("$.a", """{"a":[1,2]}""", "[[1,2]]")]
    [InlineData("$.a", """{"a":null}""", "[null]")]
    [InlineData("$.a", "{}", "[]")]
    [InlineData("$[0:1].`parent`[0,0].a", """{"a":3}""", "[3,3]")]
    [InlineData("$[0:1].`parent`.$", """{"a":3}""", """[[{"a":3}]]""")]
    public void MatchesKeepTheirOwnCardinality(string path, string input, string expected)
    {
        var matches = Select(path, JsonNode.Parse(input));
        var sequence = Assert.IsType<JsonArray>(JsonNode.Parse(expected));
        Assert.Equal(sequence.Count, matches.Count);
        for (var i = 0; i < matches.Count; i++)
            Assert.True(JsonNode.DeepEquals(sequence[i], matches[i]));
    }

    private static string Run(string expression, JsonNode? document)
    {
        try
        {
            var values = Select(expression, document);
            var matches = new JsonArray();
            foreach (var value in values) matches.Add(value?.DeepClone());
            return values.Count == 1
                ? "select:" + (values[0]?.ToJsonString() ?? "null")
                : "select:" + matches.ToJsonString();
        }
        catch (TargetInvocationException wrapper) when (wrapper.InnerException is { } inner && IsFailure(inner))
        {
            var kind = inner.GetType().GetProperty("Kind", BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public)
                ?.GetValue(inner)?.ToString();
            var errorType = inner.GetType().GetProperty("ErrorType", BindingFlags.Instance | BindingFlags.NonPublic | BindingFlags.Public)
                ?.GetValue(inner) as string;
            return $"error:{kind}:{errorType}:{inner.Message}";
        }
    }

    private static bool IsFailure(Exception error) =>
        string.Equals(error.GetType().FullName, FailureTypeName, StringComparison.Ordinal);

    private static IReadOnlyList<JsonNode?> Select(string expression, JsonNode? document)
    {
        var type = ProductionAssembly().GetType(SelectorTypeName, throwOnError: true)!;
        var select = type.GetMethod("Select", BindingFlags.Static | BindingFlags.NonPublic, null,
            [typeof(string), typeof(JsonNode), typeof(CancellationToken)], modifiers: null);
        Assert.NotNull(select);
        try
        {
            return [.. (IEnumerable<JsonNode?>)select!.Invoke(null, [expression, document, CancellationToken.None])!];
        }
        catch (TargetInvocationException wrapper) when (wrapper.InnerException is not null && !IsFailure(wrapper.InnerException))
        {
            System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(wrapper.InnerException).Throw();
            throw;
        }
    }

    private static Assembly ProductionAssembly() => AssemblyLoadContext.Default.LoadFromAssemblyPath(
        TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root,
            Path.Combine("host", ProductionAssemblyName),
            ProductionAssemblyName));
}
