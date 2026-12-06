using System.Reflection;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>
/// The two public projections that lifecycle run 47140543404-1 showed were wrong, judged
/// against the released wheel's definitions and that run's own evidence. Nothing here starts
/// a debugger, a debuggee, an adapter or a window: only two pure static functions are called.
/// </summary>
public sealed class LegacyPublicProjectionTests
{
    private static readonly Type ProgramType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.Program", throwOnError: true)!;

    private static readonly Type RegistryType = ProgramType.GetNestedType("DebugSessionRegistry", BindingFlags.NonPublic)
        ?? throw new InvalidOperationException("DebugSessionRegistry is absent.");

    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;

    private static bool? Aliveness(string state, int? pid) =>
        (bool?)RegistryType.GetMethod("LegacyAliveness", Static)!.Invoke(null, [state, pid]);

    private static (string State, string? Reason, int? ThreadId, int? ExitCode, string Message) TimedOut(
        string observedState, string? observedReason, int? observedThreadId, int? observedExitCode)
    {
        var projected = RegistryType.GetMethod("ProjectLegacyTimedOutExecution", Static)!
            .Invoke(null, [observedState, observedReason, observedThreadId, observedExitCode])!;
        var type = projected.GetType();
        return (
            (string)type.GetField("Item1")!.GetValue(projected)!,
            (string?)type.GetField("Item2")!.GetValue(projected),
            (int?)type.GetField("Item3")!.GetValue(projected),
            (int?)type.GetField("Item4")!.GetValue(projected),
            (string)type.GetField("Item5")!.GetValue(projected)!);
    }

    [Theory]
    // Run 47140543404-1: a live session at an entry stop and while running, on both OSes,
    // holds a debuggee PID. The public field must say so; it previously said null.
    [InlineData("running", 2824, true)]
    [InlineData("running", 3040, true)]
    [InlineData("stopped", 2824, true)]
    [InlineData("configured", 2824, true)]
    [InlineData("initializing", null, false)]
    // Idle and terminated sessions are dead, and only a genuinely unknown outcome is null.
    [InlineData("idle", null, false)]
    [InlineData("terminated", 2824, false)]
    public void AlivenessFollowsTheReleasedWheel(string state, int? pid, bool expected)
    {
        Assert.Equal(expected, Aliveness(state, pid));
    }

    [Fact]
    public void AnUnknownOutcomeIsTheOnlyNullAliveness()
    {
        Assert.Null(Aliveness("unknown", 2824));
        Assert.Null(Aliveness("unknown", null));
    }

    [Fact]
    public void ATimedOutContinueReportsTheProgramStillRunningWithoutTheStaleThread()
    {
        // The wait returned without a stop while the program kept executing.
        var projected = TimedOut("running", null, null, null);

        Assert.Equal("running", projected.State);
        Assert.Null(projected.ThreadId);
        Assert.Null(projected.Reason);
        Assert.False(string.IsNullOrWhiteSpace(projected.Message));
        Assert.Contains("still running", projected.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void ATimedOutContinueKeepsAStopItDidObserve()
    {
        var projected = TimedOut("stopped", "breakpoint", 1, null);

        Assert.Equal("stopped", projected.State);
        Assert.Equal("breakpoint", projected.Reason);
        Assert.Equal(1, projected.ThreadId);
    }

    [Fact]
    public void ATimedOutContinueReportsTerminalExitCode()
    {
        var projected = TimedOut("terminated", null, null, 3);

        Assert.Equal("terminated", projected.State);
        Assert.Equal(3, projected.ExitCode);
        Assert.Null(projected.ThreadId);
    }

    [Fact]
    public void ATimedOutContinueIsUnknownOnlyWhenTheSessionIs()
    {
        var projected = TimedOut("unknown", null, null, null);

        Assert.Equal("unknown", projected.State);
        Assert.Null(projected.ThreadId);
        Assert.Contains("unknown", projected.Message, StringComparison.OrdinalIgnoreCase);
    }

    [Fact]
    public void ATimedOutContinueOffersPausingTheProgramItLeftRunning()
    {
        // The archived native reply offered only reads and a stop, so a caller could not pause
        // the console the reply had just said was running. LegacyActions("running") must offer
        // pause_execution, and the timed-out reply must project that state.
        var state = TimedOut("running", null, null, null).State;
        var actions = (string[])RegistryType.GetMethod("LegacyActions", Static)!.Invoke(null, [state])!;

        Assert.Contains("pause_execution", actions);
        Assert.Contains("get_debug_state", actions);
    }

    [Fact]
    public void NoBranchEverReportsANullState()
    {
        foreach (var state in new[] { "running", "stopped", "terminated", "unknown", "initializing" })
        {
            var projected = TimedOut(state, "entry", 7, null);
            Assert.Contains(projected.State, new[] { "running", "stopped", "terminated", "unknown" });
            Assert.False(string.IsNullOrWhiteSpace(projected.Message), $"{state} has no message");
        }
    }
}
