using System.ComponentModel;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Text.Json;
using Microsoft.Win32.SafeHandles;

namespace CleanWindowsMcpProbe;

internal static class DirectStock
{
    internal static async Task CompareAsync(StagedPayload staged, string workspace, Evidence evidence, ProcessIdentity client)
    {
        using var admission = new CancellationTokenSource(TimeSpan.FromSeconds(12));
        var witnessPath = evidence.PathFor("ordinary-retirement.json");
        try
        {
            while (!File.Exists(witnessPath)) await Task.Delay(100, admission.Token);
        }
        catch (OperationCanceledException)
        {
            evidence.Json("direct-comparison.json", new { outcome = "not-run", reason = "ordinary retirement unobserved" });
            return;
        }
        using var witness = JsonDocument.Parse(File.ReadAllBytes(witnessPath));
        if (!Admitted(witness.RootElement, client.Pid))
        {
            evidence.Json("direct-comparison.json", new { outcome = "not-run", reason = "ordinary retirement not proved" });
            return;
        }

        await ObserveAsync(staged, workspace, evidence, client);
    }

    internal static async Task<bool> ObserveAsync(StagedPayload staged, string workspace, Evidence evidence,
        ProcessIdentity client, bool requireReceiver = false)
    {
        Payload.RequireUnchanged(staged);
        var oracle = Path.Combine(workspace, "direct-oracle");
        Probe.Require(!Directory.Exists(oracle), "Direct receiver directory must be new.");
        Directory.CreateDirectory(oracle);
        var receiver = new Receiver(oracle, evidence, "direct-");
        using var job = OwnedStockJob.Create();
        await using var outbound = evidence.Create("direct-dap-to-stock.bin");
        await using var inbound = evidence.Create("direct-dap-from-stock.bin");
        await using var errorLog = evidence.Create("direct-stock.stderr.log");
        using var io = new CancellationTokenSource();
        using var startup = new CancellationTokenSource(TimeSpan.FromSeconds(20));
        var start = new ClientSettings(staged.Stock, ["--interpreter=vscode"], staged.AdapterEnvironment()).StartInfo(workspace);
        var startedUtc = DateTime.UtcNow;
        using var adapter = Process.Start(start) ?? throw new InvalidOperationException("Direct stock did not start.");
        var requests = new RecordedPipe(adapter.StandardInput.BaseStream, outbound);
        var responses = new RecordedPipe(adapter.StandardOutput.BaseStream, inbound);
        using var dap = new StockFrames(requests, responses, io.Token);
        var stderr = CopyStderrAsync(adapter.StandardError.BaseStream, errorLog, io.Token);
        ProcessIdentity? adapterIdentity = null, targetIdentity = null;
        Process? target = null;
        StockTargetExit? targetExit = null;
        bool assigned = false, receiverReady = false, receiverExited = false, forced = false, retired = false;
        bool timedOut = false;
        string phase = "adapter-identity", outcome = "inconclusive";
        string? failure = null, cleanupFailure = null;
        try
        {
            adapterIdentity = ProcessIdentity.Read(adapter);
            Probe.Require(adapterIdentity.SessionId == client.SessionId && Probe.SamePath(adapterIdentity.ImagePath, staged.Stock),
                "The direct stock adapter is not the original staged image in this session.");
            job.Assign(adapter);
            assigned = true;
            phase = "initialize";
            await dap.InitializeAsync(startup.Token);
            phase = "launch-configuration";
            await dap.LaunchAsync(staged.Fixture, staged.ReceiverEnvironment(oracle), startup.Token);
            phase = "receiver-ready";
            var startupResult = await WaitForReadyAsync(receiver, dap, startup.Token);
            targetExit = startupResult.TargetExit;
            if (targetExit is not null)
            {
                outcome = "target-exited-before-ready";
                throw new InvalidDataException($"DAP reported PID {targetExit.Pid} exited with code {targetExit.ExitCode} before receiver readiness.");
            }
            var ready = startupResult.Observation!;
            phase = "receiver-identity";
            target = ProcessIdentity.OpenObservedReceiver(ready.Pid);
            targetIdentity = ProcessIdentity.Read(target);
            ready.RequireIdentity(targetIdentity);
            var hwnd = ready.LiveWindow();
            Probe.Require(targetIdentity.SessionId == client.SessionId && Probe.SamePath(targetIdentity.ImagePath, staged.Fixture)
                && job.Contains(target) && hwnd > 0 && target.MainWindowHandle.ToInt64() == hwnd,
                "The fresh receiver does not belong to this direct launch.");
            ready.RequireFresh();
            receiverReady = true;
            outcome = "receiver-ready";
            phase = "receiver-exit";
            receiver.Send("exit");
            var exited = await receiver.WaitAsync("direct-receiver-exit.json", startup.Token);
            exited.RequireIdentity(targetIdentity);
            exited.RequireExit(ready);
            await target.WaitForExitAsync(startup.Token);
            receiverExited = target.ExitCode == 0;
            phase = "disconnect";
            if (!adapter.HasExited) await dap.DisconnectAsync(startup.Token);
            phase = "done";
        }
        catch (Exception error)
        {
            timedOut = error is OperationCanceledException && startup.IsCancellationRequested;
            if (phase == "launch-configuration" && dap.ConfigurationWritten && error is EndOfStreamException && responses.Eof.IsCompletedSuccessfully)
                outcome = "launch-configuration-eof";
            else if (phase == "receiver-ready" && error is EndOfStreamException && responses.Eof.IsCompletedSuccessfully)
                outcome = "adapter-eof-before-ready";
            failure = $"{error.GetType().Name}: {error.Message}";
        }
        finally
        {
            var adapterExitedBeforeCleanup = adapter.HasExited;
            var stdoutEofBeforeCleanup = responses.Eof.IsCompletedSuccessfully;
            try
            {
                try { adapter.StandardInput.Close(); }
                catch (IOException) when (adapter.HasExited) { }
                using var cleanup = new CancellationTokenSource(TimeSpan.FromSeconds(5));
                try { await WaitForRetirementAsync(adapter, assigned ? job : null, cleanup.Token); }
                catch (OperationCanceledException)
                {
                    if (assigned && job.ActiveProcesses > 0) { job.Terminate(); forced = true; }
                    else if (!adapter.HasExited) { adapter.Kill(); forced = true; }
                    using var forcedWait = new CancellationTokenSource(TimeSpan.FromSeconds(3));
                    await WaitForRetirementAsync(adapter, assigned ? job : null, forcedWait.Token);
                }
                retired = assigned && job.ActiveProcesses == 0 && adapter.HasExited;
                await Task.WhenAll(dap.Completion, stderr).WaitAsync(TimeSpan.FromSeconds(2));
            }
            catch (Exception error) { cleanupFailure = $"{error.GetType().Name}: {error.Message}"; }
            finally
            {
                io.Cancel();
                try { await Task.WhenAll(dap.Completion, stderr).WaitAsync(TimeSpan.FromSeconds(2)); }
                catch (Exception error) { cleanupFailure ??= $"{error.GetType().Name}: {error.Message}"; }
                evidence.Json("direct-comparison.json", new
                {
                    outcome, phase, failure, cleanupFailure, startedUtc, endedUtc = DateTime.UtcNow,
                    client, adapter = adapterIdentity, target = targetIdentity, targetExit, staged.Stock, staged.Fixture, oracle,
                    dap.ConfigurationWritten, replies = dap.ReplySuccesses(), timedOut, receiverReady, receiverExited,
                    adapterExitedBeforeCleanup,
                    stdoutEofBeforeCleanup, stdoutEof = responses.Eof.IsCompletedSuccessfully,
                    adapterExitCode = adapter.HasExited ? adapter.ExitCode : (int?)null,
                    targetExitCode = target?.HasExited == true ? target.ExitCode : (int?)null,
                    retired, forced,
                });
                target?.Dispose();
            }
        }
        return retired && cleanupFailure is null && responses.Eof.IsCompletedSuccessfully &&
            (requireReceiver
                ? phase == "done" && receiverReady && receiverExited && !forced && adapter.ExitCode == 0
                : phase is not ("adapter-identity" or "receiver-identity"));
    }

    internal static async Task<(Observation? Observation, StockTargetExit? TargetExit)> WaitForReadyAsync(
        Receiver receiver, StockFrames dap, CancellationToken token)
    {
        var terminal = Task.WhenAny(dap.TargetExit, dap.Completion);
        var ready = await receiver.WaitUntilAsync("direct-receiver-ready.json", terminal, token);
        if (ready is not null) return (ready, null);
        if (dap.TargetExit.IsCompletedSuccessfully) return (null, await dap.TargetExit);
        await dap.Completion;
        throw new EndOfStreamException("Direct stock stdout ended before the receiver was ready.");
    }

    internal static bool Admitted(JsonElement witness, int clientPid) =>
        witness.GetProperty("status").GetString() == "retired" && witness.GetProperty("clientPid").GetInt32() == clientPid;

    internal static async Task WaitForRetirementAsync(Process adapter, OwnedStockJob? job, CancellationToken token)
    {
        await adapter.WaitForExitAsync(token);
        while (job?.ActiveProcesses > 0) await Task.Delay(50, token);
    }

    private static async Task CopyStderrAsync(Stream source, Stream destination, CancellationToken token)
    {
        var buffer = new byte[4096];
        for (var remaining = 64 * 1024; ;)
        {
            var count = await source.ReadAsync(buffer, token);
            if (count == 0) return;
            var retained = Math.Min(remaining, count);
            if (retained > 0) await destination.WriteAsync(buffer.AsMemory(0, retained), token);
            remaining -= retained;
        }
    }
}

internal sealed class OwnedStockJob(SafeFileHandle handle) : IDisposable
{
    internal static OwnedStockJob Create()
    {
        var handle = CreateJobObjectW(0, 0);
        try
        {
            Require(!handle.IsInvalid);
            var limit = new ExtendedLimit { Basic = new BasicLimit { Flags = 0x2000 } };
            Require(SetInformationJobObject(handle, 9, ref limit, Marshal.SizeOf<ExtendedLimit>()));
            return new OwnedStockJob(handle);
        }
        catch { handle.Dispose(); throw; }
    }

    internal void Assign(Process process) => Require(AssignProcessToJobObject(handle, process.SafeHandle));
    internal bool Contains(Process process)
    {
        Require(IsProcessInJob(process.SafeHandle, handle, out var member));
        return member;
    }
    internal uint ActiveProcesses
    {
        get
        {
            Require(QueryInformationJobObject(handle, 1, out var accounting, Marshal.SizeOf<Accounting>(), 0));
            return accounting.ActiveProcesses;
        }
    }
    internal void Terminate() => Require(TerminateJobObject(handle, 0xDEAD));
    public void Dispose() => handle.Dispose();

    private static void Require(bool succeeded)
    {
        if (!succeeded) throw new Win32Exception(Marshal.GetLastPInvokeError());
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct Accounting
    {
        internal long TotalUserTime, TotalKernelTime, ThisPeriodTotalUserTime, ThisPeriodTotalKernelTime;
        internal uint TotalPageFaultCount, TotalProcesses, ActiveProcesses, TotalTerminatedProcesses;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct BasicLimit
    {
        internal long PerProcessUserTimeLimit, PerJobUserTimeLimit;
        internal uint Flags;
        internal nuint MinimumWorkingSetSize, MaximumWorkingSetSize;
        internal uint ActiveProcessLimit;
        internal nuint Affinity;
        internal uint PriorityClass, SchedulingClass;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct ExtendedLimit
    {
        internal BasicLimit Basic;
        internal ulong ReadOperations, WriteOperations, OtherOperations, ReadBytes, WriteBytes, OtherBytes;
        internal nuint ProcessMemoryLimit, JobMemoryLimit, PeakProcessMemory, PeakJobMemory;
    }

    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool SetInformationJobObject(SafeFileHandle job, int informationClass, ref ExtendedLimit value, int size);
    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern SafeFileHandle CreateJobObjectW(nint attributes, nint name);
    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool AssignProcessToJobObject(SafeFileHandle job, SafeProcessHandle process);
    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool IsProcessInJob(SafeProcessHandle process, SafeFileHandle job, out bool member);
    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool QueryInformationJobObject(SafeFileHandle job, int informationClass, out Accounting value, int size, nint length);
    [DllImport("kernel32.dll", ExactSpelling = true, SetLastError = true)]
    private static extern bool TerminateJobObject(SafeFileHandle job, uint exitCode);
}
