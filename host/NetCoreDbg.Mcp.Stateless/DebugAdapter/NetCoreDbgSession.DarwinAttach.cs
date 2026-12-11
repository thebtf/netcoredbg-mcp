using System.Diagnostics;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    private DarwinClrAttachTarget? _darwinAttachTarget;
    private DarwinClrAttachPipeLease? _darwinAttachPipes;

    internal static async Task<NetCoreDbgSession> PrepareDarwinAttachAsync(string debuggerPath, int processId,
        TimeSpan initializeTimeout, TimeSpan requestTimeout, TimeSpan stopTimeout, CancellationToken cancellationToken,
        Action<string>? resourceEventObserver = null, Action<object>? beforeAttachInitializeForTest = null)
    {
        Process? adapter = null;
        DarwinClrAttachPipeLease? pipes = null;
        PassiveStockAdapterStage? stage = null;
        NetCoreDbgSession? session = null;
        var phase = "darwin-original-process";
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            var target = DarwinClrAttachTarget.Open(processId);
            phase = "darwin-clr-endpoints";
            pipes = DarwinClrAttachPipeLease.Open(target);
            phase = "darwin-stock-stage";
            stage = PassiveStockAdapterStage.TryCreate(debuggerPath, cancellationToken)
                ?? throw new InvalidOperationException("Darwin attach requires the verified stock debugger package.");
            var startInfo = new ProcessStartInfo(stage.ExecutablePath)
            {
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                ArgumentList = { "--interpreter=vscode" },
            };
            foreach (var name in startInfo.Environment.Keys.Where(static name => name.StartsWith("DYLD_", StringComparison.Ordinal)).ToArray())
                startInfo.Environment.Remove(name);
            startInfo.Environment["TMPDIR"] = pipes.TemporaryDirectory;
            startInfo.Environment["TMP"] = pipes.TemporaryDirectory;
            startInfo.Environment["TEMP"] = pipes.TemporaryDirectory;
            phase = "darwin-target-recheck";
            if (!target.IsCurrent() || !pipes.OriginalsAndLinksMatch())
                throw new InvalidOperationException("The original Darwin target or CLR endpoints changed during preparation.");
            cancellationToken.ThrowIfCancellationRequested();
            phase = NativeStartupDiagnostic.PhaseProcessStartup;
            adapter = Process.Start(startInfo) ?? throw new InvalidOperationException("Could not start the qualified Darwin attach adapter.");
            session = new NetCoreDbgSession(adapter, adapter.StandardInput.BaseStream, adapter.StandardOutput.BaseStream,
                adapter.StandardError.BaseStream, requestTimeout, stopTimeout, null, resourceEventObserver: resourceEventObserver)
            {
                _attachProcessId = processId,
                _darwinAttachTarget = target,
                _darwinAttachPipes = pipes,
                _passiveAdapterStage = stage,
            };
            adapter = null;
            pipes = null;
            stage = null;
            beforeAttachInitializeForTest?.Invoke(session);
            await session.InitializeProtocolAsync(initializeTimeout, cancellationToken).ConfigureAwait(false);
            if (!session.AttachTargetCurrent())
                throw new InvalidOperationException("The original Darwin target or CLR endpoints changed before initialization completed.");
            return session;
        }
        catch (Exception startupFailure)
        {
            if (!startupFailure.Data.Contains(NativeStartupDiagnostic.PhaseKey))
                startupFailure.Data[NativeStartupDiagnostic.PhaseKey] = session?._startupPhase ?? phase;
            try
            {
                if (session is not null)
                {
                    session._forceCleanup.Cancel();
                    await session.EnsureCleanupAsync().ConfigureAwait(false);
                }
                else
                {
                    if (startupFailure is DarwinClrAttachPipeLease.AdmissionCleanupException refused) pipes = refused.Lease;
                    if (startupFailure is PassiveStockAdapterStageCleanupException staging) stage = staging.Stage;
                    if (adapter is not null || pipes is not null || stage is not null)
                        await RollBackUnadoptedAttachAsync(adapter, null, null, stage, stopTimeout, pipes).ConfigureAwait(false);
                }
            }
            catch (Exception cleanupFailure)
            {
                throw new DapStartupCleanupException(startupFailure, cleanupFailure,
                    cleanupFailure is AttachResourceCleanupUnconfirmedException ? session : null);
            }
            throw;
        }
    }
}
