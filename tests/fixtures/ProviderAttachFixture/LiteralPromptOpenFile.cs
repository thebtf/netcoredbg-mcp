using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace ProviderAttachFixture;

internal sealed class LiteralPromptOpenFile : IDisposable
{
    internal const string Path = @"C:\data\test.txt";
    internal const string DirectoryPath = @"C:\data";
    internal const string NonceVariable = "NATIVE_DISCOVERY_LITERAL_PROMPT_OPEN_NONCE";
    private const uint DirectoryHandleFlags = 0x02000000 | 0x00200000;
    private const uint ReadAttributes = 0x80;
    private const uint Synchronize = 0x00100000;
    private const uint Delete = 0x00010000;
    private const uint FileTraverse = 0x20;
    private const uint SynchronousNonAlert = 0x20;
    private const uint DirectoryFile = 1;
    private const uint NonDirectoryFile = 0x40;
    private const uint DeleteOnClose = 0x1000;
    private const uint OpenReparsePoint = 0x00200000;
    private const uint FileOpen = 1;
    private const uint FileCreate = 2;
    private const int ObjectNameNotFound = unchecked((int)0xC0000034);

    private readonly SafeFileHandle _directory;
    private readonly FileStream _file;
    private readonly byte[] _expected;
    internal bool ParentCreated { get; }
    internal string Identity { get; }

    private LiteralPromptOpenFile(SafeFileHandle directory, FileStream file, byte[] expected, bool parentCreated)
    {
        _directory = directory;
        _file = file;
        _expected = expected;
        ParentCreated = parentCreated;
        Identity = ReadIdentity(file.SafeFileHandle, directory: false);
        ValidatePath(Path);
    }

    internal static LiteralPromptOpenFile Create(string nonce, string scratch)
    {
        if (!Environment.Is64BitProcess || !Environment.UserInteractive ||
            !HasEnvironment("GITHUB_ACTIONS", "true") || !HasEnvironment("GITHUB_EVENT_NAME", "workflow_dispatch") ||
            !HasEnvironment("RUNNER_ENVIRONMENT", "github-hosted") || !HasEnvironment("RUNNER_ARCH", "X64") ||
            !HasEnvironment("GITHUB_REPOSITORY", "thebtf/netcoredbg-mcp") || !HasEnvironment("GITHUB_JOB", "parity") ||
            !HasEnvironment("PARITY_CARD", "NCD-043") || !HasEnvironment("PARITY_MODE", "literal-prompt-open") ||
            !HasEnvironment("PARITY_INSTALL_PLATFORM", "windows-x64") || !HasEnvironment("PARITY_READ_PROFILE", "primary") ||
            nonce.Length != 32 || nonce.Any(c => c is not (>= '0' and <= '9' or >= 'a' and <= 'f')) ||
            Environment.GetEnvironmentVariable("RUNNER_TEMP") is not { } temp || !System.IO.Path.IsPathFullyQualified(temp) ||
            !long.TryParse(Environment.GetEnvironmentVariable("GITHUB_RUN_ID"), out var run) || run <= 0 ||
            !long.TryParse(Environment.GetEnvironmentVariable("GITHUB_RUN_ATTEMPT"), out var attempt) || attempt <= 0 ||
            !string.Equals(System.IO.Path.GetFullPath(scratch), System.IO.Path.Combine(temp,
                $"native-replacement-{run}-{attempt}", "installed-read", "primary-wpf-candidate", "fixture"),
                StringComparison.OrdinalIgnoreCase))
            throw new IOException("The literal Open fixture requires the isolated NCD-043 primary Windows job.");

        using var root = CreateFileW(@"C:\", ReadAttributes | FileTraverse, FileShare.Read | FileShare.Write,
            IntPtr.Zero, 3, DirectoryHandleFlags, IntPtr.Zero);
        _ = ReadIdentity(root, directory: true);
        const uint parentAccess = ReadAttributes | FileTraverse | Synchronize;
        var status = OpenRelative(root, "data", parentAccess, FileOpen, DirectoryFile, out var directory);
        var created = status == ObjectNameNotFound;
        if (created)
        {
            directory.Dispose();
            status = OpenRelative(root, "data", parentAccess | Delete, FileCreate, DirectoryFile | DeleteOnClose, out directory);
        }

        FileStream? file = null;
        try
        {
            if (status != 0)
                throw new IOException($"Cannot pin the literal Open parent: 0x{status:x8}.");
            var parentIdentity = ReadIdentity(directory, directory: true);
            using var byPath = CreateFileW(DirectoryPath, ReadAttributes, FileShare.Read | FileShare.Write | FileShare.Delete,
                IntPtr.Zero, 3, DirectoryHandleFlags, IntPtr.Zero);
            if (ReadIdentity(byPath, directory: true) != parentIdentity)
                throw new IOException("The literal Open parent changed.");

            // The handle owns deletion of the exact newly created file, never of a name reopened for cleanup.
            var fileStatus = OpenRelative(directory, "test.txt", 0xc0000000u | Synchronize | Delete, FileCreate,
                NonDirectoryFile | DeleteOnClose, out var input);
            if (fileStatus != 0)
            {
                input.Dispose();
                throw new IOException($"Cannot exclusively create the literal input: 0x{fileStatus:x8}.");
            }
            try { file = new FileStream(input, FileAccess.ReadWrite); }
            catch { input.Dispose(); throw; }
            var expected = Encoding.UTF8.GetBytes($"ncd-043-literal-open:{nonce}");
            file.Write(expected);
            file.Flush();
            return new LiteralPromptOpenFile(directory, file, expected, created);
        }
        catch
        {
            file?.Dispose();
            directory.Dispose();
            throw;
        }
    }

    internal (string Marker, string Sha256) Read(string acceptedPath)
    {
        using var returnedFile = new FileStream(acceptedPath, FileMode.Open, FileAccess.Read,
            FileShare.Read | FileShare.Write | FileShare.Delete);
        if (ReadIdentity(returnedFile.SafeFileHandle, directory: false) != Identity)
            throw new IOException("Open did not return the held input file.");
        var bytes = new byte[_expected.Length];
        returnedFile.ReadExactly(bytes);
        if (!bytes.AsSpan().SequenceEqual(_expected) || returnedFile.ReadByte() != -1)
            throw new IOException("The bytes read through the accepted Open changed.");
        return (Encoding.UTF8.GetString(bytes), Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant());
    }

    internal void ValidatePath(string path)
    {
        using var probe = CreateFileW(path, ReadAttributes, FileShare.Read | FileShare.Write | FileShare.Delete,
            IntPtr.Zero, 3, DirectoryHandleFlags, IntPtr.Zero);
        if (ReadIdentity(probe, directory: false) != Identity)
            throw new IOException("The held literal Open input no longer owns its name.");
    }

    public void Dispose()
    {
        _file.Dispose();
        _directory.Dispose();
    }

    private static bool HasEnvironment(string name, string value) => Environment.GetEnvironmentVariable(name) == value;

    private static string ReadIdentity(SafeFileHandle handle, bool directory)
    {
        if (handle.IsInvalid || !GetFileInformationByHandle(handle, out var info) ||
            (info.Attributes & FileAttributes.ReparsePoint) != 0 || info.Attributes.HasFlag(FileAttributes.Directory) != directory ||
            (info.IndexHigh == 0 && info.IndexLow == 0) || (!directory && info.Links != 1))
            throw new IOException("The literal Open path is not an ordinary pinned filesystem object.");
        return $"{info.Volume:x8}:{info.IndexHigh:x8}{info.IndexLow:x8}";
    }

    private static int OpenRelative(SafeFileHandle parent, string component, uint access, uint disposition,
        uint options, out SafeFileHandle result)
    {
        var name = Marshal.StringToHGlobalUni(component);
        var unicode = Marshal.AllocHGlobal(Marshal.SizeOf<UnicodeString>());
        try
        {
            var size = checked((ushort)(component.Length * 2));
            Marshal.StructureToPtr(new UnicodeString { Length = size, MaximumLength = (ushort)(size + 2), Buffer = name },
                unicode, false);
            var attributes = new ObjectAttributes
            {
                Length = Marshal.SizeOf<ObjectAttributes>(), Root = parent.DangerousGetHandle(), Name = unicode, Attributes = 0x40,
            };
            return NtCreateFile(out result, access, ref attributes, out _, IntPtr.Zero, 0, FileShare.Read, disposition,
                OpenReparsePoint | SynchronousNonAlert | options, IntPtr.Zero, 0);
        }
        finally
        {
            GC.KeepAlive(parent);
            Marshal.FreeHGlobal(unicode);
            Marshal.FreeHGlobal(name);
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct UnicodeString { internal ushort Length, MaximumLength; internal IntPtr Buffer; }
    [StructLayout(LayoutKind.Sequential)]
    private struct ObjectAttributes
    {
        internal int Length;
        internal IntPtr Root, Name;
        internal uint Attributes;
        internal IntPtr SecurityDescriptor, SecurityQualityOfService;
    }
    [StructLayout(LayoutKind.Sequential)]
    private struct IoStatusBlock { internal IntPtr Status; internal UIntPtr Information; }
    [StructLayout(LayoutKind.Sequential)]
    private struct FileInformation
    {
        internal FileAttributes Attributes;
        internal System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
        internal uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    [DllImport("ntdll.dll")]
    private static extern int NtCreateFile(out SafeFileHandle file, uint access, ref ObjectAttributes attributes,
        out IoStatusBlock status, IntPtr size, uint fileAttributes, FileShare share, uint disposition, uint options,
        IntPtr extendedAttributes, uint extendedAttributesLength);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle file, out FileInformation info);
}
