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

    private static (string? AppType, string? Warning) ReadMetadata(string program, string? debugger = null) =>
        ((string?, string?))SummaryType.GetMethod("ReadMetadata", Static)!
            .Invoke(null, [program, debugger, CancellationToken.None])!;

    private static string? Detect(string program) => ReadMetadata(program).AppType;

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
    public void ReadBounded_FileGrowthCannotRaiseTheReadBudget()
    {
        using var stream = new GrowingMetadataStream();
        var read = SummaryType.GetMethod("ReadBounded", Static)!;
        var failure = Assert.Throws<TargetInvocationException>(() => read.Invoke(null, [stream]));
        Assert.IsType<IOException>(failure.InnerException);
        Assert.Equal(2, stream.RequestedBytes);
    }

    private sealed class GrowingMetadataStream() : MemoryStream("{}"u8.ToArray())
    {
        private bool _lengthSampled;
        public int RequestedBytes { get; private set; }

        public override long Length
        {
            get
            {
                if (_lengthSampled) return 16 * 1024 * 1024 + 1;
                _lengthSampled = true;
                return base.Length;
            }
        }

        public override int Read(Span<byte> buffer)
        {
            RequestedBytes += buffer.Length;
            return base.Read(buffer);
        }
    }

    [Theory]
    [InlineData(".runtimeconfig.json", """{"runtimeOptions":{"framework":{"name":"Microsoft.WindowsDesktop.App"}}}""")]
    [InlineData(".deps.json", """{"targets":{"net8.0":{"Avalonia.Desktop/11.0.0":{}}}}""")]
    public async Task ReadMetadata_RejectsUsableJsonPastTheFileBound(string suffix, string json)
    {
        const int maximumBytes = 16 * 1024 * 1024;
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var program = Path.Combine(scratch, "MyApp.dll");
            var path = Path.Combine(scratch, "MyApp" + suffix);
            var prefix = System.Text.Encoding.UTF8.GetBytes(json);
            var padding = new byte[4096];
            Array.Fill(padding, (byte)' ');
            using (var file = File.Create(path))
            {
                file.Write(prefix);
                for (var remaining = maximumBytes - prefix.Length; remaining > 0; remaining -= padding.Length)
                    file.Write(padding, 0, Math.Min(remaining, padding.Length));
            }
            Assert.Equal("gui", Detect(program));
            using (var file = File.Open(path, FileMode.Append)) file.WriteByte((byte)' ');
            Assert.Null(Detect(program));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ReadMetadata_ReportsOnlyABoundedSelectedWindowsShim(bool bom)
    {
        if (!OperatingSystem.IsWindows()) return;

        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var program = Path.Combine(scratch, "MyApp.dll");
            var debugger = Path.Combine(scratch, "netcoredbg.exe");
            var shim = Path.Combine(scratch, "dbgshim.dll");
            File.Copy(typeof(System.Text.Json.JsonDocument).Assembly.Location, shim);
            var shimMajor = System.Diagnostics.FileVersionInfo.GetVersionInfo(shim).FileMajorPart;
            Assert.True(shimMajor > 0);
            await File.WriteAllTextAsync(Path.ChangeExtension(program, ".runtimeconfig.json"),
                $$$"""
                {"runtimeOptions":{"frameworks":[{"name":"Microsoft.WindowsDesktop.App","version":"{{{shimMajor}}}.0.0"},
                {"name":"Microsoft.NETCore.App","version":"{{{shimMajor + 1}}}.0.0"}]}}
                """, new System.Text.UTF8Encoding(bom));

            var metadata = ReadMetadata(program, debugger);
            var expectedAppType = bom ? null : "gui";
            Assert.Equal(expectedAppType, metadata.AppType);
            Assert.Contains($"dbgshim is v{shimMajor}.x but target is .NET {shimMajor + 1}", metadata.Warning);
            using (var file = File.OpenWrite(shim)) file.SetLength(16 * 1024 * 1024 + 1);
            Assert.Equal((expectedAppType, (string?)null), ReadMetadata(program, debugger));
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
