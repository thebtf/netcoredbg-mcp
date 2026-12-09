using System.IO;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using Microsoft.Win32.SafeHandles;

namespace ProviderAttachFixture;

internal sealed class LiteralPromptOpenFile
{
    internal const string Path = @"C:\data\test.txt";
    internal const string NonceVariable = "NATIVE_DISCOVERY_LITERAL_PROMPT_OPEN_NONCE";
    private const string IdentityVariable = "NATIVE_DISCOVERY_LITERAL_PROMPT_OPEN_FILE_IDENTITY";
    private const uint ReadAttributes = 0x80;
    private const uint OpenExisting = 3;
    private const uint OpenReparsePoint = 0x00200000;
    private const FileShare ReaderShare = FileShare.Read | FileShare.Write | FileShare.Delete;

    private readonly byte[] _expected;
    internal string Identity { get; }

    private LiteralPromptOpenFile(string identity, byte[] expected)
    {
        Identity = identity;
        _expected = expected;
    }

    internal static LiteralPromptOpenFile Attach(string nonce, string scratch)
    {
        if (!Environment.Is64BitProcess || !Environment.UserInteractive ||
            !HasEnvironment("GITHUB_ACTIONS", "true") || !HasEnvironment("GITHUB_EVENT_NAME", "workflow_dispatch") ||
            !HasEnvironment("RUNNER_ENVIRONMENT", "github-hosted") || !HasEnvironment("RUNNER_ARCH", "X64") ||
            !HasEnvironment("GITHUB_REPOSITORY", "thebtf/netcoredbg-mcp") ||
            nonce.Length != 32 || nonce.Any(c => c is not (>= '0' and <= '9' or >= 'a' and <= 'f')) ||
            Environment.GetEnvironmentVariable("RUNNER_TEMP") is not { } temp || !System.IO.Path.IsPathFullyQualified(temp) ||
            !long.TryParse(Environment.GetEnvironmentVariable("GITHUB_RUN_ID"), out var run) || run <= 0 ||
            !long.TryParse(Environment.GetEnvironmentVariable("GITHUB_RUN_ATTEMPT"), out var attempt) || attempt <= 0 ||
            !OwnsScratch(scratch, temp, run, attempt))
            throw new IOException("The literal Open fixture requires the isolated NCD-043 primary Windows job.");

        var identity = ProbeIdentity();
        if (!HasEnvironment(IdentityVariable, identity))
            throw new IOException("The literal Open input did not match the runner's lease.");
        return new LiteralPromptOpenFile(identity, Encoding.UTF8.GetBytes($"ncd-043-literal-open:{nonce}"));
    }

    private static bool OwnsScratch(string scratch, string temp, long run, long attempt)
    {
        string expected;
        if (HasEnvironment("GITHUB_JOB", "parity") && HasEnvironment("PARITY_CARD", "NCD-043") &&
            HasEnvironment("PARITY_MODE", "literal-prompt-open") && HasEnvironment("PARITY_INSTALL_PLATFORM", "windows-x64") &&
            HasEnvironment("PARITY_READ_PROFILE", "primary"))
            expected = System.IO.Path.Combine(temp, $"native-replacement-{run}-{attempt}", "installed-read",
                "primary-wpf-candidate", "fixture");
        else if (HasEnvironment("GITHUB_JOB", "mcp-qualification") && HasEnvironment("NCD043_CARD", "NCD-043") &&
            HasEnvironment("NCD043_SCOPE", "qualification") && HasEnvironment("NCD043_PLATFORM", "windows-x64") &&
            long.TryParse(Environment.GetEnvironmentVariable("NCD043_JOB_ID"), out var job) && job > 0)
            expected = System.IO.Path.Combine(temp, $"ncd-043-content-windows-x64-{run}-{attempt}", "work", "ui", "open", "fixture");
        else
            return false;
        return string.Equals(System.IO.Path.GetFullPath(scratch), expected, StringComparison.OrdinalIgnoreCase);
    }

    internal (string Marker, string Sha256) Read(string acceptedPath)
    {
        using var returnedFile = new FileStream(acceptedPath, FileMode.Open, FileAccess.Read, ReaderShare);
        if (ReadIdentity(returnedFile.SafeFileHandle) != Identity)
            throw new IOException("Open did not return the leased input file.");
        var bytes = new byte[_expected.Length];
        returnedFile.ReadExactly(bytes);
        if (!bytes.AsSpan().SequenceEqual(_expected) || returnedFile.ReadByte() != -1)
            throw new IOException("The bytes read through the accepted Open changed.");
        return (Encoding.UTF8.GetString(bytes), Convert.ToHexString(SHA256.HashData(bytes)).ToLowerInvariant());
    }

    internal void ValidatePath()
    {
        if (ProbeIdentity() != Identity)
            throw new IOException("The leased literal Open input no longer owns its name.");
    }

    private static string ProbeIdentity()
    {
        using var probe = CreateFileW(Path, ReadAttributes, ReaderShare, IntPtr.Zero, OpenExisting, OpenReparsePoint, IntPtr.Zero);
        return ReadIdentity(probe);
    }

    private static bool HasEnvironment(string name, string value) => Environment.GetEnvironmentVariable(name) == value;

    private static string ReadIdentity(SafeFileHandle handle)
    {
        if (handle.IsInvalid || !GetFileInformationByHandle(handle, out var info) ||
            (info.Attributes & (FileAttributes.ReparsePoint | FileAttributes.Directory)) != 0 ||
            (info.IndexHigh == 0 && info.IndexLow == 0) || info.Links != 1)
            throw new IOException("The literal Open path is not an ordinary pinned file.");
        return $"{info.Volume:x8}:{info.IndexHigh:x8}{info.IndexLow:x8}";
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct FileInformation
    {
        internal FileAttributes Attributes;
        internal System.Runtime.InteropServices.ComTypes.FILETIME Creation, Access, Write;
        internal uint Volume, SizeHigh, SizeLow, Links, IndexHigh, IndexLow;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern SafeFileHandle CreateFileW(string path, uint access, FileShare share,
        IntPtr security, uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll")]
    [return: MarshalAs(UnmanagedType.Bool)]
    private static extern bool GetFileInformationByHandle(SafeFileHandle file, out FileInformation info);
}
