using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json.Nodes;

namespace ProviderAttachFixture;

// Test-only Win32 witness, independent of the product's WPF Clipboard API. No polling of clipboard
// contents: each read requires a new numbered request in an explicitly admitted hosted fixture.
internal sealed class ClipboardWitness(string root, string seed, string expected) : IDisposable
{
    private const uint UnicodeText = 13;
    private bool _locked, _owned, _cleared;
    private long _sequence;
    private string _state = "initial-empty";

    internal static ClipboardWitness? Start(string root)
    {
        if (Environment.GetEnvironmentVariable("PROVIDER_TEXT_FIELD_PROOF") != "clipboard") return null;
        var run = Environment.GetEnvironmentVariable("GITHUB_RUN_ID");
        var attempt = Environment.GetEnvironmentVariable("GITHUB_RUN_ATTEMPT");
        var temp = Environment.GetEnvironmentVariable("RUNNER_TEMP");
        if (Environment.GetEnvironmentVariable("GITHUB_ACTIONS") != "true" || Environment.GetEnvironmentVariable("RUNNER_ENVIRONMENT") != "github-hosted" ||
            Environment.GetEnvironmentVariable("GITHUB_JOB") != "parity" ||
            Environment.GetEnvironmentVariable("GITHUB_REPOSITORY") != "thebtf/netcoredbg-mcp" || !ulong.TryParse(run, out _) || !uint.TryParse(attempt, out _) ||
            temp is null || !Path.GetFullPath(root).StartsWith(Path.Combine(Path.GetFullPath(temp), $"native-replacement-{run}-{attempt}") + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("Clipboard witness requires its own disposable hosted run.");
        if (Environment.GetEnvironmentVariable("PROVIDER_CLIPBOARD_STATION") != "WinSta0" ||
            !int.TryParse(Environment.GetEnvironmentVariable("PROVIDER_CLIPBOARD_SESSION"), out var session) ||
            !IsHostedConsole(session))
            throw new InvalidOperationException("The fixture did not join its admitted disposable console session.");
        if (!OpenClipboard(IntPtr.Zero)) throw new InvalidOperationException("Initial clipboard is busy.");
        try { if (!EmptyFormats()) throw new InvalidOperationException("Initial clipboard is not empty."); }
        finally { CloseClipboard(); }
        return new ClipboardWitness(root, $"provider-seed-{run}-{attempt}", $"測試 😀 e\u0301 {run}-{attempt}");
    }

    internal JsonObject Sample(IntPtr hwnd)
    {
        var path = Path.Combine(root, "clipboard.observe");
        if (File.Exists(path) && long.TryParse(File.ReadAllText(path), NumberStyles.None, CultureInfo.InvariantCulture, out var next) && next > _sequence)
        {
            if (next != _sequence + 1) throw new InvalidOperationException("Skipped clipboard observation.");
            try { _state = Observe(hwnd); }
            catch (ClipboardObservationException error) { _state = error.Message; }
            _sequence = next;
        }
        return new JsonObject { ["sequence"] = _sequence, ["state"] = _state };
    }

    private string Observe(IntPtr hwnd)
    {
        bool Wants(string name) => File.Exists(Path.Combine(root, name));
        if (_cleared) return "cleared";
        if (_locked && !Wants("clipboard.release")) return "locked";
        if (_locked) { if (!CloseClipboard()) throw new InvalidOperationException("Clipboard unlock failed."); _locked = false; }
        if (!OpenClipboard(hwnd)) return "busy";
        try
        {
            if (!_owned)
            {
                if (!EmptyFormats()) throw new InvalidOperationException("Existing clipboard not owned by fixture.");
                if (Wants("clipboard.cleanup")) { _cleared = true; return "cleared"; }
                if (!Wants("clipboard.seed")) return "initial-empty";
                Seed();
                _owned = true;
            }
            var state = Identify();
            if (Wants("clipboard.cleanup")) { ClearOwned(); return "cleared"; }
            if (Wants("clipboard.lock") && !Wants("clipboard.release")) { _locked = true; return "locked"; }
            return state;
        }
        finally { if (!_locked) CloseClipboard(); }
    }

    // OpenClipboard is held throughout both the emptiness check and the ownership transfer.
    private void Seed()
    {
        var memory = GlobalAlloc(0x42, checked((nuint)((seed.Length + 1) * sizeof(char)))); // movable, zero-filled
        if (memory == IntPtr.Zero) throw new OutOfMemoryException();
        try
        {
            var p = GlobalLock(memory);
            if (p == IntPtr.Zero) throw new InvalidOperationException("Cannot initialize synthetic clipboard memory.");
            try { for (int i = 0; i < seed.Length; ++i) Marshal.WriteInt16(p, i * 2, unchecked((short)seed[i])); }
            finally { GlobalUnlock(memory); }
            if (!EmptyClipboard() || SetClipboardData(UnicodeText, memory) == IntPtr.Zero) throw new InvalidOperationException("Could not seed synthetic clipboard.");
            memory = IntPtr.Zero; // Windows owns it, no fixture free.
        }
        finally { if (memory != IntPtr.Zero) GlobalFree(memory); }
    }

    private sealed class ClipboardObservationException(string code) : InvalidOperationException(code);

    // No unbounded conversion and no capture of an unfamiliar value. Compare at most a known
    // sentinel and its terminator, all under the same OpenClipboard admission as any clear.
    private string Identify()
    {
        if (EmptyFormats()) return "no-text";
        RequireTextFormats();
        var handle = GetClipboardData(UnicodeText);
        if (handle == IntPtr.Zero) throw new ClipboardObservationException("unreadable-unicode-format");
        var size = GlobalSize(handle);
        var p = GlobalLock(handle);
        if (p == IntPtr.Zero) throw new ClipboardObservationException("unreadable-unicode-handle");
        try
        {
            bool Matches(string value)
            {
                if (size < (nuint)((value.Length + 1) * 2)) return false;
                for (int i = 0; i < value.Length; ++i) if ((char)(ushort)Marshal.ReadInt16(p, i * 2) != value[i]) return false;
                return Marshal.ReadInt16(p, value.Length * 2) == 0;
            }
            return Matches(seed) ? "seed" : Matches(expected) ? "written" : Matches("") ? "empty-text" :
                throw new ClipboardObservationException("unrecognised-unicode-value");
        }
        finally { GlobalUnlock(handle); }
    }

    private void ClearOwned()
    {
        if (!EmptyClipboard() || !EmptyFormats()) throw new InvalidOperationException("Clipboard cleanup unconfirmed.");
        _cleared = true;
    }

    public void Dispose()
    {
        if (_locked) { if (!CloseClipboard()) throw new InvalidOperationException("Clipboard unlock failed."); _locked = false; }
        if (!_owned || _cleared) return;
        if (!OpenClipboard(IntPtr.Zero)) throw new InvalidOperationException("Cannot confirm clipboard cleanup.");
        try { Identify(); ClearOwned(); }
        finally { CloseClipboard(); }
    }

    [DllImport("user32.dll")] private static extern bool OpenClipboard(IntPtr hwnd);
    [DllImport("user32.dll")] private static extern bool CloseClipboard();
    private static bool IsHostedConsole(int expectedSession)
    {
        using var process = System.Diagnostics.Process.GetCurrentProcess();
        using var identity = System.Security.Principal.WindowsIdentity.GetCurrent();
        var groups = identity.Groups;
        return expectedSession > 0 && process.SessionId == expectedSession &&
            WTSGetActiveConsoleSessionId() == (uint)expectedSession && Environment.UserInteractive &&
            groups is not null && !groups.Any(sid => sid.Value == "S-1-5-3") &&
            groups.Any(sid => sid.Value == "S-1-5-4") &&
            HasName(GetProcessWindowStation(), "WinSta0") && HasName(GetThreadDesktop(GetCurrentThreadId()), "Default");
    }

    private static bool HasName(IntPtr handle, string expected)
    {
        var name = new System.Text.StringBuilder(256);
        return handle != IntPtr.Zero && GetUserObjectInformationW(handle, 2, name, name.Capacity * sizeof(char), out _) &&
            name.ToString().Equals(expected, StringComparison.OrdinalIgnoreCase);
    }

    [DllImport("kernel32.dll")] private static extern uint WTSGetActiveConsoleSessionId();
    [DllImport("kernel32.dll")] private static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] private static extern IntPtr GetThreadDesktop(uint threadId);

    [DllImport("user32.dll")] private static extern IntPtr GetProcessWindowStation();
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)] private static extern bool GetUserObjectInformationW(IntPtr handle, int info, System.Text.StringBuilder name, int size, out int needed);

    private static uint NextFormat(uint format)
    {
        var next = EnumClipboardFormats(format);
        if (next == 0 && Marshal.GetLastPInvokeError() != 0) throw new ClipboardObservationException("unreadable-format-list");
        return next;
    }

    private static bool EmptyFormats() => NextFormat(0) == 0;

    private static void RequireTextFormats()
    {
        bool unicode = false;
        for (uint format = NextFormat(0); format != 0; format = NextFormat(format))
        {
            if (format is not (1 or 7 or UnicodeText or 16) && !IsOleBookkeeping(format))
                throw new ClipboardObservationException("unexpected-clipboard-format");
            unicode |= format == UnicodeText;
        }
        if (!unicode) throw new ClipboardObservationException("missing-explicit-unicode");
    }

    private static bool IsOleBookkeeping(uint format)
    {
        if (format < 0xc000) return false;
        var name = new System.Text.StringBuilder(64);
        return GetClipboardFormatNameW(format, name, name.Capacity) > 0 &&
            name.ToString() is "DataObject" or "Ole Private Data";
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int GetClipboardFormatNameW(uint format, System.Text.StringBuilder name, int size);

    [DllImport("user32.dll", SetLastError = true)] private static extern uint EnumClipboardFormats(uint format);
    [DllImport("user32.dll")] private static extern bool EmptyClipboard();
    [DllImport("user32.dll")] private static extern IntPtr GetClipboardData(uint format);
    [DllImport("user32.dll")] private static extern IntPtr SetClipboardData(uint format, IntPtr memory);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalAlloc(uint flags, nuint size);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalFree(IntPtr memory);
    [DllImport("kernel32.dll")] private static extern nuint GlobalSize(IntPtr handle);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalLock(IntPtr handle);
    [DllImport("kernel32.dll")] private static extern bool GlobalUnlock(IntPtr handle);
}
