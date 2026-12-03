using System.Reflection;
using Microsoft.Extensions.Logging;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

public sealed class NativeLegacyLoggingTests
{
    [Theory]
    [InlineData(null, LogLevel.Information)]
    [InlineData("invalid", LogLevel.Information)]
    [InlineData("notset", LogLevel.Trace)]
    [InlineData("debug", LogLevel.Debug)]
    [InlineData("warn", LogLevel.Warning)]
    [InlineData("warning", LogLevel.Warning)]
    [InlineData("error", LogLevel.Error)]
    [InlineData("fatal", LogLevel.Critical)]
    [InlineData("critical", LogLevel.Critical)]
    public void KeepsPriorBytesAndWritesOnlySelectedLevelsToBothDestinations(string? configured, LogLevel minimum)
    {
        var path = Path.GetTempFileName();
        try
        {
            File.WriteAllText(path, "existing\n");
            using var stderr = new StringWriter();
            using (var provider = ProviderByPath(configured, path, stderr))
            {
                var logger = provider.CreateLogger("scope");
                foreach (var level in Enum.GetValues<LogLevel>())
                    logger.Log(level, "message at level {Marker}", (int)level);
            }
            var text = stderr.ToString();
            Assert.Equal("existing\n" + text, File.ReadAllText(path));
            foreach (var level in Enum.GetValues<LogLevel>())
                Assert.Equal(level >= minimum && level != LogLevel.None,
                    text.Contains($"message at level {(int)level}", StringComparison.Ordinal));
        }
        finally { File.Delete(path); }
    }

    [Fact]
    public void FailingFileDestinationKeepsStderrOutputAndReportsTheFailureOnce()
    {
        using var file = new FullDiskStream();
        using var stderr = new StringWriter();
        var writer = new StreamWriter(file, new System.Text.UTF8Encoding(false)) { AutoFlush = true };
        file.Failing = true;
        using (var provider = ProviderByWriter("information", writer, stderr))
        {
            var logger = provider.CreateLogger("scope");
            logger.LogInformation("first");
            logger.LogInformation("second");
            logger.LogInformation("third");
        }

        var text = stderr.ToString();
        foreach (var message in new[] { "first", "second", "third" })
            Assert.Contains(message, text, StringComparison.Ordinal);
        Assert.Equal(1, Occurrences(text, "LOG_FILE destination failed"));
        Assert.Equal(3, file.WriteAttempts);
    }

    [Fact]
    public void DisposingAnUnflushableDestinationDoesNotThrow()
    {
        using var file = new FullDiskStream();
        var writer = new StreamWriter(file, new System.Text.UTF8Encoding(false));
        var provider = ProviderByWriter("information", writer, new StringWriter());
        provider.CreateLogger("scope").LogInformation("buffered until dispose");
        file.Failing = true;

        provider.Dispose();

        Assert.True(file.Disposed);
    }

    [Fact]
    public void ConstructionStillReportsAnUnusableDestination()
    {
        var directory = Path.Combine(Path.GetTempPath(), "ncd-log-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(directory);
        try
        {
            var error = Assert.Throws<TargetInvocationException>(() => ProviderByPath("information", directory, new StringWriter()));
            Assert.True(error.InnerException is IOException or UnauthorizedAccessException);
        }
        finally { Directory.Delete(directory); }
    }

    [Fact]
    public void FailingDiagnosticDestinationDoesNotMarkCleanupUnconfirmed()
    {
        var registryType = RegistryType();
        var constructor = registryType.GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
            types: [typeof(string), typeof(Func<CancellationToken, Task<string>>), typeof(Action<string>)], modifiers: null);
        Assert.NotNull(constructor);
        var registry = constructor!.Invoke([null,
            (Func<CancellationToken, Task<string>>)(_ => Task.FromResult(string.Empty)),
            (Action<string>)(_ => throw new IOException("controlled diagnostic failure"))]);
        var report = registryType.GetMethod("ReportProvisioningDiagnostic",
            BindingFlags.Instance | BindingFlags.NonPublic);
        Assert.NotNull(report);

        report!.Invoke(registry, ["Debugger provisioning returned a path; an installation may have been published."]);

        var failure = registryType.GetField("_startCleanupFailure", BindingFlags.Instance | BindingFlags.NonPublic);
        Assert.NotNull(failure);
        Assert.Null(failure!.GetValue(registry));
    }

    private static int Occurrences(string text, string fragment)
    {
        var count = 0;
        for (var index = text.IndexOf(fragment, StringComparison.Ordinal); index >= 0;
             index = text.IndexOf(fragment, index + fragment.Length, StringComparison.Ordinal))
            count++;
        return count;
    }

    private static ILoggerProvider ProviderByPath(string? configured, string path, TextWriter stderr) =>
        CreateProvider([typeof(string), typeof(string), typeof(TextWriter)], [configured, path, stderr]);

    private static ILoggerProvider ProviderByWriter(string? configured, StreamWriter? writer, TextWriter stderr) =>
        CreateProvider([typeof(string), typeof(StreamWriter), typeof(TextWriter)], [configured, writer, stderr]);

    private static ILoggerProvider CreateProvider(Type[] signature, object?[] arguments)
    {
        var constructor = ProviderType().GetConstructor(BindingFlags.Instance | BindingFlags.NonPublic, binder: null,
            types: signature, modifiers: null);
        Assert.NotNull(constructor);
        return (ILoggerProvider)constructor!.Invoke(arguments);
    }

    private static Type ProviderType() =>
        Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.NativeLegacyLogging", throwOnError: true)!;

    private static Type RegistryType() =>
        Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
            Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
            .GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", throwOnError: true)!;

    /// <summary>A destination that fails every write the way a full file system does.</summary>
    private sealed class FullDiskStream : Stream
    {
        internal int WriteAttempts { get; private set; }
        internal bool Failing { get; set; }
        internal bool Disposed { get; private set; }

        public override void Write(byte[] buffer, int offset, int count)
        {
            if (!Failing) return;
            WriteAttempts++;
            throw new IOException("controlled full disk");
        }

        public override void Write(ReadOnlySpan<byte> buffer)
        {
            if (!Failing) return;
            WriteAttempts++;
            throw new IOException("controlled full disk");
        }

        public override void Flush()
        {
            if (!Failing) return;
            throw new IOException("controlled full disk");
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing) Disposed = true;
            base.Dispose(disposing);
        }

        public override bool CanRead => false;
        public override bool CanSeek => false;
        public override bool CanWrite => true;
        public override long Length => throw new NotSupportedException();
        public override long Position { get => 0; set => throw new NotSupportedException(); }
        public override int Read(byte[] buffer, int offset, int count) => throw new NotSupportedException();
        public override long Seek(long offset, SeekOrigin origin) => throw new NotSupportedException();
        public override void SetLength(long value) => throw new NotSupportedException();
    }
}
