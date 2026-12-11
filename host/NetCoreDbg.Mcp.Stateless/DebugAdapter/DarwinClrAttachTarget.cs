using System.Buffers.Binary;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;

namespace NetCoreDbg.Mcp.Stateless.DebugAdapter;

internal sealed class DarwinClrAttachTarget
{
    private const int ProcPidTBsdInfo = 3;
    private const int ProcPidUniqueIdentifierInfo = 17;
    private const uint Zombie = 5;
    private const int NoSuchProcess = 3;
    private const int MaximumArgumentsSize = 1024 * 1024;
    private static readonly UTF8Encoding StrictUtf8 = new(false, true);
    private readonly ProcessInformation _original;
    private readonly ulong _uniqueId;

    private DarwinClrAttachTarget(ProcessInformation original, ulong uniqueId, string directory)
    {
        _original = original;
        _uniqueId = uniqueId;
        ClrTempDirectory = directory;
    }

    internal int ProcessId => (int)_original.Pid;
    internal ulong StartSeconds => _original.StartSeconds;
    internal string ClrTempDirectory { get; }
    internal static bool Supported => OperatingSystem.IsMacOS() && RuntimeInformation.ProcessArchitecture is Architecture.X64 or Architecture.Arm64;

    internal static DarwinClrAttachTarget Open(int pid)
    {
        ArgumentOutOfRangeException.ThrowIfNegativeOrZero(pid);
        if (!Supported) throw new PlatformNotSupportedException("Darwin CLR target verification requires macOS x64 or arm64.");
        if (ReadUniqueId(pid) is not { } uniqueId || !TryRead(pid, out var original, out _) ||
            !SameAccount(original) || original.Status == Zombie || original.StartSeconds == 0 ||
            original.StartMicroseconds >= 1_000_000)
            throw Refused();
        var target = new DarwinClrAttachTarget(original, uniqueId, ReadTemporaryDirectory(pid));
        return target.IsCurrent() ? target : throw Refused();
    }

    internal bool IsCurrent() => TryRead(ProcessId, out var sampled, out _) && sampled.Status != Zombie &&
        SameAccount(sampled) && SameBirth(sampled) && ReadUniqueId(ProcessId) == _uniqueId;

    internal bool IsExited => TryRead(ProcessId, out var sampled, out var missing)
        ? sampled.Status == Zombie || !SameBirth(sampled)
        : missing || ReadUniqueId(ProcessId) is { } currentId && currentId != _uniqueId;

    private static ulong? ReadUniqueId(int pid) =>
        ReadProcessIdentity(pid, ProcPidUniqueIdentifierInfo, 0, out var identity, 56) == 56 && identity.Id != 0
            ? identity.Id : null;

    private bool SameBirth(ProcessInformation sampled) => sampled.StartSeconds == _original.StartSeconds &&
        sampled.StartMicroseconds == _original.StartMicroseconds;

    private static bool SameAccount(ProcessInformation value)
    {
        var uid = GetEffectiveUid();
        return value.EffectiveUid == uid && value.RealUid == uid && value.SavedUid == uid;
    }

    private static bool TryRead(int pid, out ProcessInformation information, out bool missing)
    {
        var length = ReadProcess(pid, ProcPidTBsdInfo, 0, out information, 136);
        missing = length == 0 && Marshal.GetLastPInvokeError() == NoSuchProcess;
        return length == 136 && information.Pid == (uint)pid && information.Status != 0;
    }

    private static unsafe string ReadTemporaryDirectory(int pid)
    {
        int* name = stackalloc int[] { 1, 49, pid }; // CTL_KERN, KERN_PROCARGS2.
        nuint length = 0;
        if (SysCtl(name, 3, null, &length, IntPtr.Zero, 0) != 0 || length is < 6 or > MaximumArgumentsSize)
            throw Refused();
        var bytes = new byte[(int)length];
        try
        {
            fixed (byte* data = bytes)
                if (SysCtl(name, 3, data, &length, IntPtr.Zero, 0) != 0 || length > (nuint)bytes.Length)
                    throw Refused();
            return ReadTemporaryDirectory(bytes.AsSpan(0, (int)length));
        }
        finally { CryptographicOperations.ZeroMemory(bytes); }
    }

    internal static string ReadTemporaryDirectory(ReadOnlySpan<byte> args)
    {
        if (args.Length < 6) throw Refused();
        var argumentCount = BinaryPrimitives.ReadInt32LittleEndian(args);
        if (argumentCount < 1 || argumentCount > args.Length - 4) throw Refused();
        args = args[4..];
        if (TakeField(ref args).IsEmpty) throw Refused();
        while (!args.IsEmpty && args[0] == 0) args = args[1..];
        if (args.IsEmpty) throw Refused();
        for (var i = 0; i < argumentCount; i++) TakeField(ref args);
        string? temp = null;
        while (!args.IsEmpty)
        {
            var field = TakeField(ref args);
            if (field.IsEmpty) break;
            if (!field.StartsWith("TMPDIR="u8)) continue;
            if (temp is not null) throw Refused();
            try { temp = StrictUtf8.GetString(field[7..]); }
            catch (DecoderFallbackException) { throw Refused(); }
        }
        if (string.IsNullOrEmpty(temp)) return "/tmp";
        if (temp[0] != '/' || temp.Length > 1024) throw Refused();
        return temp;
    }

    private static ReadOnlySpan<byte> TakeField(ref ReadOnlySpan<byte> input)
    {
        var end = input.IndexOf((byte)0);
        if (end < 0) throw Refused();
        var field = input[..end];
        input = input[(end + 1)..];
        return field;
    }

    private static IOException Refused() => new("The original Darwin CLR process or its temporary directory could not be verified.");

    // XNU proc_info.h: proc_bsdinfo has one layout for both supported Darwin architectures.
    [StructLayout(LayoutKind.Explicit, Size = 136)]
    private struct ProcessInformation
    {
        [FieldOffset(4)] internal uint Status;
        [FieldOffset(12)] internal uint Pid;
        [FieldOffset(20)] internal uint EffectiveUid;
        [FieldOffset(28)] internal uint RealUid;
        [FieldOffset(36)] internal uint SavedUid;
        [FieldOffset(120)] internal ulong StartSeconds;
        [FieldOffset(128)] internal ulong StartMicroseconds;
    }

    // XNU proc_info_private.h: unlike PROC_PIDTBSDINFO, this flavor is not subject to the same-UID check.
    [StructLayout(LayoutKind.Explicit, Size = 56)]
    private struct ProcessIdentity
    {
        [FieldOffset(16)] internal ulong Id;
    }

    [DllImport("/usr/lib/libproc.dylib", EntryPoint = "proc_pidinfo", SetLastError = true)]
    private static extern int ReadProcess(int pid, int flavor, ulong argument, out ProcessInformation result, int bufferSize);

    [DllImport("/usr/lib/libproc.dylib", EntryPoint = "proc_pidinfo")]
    private static extern int ReadProcessIdentity(int pid, int flavor, ulong argument, out ProcessIdentity result, int bufferSize);

    [DllImport("libc", EntryPoint = "sysctl", SetLastError = true)]
    private static extern unsafe int SysCtl(int* name, uint nameLength, byte* old, nuint* oldLength, IntPtr @new, nuint newLength);

    [DllImport("libc", EntryPoint = "geteuid")]
    private static extern uint GetEffectiveUid();
}
