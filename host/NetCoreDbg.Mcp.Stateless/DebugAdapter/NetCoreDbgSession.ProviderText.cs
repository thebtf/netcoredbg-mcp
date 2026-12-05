using System.Runtime.InteropServices;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    private readonly object _providerGrantGate = new();
    private bool _providerGrantsClosed;
    private void CloseProviderGrants() { lock (_providerGrantGate) _providerGrantsClosed = true; }
    private volatile bool _providerLaunchAccepted;
    private volatile bool _providerAttachTargetChanged;

    // This lease observes the exact kernel object. It grants no UI, debugger or cleanup authority.
    internal sealed class ProviderTextTargetLease : NativeUi.IProviderTextTarget, NativeUi.INativeUiProcessIdentity
    {
        private NetCoreDbgSession? _session;
        private SafeProcessHandle? _source;
        private readonly SafeProcessHandle _held;
        private readonly bool _requireExactLaunch;
        public int ProcessId { get; }
        public long CreationFileTime { get; }
        private string? _processIdentity;
        string NativeUi.INativeUiProcessIdentity.ProcessIdentity => _processIdentity ??=
            FormattableString.Invariant($"process_{ProcessId}_start_{DateTime.FromFileTimeUtc(CreationFileTime).Ticks}");

        private ProviderTextTargetLease(NetCoreDbgSession session, SafeProcessHandle source, SafeProcessHandle held,
            int pid, long birth, bool requireExactLaunch) =>
            (_session, _source, _held, ProcessId, CreationFileTime, _requireExactLaunch) =
            (session, source, held, pid, birth, requireExactLaunch);

        internal static ProviderTextTargetLease? Acquire(NetCoreDbgSession session, bool write)
        {
            var source = session.ProviderTextSource(out var pid, out var launched);
            var requireExactLaunch = write && launched;
            if (source is null || (requireExactLaunch && !session.HasNativeLaunchHistory(pid))) return null;
            SafeProcessHandle? held = null;
            try
            {
                // Noninheritable duplicate of our query/synchronize handle; never reopen a PID.
                const uint sameAccess = 2;
                if (!DuplicateProviderHandle(-1, source, -1, out held, 0, false, sameAccess) ||
                    !WindowsNativeSceneProcess.TryReadCreationFileTime(held, out var birth)) return null;
                var lease = new ProviderTextTargetLease(session, source, held, pid, birth, requireExactLaunch);
                if (!lease.IsCurrent) return null;
                held = null;
                return lease;
            }
            catch (ObjectDisposedException) { return null; } // Retirement closed the source before duplication.
            finally { held?.Dispose(); }
        }

        public bool IsCurrent => Volatile.Read(ref _session) is { } session && Volatile.Read(ref _source) is { } source &&
            !_held.IsClosed && ReferenceEquals(source, session.ProviderTextSource(out var pid, out _)) &&
            pid == ProcessId && WindowsNativeSceneProcess.IsAlive(_held);

        public bool TryMark(Func<bool> marker)
        {
            if (Volatile.Read(ref _session) is not { } session) return false;
            lock (session._providerGrantGate)
            {
                // Never take a DAP lifecycle lock under this gate. All target-changing lifecycle
                // paths close the grant before retiring their original identity.
                if (session._providerGrantsClosed || !ReferenceEquals(Volatile.Read(ref _session), session) ||
                    !session.IsUsable || !WindowsNativeSceneProcess.IsAlive(_held) ||
                    (_requireExactLaunch && !session.HasNativeLaunchHistory(ProcessId))) return false;
                return marker();
            }
        }

        // An uncertain write needs only its independent exit handle, not the session, its debugger or its output.
        public void ObserveExitOnly()
        {
            Interlocked.Exchange(ref _session, null);
            Interlocked.Exchange(ref _source, null);
        }

        public bool HasExited => WindowsNativeSceneProcess.IsExited(_held);
        public void Dispose()
        {
            ObserveExitOnly();
            _held.Dispose();
        }
    }

    private SafeProcessHandle? ProviderTextSource(out int pid, out bool launched)
    {
        pid = 0;
        launched = false;
        if (!OperatingSystem.IsWindows() || Volatile.Read(ref _nativeUiInvokeAuthorityInvalidated) != 0 || !IsUsable) return null;
        lock (_cleanupGate)
        {
            if (_cleanupTask is not null || _attachClosing) return null;
            if (_attachTarget is { } attached)
            {
                if (_providerAttachTargetChanged || _attachHandshake?.IsCompletedSuccessfully != true) return null;
                pid = _attachProcessId;
                return attached;
            }
        }
        lock (_nativeSceneTargetIdentityGate)
        {
            if (!_providerLaunchAccepted || _nativeSceneCaptureAuthorityInvalidated != 0 ||
                _nativeSceneTargetIdentity is not { } identity || _nativeSceneLaunchTarget is not { } target) return null;
            pid = identity.ProcessId;
            launched = true;
            return target;
        }
    }

    internal ProviderTextTargetLease? AcquireProviderTextTarget() => ProviderTextTargetLease.Acquire(this, write: false);

    internal ProviderTextTargetLease? AcquireProviderTextWriteTarget() => ProviderTextTargetLease.Acquire(this, write: true);

    [DllImport("kernel32.dll", EntryPoint = "DuplicateHandle", ExactSpelling = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool DuplicateProviderHandle(nint sourceProcess, SafeProcessHandle source, nint destinationProcess,
        out SafeProcessHandle copy, uint access, [MarshalAs(UnmanagedType.Bool)] bool inherit, uint flags);
}
