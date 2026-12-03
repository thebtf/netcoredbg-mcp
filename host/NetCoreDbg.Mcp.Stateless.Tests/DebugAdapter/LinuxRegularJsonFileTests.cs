using System.Reflection;
using System.Runtime.ExceptionServices;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LinuxRegularJsonFileTests
{
    private const BindingFlags Static = BindingFlags.Static | BindingFlags.NonPublic;
    private static readonly Type FileType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxRegularJsonFile", throwOnError: true)!;

    [Theory]
    [InlineData(0xEF53L, true)] // ext4
    [InlineData(0x01021994L, true)] // tmpfs
    [InlineData(0x6969L, false)] // NFS
    [InlineData(0xFF534D42L, false)] // CIFS
    [InlineData(0x65735546L, false)] // FUSE
    [InlineData(0x01021997L, false)] // 9p
    [InlineData(0x794c7630L, false)] // overlayfs
    [InlineData(0xf15fL, false)] // eCryptfs
    [InlineData(0x7461636fL, false)] // OCFS2
    [InlineData(0L, false)] // unclassified
    public void FileSystemAdmission(long type, bool expected) =>
        Assert.Equal(expected, (bool)FileType.GetMethod("LocalVolume", Static)!.Invoke(null, [type])!);

    [Fact]
    public void ReadsOwnedRegularFileThroughHeldDescriptor()
    {
        if (!OperatingSystem.IsLinux()) return;
        // Use a known tmpfs instead of depending on a container's overlay-backed /tmp.
        var path = Path.Combine("/dev/shm", $"native-json-{Guid.NewGuid():N}.json");
        using var lifetime = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.Read | FileShare.Delete,
            4096, FileOptions.DeleteOnClose);
        lifetime.Write("{\"state\":1}"u8);
        lifetime.Flush();
        using var stream = Open(path, out var resolved);
        using var reader = new StreamReader(stream);
        Assert.Equal("{\"state\":1}", reader.ReadToEnd());
        Assert.Equal(path, resolved);
    }

    [Fact]
    public void RefusesVirtualFileWithRegularInode()
    {
        if (!OperatingSystem.IsLinux()) return;
        var error = Assert.Throws<IOException>(() => Open("/proc/self/status", out _));
        Assert.Contains("not on a supported local file system", error.Message, StringComparison.Ordinal);
    }

    private static FileStream Open(string path, out string resolvedPath)
    {
        object?[] arguments = [path, 4096, null];
        try
        {
            var result = (FileStream)FileType.GetMethod("Open", Static)!.Invoke(null, arguments)!;
            resolvedPath = (string)arguments[2]!;
            return result;
        }
        catch (TargetInvocationException failure) when (failure.InnerException is not null)
        {
            ExceptionDispatchInfo.Throw(failure.InnerException);
            throw;
        }
    }
}
