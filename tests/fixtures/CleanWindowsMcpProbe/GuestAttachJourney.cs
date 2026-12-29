using System.Diagnostics;
using System.Globalization;
using System.Security.Cryptography;
using System.Text.Json;
using ModelContextProtocol.Client;

namespace CleanWindowsMcpProbe;

internal sealed class GuestAttachJourney : IDisposable
{
    internal const string PassiveStop = "Debugger adapter stopped; CLR detach is unconfirmed.";
    private const string StagePattern = ".native-passive-stage-*";
    private readonly StagedPayload _staged;
    private readonly Evidence _evidence;
    private readonly Receiver _receiver;
    private readonly Process _target;
    private bool _exitRequested;

    internal GuestAttachJourney(string workspace, StagedPayload staged, Evidence evidence)
    {
        _staged = staged;
        _evidence = new Evidence(Directory.CreateDirectory(evidence.PathFor("attach")).FullName);
        var oracle = Directory.CreateDirectory(Path.Combine(workspace, "attach-oracle")).FullName;
        _receiver = new Receiver(oracle, _evidence);
        var start = new ProcessStartInfo(staged.Fixture)
        {
            UseShellExecute = false,
            WorkingDirectory = Path.GetDirectoryName(staged.Fixture)!,
        };
        foreach (var (key, value) in staged.ReceiverEnvironment(oracle)) start.Environment[key] = value;
        _target = Process.Start(start) ?? throw new InvalidOperationException("The independent CLR receiver did not start.");
    }

    internal async Task RunAsync(McpClient client, ProcessIdentity consumer, GuestModuleObserver modules, CancellationToken token)
    {
        var before = await _receiver.WaitAsync("receiver-ready.json", token);
        var target = ProcessIdentity.Read(_target);
        _evidence.Json("target-process.json", target);
        Probe.Require(target.SessionId == consumer.SessionId && Probe.SamePath(target.ImagePath, _staged.Fixture),
            "The external CLR receiver did not bind the guest console.");
        var window = CheckSample(before, target, false);
        modules.Observe("attach-target", _target, target);

        var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        var baseline = Directory.GetDirectories(local, StagePattern).ToHashSet(StringComparer.OrdinalIgnoreCase);
        var attachIssuedTicks = UtcTicks();
        var attached = await CallAsync(client, "attach_debug", new() { ["process_id"] = target.Pid }, token);
        var attachReturnedTicks = UtcTicks();
        var reply = attached.GetProperty("data");
        Probe.Require(reply.GetProperty("success").GetBoolean() && reply.GetProperty("processId").GetInt32() == target.Pid,
            "Public attach did not bind the independently started receiver.");
        var stages = Directory.GetDirectories(local, StagePattern).Except(baseline, StringComparer.OrdinalIgnoreCase).ToArray();
        Probe.Require(stages.Length == 1, "Public attach did not create one private Samsung stage.");
        var stage = stages[0];
        var image = Path.Combine(stage, Path.GetFileName(_staged.Stock));
        var candidates = Process.GetProcessesByName(Path.GetFileNameWithoutExtension(image));
        try
        {
            var adapterProcess = candidates.Single(process => !process.HasExited && process.SessionId == consumer.SessionId &&
                Probe.SamePath(process.MainModule?.FileName ?? "", image));
            var adapter = ProcessIdentity.Read(adapterProcess);
            modules.Observe("attach-stock", adapterProcess, adapter);
            var stageMembers = Directory.EnumerateFiles(stage).ToDictionary(path => Path.GetFileName(path), Hash,
                StringComparer.OrdinalIgnoreCase);
            Probe.Require(stageMembers.Count > 1 && stageMembers.All(entry => _staged.StockFiles.Any(file =>
                file.RelativePath == entry.Key && file.Sha256 == entry.Value)), "The passive stage did not use unmodified Samsung members.");

            var live = (await CallAsync(client, "get_debug_state", null, token)).GetProperty("data");
            Probe.Require(live.GetProperty("debuggeeAlive").GetBoolean() && live.GetProperty("debuggeePid").GetInt32() == target.Pid,
                "Public debugger state did not bind the live external receiver.");
            _receiver.Send("pattern-sample");
            var during = await _receiver.WaitAsync("receiver-attached.json", token);
            Probe.Require(CheckSample(during, target, true) == window, "The receiver window changed during attach.");

            var stopIssuedTicks = UtcTicks();
            var stop = await CallAsync(client, "stop_debug", null, token);
            var stopReturnedTicks = UtcTicks();
            Probe.Require(stop.GetProperty("state").GetString() == "idle" && stop.GetProperty("data").GetProperty("success").GetBoolean() &&
                stop.GetProperty("message").GetString() == PassiveStop, "Public stop did not retire the passive attachment.");
            Probe.Require(adapterProcess.HasExited && adapterProcess.ExitCode == 0 && !Directory.Exists(stage),
                "The passive adapter did not retire normally with its private stage removed.");
            _receiver.Send("pattern-sample");
            var after = await _receiver.WaitAsync("receiver-detached.json", token);
            Probe.Require(CheckSample(after, target, false) == window, "The receiver window changed after detach.");
            Probe.Require(during.Raw.GetProperty("smokeControls").GetRawText() == before.Raw.GetProperty("smokeControls").GetRawText() &&
                after.Raw.GetProperty("smokeControls").GetRawText() == before.Raw.GetProperty("smokeControls").GetRawText(),
                "The attach route altered the independent receiver's smoke controls.");

            var idle = (await CallAsync(client, "get_debug_state", null, token)).GetProperty("data");
            var idleObservedTicks = UtcTicks();
            Probe.Require(idle.GetProperty("state").GetString() == "idle" && !idle.GetProperty("debuggeeAlive").GetBoolean() &&
                idle.GetProperty("debuggeePid").ValueKind == JsonValueKind.Null && !_target.HasExited &&
                ProcessIdentity.Read(_target) == target, "Passive stop did not leave an idle debugger and the same live receiver.");
            var exitRequestedTicks = UtcTicks();
            RequestExit();
            var exited = await _receiver.WaitAsync("receiver-exit.json", token);
            exited.RequireIdentity(target);
            exited.RequireExit(after);
            await _target.WaitForExitAsync(token);
            Probe.Require(_target.ExitCode == 0, "The independent receiver did not exit naturally with code zero.");
            _evidence.Json("terminal.json", new
            {
                target, adapter, receiverHwnd = window.Handle, stageMembers, stageRemoved = !Directory.Exists(stage),
                attachIssuedTicks, attachReturnedTicks, stopIssuedTicks, stopReturnedTicks, idleObservedTicks, exitRequestedTicks,
                targetExitCode = _target.ExitCode, forcedCleanup = false,
            });
        }
        finally { foreach (var candidate in candidates) candidate.Dispose(); }
    }

    internal async Task RetireAfterFailureAsync(CancellationToken token)
    {
        try
        {
            if (!_target.HasExited && !_exitRequested)
            {
                var pending = await _receiver.WaitUntilAsync("receiver-before-failure-exit.json", _target.WaitForExitAsync(token), token);
                if (pending is not null && !_target.HasExited) RequestExit();
            }
            await _target.WaitForExitAsync(token);
        }
        finally
        {
            _receiver.RetainLast();
            var exited = _target.HasExited;
            _evidence.Json("failed-terminal.json", new
            {
                pid = _target.Id, exited, exitCode = exited ? _target.ExitCode : (int?)null, forcedCleanup = false,
            });
        }
    }

    private void RequestExit()
    {
        _exitRequested = true;
        _receiver.Send("exit");
    }

    private ReceiverWindow CheckSample(Observation sample, ProcessIdentity target, bool attached)
    {
        sample.RequireFresh();
        Probe.Require(sample.Raw.GetProperty("debuggerAttached").GetBoolean() == attached &&
            !_target.HasExited && ProcessIdentity.Read(_target) == target,
            "A managed attachment sample did not match the same live receiver and expected state.");
        return sample.LiveWindow(_target, target);
    }

    private static async Task<JsonElement> CallAsync(McpClient client, string tool, Dictionary<string, object?>? arguments,
        CancellationToken token) => InstalledSession.RequireEnvelope(
            await client.CallToolAsync(tool, arguments, cancellationToken: token), tool);

    private static string UtcTicks() => DateTime.UtcNow.Ticks.ToString(CultureInfo.InvariantCulture);

    private static string Hash(string path)
    {
        using var stream = File.OpenRead(path);
        return Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant();
    }

    public void Dispose() => _target.Dispose();
}
