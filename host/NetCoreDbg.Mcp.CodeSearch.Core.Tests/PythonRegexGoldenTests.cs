using NetCoreDbg.Mcp.CodeSearch.Core;
using Xunit;

namespace NetCoreDbg.Mcp.CodeSearch.Core.Tests;

/// <summary>
/// Differential checks against the pinned CPython 3.12.12 / Unicode 15.0.0 observation file produced by
/// <c>tests/native_expression_reference.py</c>. Expected values are never produced by the managed engine.
/// </summary>
public sealed class PythonRegexGoldenTests
{
    private static readonly Lazy<Golden> Pinned = new(Load);

    [Fact]
    public void GoldenCorpusIsPinnedToTheReferenceVersions()
    {
        var golden = Pinned.Value;
        Assert.Equal("cpython", golden.Interpreter);
        Assert.Equal("3.12.12", golden.Python);
        Assert.Equal("15.0.0", golden.Unicode);
        Assert.Equal(golden.SourceSha256, SourceSha256());
        Assert.Equal(golden.Cases.Select(x => x.Id).Order(StringComparer.Ordinal), golden.Expected.Keys.Order(StringComparer.Ordinal));
    }

    [Theory]
    [InlineData("snowman", "☃")]
    [InlineData("lf", "\n")]
    [InlineData("CJK UNIFIED IDEOGRAPH-04E00", "一")]
    public void CommonNamesAndAliasesMatchWithoutChangingAlgorithmicRules(string name, string value) =>
        Assert.Equal(value, PythonRegex.Compile(@"\N{" + name + "}").Search(value)?.Value);

    [Theory]
    [InlineData("hangul syllable GAG")]
    [InlineData("CJK UNIFIED IDEOGRAPH-4e00")]
    public void AlgorithmicNamesKeepTheReleasedCaseRules(string name) =>
        Assert.Throws<PythonRegexException>(() => PythonRegex.Compile(@"\N{" + name + "}"));

    [Fact]
    public void EveryGoldenRegexCaseMatchesThePinnedReference()
    {
        var golden = Pinned.Value;
        var failures = new List<string>();
        foreach (var (id, pattern, text, ignoreCase) in golden.Cases)
        {
            var expected = golden.Expected[id];
            PythonRegexMatch? actual = null;
            string? invalidMessage = null;
            int? invalidPosition = null;
            try
            {
                var regex = PythonRegex.Compile(pattern,
                    ignoreCase ? PythonRegexOptions.IgnoreCase : PythonRegexOptions.None);
                actual = regex.Search(text);
            }
            catch (PythonRegexException exception)
            {
                invalidMessage = exception.Message;
                invalidPosition = exception.Position;
            }

            if (expected.Status == "invalid")
            {
                if (invalidMessage is null)
                {
                    failures.Add($"{id}: expected invalid '{expected.Message}', got {(actual is null ? "no_match" : $"match {actual.Index}-{actual.End}")}");
                    continue;
                }

                if (invalidMessage != expected.Message)
                {
                    failures.Add($"{id}: message '{invalidMessage}' != '{expected.Message}'");
                }

                if (expected.Position is { } position && invalidPosition != position)
                {
                    failures.Add($"{id}: position {invalidPosition} != {position}");
                }

                continue;
            }

            if (invalidMessage is not null)
            {
                failures.Add($"{id}: unexpected invalid '{invalidMessage}' at {invalidPosition}");
                continue;
            }

            if (expected.Status == "no_match")
            {
                if (actual is not null)
                {
                    failures.Add($"{id}: expected no_match, got {actual.Index}-{actual.End}");
                }

                continue;
            }

            if (actual is null)
            {
                failures.Add($"{id}: expected match {expected.Span![0]}-{expected.Span[1]}, got no_match");
                continue;
            }

            if (actual.Index != expected.Span![0] || actual.End != expected.Span[1])
            {
                failures.Add($"{id}: span {actual.Index}-{actual.End} != {expected.Span[0]}-{expected.Span[1]}");
            }

            if (actual.Value != expected.Text)
            {
                failures.Add($"{id}: text differs from expected captured text");
            }

            if (actual.Groups.Count != expected.GroupSpans.Count || actual.NamedGroups.Count != expected.Named.Count)
                failures.Add($"{id}: capture slot count differs from the reference");

            for (var index = 0; index < expected.GroupSpans.Count; index++)
            {
                var span = expected.GroupSpans[index];
                var group = index < actual.Groups.Count ? actual.Groups[index] : null;
                if (span[0] == -1)
                {
                    if (group is not null)
                    {
                        failures.Add($"{id}: group {index + 1} participates but should be null");
                    }

                    continue;
                }

                if (group is null)
                {
                    failures.Add($"{id}: group {index + 1} is null but should be {span[0]}-{span[1]}");
                    continue;
                }

                if (group.Index != span[0] || group.End != span[1])
                {
                    failures.Add($"{id}: group {index + 1} span {group.Index}-{group.End} != {span[0]}-{span[1]}");
                }
            }

            foreach (var (name, value) in expected.Named)
            {
                var group = actual.NamedGroups.TryGetValue(name, out var named) ? named : null;
                if (value is null)
                {
                    if (group is not null)
                    {
                        failures.Add($"{id}: named group {name} participates but should be null");
                    }

                    continue;
                }

                if (group?.Value != value)
                {
                    failures.Add($"{id}: named group {name} = {(group is null ? "null" : "other text")} != expected");
                }
            }
        }

        Assert.True(failures.Count == 0, string.Join("\n", failures));
    }

    private static Golden Load()
    {
        var cases = JsonLite.Object(JsonLite.Parse(File.ReadAllBytes(Fixture("native_expression_cases.json"))));
        var expected = JsonLite.Object(JsonLite.Parse(File.ReadAllBytes(Fixture("native_expression_expected.json"))));

        var caseSpecs = new List<(string Id, string Pattern, string Text, bool IgnoreCase)>();
        foreach (var item in JsonLite.Array(cases["regex"]))
        {
            var entry = JsonLite.Object(item);
            caseSpecs.Add((
                JsonLite.String(entry["id"]),
                JsonLite.String(entry["pattern"]),
                JsonLite.String(entry["text"]),
                entry.TryGetValue("ignoreCase", out var ignoreCase) && JsonLite.Bool(ignoreCase)));
        }

        var versions = JsonLite.Object(expected["versions"]);
        var expectedCases = new Dictionary<string, ExpectedCase>(StringComparer.Ordinal);
        foreach (var (id, value) in JsonLite.Object(expected["regex"]))
        {
            var entry = JsonLite.Object(value);
            expectedCases[id] = new ExpectedCase(
                JsonLite.String(entry["status"]),
                entry.TryGetValue("message", out var message) ? JsonLite.String(message) : null,
                entry.TryGetValue("position", out var position) && position is long
                    ? JsonLite.Int(position)
                    : null,
                entry.TryGetValue("text", out var text) && text is not null ? JsonLite.String(text) : null,
                entry.TryGetValue("span", out var span)
                    ? JsonLite.Array(span).Select(JsonLite.Int).ToArray()
                    : null,
                entry.TryGetValue("groupSpans", out var groupSpans)
                    ? JsonLite.Array(groupSpans).Select(static value => JsonLite.Array(value).Select(JsonLite.Int).ToArray()).ToList()
                    : [],
                entry.TryGetValue("named", out var named)
                    ? JsonLite.Object(named).ToDictionary(static pair => pair.Key,
                        static pair => pair.Value is null ? null : JsonLite.String(pair.Value), StringComparer.Ordinal)
                    : new Dictionary<string, string?>(StringComparer.Ordinal));
        }

        return new Golden(
            JsonLite.String(versions["interpreter"]),
            JsonLite.String(versions["python"]),
            JsonLite.String(versions["unicode"]),
            JsonLite.String(expected["sourceSha256"]),
            caseSpecs,
            expectedCases);
    }

    private static string SourceSha256()
    {
        using var stream = File.OpenRead(Fixture("native_expression_cases.json"));
        return Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(stream)).ToLowerInvariant();
    }

    private static string Fixture(string name) => Path.Combine(AppContext.BaseDirectory, "tests", "fixtures", name);

    private sealed record ExpectedCase(string Status, string? Message, int? Position, string? Text, int[]? Span,
        List<int[]> GroupSpans, Dictionary<string, string?> Named);

    private sealed record Golden(string Interpreter, string Python, string Unicode, string SourceSha256,
        List<(string Id, string Pattern, string Text, bool IgnoreCase)> Cases,
        Dictionary<string, ExpectedCase> Expected);
}
