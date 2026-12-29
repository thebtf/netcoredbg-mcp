using System.ComponentModel;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.InteropServices;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LegacyFixtureWriteScopeTests
{
    private static bool Supported => OperatingSystem.IsWindows() ||
        ((OperatingSystem.IsLinux() || OperatingSystem.IsMacOSVersionAtLeast(15, 5)) &&
         RuntimeInformation.ProcessArchitecture is Architecture.X64 or Architecture.Arm64);

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void OpenDestination_OrdinaryNestedFile_WritesThroughReturnedHandle(bool exists)
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var target = Path.Combine(fixture.Parent, "fixture.txt");
        if (exists) File.WriteAllText(target, "previous bytes");

        using (var scope = Open(fixture.Root))
        using (var file = OpenDestination(scope, target))
        {
            Assert.Equal(exists ? 14L : 0L, file.Length);
            Restore(file);
        }

        Assert.Equal("restored", File.ReadAllText(target));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ValidateDestination_OrdinaryNestedFile_RestoresEachDeclaration(bool exists)
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var target = Path.Combine(fixture.Parent, "fixture.txt");
        if (exists) File.WriteAllText(target, "previous bytes");
        using var scope = Open(fixture.Root);

        ValidateDestination(scope, target);
        ValidateDestination(scope, target);
        if (exists) Assert.Equal("previous bytes", File.ReadAllText(target));
        else Assert.False(File.Exists(target));

        TryRestore(scope, target);
        Assert.Equal("restored", File.ReadAllText(target));
        using (var file = OpenDestination(scope, target))
        {
            file.Write("second"u8);
            file.SetLength(file.Position);
        }
        Assert.Equal("second", File.ReadAllText(target));
    }

    [Fact]
    public void OpenDestination_AdjacentRootWithSamePrefix_LeavesItsFileAlone()
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        using var scope = Open(fixture.Root);

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, fixture.OutsideFile));
        Assert.Equal("outside", File.ReadAllText(fixture.OutsideFile));
    }

    [Fact]
    public void ValidateDestination_MissingLeafAndLinks_LeavesFilesUnchanged()
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var missing = Path.Combine(fixture.Parent, "missing.txt");
        var existing = Path.Combine(fixture.Parent, "existing.txt");
        var linkedParent = Path.Combine(fixture.Root, "linked-parent");
        var linkedLeaf = Path.Combine(fixture.Parent, "linked-leaf.txt");
        File.WriteAllText(existing, "original");
        Directory.CreateSymbolicLink(linkedParent, Path.GetDirectoryName(fixture.OutsideFile)!);
        File.CreateSymbolicLink(linkedLeaf, fixture.OutsideFile);
        using var scope = Open(fixture.Root);

        ValidateDestination(scope, missing);
        ValidateDestination(scope, existing);
        Assert.ThrowsAny<IOException>(() => ValidateDestination(scope, Path.Combine(linkedParent, "outside.txt")));
        Assert.ThrowsAny<IOException>(() => ValidateDestination(scope, linkedLeaf));

        Assert.False(File.Exists(missing));
        Assert.Equal("original", File.ReadAllText(existing));
        Assert.Equal("outside", File.ReadAllText(fixture.OutsideFile));
    }

    [Fact]
    public void ValidateDestination_MissingParentDoesNotAdoptLaterDirectory()
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var parent = Path.Combine(fixture.Parent, "not-yet-present");
        var target = Path.Combine(parent, "fixture.txt");
        using var scope = Open(fixture.Root);

        ValidateDestination(scope, target);
        Assert.False(Directory.Exists(parent));
        Directory.CreateDirectory(parent);
        File.WriteAllText(target, "original later file");

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, target));
        Assert.Equal("original later file", File.ReadAllText(target));
        using var fresh = Open(fixture.Root);
        TryRestore(fresh, target);
        Assert.Equal("restored", File.ReadAllText(target));
    }

    [Fact]
    public void ValidateDestination_WindowsOpenFixture_AllowsRestoreAfterHandleCloses()
    {
        if (!OperatingSystem.IsWindows()) return;
        using var fixture = new Fixture();
        var target = Path.Combine(fixture.Parent, "fixture.txt");
        File.WriteAllText(target, "previous bytes");
        using var scope = Open(fixture.Root);

        using (File.Open(target, FileMode.Open, FileAccess.ReadWrite, FileShare.ReadWrite))
        {
            ValidateDestination(scope, target);
        }

        Assert.Equal("previous bytes", File.ReadAllText(target));
        TryRestore(scope, target);
        Assert.Equal("restored", File.ReadAllText(target));
    }

    [Fact]
    public void OpenDestination_LinkedParent_RefusesExistingAndMissingLeaves()
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var alias = Path.Combine(fixture.Root, "alias");
        Directory.CreateSymbolicLink(alias, Path.GetDirectoryName(fixture.OutsideFile)!);
        using var scope = Open(fixture.Root);

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, Path.Combine(alias, "outside.txt")));
        Assert.ThrowsAny<IOException>(() => TryRestore(scope, Path.Combine(alias, "new.txt")));
        Assert.Equal("outside", File.ReadAllText(fixture.OutsideFile));
        Assert.False(File.Exists(Path.Combine(Path.GetDirectoryName(fixture.OutsideFile)!, "new.txt")));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void OpenDestination_LinkedLeaf_LeavesOutsideFileAlone(bool hardLink)
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var alias = Path.Combine(fixture.Parent, "alias.txt");
        if (hardLink)
        {
            var linked = OperatingSystem.IsWindows()
                ? CreateHardLink(alias, fixture.OutsideFile, IntPtr.Zero)
                : Link(fixture.OutsideFile, alias) == 0;
            if (!linked) throw new Win32Exception(Marshal.GetLastPInvokeError());
        }
        else File.CreateSymbolicLink(alias, fixture.OutsideFile);
        using var scope = Open(fixture.Root);

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, alias));
        Assert.Equal("outside", File.ReadAllText(fixture.OutsideFile));
    }

    [Theory]
    [InlineData("file.txt:alternate")]
    [InlineData("NUL")]
    public void OpenDestination_WindowsStreamOrDeviceName_IsRefused(string name)
    {
        if (!OperatingSystem.IsWindows()) return;
        using var fixture = new Fixture();
        using var scope = Open(fixture.Root);

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, Path.Combine(fixture.Parent, name)));
        Assert.Empty(Directory.EnumerateFileSystemEntries(fixture.Parent));
    }

    [Fact]
    public void OpenDestination_WindowsKeepsDestinationAncestorsPinnedUntilScopeDisposal()
    {
        if (!OperatingSystem.IsWindows()) return;
        using var fixture = new Fixture();
        var ancestor = Path.GetDirectoryName(fixture.Parent)!;
        var moved = ancestor + "-moved";
        var target = Path.Combine(fixture.Parent, "fixture.txt");

        using (var scope = Open(fixture.Root))
        {
            using (var file = OpenDestination(scope, target))
            {
                Assert.ThrowsAny<IOException>(() => Directory.Move(fixture.Parent, fixture.Parent + "-moved"));
                Restore(file);
            }
            Assert.ThrowsAny<IOException>(() => Directory.Move(ancestor, moved));
        }
        Directory.Move(ancestor, moved);

        Assert.Equal("restored", File.ReadAllText(Path.Combine(moved, Path.GetFileName(fixture.Parent), "fixture.txt")));
    }

    [Fact]
    public void OpenDestination_LinuxNameReplacedAfterOpen_WritesOriginalInode()
    {
        if (!Supported || !OperatingSystem.IsLinux()) return;
        using var fixture = new Fixture();
        var target = Path.Combine(fixture.Parent, "fixture.txt");
        var original = Path.Combine(fixture.Parent, "original.txt");
        File.WriteAllText(target, "previous bytes");

        using (var scope = Open(fixture.Root))
        using (var file = OpenDestination(scope, target))
        {
            File.Move(target, original);
            File.WriteAllText(target, "replacement");
            Restore(file);
        }

        Assert.Equal("restored", File.ReadAllText(original));
        Assert.Equal("replacement", File.ReadAllText(target));
    }

    [Fact]
    public void OpenDestination_LinuxRootReplacedAfterBinding_CreatesInOriginalParent()
    {
        if (!Supported || !OperatingSystem.IsLinux()) return;
        using var fixture = new Fixture();
        var moved = fixture.Root + "-original";
        var destination = Path.Combine(fixture.Parent, "fixture.txt");
        var relative = Path.GetRelativePath(fixture.Root, destination);

        using (var scope = Open(fixture.Root))
        {
            Directory.Move(fixture.Root, moved);
            Directory.CreateDirectory(fixture.Parent);
            File.WriteAllText(destination, "replacement");
            TryRestore(scope, destination);
        }

        Assert.Equal("restored", File.ReadAllText(Path.Combine(moved, relative)));
        Assert.Equal("replacement", File.ReadAllText(destination));
    }

    [Fact]
    public void OpenDestination_DirectoryLeaf_PreservesItsContents()
    {
        if (!Supported) return;
        using var fixture = new Fixture();
        var marker = Path.Combine(fixture.Parent, "marker.txt");
        File.WriteAllText(marker, "original");
        using var scope = Open(fixture.Root);

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, fixture.Parent));
        Assert.Equal("original", File.ReadAllText(marker));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void ReplacedLeafDoesNotReceiveTheAdmittedWrite(bool existed)
    {
        if (!Supported || OperatingSystem.IsWindows()) return;
        using var fixture = new Fixture();
        var target = Path.Combine(fixture.Parent, "fixture.txt");
        if (existed) File.WriteAllText(target, "original");
        using var scope = Open(fixture.Root);
        ValidateDestination(scope, target);
        if (existed) File.Move(target, target + ".old");
        File.WriteAllText(target, "replacement");

        Assert.ThrowsAny<IOException>(() => TryRestore(scope, target));
        Assert.Equal("replacement", File.ReadAllText(target));
        if (existed) Assert.Equal("original", File.ReadAllText(target + ".old"));
    }

    private static void TryRestore(IDisposable scope, string destination)
    {
        using var file = OpenDestination(scope, destination);
        Restore(file);
    }

    private static void Restore(FileStream file)
    {
        file.Write("restored"u8);
        file.SetLength(file.Position);
    }

    private static IDisposable Open(string root)
    {
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var scopeType = assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacyFixtureWriteScope", throwOnError: true)!;
        return (IDisposable)Invoke(scopeType.GetMethod("Open", BindingFlags.Static | BindingFlags.NonPublic)!, null, root);
    }

    private static FileStream OpenDestination(IDisposable scope, string destination) =>
        (FileStream)Invoke(scope.GetType().GetMethod("OpenDestination", BindingFlags.Instance | BindingFlags.NonPublic)!, scope, destination);

    private static void ValidateDestination(IDisposable scope, string destination) =>
        Invoke(scope.GetType().GetMethod("ValidateDestination", BindingFlags.Instance | BindingFlags.NonPublic)!, scope, destination);

    private static object Invoke(MethodInfo method, object? receiver, string path)
    {
        try { return method.Invoke(receiver, [path])!; }
        catch (TargetInvocationException failure) when (failure.InnerException is not null)
        {
            ExceptionDispatchInfo.Throw(failure.InnerException);
            throw;
        }
    }

    private sealed class Fixture : IDisposable
    {
        private readonly string _scratch = Path.Combine(OperatingSystem.IsLinux() ? "/dev/shm" :
            OperatingSystem.IsMacOS() ? "/private/tmp" : RepositoryLayout.ScratchRoot,
            $"legacy-fixture-write-{Guid.NewGuid():N}");

        internal string Root => Path.Combine(_scratch, "project");
        internal string Parent => Path.Combine(Root, "nested", "parent");
        internal string OutsideFile => Path.Combine(_scratch, "project-other", "outside.txt");

        internal Fixture()
        {
            Directory.CreateDirectory(Parent);
            Directory.CreateDirectory(Path.GetDirectoryName(OutsideFile)!);
            File.WriteAllText(OutsideFile, "outside");
        }

        public void Dispose() => Directory.Delete(_scratch, recursive: true);
    }

    [DllImport("kernel32.dll", EntryPoint = "CreateHardLinkW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CreateHardLink(string link, string existing, IntPtr securityAttributes);

    [DllImport("libc", EntryPoint = "link", SetLastError = true)]
    private static extern int Link([MarshalAs(UnmanagedType.LPUTF8Str)] string existing, [MarshalAs(UnmanagedType.LPUTF8Str)] string link);
}
