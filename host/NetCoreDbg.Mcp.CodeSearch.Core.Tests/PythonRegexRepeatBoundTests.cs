using NetCoreDbg.Mcp.CodeSearch.Core;
using Xunit;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

public sealed class PythonRegexRepeatBoundTests
{
    [Theory]
    [InlineData("a{0,2147483647}", "a", true)]
    [InlineData("a{0,2147483648}", "a", true)]
    [InlineData("a{0,4294967294}", "a", true)]
    [InlineData("a{2147483647}", "a", false)]
    [InlineData("a{2147483648}", "a", false)]
    public void FiniteRepeatBoundsAtOrAboveInt32MatchTheReference(string pattern, string subject, bool matches) =>
        Assert.Equal(matches, PythonRegex.Compile(pattern).IsMatch(subject));

    // CPython 3.12.12 raises OverflowError, not re.error, at and above MAXREPEAT; this surface has one
    // exception type, so the property kept here is the unpositioned message.
    [Theory]
    [InlineData("a{4294967295}")]
    [InlineData("a{0,4294967295}")]
    [InlineData("a{4294967296}")]
    [InlineData("a{99999999999999999999}")]
    public void BoundsAtOrAboveMaxRepeatReportTheUnpositionedOverflow(string pattern)
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
        Assert.Equal("the repetition number is too large", error.Reason);
        Assert.Null(error.Position);
    }

    // CPython accepts a fixed lookbehind whose width is at most MAXCODE (4294967295) and rejects only above it.
    [Theory]
    [InlineData("(a{4294967294})(?<=\\1)x", true)]
    [InlineData("(?<=a{4294967294}a{1})x", true)]
    [InlineData("(?<=a{4294967294}a{2})x", false)]
    public void LookBehindWidthCeilingFollowsMaxCode(string pattern, bool compiles)
    {
        if (compiles)
        {
            PythonRegex.Compile(pattern);
            return;
        }

        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
        Assert.Equal("looks too much behind", error.Reason);
    }

    [Theory]
    [InlineData(0L, 0L)]
    [InlineData(1L, PythonRegexProgram.MaxWidth - 1)]
    [InlineData(3L, PythonRegexProgram.MaxWidth)]
    public void WidthAccountingStaysNonnegativeAndPreservesFixedBranchWidths(long repetitions, long expected)
    {
        var width = PythonRegexProgram.MaxWidth - 1;
        var item = new PythonRegexNode(PythonRegexOp.GroupRef) { MinimumWidth = width, MaximumWidth = width };
        var repeat = new PythonRegexNode(PythonRegexOp.MaxRepeat) { Minimum = repetitions, Maximum = repetitions };
        repeat.Items.Add(item);
        var branch = new PythonRegexNode(PythonRegexOp.Branch);
        branch.Branches.Add(repeat);
        Assert.Equal((expected, expected), branch.Width());
    }

    [Fact]
    public void MinGreaterThanMaxIsReportedAtTheRepeatStart()
    {
        var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile("a{4294967294,4294967293}"));
        Assert.Equal("min repeat greater than max repeat", error.Reason);
        Assert.Equal(2, error.Position);
    }

    [Fact]
    public void UnboundedRepeatsStayUnboundedForLookBehindFixedWidth()
    {
        foreach (var pattern in new[] { @"(a*)(?<=\1)b", @"(a+)(?<=\1)b", @"(a?)(?<=\1)b" })
        {
            var error = Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(pattern));
            Assert.Equal("look-behind requires fixed-width pattern", error.Reason);
        }
    }
}
