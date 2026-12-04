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
            Environment.GetEnvironmentVariable("GITHUB_REPOSITORY") != "thebtf/netcoredbg-mcp" || !ulong.TryParse(run, out _) || !uint.TryParse(attempt, out _) ||
            temp is null || !Path.GetFullPath(root).StartsWith(Path.Combine(Path.GetFullPath(temp), $"native-replacement-{run}-{attempt}") + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
            throw new InvalidOperationException("Clipboard witness requires its own disposable hosted run.");
        if (!OpenClipboard(IntPtr.Zero)) throw new InvalidOperationException("Initial clipboard is busy.");
        try { if (CountClipboardFormats() != 0) throw new InvalidOperationException("Initial clipboard is not empty."); }
        finally { CloseClipboard(); }
        return new ClipboardWitness(root, $"provider-seed-{run}-{attempt}", $"測試 😀 e\u0301 {run}-{attempt}");
    }

    internal JsonObject Sample(IntPtr hwnd)
    {
        var path = Path.Combine(root, "clipboard.observe");
        if (File.Exists(path) && long.TryParse(File.ReadAllText(path), NumberStyles.None, CultureInfo.InvariantCulture, out var next) && next > _sequence)
        {
            if (next != _sequence + 1) throw new InvalidOperationException("Skipped clipboard observation.");
            _state = Observe(hwnd);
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
                if (CountClipboardFormats() != 0) throw new InvalidOperationException("Existing clipboard not owned by fixture.");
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

    // No unbounded conversion and no capture of an unfamiliar value. Compare at most a known
    // sentinel and its terminator, all under the same OpenClipboard admission as any clear.
    private string Identify()
    {
        if (CountClipboardFormats() == 0) return "no-text";
        var handle = GetClipboardData(UnicodeText);
        if (handle == IntPtr.Zero) throw new InvalidOperationException("Unexpected clipboard format; not cleared.");
        var size = GlobalSize(handle);
        var p = GlobalLock(handle);
        if (p == IntPtr.Zero) throw new InvalidOperationException("Cannot inspect synthetic clipboard.");
        try
        {
            bool Matches(string value)
            {
                if (size < (nuint)((value.Length + 1) * 2)) return false;
                for (int i = 0; i < value.Length; ++i) if ((char)(ushort)Marshal.ReadInt16(p, i * 2) != value[i]) return false;
                return Marshal.ReadInt16(p, value.Length * 2) == 0;
            }
            return Matches(seed) ? "seed" : Matches(expected) ? "written" : Matches("") ? "empty-text" :
                throw new InvalidOperationException("Unexpected clipboard value; left untouched.");
        }
        finally { GlobalUnlock(handle); }
    }

    private void ClearOwned()
    {
        if (!EmptyClipboard() || CountClipboardFormats() != 0) throw new InvalidOperationException("Clipboard cleanup unconfirmed.");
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
    [DllImport("user32.dll")] private static extern int CountClipboardFormats();
    [DllImport("user32.dll")] private static extern bool EmptyClipboard();
    [DllImport("user32.dll")] private static extern IntPtr GetClipboardData(uint format);
    [DllImport("user32.dll")] private static extern IntPtr SetClipboardData(uint format, IntPtr memory);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalAlloc(uint flags, nuint size);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalFree(IntPtr memory);
    [DllImport("kernel32.dll")] private static extern nuint GlobalSize(IntPtr handle);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalLock(IntPtr handle);
    [DllImport("kernel32.dll")] private static extern bool GlobalUnlock(IntPtr handle);
}
