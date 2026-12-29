using System.ComponentModel;
using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class LegacyFixtureWriteUnconfirmedException(string message, Exception inner) : IOException(message, inner);
internal sealed class LegacyFixtureParentMissingException(string path) : IOException($"Restore parent directory does not exist: {path}")
{
    internal string AdapterReason { get; } = $"restore parent directory does not exist: {path}";
}

internal sealed class LegacyFixtureWriteScope : IDisposable
{
    private readonly string _prefix;
    private readonly SafeFileHandle _root;
    private readonly List<SafeFileHandle>? _windowsPins;
    private readonly Dictionary<string, SafeFileHandle>? _windowsParents;
    private readonly Dictionary<string, Destination?> _destinations = new(StringComparer.Ordinal);

    private sealed class Destination(SafeFileHandle parent, string name, SafeFileHandle? identity)
    {
        internal SafeFileHandle Parent { get; } = parent;
        internal string Name { get; } = name;
        internal SafeFileHandle? Identity = identity;
    }

    private LegacyFixtureWriteScope(string root, SafeFileHandle directory, List<SafeFileHandle>? windowsPins = null)
    {
        _prefix = root + Path.DirectorySeparatorChar;
        _root = directory;
        _windowsPins = windowsPins;
        if (windowsPins is not null) _windowsParents = new(StringComparer.Ordinal) { [root] = directory };
    }

    internal static LegacyFixtureWriteScope Open(string canonicalProjectRoot)
    {
        if (!OperatingSystem.IsWindows() && !LinuxRegularJsonFile.Supported && !DarwinRegularJsonFile.Supported)
            throw new PlatformNotSupportedException("Fixture restore requires Windows, Linux or macOS 15.5+ on a supported architecture.");

        var root = FullOrdinaryPath(Path.TrimEndingDirectorySeparator(canonicalProjectRoot));
        if (OperatingSystem.IsWindows())
        {
            var pins = NativeShimStage.PinFixtureAncestors(root);
            return new LegacyFixtureWriteScope(root, pins[^1], pins);
        }
        return new LegacyFixtureWriteScope(root, DarwinRegularJsonFile.Supported
            ? DarwinRegularJsonFile.OpenFixtureDirectory(null, root)
            : LinuxRegularJsonFile.OpenScopedDirectory(root));
    }

    internal bool ValidateDestination(string absolutePath) => BindDestination(GetRelativeDestination(absolutePath))?.Identity is not null;

    internal void EnsureParentDirectory(string absolutePath)
    {
        string relative = GetRelativeDestination(absolutePath);
        if (_windowsPins is not null)
        {
            PinWindowsDestinationParent(relative, create: true);
            return;
        }

        var parent = _root;
        try
        {
            foreach (var component in relative.Split('/')[..^1])
            {
                if (MakeDirectory(parent, component, 448) != 0 && Marshal.GetLastPInvokeError() != 17) // 0700, EEXIST
                    throw new IOException("Could not create the evidence directory.", new Win32Exception(Marshal.GetLastPInvokeError()));
                var child = DarwinRegularJsonFile.Supported
                    ? DarwinRegularJsonFile.OpenFixtureDirectory(parent, component)
                    : LinuxRegularJsonFile.OpenScopedDestinationParent(parent, component);
                if (parent != _root) parent.Dispose();
                parent = child;
            }
        }
        finally { if (parent != _root) parent.Dispose(); }
    }

    [DllImport("libc", EntryPoint = "mkdirat", SetLastError = true)]
    private static extern int MakeDirectory(SafeFileHandle parent, [MarshalAs(UnmanagedType.LPUTF8Str)] string name, uint mode);

    internal FileStream OpenDestination(string absolutePath)
    {
        var destination = BindDestination(GetRelativeDestination(absolutePath))
            ?? throw new LegacyFixtureParentMissingException(Path.GetDirectoryName(absolutePath)!);
        if (DarwinRegularJsonFile.Supported)
            return DarwinRegularJsonFile.OpenFixtureDestination(destination.Parent, destination.Name, ref destination.Identity);
        return _windowsPins is null
            ? LinuxRegularJsonFile.OpenScopedDestination(destination.Parent, destination.Name, ref destination.Identity)
            : NativeShimStage.OpenScopedDestinationFile(destination.Parent, destination.Name, ref destination.Identity);
    }

    private Destination? BindDestination(string relative)
    {
        if (_destinations.TryGetValue(relative, out var destination)) return destination;
        destination = _windowsPins is null ? BindUnixDestination(relative) :
            PinWindowsDestinationParent(relative) is { } bound
                ? new(bound.Parent, bound.Name, NativeShimStage.PinScopedDestinationFile(bound.Parent, bound.Name))
                : null;
        _destinations.Add(relative, destination);
        return destination;
    }

    private Destination? BindUnixDestination(string relative)
    {
        var separator = relative.LastIndexOf('/');
        SafeFileHandle parent;
        try
        {
            parent = separator < 0 ? _root : DarwinRegularJsonFile.Supported
                ? DarwinRegularJsonFile.OpenFixtureDirectory(_root, relative[..separator])
                : LinuxRegularJsonFile.OpenScopedDestinationParent(_root, relative[..separator]);
        }
        catch (FileNotFoundException) { return null; }
        var name = relative[(separator + 1)..];
        try
        {
            return new(parent, name, DarwinRegularJsonFile.Supported
                ? DarwinRegularJsonFile.PinFixture(parent, name)
                : LinuxRegularJsonFile.PinScopedDestinationFile(parent, name));
        }
        catch
        {
            if (parent != _root) parent.Dispose();
            throw;
        }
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
        foreach (var destination in _destinations.Values)
        {
            if (destination is null) continue;
            destination.Identity?.Dispose();
            if (_windowsPins is null && destination.Parent != _root) destination.Parent.Dispose();
        }
        _destinations.Clear();
        if (_windowsPins is null) _root.Dispose();
        else for (var index = _windowsPins.Count - 1; index >= 0; index--) _windowsPins[index].Dispose();
    }

    private (SafeFileHandle Parent, string Name)? PinWindowsDestinationParent(string relative, bool create = false)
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
                try
                {
                    child = create ? NativeShimStage.OpenOrCreateDirectory(parent, component)
                        : NativeShimStage.OpenExistingDirectory(parent, component);
                }
                catch (IOException exception) when (!create && exception.InnerException is Win32Exception { NativeErrorCode: 2 or 3 }) { return null; }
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
