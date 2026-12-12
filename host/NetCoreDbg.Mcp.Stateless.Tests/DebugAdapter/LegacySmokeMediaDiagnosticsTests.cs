using System.Linq.Expressions;
using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacySmokeMediaDiagnosticsTests
{
    private const BindingFlags Methods = BindingFlags.Static | BindingFlags.NonPublic;
    private const string Engine = "private-engine-397";
    private const string Instance = "private-instance-126";
    private const string WrongInstance = "private-wrong-instance-603";
    private static readonly Type Diagnostics = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeAppDiagnostics", throwOnError: true)!;

    [Fact]
    public async Task WaitsForAtomicReplacementWithSameTimestampAndRejectsReuse()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            string path = Path.Combine(root, $"{Engine}.json");
            var probe = Probe(path, "wait_json", timeout: 2000);
            probe["wait_json"]!["condition"] = new JsonObject
            {
                ["jsonpath"] = "$.correlation.media_instance_id", ["expected"] = Instance,
            };
            Publish(path);
            object? boundary = Prepare(probe, root);
            var progress = new List<JsonObject>();
            var samples = new List<(JsonObject? Raw, bool Admitted)>();
            var result = await Observe(probe, root, boundary, (_, metadata) =>
            {
                progress.Add(metadata);
                if (progress.Count == 1) Publish(path, WrongInstance);
                if ((bool?)metadata["condition"]?["matched"] == false) Publish(path);
            }, (raw, admitted) => samples.Add((raw, admitted)));

            Assert.Equal("PASS", (string?)result["status"]);
            Assert.True((bool?)result["value"]?["wait_json"]?["observed_after_action"]);
            Assert.True((bool?)result["value"]?["wait_json"]?["condition"]?["matched"]);
            var sample = Assert.Single(samples);
            Assert.True(sample.Admitted);
            Assert.Equal(Engine, (string?)sample.Raw?["media_engine_id"]);
            Assert.Equal(Instance, (string?)sample.Raw?["media_instance_id"]);
            Assert.Contains(progress, metadata => (bool?)metadata["condition"]?["matched"] == false);
            Assert.All(progress, AssertPublic);
            AssertPublic(result);

            probe["wait_json"]!["timeout_ms"] = 0;
            var reused = await Observe(probe, root, Prepare(probe, root), null, Refused);
            Assert.Equal("BLOCKED", (string?)reused["status"]);
            Assert.False((bool?)reused["value"]?["wait_json"]?["observed_after_action"]);
            AssertPublic(reused);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    [Fact]
    public async Task PollIgnoresUnchangedNewerCandidateAndAdmitsNewFile()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            string newer = Path.Combine(root, "newer-startup.json");
            Publish(newer);
            File.SetLastWriteTimeUtc(newer, DateTime.UnixEpoch.AddYears(50));
            var probe = Probe(root, "poll");
            var boundary = Prepare(probe, root);
            Publish(Path.Combine(root, "action.json"));
            var result = await Observe(probe, root, boundary, null, (raw, admitted) =>
            {
                Assert.True(admitted);
                Assert.Equal(Instance, (string?)raw?["media_instance_id"]);
            });
            Assert.Equal("PASS", (string?)result["status"]);
            AssertPublic(result);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    [Fact]
    public async Task FirstPublicationMayCreateParentsInsideTheOriginalDirectory()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            var folder = Path.Combine(root, "events", "app");
            var path = Path.Combine(folder, "report.json");
            var probe = Probe(path, "wait_json");
            var boundary = Prepare(probe, root);
            Assert.NotNull(boundary);
            Directory.CreateDirectory(folder);
            Publish(path);
            var result = await Observe(probe, root, boundary, null, (raw, admitted) =>
            {
                Assert.True(admitted);
                Assert.Equal(Instance, (string?)raw?["media_instance_id"]);
            });
            Assert.True((bool?)result["value"]?["wait_json"]?["observed_after_action"]);
            AssertPublic(result);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    [Fact]
    public async Task RejectsDifferentDirectoryAtSamePathAndMissingBoundary()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            string directory = Directory.CreateDirectory(Path.Combine(root, "retained")).FullName;
            var probe = Probe(Path.Combine(directory, "report.json"), "wait_json");
            object? boundary = Prepare(probe, root);
            Assert.NotNull(boundary);
            Directory.Move(directory, Path.Combine(root, "original"));
            Directory.CreateDirectory(directory);
            Publish(Path.Combine(directory, "report.json"));

            var swapped = await Observe(probe, root, boundary, null, Refused);
            Assert.Equal("BLOCKED", (string?)swapped["status"]);
            AssertPublic(swapped);
            var unbounded = await Observe(probe, root, null, null, Refused);
            Assert.Equal("BLOCKED", (string?)unbounded["status"]);
            AssertPublic(unbounded);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    [Fact]
    public async Task DeclaredLaunchWithoutBaselineAdmitsOnlyThePostActionPublication()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            string path = Path.Combine(root, "declared.json");
            var contract = new JsonObject { ["evidence"] = new JsonObject { ["path"] = path, ["directory"] = root } };
            var probe = (JsonObject)Diagnostics.GetMethod("BindDeclaredLaunch", Methods)!
                .Invoke(null, [Probe(null, "wait_json"), contract])!;
            Publish(path, WrongInstance);
            var boundary = Prepare(probe, root);
            var stale = await Observe(probe, root, boundary, null, Refused);
            Assert.Equal("BLOCKED", (string?)stale["status"]);

            Publish(path);
            var fresh = await Observe(probe, root, boundary, null, (raw, admitted) =>
            {
                Assert.True(admitted);
                Assert.Equal(Instance, (string?)raw?["media_instance_id"]);
            });
            Assert.Equal("PASS", (string?)fresh["status"]);
            Assert.True((bool?)fresh["value"]?["wait_json"]?["observed_after_action"]);
            AssertPublic(fresh);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    [Fact]
    public async Task BeforeActionCanReadStartupButNeverSubmitItAsAFreshSample()
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            string path = Path.Combine(root, "startup.json");
            Publish(path);
            var before = Diagnostics.GetNestedType("MediaBoundary", BindingFlags.NonPublic)!
                .GetProperty("BeforeAction", Methods)!.GetValue(null);
            var result = await Observe(Probe(path, "wait_json"), root, before, null, (raw, admitted) =>
            {
                Assert.False(admitted);
                Assert.Equal(Instance, (string?)raw?["media_instance_id"]);
            });
            Assert.Equal("PASS", (string?)result["status"]);
            Assert.True((bool?)result["value"]?["wait_json"]?["observed"]);
            Assert.False((bool?)result["value"]?["wait_json"]?["observed_after_action"]);
            AssertPublic(result);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    [Fact]
    public async Task InlineClaimsCannotSupplyAnIdentity()
    {
        var probe = Probe(null, "wait_json");
        probe["correlation"] = Claims();
        probe["observations"]!.AsArray().Add(new JsonObject { ["media_instance_id"] = Instance });
        var result = await Observe(probe, null, null, null, Refused);
        Assert.Equal("PASS", (string?)result["status"]);
        AssertPublic(result);
    }

    private static void Refused(JsonObject? raw, bool admitted)
    {
        Assert.False(admitted);
        Assert.Null(raw);
    }

    [Theory]
    [InlineData(341, true)]
    [InlineData(342, false)]
    [InlineData(null, false)]
    public async Task OriginalProcessClaimCannotBeOverriddenByThePlan(int? publisher, bool expected)
    {
        if (!OperatingSystem.IsWindows() && !OperatingSystem.IsLinux()) return;
        string root = ModernMcpScratchDirectory.Create();
        try
        {
            string path = Path.Combine(root, "publication.json");
            var probe = Probe(path, "wait_json");
            probe["app"]!["expected_process_id"] = 341;
            var boundary = Prepare(probe, root);
            Publish(path, publisher: publisher);
            var observed = new JsonObject { ["status"] = "PASS", ["process"] = new JsonObject { ["process_id"] = 341 } };
            var observe = Diagnostics.GetMethod("ObserveAsync", Methods)!;
            var signature = observe.GetParameters()[2].ParameterType;
            var args = signature.GetMethod("Invoke")!.GetParameters().Select(parameter => Expression.Parameter(parameter.ParameterType)).ToArray();
            var freshness = Expression.Lambda(signature, Expression.Constant(Task.FromResult(observed)), args).Compile();
            var samples = new List<bool>();
            Action<JsonObject?, bool> sample = (_, admitted) => samples.Add(admitted);
            var output = await (Task<JsonObject>)observe.Invoke(null, [probe, root, freshness, CancellationToken.None, null, null, boundary, sample])!;
            Assert.Equal(expected, Assert.Single(samples));
            Assert.Equal("PASS", (string?)output["status"]);
            AssertPublic(output);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(root); }
    }

    private static void AssertPublic(JsonObject result)
    {
        string text = result.ToJsonString();
        Assert.DoesNotContain(Engine, text);
        Assert.DoesNotContain(Instance, text);
        Assert.DoesNotContain(WrongInstance, text);
        Assert.DoesNotContain("media_engine_id", text);
        Assert.DoesNotContain("media_instance_id", text);
    }

    private static object? Prepare(JsonObject probe, string root) => Diagnostics.GetMethod("PrepareMediaBoundary", Methods)!
        .Invoke(null, [probe, root, null, CancellationToken.None]);

    private static Task<JsonObject> Observe(JsonObject probe, string? root, object? boundary, Action<string, JsonObject>? progress,
        Action<JsonObject?, bool> observe) => (Task<JsonObject>)Diagnostics.GetMethod("ObserveAsync", Methods)!
        .Invoke(null, [probe, root, null, CancellationToken.None, null, progress, boundary, observe])!;

    private static JsonObject Probe(string? path, string field, int timeout = 0)
    {
        var probe = JsonNode.Parse("""
            {"kind":"app_diagnostics","schema":"netcoredbg.runtime_smoke.diagnostics.v1",
             "app":{"name":"headless"},"status":"PASS","observations":[],"redaction":{"omit_fields":[]},
             "limits":{"max_text_length":240,"max_list_items":8,"max_json_bytes":32768}}
            """)!.AsObject();
        if (path is not null) probe[field] = new JsonObject { ["path"] = path, ["timeout_ms"] = timeout, ["poll_interval_ms"] = 5 };
        return probe;
    }

    private static JsonObject Claims(string instance = Instance) => new()
    {
        ["schema"] = "netcoredbg.runtime_smoke.correlation.v1",
        ["media_engine_id"] = Engine,
        ["media_instance_id"] = instance,
    };

    private static void Publish(string path, string instance = Instance, int? publisher = null)
    {
        string temporary = path + ".tmp";
        var payload = new JsonObject
        {
            ["correlation"] = Claims(instance),
            ["observations"] = new JsonArray(new JsonObject { ["status"] = "PASS", ["value"] = $"report {Engine} {instance}" }),
        };
        if (publisher is int id) payload["process"] = new JsonObject { ["process_id"] = id };
        File.WriteAllText(temporary, payload.ToJsonString());
        File.SetLastWriteTimeUtc(temporary, DateTime.UnixEpoch.AddYears(30));
        File.Move(temporary, path, overwrite: true);
    }
}
