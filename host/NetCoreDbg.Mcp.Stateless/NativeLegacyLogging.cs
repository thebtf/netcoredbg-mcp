using System.Globalization;
using System.Text;
using Microsoft.Extensions.Logging;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class NativeLegacyLogging : ILoggerProvider
{
    private readonly StreamWriter? _file;
    private readonly TextWriter _stderr;
    private readonly object _gate = new();
    private bool _fileFailureReported;
    internal LogLevel Minimum { get; }

    // Opening the destination is part of startup: an unusable LOG_FILE must fail the run
    // before the host is built rather than silently drop the configured destination.
    internal NativeLegacyLogging(string? level, string? path, TextWriter stderr)
        : this(level, string.IsNullOrEmpty(path) ? null : new StreamWriter(
            new FileStream(path, FileMode.Append, FileAccess.Write, FileShare.ReadWrite | FileShare.Delete),
            new UTF8Encoding(false))
        { AutoFlush = true }, stderr)
    {
    }

    internal NativeLegacyLogging(string? level, StreamWriter? file, TextWriter stderr)
    {
        Minimum = level?.ToUpperInvariant() switch
        {
            "NOTSET" => LogLevel.Trace,
            "DEBUG" => LogLevel.Debug,
            "WARN" or "WARNING" => LogLevel.Warning,
            "ERROR" => LogLevel.Error,
            "CRITICAL" or "FATAL" => LogLevel.Critical,
            _ => LogLevel.Information,
        };
        _file = file;
        _stderr = stderr;
    }

    public ILogger CreateLogger(string categoryName) => new Sink(this, categoryName);

    private sealed class Sink(NativeLegacyLogging owner, string category) : ILogger
    {
        public IDisposable? BeginScope<TState>(TState state) where TState : notnull => null;
        public bool IsEnabled(LogLevel level) => level >= owner.Minimum && level < LogLevel.None;

        public void Log<TState>(LogLevel level, EventId id, TState state, Exception? exception, Func<TState, Exception?, string> formatter)
        {
            if (!IsEnabled(level)) return;
            var severity = level switch
            {
                LogLevel.Information => "INFO",
                LogLevel.Warning => "WARNING",
                LogLevel.Critical => "CRITICAL",
                LogLevel.Trace or LogLevel.Debug => "DEBUG",
                _ => "ERROR",
            };
            var line = $"{DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss,fff", CultureInfo.InvariantCulture)} - {category} - {severity} - {formatter(state, exception)}";
            if (exception is not null) line += Environment.NewLine + exception.GetType().Name;
            lock (owner._gate)
            {
                // The hosting pipeline turns a provider exception into a failed start or
                // stop, which would skip hosted services such as the session disposer.
                WriteIgnoringFailure(owner._stderr, line);
                if (owner._file is null) return;
                try { owner._file.WriteLine(line); }
                catch (Exception failure) when (IsDestinationFailure(failure))
                {
                    if (owner._fileFailureReported) return;
                    owner._fileFailureReported = true;
                    WriteIgnoringFailure(owner._stderr,
                        $"LOG_FILE destination failed ({failure.GetType().Name}); further file output is not reported.");
                }
            }
        }

        private static bool IsDestinationFailure(Exception failure) =>
            failure is IOException or ObjectDisposedException or InvalidOperationException;

        private static void WriteIgnoringFailure(TextWriter writer, string line)
        {
            try { writer.WriteLine(line); }
            catch (Exception failure) when (IsDestinationFailure(failure)) { }
        }
    }

    public void Dispose()
    {
        // A flush failure during shutdown must not become a failed host stop.
        try { _file?.Dispose(); }
        catch (Exception failure) when (failure is IOException or ObjectDisposedException or InvalidOperationException) { }
    }
}
