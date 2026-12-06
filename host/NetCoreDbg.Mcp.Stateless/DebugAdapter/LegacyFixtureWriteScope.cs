using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacyFixtureWriteScope : IDisposable
{
    private readonly string _prefix;
    private readonly SafeFileHandle _root;
    private readonly List<SafeFileHandle>? _windowsPins;
    private readonly Dictionary<string, SafeFileHandle>? _windowsParents;

    private LegacyFixtureWriteScope(string root, SafeFileHandle directory, List<SafeFileHandle>? windowsPins = null)
    {
        _prefix = root + Path.DirectorySeparatorChar;
        _root = directory;
        _windowsPins = windowsPins;
        if (windowsPins is not null) _windowsParents = new(StringComparer.Ordinal) { [root] = directory };
    }

    internal static LegacyFixtureWriteScope Open(string canonicalProjectRoot)
    {
        if (!OperatingSystem.IsWindows() && !LinuxRegularJsonFile.Supported)
            throw new PlatformNotSupportedException("Fixture restore requires Windows or Linux x64/arm64.");

        var root = FullOrdinaryPath(Path.TrimEndingDirectorySeparator(canonicalProjectRoot));
        if (OperatingSystem.IsWindows())
        {
            var pins = NativeShimStage.PinFixtureAncestors(root);
            return new LegacyFixtureWriteScope(root, pins[^1], pins);
        }
        return new LegacyFixtureWriteScope(root, LinuxRegularJsonFile.OpenScopedDirectory(root));
    }

    internal void ValidateDestination(string absolutePath)
    {
        var relative = GetRelativeDestination(absolutePath);
        if (_windowsPins is null)
        {
            LinuxRegularJsonFile.ValidateScopedDestination(_root, relative);
            return;
        }

        var (parent, name) = PinWindowsDestinationParent(relative);
        NativeShimStage.ValidateScopedDestinationFile(parent, name);
    }

    internal FileStream OpenDestination(string absolutePath)
    {
        var relative = GetRelativeDestination(absolutePath);
        if (_windowsPins is null) return LinuxRegularJsonFile.OpenScopedDestination(_root, relative);

        var (parent, name) = PinWindowsDestinationParent(relative);
        return NativeShimStage.OpenScopedDestinationFile(parent, name);
    }

    private string GetRelativeDestination(string absolutePath)
    {
        ObjectDisposedException.ThrowIf(_root.IsClosed, this);
        var full = FullOrdinaryPath(absolutePath);
        if (!full.StartsWith(_prefix, StringComparison.Ordinal))
        {
            if (_windowsPins is null || !full.StartsWith(_prefix, StringComparison.OrdinalIgnoreCase))
                throw new IOException("Fixture destination is outside the bound project root.");
            NativeShimStage.VerifyScopedSourceDirectoryAlias(_root, full[..(_prefix.Length - 1)]);
        }

        return full[_prefix.Length..];
    }

    public void Dispose()
    {
        if (_windowsPins is null) _root.Dispose();
        else for (var index = _windowsPins.Count - 1; index >= 0; index--) _windowsPins[index].Dispose();
    }

    private (SafeFileHandle Parent, string Name) PinWindowsDestinationParent(string relative)
    {
        var pins = _windowsPins!;
        var parents = _windowsParents!;
        var parts = relative.Split(Path.DirectorySeparatorChar);
        var path = _prefix[..^1];
        var parent = _root;
        for (var index = 0; index < parts.Length - 1; index++)
        {
            var component = parts[index];
            path = Path.Combine(path, component);
            if (!parents.TryGetValue(path, out var child))
            {
                child = NativeShimStage.OpenExistingDirectory(parent, component);
                try { NativeShimStage.RequireDirectoryHandle(child); }
                catch { child.Dispose(); throw; }
                pins.Add(child);
                parents.Add(path, child);
            }
            parent = child;
        }
        return (parent, parts[^1]);
    }

    private static string FullOrdinaryPath(string path)
    {
        var windows = OperatingSystem.IsWindows();
        if (!Path.IsPathFullyQualified(path) || Path.GetPathRoot(path) is not { } volume || volume.Length == path.Length
            || (windows && (volume.Length != 3 || volume[1] != ':' || !char.IsAsciiLetter(volume[0]))))
            throw new IOException("Fixture paths require an absolute local path below the volume root.");

        var relative = path.AsSpan(volume.Length);
        while (true)
        {
            var separator = windows ? relative.IndexOfAny('\\', '/') : relative.IndexOf('/');
            var component = separator < 0 ? relative : relative[..separator];
            if (component.IsEmpty || component is "." or ".." || component.Contains('\0') ||
                (windows && (component[^1] is ' ' or '.' || component.IndexOfAny(":*?\"<>|") >= 0 || IsWindowsDevice(component))))
                throw new IOException("Fixture path contains a nonordinary component.");
            if (separator < 0) return Path.GetFullPath(path);
            relative = relative[(separator + 1)..];
        }
    }

    private static bool IsWindowsDevice(ReadOnlySpan<char> component)
    {
        var dot = component.IndexOf('.');
        var stem = (dot >= 0 ? component[..dot] : component).TrimEnd(' ');
        return stem.Equals("CON", StringComparison.OrdinalIgnoreCase) || stem.Equals("PRN", StringComparison.OrdinalIgnoreCase) ||
            stem.Equals("AUX", StringComparison.OrdinalIgnoreCase) || stem.Equals("NUL", StringComparison.OrdinalIgnoreCase) ||
            stem.Equals("CONIN$", StringComparison.OrdinalIgnoreCase) || stem.Equals("CONOUT$", StringComparison.OrdinalIgnoreCase) ||
            (stem.Length == 4 && (stem.StartsWith("COM", StringComparison.OrdinalIgnoreCase) || stem.StartsWith("LPT", StringComparison.OrdinalIgnoreCase)) &&
                stem[^1] is >= '1' and <= '9' or '¹' or '²' or '³');
    }
}
