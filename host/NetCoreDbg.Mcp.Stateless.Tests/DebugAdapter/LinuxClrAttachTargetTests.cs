using System.Diagnostics;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.InteropServices;
using System.Text;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LinuxClrAttachTargetTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
    private static readonly Type TargetType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxClrAttachTarget", throwOnError: true)!;

    [Fact]
    public void ProcessStat_ParenthesizedMultilineCommand_ReadsUnsignedStartTicks()
    {
        var stat = Call(TargetType.GetMethod("ParseProcessStat", Static)!, null,
            StatRow(41, "worker) z (\nlast)", 'S', "9223372036854775817", 4096, 4107), 41);

        Assert.Equal(9223372036854775817UL, Property<ulong>(stat, "StartTicks"));
    }

    [Theory]
    [InlineData(42, 'S', "1", 4096, 4096)]
    [InlineData(41, 'Z', "1", 4096, 4096)]
    [InlineData(41, 'X', "1", 4096, 4096)]
    [InlineData(41, 'S', "-1", 4096, 4096)]
    [InlineData(41, 'S', "0", 4096, 4096)]
    [InlineData(41, 'S', "1", 0, 0)]
    [InlineData(41, 'S', "1", 4107, 4096)]
    [InlineData(41, 'S', "1", 4096, 266240)]
    public void ProcessStat_WrongPidExitedOrUnavailableFields_Refuses(int pid, char state, string ticks,
        int environmentStart, int environmentEnd) =>
        Assert.Throws<IOException>(() => Call(TargetType.GetMethod("ParseProcessStat", Static)!, null,
            StatRow(pid, "worker)", state, ticks, environmentStart, environmentEnd), 41));

    [Theory]
    [InlineData("Uid:\t1200\t1200\t1200\t1200\n", true)]
    [InlineData("Uid:\t1\t1200\t1200\t1200\n", false)]
    [InlineData("Uid:\t1200\t1\t1200\t1200\n", false)]
    [InlineData("Uid:\t1200\t1200\t1\t1200\n", false)]
    [InlineData("Uid:\t1200\t1200\t1200\t1\n", false)]
    [InlineData("Uid:\t1200\t1200\t1200\n", false)]
    [InlineData("Uid:\t1200\t1200\t1200\t1200\t1200\n", false)]
    [InlineData("Uid:\t1200\t1200\t1200\t1200\nUid:\t1200\t1200\t1200\t1200\n", false)]
    [InlineData("Gid:\t1200\t1200\t1200\t1200\n", false)]
    public void Status_RequiresExactlyFourMatchingUids(string status, bool expected) =>
        Assert.Equal(expected, (bool)Call(TargetType.GetMethod("UidsMatch", Static)!, null, status, 1200u));

    [Theory]
    [InlineData("Pid:\t41\nNSpid:\t41\n", 41, true)]
    [InlineData("Pid:\t41\nNSpid:\t41\n", 42, false)]
    [InlineData("Pid:\t-1\nNSpid:\t-1\n", 41, false)]
    [InlineData("Pid:\t41\nNSpid:\t41\t63\n", 41, false)]
    [InlineData("Pid:\t41\nPid:\t41\nNSpid:\t41\n", 41, false)]
    [InlineData("Pid:\t41\n", 41, false)]
    public void LaunchReceipt_RequiresOneLivePidInTheBrokerNamespace(string receipt, int peer, bool expected)
    {
        var custody = TargetType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession+LinuxLaunchCustody", throwOnError: true)!;
        Assert.Equal(expected, (bool)Call(custody.GetMethod("MatchesPidfd", Static)!, null, receipt, peer));
    }

    [Theory]
    [InlineData("VmHWM:\t8 kB\nVmRSS:\t 2 kB\nRssAnon:\t1 kB\n", 2048UL)]
    [InlineData("VmRSS:\t0 kB\n", 0UL)]
    [InlineData("VmRSS:\t18014398509481983 kB\n", 18446744073709550592UL)]
    public void Status_ExactVmRssRecord_ConvertsKilobytesToBytes(string status, ulong expected) =>
        Assert.Equal(expected, (ulong)Call(TargetType.GetMethod("ParseWorkingSetBytes", Static)!, null, status));

    [Theory]
    [InlineData("VmHWM:\t8 kB\nRssAnon:\t1 kB\n")]
    [InlineData("VmRSSExtra:\t2 kB\nvmrss:\t2 kB\n")]
    [InlineData("VmRSS:\t2 kB\nVmRSS:\t2 kB\n")]
    [InlineData("VmRSS:\t-2 kB\n")]
    [InlineData("VmRSS:\t2 KB\n")]
    [InlineData("VmRSS:\t2kB\n")]
    [InlineData("VmRSS:\t2\0 kB\n")]
    [InlineData("VmRSS:\t2 kB extra\n")]
    [InlineData("VmRSS:\t18014398509481984 kB\n")]
    public void Status_MissingAmbiguousMalformedOrOverflowingVmRss_Refuses(string status) =>
        Assert.Null(Call(TargetType.GetMethod("ParseWorkingSetBytes", Static)!, null, status));

    [Theory]
    [InlineData("", "/tmp")]
    [InlineData("TMP=/alternate\0TEMP=/alternate\0TMPDIR_HINT=/unrelated\0", "/tmp")]
    [InlineData("TMPDIR=\0", "/tmp")]
    [InlineData("TMPDIR=/\0", "/")]
    [InlineData("TMPDIR=/tmp/é space/=directory/\0", "/tmp/é space/=directory")]
    public void Environment_UsesOnlyExactTmpdirAndPinnedDefault(string environment, string expected) =>
        Assert.Equal(expected, ParseTempDirectory(Encoding.UTF8.GetBytes(environment)));

    [Theory]
    [InlineData("TMPDIR=\0TMPDIR=/tmp\0")]
    [InlineData("TMPDIR=/tmp\0TMPDIR=/tmp\0")]
    [InlineData("TMPDIR=relative/tmp\0")]
    [InlineData("TMPDIR=//\0")]
    [InlineData("TMPDIR=/tmp//dir\0")]
    [InlineData("TMPDIR=/tmp/./dir\0")]
    [InlineData("TMPDIR=/tmp/../dir\0")]
    [InlineData("TMPDIR=/tmp\0TRUNCATED")]
    public void Environment_AmbiguousNoncanonicalOrTruncatedTmpdir_Refuses(string environment) =>
        Assert.Throws<IOException>(() => ParseTempDirectory(Encoding.UTF8.GetBytes(environment)));

    [Fact]
    public void Environment_InvalidUtf8InUnrelatedField_DoesNotAffectTmpdir() =>
        Assert.Equal("/safe", ParseTempDirectory([.. "OTHER="u8, 0xFF, 0, .. "TMPDIR=/safe\0"u8]));

    [Fact]
    public void Environment_InvalidUtf8InTmpdir_Refuses() =>
        Assert.Throws<IOException>(() => ParseTempDirectory([.. "TMPDIR=/"u8, 0xFF, 0]));

    [Fact]
    public async Task Target_AttestedChildChangesCwdThenExits_ReportsExactLifetime()
    {
        if (!OperatingSystem.IsLinux() || RuntimeInformation.ProcessArchitecture != Architecture.X64) return;

        var start = new ProcessStartInfo("/bin/sh")
        {
            UseShellExecute = false,
            WorkingDirectory = "/tmp",
            RedirectStandardInput = true,
            RedirectStandardOutput = true
        };
        start.ArgumentList.Add("-c");
        start.ArgumentList.Add("printf 'ready\\n'; IFS= read -r move || exit 0; cd / || exit 2; printf 'moved\\n'; IFS= read -r finish || exit 0");
        start.Environment.Clear();
        start.Environment["TMPDIR"] = "/tmp/";
        using var child = Process.Start(start)!;
        var timeout = TimeSpan.FromSeconds(5);
        try
        {
            Assert.Equal("ready", await child.StandardOutput.ReadLineAsync().WaitAsync(timeout));
            using var target = (IDisposable)Call(TargetType.GetMethod("Open", Static)!, null, child.Id);
            Assert.Equal("/tmp", Property<string>(target, "ClrTempDirectory"));
            Assert.False(Property<bool>(target, "IsExited"));
            Assert.True(Current(target));
            var captureWorkingSet = TargetType.GetMethod("CaptureWorkingSetBytes", Instance)!;
            Assert.NotNull(Call(captureWorkingSet, target));

            await child.StandardInput.WriteLineAsync("move");
            Assert.Equal("moved", await child.StandardOutput.ReadLineAsync().WaitAsync(timeout));
            Assert.True(Current(target));
            Assert.NotNull(Call(captureWorkingSet, target));

            child.StandardInput.Close();
            await child.WaitForExitAsync().WaitAsync(timeout);
            Assert.Equal(0, child.ExitCode);
            Assert.True(Property<bool>(target, "IsExited"));
            Assert.False(Current(target));
            Assert.Null(Call(captureWorkingSet, target));

            target.Dispose();
            Assert.Throws<ObjectDisposedException>(() => Property<bool>(target, "IsExited"));
            Assert.Null(Call(captureWorkingSet, target));
        }
        finally
        {
            child.StandardInput.Close();
            await child.WaitForExitAsync().WaitAsync(timeout);
        }
    }

    private static string StatRow(int pid, string comm, char state, string ticks, int envStart, int envEnd)
    {
        var fields = Enumerable.Repeat("0", 49).ToArray();
        fields[22 - 4] = ticks;
        fields[50 - 4] = FormattableString.Invariant($"{envStart}");
        fields[51 - 4] = FormattableString.Invariant($"{envEnd}");
        return FormattableString.Invariant($"{pid} ({comm}) {state} {string.Join(' ', fields)}\n");
    }

    private static string ParseTempDirectory(byte[] bytes) =>
        (string)Call(TargetType.GetMethod("ParseTempDirectory", Static)!, null, bytes, bytes.Length);

    private static bool Current(object target) => (bool)Call(TargetType.GetMethod("IsCurrent", Instance)!, target);

    private static T Property<T>(object instance, string name) =>
        (T)Call(instance.GetType().GetProperty(name, Instance)!.GetMethod!, instance);

    private static object Call(MethodInfo method, object? instance, params object[] arguments)
    {
        try { return method.Invoke(instance, arguments)!; }
        catch (TargetInvocationException failure) when (failure.InnerException is not null)
        {
            ExceptionDispatchInfo.Throw(failure.InnerException);
            throw;
        }
    }
}
