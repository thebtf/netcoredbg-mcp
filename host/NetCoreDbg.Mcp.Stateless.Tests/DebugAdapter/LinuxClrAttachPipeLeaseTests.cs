using System.ComponentModel;
using System.Reflection;
using System.Runtime.ExceptionServices;
using System.Runtime.InteropServices;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

public sealed class LinuxClrAttachPipeLeaseTests
{
    private const int ProcessId = 345678;
    private const ulong StartTicks = 987654321;
    private const string Input = "clr-debug-pipe-345678-987654321-in";
    private const string Output = "clr-debug-pipe-345678-987654321-out";
    private const uint PrivateMode = 0x1c0; // 0700
    private const int TooManyOpenFiles = 24;
    private const UnixFileMode OwnerOnly = UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute;
    private const BindingFlags NonPublicInstance = BindingFlags.NonPublic | BindingFlags.Instance;

    private static readonly Type LeaseType = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxClrAttachPipeLease", throwOnError: true)!;

    [Fact]
    public void Open_OriginalPair_LeasesOnlyItsTwoNamesAndLeavesOriginalsOnDispose()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        File.WriteAllText(Path.Combine(fixture.Source, "unrelated"), "preserve");

        using var lease = Open(fixture.Source);
        var destination = Destination(lease);

        Assert.True(Matches(lease));
        Assert.Equal(OwnerOnly, File.GetUnixFileMode(destination));
        Assert.Equal(new[] { Input, Output }, Names(destination));
        lease.Dispose();
        lease.Dispose();
        Assert.False(Matches(lease));
        Assert.False(Directory.Exists(destination));
        Assert.Equal(new[] { Input, Output, "unrelated" }, Names(fixture.Source));
    }

    [Fact]
    public void ReleaseExitedAttachResources_StageRemovalFails_OriginalPipePairCanBeLeasedAgain()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var package = new ModernMcp.PassiveStockAdapterStageTests.Package();
        using var stage = Assert.IsAssignableFrom<IDisposable>(package.TryCreate());
        var executable = Assert.IsType<string>(stage.GetType().GetProperty("ExecutablePath", NonPublicInstance)!.GetValue(stage));
        var stageDirectory = Path.GetDirectoryName(executable)!;
        var marker = Path.Combine(stageDirectory, "test-unowned.txt");
        using var lease = Open(fixture.Source);
        var destination = Destination(lease);
        File.WriteAllText(marker, "keep");
        var cleanup = LeaseType.Assembly.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession", true)!
            .GetMethod("ReleaseExitedAttachResources", BindingFlags.Static | BindingFlags.NonPublic)!;
        object?[] retained = [stage, lease];
        try
        {
            Assert.IsAssignableFrom<IOException>(cleanup.Invoke(null, retained));
            Assert.Same(stage, retained[0]);
            Assert.Null(retained[1]);
            Assert.Equal("keep", File.ReadAllText(marker));
            Assert.False(Directory.Exists(destination));
            using var freshLease = Open(fixture.Source);
            Assert.True(Matches(freshLease));
        }
        finally { File.Delete(marker); }

        Assert.Null(cleanup.Invoke(null, retained));
        Assert.All(retained, item => Assert.Null(item));
        Assert.False(Directory.Exists(stageDirectory));
    }

    [Fact]
    public void Recheck_LinkModeChanged_ObservesSameInodeAndDisqualifiesTheLease()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var lease = Open(fixture.Source);
        const UnixFileMode readWrite = UnixFileMode.UserRead | UnixFileMode.UserWrite;

        File.SetUnixFileMode(Path.Combine(Destination(lease), Input), readWrite);

        Assert.Equal(readWrite, File.GetUnixFileMode(fixture.InputPath));
        Assert.False(Matches(lease));
    }

    [Theory]
    [InlineData("relative")]
    [InlineData("repeat-separator")]
    [InlineData("trailing-separator")]
    [InlineData("dot")]
    [InlineData("dot-dot")]
    [InlineData("embedded-null")]
    [InlineData("invalid-utf16")]
    public void Open_NonCanonicalPath_RejectsWithoutEchoingThePath(string variant)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        var candidate = variant switch
        {
            "relative" => "redact-this-relative-path",
            "repeat-separator" => fixture.Root + "//source",
            "trailing-separator" => fixture.Source + "/",
            "dot" => fixture.Root + "/./source",
            "dot-dot" => fixture.Source + "/../source",
            "embedded-null" => fixture.Source + "\0hidden",
            "invalid-utf16" => fixture.Source + "\ud800",
            _ => throw new ArgumentOutOfRangeException(nameof(variant)),
        };

        var error = Assert.Throws<ArgumentException>(() => Open(candidate));

        Assert.DoesNotContain(fixture.Root, error.ToString(), StringComparison.Ordinal);
        Assert.DoesNotContain("redact-this-relative-path", error.ToString(), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Open_SymlinkedSourceOrAncestor_RejectsWithoutEchoingThePath(bool symlinkIsAncestor)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var symlink = Path.Combine(fixture.Root, "redirect");
        Directory.CreateSymbolicLink(symlink, symlinkIsAncestor ? fixture.Root : fixture.Source);
        var candidate = symlinkIsAncestor ? Path.Combine(symlink, "source") : symlink;

        var error = Assert.Throws<IOException>(() => Open(candidate));

        Assert.DoesNotContain(fixture.Root, error.ToString(), StringComparison.Ordinal);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Open_GroupWritableSourceOrAncestor_RejectsThePair(bool writableAncestor)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        File.SetUnixFileMode(writableAncestor ? fixture.Root : fixture.Source, OwnerOnly | UnixFileMode.GroupWrite);

        Assert.Throws<IOException>(() => Open(fixture.Source));
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Theory]
    [InlineData("missing")]
    [InlineData("symlink")]
    [InlineData("regular")]
    [InlineData("aliased")]
    [InlineData("permissive")]
    [InlineData("owner-cannot-read")]
    public void Open_UnsafeEndpoint_LeavesNoLeaseDirectory(string variant)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreateFifo(fixture.InputPath);
        switch (variant)
        {
            case "missing": break;
            case "symlink": File.CreateSymbolicLink(fixture.OutputPath, fixture.InputPath); break;
            case "regular": File.WriteAllText(fixture.OutputPath, "not a pipe"); break;
            case "aliased": CheckNative(Link(fixture.InputPath, fixture.OutputPath)); break;
            case "permissive":
                fixture.CreateFifo(fixture.OutputPath);
                File.SetUnixFileMode(fixture.OutputPath, OwnerOnly | UnixFileMode.OtherWrite);
                break;
            case "owner-cannot-read":
                fixture.CreateFifo(fixture.OutputPath);
                File.SetUnixFileMode(fixture.OutputPath, UnixFileMode.UserWrite);
                break;
            default: throw new ArgumentOutOfRangeException(nameof(variant));
        }
        var before = Names(fixture.Source);

        var error = Assert.Throws<IOException>(() => Open(fixture.Source));

        Assert.DoesNotContain(fixture.Root, error.ToString(), StringComparison.Ordinal);
        Assert.Equal(before, Names(fixture.Source));
    }

    [Fact]
    public void Open_RollbackCannotRemoveLinks_ReturnsExactLeaseForCleanupRetry()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        File.WriteAllText(Path.Combine(fixture.Source, "unrelated"), "preserve");
        string? destination = null;
        IDisposable? retained = null;

        try
        {
            var failure = Record.Exception(() => Open(fixture.Source, path =>
            {
                destination = path;
                if (OperatingSystem.IsLinux()) File.SetUnixFileMode(path, OwnerOnly | UnixFileMode.GroupRead);
            }));

            Assert.NotNull(failure);
            Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxClrAttachPipeAdmissionCleanupException",
                failure.GetType().FullName);
            retained = (IDisposable)failure.GetType().GetProperty("Lease", NonPublicInstance)!.GetValue(failure)!;
            var errors = Assert.IsType<AggregateException>(failure.InnerException).InnerExceptions;
            Assert.Collection(errors,
                admission => Assert.Contains("changed during admission", Assert.IsType<IOException>(admission).Message),
                cleanup => Assert.Contains("cleanup was incomplete", Assert.IsType<IOException>(cleanup).Message));
            Assert.Equal(destination, Destination(retained));
            Assert.DoesNotContain(fixture.Root, failure.ToString(), StringComparison.Ordinal);
            Assert.Equal(new[] { Input, Output }, Names(destination!));

            File.SetUnixFileMode(destination!, OwnerOnly);
            retained.Dispose();

            Assert.False(Directory.Exists(destination));
            Assert.Equal(new[] { Input, Output, "unrelated" }, Names(fixture.Source));
            Assert.Equal("preserve", File.ReadAllText(Path.Combine(fixture.Source, "unrelated")));
            using var reopened = Open(fixture.Source);
            Assert.True(Matches(reopened));
        }
        finally
        {
            if (Directory.Exists(destination)) File.SetUnixFileMode(destination!, OwnerOnly);
            retained?.Dispose();
        }
    }

    [Fact]
    public void Open_RollbackCompletes_RethrowsOnlyTheOriginalAdmissionFailure()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var admission = new IOException("Admission interrupted after linking.");

        var failure = Assert.Throws<IOException>(() => Open(fixture.Source, _ => throw admission));

        Assert.Same(admission, failure);
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Open_DirectoryDescriptorStatFails_KeepsThePinForRollback(bool needsDisposeRetry)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var statFailure = new IOException("Directory descriptor stat failed.");
        var probes = 0;
        var opens = 0;

        var failure = Record.Exception(() => Open(fixture.Source,
            beforeDirectoryOpen: _ => ++opens,
            beforeDirectoryStat: (_, byDescriptor) =>
            {
                if (byDescriptor && ++probes <= (needsDisposeRetry ? 2 : 1)) throw statFailure;
            }));

        if (needsDisposeRetry)
        {
            Assert.NotNull(failure);
            Assert.Same(statFailure, Assert.IsType<AggregateException>(failure.InnerException).InnerExceptions[0]);
            var retained = RetainedLease(failure);
            Assert.False(Matches(retained));
            retained.Dispose();
        }
        else
        {
            Assert.Same(statFailure, failure);
        }
        Assert.Equal(1, opens);
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Open_DirectoryDescriptorStatFailsAfterRename_PreservesTheReplacement()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var statFailure = new IOException("Directory descriptor stat failed.");
        var moved = Path.Combine(fixture.Root, "original-lease");

        var failure = Record.Exception(() => Open(fixture.Source, beforeDirectoryStat: (path, byDescriptor) =>
        {
            if (!byDescriptor || Directory.Exists(moved)) return;
            Directory.Move(path, moved);
            CheckNative(MakeDirectory(path, PrivateMode));
            throw statFailure;
        }));

        Assert.NotNull(failure);
        Assert.Same(statFailure, Assert.IsType<AggregateException>(failure.InnerException).InnerExceptions[0]);
        var retained = RetainedLease(failure);
        var destination = Destination(retained);
        Assert.False(Matches(retained));
        Assert.Throws<IOException>(retained.Dispose);
        Assert.Empty(Names(destination));
        Assert.Empty(Names(moved));
        Directory.Delete(destination);
        Directory.Delete(moved);
        retained.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Theory]
    [InlineData(UnixFileMode.None)]
    [InlineData(UnixFileMode.UserRead | UnixFileMode.UserExecute)]
    public void Open_CreatedDirectoryMissingOwnerPermissions_RejectsAdmissionAndRemovesEmptyDirectory(UnixFileMode mode)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        string? destination = null;

        try
        {
            var failure = Assert.Throws<IOException>(() => Open(fixture.Source, beforeDirectoryStat: (path, _) =>
            {
                if (destination is not null) return;
                destination = path;
                if (OperatingSystem.IsLinux()) File.SetUnixFileMode(path, mode);
            }));

            Assert.Contains("newly created private CLR FIFO lease directory", failure.Message);
            Assert.NotNull(destination);
            Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
        }
        finally
        {
            if (Directory.Exists(destination)) File.SetUnixFileMode(destination!, OwnerOnly);
        }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Open_DirectoryReplacedBetweenSnapshotAndFirstPin_PreservesBothEntries(bool descriptorStatFails)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var moved = Path.Combine(fixture.Root, "original-lease");
        var statFailure = new IOException("Directory descriptor stat failed.");
        var opens = 0;
        var descriptorProbes = 0;

        var failure = Record.Exception(() =>
        {
            using var admitted = Open(fixture.Source, beforeDirectoryOpen: path =>
            {
                if (++opens != 1) return;
                Assert.Empty(Names(path));
                Directory.Move(path, moved);
                CheckNative(MakeDirectory(path, PrivateMode));
            }, beforeDirectoryStat: (_, byDescriptor) =>
            {
                if (byDescriptor && ++descriptorProbes == 1 && descriptorStatFails) throw statFailure;
            });
        });

        Assert.NotNull(failure);
        var retained = RetainedLease(failure);
        var destination = Destination(retained);
        if (descriptorStatFails)
            Assert.Same(statFailure, Assert.IsType<AggregateException>(failure.InnerException).InnerExceptions[0]);
        Assert.False(Matches(retained));
        Assert.Throws<IOException>(retained.Dispose);
        Assert.Empty(Names(destination));
        Assert.Empty(Names(moved));
        Directory.Delete(destination);
        Directory.Delete(moved);
        retained.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Open_DirectoryPathStatFails_DoesNotPinOrAdoptAnUnidentifiedEntryOnRetry()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var statFailure = new IOException("Directory path stat failed.");
        var opens = 0;

        var failure = Record.Exception(() => Open(fixture.Source, beforeDirectoryOpen: _ => ++opens,
            beforeDirectoryStat: (_, byDescriptor) =>
            {
                Assert.False(byDescriptor);
                throw statFailure;
            }));

        Assert.NotNull(failure);
        Assert.Equal(0, opens);
        Assert.Same(statFailure, Assert.IsType<AggregateException>(failure.InnerException).InnerExceptions[0]);
        var retained = RetainedLease(failure);
        var destination = Destination(retained);
        Assert.False(Matches(retained));
        Assert.Contains("identity was not captured", Assert.Throws<IOException>(retained.Dispose).ToString());
        Assert.Empty(Names(destination));
        Directory.Delete(destination);
        retained.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Open_DirectoryPinFailsOnce_RollsBackTheCreatedDirectory(bool restrictedMode)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var pinFailure = new IOException("Directory descriptor open failed.", new Win32Exception(TooManyOpenFiles));
        var attempts = 0;

        var failure = Assert.Throws<IOException>(() => Open(fixture.Source, beforeDirectoryOpen: path =>
        {
            if (++attempts != 1) return;
            Assert.Empty(Names(path));
            throw pinFailure;
        }, beforeDirectoryStat: (path, byDescriptor) =>
        {
            if (restrictedMode && !byDescriptor && OperatingSystem.IsLinux())
                File.SetUnixFileMode(path, UnixFileMode.UserRead | UnixFileMode.UserExecute);
        }));

        Assert.Same(pinFailure, failure);
        Assert.Equal(2, attempts);
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Open_RollbackOpensReplacementAfterPathStat_DiscardsThatPinAndPreservesTheReplacement()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var pinFailure = new IOException("Directory descriptor open failed.", new Win32Exception(TooManyOpenFiles));
        var moved = Path.Combine(fixture.Root, "original-lease");
        var opens = 0;

        var failure = Record.Exception(() => Open(fixture.Source, beforeDirectoryOpen: path =>
        {
            if (++opens == 1) throw pinFailure;
            Directory.Move(path, moved);
            CheckNative(MakeDirectory(path, PrivateMode));
        }));

        Assert.NotNull(failure);
        var retained = RetainedLease(failure);
        var destination = Destination(retained);
        Assert.False(Matches(retained));
        Assert.Equal(2, opens);
        Assert.Empty(Names(destination));
        Assert.Empty(Names(moved));
        Directory.Delete(destination);
        Directory.Delete(moved);
        retained.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Theory]
    [InlineData("unchanged")]
    [InlineData("replaced")]
    [InlineData("nonprivate")]
    public void Dispose_DirectoryPinFailureRetained_RecoversOnlyTheOwnedPrivateDirectory(string state)
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        var pinFailure = new IOException("Directory descriptor open failed.", new Win32Exception(TooManyOpenFiles));
        var failure = Record.Exception(() => Open(fixture.Source, beforeDirectoryOpen: path =>
        {
            Assert.Empty(Names(path));
            throw pinFailure;
        }));
        Assert.NotNull(failure);
        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxClrAttachPipeAdmissionCleanupException",
            failure.GetType().FullName);
        Assert.Same(pinFailure, Assert.IsType<AggregateException>(failure.InnerException).InnerExceptions[0]);
        var retained = (IDisposable)failure.GetType().GetProperty("Lease", NonPublicInstance)!.GetValue(failure)!;
        var destination = Destination(retained);
        Assert.Empty(Names(destination));

        if (state == "replaced")
        {
            var moved = Path.Combine(fixture.Root, "original-lease");
            Directory.Move(destination, moved);
            CheckNative(MakeDirectory(destination, PrivateMode));

            Assert.Throws<IOException>(retained.Dispose);
            Assert.Empty(Names(destination));
            Assert.Empty(Names(moved));
            Directory.Delete(destination);
            Directory.Delete(moved);
        }
        else if (state == "nonprivate")
        {
            var nonprivateMode = OwnerOnly | UnixFileMode.GroupRead;
            File.SetUnixFileMode(destination, nonprivateMode);

            Assert.Throws<IOException>(retained.Dispose);
            Assert.Equal(nonprivateMode, File.GetUnixFileMode(destination));
            Directory.Delete(destination);
        }

        retained.Dispose();
        retained.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
        using var reopened = Open(fixture.Source);
        Assert.True(Matches(reopened));
    }

    [Fact]
    public void Recheck_OriginalReplacedWithAnotherFifo_RejectsTheNewInodeAndPreservesIt()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var lease = Open(fixture.Source);
        File.Delete(fixture.InputPath);
        fixture.CreateFifo(fixture.InputPath);

        Assert.False(Matches(lease));
        lease.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Dispose_ReplacedLeaseLink_ReportsFailureAndPreservesReplacementAndOriginals()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var lease = Open(fixture.Source);
        var destination = Destination(lease);
        var replacedLink = Path.Combine(destination, Input);
        File.Delete(replacedLink);
        File.WriteAllText(replacedLink, "replacement");

        Assert.False(Matches(lease));
        Assert.Throws<IOException>(lease.Dispose);
        Assert.Equal(new[] { Input }, Names(destination));
        Assert.Equal("replacement", File.ReadAllText(replacedLink));
        Assert.Equal(new[] { Input, Output, Path.GetFileName(destination) }, Names(fixture.Source));
        Assert.Throws<IOException>(lease.Dispose);
        File.Delete(replacedLink);
        lease.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Dispose_RenamedAndReplacedLeaseDirectory_ReportsFailureAndOnlyRemovesLinksFromPinnedDirectory()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var lease = Open(fixture.Source);
        var destination = Destination(lease);
        var moved = Path.Combine(fixture.Root, "moved");
        Directory.Move(destination, moved);
        CheckNative(MakeDirectory(destination, PrivateMode));

        Assert.False(Matches(lease));
        Assert.Throws<IOException>(lease.Dispose);
        Assert.Empty(Names(moved));
        Assert.Empty(Names(destination));
        Directory.Delete(destination);
        Directory.Move(moved, destination);
        lease.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Recheck_WholeSourceDirectoryReplaced_RefusesNamesUnderTheNewPath()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var lease = Open(fixture.Source);
        var moved = Path.Combine(fixture.Root, "original-source");
        Directory.Move(fixture.Source, moved);
        CheckNative(MakeDirectory(fixture.Source, PrivateMode));
        fixture.CreatePair();

        Assert.False(Matches(lease));
        lease.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(moved));
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    [Fact]
    public void Dispose_UnrelatedEntryInLeaseDirectory_ReportsNonemptyDirectoryAndPreservesEntry()
    {
        if (!OperatingSystem.IsLinux() || !SupportedArchitecture) return;
        using var fixture = new TempFixture();
        fixture.CreatePair();
        using var lease = Open(fixture.Source);
        var destination = Destination(lease);
        File.WriteAllText(Path.Combine(destination, "unrelated"), "preserve");

        Assert.Throws<IOException>(lease.Dispose);
        Assert.Equal(new[] { "unrelated" }, Names(destination));
        File.Delete(Path.Combine(destination, "unrelated"));
        lease.Dispose();
        Assert.Equal(new[] { Input, Output }, Names(fixture.Source));
    }

    private static bool SupportedArchitecture => RuntimeInformation.ProcessArchitecture is Architecture.X64 or Architecture.Arm64;

    private static string[] Names(string directory) => Directory.EnumerateFileSystemEntries(directory)
        .Select(path => Path.GetFileName(path)!).Order(StringComparer.Ordinal).ToArray();

    private static IDisposable Open(string path, Action<string>? beforeAdmissionRecheck = null,
        Action<string>? beforeDirectoryOpen = null, Action<string, bool>? beforeDirectoryStat = null)
    {
        try
        {
            return (IDisposable)LeaseType.GetMethod("Open", BindingFlags.Static | BindingFlags.NonPublic)!
                .Invoke(null, [path, ProcessId, StartTicks, beforeAdmissionRecheck, beforeDirectoryOpen, beforeDirectoryStat])!;
        }
        catch (TargetInvocationException failure) when (failure.InnerException is not null)
        {
            ExceptionDispatchInfo.Throw(failure.InnerException);
            throw;
        }
    }

    private static IDisposable RetainedLease(Exception failure)
    {
        Assert.Equal("NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxClrAttachPipeAdmissionCleanupException",
            failure.GetType().FullName);
        return (IDisposable)failure.GetType().GetProperty("Lease", NonPublicInstance)!.GetValue(failure)!;
    }

    private static string Destination(IDisposable lease) =>
        (string)LeaseType.GetProperty("TemporaryDirectory", NonPublicInstance)!.GetValue(lease)!;

    private static bool Matches(IDisposable lease) =>
        (bool)LeaseType.GetMethod("OriginalsAndLinksMatch", NonPublicInstance)!.Invoke(lease, null)!;

    private static void CheckNative(int result)
    {
        if (result != 0) throw new Win32Exception(Marshal.GetLastPInvokeError());
    }

    private sealed class TempFixture : IDisposable
    {
        internal TempFixture()
        {
            // Use an isolated directory on Linux tmpfs, as in LinuxRegularJsonFileTests.
            Root = $"/dev/shm/native-clr-lease-test-{Guid.NewGuid():N}";
            CheckNative(MakeDirectory(Root, PrivateMode));
            Source = Path.Combine(Root, "source");
            CheckNative(MakeDirectory(Source, PrivateMode));
        }

        internal string Root { get; }
        internal string Source { get; }
        internal string InputPath => Path.Combine(Source, Input);
        internal string OutputPath => Path.Combine(Source, Output);

        internal void CreatePair()
        {
            CreateFifo(InputPath);
            CreateFifo(OutputPath);
        }

        internal void CreateFifo(string path) => CheckNative(MakeFifo(path, PrivateMode));

        public void Dispose() => Directory.Delete(Root, recursive: true);
    }

    [DllImport("libc", EntryPoint = "mkdir", SetLastError = true)]
    private static extern int MakeDirectory([MarshalAs(UnmanagedType.LPUTF8Str)] string path, uint mode);

    [DllImport("libc", EntryPoint = "mkfifo", SetLastError = true)]
    private static extern int MakeFifo([MarshalAs(UnmanagedType.LPUTF8Str)] string path, uint mode);

    [DllImport("libc", EntryPoint = "link", SetLastError = true)]
    private static extern int Link([MarshalAs(UnmanagedType.LPUTF8Str)] string path,
        [MarshalAs(UnmanagedType.LPUTF8Str)] string newPath);
}
