using Xunit;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

public sealed class PythonRegexExecutionTests
{
    [Fact]
    public void CapturedRepeatOnAnOrdinaryLongLineKeepsTheLastPair()
    {
        var subject = string.Concat(Enumerable.Repeat("ab", 4096)) + "!";
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("^(?P<pair>ab)+!$").Search(subject));
        Assert.Equal((0, subject.Length), (hit.Index, hit.End));
        Assert.Equal(new PythonRegexGroup(8190, 8192, "ab"), Assert.Single(hit.Groups));
        Assert.Equal(hit.Groups[0], hit.NamedGroups["pair"]);
    }

    [Fact]
    public void SearchStartIsInCodePointsAndAlternativesStayOrdered()
    {
        var re = PythonRegex.Compile("a|ab");
        var hit = Assert.IsType<PythonRegexMatch>(re.Search("🛰aab", 2));
        Assert.Equal((2, 3, "a"), (hit.Index, hit.End, hit.Value));
        Assert.Equal(1, re.Search("🛰aab", -10)!.Index);
        Assert.Null(re.Search("🛰aab", 5));
    }

    [Fact]
    public void PositiveLookbehindExportsItsSuccessfulCapture()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("(?<=(?P<x>a))(?P=x)").Search("aa"));
        Assert.Equal((1, 2), (hit.Index, hit.End));
        Assert.Equal(new PythonRegexGroup(0, 1, "a"), hit.NamedGroups["x"]);
    }

    [Fact]
    public void FailedAssertionBodyUndoesItsCaptures()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("(?!(?P<x>a)b)(?(x)z|a)").Search("ac"));
        Assert.Equal((0, 1), (hit.Index, hit.End));
        Assert.Null(Assert.Single(hit.Groups));
    }

    [Fact]
    public void RequiredEmptyIterationsCountAndRemainDistinctFromAnAbsentGroup()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("(?P<e>(?=a)){2,}a").Search("a"));
        Assert.Equal("a", hit.Value);
        Assert.Equal(new PythonRegexGroup(0, 0, ""), hit.NamedGroups["e"]);
    }

    [Fact]
    public void AtomicAndPossessiveCommitsKeepOuterAlternatives()
    {
        var hit = Assert.IsType<PythonRegexMatch>(PythonRegex.Compile("(?:(?>(?P<x>a)|ab)c|(?P<y>a)++a|(?P<z>ab))").Search("aabc"));
        Assert.Equal((1, 3, "ab"), (hit.Index, hit.End, hit.Value));
        Assert.Null(hit.NamedGroups["x"]);
        Assert.Null(hit.NamedGroups["y"]);
        Assert.Equal(new PythonRegexGroup(1, 3, "ab"), hit.NamedGroups["z"]);
    }

    [Theory]
    [InlineData("🛰(", 1, "missing ), unterminated subpattern at position 1")]
    [InlineData("a\n🛰(", 3, "missing ), unterminated subpattern at position 3 (line 2, column 2)")]
    public void InvalidPatternsExposeRawReasonAndPythonPosition(string pattern, int position, string diagnostic)
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
        Assert.Equal(position, error.Position);
        Assert.Equal("missing ), unterminated subpattern", error.Reason);
        Assert.Equal(diagnostic, error.Message);
    }

    [Theory]
    [InlineData("fatal", "startup complete\nFATAL [x]", PythonRegexOptions.IgnoreCase, "FATAL")]
    [InlineData("fatal", "startup complete\nFAT@L [x]", PythonRegexOptions.IgnoreCase, null)]
    [InlineData("skii", "start ſKİı", PythonRegexOptions.IgnoreCase, "ſKİı")]
    [InlineData("skii", "start ſKİı", PythonRegexOptions.IgnoreCase | PythonRegexOptions.Ascii, null)]
    public void LiteralSearchKeepsAsciiAndUnicodeCaseRules(string pattern, string subject, PythonRegexOptions options, string? expected) =>
        Assert.Equal(expected, PythonRegex.Compile(pattern, options).Search(subject)?.Value);

    [Theory]
    [InlineData("(?i)^[A-Z]+$", "K", true)]
    [InlineData("(?ai)^[A-Z]+$", "k", true)]
    [InlineData("(?ai)^[A-Z]+$", "K", false)]
    [InlineData(@"^\D+$", "AZ", true)]
    [InlineData(@"^\D+$", "1", false)]
    [InlineData(@"\B", "", false)]
    [InlineData(@"(?s:^.*(?-s:.)\Z)", "a\n", false)]
    public void EffectiveFlagsAndAnchorsMatchPython(string pattern, string subject, bool expected) =>
        Assert.Equal(expected, PythonRegex.Compile(pattern).IsMatch(subject));
}
