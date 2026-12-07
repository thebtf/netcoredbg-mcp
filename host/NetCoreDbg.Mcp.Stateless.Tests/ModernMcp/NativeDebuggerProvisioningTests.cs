using System.Collections;
using System.Formats.Tar;
using System.IO.Compression;
using System.Net;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class NativeDebuggerProvisioningTests
{
    private const string TestTag = "test";
    private const string Win64Asset = "netcoredbg-win64.zip";
    private const string LinuxAmd64Asset = "netcoredbg-linux-amd64.tar.gz";

    [Fact]
    public async Task VerifiedReleaseIsInstalledWithoutTouchingOtherFiles()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed", "netcoredbg");
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            var sentinel = Path.Combine(scratch, "managed", "keep.txt");
            await File.WriteAllTextAsync(sentinel, "preserve");
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive);
            using var client = new HttpClient(handler);

            var executable = await install(client, handler, WindowsPin(archive), target, CancellationToken.None);

            Assert.Equal(Path.Combine(target, "netcoredbg", "netcoredbg.exe"), executable);
            Assert.Equal("fixture-debugger", await File.ReadAllTextAsync(executable));
            Assert.Equal("fixture-library", await File.ReadAllTextAsync(Path.Combine(target, "netcoredbg", "ManagedPart.dll")));
            Assert.Equal("preserve", await File.ReadAllTextAsync(sentinel));
            Assert.Equal(1, handler.DownloadCount);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task VerifiedReleasePublishesExactFileManifest()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed");
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive);
            using var client = new HttpClient(handler);

            await install(client, handler, WindowsPin(archive), target, CancellationToken.None);

            using var receipt = JsonDocument.Parse(await File.ReadAllTextAsync(Path.Combine(target, ".native-debugger-manifest.json")));
            var root = receipt.RootElement;
            Assert.Equal(new[] { "archiveSha256", "asset", "files", "schema" },
                root.EnumerateObject().Select(property => property.Name).OrderBy(name => name, StringComparer.Ordinal).ToArray());
            Assert.Equal("netcoredbg-mcp.native-debugger-install/1", root.GetProperty("schema").GetString());
            Assert.Equal(Win64Asset, root.GetProperty("asset").GetString());
            Assert.Equal(Convert.ToHexString(SHA256.HashData(archive)).ToLowerInvariant(), root.GetProperty("archiveSha256").GetString());

            var entries = root.GetProperty("files").EnumerateArray().ToArray();
            var expected = new[]
            {
                (Path: "netcoredbg/ManagedPart.dll", Content: "fixture-library"),
                (Path: "netcoredbg/netcoredbg.exe", Content: "fixture-debugger"),
            };
            Assert.Equal(expected.Length, entries.Length);
            for (var i = 0; i < expected.Length; i++)
            {
                var entry = entries[i];
                var bytes = Encoding.UTF8.GetBytes(expected[i].Content);
                Assert.Equal(new[] { "path", "sha256", "size" },
                    entry.EnumerateObject().Select(property => property.Name).OrderBy(name => name, StringComparer.Ordinal).ToArray());
                Assert.Equal(expected[i].Path, entry.GetProperty("path").GetString());
                Assert.Equal((long)bytes.Length, entry.GetProperty("size").GetInt64());
                Assert.Equal(Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant(), entry.GetProperty("sha256").GetString());
                Assert.Equal(bytes, await File.ReadAllBytesAsync(Path.Combine(target, expected[i].Path.Replace('/', Path.DirectorySeparatorChar))));
            }
            Assert.Equal(new[] { ".native-debugger-manifest.json", "netcoredbg/ManagedPart.dll", "netcoredbg/netcoredbg.exe" },
                Directory.GetFiles(target, "*", SearchOption.AllDirectories)
                    .Select(path => Path.GetRelativePath(target, path).Replace('\\', '/'))
                    .OrderBy(path => path, StringComparer.Ordinal).ToArray());
            Assert.Equal(1, handler.RequestCount);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData("receipt-collision")]
    [InlineData("receipt-collision-uppercase")]
    [InlineData("receipt-collision-directory")]
    public async Task ReservedManifestArchiveEntryCannotPublishOrOverwriteFiles(string fault)
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed", "netcoredbg");
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            var sentinel = Path.Combine(scratch, "managed", "keep.txt");
            await File.WriteAllTextAsync(sentinel, "preserve");
            var archive = CreateArchive(fault);
            using var handler = new ReleaseHandler(archive);
            using var client = new HttpClient(handler);

            await Assert.ThrowsAsync<InvalidDataException>(() => install(client, handler, WindowsPin(archive), target, CancellationToken.None));

            Assert.Equal(1, handler.DownloadCount);
            Assert.False(Directory.Exists(target));
            Assert.False(File.Exists(Path.Combine(target, ".native-debugger-manifest.json")));
            Assert.Equal("preserve", await File.ReadAllTextAsync(sentinel));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task ApprovedAssetRedirectIsFollowed()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive, "approved-redirect");
            using var client = new HttpClient(handler);
            var executable = await install(client, handler, WindowsPin(archive), Path.Combine(scratch, "managed"), CancellationToken.None);
            Assert.Equal("fixture-debugger", await File.ReadAllTextAsync(executable));
            Assert.Equal(2, handler.RequestCount);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task ConnectingToTheArchiveDoesNotCreateAnyStagedFiles()
    {
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            using var handler = new PendingHeaders();
            using var client = new HttpClient(handler);
            using var cancel = new CancellationTokenSource(TimeSpan.FromSeconds(5));
            var install = InstallerType().GetMethod("InstallAsync", BindingFlags.Static | BindingFlags.NonPublic)!;
            var operation = (Task<string>)install.Invoke(null, [client, Path.Combine(scratch, "managed"), "linux-amd64", cancel.Token])!;
            await handler.Connected.Task.WaitAsync(cancel.Token);
            Assert.Empty(Directory.EnumerateFileSystemEntries(scratch));
            await cancel.CancelAsync();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => operation);
            Assert.Empty(Directory.EnumerateFileSystemEntries(scratch));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    private sealed class PendingHeaders : HttpMessageHandler
    {
        internal readonly TaskCompletionSource Connected = new(TaskCreationOptions.RunContinuationsAsynchronously);
        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken token)
        {
            Connected.SetResult();
            return new TaskCompletionSource<HttpResponseMessage>(TaskCreationOptions.RunContinuationsAsynchronously).Task.WaitAsync(token);
        }
    }

    [Fact]
    public async Task ClientDeadlineCancelsStalledResponseBody()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        var archive = CreateArchive();
        using var handler = new ReleaseHandler(archive, "archive-stall");
        using var client = new HttpClient(handler) { Timeout = TimeSpan.FromSeconds(1) };
        var target = Path.Combine(scratch, "managed");
        try
        {
            var operation = install(client, handler, WindowsPin(archive), target, CancellationToken.None);
            var entered = await Task.WhenAny(handler.BodyReadStarted, operation, Task.Delay(TimeSpan.FromSeconds(10)));
            if (!ReferenceEquals(entered, handler.BodyReadStarted))
            {
                handler.ReleaseStall();
                try { await operation; } catch (Exception) { }
                Assert.Fail("The fixture did not reach the response body.");
            }
            var completed = await Task.WhenAny(operation, Task.Delay(TimeSpan.FromSeconds(10)));
            if (!ReferenceEquals(completed, operation))
            {
                handler.ReleaseStall();
                try { await operation; } catch (Exception) { }
                Assert.Fail("The response body exceeded the configured setup deadline.");
            }
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => operation);
            Assert.Equal(1, handler.RequestCount);
            Assert.False(Directory.Exists(target));
            Assert.False(File.Exists(Path.Combine(target, ".native-debugger-manifest.json")));
            Assert.Empty(Directory.GetDirectories(scratch, ".netcoredbg-stage-*"));
        }
        finally
        {
            handler.ReleaseStall();
            await ModernMcpScratchDirectory.DeleteAsync(scratch);
        }
    }


    [Fact]
    public void SetupClassifiesInvalidReleaseDataAsReportable()
    {
        var assembly = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeSetup");
        Assert.NotNull(type);
        var predicate = type!.GetMethod("IsReportableFailure", BindingFlags.Static | BindingFlags.NonPublic);
        Assert.NotNull(predicate);
        Assert.True((bool)predicate!.Invoke(null, [new InvalidDataException("invalid release")])!);
    }

    [Fact]
    public async Task ShimReadIsSizedFromTheChargedLengthAndRejectsAChangedFile()
    {
        var type = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.NativeDbgshimCache", throwOnError: true)!;
        var read = type.GetMethod("ReadBounded", BindingFlags.Static | BindingFlags.NonPublic, null,
            [typeof(FileStream), typeof(long), typeof(int)], null);
        Assert.NotNull(read);
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var path = Path.Combine(scratch, "shim.bin");
            byte[] content = [7, 8, 9, 10];
            await File.WriteAllBytesAsync(path, content);
            using (var stream = File.OpenRead(path))
            {
                // The charged length is what the scan budget already accounted for, so the
                // same value reads exactly those bytes and nothing more.
                var bytes = Assert.IsType<byte[]>(read!.Invoke(null, [stream, (long)content.Length, 1024]));
                Assert.Equal(content, bytes);
            }

            using (var stream = File.OpenRead(path))
            {
                // A length that no longer matches the charged one is a changed file: it
                // fails instead of allocating for whatever size is observed now.
                var failure = Assert.Throws<System.Reflection.TargetInvocationException>(
                    () => read!.Invoke(null, [stream, (long)content.Length + 1, 1024]));
                Assert.IsType<IOException>(failure.InnerException);
                Assert.Contains("changed", failure.InnerException!.Message, StringComparison.OrdinalIgnoreCase);
            }

            using (var stream = File.OpenRead(path))
            {
                var failure = Assert.Throws<System.Reflection.TargetInvocationException>(
                    () => read!.Invoke(null, [stream, (long)content.Length, 2]));
                Assert.IsType<IOException>(failure.InnerException);
                Assert.Contains("size limit", failure.InnerException!.Message, StringComparison.OrdinalIgnoreCase);
            }
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData("digest")]
    [InlineData("missing-digest")]
    [InlineData("missing-assets")]
    [InlineData("wrong-assets")]
    [InlineData("missing-digest-property")]
    [InlineData("wrong-tag")]
    [InlineData("wrong-size-type")]
    [InlineData("traversal")]
    [InlineData("symlink")]
    [InlineData("duplicate")]
    [InlineData("oversize")]
    [InlineData("foreign-url")]
    [InlineData("foreign-redirect")]
    public async Task InvalidReleaseNeverPublishesAnInstallation(string fault)
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed", "netcoredbg");
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            var archive = CreateArchive(fault);
            using var handler = new ReleaseHandler(archive, fault);
            using var client = new HttpClient(handler);

            await Assert.ThrowsAsync<InvalidDataException>(() => install(client, handler, WindowsPin(archive), target, CancellationToken.None));

            Assert.False(Directory.Exists(target));
            Assert.False(File.Exists(Path.Combine(target, ".native-debugger-manifest.json")));
            Assert.False(File.Exists(Path.Combine(scratch, "managed", "escape.txt")));
            if (fault == "foreign-url") Assert.Equal(0, handler.DownloadCount);
            if (fault == "foreign-redirect") Assert.Equal(1, handler.RequestCount);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task ExistingDestinationIsNeverReplacedOrDownloadedOver()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "netcoredbg");
            Directory.CreateDirectory(target);
            var sentinel = Path.Combine(target, "existing.txt");
            await File.WriteAllTextAsync(sentinel, "preserve");
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive);
            using var client = new HttpClient(handler);

            await Assert.ThrowsAsync<IOException>(() => install(client, handler, WindowsPin(archive), target, CancellationToken.None));

            Assert.Equal("preserve", await File.ReadAllTextAsync(sentinel));
            Assert.Equal(0, handler.RequestCount);
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Theory]
    [InlineData("win64", "3.2.0-1092", "netcoredbg-win64.zip")]
    [InlineData("linux-amd64", "3.2.0-1092", "netcoredbg-linux-amd64.tar.gz")]
    [InlineData("linux-arm64", "3.2.0-1092", "netcoredbg-linux-arm64.tar.gz")]
    [InlineData("osx-arm64", "3.2.0-1092", "netcoredbg-osx-arm64.zip")]
    [InlineData("osx-amd64", "3.1.3-1062", "netcoredbg-osx-amd64.tar.gz")]
    public async Task ColdSetupUsesOnlyThePinnedArchiveAndRefusesUnverifiedBytes(string platform, string tag, string asset)
    {
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            using var handler = new ReleaseHandler(CreateArchive(), assetKey: asset, tag: tag);
            using var client = new HttpClient(handler);
            var target = Path.Combine(scratch, "managed");
            var method = InstallerType().GetMethod("InstallAsync", BindingFlags.Static | BindingFlags.NonPublic)!;
            await Assert.ThrowsAsync<InvalidDataException>(() => (Task<string>)method.Invoke(null, [client, target, platform, CancellationToken.None])!);
            Assert.Equal(1, handler.RequestCount);
            Assert.Equal(1, handler.DownloadCount);
            Assert.False(Directory.Exists(target));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public void PinnedReleasesMatchOfficialPublishedAssets()
    {
        var type = InstallerType();
        var field = type.GetField("Pinned", BindingFlags.Static | BindingFlags.NonPublic);
        Assert.NotNull(field);
        var entries = Assert.IsAssignableFrom<IDictionary>(field!.GetValue(null));
        var expected = new Dictionary<string, (string Tag, string Asset, string Executable, bool IsTar, long Size, string Sha256)>(StringComparer.Ordinal)
        {
            ["win64"] = ("3.2.0-1092", "netcoredbg-win64.zip", "netcoredbg.exe", false, 3524161,
                "3c410a45fa502415203a94fcb88654af65bf8e3dac158a5527a722e7a6b9274a"),
            ["linux-amd64"] = ("3.2.0-1092", "netcoredbg-linux-amd64.tar.gz", "netcoredbg", true, 3510717,
                "080eb3b2d2152465f599d3b33d1ee6e747794e11cc0a3773ec689f5e5f2c5afa"),
            ["linux-arm64"] = ("3.2.0-1092", "netcoredbg-linux-arm64.tar.gz", "netcoredbg", true, 3424271,
                "065ff49badec8a695dbea2de6ab6a330c774a191e426a217ab8cc05250627ccb"),
            ["osx-arm64"] = ("3.2.0-1092", "netcoredbg-osx-arm64.zip", "netcoredbg", false, 3389504,
                "f4fa33b3ff874910cc184b4bb3b9c56d0abdf5c6521cee0b144d7c6e4a6e59ea"),
            ["osx-amd64"] = ("3.1.3-1062", "netcoredbg-osx-amd64.tar.gz", "netcoredbg", true, 3479468,
                "49459b066836b6a452f418501d7ecab57bcd7e60d8464faac21ff70b496b8634"),
        };
        Assert.Equal(expected.Count, entries.Count);
        foreach (var (key, value) in expected)
        {
            Assert.True(entries.Contains(key), $"Missing pinned release for '{key}'.");
            var actual = entries[key]!;
            var actualType = actual.GetType();
            Assert.Equal(value.Tag, actualType.GetProperty("Tag")!.GetValue(actual));
            Assert.Equal(value.Asset, actualType.GetProperty("AssetName")!.GetValue(actual));
            Assert.Equal(value.Executable, actualType.GetProperty("Executable")!.GetValue(actual));
            Assert.Equal(value.IsTar, actualType.GetProperty("IsTar")!.GetValue(actual));
            Assert.Equal(value.Size, actualType.GetProperty("Size")!.GetValue(actual));
            Assert.Equal(value.Sha256, actualType.GetProperty("Sha256")!.GetValue(actual));
            Assert.DoesNotContain(":", value.Sha256, StringComparison.Ordinal);
            Assert.Equal(64, value.Sha256.Length);
        }
    }

    [Theory]
    [InlineData(true, false, false, Architecture.X64, "win64")]
    [InlineData(true, false, false, Architecture.Arm64, null)]
    [InlineData(false, true, false, Architecture.X64, "linux-amd64")]
    [InlineData(false, true, false, Architecture.Arm64, "linux-arm64")]
    [InlineData(false, true, false, Architecture.Arm, null)]
    [InlineData(false, false, true, Architecture.X64, "osx-amd64")]
    [InlineData(false, false, true, Architecture.Arm64, "osx-arm64")]
    [InlineData(false, false, false, Architecture.X64, null)]
    public void AssetResolutionCoversEveryPinnedTarget(bool windows, bool linux, bool macos, Architecture architecture, string? expected)
    {
        var type = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.NativeSetup");
        Assert.NotNull(type);
        var method = type!.GetMethod("AssetFor", BindingFlags.Static | BindingFlags.NonPublic);
        Assert.NotNull(method);
        Assert.Equal(expected, method!.Invoke(null, [windows, linux, macos, architecture]));
    }

    [Theory]
    [InlineData(null)]
    [InlineData("link")]
    [InlineData("duplicate")]
    public async Task TarEntriesAreValidatedAndExecutableModePreserved(string? fault)
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed");
            var archive = CreateTar(fault);
            using var handler = new ReleaseHandler(archive, assetKey: LinuxAmd64Asset);
            using var client = new HttpClient(handler);
            if (fault is not null)
            {
                await Assert.ThrowsAsync<InvalidDataException>(() => install(client, handler, LinuxPin(archive), target, CancellationToken.None));
                Assert.False(Directory.Exists(target));
            }
            else
            {
                var executable = await install(client, handler, LinuxPin(archive), target, CancellationToken.None);
                Assert.Equal("fixture-debugger", await File.ReadAllTextAsync(executable));
                if (!OperatingSystem.IsWindows()) Assert.NotEqual(0, (int)(File.GetUnixFileMode(executable) & UnixFileMode.UserExecute));
            }
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task CancellationDoesNotPublish()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed");
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive);
            using var client = new HttpClient(handler);
            using var cancellation = new CancellationTokenSource();
            cancellation.Cancel();
            await Assert.ThrowsAnyAsync<OperationCanceledException>(() => install(client, handler, WindowsPin(archive), target, cancellation.Token));
            Assert.False(Path.Exists(target));
            Assert.False(File.Exists(Path.Combine(target, ".native-debugger-manifest.json")));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task DestinationCreatedDuringDownloadIsPreserved()
    {
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        try
        {
            var target = Path.Combine(scratch, "managed");
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive, onDownload: () =>
            {
                Directory.CreateDirectory(target);
                File.WriteAllText(Path.Combine(target, "sentinel"), "preserve");
            });
            using var client = new HttpClient(handler);
            await Assert.ThrowsAsync<IOException>(() => install(client, handler, WindowsPin(archive), target, CancellationToken.None));
            Assert.Equal("preserve", await File.ReadAllTextAsync(Path.Combine(target, "sentinel")));
        }
        finally { await ModernMcpScratchDirectory.DeleteAsync(scratch); }
    }

    [Fact]
    public async Task CleanupFailureAfterPublicationReportsTheInstalledPath()
    {
        if (!OperatingSystem.IsWindows()) return;
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        FileStream? heldFile = null;
        try
        {
            var target = Path.Combine(scratch, "managed");
            var archive = CreateArchive();
            using var handler = new ReleaseHandler(archive, onDownload: () =>
            {
                var staging = Assert.Single(Directory.GetDirectories(scratch, ".netcoredbg-stage-*"));
                heldFile = new FileStream(Path.Combine(staging, "held-by-fixture"), FileMode.CreateNew,
                    FileAccess.ReadWrite, FileShare.ReadWrite);
            });
            using var client = new HttpClient(handler);

            var error = await Assert.ThrowsAnyAsync<IOException>(() => install(client, handler, WindowsPin(archive), target, CancellationToken.None));

            var executable = Path.Combine(target, "netcoredbg", "netcoredbg.exe");
            Assert.True(File.Exists(executable));
            Assert.Contains("installed", error.Message, StringComparison.OrdinalIgnoreCase);
            Assert.Contains(executable, error.Message, StringComparison.OrdinalIgnoreCase);
            Assert.Equal(executable, error.GetType().GetProperty("ExecutablePath")?.GetValue(error));
        }
        finally
        {
            heldFile?.Dispose();
            await ModernMcpScratchDirectory.DeleteAsync(scratch);
        }
    }

    [Fact]
    public async Task CleanupFailureBeforePublicationReportsTheStagingPath()
    {
        if (!OperatingSystem.IsWindows()) return;
        var install = VerifiedInstaller();
        var scratch = ModernMcpScratchDirectory.Create();
        FileStream? heldFile = null;
        try
        {
            var target = Path.Combine(scratch, "managed");
            var archive = CreateArchive("traversal");
            string? staging = null;
            using var handler = new ReleaseHandler(archive, "traversal", onDownload: () =>
            {
                staging = Assert.Single(Directory.GetDirectories(scratch, ".netcoredbg-stage-*"));
                heldFile = new FileStream(Path.Combine(staging, "held-by-fixture"), FileMode.CreateNew,
                    FileAccess.ReadWrite, FileShare.ReadWrite);
            });
            using var client = new HttpClient(handler);

            var error = await Assert.ThrowsAsync<AggregateException>(() => install(client, handler, WindowsPin(archive), target, CancellationToken.None));

            Assert.NotNull(staging);
            Assert.Equal(staging, error.Data["StagingPath"]);
            Assert.False(Directory.Exists(target));
            Assert.True(Directory.Exists(staging));
        }
        finally
        {
            heldFile?.Dispose();
            await ModernMcpScratchDirectory.DeleteAsync(scratch);
        }
    }

    private static byte[] CreateTar(string? fault)
    {
        using var output = new MemoryStream();
        using (var gzip = new GZipStream(output, CompressionMode.Compress, leaveOpen: true))
        using (var tar = new TarWriter(gzip, leaveOpen: true))
        {
            void FileEntry(string name)
            {
                var entry = new PaxTarEntry(TarEntryType.RegularFile, name)
                {
                    DataStream = new MemoryStream(Encoding.UTF8.GetBytes("fixture-debugger")),
                    Mode = UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute,
                };
                tar.WriteEntry(entry);
                entry.DataStream!.Dispose();
            }
            FileEntry("netcoredbg/netcoredbg");
            if (fault == "duplicate") FileEntry("netcoredbg/netcoredbg");
            if (fault == "link") tar.WriteEntry(new PaxTarEntry(TarEntryType.SymbolicLink, "netcoredbg/link") { LinkName = "../escape" });
        }
        return output.ToArray();
    }

    // Pin for a fixture archive: tag TestTag keeps the fixture URLs and layout production-shaped
    // while the size and digest come from the bytes the fixture handler actually serves.
    private static object WindowsPin(byte[] archive) => Pin(TestTag, Win64Asset, "netcoredbg.exe", false, archive);

    private static object LinuxPin(byte[] archive) => Pin(TestTag, LinuxAmd64Asset, "netcoredbg", true, archive);

    private static object Pin(string tag, string asset, string executable, bool isTar, byte[] archive) =>
        Activator.CreateInstance(InstallerType().GetNestedType("PinnedRelease", BindingFlags.NonPublic | BindingFlags.Public)!,
            [tag, asset, executable, isTar, (long)archive.Length, Convert.ToHexString(SHA256.HashData(archive)).ToLowerInvariant()])!;

    private static Type InstallerType()
    {
        var type = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.NativeDebuggerInstaller");
        Assert.NotNull(type);
        return type!;
    }

    private static Func<HttpClient, ReleaseHandler, object, string, CancellationToken, Task<string>> VerifiedInstaller()
    {
        var method = InstallerType().GetMethod("InstallVerifiedAsync", BindingFlags.Static | BindingFlags.NonPublic)!;
        return (client, handler, release, target, cancellation) =>
            (Task<string>)method.Invoke(null, [client, release, handler.Metadata(), target, cancellation])!;
    }

    private static byte[] CreateArchive(string? fault = null)
    {
        using var output = new MemoryStream();
        using (var archive = new ZipArchive(output, ZipArchiveMode.Create, leaveOpen: true))
        {
            WriteEntry(archive, "netcoredbg/netcoredbg.exe", "fixture-debugger");
            WriteEntry(archive, "netcoredbg/ManagedPart.dll", "fixture-library");
            if (fault == "duplicate") WriteEntry(archive, "netcoredbg/netcoredbg.exe", "duplicate");
            if (fault == "traversal") WriteEntry(archive, "../escape.txt", "escape");
            if (fault == "receipt-collision") WriteEntry(archive, ".native-debugger-manifest.json", "archive-controlled");
            if (fault == "receipt-collision-uppercase") WriteEntry(archive, ".NATIVE-DEBUGGER-MANIFEST.JSON", "archive-controlled");
            if (fault == "receipt-collision-directory") WriteEntry(archive, ".native-debugger-manifest.json/nested", "archive-controlled");
            if (fault == "symlink")
            {
                var entry = archive.CreateEntry("netcoredbg/link");
                entry.ExternalAttributes = unchecked((int)0xA1FF0000);
                using var stream = new StreamWriter(entry.Open());
                stream.Write("../escape.txt");
            }
        }
        return output.ToArray();
    }

    private static void WriteEntry(ZipArchive archive, string name, string content)
    {
        using var stream = new StreamWriter(archive.CreateEntry(name).Open());
        stream.Write(content);
    }

    private sealed class ReleaseHandler(byte[] archive, string? fault = null, string assetKey = Win64Asset,
        string tag = TestTag, Action? onDownload = null) : HttpMessageHandler
    {
        internal int RequestCount { get; private set; }
        internal int DownloadCount { get; private set; }
        private readonly StalledStream _stall = new();
        internal Task BodyReadStarted => _stall.Started;
        internal void ReleaseStall() => _stall.Release();

        private string AssetUrl => "https://github.com/Samsung/netcoredbg/releases/download/" + tag + "/" + assetKey;

        internal JsonElement Metadata()
        {
            if (fault is "missing-assets" or "wrong-assets")
                return JsonSerializer.SerializeToElement(fault == "missing-assets" ? new { } : (object)new { assets = new { } });
            var asset = new Dictionary<string, object?>
            {
                ["name"] = assetKey,
                ["browser_download_url"] = fault == "foreign-url" ? "https://foreign.invalid/archive.zip" : AssetUrl,
                ["size"] = fault == "wrong-size-type" ? "invalid" : fault == "oversize" ? 300L * 1024 * 1024 : archive.Length,
                ["digest"] = fault == "missing-digest" ? null : "sha256:" + (fault == "digest" ? new string('0', 64) : Convert.ToHexString(SHA256.HashData(archive)).ToLowerInvariant()),
            };
            if (fault == "missing-digest-property") asset.Remove("digest");
            return JsonSerializer.SerializeToElement(new { tag_name = fault == "wrong-tag" ? "unexpected" : tag, assets = new[] { asset } });
        }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
        {
            RequestCount++;
            var assetUrl = AssetUrl;
            var url = request.RequestUri!.AbsoluteUri;
            if (url == assetUrl)
            {
                DownloadCount++;
                if (fault == "archive-stall")
                    return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new StreamContent(_stall) });
                if (fault is "foreign-redirect" or "approved-redirect")
                {
                    var redirect = new HttpResponseMessage(HttpStatusCode.Redirect);
                    redirect.Headers.Location = new Uri(fault == "foreign-redirect"
                        ? "https://foreign.invalid/escape" : "https://release-assets.githubusercontent.com/fixture");
                    return Task.FromResult(redirect);
                }
                HttpContent content = onDownload is null ? new ByteArrayContent(archive) : new StreamContent(new ObservedBody(archive, onDownload));
                return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = content });
            }
            if (url == "https://release-assets.githubusercontent.com/fixture" && fault == "approved-redirect")
                return Task.FromResult(new HttpResponseMessage(HttpStatusCode.OK) { Content = new ByteArrayContent(archive) });
            throw new InvalidOperationException("Unexpected network destination in controlled fixture.");
        }
    }
    private sealed class ObservedBody(byte[] bytes, Action firstRead) : MemoryStream(bytes, writable: false)
    {
        public override ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            if (Position == 0) firstRead();
            return base.ReadAsync(buffer, cancellationToken);
        }
    }

    private sealed class StalledStream : Stream
    {
        private readonly TaskCompletionSource<bool> _release = new(TaskCreationOptions.RunContinuationsAsynchronously);
        private readonly TaskCompletionSource<bool> _started = new(TaskCreationOptions.RunContinuationsAsynchronously);
        internal Task Started => _started.Task;
        internal void Release() => _release.TrySetResult(true);
        public override bool CanRead => true;
        public override bool CanSeek => false;
        public override bool CanWrite => false;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => throw new NotSupportedException(); set => throw new NotSupportedException(); }
        public override void Flush() => throw new NotSupportedException();
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
        public override void Write(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override async ValueTask<int> ReadAsync(Memory<byte> buffer, CancellationToken cancellationToken = default)
        {
            _started.TrySetResult(true);
            await _release.Task.WaitAsync(cancellationToken);
            return 0;
        }
    }
}
