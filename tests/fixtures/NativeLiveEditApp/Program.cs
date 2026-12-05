using System.Diagnostics;
using System.Runtime.CompilerServices;

namespace NativeLiveEditApp;

internal static class Program
{
    private static int Main()
    {
        var directory = Environment.GetEnvironmentVariable("NCD041_EDIT_DIR");
        if (directory is null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory)
            || !Guid.TryParseExact(Environment.GetEnvironmentVariable("NCD041_EDIT_NONCE"), "N", out var nonce))
            return 2;

        var prefix = Path.Combine(directory, nonce.ToString("N"));
        using var self = Process.GetCurrentProcess();
        var pid = self.Id;
        var ticks = self.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks;
        using var log = new StreamWriter(new FileStream(prefix + ".jsonl", FileMode.CreateNew, FileAccess.Write, FileShare.Read)) { AutoFlush = true };
        for (var phase = 0; phase < 3; phase++)
        {
            var value = Compute(); // NCD041_CALL_SITE
            log.WriteLine(FormattableString.Invariant($"{nonce:N} {pid} {ticks} {phase} {value}"));
            Console.WriteLine(FormattableString.Invariant($"NCD041_EDIT phase={phase} value={value}"));
        }
        var waiting = Stopwatch.GetTimestamp();
        while (Stopwatch.GetElapsedTime(waiting) < TimeSpan.FromSeconds(30))
        {
            if (File.Exists(prefix + ".exit")) return 0;
            Thread.Sleep(20);
        }
        return 3;
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static int Compute()
    {
        return 17; // NCD041_EDIT_SITE
    }
}
