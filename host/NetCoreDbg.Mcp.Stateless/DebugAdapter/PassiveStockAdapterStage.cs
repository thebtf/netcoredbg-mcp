using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Runtime.Versioning;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using Microsoft.Win32.SafeHandles;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class PassiveStockAdapterStageCleanupException(PassiveStockAdapterStage stage, Exception inner)
    : IOException($"Could not clean the private adapter stage '{stage.RootPath}'.", inner)
{
    internal PassiveStockAdapterStage Stage { get; } = stage;
}

internal sealed class PassiveStockAdapterStage : IDisposable
{
    private sealed record Component(string Name, int Size, string Sha256);

    private readonly record struct DarwinStat(uint Uid, ushort Mode, ulong Inode, ulong Device);

    // Exact members of NativeDebuggerInstaller's pinned Samsung archives: 3.2.0-1092 for
    // win64, linux and osx-arm64, and 3.1.3-1062 for osx-amd64, which has no later asset.
    // dbgshim loads the adjacent shim from the executable directory. managed/interop.cpp sets
    // APP_PATHS to that directory for ManagedPart, and src/CMakeLists.txt ships its four
    // Roslyn dependencies, byte-identical in both macOS archives.
    private static readonly Component[] ManagedDependencies =
    [
        new("Microsoft.CodeAnalysis.dll", 1993728, "97553a05b1f8aad2f29349f0fc7893ceb6dd199bd769d3e1092839957c7c0cdb"),
        new("Microsoft.CodeAnalysis.CSharp.dll", 4357136, "e9cc57c55a95146f98b55dd46fdd881b4be48925e3773ef4aa5ac622b76903a6"),
        new("Microsoft.CodeAnalysis.Scripting.dll", 129552, "066f1d39b5e211e343c8c79f374438884b1684fa27dc8c29a9000f88615bf764"),
        new("Microsoft.CodeAnalysis.CSharp.Scripting.dll", 29728, "64050c89e7bf7905f6c7ec9eb1594dcea5fbbd2868341f9ef99b58e9dea01605"),
    ];

    private static readonly Component[] WindowsPackage =
    [
        new("netcoredbg.exe", 2115072, "23fc802866a03c5aa02484937d61ecbccf0ca731718d1840b0871f153340a823"),
        new("dbgshim.dll", 143392, "4b5d67e6325322e863e5edee33d2f94b83ef1178885824b65c57f7917d4970f3"),
        new("ManagedPart.dll", 54272, "bf6c824357cded65cc6dc0a2467104a835b1f79274e742c0655c263bc906efee"),
        .. ManagedDependencies,
    ];

    private static readonly Component[] LinuxPackage =
    [
        new("netcoredbg", 2602320, "03dbc5dd30471ff5648a973e9b1542fea6aca345fd913292159904c44aaf8c1a"),
        new("libdbgshim.so", 311032, "4f45a9caad30619b36e083711d2e94817454ba976f46bcc229fbc93f24242990"),
        new("ManagedPart.dll", 54784, "2652aa2bf306b090b7d53374ad30b922d61c48d3a978d7ba280a6e2cb4797596"),
        .. ManagedDependencies,
    ];

    private static readonly Component[] LinuxArm64Package =
    [
        new("netcoredbg", 2403976, "d2ea6a92951c1e7db6554568000c43017f4e5328cbb1157e92d7e9fef7ae198e"),
        new("libdbgshim.so", 313136, "d5a795efac5db08c9a7485a33a03ec40335caa71e239f35557faebcbbb0a2b15"),
        new("ManagedPart.dll", 54784, "7cde88a436db711be6158e2f7fbf1b055f395baf73e85cc2cc5db9ee72105d47"),
        .. ManagedDependencies,
    ];

    private static readonly Component[] DarwinPackage =
    [
        new("netcoredbg", 2884312, "d3fc47b2ab894c81a8b3c8ac970c5b47ae7fc51423c1ea633ad4dece7d716020"),
        new("libdbgshim.dylib", 380896, "771e88e0fce1c98a6ed08e1b8d87dfa76643d79d54109c0df8b9ca65b0ecf4c9"),
        new("ManagedPart.dll", 54784, "49b89569120e40559438a871d53953d300409f40cb125072e10922fc638b6914"),
        .. ManagedDependencies,
    ];

    private static readonly Component[] DarwinArm64Package =
    [
        new("netcoredbg", 2625896, "ffc51b6f716e6bb8cb93c416e352651b945269c9501f820d32f3023d4ce24ece"),
        new("libdbgshim.dylib", 396624, "452a9778afe10f54189f9d6816e1e8250d6195a0e664b10d838f33cd8794abcb"),
        new("ManagedPart.dll", 54784, "b25ba5bf108e9101192d00a039118e6ad424f39c703f4ea1d4ddd05cff498ca5"),
        .. ManagedDependencies,
    ];

    private const UnixFileMode OwnerDirectory = UnixFileMode.UserRead | UnixFileMode.UserWrite | UnixFileMode.UserExecute;
    private readonly List<string> _files = [];
    private readonly List<FileStream> _windowsReadGuards = [];
    private List<SafeFileHandle>? _windowsParents;
    private SafeFileHandle? _windowsRoot;
    private LinuxStat? _linuxRoot;
    private DarwinStat? _darwinRoot;
    private bool _created;

    private PassiveStockAdapterStage(string parent, string executable)
    {
        RootPath = Path.Combine(parent, ".native-passive-stage-" + Guid.NewGuid().ToString("N"));
        ExecutablePath = Path.Combine(RootPath, executable);
    }

    internal string RootPath { get; }
    internal string ExecutablePath { get; }

    internal static PassiveStockAdapterStage? TryCreate(string debuggerPath, CancellationToken cancellationToken,
        Action<string>? reportFailure = null)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var package = NativeSetup.CurrentAsset() switch
        {
            "win64" => WindowsPackage,
            "linux-amd64" => LinuxPackage,
            "linux-arm64" => LinuxArm64Package,
            "osx-amd64" => DarwinPackage,
            "osx-arm64" => DarwinArm64Package,
            _ => null,
        };
        return package is null ? null : TryCreatePinned(debuggerPath, package, cancellationToken, reportFailure);
    }

    internal static bool IsPinnedLinuxAdapter(Stream executable, string directory)
    {
        var package = NativeSetup.CurrentAsset() switch
        {
            "linux-amd64" => LinuxPackage,
            "linux-arm64" => LinuxArm64Package,
            _ => null,
        };
        if (package is null || !Matches(executable, package[0])) return false;
        using var shim = NativeDbgshimCache.OpenRegularFile(Path.Combine(directory, package[1].Name));
        return Matches(shim, package[1]);

        static bool Matches(Stream file, Component component) => file.Length == component.Size &&
            Convert.ToHexString(SHA256.HashData(file)).Equals(component.Sha256, StringComparison.OrdinalIgnoreCase);
    }

    private static PassiveStockAdapterStage? TryCreatePinned(string debuggerPath, Component[] package,
        CancellationToken cancellationToken, Action<string>? reportFailure)
    {
        PassiveStockAdapterStage? stage = null;
        var phase = "resolve";
        try
        {
            cancellationToken.ThrowIfCancellationRequested();
            var source = Path.IsPathFullyQualified(debuggerPath) ? debuggerPath : DapLaunchEnvironment.FindExecutable(debuggerPath);
            if (source is null) return null;
            var sourceDirectory = Path.GetDirectoryName(Path.GetFullPath(source))!;
            var parent = OperatingSystem.IsWindows()
                ? Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData)
                : OperatingSystem.IsMacOS() ? "/private/tmp" : "/tmp";
            if (!Path.IsPathFullyQualified(parent)) return null;

            phase = "private root";
            stage = new PassiveStockAdapterStage(parent, package[0].Name);
            if (OperatingSystem.IsWindows()) stage.CreateWindowsRoot(parent);
            else if (OperatingSystem.IsMacOS()) stage.CreateDarwinRoot(parent);
            else stage.CreateLinuxRoot(parent);

            var buffer = new byte[81920];
            for (var i = 0; i < package.Length; i++)
            {
                cancellationToken.ThrowIfCancellationRequested();
                var part = package[i];
                var sourcePath = i == 0 ? source : Path.Combine(sourceDirectory, part.Name);
                phase = part.Name;
                stage.CopyVerified(sourcePath, part, i == 0, buffer, cancellationToken);
            }

            if (!OperatingSystem.IsWindows() && Access(stage.ExecutablePath, 1 /* X_OK */) != 0)
                throw NativeError("The staged adapter cannot be executed");
            cancellationToken.ThrowIfCancellationRequested();
            return stage;
        }
        catch (Exception error)
        {
            if (stage is not null)
            {
                try { stage.Dispose(); }
                catch (IOException cleanup)
                {
                    throw new PassiveStockAdapterStageCleanupException(stage, new AggregateException(error, cleanup));
                }
            }
            if (error is IOException or UnauthorizedAccessException or ArgumentException or NotSupportedException or
                System.Security.SecurityException or EntryPointNotFoundException or DllNotFoundException)
            {
                if (reportFailure is not null)
                {
                    var code = error.InnerException is Win32Exception native ? native.NativeErrorCode : error.HResult;
                    reportFailure($"Passive adapter staging failed at {phase}: {error.GetType().Name} (0x{code:X8}).");
                }
                return null;
            }
            throw;
        }
    }

    private void CopyVerified(string source, Component part, bool executable, byte[] buffer, CancellationToken cancellationToken)
    {
        using var input = NativeDbgshimCache.OpenRegularFile(source);
        if (input.Length != part.Size) throw new IOException("The stock adapter package member has the wrong size.");
        var destination = Path.Combine(RootPath, part.Name);
        var options = new FileStreamOptions { Mode = FileMode.CreateNew, Access = FileAccess.Write, Share = FileShare.None };
        if (!OperatingSystem.IsWindows()) options.UnixCreateMode = UnixFileMode.UserRead | UnixFileMode.UserWrite;
        using (var output = new FileStream(destination, options))
        {
            _files.Add(destination);
            for (var remaining = part.Size; remaining > 0;)
            {
                cancellationToken.ThrowIfCancellationRequested();
                var block = buffer.AsSpan(0, Math.Min(remaining, buffer.Length));
                input.ReadExactly(block);
                output.Write(block);
                remaining -= block.Length;
            }
            if (input.ReadByte() != -1) throw new IOException("The stock adapter package member changed while copying.");
        }

        if (!OperatingSystem.IsWindows())
            File.SetUnixFileMode(destination, UnixFileMode.UserRead | (executable ? UnixFileMode.UserExecute : 0));
        var read = NativeDbgshimCache.OpenRegularFile(destination);
        var keepOpen = false;
        try
        {
            if (read.Length != part.Size || !Convert.ToHexString(SHA256.HashData(read)).Equals(part.Sha256, StringComparison.OrdinalIgnoreCase))
                throw new IOException("The staged adapter package member does not match its pinned digest.");
            if (OperatingSystem.IsWindows())
            {
                // Same handle that supplied the digest denies new write and delete opens until disposal.
                _windowsReadGuards.Add(read);
                keepOpen = true;
            }
        }
        finally { if (!keepOpen) read.Dispose(); }
    }

    [SupportedOSPlatform("windows")]
    private void CreateWindowsRoot(string parent)
    {
        var volume = Path.GetPathRoot(parent);
        if (volume is not { Length: 3 } || volume[1] != ':' || new DriveInfo(volume).DriveType != DriveType.Fixed)
            throw new IOException("The adapter stage requires a local fixed Windows drive.");
        _windowsParents = NativeShimStage.PinAncestors(parent);
        using var identity = WindowsIdentity.GetCurrent();
        var user = identity.User ?? throw new IOException("The adapter stage owner is unknown.");
        var parentSecurity = new DirectoryInfo(parent).GetAccessControl(AccessControlSections.Owner | AccessControlSections.Access);
        var administrators = new SecurityIdentifier(WellKnownSidType.BuiltinAdministratorsSid, null);
        var system = new SecurityIdentifier(WellKnownSidType.LocalSystemSid, null);
        bool Trusted(IdentityReference? account) => user.Equals(account) || administrators.Equals(account) || system.Equals(account);
        var parentDescriptor = new RawSecurityDescriptor(parentSecurity.GetSecurityDescriptorBinaryForm(), 0);
        const int canReplaceChild = 0x50000000 | (int)(FileSystemRights.DeleteSubdirectoriesAndFiles |
            FileSystemRights.ChangePermissions | FileSystemRights.TakeOwnership | FileSystemRights.WriteAttributes);
        if (!Trusted(parentDescriptor.Owner) || parentDescriptor.DiscretionaryAcl is not { } parentAcl)
            throw new IOException("The Windows adapter stage parent is not protected.");
        foreach (GenericAce entry in parentAcl)
        {
            if (entry is not CommonAce ace || (ace.AceQualifier == AceQualifier.AccessAllowed &&
                (ace.AceFlags & AceFlags.InheritOnly) == 0 && (ace.AccessMask & canReplaceChild) != 0 && !Trusted(ace.SecurityIdentifier)))
                throw new IOException("The Windows adapter stage parent can be changed by another account.");
        }

        var security = new DirectorySecurity();
        security.SetOwner(user);
        security.SetAccessRuleProtection(isProtected: true, preserveInheritance: false);
        security.AddAccessRule(new FileSystemAccessRule(user, FileSystemRights.FullControl,
            InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit, PropagationFlags.None, AccessControlType.Allow));
        var descriptor = GCHandle.Alloc(security.GetSecurityDescriptorBinaryForm(), GCHandleType.Pinned);
        try
        {
            var attributes = new SecurityAttributes { Length = Marshal.SizeOf<SecurityAttributes>(), Descriptor = descriptor.AddrOfPinnedObject() };
            if (!CreateDirectoryWindows(NativeDbgshimCache.ToExtendedPath(RootPath), ref attributes))
                throw NativeError("Could not create a private adapter stage");
            _created = true;
        }
        finally { descriptor.Free(); }

        _windowsRoot = OpenWindowsRoot();
        var actual = new DirectoryInfo(RootPath).GetAccessControl(AccessControlSections.Owner | AccessControlSections.Access);
        var descriptorOnDisk = new RawSecurityDescriptor(actual.GetSecurityDescriptorBinaryForm(), 0);
        if (descriptorOnDisk.Owner is not { } owner || !user.Equals(owner) || !actual.AreAccessRulesProtected ||
            descriptorOnDisk.DiscretionaryAcl is not { Count: 1 } acl || acl[0] is not CommonAce rule ||
            !user.Equals(rule.SecurityIdentifier) || rule.AceQualifier != AceQualifier.AccessAllowed ||
            rule.AccessMask != (int)FileSystemRights.FullControl ||
            rule.AceFlags != (AceFlags.ContainerInherit | AceFlags.ObjectInherit))
            throw new IOException("The Windows adapter stage did not receive its owner-only ACL.");
    }

    private SafeFileHandle OpenWindowsRoot()
    {
        var root = OpenDirectoryWindows(NativeDbgshimCache.ToExtendedPath(RootPath),
            0x00010000 | 0x80 /* DELETE | FILE_READ_ATTRIBUTES */, 1 | 2, IntPtr.Zero, 3,
            0x02000000 | 0x00200000 /* BACKUP_SEMANTICS | OPEN_REPARSE_POINT */, IntPtr.Zero);
        try
        {
            if (root.IsInvalid) throw NativeError("Could not pin the private adapter stage");
            NativeShimStage.RequireDirectoryHandle(root);
            return root;
        }
        catch { root.Dispose(); throw; }
    }

    private void CreateLinuxRoot(string parent)
    {
        // Root owns /tmp and sticky deletion protects the new private entry's name.
        var root = ReadLinuxDirectory("/");
        var temp = ReadLinuxDirectory(parent);
        if (root.Uid != 0 || (root.Mode & 0x12) != 0 || temp.Uid != 0 || (temp.Mode & 0xfff) != 0x3ff)
            throw new IOException("The Linux adapter stage requires a root-owned sticky /tmp.");
        if (StatLinuxFileSystem(parent, out var fs) != 0 ||
            fs.Type is not (0xEF53 or 0x58465342 or 0x9123683E or 0xF2F52010 or 0x01021994 or 0x794c7630))
            throw new IOException("The Linux adapter stage requires a supported local filesystem.");
        if (MakeDirectory(RootPath, (uint)OwnerDirectory) != 0)
            throw NativeError("Could not create a private adapter stage");
        _created = true;
        var stage = ReadLinuxDirectory(RootPath);
        _linuxRoot = stage;
        if (stage.Uid != EffectiveUserId() || (stage.Mode & 0xfff) != (uint)OwnerDirectory)
            throw new IOException("The Linux adapter stage did not receive its owner-only mode.");
    }

    private void CreateDarwinRoot(string parent)
    {
        // Root owns /private/tmp and the sticky bit protects the new private entry's name.
        var root = ReadDarwinDirectory("/");
        var temp = ReadDarwinDirectory(parent);
        if (root.Uid != 0 || (root.Mode & 0x12) != 0 || temp.Uid != 0 || (temp.Mode & 0xfff) != 0x3ff)
            throw new IOException("The Darwin adapter stage requires a root-owned sticky /private/tmp.");
        if (MakeDirectory(RootPath, (uint)OwnerDirectory) != 0)
            throw NativeError("Could not create a private adapter stage");
        _created = true;
        var stage = ReadDarwinDirectory(RootPath);
        _darwinRoot = stage;
        if (stage.Uid != EffectiveUserId() || (stage.Mode & 0xfff) != (uint)OwnerDirectory)
            throw new IOException("The Darwin adapter stage did not receive its owner-only mode.");
    }

    private static DarwinStat ReadDarwinDirectory(string path) => InspectDarwinDirectory(path)
        ?? throw new IOException("The adapter stage requires a real directory.");

    private static DarwinStat? InspectDarwinDirectory(string path)
    {
        if (!UnixShimFile.TryInspect(path, out var status)) return null;
        if ((status.Mode & 0xf000) != 0x4000 || status.Inode == 0)
            throw new IOException("The adapter stage requires a real directory.");
        return new DarwinStat(status.Uid, (ushort)status.Mode, (ulong)status.Inode, (ulong)status.Dev);
    }

    private static LinuxStat ReadLinuxDirectory(string path)
    {
        const uint required = 0x10b; // Type, mode, UID, inode.
        if (StatLinux(-100 /* AT_FDCWD */, path, 0x100 /* AT_SYMLINK_NOFOLLOW */, required, out var stat) != 0)
            throw NativeError("Could not inspect an adapter stage directory");
        if ((stat.Mask & required) != required || (stat.Mode & 0xf000) != 0x4000 || stat.Inode == 0)
            throw new IOException("The adapter stage requires a real directory.");
        return stat;
    }

    public void Dispose()
    {
        foreach (var guard in _windowsReadGuards) guard.Dispose();
        _windowsReadGuards.Clear();
        try
        {
            if (_created)
            {
                if (OperatingSystem.IsWindows()) _windowsRoot ??= OpenWindowsRoot();
                else if (OperatingSystem.IsMacOS())
                {
                    if (InspectDarwinDirectory(RootPath) is not { } current)
                    {
                        _files.Clear();
                        _created = false;
                        return;
                    }
                    if (current.Uid != EffectiveUserId() || (_darwinRoot is { } darwin &&
                        (darwin.Inode != current.Inode || darwin.Device != current.Device)))
                        throw new IOException("The private adapter stage no longer identifies its original directory.");
                }
                else
                {
                    var current = ReadLinuxDirectory(RootPath);
                    if (current.Uid != EffectiveUserId() || (_linuxRoot is { } root &&
                        (root.Inode != current.Inode || root.Device != current.Device)))
                        throw new IOException("The private adapter stage no longer identifies its original directory.");
                }

                while (_files.Count > 0)
                {
                    File.Delete(_files[^1]);
                    _files.RemoveAt(_files.Count - 1);
                }
                if (_windowsRoot is { } windowsRoot)
                {
                    NativeShimStage.DeleteOwned(windowsRoot);
                    windowsRoot.Dispose();
                    _windowsRoot = null;
                }
                else Directory.Delete(RootPath, recursive: false);
                _created = false;
            }
        }
        catch (Exception error) when (error is IOException or UnauthorizedAccessException)
        {
            throw new IOException($"Could not clean the private adapter stage '{RootPath}'.", error);
        }
        if (_windowsParents is not null)
        {
            foreach (var handle in Enumerable.Reverse(_windowsParents)) handle.Dispose();
            _windowsParents = null;
        }
    }

    private static IOException NativeError(string message) => new(message, new Win32Exception(Marshal.GetLastPInvokeError()));

    [StructLayout(LayoutKind.Sequential)]
    private struct SecurityAttributes
    {
        internal int Length;
        internal IntPtr Descriptor;
        internal int InheritHandle;
    }

    [DllImport("kernel32.dll", EntryPoint = "CreateDirectoryW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool CreateDirectoryWindows(string path, ref SecurityAttributes securityAttributes);

    [DllImport("kernel32.dll", EntryPoint = "CreateFileW", CharSet = CharSet.Unicode, ExactSpelling = true, SetLastError = true)]
    private static extern SafeFileHandle OpenDirectoryWindows(string path, uint access, uint share, IntPtr security,
        uint disposition, uint flags, IntPtr template);

    // Linux statx and statfs layouts for the x64 stock package's host.
    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct LinuxStat
    {
        [FieldOffset(0)] internal uint Mask;
        [FieldOffset(20)] internal uint Uid;
        [FieldOffset(28)] internal ushort Mode;
        [FieldOffset(32)] internal ulong Inode;
        [FieldOffset(136)] internal ulong Device;
    }

    [StructLayout(LayoutKind.Explicit, Size = 256)]
    private struct LinuxFileSystem
    {
        [FieldOffset(0)] internal long Type;
    }

    [DllImport("libc", EntryPoint = "statx", SetLastError = true)]
    private static extern int StatLinux(int directory, [MarshalAs(UnmanagedType.LPUTF8Str)] string path, int flags, uint mask, out LinuxStat result);

    [DllImport("libc", EntryPoint = "statfs", SetLastError = true)]
    private static extern int StatLinuxFileSystem([MarshalAs(UnmanagedType.LPUTF8Str)] string path, out LinuxFileSystem result);

    [DllImport("libc", EntryPoint = "mkdir", SetLastError = true)]
    private static extern int MakeDirectory([MarshalAs(UnmanagedType.LPUTF8Str)] string path, uint mode);

    [DllImport("libc", EntryPoint = "geteuid")]
    private static extern uint EffectiveUserId();

    [DllImport("libc", EntryPoint = "access", SetLastError = true)]
    private static extern int Access([MarshalAs(UnmanagedType.LPUTF8Str)] string path, int mode);
}
