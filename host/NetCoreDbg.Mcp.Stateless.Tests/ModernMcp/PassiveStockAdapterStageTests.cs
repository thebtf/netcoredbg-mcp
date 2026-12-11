using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class PassiveStockAdapterStageTests
{
    private static bool Supported => RuntimeInformation.ProcessArchitecture == Architecture.X64 &&
        (OperatingSystem.IsWindows() || OperatingSystem.IsLinux());

    private static readonly Type StageType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.PassiveStockAdapterStage", throwOnError: true)!;

    [Fact]
    public void TryCreate_AdmitsOnlyPinnedCopiesAndDisposesThemWithoutChangingTheSources()
    {
        if (!Supported) return;
        using var package = new Package();
        var unrelated = Path.Combine(package.Root, "unlisted.txt");
        File.WriteAllText(unrelated, "unrelated");

        var stage = Assert.IsAssignableFrom<IDisposable>(package.TryCreate());
        var executable = Assert.IsType<string>(StageType.GetProperty("ExecutablePath",
            BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(stage));
        var root = Path.GetDirectoryName(executable)!;
        using (stage)
        {
            Assert.NotEqual(package.Executable, executable);
            Assert.Equal(package.Components.Select(part => part.Name).Order(StringComparer.Ordinal),
                Directory.EnumerateFileSystemEntries(root).Select(path => Path.GetFileName(path)!).Order(StringComparer.Ordinal));
            if (OperatingSystem.IsWindows())
            {
                using var identity = WindowsIdentity.GetCurrent();
                var acl = new DirectoryInfo(root).GetAccessControl();
                Assert.True(acl.AreAccessRulesProtected);
                var rule = Assert.Single(acl.GetAccessRules(true, true, typeof(SecurityIdentifier)).Cast<FileSystemAccessRule>());
                Assert.Equal(identity.User, rule.IdentityReference);
                Assert.Equal(FileSystemRights.FullControl, rule.FileSystemRights);
                Assert.ThrowsAny<IOException>(() => File.OpenWrite(executable).Dispose());
            }
            else if (OperatingSystem.IsLinux())
            {
                Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute, File.GetUnixFileMode(root));
                Assert.Equal(UnixFileMode.UserRead | UnixFileMode.UserExecute, File.GetUnixFileMode(executable));
            }

            foreach (var part in package.Components)
                Assert.Equal(part.Bytes, File.ReadAllBytes(Path.Combine(package.Root, part.Name)));
            File.WriteAllText(package.Executable, "new source contents");
            foreach (var part in package.Components)
                Assert.Equal(part.Bytes, File.ReadAllBytes(Path.Combine(root, part.Name)));
        }

        Assert.False(Directory.Exists(root));
        Assert.Equal("new source contents", File.ReadAllText(package.Executable));
        Assert.Equal("unrelated", File.ReadAllText(unrelated));
    }

    [Theory]
    [InlineData(0, false)]
    [InlineData(1, false)]
    [InlineData(2, false)]
    [InlineData(2, true)]
    public void TryCreate_MissingOrWrongPinnedMember_ReturnsNoStage(int member, bool missing)
    {
        if (!Supported) return;
        using var package = new Package();
        var part = package.Components[member];
        var path = Path.Combine(package.Root, part.Name);
        if (missing) File.Delete(path);
        else File.WriteAllBytes(path, new byte[part.Bytes.Length]);

        using var stage = package.TryCreate();

        Assert.Null(stage);
    }

    [Fact]
    public void TryCreate_UnknownStockPackage_ReturnsNoStage()
    {
        if (!Supported) return;
        using var package = new Package();
        var create = StageType.GetMethod("TryCreate", BindingFlags.Static | BindingFlags.NonPublic)!;

        using var stage = (IDisposable?)create.Invoke(null, [package.Executable, CancellationToken.None]);

        Assert.Null(stage);
    }

    [Fact]
    public void Dispose_UnownedEntry_LeavesItIntactAndAllowsRetry()
    {
        if (!Supported) return;
        using var package = new Package();
        using var stage = Assert.IsAssignableFrom<IDisposable>(package.TryCreate());
        var executable = Assert.IsType<string>(StageType.GetProperty("ExecutablePath",
            BindingFlags.Instance | BindingFlags.NonPublic)!.GetValue(stage));
        var root = Path.GetDirectoryName(executable)!;
        var unexpected = Path.Combine(root, "unowned.txt");
        File.WriteAllText(unexpected, "not a package component");
        try
        {
            Assert.Throws<IOException>(stage.Dispose);
            Assert.Equal("not a package component", File.ReadAllText(unexpected));
        }
        finally { File.Delete(unexpected); }

        stage.Dispose();
        Assert.False(Directory.Exists(root));
    }

    [Fact]
    public void Dispose_MissingDarwinStageDoesNotRemoveAReplacementOnRetry()
    {
        if (!OperatingSystem.IsMacOS()) return;

        using var package = new Package();
        var stage = Assert.IsAssignableFrom<IDisposable>(package.TryCreate());
        var root = Assert.IsType<string>(StageType.GetProperty("RootPath", BindingFlags.Instance | BindingFlags.NonPublic)!
            .GetValue(stage));
        var retired = root + "-retired";
        Directory.Move(root, retired);
        try
        {
            stage.Dispose();
            Directory.CreateDirectory(root);
            var decoy = Path.Combine(root, "unowned.txt");
            File.WriteAllText(decoy, "replacement");

            stage.Dispose();

            Assert.Equal("replacement", File.ReadAllText(decoy));
        }
        finally
        {
            if (Directory.Exists(root)) Directory.Delete(root, recursive: true);
            Directory.Delete(retired, recursive: true);
        }
    }

    internal sealed class Package : IDisposable
    {
        internal readonly (string Name, byte[] Bytes)[] Components =
        [
            (OperatingSystem.IsWindows() ? "netcoredbg.exe" : "netcoredbg", [1, 2, 3]),
            (OperatingSystem.IsWindows() ? "dbgshim.dll" : "libdbgshim.so", [4, 5, 6]),
            ("ManagedPart.dll", [7, 8, 9]),
        ];

        internal Package()
        {
            Root = Directory.CreateTempSubdirectory("passive-package-test-").FullName;
            foreach (var part in Components)
                File.WriteAllBytes(Path.Combine(Root, part.Name), part.Bytes);
        }

        internal string Root { get; }
        internal string Executable => Path.Combine(Root, Components[0].Name);

        internal IDisposable? TryCreate()
        {
            var componentType = StageType.GetNestedType("Component", BindingFlags.NonPublic)!;
            var constructor = componentType.GetConstructor(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null, [typeof(string), typeof(int), typeof(string)], modifiers: null)!;
            var pins = Array.CreateInstance(componentType, Components.Length);
            for (var i = 0; i < Components.Length; i++)
            {
                var part = Components[i];
                pins.SetValue(constructor.Invoke([part.Name, part.Bytes.Length, Convert.ToHexString(SHA256.HashData(part.Bytes))]), i);
            }
            var create = StageType.GetMethod("TryCreatePinned", BindingFlags.Static | BindingFlags.NonPublic)!;
            return (IDisposable?)create.Invoke(null, [Executable, pins, CancellationToken.None]);
        }

        public void Dispose() => Directory.Delete(Root, recursive: true);
    }
}
