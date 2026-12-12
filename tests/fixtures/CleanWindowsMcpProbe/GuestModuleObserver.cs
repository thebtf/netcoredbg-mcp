using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.Security.Cryptography;

namespace CleanWindowsMcpProbe;

internal sealed class GuestModuleObserver
{
    private readonly StagedPayload _staged;
    private readonly Evidence _evidence;
    private readonly int _sessionId;
    private readonly List<Inventory> _known = [];
    private readonly List<string> _errors = [];
    private readonly CancellationTokenSource _stop = new();
    private readonly TaskCompletionSource _armed = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private readonly Task<Dictionary<ProcessIdentity, Inventory>> _helpers;

    internal GuestModuleObserver(StagedPayload staged, Evidence evidence, int sessionId)
    {
        _staged = staged;
        _evidence = evidence;
        _sessionId = sessionId;
        _helpers = Task.Factory.StartNew(ObserveHelpers, CancellationToken.None, TaskCreationOptions.LongRunning, TaskScheduler.Default);
    }

    internal Task Armed => _armed.Task;

    internal void Observe(string role, Process process, ProcessIdentity expected)
    {
        try
        {
            var capture = new Inventory(role, expected);
            capture.Sample(process);
            if (role == "attach-stock")
            {
                using var image = File.OpenRead(expected.ImagePath);
                capture.ImageSha256 = Convert.ToHexString(SHA256.HashData(image)).ToLowerInvariant();
                Probe.Require(!process.HasExited && ProcessIdentity.Read(process) == expected,
                    "The private Samsung stage retired during its original image hash.");
            }
            _known.Add(capture);
        }
        catch (Exception error) when (IsObservationError(error))
        {
            _errors.Add($"{role} ({expected.Pid}): {error.Message}");
        }
    }

    private Dictionary<ProcessIdentity, Inventory> ObserveHelpers()
    {
        var targets = new[] { ("stock", _staged.Stock), ("bridge", _staged.Bridge) };
        var captures = new Dictionary<ProcessIdentity, Inventory>();
        try
        {
            do
            {
                foreach (var (role, image) in targets)
                {
                    var candidates = Process.GetProcessesByName(Path.GetFileNameWithoutExtension(image));
                    try
                    {
                        foreach (var candidate in candidates)
                        {
                            try
                            {
                                if (candidate.HasExited || candidate.SessionId != _sessionId) continue;
                                var identity = ProcessIdentity.Read(candidate);
                                if (!Probe.SamePath(identity.ImagePath, image)) continue;
                                var capture = captures.GetValueOrDefault(identity) ?? new Inventory(role, identity);
                                capture.Sample(candidate);
                                captures[identity] = capture;
                            }
                            catch (Exception error) when (IsObservationError(error))
                            {
                                // Startup and exit can race enumeration. A prior completed sample is retained.
                                // The separate audit will reject any lifetime with no completed sample.
                            }
                        }
                    }
                    finally { foreach (var candidate in candidates) candidate.Dispose(); }
                }
                _armed.TrySetResult();
            } while (!_stop.Token.WaitHandle.WaitOne(25));
            return captures;
        }
        finally { _armed.TrySetResult(); }
    }

    internal async Task SaveAsync()
    {
        _stop.Cancel();
        try { _known.AddRange((await _helpers).Values); }
        catch (Exception error) when (IsObservationError(error)) { _errors.Add($"helper sampler: {error.Message}"); }
        finally { _stop.Dispose(); }

        var hashes = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        string Hash(string path)
        {
            if (hashes.TryGetValue(path, out var saved)) return saved;
            using var stream = File.OpenRead(path);
            return hashes[path] = Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant();
        }

        var snapshots = new List<Snapshot>();
        foreach (var row in _known)
        {
            var image = row.Process.ImagePath;
            try
            {
                string? runtime = null;
                if (row.Role is "client" or "peer" or "fixture" or "attach-target")
                {
                    var expected = Path.Combine(Path.GetDirectoryName(image)!, "coreclr.dll");
                    Probe.Require(row.Modules.Contains(expected), $"{row.Role} did not load the staged CLR.");
                    runtime = Hash(expected);
                }
                snapshots.Add(new(row.Role, row.Process, row.ImageSha256 ?? Hash(image), row.Modules.Order(StringComparer.OrdinalIgnoreCase).ToArray(),
                    runtime, row.First.ToString(CultureInfo.InvariantCulture), row.Last.ToString(CultureInfo.InvariantCulture)));
            }
            catch (Exception error) when (IsObservationError(error))
            {
                _errors.Add($"{row.Role} ({row.Process.Pid}): {error.Message}");
            }
        }
        _evidence.Json("guest-loaded-modules.json", new { snapshots, errors = _errors });
    }

    private static bool IsObservationError(Exception error) =>
        error is Win32Exception or InvalidOperationException or InvalidDataException or IOException or UnauthorizedAccessException;

    private sealed class Inventory(string role, ProcessIdentity process)
    {
        internal string Role { get; } = role;
        internal ProcessIdentity Process { get; } = process;
        internal HashSet<string> Modules { get; } = new(StringComparer.OrdinalIgnoreCase);
        internal string? ImageSha256 { get; set; }
        internal long First { get; private set; }
        internal long Last { get; private set; }

        internal void Sample(Process live)
        {
            _ = live.SafeHandle;
            Probe.Require(!live.HasExited && ProcessIdentity.Read(live) == Process,
                "Module capture did not start on the original process lifetime.");
            var modules = live.Modules.Cast<ProcessModule>().Select(module => module.FileName).ToArray();
            var observed = DateTime.UtcNow.Ticks;
            Probe.Require(!live.HasExited && ProcessIdentity.Read(live) == Process &&
                modules.Any(path => Probe.SamePath(path, Process.ImagePath)),
                "Module capture lost the original process lifetime or main image.");
            Modules.UnionWith(modules);
            if (First == 0) First = observed;
            Last = observed;
        }
    }

    private sealed record Snapshot(string Role, ProcessIdentity Process, string ImageSha256, string[] Modules,
        string? RuntimeSha256, string FirstObservedTicks, string LastObservedTicks);
}
