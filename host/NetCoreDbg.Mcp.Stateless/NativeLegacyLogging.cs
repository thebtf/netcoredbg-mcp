using System.Globalization;
using System.Text;
using Microsoft.Extensions.Logging;

namespace NetCoreDbg.Mcp.Stateless;

internal sealed class NativeLegacyLogging : ILoggerProvider
{
    private readonly StreamWriter? _file;
    private readonly TextWriter _stderr;
    private readonly object _gate = new();
    internal LogLevel Minimum { get; }

    internal NativeLegacyLogging(string? level, string? path, TextWriter stderr)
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
        _stderr = stderr;
        if (!string.IsNullOrEmpty(path))
            _file = new StreamWriter(new FileStream(path, FileMode.Append, FileAccess.Write,
                FileShare.ReadWrite | FileShare.Delete), new UTF8Encoding(false))
            { AutoFlush = true };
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
                owner._stderr.WriteLine(line);
                owner._file?.WriteLine(line);
            }
        }
    }

    public void Dispose() => _file?.Dispose();
}
