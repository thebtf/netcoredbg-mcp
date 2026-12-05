using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using NetCoreDbg.Mcp.Stateless.NativeScene;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    private const string LinuxStockDebuggerSha256 = "03DBC5DD30471FF5648A973E9B1542FEA6ACA345FD913292159904C44AAF8C1A";
    private const string LinuxStockShimSha256 = "4F45A9CAAD30619B36E083711D2E94817454BA976F46BCC229FBC93F24242990";

    private sealed class LinuxAttachCleanupUnconfirmedException(Exception inner)
        : InvalidOperationException("The Linux attach endpoint cleanup is unconfirmed.", inner);

    private LinuxClrAttachTarget? _linuxAttachTarget;
    private LinuxClrAttachPipeLease? _linuxAttachPipes;
    private bool _qualifiedPassiveAdapter;
    private volatile bool _passiveAdapterStopped;

    internal static bool SupportsProcessBoundAttach => OperatingSystem.IsWindows() ||
        OperatingSystem.IsLinux() && RuntimeInformation.ProcessArchitecture == Architecture.X64;

    internal bool PassiveAdapterStopped => _passiveAdapterStopped;

    private bool HasAttachTarget => _attachTarget is not null || _linuxAttachTarget is not null;

    private bool AttachTargetCurrent() => _linuxAttachTarget is { } linux
        ? linux.IsCurrent() && _linuxAttachPipes!.OriginalsAndLinksMatch() && linux.IsCurrent()
        : _attachTarget is { } windows && WindowsNativeSceneProcess.IsAlive(windows);

    private static async Task<NetCoreDbgSession> PrepareLinuxAttachAsync(string debuggerPath, int processId,
        TimeSpan initializeTimeout, TimeSpan requestTimeout, TimeSpan stopTimeout, CancellationToken cancellationToken,
        Action<string>? resourceEventObserver, Action<object>? beforeAttachInitializeForTest)
    {
        Process? adapter = null;
        LinuxClrAttachTarget? target = null;
        LinuxClrAttachPipeLease? pipes = null;
        NetCoreDbgSession? session = null;
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            var executable = Path.IsPathFullyQualified(debuggerPath) ? debuggerPath : DapLaunchEnvironment.FindExecutable(debuggerPath);
            if (executable is null || !MatchesDigest(executable, LinuxStockDebuggerSha256) ||
                !MatchesDigest(Path.Combine(Path.GetDirectoryName(executable)!, "libdbgshim.so"), LinuxStockShimSha256))
                throw new InvalidOperationException("Linux attach requires the qualified stock debugger and its adjacent shim.");

            target = LinuxClrAttachTarget.Open(processId);
            pipes = LinuxClrAttachPipeLease.Open(target.ClrTempDirectory, processId, target.KernelStartTicks);
            if (!target.IsCurrent() || !pipes.OriginalsAndLinksMatch())
                throw new InvalidOperationException("The original Linux target or CLR endpoints changed during preparation.");

            var startInfo = new ProcessStartInfo(executable)
            {
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                ArgumentList = { "--interpreter=vscode" },
            };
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
                _qualifiedPassiveAdapter = true,
            };
            adapter = null;
            target = null;
            pipes = null;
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
                else if (adapter is not null && !adapter.HasExited)
                {
                    adapter.Kill(); // The attach request was never admitted. Only the direct adapter is owned.
                    await adapter.WaitForExitAsync().WaitAsync(stopTimeout).ConfigureAwait(false);
                }
            }
            catch (Exception cleanupFailure)
            {
                throw new DapStartupCleanupException(startupFailure, cleanupFailure, session);
            }
            throw;
        }
        finally
        {
            try { adapter?.Dispose(); }
            finally
            {
                try { pipes?.Dispose(); }
                finally { target?.Dispose(); }
            }
        }
    }

    private static bool MatchesDigest(string path, string expected)
    {
        try
        {
            using var file = File.OpenRead(path);
            return Convert.ToHexString(SHA256.HashData(file)) == expected;
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            return false;
        }
    }

    private bool LivePassiveTargetRemainsUnowned() => _linuxAttachTarget is { } linux
        ? linux.IsCurrent()
        : _attachTarget is { } windows && WindowsNativeSceneProcess.IsAlive(windows) &&
            _processTreeOwnership is WindowsProcessTreeOwnership job && job.ConfirmsOutside(windows);

    internal async Task RetirePassiveAttachAsync()
    {
        var acknowledged = false;
        try { acknowledged = await DisconnectAttachOnceAsync(CancellationToken.None).ConfigureAwait(false); }
        catch (Exception) { /* The target's lifetime remains the only fallback authority. */ }

        if (_qualifiedPassiveAdapter && acknowledged && AttachFrameWritten && !AttachStreamUncertain && LivePassiveTargetRemainsUnowned())
        {
            // The stock adapter has no reliable CLR-detach acknowledgement. Its own clean
            // exit can settle the MCP session without claiming to know the target's CLR state.
            try
            {
                _input.Dispose();
                await _process.WaitForExitAsync().WaitAsync(_stopTimeout).ConfigureAwait(false);
                if (_process.ExitCode == 0 && LivePassiveTargetRemainsUnowned())
                    _passiveAdapterStopped = true;
            }
            catch (Exception error) when (error is IOException or InvalidOperationException or TimeoutException)
            {
                // Do not force cleanup or replay disconnect while the external target is live.
            }
        }

        if (AttachMayHaveDispatched && !_passiveAdapterStopped)
            await WaitForAttachTargetExitAsync().ConfigureAwait(false);
        await StopForOwnerAsync(CancellationToken.None).ConfigureAwait(false);
    }
}
