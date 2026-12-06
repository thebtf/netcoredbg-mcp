using System.Reflection;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>
/// The launch progress contract the released server implements
/// (src/netcoredbg_mcp/session/manager.py, _launch_locked): which phase reports which
/// percentage and message, and that a restart reports only its own two updates.
/// </summary>
[Collection(NetCoreDbgSessionProcessCollection.Name)]
[Trait("Coverage", "Exclude")]
public sealed class LegacyLaunchProgressTests
{
    private static readonly Type ProgressType = LoadHost().GetType(
        "NetCoreDbg.Mcp.Stateless.LegacyLaunchProgress", throwOnError: true)!;
    private static readonly Type StageType = LoadHost().GetType(
        "NetCoreDbg.Mcp.Stateless.LegacyLaunchStage", throwOnError: true)!;
    private static readonly Type ModeType = LoadHost().GetType(
        "NetCoreDbg.Mcp.Stateless.LegacyLaunchMode", throwOnError: true)!;
    private const BindingFlags StaticPrivate = BindingFlags.Static | BindingFlags.NonPublic | BindingFlags.Public;

    [Fact]
    public void Start_ReportsEveryReachedPhaseWithItsReleasedPercentageAndMessage()
    {
        Assert.Equal(
            [
                (0f, "Building project..."),
                (50f, "Build complete, starting debugger..."),
                (0f, "Starting debugger..."),
                (60f, "Initializing debug adapter..."),
                (70f, "Setting breakpoints..."),
                (80f, "Launching program..."),
                (100f, "Debug session started"),
            ],
            Stages().Select(stage => Describe("Start", stage)).ToArray());
    }

    [Fact]
    public void Start_ReportsCompletionLastAndNothingElseAtOneHundred()
    {
        var completed = Stages().Where(stage => Describe("Start", stage).Progress == 100f).ToArray();
        Assert.Equal(["SessionStarted"], completed);
    }

    [Fact]
    public void Restart_ReportsOnlyItsOwnFinalUpdate()
    {
        Assert.Equal(["SessionStarted"], Stages().Where(stage => Reports("Restart", stage)).ToArray());
        Assert.Equal((100f, "Debug session restarted"), Describe("Restart", "SessionStarted"));
    }

    [Fact]
    public void Restart_AnnouncementNamesWhetherItRebuilds()
    {
        var message = ProgressType.GetMethod("RestartStartingMessage", StaticPrivate)!;
        Assert.Equal("Rebuilding and restarting...", message.Invoke(null, [true]));
        Assert.Equal("Restarting without rebuild...", message.Invoke(null, [false]));
    }

    private static Assembly LoadHost() => Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));

    private static string[] Stages() => Enum.GetNames(StageType);

    private static bool Reports(string mode, string stage)
    {
        var started = new object?[] { Enum.Parse(ModeType, mode), Enum.Parse(StageType, stage), null };
        return Assert.IsType<bool>(ProgressType.GetMethod("TryDescribe", StaticPrivate)!.Invoke(null, started));
    }

    private static (float Progress, string Message) Describe(string mode, string stage)
    {
        var started = new object?[] { Enum.Parse(ModeType, mode), Enum.Parse(StageType, stage), null };
        Assert.True(Assert.IsType<bool>(ProgressType.GetMethod("TryDescribe", StaticPrivate)!.Invoke(null, started)));
        var update = started[2];
        Assert.NotNull(update);
        var updateType = update!.GetType();
        return ((float)updateType.GetProperty("Progress")!.GetValue(update)!,
            (string)updateType.GetProperty("Message")!.GetValue(update)!);
    }
}
