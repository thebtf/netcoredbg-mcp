using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    private static readonly uint SmokeMemoryCountersSize = (uint)Marshal.SizeOf<SmokeMemoryCounters>();

    internal (int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)? CaptureWindowsSmokeProcessMetric(int? requestedPid)
    {
        if (!OperatingSystem.IsWindows()) return null;

        lock (_cleanupGate)
        lock (_stateGate)
        {
            if (_cleanupTask is not null || _attachClosing || _inspectionClosed ||
                _executionAdmission == ExecutionAdmission.Closing || !IsUsable) return null;

            if (_attachTarget is { } attached)
            {
                if (_providerAttachTargetChanged || _attachHandshake?.IsCompletedSuccessfully != true) return null;
                var sample = Sample(attached, _attachProcessId);
                return _providerAttachTargetChanged ? null : sample;
            }

            lock (_nativeSceneTargetIdentityGate)
            {
                if (!_providerLaunchAccepted || Volatile.Read(ref _nativeSceneCaptureAuthorityInvalidated) != 0 ||
                    _nativeSceneTargetIdentity is not { } identity || _nativeSceneLaunchTarget is not { } launched) return null;

                var sample = Sample(launched, identity.ProcessId);
                return Volatile.Read(ref _nativeSceneCaptureAuthorityInvalidated) == 0 ? sample : null;
            }
        }

        (int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)? Sample(SafeProcessHandle target, int pid)
        {
            if (pid <= 0 || (requestedPid is { } requested && requested != pid) || target.IsClosed ||
                !WindowsNativeSceneProcess.IsAlive(target) ||
                !WindowsNativeSceneProcess.TryReadCreationFileTime(target, out var birth)) return null;

            var counters = new SmokeMemoryCounters { Size = SmokeMemoryCountersSize };
            if (!GetSmokeProcessMemoryInfo(target, ref counters, SmokeMemoryCountersSize) ||
                !WindowsNativeSceneProcess.TryReadCreationFileTime(target, out var currentBirth) || currentBirth != birth ||
                !WindowsNativeSceneProcess.IsAlive(target) || !IsUsable) return null;

            if (counters.Size == SmokeMemoryCountersSize)
                return (pid, (ulong)birth, (ulong)counters.WorkingSetSize, (ulong)counters.PrivateUsage);
            if (counters.Size == SmokeMemoryCountersSize - (uint)IntPtr.Size)
                return (pid, (ulong)birth, (ulong)counters.WorkingSetSize, null);
            return null;
        }
    }

    // PROCESS_MEMORY_COUNTERS_EX extends PROCESS_MEMORY_COUNTERS by one SIZE_T field.
    [StructLayout(LayoutKind.Sequential)]
    private struct SmokeMemoryCounters
    {
        public uint Size;
        public uint PageFaultCount;
        public nuint PeakWorkingSetSize;
        public nuint WorkingSetSize;
        public nuint QuotaPeakPagedPoolUsage;
        public nuint QuotaPagedPoolUsage;
        public nuint QuotaPeakNonPagedPoolUsage;
        public nuint QuotaNonPagedPoolUsage;
        public nuint PagefileUsage;
        public nuint PeakPagefileUsage;
        public nuint PrivateUsage;
    }

    [DllImport("kernel32.dll", EntryPoint = "K32GetProcessMemoryInfo", ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetSmokeProcessMemoryInfo(SafeProcessHandle process, ref SmokeMemoryCounters counters, uint size);
}
