using System.Text;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed record LegacyFixtureRestoreRequest(string Location, string Path, string? BaselineText, string? BaselineFile);

internal sealed record LegacyFixtureRestoreOutcome(string Path, JsonObject? Result, string? Error);

internal sealed class LegacyFixtureOutsideRootException(string path) : IOException($"Restore path outside project root: {path}");
internal sealed class LegacyFixtureBaselineReadException(Exception inner) : IOException($"fixture baseline read failed: {inner.Message}", inner);

internal sealed class LegacyFixtureRestoreExecution : IDisposable
{
    private sealed record Prepared(string Path, string? Text, string? BaselineFile);

    private static readonly UTF8Encoding StrictUtf8 = new(false, true);
    private static StringComparison PathComparison => OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
    private readonly string _projectPrefix;
    private readonly LegacyFixtureWriteScope _scope;
    private readonly Dictionary<LegacyFixtureRestoreRequest, Prepared> _requests = [];
    private HashSet<string>? _unconfirmed;

    private LegacyFixtureRestoreExecution(string projectRoot, LegacyFixtureWriteScope scope)
    {
        _scope = scope;
        _projectPrefix = Path.EndsInDirectorySeparator(projectRoot) ? projectRoot : projectRoot + Path.DirectorySeparatorChar;
    }

    internal static LegacyFixtureRestoreExecution Open(string? projectRoot)
    {
        if (projectRoot is null) throw new IOException("Project root is required for fixture restore");
        return new(projectRoot, LegacyFixtureWriteScope.Open(projectRoot));
    }

    internal void Admit(LegacyFixtureRestoreRequest request, bool confirmBaseline)
    {
        var path = Path.GetFullPath(request.Path);
        if (!path.StartsWith(_projectPrefix, PathComparison) || path.Length == _projectPrefix.Length)
            throw new LegacyFixtureOutsideRootException(request.Path);
        _scope.ValidateDestination(path);
        string? baseline = null;
        if (request.BaselineFile is { } file)
        {
            baseline = Path.GetFullPath(file);
            if (confirmBaseline)
            {
                using var reader = OpenBaseline(baseline, out baseline);
            }
        }
        _requests.Add(request, new(path, request.BaselineText, baseline));
    }

    internal static (LegacyFixtureRestoreExecution? Execution, JsonArray Errors) Prepare(string? projectRoot,
        IEnumerable<LegacyFixtureRestoreRequest> requests)
    {
        var errors = new JsonArray();
        LegacyFixtureRestoreExecution? execution = null;
        bool transferred = false;
        try
        {
            foreach (var request in requests)
            {
                try
                {
                    execution ??= Open(projectRoot);
                    execution.Admit(request, confirmBaseline: true);
                }
                catch (Exception exception) when (IsFileFailure(exception))
                {
                    errors.Add($"{request.Location}.path validation failed: {exception.Message}");
                }
            }
            if (errors.Count != 0 || execution is null) return (null, errors);
            transferred = true;
            return (execution, errors);
        }
        finally { if (!transferred) execution?.Dispose(); }
    }

    internal async Task<JsonObject> RestoreAsync(LegacyFixtureRestoreRequest request, CancellationToken cancellationToken)
    {
        var entry = _requests[request];
        if (_unconfirmed?.Contains(entry.Path) == true) throw new IOException("A previous write to this fixture is unconfirmed; do not retry automatically.");
        (LegacyFixtureBaselineSpool? Payload, string? Path) baseline = entry.Text is null
            ? await StageBaselineAsync(entry.BaselineFile!, cancellationToken).ConfigureAwait(false) : default;
        using var staged = baseline.Payload;
        byte[]? bytes = null;
        long charCount, byteCount;
        if (entry.Text is { } text)
        {
            var output = OperatingSystem.IsWindows() ? text.Replace("\n", "\r\n", StringComparison.Ordinal) : text;
            bytes = StrictUtf8.GetBytes(output);
            charCount = 0;
            foreach (var _ in text.EnumerateRunes()) charCount++;
            byteCount = ReferenceEquals(text, output) ? bytes.Length : StrictUtf8.GetByteCount(text);
        }
        else
        {
            charCount = staged!.CharacterCount;
            byteCount = staged.ByteCount;
        }

        cancellationToken.ThrowIfCancellationRequested();
        FileStream writer;
        try { writer = _scope.OpenDestination(entry.Path); }
        catch (LegacyFixtureWriteUnconfirmedException)
        {
            MarkUnconfirmed(entry.Path);
            throw;
        }
        try
        {
            await using (writer.ConfigureAwait(false))
            {
                if (staged is not null) await staged.Content.CopyToAsync(writer, CancellationToken.None).ConfigureAwait(false);
                else await writer.WriteAsync(bytes!, CancellationToken.None).ConfigureAwait(false);
                writer.SetLength(writer.Position);
                await writer.FlushAsync(CancellationToken.None).ConfigureAwait(false);
            }
        }
        catch (Exception exception) when (IsFileFailure(exception))
        {
            MarkUnconfirmed(entry.Path);
            throw new LegacyFixtureWriteUnconfirmedException("Fixture write is unconfirmed; do not retry automatically.", exception);
        }

        var result = new JsonObject
        {
            ["status"] = "PASS", ["path"] = entry.Path, ["source"] = baseline.Path is null ? "baseline_text" : "baseline_file",
            ["char_count"] = charCount, ["byte_count"] = byteCount,
        };
        if (baseline.Path is not null) result["baseline_file"] = baseline.Path;
        return result;
    }

    internal async Task<LegacyFixtureRestoreOutcome[]> RestoreCleanupAsync(LegacyFixtureRestoreRequest[] requests)
    {
        var outcomes = new LegacyFixtureRestoreOutcome[requests.Length];
        for (int index = 0; index < requests.Length; index++)
        {
            var request = requests[index];
            var path = _requests[request].Path;
            try { outcomes[index] = new(path, await RestoreAsync(request, CancellationToken.None).ConfigureAwait(false), null); }
            catch (Exception exception) when (IsFileFailure(exception))
            {
                outcomes[index] = new(path, null, exception.Message);
            }
        }
        return outcomes;
    }

    internal bool HasUnconfirmedWrite => _unconfirmed is not null;

    internal static JsonObject AdapterRefusal(string reason) => new()
    {
        ["status"] = "BLOCKED", ["reason"] = reason,
        ["requested"] = new JsonObject { ["adapter"] = "fixture.restore" },
        ["accepted"] = new JsonObject { ["adapter_names"] = new JsonArray("fixture.restore") },
        ["next_step"] = "Connect a service adapter for fixture.restore.",
    };

    private void MarkUnconfirmed(string path) =>
        (_unconfirmed ??= new(OperatingSystem.IsWindows() ? StringComparer.OrdinalIgnoreCase : StringComparer.Ordinal)).Add(path);

    private static async Task<(LegacyFixtureBaselineSpool Payload, string Path)> StageBaselineAsync(string path, CancellationToken token)
    {
        LegacyFixtureBaselineSpool? payload = null;
        try
        {
            using (var reader = OpenBaseline(path, out path))
                payload = await LegacyFixtureBaselineSpool.StageAsync(reader, token).ConfigureAwait(false);
            return (payload, path);
        }
        catch (Exception exception) when (IsFileFailure(exception))
        {
            payload?.Dispose();
            throw new LegacyFixtureBaselineReadException(exception);
        }
    }

    internal static FileStream OpenBaseline(string path, out string resolved)
    {
        if (DarwinRegularJsonFile.Supported) return DarwinRegularJsonFile.Open(path, out resolved);
        if (LinuxRegularJsonFile.Supported) return LinuxRegularJsonFile.OpenFixtureBaseline(path, out resolved);
        resolved = path;
        return NativeDbgshimCache.OpenRegularFile(path);
    }

    internal static bool IsFileFailure(Exception exception) =>
        exception is IOException or UnauthorizedAccessException or NotSupportedException or ArgumentException;

    public void Dispose() => _scope.Dispose();
}
