using System.Reflection;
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

    private static byte[] Args(string env) => [2, 0, 0, 0,
        .. "/usr/local/share/dotnet/dotnet\0\0\0dotnet\0TMPDIR=/not-the-environment\0"u8,
        .. Encoding.UTF8.GetBytes(env)];
}
