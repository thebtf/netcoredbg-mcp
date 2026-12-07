using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacyRuntimeSmoke_PlanPathYamlTests
{
    private static readonly Func<string, CancellationToken, JsonNode?> Parse = LoadParser();

    [Fact]
    public void OrdinaryYamlProducesPlanData()
    {
        var plan = Assert.IsType<JsonObject>(Parse("""
            ---
            version: 2
            launch: {program: bin/App.dll, args: ["--name", 'ready']}
            transitions:
              - name: startup
                probes:
                  - kind: output.assert_since
                    required: |-
                      first line
                      second line
            ...
            """, CancellationToken.None));

        Assert.Equal(2, plan["version"]!.GetValue<int>());
        Assert.Equal("bin/App.dll", plan["launch"]!["program"]!.GetValue<string>());
        Assert.Equal("ready", plan["launch"]!["args"]![1]!.GetValue<string>());
        var probe = plan["transitions"]![0]!["probes"]![0]!;
        Assert.Equal("output.assert_since", probe["kind"]!.GetValue<string>());
        Assert.Equal("first line\nsecond line", probe["required"]!.GetValue<string>());
    }

    [Fact]
    public void ScalarStyleAndTagsPreservePlanValueTypes()
    {
        var values = Assert.IsType<JsonArray>(Parse("""
            [ON, "ON", off, null, 'null', ~, +0x10, 010, 0b11, 1:02, 1_000,
             1.0, 1.0e+2, 1:02.5, 1e2, !!str false, !!bool "yes", '2026-12-06',
             9223372036854775808, "2026-12-06T04:05:00Z", 1.0e-5]
            """, CancellationToken.None));

        Assert.True(values[0]!.GetValue<bool>());
        Assert.Equal("ON", values[1]!.GetValue<string>());
        Assert.False(values[2]!.GetValue<bool>());
        Assert.Null(values[3]);
        Assert.Equal("null", values[4]!.GetValue<string>());
        Assert.Null(values[5]);
        Assert.Equal(new[] { 16, 8, 3, 62, 1000 }, values.Skip(6).Take(5).Select(value => value!.GetValue<int>()));
        Assert.Equal(1d, values[11]!.GetValue<double>());
        Assert.Equal("1.0", values[11]!.ToJsonString());
        Assert.Equal(100d, values[12]!.GetValue<double>());
        Assert.Equal(62.5, values[13]!.GetValue<double>());
        Assert.Equal("1e2", values[14]!.GetValue<string>());
        Assert.Equal("false", values[15]!.GetValue<string>());
        Assert.True(values[16]!.GetValue<bool>());
        Assert.Equal("2026-12-06", values[17]!.GetValue<string>());
        Assert.Equal(JsonValueKind.Number, values[18]!.GetValueKind());
        Assert.Equal("9223372036854775808", values[18]!.ToJsonString());
        Assert.Equal("2026-12-06T04:05:00Z", values[19]!.GetValue<string>());
        Assert.Equal(0.00001, values[20]!.GetValue<double>());
    }

    [Fact]
    public void MergeHonorsSourceOrderAndExplicitLocalValues()
    {
        var plan = Assert.IsType<JsonObject>(Parse("""
            first: &first {kind: output.assert_since, regex: true, required: &need [first, second]}
            second: &second {kind: debug.evaluate, regex: true, forbidden: [abort]}
            probe:
              regex: null
              <<: [*first, *second]
              label: before
              label: after
              '<<': literal
            alias: *need
            next: {<<: {<<: *second, kind: debug.evaluate}}
            """, CancellationToken.None));

        var probe = Assert.IsType<JsonObject>(plan["probe"]);
        Assert.Equal("output.assert_since", probe["kind"]!.GetValue<string>());
        Assert.True(probe.ContainsKey("regex"));
        Assert.Null(probe["regex"]);
        Assert.Equal("after", probe["label"]!.GetValue<string>());
        Assert.Equal("literal", probe["<<"]!.GetValue<string>());
        Assert.Equal("abort", probe["forbidden"]![0]!.GetValue<string>());
        Assert.Equal("debug.evaluate", plan["next"]!["kind"]!.GetValue<string>());
        probe["required"]![0] = "edited";
        Assert.Equal("first", plan["alias"]![0]!.GetValue<string>());
    }

    [Theory]
    [InlineData("")]
    [InlineData("# empty document\n")]
    [InlineData("---\n...\n")]
    public void EmptyDocumentRemainsNullForTheCaller(string yaml) =>
        Assert.Null(Parse(yaml, CancellationToken.None));

    [Fact]
    public void MalformedSyntaxReportsYamlFailure()
    {
        var error = Record.Exception(() => Parse("probes: [ready, {kind: output", CancellationToken.None));

        Assert.NotNull(error);
        Assert.Equal("YamlDotNet.Core.YamlException", error.GetType().BaseType?.FullName ?? error.GetType().FullName);
    }

    [Theory]
    [InlineData("---\nfirst: value\n---\nsecond: value", "one document")]
    [InlineData("probe: *unknown", "undefined alias")]
    [InlineData("probe: &outer {nested: &inner [*outer]}", "recursive alias")]
    [InlineData("probe: {<<: [not-a-map]}", "merge requires")]
    [InlineData("probe: !!binary ZGF0YQ==", "unsupported YAML tag")]
    [InlineData("probe: !unregistered arbitrary", "unsupported YAML tag")]
    [InlineData("probe: 2026-12-06", "timestamp")]
    [InlineData("probe: .inf", "finite")]
    [InlineData("{true: no}", "string keys")]
    public void UnsupportedPlanGrammarReportsInvalidData(string yaml, string diagnostic)
    {
        var error = Assert.Throws<InvalidDataException>(() => Parse(yaml, CancellationToken.None));

        Assert.Contains(diagnostic, error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void BoundsExpandedAliasDepthBeforeMaterializingThePlan()
    {
        var yaml = "entry0: &a0 [ready]\n" + string.Concat(Enumerable.Range(1, 65)
            .Select(i => $"entry{i}: &a{i} [*a{i - 1}]\n"));

        var error = Assert.Throws<InvalidDataException>(() => Parse(yaml, CancellationToken.None));

        Assert.Contains("depth limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void BoundsInputEventsBeforeMaterializingThePlan()
    {
        var yaml = $"[{string.Join(",", Enumerable.Repeat("[]", 65_535))}]";

        var error = Assert.Throws<InvalidDataException>(() => Parse(yaml, CancellationToken.None));

        Assert.Contains("input event limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void BoundsExpandedAliasNodesBeforeMaterializingThePlan()
    {
        var yaml = "entry0: &a0 []\n" + string.Concat(Enumerable.Range(1, 20)
            .Select(i => $"entry{i}: &a{i} [*a{i - 1}, *a{i - 1}]\n"));

        var error = Assert.Throws<InvalidDataException>(() => Parse(yaml, CancellationToken.None));

        Assert.Contains("expanded node limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void BoundsRepeatedScalarTextEvenWhenNodesAreFew()
    {
        var yaml = $"initial: &s '{new string('x', 32768)}'\nprobes: [{string.Join(", ", Enumerable.Repeat("*s", 80))}]";

        var error = Assert.Throws<InvalidDataException>(() => Parse(yaml, CancellationToken.None));

        Assert.Contains("expanded scalar text limit", error.Message, StringComparison.Ordinal);
    }

    [Fact]
    public void CancellationDoesNotBecomeAnInvalidPlan()
    {
        using var source = new CancellationTokenSource();
        source.Cancel();

        var error = Assert.Throws<OperationCanceledException>(() => Parse("plan: {unterminated", source.Token));

        Assert.Equal(source.Token, error.CancellationToken);
    }

    private static Func<string, CancellationToken, JsonNode?> LoadParser()
    {
        var host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var type = host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeYaml", throwOnError: true)!;
        var method = type.GetMethod("Parse", BindingFlags.Static | BindingFlags.NonPublic)!;
        return method.CreateDelegate<Func<string, CancellationToken, JsonNode?>>();
    }
}
