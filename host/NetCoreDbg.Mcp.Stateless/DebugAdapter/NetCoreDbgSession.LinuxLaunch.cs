using System.Buffers.Binary;
using System.Diagnostics;
using System.Globalization;
using System.Net.Sockets;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Versioning;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LinuxClrAttachTarget;
using LinuxLaunchStage = NetCoreDbg.Mcp.Stateless.NativeStartupDiagnostic.LinuxLaunchStage;
using LinuxLaunchTrace = NetCoreDbg.Mcp.Stateless.NativeStartupDiagnostic.LinuxLaunchTrace;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed partial class NetCoreDbgSession
{
    private LinuxLaunchCustody? _linuxLaunchCustody;
    private NativeStartupDiagnostic.LinuxLaunchTrace? _linuxLaunchTrace;

    internal sealed class LinuxLaunchCleanupUnconfirmedException(Exception inner)
        : IOException("The original Linux launch cleanup is unconfirmed; retry cleanup with the same owner.", inner);

    private sealed class LinuxLaunchCustody : IDisposable
    {
        private const string HelperName = "netcoredbg-mcp-linux-launch";
        private const string SocketName = "s";
        private const ushort SocketMode = 0xC000;
        private const int TryAgain = 11;
        private const int Interrupted = 4;
        private const int Missing = 2;
        private const int NoSuchProcess = 3;
        private const int SocketCreationFlags = 0x800 | CloseOnExec;
        private const int MaximumManifest = 4096;
        private static readonly UTF8Encoding Utf8 = new(false, true);
        private static readonly TimeSpan PollInterval = TimeSpan.FromMilliseconds(10);
        private static readonly string? HelperDigest = typeof(NetCoreDbgSession).Assembly
            .GetCustomAttributes<AssemblyMetadataAttribute>().SingleOrDefault(attribute => attribute.Key == "LinuxLaunchHelperSha256")?.Value;

        private enum Phase { AwaitingHandoff, PinnedBeforeExec, Committed, Confirmed, Closing }
        private sealed record LaunchRecipe(string Argv0, string PublicName, string? ImplicitAssembly, SafeFileHandle Descriptor);
        private readonly record struct Birth(int Parent, int Group, ulong Ticks);

        private sealed record ProcessPin(int Pid, SafeFileHandle Descriptor, SafeFileHandle Directory, ulong Mount, Birth Birth) : IDisposable
        {
            public void Dispose()
            {
                Directory.Dispose();
                Descriptor.Dispose();
            }
        }

        private readonly object _gate = new();
        private readonly CancellationTokenSource _closing = new();
        private readonly TaskCompletionSource<bool> _processEvent = new(TaskCreationOptions.RunContinuationsAsynchronously);
        private readonly SafeFileHandle _proc;
        private readonly ulong _procMount;
        private readonly ProcessScope _scope;
        private readonly uint _uid;
        private readonly uint _gid;
        private readonly ProcessPin _adapter;
        private readonly ProcessPin _guardian;
        private readonly FileIdentity _helperImage;
        private readonly SafeFileHandle _helper;
        private readonly string _helperPath;
        private readonly LaunchRecipe _recipe;
        private readonly LinuxLaunchTrace _trace;
        private readonly SafeFileHandle _tmp;
        private readonly SafeSocketHandle _listener;
        private readonly string _directoryName = "ncdl-" + Guid.NewGuid().ToString("N");
        private SafeFileHandle? _rendezvous;
        private FileIdentity? _directoryIdentity;
        private FileIdentity? _socketIdentity;
        private bool _directoryCreated;
        private bool _socketBound;
        private Phase _phase;
        private ProcessPin? _target;
        private bool _conflictingEvent;
        private bool _terminal;
        private bool _exitObserved;
        private Task? _handoff;

        private LinuxLaunchCustody(SafeFileHandle proc, ulong mount, ProcessScope scope, uint uid, uint gid,
            ProcessPin guardian, ProcessPin adapter, SafeFileHandle helper, FileIdentity helperImage, string helperPath,
            LaunchRecipe recipe, SafeFileHandle tmp, SafeSocketHandle listener, LinuxLaunchTrace trace)
        {
            _proc = proc;
            _procMount = mount;
            _scope = scope;
            _uid = uid;
            _gid = gid;
            _guardian = guardian;
            _adapter = adapter;
            _helper = helper;
            _helperImage = helperImage;
            _helperPath = helperPath;
            _recipe = recipe;
            _trace = trace;
            _tmp = tmp;
            _listener = listener;
        }

        [SupportedOSPlatform("linux")]
        internal static LinuxLaunchCustody? TryCreate(int guardianPid, string debuggerPath,
            DapLaunchArguments original, bool inheritedPathRemoved, LinuxLaunchTrace trace)
        {
            trace.Advance(LinuxLaunchStage.UnsupportedArchitecture);
            if (!Supported) return null;
            trace.Advance(LinuxLaunchStage.MissingHelperDigest);
            if (HelperDigest is null) return null;
            trace.Advance(LinuxLaunchStage.UnsupportedLaunchPath);
            if (!Path.IsPathFullyQualified(debuggerPath) || !Path.IsPathFullyQualified(original.Program) ||
                original.Program.Contains('"')) return null;
            trace.Advance(LinuxLaunchStage.CheckProcScope);

            SafeFileHandle? proc = null, helper = null, tmp = null;
            SafeSocketHandle? listener = null;
            ProcessPin? guardian = null, adapter = null;
            LaunchRecipe? recipe = null;
            bool selected = false;
            try
            {
                uint uid = GetEffectiveUid(), gid = GetEffectiveGid();
                proc = OpenProc();
                ulong mount = ReadIdentity(proc, DirectoryMode).Mount;
                using var self = OpenSelf(proc, mount);
                using var root = OpenProcRoot(self, mount);
                var scope = ReadScope(self, mount, root);
                using (var selfPidfd = RequireDescriptor(OpenPidfd(434, Environment.ProcessId, 0)))
                    if (SignalPidfd(424, selfPidfd, 0, 0, 0) != 0 || LinuxClrAttachTarget.HasExited(selfPidfd)) return null;

                trace.Advance(LinuxLaunchStage.PinGuardian);
                guardian = Pin(proc, mount, scope, uid, guardianPid, RequireDescriptor(OpenPidfd(434, guardianPid, 0)));
                if (guardian.Birth.Parent != Environment.ProcessId || guardian.Birth.Group != guardianPid) return null;
                trace.Advance(LinuxLaunchStage.PinAdapter);
                var children = ReadChildPids(guardianPid);
                if (children.Count != 1) return null;
                int adapterPid = children.Single();
                adapter = Pin(proc, mount, scope, uid, adapterPid, RequireDescriptor(OpenPidfd(434, adapterPid, 0)));
                if (adapter.Birth.Parent != guardianPid || adapter.Birth.Group != guardianPid) return null;
                trace.Advance(LinuxLaunchStage.CheckStockAdapter);
                string? adapterPath = File.ResolveLinkTarget($"/proc/{adapterPid}/exe", returnFinalTarget: false)?.FullName;
                if (adapterPath is null) return null;
                using var declaredAdapter = RequireDescriptor(OpenNative(debuggerPath, PathOnly | CloseOnExec));
                using (var adapterImage = OpenChild(adapter.Directory, "exe", 0))
                {
                    if (ReadIdentity(adapterImage, RegularMode) != ReadIdentity(declaredAdapter, RegularMode)) return null;
                    using var executable = new FileStream(adapterImage, FileAccess.Read);
                    if (!PassiveStockAdapterStage.IsPinnedLinuxAdapter(executable, Path.GetDirectoryName(adapterPath)!)) return null;
                }
                if (LinuxClrAttachTarget.HasExited(adapter.Descriptor) || LinuxClrAttachTarget.HasExited(guardian.Descriptor)) return null;
                trace.Advance(LinuxLaunchStage.SelectRecipe);
                recipe = SelectRecipe(adapterPath, original, inheritedPathRemoved);
                if (recipe is null) return null;

                trace.Advance(LinuxLaunchStage.OpenRendezvous);
                tmp = RequireDescriptor(OpenNative("/tmp", PathOnly | CloseOnExec | DirectoryOnly | NoFollow));
                var (mode, owner) = ReadModeOwner(tmp);
                if (owner != 0 || ((mode & 0x12) != 0 && (mode & 0x200) == 0) || Access("/tmp", 3) != 0) return null;
                int fd = CreateSocket(1, 5 | SocketCreationFlags, 0);
                if (fd < 0) return null;
                listener = new SafeSocketHandle(fd, ownsHandle: true);

                trace.Advance(LinuxLaunchStage.CheckHelper);
                selected = true;
                string helperPath = Path.Combine(AppContext.BaseDirectory, HelperName);
                if (helperPath.Contains('"') || helperPath.Contains('\r') || helperPath.Contains('\n')) return null;
                helper = RequireDescriptor(OpenNative(helperPath, CloseOnExec | NoFollow | 0x800));
                var image = ReadIdentity(helper, RegularMode);
                var (helperMode, helperOwner) = ReadModeOwner(helper);
                if ((helperOwner != uid && helperOwner != 0) || (helperMode & 0xC12) != 0 || Access(helperPath, 1) != 0)
                    throw new IOException("The installed Linux launch helper mode or ownership is invalid.");
                using (var input = new FileStream(helper, FileAccess.Read))
                {
                    if (!IsNativeElf(helper) || !Convert.ToHexString(SHA256.HashData(input)).Equals(HelperDigest, StringComparison.OrdinalIgnoreCase))
                        throw new IOException("The installed Linux launch helper does not match the packaged executable.");
                    helper = RequireDescriptor(OpenNative(helperPath, PathOnly | CloseOnExec | NoFollow));
                    if (ReadIdentity(helper, RegularMode) != image)
                        throw new IOException("The installed Linux launch helper changed during verification.");
                }

                var result = new LinuxLaunchCustody(proc, mount, scope, uid, gid, guardian, adapter, helper, image, helperPath, recipe, tmp, listener, trace);
                guardian = adapter = null;
                recipe = null;
                proc = helper = tmp = null;
                listener = null;
                return result;
            }
            catch (Exception error) when (!selected && IsUnavailable(error))
            {
                trace.Fault(error);
                return null;
            }
            finally
            {
                listener?.Dispose();
                recipe?.Descriptor.Dispose();
                tmp?.Dispose();
                helper?.Dispose();
                adapter?.Dispose();
                guardian?.Dispose();
                proc?.Dispose();
            }
        }

        private static HashSet<int> ReadChildPids(int parent)
        {
            var children = new HashSet<int>();
            foreach (var task in Directory.EnumerateDirectories($"/proc/{parent}/task"))
            {
                try
                {
                    foreach (string child in File.ReadAllText(Path.Combine(task, "children")).Split(' ', StringSplitOptions.RemoveEmptyEntries | StringSplitOptions.TrimEntries))
                        if (int.TryParse(child, NumberStyles.None, CultureInfo.InvariantCulture, out int pid) && pid > 0) children.Add(pid);
                }
                catch (FileNotFoundException) { }
                catch (DirectoryNotFoundException) { }
            }
            return children;
        }

        private static LaunchRecipe? SelectRecipe(string adapterPath, DapLaunchArguments original, bool inheritedPathRemoved)
        {
            string cwd = original.WorkingDirectory ?? Environment.CurrentDirectory;
            if (!Path.IsPathFullyQualified(cwd) || !Directory.Exists(cwd)) return null;
            bool implicitDotnet = original.Program.EndsWith(".dll", StringComparison.Ordinal);
            string? executable = original.Program;
            if (implicitDotnet)
            {
                var appDir = Path.GetDirectoryName(adapterPath);
                if (appDir is null) return null;
                var path = inheritedPathRemoved ? [] : (Environment.GetEnvironmentVariable("PATH") ?? "").Split(':', StringSplitOptions.RemoveEmptyEntries);
                // PAL picks the first existing non-directory, even when it cannot execute it.
                executable = new[] { appDir + "/dotnet", "./dotnet" }.Concat(path.Select(dir => dir.EndsWith('/') ? dir + "dotnet" : dir + "/dotnet"))
                    .FirstOrDefault(candidate => ExistsAsFile(AtCwd(cwd, candidate)));
            }
            if (executable is null || executable.Contains('"') || executable.Contains('\0') ||
                executable.EndsWith('\\') || Utf8.GetByteCount(executable) > MaximumManifest - 2) return null;
            string fullPath = AtCwd(cwd, executable);
            if (Access(fullPath, 1) != 0) return null;
            SafeFileHandle? target = RequireDescriptor(OpenNative(fullPath, CloseOnExec | 0x800));
            try
            {
                var (mode, _) = ReadModeOwner(target);
                if ((mode & 0xFC00) != RegularMode || !HasNoLinuxFileCapabilities(target) || !IsNativeElf(target)) return null;
                var recipe = new LaunchRecipe(executable, implicitDotnet ? "dotnet" : original.Program,
                    implicitDotnet ? original.Program : null, target);
                target = null;
                return recipe;
            }
            finally { target?.Dispose(); }
        }

        private static string AtCwd(string cwd, string path) => path[0] == '/' ? path : cwd + "/" + path;

        private static bool ExistsAsFile(string path)
        {
            int descriptor = OpenNative(path, PathOnly | CloseOnExec);
            if (descriptor < 0)
            {
                int error = Marshal.GetLastPInvokeError();
                if (error is Missing or 20 /* ENOTDIR */) return false;
                throw Failure("resolve the existing stock executable");
            }
            using var file = new SafeFileHandle(descriptor, ownsHandle: true);
            return (ReadModeOwner(file).Mode & 0xF000) != DirectoryMode;
        }

        private static bool HasNoLinuxFileCapabilities(SafeFileHandle target)
        {
            nint size = ReadFileCapability(target, "security.capability", 0, 0);
            return size < 0 && Marshal.GetLastPInvokeError() is 61 or 95; // ENODATA or ENOTSUP
        }

        private static bool IsNativeElf(SafeFileHandle file)
        {
            Span<byte> header = stackalloc byte[20];
            return RandomAccess.Read(file, header, 0) == header.Length && header[..6].SequenceEqual("\u007fELF\u0002\u0001"u8) &&
                BinaryPrimitives.ReadUInt16LittleEndian(header[18..]) == (RuntimeInformation.ProcessArchitecture == Architecture.X64 ? 62 : 183);
        }

        internal DapLaunchArguments? Arm(DapLaunchArguments original, TimeSpan timeout, CancellationToken cancellationToken)
        {
            _trace.Advance(LinuxLaunchStage.ArmRendezvous);
            cancellationToken.ThrowIfCancellationRequested();
            if (MakeDirectory(_tmp, _directoryName, 0x1C0) != 0)
            {
                if (RendezvousUnavailable()) return null;
                throw Failure("create the private launch rendezvous");
            }
            _directoryCreated = true;
            _rendezvous = OpenChild(_tmp, _directoryName, PathOnly | DirectoryOnly | NoFollow);
            _directoryIdentity = ReadIdentity(_rendezvous, DirectoryMode);
            if (ReadModeOwner(_rendezvous) != (0x41C0, _uid)) throw new IOException("The Linux launch rendezvous is not private.");

            byte[] address = new byte[110];
            address[0] = 1;
            int length = Utf8.GetBytes($"/proc/self/fd/{_rendezvous.DangerousGetHandle()}/{SocketName}", address.AsSpan(2));
            if (Bind(_listener, address, (uint)(length + 3)) != 0)
            {
                if (!RendezvousUnavailable()) throw Failure("bind the private launch rendezvous");
                RemoveRendezvous();
                return null;
            }
            _socketBound = true;
            _socketIdentity = ReadIdentity(_rendezvous, SocketMode, SocketName, SymlinkNoFollow);
            if (Listen(_listener, 1) != 0)
            {
                if (!RendezvousUnavailable()) throw Failure("listen for the original Linux launch");
                RemoveRendezvous();
                return null;
            }
            _handoff = TrackHandoffAsync(timeout, cancellationToken);

            string rendezvous = $"{Environment.ProcessId}:/tmp/{_directoryName}/{SocketName}";
            string[] tail = original.Arguments ?? [];
            string[] args = new string[tail.Length + (_recipe.ImplicitAssembly is null ? 1 : 2)];
            args[0] = rendezvous;
            if (_recipe.ImplicitAssembly is { } assembly) args[1] = assembly;
            tail.CopyTo(args, args.Length - tail.Length);
            return original with { Program = _helperPath, Arguments = args };
        }

        private async Task TrackHandoffAsync(TimeSpan timeout, CancellationToken cancellationToken)
        {
            try
            {
                await AcceptHandoffAsync(timeout, cancellationToken).ConfigureAwait(false);
            }
            catch (OperationCanceledException) when (_closing.IsCancellationRequested)
            {
                _trace.InterruptedByCleanup();
                throw;
            }
            catch (Exception error)
            {
                _trace.Fault(error);
                throw;
            }
        }

        private async Task AcceptHandoffAsync(TimeSpan timeout, CancellationToken cancellationToken)
        {
            using var executable = _recipe.Descriptor;
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken, _closing.Token);
            deadline.CancelAfter(timeout);
            var token = deadline.Token;
            _trace.Advance(LinuxLaunchStage.AwaitPeer);
            using var peer = await AcceptAsync(token).ConfigureAwait(false);
            _trace.Advance(LinuxLaunchStage.CheckPeerCredentials);
            uint length = 12;
            if (GetPeerCredentials(peer.SafeHandle, 1, 17, out var credentials, ref length) != 0 || length != 12 ||
                credentials.Pid <= 0 || credentials.Uid != _uid || credentials.Gid != _gid)
                throw new InvalidDataException("Invalid Linux launch peer credentials.");

            _trace.Advance(LinuxLaunchStage.ReceivePidfd);
            SafeFileHandle? received = null;
            while (received is null)
            {
                token.ThrowIfCancellationRequested();
                received = ReceivePidfd(peer.SafeHandle, out int error);
                if (received is null && error != Interrupted) await Task.Delay(PollInterval, token).ConfigureAwait(false);
            }
            ProcessPin? target = null;
            try
            {
                _trace.Advance(LinuxLaunchStage.ValidatePidfd);
                int pid = credentials.Pid;
                string info = File.ReadAllText($"/proc/self/fdinfo/{received.DangerousGetHandle()}");
                if (SignalPidfd(424, received, 0, 0, 0) != 0 || !MatchesPidfd(info, pid))
                    throw new InvalidDataException("Linux launch descriptor does not pin the socket peer.");
                _trace.Advance(LinuxLaunchStage.PinTarget);
                var descriptor = received;
                received = null;
                target = Pin(_proc, _procMount, _scope, _uid, pid, descriptor);
                _trace.Advance(LinuxLaunchStage.CheckHelperPeer);
                using var image = OpenChild(target.Directory, "exe", PathOnly);
                if (ReadIdentity(image, RegularMode) != _helperImage || target.Birth.Parent != _adapter.Pid ||
                    target.Birth.Group != _guardian.Pid || !Current(_adapter) || !Current(_guardian) || !Current(target))
                    throw new InvalidDataException("The Linux launch peer is not the pre-exec child of this adapter.");

                lock (_gate)
                {
                    token.ThrowIfCancellationRequested();
                    if (_phase != Phase.AwaitingHandoff) throw new IOException("The Linux launch rendezvous is closed.");
                    _target = target;
                    target = null;
                    _phase = Phase.PinnedBeforeExec;
                }
            }
            finally
            {
                target?.Dispose();
                received?.Dispose();
            }

            _trace.Advance(LinuxLaunchStage.SendManifest);
            byte[] manifest = new byte[2 + Utf8.GetByteCount(_recipe.Argv0)];
            "M2"u8.CopyTo(manifest);
            Utf8.GetBytes(_recipe.Argv0, manifest.AsSpan(2));
            await SendManifestAsync(peer.SafeHandle, manifest, executable, token).ConfigureAwait(false);
            executable.Dispose();
            _trace.Advance(LinuxLaunchStage.AwaitManifestReceipt);
            byte[] receipt = new byte[6];
            if (await peer.ReceiveAsync(receipt.AsMemory(), SocketFlags.None, token).ConfigureAwait(false) != 1 || receipt[0] != (byte)'R')
                throw new InvalidDataException("The Linux launch helper did not prepare the executable recipe.");
            _trace.Advance(LinuxLaunchStage.CommitExec);
            lock (_gate)
            {
                token.ThrowIfCancellationRequested();
                if (_phase != Phase.PinnedBeforeExec || _target is null || !Current(_target))
                    throw new IOException("The original Linux process is no longer pinned for exec.");
                _phase = Phase.Committed;
            }
            // A send failure is ambiguous. Ownership stays committed and the request is never replayed.
            receipt[0] = (byte)'C';
            await SendPacketAsync(peer, receipt.AsMemory(0, 1), token).ConfigureAwait(false);
            _trace.Advance(LinuxLaunchStage.AwaitExecReceipt);
            int count = await peer.ReceiveAsync(receipt.AsMemory(), SocketFlags.None, token).ConfigureAwait(false);
            if (count == 5 && receipt[0] == (byte)'E')
            {
                _trace.Advance(LinuxLaunchStage.ExecRejected);
                throw new IOException($"The original Linux executable rejected exec (errno {BinaryPrimitives.ReadUInt32LittleEndian(receipt.AsSpan(1))}).");
            }
            if (count != 0) throw new InvalidDataException("Unexpected response after Linux exec commit.");
            _trace.Advance(LinuxLaunchStage.ExecChannelClosed);
        }

        private async Task<Socket> AcceptAsync(CancellationToken token)
        {
            while (true)
            {
                token.ThrowIfCancellationRequested();
                int fd = Accept(_listener, 0, 0, SocketCreationFlags);
                if (fd >= 0)
                {
                    var handle = new SafeSocketHandle(fd, ownsHandle: true);
                    try { return new Socket(handle); }
                    catch { handle.Dispose(); throw; }
                }
                int error = Marshal.GetLastPInvokeError();
                if (error == Interrupted) continue;
                if (error != TryAgain) throw Failure("accept the original Linux launch peer");
                await Task.Delay(PollInterval, token).ConfigureAwait(false);
            }
        }

        private static async Task SendManifestAsync(SafeSocketHandle peer, byte[] packet, SafeFileHandle executable, CancellationToken token)
        {
            while (true)
            {
                token.ThrowIfCancellationRequested();
                nint sent = SendDescriptorPacket(peer, packet, executable);
                if (sent == packet.Length) return;
                if (sent >= 0) throw new IOException("Incomplete Linux executable manifest.");
                int error = Marshal.GetLastPInvokeError();
                if (error == Interrupted) continue;
                if (error != TryAgain) throw Failure("send the original Linux executable manifest");
                await Task.Delay(PollInterval, token).ConfigureAwait(false);
            }
        }

        private static unsafe nint SendDescriptorPacket(SafeSocketHandle peer, byte[] packet, SafeFileHandle executable)
        {
            // Linux x64/arm64 cmsghdr plus one int, rounded up to native alignment.
            var control = new DescriptorControl { Length = 20, Level = 1, Type = 1, Descriptor = (int)executable.DangerousGetHandle() };
            fixed (byte* bytes = packet)
            {
                var data = new Iovec { Base = bytes, Length = (nuint)packet.Length };
                var message = new Message { Iovec = &data, IovecCount = 1, Control = &control, ControlLength = (nuint)sizeof(DescriptorControl) };
                return SendMessage(peer, &message, 0x4000 | 0x40 /* MSG_NOSIGNAL | MSG_DONTWAIT */);
            }
        }

        private static async Task SendPacketAsync(Socket peer, ReadOnlyMemory<byte> packet, CancellationToken token)
        {
            if (await peer.SendAsync(packet, SocketFlags.None, token).ConfigureAwait(false) != packet.Length)
                throw new IOException("Incomplete Linux launch packet.");
        }

        private static bool MatchesPidfd(string info, int pid)
        {
            string expected = ProcessName(pid);
            var rows = info.Split('\n');
            return rows.Where(row => row.StartsWith("Pid:", StringComparison.Ordinal)).Select(row => row[4..].Trim()).SequenceEqual([expected]) &&
                rows.Where(row => row.StartsWith("NSpid:", StringComparison.Ordinal)).Select(row => row[6..].Trim()).SequenceEqual([expected]);
        }

        internal string? ObserveProcess(int? pid, string? name, string? method, bool local)
        {
            lock (_gate)
            {
                if (_phase == Phase.Closing) return null;
                if (_phase is not (Phase.Committed or Phase.Confirmed) || _target?.Pid != pid || !local ||
                    method != "launch" || !StringComparer.Ordinal.Equals(name, _helperPath))
                {
                    _conflictingEvent = true;
                    _processEvent.TrySetResult(false);
                    return null;
                }
                if (_conflictingEvent) return null;
                _processEvent.TrySetResult(true);
                return _recipe.PublicName;
            }
        }

        internal void ObserveTerminal()
        {
            lock (_gate)
            {
                _terminal = true;
                _processEvent.TrySetResult(false);
            }
        }

        internal async Task ConfirmAsync(TimeSpan timeout, CancellationToken token)
        {
            await _handoff!.ConfigureAwait(false);
            _trace.Advance(LinuxLaunchStage.ConfirmProcessEvent);
            if (!await _processEvent.Task.WaitAsync(timeout, token).ConfigureAwait(false))
                throw new InvalidDataException("The debugger did not corroborate the original Linux launch.");
            lock (_gate)
            {
                token.ThrowIfCancellationRequested();
                if (_phase != Phase.Committed || _conflictingEvent || _target is null || (!Current(_target) && !_terminal && !LinuxClrAttachTarget.HasExited(_target.Descriptor)))
                    throw new InvalidDataException("The debugger's Linux launch does not match retained custody.");
                _phase = Phase.Confirmed;
            }
        }

        internal (int Pid, ulong Birth, ulong WorkingSetBytes, ulong? PrivateBytes)? CaptureMetric(int? requestedPid)
        {
            lock (_gate)
            {
                if (_phase != Phase.Confirmed || _conflictingEvent || _terminal || _target is not { } target ||
                    (requestedPid is { } requested && requested != target.Pid)) return null;
                try
                {
                    if (!Current(target)) return null;
                    var bytes = ParseWorkingSetBytes(ReadProcText(target.Directory, target.Mount, "status"));
                    return bytes is { } rss && Current(target) ? (target.Pid, target.Birth.Ticks, rss, null) : null;
                }
                catch (Exception error) when (IsUnavailable(error)) { return null; }
            }
        }

        internal bool? ObserveAlive(int pid)
        {
            lock (_gate)
            {
                if (_target?.Pid != pid) return null;
                if (_exitObserved) return false;
                try { return !LinuxClrAttachTarget.HasExited(_target.Descriptor); }
                catch (Exception error) when (IsUnavailable(error)) { return null; }
            }
        }

        internal void BeginClosing()
        {
            lock (_gate)
            {
                if (_phase == Phase.Closing) return;
                _phase = Phase.Closing;
                _closing.Cancel();
                _processEvent.TrySetResult(false);
            }
        }

        internal async Task DrainAsync(TimeSpan timeout)
        {
            if (_handoff is { } handoff)
            {
                try { await handoff.ConfigureAwait(false); }
                catch (Exception) { }
            }
            var started = Stopwatch.GetTimestamp();
            if (_target is { } target)
            {
                if (!LinuxClrAttachTarget.HasExited(target.Descriptor) && SignalPidfd(424, target.Descriptor, 9, 0, 0) != 0 &&
                    Marshal.GetLastPInvokeError() != NoSuchProcess) throw Failure("terminate the original Linux launch");
                await ObserveExitAsync(target.Descriptor, started, timeout).ConfigureAwait(false);
                lock (_gate) _exitObserved = true;
            }
            // Let the unchanged guardian reap a normally exiting adapter before escalating against its exact pin.
            var graceful = TimeSpan.FromTicks(timeout.Ticks / 2);
            if (!await WaitForExitAsync(_adapter.Descriptor, started, graceful).ConfigureAwait(false))
            {
                if (SignalPidfd(424, _adapter.Descriptor, 9, 0, 0) != 0 && Marshal.GetLastPInvokeError() != NoSuchProcess)
                    throw Failure("terminate the original Linux adapter");
                await ObserveExitAsync(_adapter.Descriptor, started, timeout).ConfigureAwait(false);
            }
            await ObserveExitAsync(_guardian.Descriptor, started, timeout).ConfigureAwait(false);
            RemoveRendezvous();
        }

        private static async Task ObserveExitAsync(SafeFileHandle pidfd, long started, TimeSpan timeout)
        {
            if (!await WaitForExitAsync(pidfd, started, timeout).ConfigureAwait(false))
                throw new IOException("The retained Linux process did not exit.");
        }

        private static async Task<bool> WaitForExitAsync(SafeFileHandle pidfd, long started, TimeSpan timeout)
        {
            while (!LinuxClrAttachTarget.HasExited(pidfd))
            {
                if (Stopwatch.GetElapsedTime(started) >= timeout) return false;
                await Task.Delay(PollInterval).ConfigureAwait(false);
            }
            return true;
        }

        private void RemoveRendezvous()
        {
            _listener.Dispose();
            if (_socketBound)
            {
                if (_rendezvous is null || _socketIdentity is null ||
                    ReadIdentity(_rendezvous, SocketMode, SocketName, SymlinkNoFollow) != _socketIdentity ||
                    RemoveEntry(_rendezvous, SocketName, 0) != 0) throw Failure("remove the owned Linux launch socket");
                _socketBound = false;
            }
            if (_directoryCreated)
            {
                if (_directoryIdentity is null || ReadIdentity(_tmp, DirectoryMode, _directoryName, SymlinkNoFollow) != _directoryIdentity ||
                    RemoveEntry(_tmp, _directoryName, 0x200) != 0) throw Failure("remove the owned Linux launch directory");
                _directoryCreated = false;
            }
        }

        public void Dispose()
        {
            lock (_gate)
            {
                _rendezvous?.Dispose();
                _listener.Dispose();
                _tmp.Dispose();
                _target?.Dispose();
                _adapter.Dispose();
                _guardian.Dispose();
                _helper.Dispose();
                _recipe.Descriptor.Dispose();
                _proc.Dispose();
                _closing.Dispose();
            }
        }

        private static ProcessPin Pin(SafeFileHandle proc, ulong mount, ProcessScope scope, uint uid, int pid, SafeFileHandle descriptor)
        {
            SafeFileHandle? directory = null;
            try
            {
                if (LinuxClrAttachTarget.HasExited(descriptor)) throw new IOException("The Linux launch process already exited.");
                directory = OpenChild(proc, ProcessName(pid), PathOnly | DirectoryOnly | NoFollow);
                if (ReadIdentity(directory, DirectoryMode).Mount != mount) throw new IOException("Unexpected Linux proc mount.");
                var birth = ReadBirth(directory, mount, pid);
                RequireUid(directory, mount, uid);
                using var root = OpenProcRoot(directory, mount);
                if (ReadScope(directory, mount, root) != scope || LinuxClrAttachTarget.HasExited(descriptor))
                    throw new IOException("The Linux launch process is not in the expected scope.");
                return new ProcessPin(pid, descriptor, directory, mount, birth);
            }
            catch
            {
                directory?.Dispose();
                descriptor.Dispose();
                throw;
            }
        }

        private static bool Current(ProcessPin pin)
        {
            if (LinuxClrAttachTarget.HasExited(pin.Descriptor)) return false;
            try
            {
                return ReadBirth(pin.Directory, pin.Mount, pin.Pid).Ticks == pin.Birth.Ticks && !LinuxClrAttachTarget.HasExited(pin.Descriptor);
            }
            catch (Exception error) when (IsUnavailable(error) && LinuxClrAttachTarget.HasExited(pin.Descriptor)) { return false; }
        }

        private static Birth ReadBirth(SafeFileHandle directory, ulong mount, int pid)
        {
            string stat = ReadProcText(directory, mount, "stat");
            int start = stat.IndexOf(" (", StringComparison.Ordinal);
            int end = stat.LastIndexOf(')');
            if (start <= 0 || end <= start || end + 2 >= stat.Length || !stat.AsSpan(0, start).SequenceEqual(ProcessName(pid)))
                throw new InvalidDataException("Malformed Linux process birth.");
            string[] fields = stat[(end + 2)..].Split(' ');
            if (fields.Length <= 19 || fields[0] is "Z" or "X" ||
                !int.TryParse(fields[1], NumberStyles.None, CultureInfo.InvariantCulture, out int parent) ||
                !int.TryParse(fields[2], NumberStyles.None, CultureInfo.InvariantCulture, out int group) ||
                !ulong.TryParse(fields[19], NumberStyles.None, CultureInfo.InvariantCulture, out ulong ticks))
                throw new InvalidDataException("Malformed or terminal Linux process birth.");
            return new Birth(parent, group, ticks);
        }

        private static unsafe SafeFileHandle? ReceivePidfd(SafeSocketHandle peer, out int error)
        {
            const int headerSize = 16;
            const int messageSize = 1040;
            byte* marker = stackalloc byte[2];
            byte* control = stackalloc byte[messageSize];
            var data = new Iovec { Base = marker, Length = 2 };
            var message = new Message { Iovec = &data, IovecCount = 1, Control = control, ControlLength = messageSize };
            nint received = ReceiveMessage(peer, &message, 0x40000000 | 0x40 /* MSG_CMSG_CLOEXEC | MSG_DONTWAIT */);
            error = Marshal.GetLastPInvokeError();
            if (received < 0 && error is TryAgain or Interrupted) return null;
            if (received < 0) throw Failure("receive the original Linux pidfd");
            int fd = -1, count = 0, headers = 0;
            bool malformed = message.ControlLength > messageSize;
            int size = (int)Math.Min(message.ControlLength, messageSize);
            for (int offset = 0; offset + headerSize <= size;)
            {
                byte* header = control + offset;
                nuint length = *(nuint*)header;
                if (length < headerSize || length > (nuint)(size - offset)) { malformed = true; break; }
                headers++;
                if (*(int*)(header + 8) != 1 || *(int*)(header + 12) != 1 || (length - headerSize) % 4 != 0)
                    malformed = true;
                else
                {
                    for (int index = headerSize; index < (int)length; index += 4)
                    {
                        int descriptor = *(int*)(header + index);
                        if (count++ == 0) fd = descriptor;
                        else new SafeFileHandle(descriptor, ownsHandle: true).Dispose();
                    }
                }
                offset += ((int)length + 7) & ~7;
            }
            if (fd < 0) throw new InvalidDataException("No pidfd received from the Linux launch peer.");
            var handle = new SafeFileHandle(fd, ownsHandle: true);
            if (!malformed && count == 1 && headers == 1 && received == 2 && marker[0] == (byte)'P' && marker[1] == (byte)'1' &&
                (message.Flags & 0x28 /* MSG_TRUNC | MSG_CTRUNC */) == 0 && GetDescriptorFlags(handle, 1) == 1) return handle;
            handle.Dispose();
            throw new InvalidDataException("Unexpected Linux launch pidfd packet.");
        }

        private static bool RendezvousUnavailable() => Marshal.GetLastPInvokeError() is 1 or 13 or 30 or 38 or 97;

        private static bool IsUnavailable(Exception error) => error is IOException or InvalidDataException or UnauthorizedAccessException or
            EntryPointNotFoundException or DllNotFoundException or ObjectDisposedException or EncoderFallbackException;

        private static IOException Failure(string action) => new($"Could not {action} (errno {Marshal.GetLastPInvokeError()}).");

        [StructLayout(LayoutKind.Sequential)]
        private struct Credentials { internal int Pid; internal uint Uid, Gid; }
        [StructLayout(LayoutKind.Sequential, Size = 24)]
        private struct DescriptorControl { internal nuint Length; internal int Level, Type, Descriptor; }
        [StructLayout(LayoutKind.Sequential)]
        private unsafe struct Iovec { internal void* Base; internal nuint Length; }
        [StructLayout(LayoutKind.Sequential)]
        private unsafe struct Message
        {
            internal void* Name;
            internal uint NameLength;
            internal Iovec* Iovec;
            internal nuint IovecCount;
            internal void* Control;
            internal nuint ControlLength;
            internal int Flags;
        }

        [DllImport("libc", EntryPoint = "socket", SetLastError = true)] private static extern int CreateSocket(int domain, int type, int protocol);
        [DllImport("libc", EntryPoint = "bind", SetLastError = true)] private static extern int Bind(SafeSocketHandle socket, byte[] address, uint length);
        [DllImport("libc", EntryPoint = "listen", SetLastError = true)] private static extern int Listen(SafeSocketHandle socket, int backlog);
        [DllImport("libc", EntryPoint = "accept4", SetLastError = true)] private static extern int Accept(SafeSocketHandle socket, nint address, nint length, int flags);
        [DllImport("libc", EntryPoint = "getsockopt", SetLastError = true)] private static extern int GetPeerCredentials(SafeSocketHandle socket, int level, int name, out Credentials value, ref uint length);
        [DllImport("libc", EntryPoint = "sendmsg", SetLastError = true)] private static extern unsafe nint SendMessage(SafeSocketHandle socket, Message* message, int flags);
        [DllImport("libc", EntryPoint = "recvmsg", SetLastError = true)] private static extern unsafe nint ReceiveMessage(SafeSocketHandle socket, Message* message, int flags);
        [DllImport("libc", EntryPoint = "fcntl", SetLastError = true)] private static extern int GetDescriptorFlags(SafeFileHandle fd, int operation);
        [DllImport("libc", EntryPoint = "getegid")] private static extern uint GetEffectiveGid();
        [DllImport("libc", EntryPoint = "syscall", SetLastError = true)] private static extern nint SignalPidfd(nint call, SafeFileHandle pidfd, int signal, nint info, uint flags);
        [DllImport("libc", EntryPoint = "mkdirat", SetLastError = true)] private static extern int MakeDirectory(SafeFileHandle directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string name, uint mode);
        [DllImport("libc", EntryPoint = "unlinkat", SetLastError = true)] private static extern int RemoveEntry(SafeFileHandle directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string name, uint flags);
        [DllImport("libc", EntryPoint = "fgetxattr", SetLastError = true)] private static extern nint ReadFileCapability(SafeFileHandle file, [MarshalAs(UnmanagedType.LPUTF8Str)] string name, nint value, nuint size);
        [DllImport("libc", EntryPoint = "access", SetLastError = true)] private static extern int Access([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int mode);
    }
}
