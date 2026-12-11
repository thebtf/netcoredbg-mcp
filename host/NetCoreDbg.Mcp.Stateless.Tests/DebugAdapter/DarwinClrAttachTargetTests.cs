using System.Diagnostics;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Text;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class DarwinClrAttachTargetTests
{
    private delegate string DecodeProcessArgs(ReadOnlySpan<byte> bytes);
    private static readonly DecodeProcessArgs TemporaryDirectory = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.DarwinClrAttachTarget", throwOnError: true)!
        .GetMethod("ReadTemporaryDirectory", BindingFlags.Static | BindingFlags.NonPublic, [typeof(ReadOnlySpan<byte>)])!
        .CreateDelegate<DecodeProcessArgs>();

    [Theory]
    [InlineData("TMPDIR=/private/var/folders/owned/é tmp/\0", "/private/var/folders/owned/é tmp/")]
    [InlineData("TEMP=/directory-not-used-by-clr\0", "/tmp")]
    [InlineData("TMPDIR=\0", "/tmp")]
    public void TargetTemp_UsesExactEnvironmentVariableAfterTheArgumentList(string env, string expected) =>
        Assert.Equal(expected, TemporaryDirectory(Args(env)));

    [Theory]
    [InlineData("TMPDIR=/first\0TMPDIR=/second\0")]
    [InlineData("TMPDIR=relative\0")]
    [InlineData("TMPDIR=/truncated")]
    public void TargetTemp_RefusesAmbiguousRelativeOrTruncatedValue(string env) =>
        Assert.Throws<IOException>(() => TemporaryDirectory(Args(env)));

    [Fact]
    public void OrdinaryMacBuild_AdmitsStockAttach()
    {
        if (!OperatingSystem.IsMacOS()) return;

        var host = TemporaryDirectory.Method.DeclaringType!.Assembly;
        const BindingFlags member = BindingFlags.Static | BindingFlags.NonPublic;
        var session = host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession", throwOnError: true)!;
        var registry = host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;

        Assert.True((bool)session.GetProperty("SupportsAttach", member)!.GetValue(null)!);
        Assert.Contains("attach_debug", (string[])registry.GetMethod("LegacyActions", member)!.Invoke(null, ["idle"])!);
    }

    [Theory]
    [InlineData(4544, 501, true)]
    [InlineData(4480, 501, true)]
    [InlineData(4552, 501, false)]
    [InlineData(4544, 502, false)]
    [InlineData(16832, 501, false)]
    public void Endpoint_AdmitsOnlyTheOriginalUsersFifoWithOwnerOnlyPermissions(int mode, int owner, bool accepted)
    {
        var lease = TemporaryDirectory.Method.DeclaringType!.Assembly.GetType(
            "NetCoreDbg.Mcp.Stateless.DebugAdapter.DarwinClrAttachPipeLease", throwOnError: true)!;
        var boundary = lease.GetMethod("IsOwnedFifo", BindingFlags.Static | BindingFlags.NonPublic)!;
        Assert.Equal(accepted, (bool)boundary.Invoke(null, [mode, (uint)owner, 501u])!);
    }

    [Fact]
    public void ReassignedPidOwnedByAnotherUser_ProvesTheOriginalExited()
    {
        if (!OperatingSystem.IsMacOS()) return;

        var target = OpenTarget(Environment.ProcessId);
        var type = target.GetType();
        const BindingFlags instance = BindingFlags.Instance | BindingFlags.NonPublic;
        var isExited = type.GetProperty("IsExited", instance)!;
        Assert.False((bool)isExited.GetValue(target)!);
        var stored = type.GetField("_original", instance)!;
        var original = stored.GetValue(target)!;
        // An ordinary birth comparison must not be able to prove the exit in this scenario.
        object?[] sample = [1, null, false];
        var tryRead = type.GetMethod("TryRead", BindingFlags.Static | BindingFlags.NonPublic)!;
        Assert.False((bool)tryRead.Invoke(null, sample)!);
        Assert.False((bool)sample[2]!);
        original.GetType().GetField("Pid", instance)!.SetValue(original, 1u);
        stored.SetValue(target, original);

        Assert.True((bool)isExited.GetValue(target)!);
    }

    [Fact]
    public void EndpointModeChangesAfterAdmission_DoesNotLeaveTheOwnedLeaseBehind()
    {
        if (!OperatingSystem.IsMacOS()) return;

        var temp = Directory.CreateTempSubdirectory("darwin-pipe-test-");
        var startInfo = new ProcessStartInfo("/bin/sleep", "30") { UseShellExecute = false };
        startInfo.Environment["TMPDIR"] = temp.FullName;
        using var receiver = Process.Start(startInfo)!;
        try
        {
            var target = OpenTarget(receiver.Id);
            const BindingFlags instance = BindingFlags.Instance | BindingFlags.NonPublic;
            var start = (ulong)target.GetType().GetProperty("StartSeconds", instance)!.GetValue(target)!;
            var prefix = Path.Combine(temp.FullName, FormattableString.Invariant($"clr-debug-pipe-{receiver.Id}-{start}"));
            Assert.Equal(0, MakeFifo(prefix + "-in", 0x180));
            Assert.Equal(0, MakeFifo(prefix + "-out", 0x180));
            var leaseType = target.GetType().Assembly.GetType(
                "NetCoreDbg.Mcp.Stateless.DebugAdapter.DarwinClrAttachPipeLease", throwOnError: true)!;
            using var lease = (IDisposable)leaseType.GetMethod("Open", BindingFlags.Static | BindingFlags.NonPublic)!
                .Invoke(null, [target])!;
            var leaseRoot = (string)leaseType.GetProperty("TemporaryDirectory", instance)!.GetValue(lease)!;

            File.SetUnixFileMode(prefix + "-out", UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.GroupRead);
            lease.Dispose();

            Assert.False(Directory.Exists(leaseRoot));
            Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.GroupRead,
                File.GetUnixFileMode(prefix + "-out"));
        }
        finally
        {
            if (!receiver.HasExited) receiver.Kill();
            receiver.WaitForExit();
            temp.Delete(recursive: true);
        }
    }

    private static object OpenTarget(int pid) => TemporaryDirectory.Method.DeclaringType!
        .GetMethod("Open", BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, [pid])!;

    [DllImport("libc", EntryPoint = "mkfifo")]
    private static extern int MakeFifo(string path, ushort mode);

    private static byte[] Args(string env) => [2, 0, 0, 0,
        .. "/usr/local/share/dotnet/dotnet\0\0\0dotnet\0TMPDIR=/not-the-environment\0"u8,
        .. Encoding.UTF8.GetBytes(env)];
}
