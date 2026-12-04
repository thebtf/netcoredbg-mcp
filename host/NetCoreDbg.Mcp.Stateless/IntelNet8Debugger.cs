using System.Runtime.Versioning;
using System.Security.Cryptography;
using System.Text.Json;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless;

internal static class IntelNet8Debugger
{
    private const string Manifest = "NetCoreDbg.Mcp.Stateless.IntelNet8Debugger.json";
    private const string Receipt = ".native-debugger-manifest.json";
    private const string Shim = "libdbgshim.dylib";
    private const string Executable = "netcoredbg";
    private const int MaxMetadata = 128 * 1024;
    private static readonly Lazy<Layout> Pins = new(LoadPins);

    private sealed record FilePin(long Size, string Sha256, int Mode);
    private sealed record Layout(string Directory, string Version, string ArchiveHash, Dictionary<string, FilePin> Stock,
        Dictionary<string, FilePin> Companion);

    [SupportedOSPlatformGuard("macos")]
    internal static bool IsPackaged
    {
        get
        {
#if NETCOREDBG_INTEL_NET8_BUNDLE
            return OperatingSystem.IsMacOS() && System.Runtime.InteropServices.RuntimeInformation.ProcessArchitecture ==
                System.Runtime.InteropServices.Architecture.X64;
#else
            return false;
#endif
        }
    }

    internal static string CompanionVersion => Pins.Value.Version;

    internal static string? Select(string debuggerPath, string target, IReadOnlyDictionary<string, string?>? environment,
        CancellationToken cancellationToken)
    {
        if (!IsPackaged || !Path.IsPathFullyQualified(debuggerPath)) return null;
        var home = LegacyDebuggerDiscovery.GetHomeDirectory();
        if (string.IsNullOrWhiteSpace(home) || !Path.IsPathFullyQualified(home)) return null;
        var managed = Path.Combine(Path.GetFullPath(home), ".netcoredbg-mcp", "netcoredbg");
        var original = Path.Combine(managed, Executable);
        if (!string.Equals(debuggerPath, Path.Combine(original, Executable), StringComparison.Ordinal)) return null;

        var pins = Pins.Value;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            using var config = ReadMetadata(Path.ChangeExtension(target, ".runtimeconfig.json"));
            using var development = ReadDevelopmentMetadata(Path.ChangeExtension(target, ".runtimeconfig.dev.json"));
            if (!RequestsNet8(config.RootElement, development?.RootElement, Variable("DOTNET_ROLL_FORWARD", environment),
                    Variable("DOTNET_ROLL_FORWARD_ON_NO_CANDIDATE_FX", environment),
                    Variable("DOTNET_ROLL_FORWARD_TO_PRERELEASE", environment))) return null;
            if (!HasOrdinaryAncestors(original) || !StockReceiptMatches(managed, pins) ||
                !MatchesFiles(original, pins.Stock, cancellationToken)) return null;
        }
        catch (Exception exception) when (Unavailable(exception)) { return null; }

        var companion = Path.Combine(AppContext.BaseDirectory, pins.Directory);
        try
        {
            if (HasOrdinaryAncestors(companion) && MatchesFiles(companion, pins.Companion, cancellationToken))
                return Path.Combine(companion, Executable);
        }
        catch (Exception exception) when (Unavailable(exception))
        {
            throw new InvalidDataException("The packaged Intel .NET 8 debugger could not be verified.", exception);
        }
        throw new InvalidDataException("The packaged Intel .NET 8 debugger could not be verified.");
    }

    private static string? Variable(string name, IReadOnlyDictionary<string, string?>? overrides) =>
        overrides?.TryGetValue(name, out var value) == true ? value : Environment.GetEnvironmentVariable(name);

    internal static bool RequestsNet8(JsonElement config, JsonElement? development, string? rollForward,
        string? oldRollForward, string? prerelease)
    {
        if ((rollForward is { Length: > 0 } && !SameMajor(rollForward)) ||
            oldRollForward is { Length: > 0 } and not ("0" or "1") ||
            prerelease is { Length: > 0 } and not "0" || !Unambiguous(config) ||
            !config.TryGetProperty("runtimeOptions", out var options) || !Unambiguous(options) || !SameMajorPolicy(options) ||
            options.TryGetProperty("includedFrameworks", out _) ||
            (development is { } sidecar && !DevelopmentKeepsMajor(sidecar))) return false;
        var single = options.TryGetProperty("framework", out var framework);
        var multiple = options.TryGetProperty("frameworks", out var frameworks);
        if (single == multiple) return false;
        if (single) return Framework8(framework) == "Microsoft.NETCore.App";
        if (frameworks.ValueKind != JsonValueKind.Array) return false;
        var names = new HashSet<string>(StringComparer.Ordinal);
        foreach (var item in frameworks.EnumerateArray())
        {
            if (Framework8(item) is not { } name || !names.Add(name)) return false;
        }
        return names.Contains("Microsoft.NETCore.App");
    }

    private static string? Framework8(JsonElement framework) =>
        Unambiguous(framework) && SameMajorPolicy(framework) && framework.TryGetProperty("name", out var name) &&
        name.ValueKind == JsonValueKind.String && framework.TryGetProperty("version", out var raw) &&
        raw.ValueKind == JsonValueKind.String && Version.TryParse(raw.GetString(), out var version) &&
        version.Major == 8 && version.Build >= 0 ? name.GetString() : null;

    private static bool SameMajorPolicy(JsonElement element) =>
        (!element.TryGetProperty("rollForward", out var policy) ||
         (policy.ValueKind == JsonValueKind.String && SameMajor(policy.GetString()))) &&
        (!element.TryGetProperty("rollForwardOnNoCandidateFx", out var legacy) ||
         (legacy.ValueKind == JsonValueKind.Number && legacy.TryGetInt32(out var value) && value is 0 or 1));

    private static bool SameMajor(string? policy) =>
        string.Equals(policy, "Disable", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(policy, "LatestPatch", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(policy, "Minor", StringComparison.OrdinalIgnoreCase) ||
        string.Equals(policy, "LatestMinor", StringComparison.OrdinalIgnoreCase);

    private static bool Unambiguous(JsonElement element)
    {
        if (element.ValueKind != JsonValueKind.Object) return false;
        var names = new HashSet<string>(StringComparer.Ordinal);
        foreach (var property in element.EnumerateObject()) if (!names.Add(property.Name)) return false;
        return true;
    }

    private static bool DevelopmentKeepsMajor(JsonElement config) =>
        Unambiguous(config) && (!config.TryGetProperty("runtimeOptions", out var options) ||
            (Unambiguous(options) && SameMajorPolicy(options) && !options.TryGetProperty("framework", out _) &&
             !options.TryGetProperty("frameworks", out _) && !options.TryGetProperty("includedFrameworks", out _)));

    private static JsonDocument? ReadDevelopmentMetadata(string path)
    {
        try { _ = File.GetAttributes(path); }
        catch (Exception exception) when (exception is FileNotFoundException or DirectoryNotFoundException) { return null; }
        return ReadMetadata(path);
    }

    private static JsonDocument ReadMetadata(string path)
    {
        using var stream = UnixShimFile.Open(path);
        var length = stream.Length;
        if (length <= 0 || length > MaxMetadata) throw new InvalidDataException("Unexpected debugger metadata size.");
        var bytes = new byte[(int)length];
        stream.ReadExactly(bytes);
        if (stream.ReadByte() != -1) throw new InvalidDataException("Debugger metadata changed while reading it.");
        return JsonDocument.Parse(bytes);
    }

    private static bool HasOrdinaryAncestors(string path)
    {
        for (DirectoryInfo? directory = new(path); directory is not null; directory = directory.Parent)
        {
            if ((directory.Attributes & FileAttributes.ReparsePoint) != 0 || !directory.Exists) return false;
        }
        return true;
    }

    private static bool StockReceiptMatches(string directory, Layout pins)
    {
        using var receipt = ReadMetadata(Path.Combine(directory, Receipt));
        var metadata = receipt.RootElement;
        if (metadata.GetProperty("schema").GetString() != "netcoredbg-mcp.native-debugger-install/1" ||
            metadata.GetProperty("asset").GetString() != "netcoredbg-osx-amd64.tar.gz" ||
            metadata.GetProperty("archiveSha256").GetString() != pins.ArchiveHash) return false;
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var file in metadata.GetProperty("files").EnumerateArray())
        {
            var name = file.GetProperty("path").GetString();
            if (name is null || !name.StartsWith("netcoredbg/", StringComparison.Ordinal) || !seen.Add(name) ||
                !pins.Stock.TryGetValue(name["netcoredbg/".Length..], out var pin) ||
                file.GetProperty("size").GetInt64() != pin.Size || file.GetProperty("sha256").GetString() != pin.Sha256) return false;
        }
        return seen.Count == pins.Stock.Count;
    }

    [SupportedOSPlatform("macos")]
    private static bool MatchesFiles(string directory, Dictionary<string, FilePin> expected, CancellationToken token)
    {
        if (Directory.EnumerateFileSystemEntries(directory).Take(expected.Count + 1).Count() != expected.Count) return false;
        Span<byte> buffer = stackalloc byte[8192];
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        foreach (var (name, pin) in expected)
        {
            token.ThrowIfCancellationRequested();
            var path = Path.Combine(directory, name);
            using var file = UnixShimFile.Open(path);
            if (file.Length != pin.Size || (int)File.GetUnixFileMode(path) != pin.Mode) return false;
            var remaining = pin.Size;
            while (remaining > 0)
            {
                token.ThrowIfCancellationRequested();
                var length = (int)Math.Min(remaining, buffer.Length);
                file.ReadExactly(buffer[..length]);
                hash.AppendData(buffer[..length]);
                remaining -= length;
            }
            if (file.ReadByte() != -1 || !string.Equals(Convert.ToHexString(hash.GetHashAndReset()), pin.Sha256,
                    StringComparison.OrdinalIgnoreCase)) return false;
        }
        return true;
    }

    private static bool Unavailable(Exception exception) => exception is IOException or UnauthorizedAccessException or
        JsonException or InvalidDataException or InvalidOperationException or KeyNotFoundException or FormatException;

    private static Layout LoadPins()
    {
        using var resource = typeof(IntelNet8Debugger).Assembly.GetManifestResourceStream(Manifest)
            ?? throw new InvalidDataException("Missing Intel debugger publisher pins.");
        using var document = JsonDocument.Parse(resource);
        var root = document.RootElement;
        static FilePin Parse(JsonElement value) => new(value.GetProperty("size").GetInt64(),
            value.GetProperty("sha256").GetString()!, value.GetProperty("mode").GetInt32());
        var stock = root.GetProperty("stockFiles").EnumerateObject().ToDictionary(x => x.Name, x => Parse(x.Value), StringComparer.Ordinal);
        var companion = new Dictionary<string, FilePin>(stock, StringComparer.Ordinal)
        {
            [Shim] = Parse(root.GetProperty("shimPackage").GetProperty("file")),
        };
        foreach (var property in root.GetProperty("notices").EnumerateObject()) companion.Add(property.Name, Parse(property.Value));
        return new(root.GetProperty("directory").GetString()!, root.GetProperty("version").GetString()!,
            root.GetProperty("archive").GetProperty("sha256").GetString()!, stock, companion);
    }
}
