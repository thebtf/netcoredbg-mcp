using NetCoreDbg.Mcp.CodeSearch.Core;
using Xunit;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

/// <summary>
/// Patterns whose expected outcome was pinned by running CPython 3.12.12 / 3.13 on the same strings.
/// Covers the trailing-hyphen class members that a nested <c>In</c> used to swallow and the backreference
/// widths a lookbehind needs in order to be compiled and validated.
/// </summary>
public sealed class PythonRegexParserRegressionTests
{
    // CPython: re.fullmatch('[a-]', 'a') is truthy, '[a-]' on '-' is truthy, on 'b' is None.
    [Theory]
    [InlineData("[a-]", "a", true)]
    [InlineData("[a-]", "-", true)]
    [InlineData("[a-]", "b", false)]
    [InlineData("[a-b-]", "b", true)]
    [InlineData("[a-b-]", "-", true)]
    [InlineData("[a-b-]", "c", false)]
    [InlineData(@"[a\-]", "-", true)]
    [InlineData(@"[a\-]", "a", true)]
    [InlineData("[a-z]", "m", true)]
    [InlineData("[-a]", "-", true)]
    public void TrailingHyphenMembersStayInTheEnclosingClass(string pattern, string subject, bool matches) =>
        Assert.Equal(matches, PythonRegex.Compile(pattern).IsMatch(subject));

    [Theory]
    [InlineData("[^a-]", "a", false)]
    [InlineData("[^a-]", "-", false)]
    [InlineData("[^a-]", "b", true)]
    [InlineData(@"[\w-]", "-", true)]
    [InlineData(@"[^\w-]", "-", false)]
    [InlineData(@"[^\w-]", "!", true)]
    public void NegatedClassKeepsTheTrailingHyphenAndCategory(string pattern, string subject, bool matches) =>
        Assert.Equal(matches, PythonRegex.Compile(pattern).IsMatch(subject));

    [Fact]
    public void TrailingHyphenClassKeepsItsSpanAndStopsAtANonMember()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("[a-]+").Search("x-a!"));
        Assert.Equal((1, 3, "-a"), (hit.Index, hit.End, hit.Value));
        var negated = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("[^a-]+").Search("-aXY-"));
        Assert.Equal((2, 4, "XY"), (negated.Index, negated.End, negated.Value));
    }

    // CPython: '(ab)(?<=\1)c' matches 'abc' at (0, 3) with group 1 = 'ab'.
    [Fact]
    public void NumericBackreferenceCarriesItsWidthIntoALookbehind()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile(@"(ab)(?<=\1)c").Search("abc"));
        Assert.Equal((0, 3, "abc"), (hit.Index, hit.End, hit.Value));
        Assert.Equal(new PythonRegexGroup(0, 2, "ab"), Assert.Single(hit.Groups));
    }

    [Fact]
    public void NumericBackreferenceOfOneCharacterWorksInALookbehind()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile(@"(a)(?<=\1)b").Search("ab"));
        Assert.Equal((0, 2, "ab"), (hit.Index, hit.End, hit.Value));
    }

    // CPython: '(?P<n>ab)(?<=(?P=n))c' matches 'abc'; the named reference keeps its width too.
    [Fact]
    public void NamedBackreferenceCarriesItsWidthIntoALookbehind()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile(@"(?P<n>ab)(?<=(?P=n))c").Search("abc"));
        Assert.Equal((0, 3, "abc"), (hit.Index, hit.End, hit.Value));
        Assert.Equal(new PythonRegexGroup(0, 2, "ab"), hit.NamedGroups["n"]);
    }

    [Fact]
    public void InvalidLaterSyntaxPrecedesLookbehindWidthValidation()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("(?<=a*)["));
        Assert.Equal("unterminated character set", error.Reason);
        Assert.Equal(7, error.Position);
    }

    // CPython rejects each of these with "look-behind requires fixed-width pattern".
    [Theory]
    [InlineData(@"(a+)(?<=\1)b")]
    [InlineData(@"(?P<n>a+)(?<=(?P=n))b")]
    [InlineData(@"(a|bc)(?<=\1)c")]
    public void VariableWidthBackreferenceIsRejectedInALookbehind(string pattern)
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
        Assert.Equal("look-behind requires fixed-width pattern", error.Reason);
    }

    // CPython: a zero-width lookbehind is legal and stays a lookbehind, not a lookahead.
    [Theory]
    [InlineData("(?<=)x")]
    [InlineData("(?<=a{0})x")]
    [InlineData("(?<=a{0,0})x")]
    public void ZeroWidthLookbehindStillCompiles(string pattern) =>
        Assert.True(PythonRegex.Compile(pattern).IsMatch("x"));

    // CPython accepts group names by XID_Start/XID_Continue over code points, so a non-BMP name works.
    [Fact]
    public void AstralGroupNameResolvesNamedReferencesAndConditionals()
    {
        var backref = PythonRegex.Compile("(?P<\U00010400>x)(?P=\U00010400)");
        var hit = Assert.IsType<PythonRegexMatch>(backref.Search("xx"));
        Assert.Equal((0, 2, "xx"), (hit.Index, hit.End, hit.Value));
        Assert.Equal(new PythonRegexGroup(0, 1, "x"), hit.NamedGroups["\U00010400"]);
        Assert.Null(backref.Search("xy"));

        var conditional = PythonRegex.Compile("(?P<\U00010400>x)(?(\U00010400)x|y)");
        Assert.Equal((0, 2), (conditional.Search("xx")!.Index, conditional.Search("xx")!.End));
    }

    [Fact]
    public void MiddleDotIsAGroupNameContinuationCharacter()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("(?P<a\u00b7b>x)(?P=a\u00b7b)").Search("xx"));
        Assert.Equal((0, 2), (hit.Index, hit.End));
    }

    [Fact]
    public void EmojiIsRejectedAsAGroupNameStartAtTheNamePosition()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("(?P<\U0001F6F0>x)"));
        Assert.Equal("bad character in group name '\U0001F6F0'", error.Reason);
        Assert.Equal(4, error.Position);
    }

    [Fact]
    public void UnterminatedGroupNameIsReportedAtTheNameStart()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("(?P<a"));
        Assert.Equal("missing >, unterminated name", error.Reason);
        Assert.Equal(4, error.Position);
    }

    [Fact]
    public void RedefinedGroupNameIsReportedAtTheSecondDeclaration()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("(?P<a>x)(?P<a>y)"));
        Assert.Equal("redefinition of group name 'a' as group 2; was group 1", error.Reason);
        Assert.Equal(12, error.Position);
    }

    // CPython applies a global (?x) to the rest of the current branch.
    [Theory]
    [InlineData("(?x) a b", "ab", true)]
    [InlineData("(?x) a b", "a b", false)]
    [InlineData("(?x) a # c\n b", "ab", true)]
    public void GlobalVerboseFlagAppliesToTheRestOfTheBranch(string pattern, string subject, bool matches) =>
        Assert.Equal(matches, PythonRegex.Compile(pattern).IsMatch(subject));

    [Fact]
    public void GlobalVerboseFlagAfterAnItemIsRejected()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("a (?x) b"));
        Assert.Equal("global flags not at the start of the expression", error.Reason);
        Assert.Equal(2, error.Position);
    }

    [Fact]
    public void IncompatibleGlobalAsciiAndUnicodeFlagsAreRejected()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(@"(?a)(?u)\w"));
        Assert.Equal("ASCII and UNICODE flags are incompatible", error.Reason);
        Assert.True(PythonRegex.Compile(@"(?a)(?u:\w)").IsMatch("\U00010400"));
    }

    // CPython rejects \UFFFFFFFF because chr() overflows; the value must not wrap to -1 first.
    [Theory]
    [InlineData(@"\UFFFFFFFF")]
    [InlineData(@"\U00110000")]
    public void OutOfRangeUnicodeEscapeIsRejected(string pattern)
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
        Assert.Equal("bad escape " + pattern, error.Reason);
        Assert.Equal(0, error.Position);
    }

    [Fact]
    public void HighestUnicodeEscapeStaysAccepted() =>
        Assert.True(PythonRegex.Compile(@"\U0010FFFF").IsMatch(char.ConvertFromUtf32(0x10FFFF)));

    // CPython parses an escaped non-BMP character as one code point, alone and as a range bound.
    [Fact]
    public void EscapedAstralCharacterIsOneCodePoint()
    {
        const string satellite = "\U0001F6F0";
        var literal = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("\\" + satellite).Search(satellite));
        Assert.Equal((0, 1), (literal.Index, literal.End));
        var range = PythonRegex.Compile("[\\" + satellite + "-" + char.ConvertFromUtf32(0x1F6F8) + "]");
        Assert.True(range.IsMatch(satellite));
    }

    [Fact]
    public void ConditionalGroupNumberBeyondTheSupportedRangeIsARegexError()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("(?(2147483648)a|b)"));
        Assert.Equal("invalid group reference 2147483648", error.Reason);
        Assert.Equal(3, error.Position);
    }
}
