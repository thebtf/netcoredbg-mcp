namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    internal (int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)? CaptureLinuxAttachedSmokeProcessMetric(int? requestedPid)
    {
        if (!OperatingSystem.IsLinux()) return null;

        lock (_cleanupGate)
        lock (_stateGate)
        {
            if (_cleanupTask is not null || _attachClosing || _inspectionClosed ||
                _executionAdmission == ExecutionAdmission.Closing || !IsUsable ||
                _providerAttachTargetChanged || _attachHandshake?.IsCompletedSuccessfully != true ||
                _linuxAttachTarget is not { } target || (requestedPid is { } requested && requested != target.ProcessId))
                return null;

            if (target.CaptureWorkingSetBytes() is not { } bytes || _providerAttachTargetChanged || !IsUsable)
                return null;

            return (target.ProcessId, target.KernelStartTicks, bytes, null);
        }
    }
}
