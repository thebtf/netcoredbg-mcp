using System.Reflection;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>
/// Launch target resolution and the compatibility verdict tree. Nothing here opens a
/// debugger, a debuggee or a window.
/// </summary>
public sealed class LegacyLaunchCompatibilityTests
{
    private static readonly Type CompatibilityType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyLaunchCompatibility", throwOnError: true)!;

    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private const string SelfContained = """{"runtimeOptions":{"includedFrameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.34"},{"name":"Microsoft.WindowsDesktop.App","version":"8.0.34"}]}}""";

    [Theory]
    [InlineData(".exe", true, SelfContained, ".exe")]
    [InlineData(".dll", true, SelfContained, ".dll")]
    [InlineData(".exe", true, """{"runtimeOptions":{"framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}""", ".dll")]
    [InlineData(".exe", true, null, ".exe")]
    [InlineData(".exe", true, "{}", ".dll")]
    [InlineData(".exe", true, "{", ".dll")]
    [InlineData(".exe", true, """{"runtimeOptions":{"includedFrameworks":{"name":"Microsoft.NETCore.App","version":"8.0.34"}}}""", ".dll")]
    [InlineData(".exe", true, """{"runtimeOptions":{"IncludedFrameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.34"}]}}""", ".dll")]
    [InlineData(".exe", true, """{"runtimeOptions":{"includedFrameworks":[{"name":"Microsoft.WindowsDesktop.App","version":"8.0.34"}]}}""", ".dll")]
    [InlineData(".exe", true, """{"runtimeOptions":{"frameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.34"}],"includedFrameworks":[{"name":"Microsoft.NETCore.App","version":"8.0.34"}]}}""", ".dll")]
    [InlineData(".exe", false, SelfContained, ".dll")]
    public void WindowsLaunchTarget_ResolvesToDeploymentEntryPoint(string requestedExtension, bool useAppHost,
        string? config, string expectedExtension)
    {
        if (!OperatingSystem.IsWindows()) return;
        var scratch = Directory.CreateTempSubdirectory("ncd-launch-target-");
        try
        {
            var builtDll = CompatibilityType.Assembly.Location;
            var dll = Path.Combine(scratch.FullName, Path.GetFileName(builtDll));
            File.Copy(builtDll, dll);
            File.Copy(useAppHost ? Path.ChangeExtension(builtDll, ".exe") : builtDll, Path.ChangeExtension(dll, ".exe"));
            if (config is not null)
                File.WriteAllText(Path.ChangeExtension(dll, ".runtimeconfig.json"), config);

            var program = Path.ChangeExtension(dll, requestedExtension);
            var resolved = CompatibilityType.GetMethod("ResolveProgram", Static)!.Invoke(null, [scratch.FullName, program, false]);

            Assert.Equal(Path.ChangeExtension(dll, expectedExtension), resolved);
        }
        finally { scratch.Delete(recursive: true); }
    }

    private static readonly MethodInfo DecideMethod = CompatibilityType
        .GetMethod("Decide", Static)
        ?? throw new InvalidOperationException("LegacyLaunchCompatibility.Decide is absent.");

    private static (string Verdict, bool? Compatible, string? Warning) Decide(
        string targetStatus, int? targetMajor, string activeStatus, int? activeMajor,
        string candidateStatus, bool selected)
    {
        var decision = DecideMethod.Invoke(null,
            [targetStatus, targetMajor, activeStatus, activeMajor, candidateStatus, selected])!;
        return (
            (string)decision.GetType().GetField("Item1")!.GetValue(decision)!,
            (bool?)decision.GetType().GetField("Item2")!.GetValue(decision),
            (string?)decision.GetType().GetField("Item3")!.GetValue(decision));
    }

    [Fact]
    public void AProvenVersionMismatchWithoutACachedCandidateBlocks()
    {
        // The Windows profile of run 47115760563-1: target 8, active shim 9.0.13.11903, no
        // cache entry. No peer can run .NET 8 on a 9.x shim, so the verdict must not be a
        // shrug: the released tree reports blocked_no_matching_shim and so must this one.
        var (verdict, compatible, warning) = Decide("known", 8, "known", 9, "missing", false);

        Assert.Equal("blocked_no_matching_shim", verdict);
        Assert.False(compatible);
        Assert.Equal("No cached dbgshim matches the target runtime; start_debug remains fail-open.", warning);
    }

    [Fact]
    public void AnUnreadableActiveShimStaysUnknown()
    {
        // The Linux profile: version detection is unsupported off Windows, so nothing follows.
        var (verdict, compatible, warning) = Decide("known", 8, "unsupported_platform", null, "missing", false);

        Assert.Equal("unknown", verdict);
        Assert.Null(compatible);
        Assert.Equal("Active dbgshim version is unavailable; compatibility cannot be determined.", warning);
    }

    [Fact]
    public void ASelectedCandidateForAnotherMajorIsNotAPromisedSwap()
    {
        // This peer never replaces the shared debugger copy, so it may not report the wheel's
        // compatible_after_swap: the verdict stays unknown and the warning says why.
        var (verdict, compatible, warning) = Decide("known", 8, "known", 9, "known", true);

        Assert.Equal("unknown", verdict);
        Assert.Null(compatible);
        Assert.NotNull(warning);
        Assert.Contains("cached dbgshim matches the target major", warning, StringComparison.Ordinal);
        Assert.Contains("does not replace the shared debugger copy", warning, StringComparison.Ordinal);
    }

    [Fact]
    public void ASelectedMalformedCandidateIsUnknownBeforeTheActiveShimIsRead()
    {
        var (verdict, compatible, warning) = Decide("known", 8, "known", 8, "unreadable", true);

        Assert.Equal("unknown", verdict);
        Assert.Null(compatible);
        Assert.Equal("The selected cached dbgshim version is malformed; compatibility cannot be determined.", warning);
    }

    [Fact]
    public void AnUnavailableTargetIsUnknownEvenWhenTheShimsAgree()
    {
        var (verdict, compatible, _) = Decide("missing", null, "known", 8, "known", true);

        Assert.Equal("unknown", verdict);
        Assert.Null(compatible);
    }

    [Fact]
    public void MatchingMajorsWithoutACandidateAreAHeuristicCompatible()
    {
        var (verdict, compatible, warning) = Decide("known", 8, "known", 8, "missing", false);

        Assert.Equal("compatible", verdict);
        Assert.True(compatible);
        Assert.Contains("heuristic", warning, StringComparison.Ordinal);
    }

    [Fact]
    public void AnUnreadableCacheWithoutASelectionStaysUnknown()
    {
        var (verdict, compatible, warning) = Decide("known", 8, "known", 9, "unreadable", false);

        Assert.Equal("unknown", verdict);
        Assert.Null(compatible);
        Assert.Equal("The dbgshim cache could not be read; compatibility cannot be determined.", warning);
    }

    [Fact]
    public void EveryBranchExplainsAnInconclusiveVerdict()
    {
        string[] statuses = ["known", "missing", "malformed", "unreadable", "unsupported_platform"];
        string[] candidates = ["known", "missing", "malformed", "unreadable", "not_attempted"];
        foreach (var target in statuses)
            foreach (var active in statuses)
                foreach (var candidate in candidates)
                    foreach (var selected in new[] { false, true })
                    {
                        var (verdict, _, warning) = Decide(target, target == "known" ? 8 : null, active,
                            active == "known" ? 9 : null, candidate, selected);
                        Assert.Contains(verdict, new[] { "compatible", "compatible_after_swap", "blocked_no_matching_shim", "unknown" });
                        if (verdict != "compatible")
                            Assert.False(string.IsNullOrWhiteSpace(warning), $"{target}/{active}/{candidate}/{selected} has no warning");
                    }
    }
}
