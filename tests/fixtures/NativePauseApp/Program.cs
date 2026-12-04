using System.Runtime.CompilerServices;

namespace NativePauseApp;

internal static class Program
{
    private static void Main()
    {
        Console.WriteLine("NATIVE_PAUSE_READY"); // NATIVE_PAUSE_BREAKPOINT
        if (Environment.GetEnvironmentVariable("NCD_INSTALL_ENTRY_RECEIPT") is { } token)
        {
            try { RecordEntry(token); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException)
            {
                Console.Error.WriteLine("NCD_INSTALL_ENTRY_UNAVAILABLE");
            }
        }
        var marker = Environment.GetEnvironmentVariable("NCD_INSTALL_PROFILE");
        if (marker is "from-profile" or "from-tool")
            Console.WriteLine($"NATIVE_INSTALL_PROFILE={marker}");
        RunLoop();
    }

    private static void RecordEntry(string token)
    {
        if (!Guid.TryParseExact(token, "N", out var nonce)) return;
        var observed = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        using var file = new FileStream($".ncd-entry-{nonce:N}.json", FileMode.CreateNew, FileAccess.Write, FileShare.Read);
        using var text = new StreamWriter(file);
        text.Write(FormattableString.Invariant($"{{\"token\":\"{nonce:N}\",\"pid\":{Environment.ProcessId},\"utcUnixMs\":{observed}}}"));
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void RunLoop()
    {
        long iteration = 0;
        while (true)
        {
            Thread.Sleep(50);
            iteration = unchecked(iteration + 1);
            if (iteration % 20 == 0)
            {
                Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");
            }
        }
    }
}
