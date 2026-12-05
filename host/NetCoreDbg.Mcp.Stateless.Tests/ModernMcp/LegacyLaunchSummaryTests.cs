using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>
/// Pure checks for the legacy launch/restart metadata. Nothing here launches an adapter, a
/// debuggee or a GUI: only temporary project files and the production assembly are touched.
/// </summary>
public sealed class LegacyLaunchSummaryTests
{
    private static readonly Type SummaryType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyLaunchSummary", throwOnError: true)!;
    private static readonly Type MetadataType = SummaryType.Assembly
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.DapLaunchProfileMetadata", throwOnError: true)!;
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;

    private static string? Detect(string program) =>
        (string?)SummaryType.GetMethod("DetectAppType", Static)!.Invoke(null, [program]);

    private static string? StartMessage(string? appType) =>
        (string?)SummaryType.GetMethod("StartMessage", Static)!.Invoke(null, [appType]);

    private static string RestartMessage(string? appType) =>
        (string)SummaryType.GetMethod("RestartMessage", Static)!.Invoke(null, [appType])!;

    private static string? ShimMismatch(int? target, int? shim) =>
        (string?)SummaryType.GetMethod("DescribeShimMismatch", Static)!.Invoke(null, [target, shim]);

    private static object Metadata(string source, string? profile, string? path, string[] names) =>
        Activator.CreateInstance(MetadataType, source, profile, path, names, names.Length)!;

    private static JsonObject LaunchData(string program, string? appType, string? warning, object? metadata) =>
        (JsonObject)SummaryType.GetMethod("BuildLaunchData", Static)!
            .Invoke(null, [program, appType, warning, metadata])!;

    private static JsonObject RestartData(string program, string? appType, string? warning) =>
        (JsonObject)SummaryType.GetMethod("BuildRestartData", Static)!.Invoke(null, [program, appType, warning])!;

    [Fact]
    public async Task DetectAppType_ReadsOnlyTheProgramOwnRuntimeFiles()
    {
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var program = Path.Combine(scratch, "MyApp.dll");
            File.WriteAllBytes(program, []);

            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"), """
                {"runtimeOptions":{"framework":{"name":"Microsoft.WindowsDesktop.App","version":"8.0.0"}}}
                """);
            Assert.Equal("gui", Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"), """
                {"runtimeOptions":{"frameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.0"},{"name":"Microsoft.AspNetCore.App","version":"8.0.0"}]}}
                """);
            Assert.Equal("console", Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"), """
                {"runtimeOptions":{"frameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.0"},{"name":"Microsoft.WindowsDesktop.App","version":"8.0.0"}]}}
                """);
            Assert.Equal("gui", Detect(program));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DetectAppType_FallsBackToAvaloniaDesktopInDepsAndKeepsConsoleOtherwise()
    {
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var program = Path.Combine(scratch, "MyApp.dll");
            File.WriteAllBytes(program, []);
            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"),
                """{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}""");

            Assert.Equal("console", Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.deps.json"), """
                {"targets":{"net8.0":{"Avalonia.Desktop/11.0.0":{"dependencies":{"Avalonia":"11.0.0"}}}}}
                """);
            Assert.Equal("gui", Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.deps.json"),
                """{"targets":{"net8.0":{"Humanizer.Core/2.0.0":{}}}}""");
            Assert.Equal("console", Detect(program));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DetectAppType_UnknownWhenNeitherRuntimeFileIsUsable()
    {
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var program = Path.Combine(scratch, "MyApp.dll");
            File.WriteAllBytes(program, []);
            Assert.Null(Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"), "{malformed");
            Assert.Null(Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"), "[]");
            Assert.Null(Detect(program));

            File.WriteAllText(Path.Combine(scratch, "MyApp.runtimeconfig.json"), """{"runtimeOptions":"nope"}""");
            Assert.Null(Detect(program));

            Assert.Null(Detect(Path.Combine(scratch, "absent", "MyApp.dll")));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task BuildLaunchData_ReportsAppTypeAndOnlyRedactedProfileMetadata()
    {
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var program = Path.Combine(scratch, "MyApp.dll");
            var profilePath = Path.Combine(scratch, ".netcoredbg-mcp.launch.json");
            var metadata = Metadata("project-launch-profile", "install", profilePath,
                ["NCD_INSTALL_PROFILE", "NCD_SECRET_TOKEN"]);

            var data = LaunchData(program, "console", null, metadata);

            Assert.Equal(program, data["program"]!.GetValue<string>());
            Assert.True(data["success"]!.GetValue<bool>());
            Assert.Equal("console", data["app_type"]!.GetValue<string>());
            Assert.Null(data["warning"]);
            var environment = Assert.IsType<JsonObject>(data["launch_environment"]);
            Assert.Equal(new[] { "applied_count", "path", "profile", "source", "variable_names" },
                environment.Select(static pair => pair.Key).Order(StringComparer.Ordinal));
            Assert.Equal("project-launch-profile", environment["source"]!.GetValue<string>());
            Assert.Equal("install", environment["profile"]!.GetValue<string>());
            Assert.Equal(profilePath, environment["path"]!.GetValue<string>());
            Assert.Equal(2, environment["applied_count"]!.GetValue<int>());
            Assert.Equal(["NCD_INSTALL_PROFILE", "NCD_SECRET_TOKEN"],
                Assert.IsType<JsonArray>(environment["variable_names"]).Select(static item => item!.GetValue<string>()));

            var serialized = data.ToJsonString();
            Assert.DoesNotContain("ncd037-from-profile", serialized, StringComparison.Ordinal);
            Assert.DoesNotContain("=", Assert.IsType<JsonArray>(environment["variable_names"]).ToJsonString(), StringComparison.Ordinal);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public void BuildLaunchData_OmitsLaunchEnvironmentWithoutResolvedMetadataAndKeepsObservedWarning()
    {
        var launch = LaunchData("MyApp.dll", null, "dbgshim.dll version mismatch: dbgshim is v9.x but target is .NET 8.", null);
        Assert.False(launch.ContainsKey("launch_environment"));
        Assert.True(launch.ContainsKey("app_type"));
        Assert.Null(launch["app_type"]);
        Assert.Equal("dbgshim.dll version mismatch: dbgshim is v9.x but target is .NET 8.",
            launch["warning"]!.GetValue<string>());

        var toolArgument = LaunchData("MyApp.dll", "gui", null, Metadata("tool-argument", null, null, ["ONLY"]));
        var environment = Assert.IsType<JsonObject>(toolArgument["launch_environment"]);
        Assert.Equal("tool-argument", environment["source"]!.GetValue<string>());
        Assert.Null(environment["profile"]);
        Assert.Null(environment["path"]);
        Assert.Equal(1, environment["applied_count"]!.GetValue<int>());
    }

    [Fact]
    public void RestartData_ReportsAppTypeWithoutLaunchEnvironment()
    {
        var restart = RestartData("MyApp.dll", "console", null);
        Assert.Equal(new[] { "app_type", "program", "success" },
            restart.Select(static pair => pair.Key).Order(StringComparer.Ordinal));
        Assert.Equal("console", restart["app_type"]!.GetValue<string>());
        Assert.False(restart.ContainsKey("launch_environment"));

        var missing = RestartData("MyApp.dll", null, null);
        Assert.True(missing.ContainsKey("app_type"));
        Assert.Null(missing["app_type"]);
    }

    [Fact]
    public void Messages_KeepReleasedStartAndRestartGuidance()
    {
        Assert.Null(StartMessage("console"));
        Assert.Null(StartMessage(null));
        Assert.Equal("GUI application detected. Let the window fully load before setting breakpoints.",
            StartMessage("gui"));

        Assert.Equal("Debug session restarted.", RestartMessage("console"));
        Assert.Equal("Debug session restarted.", RestartMessage(null));
        Assert.Equal("Debug session restarted. GUI app detected — wait for window before setting breakpoints.",
            RestartMessage("gui"));
    }

    [Fact]
    public void DescribeShimMismatch_OnlyNamesAnObservedMajorDifference()
    {
        Assert.Null(ShimMismatch(8, 8));
        Assert.Null(ShimMismatch(8, null));
        Assert.Null(ShimMismatch(null, 9));
        var warning = Assert.IsType<string>(ShimMismatch(8, 9));
        Assert.Contains("dbgshim is v9.x", warning, StringComparison.Ordinal);
        Assert.Contains(".NET 8", warning, StringComparison.Ordinal);
        Assert.Contains("E_NOINTERFACE", warning, StringComparison.Ordinal);
        Assert.DoesNotContain("Program Files", warning, StringComparison.Ordinal);
        Assert.DoesNotContain("Copy dbgshim", warning, StringComparison.Ordinal);
    }
}
