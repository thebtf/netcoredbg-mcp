using System.Reflection;
using System.Text.Json.Nodes;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeFileOperandTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private const string Latest = "diagnostic-latest.json";
    private static readonly DateTime Stamp = new(2024, 1, 1, 0, 0, 0, DateTimeKind.Utc);
    private static Type Runner => Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyRuntimeSmokeFileRunner", true)!;

    [Theory]
    [InlineData(false, null, "fallback")]
    [InlineData(true, null, "fallback")]
    [InlineData(true, "", "fallback")]
    [InlineData(true, "$.explicit", "explicit")]
    public async Task FileJson_ResolvesReleasedExpressionFallback(bool hasJsonPath, string? jsonPath, string selected)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        using var files = new FileFixture();
        var path = files.Write("plain.json", """{"explicit":"explicit","fallback":"fallback"}""");
        var probe = Probe(path, jsonPath);
        probe["path_expr"] = "$.fallback";
        if (!hasJsonPath) probe.Remove("jsonpath");
        var observed = await Observe(Plan(probe));
        Assert.Equal(("PASS", selected, "$." + selected),
            ((string?)observed["status"], (string?)observed["value"], (string?)observed["jsonpath"]));
    }

    [Fact]
    public async Task FileJson_AliasReadsTheLiteralEvenWhenACandidateIsNewer()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        using var files = new FileFixture();
        var alias = files.Write(Latest, """{"value":"literal"}""", Stamp);
        var candidate = files.Write("diagnostic-newer.json", "invalid JSON", Stamp.AddSeconds(2));
        File.SetLastAccessTimeUtc(candidate, Stamp.AddDays(-1));
        var originalAccess = File.GetLastAccessTimeUtc(candidate);
        using var exclusive = OperatingSystem.IsWindows() ? File.Open(candidate, FileMode.Open, FileAccess.Write, FileShare.None) : null;
        var observed = await Observe(Plan(Probe(alias)));
        Assert.Equal(("PASS", "literal", alias, "file:diagnostic-latest.json:$.value"),
            ((string?)observed["status"], (string?)observed["value"], (string?)observed["resolved_path"], (string?)observed["evidence_ref"]));
        if (OperatingSystem.IsLinux()) Assert.Equal(originalAccess, File.GetLastAccessTimeUtc(candidate));
    }

    [Theory]
    [InlineData(false, "diagnostic-a.json")]
    [InlineData(true, "diagnostic-z.json")]
    public async Task FileJson_MissingAliasRanksByTimestampThenNameWithoutReadingLoser(bool tied, string winner)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        using var files = new FileFixture();
        var losingName = tied ? "diagnostic-a.json" : "diagnostic-z.json";
        var selectedPath = files.Write(winner, """{"value":"selected"}""", Stamp.AddSeconds(2));
        var loser = files.Write(losingName, "invalid JSON", tied ? Stamp.AddSeconds(2) : Stamp);
        files.Write("unrelated.json", """{"value":"wrong pattern"}""", Stamp.AddSeconds(4));
        File.SetLastAccessTimeUtc(loser, Stamp.AddDays(-1));
        var originalAccess = File.GetLastAccessTimeUtc(loser);
        using var exclusive = OperatingSystem.IsWindows() ? File.Open(loser, FileMode.Open, FileAccess.Write, FileShare.None) : null;
        var observed = await Observe(Plan(Probe(files.PathFor(Latest))));
        Assert.Equal(("PASS", "selected", selectedPath, $"file:{winner}:$.value"),
            ((string?)observed["status"], (string?)observed["value"], (string?)observed["resolved_path"], (string?)observed["evidence_ref"]));
        if (OperatingSystem.IsLinux()) Assert.Equal(originalAccess, File.GetLastAccessTimeUtc(loser));
    }

    [Fact]
    public async Task FileJson_ValidationDoesNotReadAndUnsafeLiteralDoesNotSelectAnotherFile()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        using var files = new FileFixture();
        var alias = files.PathFor(Latest);
        Directory.CreateDirectory(alias);
        files.Write("diagnostic-safe.json", """{"value":"must not be read"}""");
        var plan = Plan(Probe(alias));
        var admission = (JsonObject)Runner.GetMethod("Validate", Static)!.Invoke(null, [plan])!;
        Assert.Equal(true, (bool?)admission["can_run"]);
        var observed = await Observe(plan);
        Assert.Equal(("FAIL", alias, null), ((string?)observed["status"], (string?)observed["resolved_path"], (string?)observed["value"]));
    }

    [Fact]
    public async Task FileJson_AliasRefusesLinkedParent()
    {
        if (!OperatingSystem.IsLinux()) return;
        using var files = new FileFixture();
        using var outside = new FileFixture();
        outside.Write("diagnostic-outside.json", """{"value":"outside"}""");
        var link = files.PathFor("linked");
        Directory.CreateSymbolicLink(link, outside.Root);
        var alias = Path.Combine(link, Latest);
        var observed = await Observe(Plan(Probe(alias)));
        Assert.Equal(("FAIL", alias, null), ((string?)observed["status"], (string?)observed["resolved_path"], (string?)observed["value"]));
    }

    [Theory]
    [InlineData("expected", true, "after", "PASS")]
    [InlineData("expect", true, "after", "PASS")]
    [InlineData("expected", false, "after", "FAIL")]
    [InlineData("expected", true, "before", "FAIL")]
    public async Task FileJson_AssertExpectedOnlyAfter(string expectationKey, bool beforeExists, string expected, string status)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        using var files = new FileFixture();
        var beforePath = beforeExists
            ? files.Write("before.json", """{"value":"before"}""")
            : files.PathFor("before.json");
        var afterPath = files.Write("after.json", """{"value":"after"}""");
        var beforeProbe = Probe(beforePath);
        beforeProbe["phase"] = "before";
        beforeProbe[expectationKey] = expected;
        var afterProbe = Probe(afterPath);
        afterProbe[expectationKey] = expected;
        var plan = Plan(beforeProbe);
        var transition = plan["cases"]![0]!["transitions"]![0]!;
        transition["probes"]!.AsArray().Add(afterProbe);
        transition["action"] = new JsonObject { ["kind"] = "noop" };

        var result = await Run(plan);

        var observed = result["cases"]![0]!["transitions"]![0]!;
        var before = Assert.Single(observed["probes"]!["before"]!.AsArray())!;
        var after = Assert.Single(observed["probes"]!["after"]!.AsArray())!;
        Assert.Equal(beforeExists ? "PASS" : "FAIL", (string?)before["status"]);
        Assert.Equal(beforeExists ? "before" : null, (string?)before["value"]);
        Assert.Equal(beforeExists ? null : "json file missing", (string?)before["reason"]);
        if (beforeExists) Assert.Equal(expected, (string?)before["expected"]);
        else Assert.Equal("file", (string?)before["missing_side"]);
        Assert.Equal("noop", (string?)Assert.Single(observed["actions"]!.AsArray())!["route"]);
        Assert.Equal(("after", expected), ((string?)after["value"], (string?)after["expected"]));
        Assert.Equal(expected == "after" ? "PASS" : "FAIL", (string?)after["status"]);
        Assert.Equal(expected == "after" ? null : "expected value did not match", (string?)after["reason"]);
        Assert.Equal(status, (string?)result["status"]);
        Assert.Equal("PASS", (string?)result["cleanup"]!["status"]);
    }

    private static JsonObject Probe(string path, string? jsonPath = "$.value") => new()
    {
        ["kind"] = "file.json", ["phase"] = "after", ["path"] = path, ["jsonpath"] = jsonPath
    };

    private static JsonObject Plan(JsonObject probe) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.v2",
        ["cases"] = new JsonArray(new JsonObject
        {
            ["id"] = "file-operand",
            ["transitions"] = new JsonArray(new JsonObject
            {
                ["probes"] = new JsonArray(probe),
                ["settle"] = new JsonObject { ["idle_ms"] = 0 }
            })
        })
    };

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task Plan_PreservesEmptyCaseAndNullActionProbe(bool explicitEmptyTransitions)
    {
        using var files = new FileFixture();
        var marker = files.Write("sentinel.json", """{"value":"found"}""");
        var plan = Plan(Probe(marker));
        var cases = plan["cases"]!.AsArray();
        cases[0]!["transitions"]![0]!["action"] = null;
        var empty = new JsonObject { ["id"] = "empty" };
        if (explicitEmptyTransitions) empty["transitions"] = new JsonArray();
        cases.Insert(0, empty);

        var result = await Run(plan);

        Assert.Equal("PASS", (string?)result["status"]);
        Assert.Equal(0, (int?)result["action_count"]);
        var observed = Assert.IsType<JsonArray>(result["cases"]);
        Assert.Collection(observed, first =>
        {
            Assert.Equal("empty", (string?)first!["id"]);
            Assert.Equal("PASS", (string?)first["status"]);
            Assert.Empty(first["transitions"]!.AsArray());
        }, second =>
        {
            var after = Assert.Single(second!["transitions"]![0]!["probes"]!["after"]!.AsArray());
            Assert.Equal("found", (string?)after!["value"]);
        });
    }

    private static Task<JsonObject> Run(JsonObject plan)
    {
        var run = Runner.GetMethod("RunAsync", Static, null, [typeof(JsonNode), typeof(CancellationToken)], null)!;
        return (Task<JsonObject>)run.Invoke(null, [plan, CancellationToken.None])!;
    }

    private static async Task<JsonObject> Observe(JsonObject plan)
    {
        var result = await Run(plan);
        var observations = result["cases"]?[0]?["transitions"]?[0]?["probes"]?["after"] as JsonArray;
        Assert.True(observations?.Count == 1, result.ToJsonString());
        return observations![0]!.AsObject();
    }

    private sealed class FileFixture : IDisposable
    {
        internal string Root { get; } = Directory.CreateDirectory(Path.Combine(
            OperatingSystem.IsWindows() ? Path.GetTempPath() : "/dev/shm", $"smoke-file-operands-{Guid.NewGuid():N}")).FullName;

        internal string PathFor(string name) => Path.Combine(Root, name);

        internal string Write(string name, string content, DateTime? modified = null)
        {
            var path = PathFor(name);
            File.WriteAllText(path, content);
            if (modified is { } stamp) File.SetLastWriteTimeUtc(path, stamp);
            return path;
        }

        public void Dispose() => Directory.Delete(Root, recursive: true);
    }
}
