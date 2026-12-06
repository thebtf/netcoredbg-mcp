using System.Diagnostics;
using System.Globalization;
using System.Numerics;
using System.Text.Json;
using System.Text.RegularExpressions;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal static class LegacyLaunchCompatibility
{
    private static readonly Regex VersionPattern = new(@"^(\d+)\.(\d+)\.(\d+)(?:\.(\d+))?", RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);
    private sealed record VersionValue(string Text, int Major);
    private sealed record TargetEvidence(string? Version, int? Major, string Path, string? Source, string Status);
    private sealed record ActiveEvidence(string? Version, int? Major, string? Path, string Source, string Status);
    private sealed record CandidateEvidence(string? Version, int? Major, string? Path, string? Provenance, string Selection, string Status);

    internal static object Inspect(string projectRoot, string program, string? debuggerPath)
    {
        var targetPath = ResolveProgram(projectRoot, program, out var linksResolved);

        var target = InspectTarget(targetPath);
        var active = InspectActive(debuggerPath);
        var intelPackaged = IntelNet8Debugger.IsPackaged;
        var candidate = intelPackaged
            ? InspectIntelCandidate(targetPath, debuggerPath)
            : target.Major is { } major ? InspectCandidate(major) : new CandidateEvidence(null, null, null, null, "not_attempted", "not_attempted");
        var (verdict, compatible, warning) = Decide(target.Status, target.Major, active.Status, active.Major,
            candidate.Status, candidate.Path is not null);
        if (intelPackaged && target.Status == "known")
        {
            var adjacentMatches = active.Status == "known" && target.Major == active.Major;
            verdict = adjacentMatches ? "compatible" : "unknown";
            compatible = adjacentMatches ? true : null;
            warning = candidate.Status switch
            {
                "available" => "The packaged Intel .NET 8 debugger is eligible for the current inputs. Build output and launch profile environment may change selection; the loaded shim is not verified.",
                "invalid_package" => "The packaged Intel .NET 8 debugger could not be verified and will not be launched for these inputs.",
                _ => "No packaged Intel .NET 8 debugger was selected for the inspected inputs; the loaded shim is not verified.",
            };
        }
        if (!Path.IsPathFullyQualified(program))
            warning = (warning is null ? "" : warning + " ") + "The diagnostic resolves a relative program against the project root; native launch resolves it against the server working directory.";
        if (linksResolved)
            warning = (warning is null ? "" : warning + " ") + "The diagnostic resolves links; native pre-build launch may resolve them differently.";

        return new
        {
            verdict,
            program = targetPath,
            targetRuntime = new { version = target.Version, major = target.Major, runtimeconfigPath = target.Path, source = target.Source, status = target.Status },
            activeDbgshim = new { version = active.Version, major = active.Major, path = active.Path, source = active.Source, status = active.Status },
            cachedCandidate = new { version = candidate.Version, major = candidate.Major, path = candidate.Path, provenance = candidate.Provenance, selection = candidate.Selection, status = candidate.Status },
            compatible,
            // Native launch stages a session-private copy (NativeShimStage) and never replaces
            // the shared debugger directory, so this is false in every branch. The released
            // Python decision tree sets it to "selected": the same evidence, a different action.
            willMutateSharedDebugger = false,
            mutationPerformed = false,
            warning,
        };
    }

    /// <summary>
    /// The released Python verdict tree (src/netcoredbg_mcp/setup/dbgshim.py,
    /// build_debug_launch_compatibility), applied to the same read-only evidence. Kept pure so
    /// every branch is testable without a debugger install: the verdict and its compatibility
    /// must agree across both peers for identical evidence. Only the shared-mutation claim
    /// differs, because the native launch stages a private copy instead of replacing the
    /// shared one; the warning says so when a candidate would be staged.
    /// </summary>
    internal static (string Verdict, bool? Compatible, string? Warning) Decide(
        string targetStatus, int? targetMajor, string activeStatus, int? activeMajor,
        string candidateStatus, bool selected)
    {
        if (targetStatus != "known")
            return ("unknown", null, "Target runtime version is unavailable; compatibility cannot be determined.");
        if (selected && candidateStatus != "known")
            return ("unknown", null, "The selected cached dbgshim version is malformed; compatibility cannot be determined.");
        if (activeStatus != "known")
            return (
                "unknown",
                null,
                selected
                    ? "Active dbgshim version is unavailable; a cached candidate exists but this peer does not replace the shared debugger copy."
                    : "Active dbgshim version is unavailable; compatibility cannot be determined.");
        if (targetMajor == activeMajor)
            return selected
                ? ("compatible", true, "A cached dbgshim of the same major is available; the debugger's loaded shim and runtime compatibility are not verified.")
                // Matching majors alone are a heuristic; the loaded shim is not verified.
                : ("compatible", true, "Matching major versions are a heuristic; the debugger's loaded shim and runtime compatibility are not verified.");
        // The released Python client would replace the shared debugger copy here and so
        // reports compatible_after_swap. This peer never replaces it, and whether it stages
        // a private copy depends on its own install receipt, so the verdict stays unknown.
        if (selected)
            return ("unknown", null, "The cached dbgshim matches the target major, but the adjacent dbgshim does not. This server does not replace the shared debugger copy; use of a session-private copy has not been verified.");
        if (candidateStatus == "unreadable")
            return ("unknown", null, "The dbgshim cache could not be read; compatibility cannot be determined.");
        return ("blocked_no_matching_shim", false, "No cached dbgshim matches the target runtime; start_debug remains fail-open.");
    }

    internal static string ResolveProgram(string baseDirectory, string program, out bool linksResolved)
    {
        var basePath = OperatingSystem.IsWindows() ? Path.GetFullPath(baseDirectory) : ResolvePosixPath(Environment.CurrentDirectory, baseDirectory);
        if (!Directory.Exists(basePath)) throw new ArgumentException("Resolved base directory is unavailable.");
        var requested = Path.GetFullPath(program, basePath);
        string canonical;
        if (OperatingSystem.IsWindows())
        {
            if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(requested, out canonical, requireExistingFile: true))
                throw new ArgumentException("Program path is unavailable.");
        }
        else
        {
            // POSIX resolves links before parent components, including through missing intermediate paths.
            canonical = ResolvePosixPath(basePath, program);
            if (!File.Exists(canonical)) throw new ArgumentException("Program path is unavailable.");
        }
        var comparison = OperatingSystem.IsWindows() ? StringComparison.OrdinalIgnoreCase : StringComparison.Ordinal;
        linksResolved = !string.Equals(requested, canonical, comparison);
        if (!DapBuildCoordinator.TryResolveBuiltProgram(canonical, out var effective))
            throw new ArgumentException("Program must be a .NET assembly (.dll/.exe).");
        if (string.Equals(canonical, effective, comparison)) return canonical;
        string resolved;
        if (OperatingSystem.IsWindows())
        {
            if (!NetCoreDbgSession.TryNormalizeLegacyBreakpointSource(effective!, out resolved, requireExistingFile: true))
                throw new ArgumentException("Resolved program path is unavailable.");
        }
        else
        {
            resolved = ResolvePosixPath(basePath, effective!);
            if (!File.Exists(resolved)) throw new ArgumentException("Resolved program path is unavailable.");
        }
        linksResolved |= !string.Equals(effective, resolved, comparison);
        return resolved;
    }

    private static string ResolvePosixPath(string basePath, string path)
    {
        var resolved = Path.IsPathRooted(path) ? "/" : basePath;
        var pending = new Stack<(string? Component, string? LinkKey)>();
        var seen = new Dictionary<string, string?>(StringComparer.Ordinal);
        void Push(string value)
        {
            var parts = value.Split('/', StringSplitOptions.RemoveEmptyEntries);
            for (var index = parts.Length - 1; index >= 0; index--) pending.Push((parts[index], null));
        }
        Push(path);
        while (pending.TryPop(out var part))
        {
            if (part.LinkKey is { } linkKey) { seen[linkKey] = resolved; continue; }
            var component = part.Component!;
            if (component == ".") continue;
            if (component == "..") { resolved = Path.GetDirectoryName(resolved) ?? "/"; continue; }
            var candidate = Path.Combine(resolved, component);
            string? link;
            try { link = new FileInfo(candidate).LinkTarget; }
            catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or System.Security.SecurityException) { link = null; }
            if (link is null) { resolved = candidate; continue; }
            if (seen.TryGetValue(candidate, out var previous))
            {
                if (previous is not null) { resolved = previous; continue; }
                var unresolved = candidate;
                foreach (var remaining in pending)
                    if (remaining.Component is { } name) unresolved = Path.Combine(unresolved, name);
                return Path.GetFullPath(unresolved);
            }
            seen[candidate] = null;
            pending.Push((null, candidate));
            if (Path.IsPathRooted(link)) resolved = "/";
            Push(link);
        }
        return Path.GetFullPath(resolved);
    }

    internal static int? TargetRuntimeMajor(JsonElement options) => ReadTargetVersion(options).Version?.Major;

    internal static int? ShimMajorForDirectory(string? shimDirectory, int maximumBytes)
    {
        if (!OperatingSystem.IsWindows() || string.IsNullOrWhiteSpace(shimDirectory)) return null;
        try
        {
            var path = Path.Combine(shimDirectory, "dbgshim.dll");
            using var stream = File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete);
            if (stream.Length > maximumBytes) return null;
            // This size check is best effort: the Windows version API reopens by path.
            var version = FileVersionInfo.GetVersionInfo(path);
            return string.IsNullOrEmpty(version.FileVersion) || version.FileMajorPart == 0 ? null : version.FileMajorPart;
        }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or System.ComponentModel.Win32Exception
            or ArgumentException or NotSupportedException or System.Security.SecurityException)
        { return null; }
    }

    private static TargetEvidence InspectTarget(string program)
    {
        var configPath = Path.ChangeExtension(program, ".runtimeconfig.json");
        TargetEvidence Result(string status, VersionValue? version = null, string? source = null) =>
            new(version?.Text, version?.Major, configPath, source, status);
        try
        {
            using var stream = File.OpenRead(configPath);
            using var document = JsonDocument.Parse(stream);
            var root = document.RootElement;
            if (root.ValueKind != JsonValueKind.Object || !root.TryGetProperty("runtimeOptions", out var options) || options.ValueKind != JsonValueKind.Object)
                return Result("malformed");
            var (version, source) = ReadTargetVersion(options);
            return version is null ? Result("malformed") : Result("known", version, source);
        }
        catch (Exception exception) when (exception is FileNotFoundException or DirectoryNotFoundException) { return Result("missing"); }
        catch (JsonException) { return Result("malformed"); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException) { return Result("unreadable"); }
    }

    private static (VersionValue? Version, string? Source) ReadTargetVersion(JsonElement options)
    {
        JsonElement versionElement = default;
        string? source = null;
        if (options.TryGetProperty("framework", out var framework))
        {
            if (framework.ValueKind != JsonValueKind.Object) return default;
            if (framework.TryGetProperty("version", out var candidateVersion) && candidateVersion.ValueKind is not (JsonValueKind.Null or JsonValueKind.False)
                && !(candidateVersion.ValueKind == JsonValueKind.String && candidateVersion.GetString() == ""))
            {
                versionElement = candidateVersion;
                source = "runtimeconfig_framework";
            }
        }
        if (source is null && options.TryGetProperty("frameworks", out var frameworks))
        {
            if (frameworks.ValueKind != JsonValueKind.Array) return default;
            JsonElement selected = default;
            foreach (var item in frameworks.EnumerateArray())
            {
                if (item.ValueKind != JsonValueKind.Object) return default;
                if (selected.ValueKind == JsonValueKind.Undefined) selected = item;
                if (item.TryGetProperty("name", out var name) && name.ValueKind == JsonValueKind.String && name.GetString() == "Microsoft.NETCore.App")
                {
                    selected = item;
                    break;
                }
            }
            if (selected.ValueKind != JsonValueKind.Undefined)
            {
                selected.TryGetProperty("version", out versionElement);
                source = "runtimeconfig_frameworks";
            }
        }
        return versionElement.ValueKind == JsonValueKind.String && ParseVersion(versionElement.GetString()) is { } version
            ? (version, source) : default;
    }

    private static CandidateEvidence InspectIntelCandidate(string target, string? debuggerPath)
    {
        const string selection = "verified_packaged_intel_net8";
        try
        {
            var executable = debuggerPath is null ? null : IntelNet8Debugger.Select(debuggerPath, target, null, default);
            return executable is not null
                ? new(IntelNet8Debugger.CompanionVersion, 8, Path.Combine(Path.GetDirectoryName(executable)!, "libdbgshim.dylib"),
                    "packaged_microsoft_dbgshim", selection, "available")
                : new(null, null, null, null, selection, "not_applicable");
        }
        catch (InvalidDataException)
        {
            return new(null, null, null, null, selection, "invalid_package");
        }
    }

    private static ActiveEvidence InspectActive(string? debuggerPath)
    {
        var filename = OperatingSystem.IsWindows() ? "dbgshim.dll" : OperatingSystem.IsMacOS() ? "libdbgshim.dylib" : "libdbgshim.so";
        var source = OperatingSystem.IsWindows() ? "windows_file_version" : "unsupported_platform";
        if (string.IsNullOrWhiteSpace(debuggerPath)) return new(null, null, null, source, "missing");
        if (!Path.IsPathFullyQualified(debuggerPath)) return new(null, null, null, "unresolved_debugger_path", "unavailable");
        var path = Path.Combine(Path.GetDirectoryName(debuggerPath)!, filename);
        if (!OperatingSystem.IsWindows()) return new(null, null, path, source, "unsupported_platform");
        try
        {
            if ((File.GetAttributes(debuggerPath) & FileAttributes.Directory) != 0 || (File.GetAttributes(path) & FileAttributes.Directory) != 0)
                return new(null, null, path, source, "missing");
            var version = FileVersionInfo.GetVersionInfo(path);
            if (string.IsNullOrEmpty(version.FileVersion)) return new(null, null, path, source, "unreadable");
            return new($"{version.FileMajorPart}.{version.FileMinorPart}.{version.FileBuildPart}.{version.FilePrivatePart}",
                version.FileMajorPart, path, source, "known");
        }
        catch (Exception exception) when (exception is FileNotFoundException or DirectoryNotFoundException) { return new(null, null, path, source, "missing"); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or System.ComponentModel.Win32Exception) { return new(null, null, path, source, "unreadable"); }
    }

    private static CandidateEvidence InspectCandidate(int targetMajor)
    {
        const string selection = "same_major_highest_numeric_tuple";
        CandidateEvidence Empty(string status) => new(null, null, null, null, selection, status);
        try
        {
            var home = LegacyDebuggerDiscovery.GetHomeDirectory();
            if (string.IsNullOrWhiteSpace(home)) return Empty("unreadable");
            var cache = Path.Combine(Path.GetFullPath(home), ".netcoredbg-mcp", "dbgshim");
            var filename = OperatingSystem.IsWindows() ? "dbgshim.dll" : "libdbgshim.so";
            if ((File.GetAttributes(cache) & FileAttributes.Directory) == 0) return Empty("no_match");
            string? bestPath = null;
            BigInteger[]? bestKey = null;
            foreach (var directory in Directory.EnumerateDirectories(cache))
            {
                var name = Path.GetFileName(directory);
                var parts = name.Split('.');
                if (!int.TryParse(parts[0], NumberStyles.None, CultureInfo.InvariantCulture, out var major) || major != targetMajor) continue;
                var candidate = Path.Combine(directory, filename);
                if (!File.Exists(candidate)) continue;
                var key = parts.Where(static part => part.Length != 0 && part.All(char.IsAsciiDigit))
                    .Select(static part => BigInteger.Parse(part, CultureInfo.InvariantCulture)).ToArray();
                if (bestKey is null || Compare(key, bestKey) > 0) { bestKey = key; bestPath = candidate; }
            }
            if (bestPath is null) return Empty("no_match");
            var version = ParseVersion(Path.GetFileName(Path.GetDirectoryName(bestPath)));
            return new(version?.Text, version?.Major, bestPath, "cache_directory_name", selection, version is null ? "malformed" : "known");
        }
        catch (Exception exception) when (exception is FileNotFoundException or DirectoryNotFoundException) { return Empty("missing"); }
        catch (Exception exception) when (exception is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException or System.Security.SecurityException) { return Empty("unreadable"); }
    }

    private static int Compare(BigInteger[] left, BigInteger[] right)
    {
        for (var index = 0; index < Math.Min(left.Length, right.Length); index++)
        {
            var comparison = left[index].CompareTo(right[index]);
            if (comparison != 0) return comparison;
        }
        return left.Length.CompareTo(right.Length);
    }

    private static VersionValue? ParseVersion(string? value)
    {
        if (string.IsNullOrEmpty(value)) return null;
        var match = VersionPattern.Match(value);
        if (!match.Success || !int.TryParse(match.Groups[1].Value, NumberStyles.None, CultureInfo.InvariantCulture, out var major)
            || !int.TryParse(match.Groups[2].Value, NumberStyles.None, CultureInfo.InvariantCulture, out var minor)
            || !int.TryParse(match.Groups[3].Value, NumberStyles.None, CultureInfo.InvariantCulture, out var patch)) return null;
        var text = $"{major}.{minor}.{patch}";
        if (match.Groups[4].Success)
        {
            if (!int.TryParse(match.Groups[4].Value, NumberStyles.None, CultureInfo.InvariantCulture, out var build)) return null;
            text += $".{build}";
        }
        return new(text, major);
    }
}
