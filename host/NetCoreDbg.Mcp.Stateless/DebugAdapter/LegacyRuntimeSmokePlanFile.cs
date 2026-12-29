using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using YamlDotNet.Core;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed record LegacyRuntimeSmokePlanFile(JsonObject? Plan, JsonObject Source, string? Error)
{
    private const int MaximumBytes = 16 * 1024 * 1024;
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);
    private static readonly SemaphoreSlim PlanReader = new(1, 1);
    private static readonly LinuxFileObservationOwnership PlanOwnership = new();

    internal static async Task<LegacyRuntimeSmokePlanFile> ReadAsync(string? project, string requested, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        if (project is null)
            return Failure(requested, "plan_path validation failed: project root is not resolved");

        string path;
        try { path = Path.GetFullPath(requested); }
        catch (Exception exception) when (exception is ArgumentException or NotSupportedException or IOException)
        { return Failure(requested, "plan_path validation failed: path is not an ordinary workspace file"); }

        string text;
        try
        {
            byte[] content;
            if (LinuxRegularJsonFile.Supported)
            {
                await PlanReader.WaitAsync(token).ConfigureAwait(false);
                try
                {
                    var worker = new LinuxFileObservationSession(PlanOwnership);
                    await using (worker)
                        content = await worker.ObservePlanAsync(path, MaximumBytes, project, token).ConfigureAwait(false);
                    if (worker.CleanupFailure is { } reason) return Failure(path, $"plan_path read failed: {reason}");
                }
                finally { PlanReader.Release(); }
            }
            else
            {
                using var root = PinnedFrameSourceRoot.TryOpen(project);
                if (root is null) return Failure(requested, "plan_path validation failed: project root is not available for scoped reads");
                using var source = root.OpenFile(path, MaximumBytes);
                var length = source.Length;
                if (length > MaximumBytes) return Failure(path, "plan_path read failed: file exceeds the read limit");
                content = new byte[(int)length];
                await source.ReadExactlyAsync(content, token).ConfigureAwait(false);
                if (source.ReadByte() != -1) return Failure(path, "plan_path read failed: file changed during the read");
            }
            token.ThrowIfCancellationRequested();
            text = StrictUtf8.GetString(content);
        }
        catch (LinuxFileObservationTimeoutException timeout)
        { return Failure(path, $"plan_path read failed: {timeout.Message}"); }
        catch (DecoderFallbackException)
        { return Failure(path, "plan_path UTF-8 decode failed: invalid UTF-8 bytes"); }
        catch (ArgumentException exception)
        { return Failure(requested, $"plan_path validation failed: {exception.Message}"); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or EntryPointNotFoundException)
        { return Failure(path, "plan_path read failed: the workspace file could not be read"); }

        token.ThrowIfCancellationRequested();
        var format = Format(path);
        JsonNode? plan;
        try
        {
            if (format == "yaml") plan = LegacyRuntimeSmokeYaml.Parse(text, token);
            else
            {
                using var document = JsonDocument.Parse(text);
                plan = ReadJson(document.RootElement, token);
            }
        }
        catch (JsonException) when (format == "json")
        { return Failure(path, "plan_path JSON parse failed: invalid JSON document"); }
        catch (YamlException)
        { return Failure(path, "plan_path YAML parse failed: invalid YAML document"); }
        catch (InvalidDataException) when (format == "yaml")
        { return Failure(path, "plan_path YAML parse failed: unsupported or excessive YAML data"); }
        return plan is JsonObject map ? new(map, Provenance(path), null)
            : Failure(path, $"plan_path {format.ToUpperInvariant()} root must be an object");
    }

    private static JsonNode? ReadJson(JsonElement element, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        if (element.ValueKind == JsonValueKind.Object)
        {
            var map = new JsonObject();
            foreach (var property in element.EnumerateObject()) map[property.Name] = ReadJson(property.Value, token);
            return map;
        }
        if (element.ValueKind == JsonValueKind.Array)
        {
            var array = new JsonArray();
            foreach (var item in element.EnumerateArray()) array.Add(ReadJson(item, token));
            return array;
        }
        return element.ValueKind == JsonValueKind.Null ? null : JsonValue.Create(element.Clone());
    }

    private static string Format(string path)
    {
        var suffix = Path.GetExtension(path.AsSpan());
        return suffix.Equals(".yaml", StringComparison.OrdinalIgnoreCase) || suffix.Equals(".yml", StringComparison.OrdinalIgnoreCase)
            ? "yaml" : "json";
    }

    private static JsonObject Provenance(string path) => new() { ["kind"] = "file", ["path"] = path, ["format"] = Format(path) };
    private static LegacyRuntimeSmokePlanFile Failure(string path, string message) => new(null, Provenance(path), message);
}
