using System.Diagnostics;
using System.Buffers;
using System.Reflection.PortableExecutable;
using System.Text;
using System.Text.Json;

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

    internal static bool TryCreatePlan(string projectRoot, string? project, string? configuration,
        out DapBuildPlan? plan, out bool missingProject)
    {
        plan = null;
        missingProject = false;
        if (string.IsNullOrWhiteSpace(project) || project.Contains('\0') ||
            configuration is not ("Debug" or "Release")) return false;
        try
        {
            var root = Path.TrimEndingDirectorySeparator(Path.GetFullPath(projectRoot));
            if (IsNetworkOrDevicePath(root) || IsNetworkOrDevicePath(project) || !Directory.Exists(root)) return false;
            var path = Path.GetFullPath(project);
            if (HasReparsePoint(path)) return false;
            plan = new DapBuildPlan(root, path, configuration);
            return true;
        }
        catch (Exception exception) when (exception is FileNotFoundException or DirectoryNotFoundException)
        {
            missingProject = true;
            return false;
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
                if (File.Exists(dll) && File.Exists(runtimeConfig) &&
                    (!OperatingSystem.IsWindows() || !IsSelfContainedAppHost(path, dll, runtimeConfig))) path = dll;
            }
            resolved = path;
            return true;
        }
        catch (Exception exception) when (exception is ArgumentException or IOException or UnauthorizedAccessException or NotSupportedException)
        {
            return false;
        }
    }

    private static bool IsSelfContainedAppHost(string executable, string assembly, string runtimeConfig)
    {
        try
        {
            var bytes = LegacyLaunchSummary.ReadBoundedProjectFile(runtimeConfig);
            var preamble = Encoding.UTF8.Preamble;
            using var config = JsonDocument.Parse(bytes.AsMemory(bytes.AsSpan().StartsWith(preamble) ? preamble.Length : 0));
            var root = config.RootElement;
            if (root.ValueKind != JsonValueKind.Object || !root.TryGetProperty("runtimeOptions", out var options) ||
                options.ValueKind != JsonValueKind.Object || options.TryGetProperty("framework", out _) ||
                options.TryGetProperty("frameworks", out _) || !options.TryGetProperty("includedFrameworks", out var frameworks) ||
                frameworks.ValueKind != JsonValueKind.Array) return false;

            var names = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var framework in frameworks.EnumerateArray())
            {
                if (framework.ValueKind != JsonValueKind.Object || !framework.TryGetProperty("name", out var name) ||
                    name.ValueKind != JsonValueKind.String || name.GetString() is not { Length: > 0 } frameworkName ||
                    !names.Add(frameworkName) || !framework.TryGetProperty("version", out var version) ||
                    version.ValueKind != JsonValueKind.String) return false;
                var text = version.GetString().AsSpan();
                var suffix = text.IndexOfAny('-', '+');
                if (!Version.TryParse(suffix < 0 ? text : text[..suffix], out var parsed) || parsed.Build < 0 ||
                    suffix == text.Length - 1) return false;
            }
            return names.Contains("Microsoft.NETCore.App") && IsLooseAppHost(executable, Path.GetFileName(assembly));
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or
            JsonException or BadImageFormatException or System.Security.SecurityException)
        {
            return false;
        }
    }

    private static unsafe bool IsLooseAppHost(string executable, string assemblyName)
    {
        const int maximumSectionBytes = 1024 * 1024;
        // The SDK's apphost locator has an eight-byte bundle offset followed by its signature.
        // A zero offset identifies the loose apphost, not a single-file bundle.
        ReadOnlySpan<byte> looseMarker =
        [
            0, 0, 0, 0, 0, 0, 0, 0,
            0x8b, 0x12, 0x02, 0xb9, 0x6a, 0x61, 0x20, 0x38, 0x72, 0x7b, 0x93, 0x02, 0x14, 0xd7, 0xa0, 0x32,
            0x13, 0xf5, 0xb9, 0xe6, 0xef, 0xae, 0x33, 0x18, 0xee, 0x3b, 0x2d, 0xce, 0x24, 0xb3, 0x6a, 0xae,
        ];
        using var stream = NativeDbgshimCache.OpenRegularFile(executable);
        using var image = new PEReader(stream);
        var headers = image.PEHeaders;
        if (headers.PEHeader is null || headers.IsDll || headers.CorHeader is not null) return false;
        var markerFound = false;
        var bindingFound = false;
        foreach (var section in headers.SectionHeaders)
        {
            if ((section.SectionCharacteristics & SectionCharacteristics.MemWrite) == 0 ||
                section.SizeOfRawData is <= 0 or > maximumSectionBytes) continue;
            var block = image.GetSectionData(section.VirtualAddress);
            var data = new ReadOnlySpan<byte>(block.Pointer, block.Length);
            markerFound |= data.IndexOf(looseMarker) >= 0;
            bindingFound |= HasAppHostBinding(data, assemblyName);
            if (markerFound && bindingFound) return true;
        }
        return false;
    }

    private static bool HasAppHostBinding(ReadOnlySpan<byte> data, string assemblyName)
    {
        // The SDK writes the UTF-8 DLL name into the apphost's zero-padded 1 KiB binding field.
        const int bindingBytes = 1024;
        while (data.Length >= bindingBytes)
        {
            var start = data.IndexOfAnyExcept((byte)0);
            if (start < 0 || data.Length - start < bindingBytes) return false;
            data = data[start..];
            var end = data.IndexOf((byte)0);
            if (end < 0) return false;
            if (end < bindingBytes && data[end..bindingBytes].IndexOfAnyExcept((byte)0) < 0 &&
                string.Equals(Encoding.UTF8.GetString(data[..end]), assemblyName, StringComparison.OrdinalIgnoreCase)) return true;
            data = data[(end + 1)..];
        }
        return false;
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
