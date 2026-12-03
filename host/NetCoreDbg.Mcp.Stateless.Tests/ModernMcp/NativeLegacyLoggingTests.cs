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
            var type = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
                Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
                .GetType("NetCoreDbg.Mcp.Stateless.NativeLegacyLogging", throwOnError: true)!;
            using (var provider = (ILoggerProvider)Activator.CreateInstance(type, BindingFlags.Instance | BindingFlags.NonPublic,
                binder: null, args: [configured, path, stderr], culture: null)!)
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
}
