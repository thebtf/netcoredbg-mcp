using System.Diagnostics;
using System.Buffers;
using System.Text;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed record DapBuildCommandResult(int ExitCode, string Stdout, string Stderr);
internal sealed record DapBuildPlan(string ProjectRoot, string ProjectPath, string Configuration);
internal sealed record DapBuildResult(string Stage, DapBuildCommandResult Command, string[] CommandLine, string WorkingDirectory, double DurationMs);

internal sealed class DapBuildCleanupException(string message, Exception innerException) : Exception(message, innerException) { }

internal static class DapBuildOutput
{
    internal const int MaximumRetainedCharacters = 5_000_000;
    private const int ReadBufferSize = 8192;

    /// <summary>
    /// Retains the bounded tail of one build stream and, when asked, reports every complete line to
    /// <paramref name="lineObserver"/> at the moment it is read. The retained text is unchanged by
    /// observation, and nothing is replayed after the stream ends.
    /// </summary>
    internal static async Task<string> ReadAsync(Stream stream, Func<string, bool, Task>? lineObserver = null,
        bool standardError = false)
    {
        using var reader = new StreamReader(stream, Encoding.UTF8, detectEncodingFromByteOrderMarks: true, ReadBufferSize, leaveOpen: true);
        var buffer = ArrayPool<char>.Shared.Rent(ReadBufferSize);
        var chunks = new Queue<string>();
        var framer = lineObserver is null ? null : new BuildLineFramer();
        var retained = 0;
        try
        {
            int count;
            while ((count = await reader.ReadAsync(buffer.AsMemory(0, ReadBufferSize)).ConfigureAwait(false)) != 0)
            {
                chunks.Enqueue(new string(buffer, 0, count));
                retained += count;
                while (chunks.Count > 1 && retained - chunks.Peek().Length >= MaximumRetainedCharacters)
                    retained -= chunks.Dequeue().Length;
                if (framer is null) continue;
                framer.Frame(buffer, count);
                foreach (var line in framer.Framed)
                    await lineObserver!(line, standardError).ConfigureAwait(false);
            }

            if (framer is not null && framer.Complete(out var trailing))
                await lineObserver!(trailing, standardError).ConfigureAwait(false);

            var skipped = Math.Max(0, retained - MaximumRetainedCharacters);
            var result = new StringBuilder(retained - skipped);
            foreach (var chunk in chunks)
            {
                var start = Math.Min(skipped, chunk.Length);
                skipped -= start;
                result.Append(chunk, start, chunk.Length - start);
            }
            return result.ToString();
        }
        finally
        {
            ArrayPool<char>.Shared.Return(buffer);
        }
    }

    /// <summary>
    /// Frames one decoded build stream into the lines the released reader reports: split on
    /// <c>\n</c>, a trailing <c>\r</c> removed, empty lines kept, and a final unterminated line
    /// reported when the stream ends. A line that runs past the released ten thousand character
    /// bound is cut there with the same marker, and the rest of it is discarded until its newline.
    /// </summary>
    internal sealed class BuildLineFramer
    {
        internal const int MaximumLineCharacters = 10_000;
        private const string TruncationMarker = "...[truncated]";

        private readonly StringBuilder _line = new();
        private readonly List<string> _framed = [];
        private bool _discarding;

        internal List<string> Framed => _framed;

        internal void Frame(char[] buffer, int count)
        {
            _framed.Clear();
            for (var index = 0; index < count; index++)
            {
                var character = buffer[index];
                // The released reader bounds the decoded line including its terminator, so a line
                // reaching the bound is cut here even when the next character ends it.
                if (!_discarding && _line.Length == MaximumLineCharacters)
                {
                    _line.Append(TruncationMarker);
                    _discarding = true;
                }

                if (character == '\n')
                {
                    _framed.Add(TrimLineEnding(_line.ToString()));
                    _line.Clear();
                    _discarding = false;
                    continue;
                }

                if (_discarding) continue;
                _line.Append(character);
            }
        }

        internal bool Complete(out string trailing)
        {
            // The frame loop already bounded the line, including one the stream ended without
            // terminating: its next character would have been past the bound.
            var complete = _line.Length != 0;
            trailing = complete ? TrimLineEnding(_line.ToString()) : string.Empty;
            _line.Clear();
            _discarding = false;
            return complete;
        }

        private static string TrimLineEnding(string line) => line.TrimEnd('\r');
    }
}

internal static class DapBuildCoordinator
{
    private static readonly TimeSpan CommandTimeout = TimeSpan.FromSeconds(150);
    private static readonly string[] LockErrors =
    [
        "MSB3021", "MSB3026", "MSB3027", "being used by another process",
        "The process cannot access the file", "because it is being used by another process",
    ];

    internal static bool TryCreatePlan(string projectRoot, string? project, string? configuration, out DapBuildPlan? plan)
    {
        plan = null;
        if (string.IsNullOrWhiteSpace(project) || project.Contains('\0') ||
            configuration is not ("Debug" or "Release")) return false;
        try
        {
            var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(projectRoot));
            if (IsNetworkOrDevicePath(root) || IsNetworkOrDevicePath(project) || !Directory.Exists(root)) return false;
            var path = Path.GetFullPath(project);
            if ((!File.Exists(path) && !Directory.Exists(path)) || HasReparsePoint(path)) return false;
            plan = new DapBuildPlan(root, path, configuration);
            return true;
        }
        catch (Exception exception) when (exception is ArgumentException or IOException or UnauthorizedAccessException or NotSupportedException)
        {
            return false;
        }
    }

    internal static bool TryNormalizeProgram(string program, out string? normalized)
    {
        normalized = null;
        try
        {
            var path = Path.GetFullPath(program);
            var extension = Path.GetExtension(path);
            if (!extension.Equals(".dll", StringComparison.OrdinalIgnoreCase) && !extension.Equals(".exe", StringComparison.OrdinalIgnoreCase)) return false;
            normalized = path;
            return true;
        }
        catch (Exception exception) when (exception is ArgumentException or IOException or UnauthorizedAccessException or NotSupportedException)
        {
            return false;
        }
    }

    internal static bool IsValidDirectoryPath(string path)
    {
        try { _ = Path.GetFullPath(path); return true; }
        catch (Exception exception) when (exception is ArgumentException or IOException or UnauthorizedAccessException or NotSupportedException) { return false; }
    }

    internal static bool TryResolveBuiltProgram(string program, out string? resolved)
    {
        resolved = null;
        try
        {
            var path = program;
            var extension = Path.GetExtension(path);
            if (!File.Exists(path) ||
                (!extension.Equals(".dll", StringComparison.OrdinalIgnoreCase) && !extension.Equals(".exe", StringComparison.OrdinalIgnoreCase)))
                return false;
            if (extension.Equals(".exe", StringComparison.OrdinalIgnoreCase))
            {
                var dll = Path.ChangeExtension(path, ".dll");
                var runtimeConfig = Path.ChangeExtension(path, ".runtimeconfig.json");
                if (File.Exists(dll) && File.Exists(runtimeConfig)) path = dll;
            }
            resolved = path;
            return true;
        }
        catch (Exception exception) when (exception is ArgumentException or IOException or UnauthorizedAccessException or NotSupportedException)
        {
            return false;
        }
    }

    internal static async Task<DapBuildResult> BuildAsync(DapBuildPlan plan, CancellationToken cancellationToken,
        Action<string>? stageStarted = null, Func<string, bool, Task>? lineObserver = null)
    {
        var dotnet = DapLaunchEnvironment.FindExecutable("dotnet")
            ?? throw new FileNotFoundException("The dotnet host is unavailable.");
        var stage = "restore";
        string[] args = ["restore", plan.ProjectPath, "--interactive", "false", "--disable-build-servers", "-p:UseSharedCompilation=false"];
        var timer = Stopwatch.StartNew();
        stageStarted?.Invoke(stage);
        var result = await RunAsync(dotnet, args, plan.ProjectRoot, cancellationToken, lineObserver).ConfigureAwait(false);
        if (result.ExitCode != 0) return new DapBuildResult(stage, result, [dotnet, .. args], plan.ProjectRoot, timer.Elapsed.TotalMilliseconds);

        stage = "build";
        args = ["build", plan.ProjectPath, "-c", plan.Configuration, "--disable-build-servers", "-p:UseSharedCompilation=false"];
        timer.Restart();
        stageStarted?.Invoke(stage);
        for (var attempt = 0; ; attempt++)
        {
            result = await RunAsync(dotnet, args, plan.ProjectRoot, cancellationToken, lineObserver).ConfigureAwait(false);
            if (result.ExitCode == 0 || attempt >= 2 || !IsFileLockFailure(result)) break;
            await Task.Delay(TimeSpan.FromSeconds(attempt + 1), cancellationToken).ConfigureAwait(false);
        }
        return new DapBuildResult(stage, result, [dotnet, .. args], plan.ProjectRoot, timer.Elapsed.TotalMilliseconds);
    }

    private static Task<DapBuildCommandResult> RunAsync(string executable, IReadOnlyList<string> arguments, string root,
        CancellationToken cancellationToken, Func<string, bool, Task>? lineObserver) =>
        OperatingSystem.IsWindows()
            ? DapBuildWindowsRunner.RunAsync(executable, arguments, root, CommandTimeout, cancellationToken, lineObserver)
            : DapBuildUnixRunner.RunAsync(executable, arguments, root, CommandTimeout, cancellationToken, lineObserver);

    private static bool IsFileLockFailure(DapBuildCommandResult result) =>
        LockErrors.Any(pattern => result.Stdout.Contains(pattern, StringComparison.Ordinal) || result.Stderr.Contains(pattern, StringComparison.Ordinal));

    private static bool IsNetworkOrDevicePath(string path) =>
        path.Replace('/', '\\').StartsWith("\\\\", StringComparison.Ordinal);

    private static bool HasReparsePoint(string path)
    {
        for (var current = path; current is not null; current = Path.GetDirectoryName(current))
            if ((File.GetAttributes(current) & FileAttributes.ReparsePoint) != 0) return true;
        return false;
    }
}
