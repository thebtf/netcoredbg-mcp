using Xunit;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

/// <summary>Observed CPython 3.12.12 behavior at repeat and atomic-group boundaries.</summary>
public sealed class PythonRegexVirtualMachineTests
{
    private static PythonRegexMatch? Run(string pattern, string text) => PythonRegex.Compile(pattern).Search(text);

    private static void AssertMatch(string pattern, string text, int index, int end)
    {
        var hit = Assert.IsType<PythonRegexMatch>(Run(pattern, text));
        Assert.Equal((index, end), (hit.Index, hit.End));
    }

    [Theory]
    [InlineData("(?:a|ab){2}+c", "abac")]
    [InlineData("(?:a|ab){2}+", "abab")]
    [InlineData("(?:a|ab){2}+c", "ababc")]
    [InlineData("(?:a|ab){2,}+", "abab")]
    [InlineData("a++a", "aaa")]
    [InlineData("(?:a?){2}+a", "a")]
    [InlineData("(?:a|){2}+a", "a")]
    public void PossessiveRepeatKeepsTheAlternativeItTook(string pattern, string text) =>
        Assert.Null(Run(pattern, text));

    [Theory]
    [InlineData("(?:a|ab){2}+c", "aac", 0, 3)]
    [InlineData("(?:a|ab){2,}+", "aaaa", 0, 4)]
    [InlineData("(?:ab|a){2}+", "abab", 0, 4)]
    [InlineData("(?:a|ab){1,2}+c", "abac", 2, 4)]
    [InlineData("(?:a|ab){1,2}+c", "aac", 0, 3)]
    [InlineData("(?:a|ab)*+c", "abac", 2, 4)]
    [InlineData("(?:a|ab)++b", "abab", 0, 2)]
    [InlineData("a++", "aaa", 0, 3)]
    [InlineData("(?:){2}+a", "a", 0, 1)]
    public void PossessiveRepeatStillMatchesWherePythonDoes(string pattern, string text, int index, int end) =>
        AssertMatch(pattern, text, index, end);

    [Theory]
    [InlineData("(?:a|ab){2}c", "abac", 0, 4)]
    [InlineData("(?:a|ab){2}?c", "abac", 0, 4)]
    [InlineData("(?:a|ab)+c", "abac", 0, 4)]
    [InlineData("(?:a|ab)+?c", "abac", 0, 4)]
    public void GreedyAndLazyRepeatsReviseTheirIterations(string pattern, string text, int index, int end) =>
        AssertMatch(pattern, text, index, end);

    [Fact]
    public void AtomicRepeatBodyCommitsLikePossessive()
    {
        Assert.Null(Run("(?>a|ab){2}c", "abac"));
        Assert.Null(Run("(?>a|ab){2}c", "aabc"));
        AssertMatch("(?>a|ab){2}c", "aac", 0, 3);
    }

    [Fact]
    public void PossessiveRepeatLeavesOuterAlternativesReachable() =>
        AssertMatch("(?:(?:a|ab){2}+c|abac)", "abac", 0, 4);

    [Fact]
    public void PossessiveIterationsCommitTheirCaptures()
    {
        var hit = Assert.IsType<PythonRegexMatch>(Run("(?:(a)|(ab)){2}+", "aac"));
        Assert.Equal((0, 2), (hit.Index, hit.End));
        Assert.Equal(new PythonRegexGroup(1, 2, "a"), hit.Groups[0]);
        Assert.Null(hit.Groups[1]);

        var named = Assert.IsType<PythonRegexMatch>(Run("(?:(?P<x>a|ab)){2}+", "aac"));
        Assert.Equal(new PythonRegexGroup(1, 2, "a"), named.NamedGroups["x"]);
    }

    [Theory]
    [InlineData("(?t)a+", "internal: unsupported template operator MAX_REPEAT")]
    [InlineData("(?t)a*", "internal: unsupported template operator MAX_REPEAT")]
    [InlineData("(?t)a?", "internal: unsupported template operator MAX_REPEAT")]
    [InlineData("(?t)a+?", "internal: unsupported template operator MIN_REPEAT")]
    [InlineData("(?t)a++", "internal: unsupported template operator POSSESSIVE_REPEAT")]
    public void TemplateFlagRejectsRepeatingOperators(string pattern, string reason)
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
        Assert.Equal(reason, error.Reason);
        Assert.Equal(reason, error.Message);
        Assert.Null(error.Position);
    }

    [Fact]
    public void TemplateFlagStillCompilesWithoutRepeatingOperators() =>
        Assert.Equal("a", PythonRegex.Compile("(?t)a").Search("a")?.Value);
}
