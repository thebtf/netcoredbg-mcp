using System.Text.Json;
using System.Text.Json.Nodes;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

/// <summary>
/// Client-facing launch/restart metadata: application type, the redacted launch environment and
/// the released guidance text. Reads the resolved program's runtime files and the selected shim.
/// </summary>
internal static class LegacyLaunchSummary
{
    private const int MaximumProjectFileBytes = 16 * 1024 * 1024;
    private const string AvaloniaDesktopPrefix = "Avalonia.Desktop/";
    private static readonly string[] GuiFrameworkMarkers = ["Microsoft.WindowsDesktop.App", "Avalonia"];

    internal static (string? AppType, string? Warning) ReadMetadata(
        string programPath, string? debuggerPath, CancellationToken cancellationToken)
    {
        try
        {
            var program = Path.GetFullPath(programPath);
            var directory = Path.GetDirectoryName(program)!;
            var stem = Path.GetFileNameWithoutExtension(program);
            var runtimeConfig = Path.Combine(directory, stem + ".runtimeconfig.json");
            var reportShim = OperatingSystem.IsWindows() && debuggerPath is not null;
            if (cancellationToken.IsCancellationRequested) return default;
            var (appType, targetMajor) = ReadRuntimeConfig(runtimeConfig, reportShim);
            if (cancellationToken.IsCancellationRequested) return default;
            if (appType != "gui" && ReadDeps(directory, stem) == "gui") appType = "gui";
            if (cancellationToken.IsCancellationRequested) return default;
            var warning = targetMajor is not null ? DescribeShimMismatch(targetMajor,
                LegacyLaunchCompatibility.ShimMajorForDirectory(Path.GetDirectoryName(debuggerPath!), MaximumProjectFileBytes)) : null;
            return (appType, warning);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException
            or ArgumentException or NotSupportedException or System.Security.SecurityException)
        {
            return default;
        }
    }

    internal static string? StartMessage(string? appType) => appType == "gui"
        ? "GUI application detected. Let the window fully load before setting breakpoints."
        : null;

    internal static string RestartMessage(string? appType) => appType == "gui"
        ? "Debug session restarted. GUI app detected — wait for window before setting breakpoints."
        : "Debug session restarted.";

    internal static string? DescribeShimMismatch(int? targetMajor, int? shimMajor) =>
        targetMajor is { } target && shimMajor is { } shim && target != shim
            ? $"dbgshim.dll version mismatch: dbgshim is v{shim}.x but target is .NET {target}. " +
              "This may cause E_NOINTERFACE (0x80004002) errors in get_call_stack."
            : null;

    internal static JsonObject BuildLaunchData(
        string program, string? appType, string? warning, DapLaunchProfileMetadata? metadata)
    {
        var data = new JsonObject { ["success"] = true, ["program"] = program };
        if (warning is not null) data["warning"] = warning;
        data["app_type"] = appType;
        if (metadata is not null)
        {
            data["launch_environment"] = new JsonObject
            {
                ["source"] = metadata.Source,
                ["profile"] = metadata.Profile,
                ["path"] = metadata.Path,
                ["variable_names"] = new JsonArray(
                    metadata.VariableNames.Select(static name => (JsonNode?)JsonValue.Create(name)).ToArray()),
                ["applied_count"] = metadata.AppliedCount,
            };
        }
        return data;
    }

    internal static JsonObject BuildRestartData(string program, string? appType, string? warning)
    {
        var data = new JsonObject { ["success"] = true, ["program"] = program };
        if (warning is not null) data["warning"] = warning;
        data["app_type"] = appType;
        return data;
    }

    private static (string? AppType, int? TargetMajor) ReadRuntimeConfig(string path, bool reportShim)
    {
        try
        {
            using var stream = OpenProjectFile(path);
            var bytes = ReadBounded(stream);
            var preamble = System.Text.Encoding.UTF8.Preamble;
            var hasBom = bytes.AsSpan().StartsWith(preamble);
            // Only the former stream-based shim probe accepted a BOM.
            if (hasBom && !reportShim) return default;
            using var document = JsonDocument.Parse(bytes.AsMemory(hasBom ? preamble.Length : 0));
            if (document.RootElement.ValueKind != JsonValueKind.Object ||
                !document.RootElement.TryGetProperty("runtimeOptions", out var options) ||
                options.ValueKind != JsonValueKind.Object) return default;
            var appType = hasBom ? null : IsGuiRuntime(options) ? "gui" : "console";
            return (appType, reportShim ? LegacyLaunchCompatibility.TargetRuntimeMajor(options) : null);
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException
            or JsonException or ArgumentException or NotSupportedException or System.Security.SecurityException)
        {
            return default;
        }
    }

    private static bool IsGuiRuntime(JsonElement options)
    {
        if (options.TryGetProperty("framework", out var framework) &&
            framework.ValueKind == JsonValueKind.Object && NamesGuiFramework(framework)) return true;
        if (options.TryGetProperty("frameworks", out var frameworks) && frameworks.ValueKind == JsonValueKind.Array)
        {
            foreach (var entry in frameworks.EnumerateArray())
                if (entry.ValueKind == JsonValueKind.Object && NamesGuiFramework(entry)) return true;
        }
        return false;
    }

    private static string? ReadDeps(string directory, string stem)
    {
        try
        {
            var path = Path.Combine(directory, stem + ".deps.json");
            using var stream = OpenProjectFile(path);
            using var document = JsonDocument.Parse(ReadBounded(stream));
            if (document.RootElement.ValueKind != JsonValueKind.Object ||
                !document.RootElement.TryGetProperty("targets", out var targets) ||
                targets.ValueKind != JsonValueKind.Object) return null;
            foreach (var target in targets.EnumerateObject())
            {
                if (target.Value.ValueKind != JsonValueKind.Object) continue;
                foreach (var dependency in target.Value.EnumerateObject())
                    if (dependency.Name.StartsWith(AvaloniaDesktopPrefix, StringComparison.Ordinal)) return "gui";
            }
            return null;
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException
            or JsonException or ArgumentException or NotSupportedException or System.Security.SecurityException)
        {
            return null;
        }
    }

    private static bool NamesGuiFramework(JsonElement entry) =>
        entry.TryGetProperty("name", out var name) && name.ValueKind == JsonValueKind.String &&
        name.GetString() is { } value && GuiFrameworkMarkers.Any(marker => value.Contains(marker, StringComparison.Ordinal));

    private static FileStream OpenProjectFile(string path) =>
        new(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete, 1, FileOptions.SequentialScan);

    private static byte[] ReadBounded(Stream stream)
    {
        var length = stream.Length;
        if (length > MaximumProjectFileBytes) throw new IOException("Project file exceeds the bound.");
        var bytes = new byte[(int)length];
        stream.ReadExactly(bytes);
        if (stream.Length != length) throw new IOException("Project file changed while reading.");
        return bytes;
    }
}
