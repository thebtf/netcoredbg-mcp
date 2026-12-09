using System.Diagnostics;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    internal sealed class AttachResourceCleanupUnconfirmedException(Exception inner)
        : InvalidOperationException("The passive attach resource cleanup is unconfirmed.", inner);

    internal sealed class UnadoptedAttachCleanupException(Func<Task> cleanup, Exception inner)
        : InvalidOperationException("Resources from an incomplete attach startup are still owned.", inner)
    {
        internal Func<Task> Retry { get; } = cleanup;
    }

    private LinuxClrAttachTarget? _linuxAttachTarget;
    private LinuxClrAttachPipeLease? _linuxAttachPipes;
    private PassiveStockAdapterStage? _passiveAdapterStage;
    private volatile bool _passiveAdapterStopped;

    internal static bool SupportsAttach => OperatingSystem.IsWindows() || LinuxClrAttachTarget.Supported || SupportsDarwinAttachProof;

    private static bool SupportsDarwinAttachProof =>
#if NCD_DARWIN_STOCK_ATTACH_PROOF
        DarwinClrAttachTarget.Supported;
#else
        false;
#endif

    internal bool PassiveAdapterStopped => _passiveAdapterStopped;

    private bool IsPosixPassiveAttach => _linuxAttachTarget is not null || _darwinAttachTarget is not null;

    private bool HasAttachTarget => _attachTarget is not null || IsPosixPassiveAttach;

    private bool AttachTargetCurrent() => _darwinAttachTarget is { } darwin
        ? darwin.IsCurrent() && _darwinAttachPipes!.OriginalsAndLinksMatch() && darwin.IsCurrent()
        : _linuxAttachTarget is { } linux
        ? linux.IsCurrent() && _linuxAttachPipes!.OriginalsAndLinksMatch() && linux.IsCurrent()
        : _attachTarget is { } windows && WindowsNativeSceneProcess.IsAlive(windows);

    private static async Task<NetCoreDbgSession> PrepareLinuxAttachAsync(string debuggerPath, int processId,
        TimeSpan initializeTimeout, TimeSpan requestTimeout, TimeSpan stopTimeout, CancellationToken cancellationToken,
        Action<string>? resourceEventObserver, Action<object>? beforeAttachInitializeForTest)
    {
        Process? adapter = null;
        LinuxClrAttachTarget? target = null;
        LinuxClrAttachPipeLease? pipes = null;
        PassiveStockAdapterStage? stage = null;
        NetCoreDbgSession? session = null;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            target = LinuxClrAttachTarget.Open(processId);
            pipes = LinuxClrAttachPipeLease.Open(target.ClrTempDirectory, processId, target.KernelStartTicks);
            if (!target.IsCurrent() || !pipes.OriginalsAndLinksMatch())
                throw new InvalidOperationException("The original Linux target or CLR endpoints changed during preparation.");

            stage = PassiveStockAdapterStage.TryCreate(debuggerPath, cancellationToken)
                ?? throw new InvalidOperationException("Linux attach requires the verified stock debugger package.");
            var startInfo = new ProcessStartInfo(stage.ExecutablePath)
            {
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                ArgumentList = { "--interpreter=vscode" },
            };
            foreach (var name in startInfo.Environment.Keys.Where(static name => name.StartsWith("LD_", StringComparison.Ordinal)).ToArray())
                startInfo.Environment.Remove(name);
            startInfo.Environment["TMPDIR"] = pipes.TemporaryDirectory;
            startInfo.Environment["TMP"] = pipes.TemporaryDirectory;
            startInfo.Environment["TEMP"] = pipes.TemporaryDirectory;
            cancellationToken.ThrowIfCancellationRequested();
            adapter = Process.Start(startInfo) ?? throw new InvalidOperationException("Could not start the qualified attach adapter.");
            session = new NetCoreDbgSession(adapter, adapter.StandardInput.BaseStream, adapter.StandardOutput.BaseStream,
                adapter.StandardError.BaseStream, requestTimeout, stopTimeout, null, resourceEventObserver: resourceEventObserver)
            {
                _attachProcessId = processId,
                _linuxAttachTarget = target,
                _linuxAttachPipes = pipes,
                _passiveAdapterStage = stage,
            };
            adapter = null;
            target = null;
            pipes = null;
            stage = null;
            beforeAttachInitializeForTest?.Invoke(session);
            await session.InitializeProtocolAsync(initializeTimeout, cancellationToken).ConfigureAwait(false);
            if (!session.AttachTargetCurrent())
                throw new InvalidOperationException("The original Linux target or CLR endpoints changed before initialization completed.");
            return session;
        }
        catch (Exception startupFailure)
        {
            if (!startupFailure.Data.Contains(NativeStartupDiagnostic.PhaseKey))
                startupFailure.Data[NativeStartupDiagnostic.PhaseKey] = session?._startupPhase ?? NativeStartupDiagnostic.PhaseProcessStartup;
            try
            {
                if (session is not null)
                {
                    session._forceCleanup.Cancel();
                    await session.EnsureCleanupAsync().ConfigureAwait(false);
                }
                else if (adapter is not null || pipes is not null || stage is not null)
                    await RollBackUnadoptedAttachAsync(adapter, null, pipes, stage, stopTimeout).ConfigureAwait(false);
            }
            catch (Exception cleanupFailure)
            {
                throw new DapStartupCleanupException(startupFailure, cleanupFailure,
                    cleanupFailure is AttachResourceCleanupUnconfirmedException ? session : null);
            }
            throw;
        }
        finally { target?.Dispose(); }
    }

    private static async Task RollBackUnadoptedAttachAsync(Process? adapter, WindowsProcessTreeLaunch? windows,
        LinuxClrAttachPipeLease? pipes, PassiveStockAdapterStage? stage, TimeSpan timeout, DarwinClrAttachPipeLease? darwinPipes = null)
    {
        try { await CleanupAsync().ConfigureAwait(false); }
        catch (Exception failure) { throw new UnadoptedAttachCleanupException(CleanupAsync, failure); }

        async Task CleanupAsync()
        {
            // No attach frame was admitted. Prove exit of our own adapter before deleting
            // anything it might still use; the external target is not part of this owner.
            if (windows is not null)
            {
                windows.Ownership.Terminate();
                await windows.Process.WaitForExitAsync().WaitAsync(timeout).ConfigureAwait(false);
                await windows.Ownership.WaitForDrainAsync(timeout).ConfigureAwait(false);
                var exited = windows;
                windows = null;
                exited.Dispose();
            }
            if (adapter is not null)
            {
                if (!adapter.HasExited)
                {
                    try { adapter.Kill(); }
                    catch (InvalidOperationException) when (adapter.HasExited) { }
                    await adapter.WaitForExitAsync().WaitAsync(timeout).ConfigureAwait(false);
                }
                adapter.Dispose();
                adapter = null;
            }
            if (ReleaseExitedAttachResources(ref stage, ref pipes, ref darwinPipes) is { } failure)
                System.Runtime.ExceptionServices.ExceptionDispatchInfo.Capture(failure).Throw();
        }
    }

    private static Exception? ReleaseExitedAttachResources(ref PassiveStockAdapterStage? stage, ref LinuxClrAttachPipeLease? pipes,
        ref DarwinClrAttachPipeLease? darwinPipes)
    {
        Exception? error = null;
        Release(ref stage, ref error);
        Release(ref pipes, ref error);
        Release(ref darwinPipes, ref error);
        return error;

        static void Release<T>(ref T? resource, ref Exception? error) where T : class, IDisposable
        {
            try { resource?.Dispose(); resource = null; }
            catch (Exception failure) { error = error is null ? failure : new AggregateException(error, failure); }
        }
    }

    private bool LivePassiveTargetRemainsUnowned() => _darwinAttachTarget is { } darwin ? darwin.IsCurrent() :
        _linuxAttachTarget is { } linux
        ? !linux.IsExited
        : _attachTarget is { } windows && WindowsNativeSceneProcess.IsAlive(windows) &&
            _processTreeOwnership is WindowsProcessTreeOwnership job && job.ConfirmsOutside(windows);

    internal async Task RetirePassiveAttachAsync()
    {
        var disconnect = DisconnectAttachOnceAsync();
        if (disconnect is null)
        {
            await StopForOwnerAsync(CancellationToken.None).ConfigureAwait(false);
            return;
        }
        using var exitObservation = AttachMayHaveDispatched ? new CancellationTokenSource() : null;
        var targetExit = exitObservation is null ? null : WaitForAttachTargetExitAsync(exitObservation.Token);
        try
        {
            if (targetExit is not null && ReferenceEquals(await Task.WhenAny(disconnect, targetExit).ConfigureAwait(false), targetExit))
            {
                await targetExit.ConfigureAwait(false);
                // Let a correlated exchange settle if it can; an original target that is
                // known dead cannot be detached later by a custom adapter withholding a reply.
                try { _ = await disconnect.WaitAsync(_stopTimeout).ConfigureAwait(false); }
                catch (TimeoutException) when (!disconnect.IsCompleted) { _attachReplyLifetime!.Cancel(); }
                catch (Exception) when (disconnect.IsCompleted) { /* Observed below. */ }
            }

            var acknowledged = false;
            try { acknowledged = await disconnect.ConfigureAwait(false); }
            catch (Exception) { /* The target's lifetime remains the only fallback authority. */ }

            if (_passiveAdapterStage is not null && acknowledged && _attachFrameWritten && !_attachStreamUncertain && LivePassiveTargetRemainsUnowned())
            {
                // The stock adapter has no reliable CLR-detach acknowledgement. Its own clean
                // exit can settle the MCP session without claiming to know the target's CLR state.
                try
                {
                    _input.Dispose();
                    using var observation = new PeriodicTimer(TimeSpan.FromMilliseconds(50));
                    while (!HasExited() && !AttachTargetExited)
                        await observation.WaitForNextTickAsync().ConfigureAwait(false);
                    if (HasExited() && _process.ExitCode == 0 && LivePassiveTargetRemainsUnowned())
                        _passiveAdapterStopped = true;
                }
                catch (Exception error) when (error is IOException or InvalidOperationException or System.ComponentModel.Win32Exception)
                {
                    // Do not force cleanup or replay disconnect while the external target is live.
                }
            }

            if (AttachMayHaveDispatched && !_passiveAdapterStopped)
                await (targetExit ?? WaitForAttachTargetExitAsync()).ConfigureAwait(false);
        }
        finally
        {
            if (exitObservation is not null)
            {
                exitObservation.Cancel();
                try { await targetExit!.ConfigureAwait(false); }
                catch (OperationCanceledException) when (exitObservation.IsCancellationRequested) { }
            }
        }
        await StopForOwnerAsync(CancellationToken.None).ConfigureAwait(false);
    }
}
