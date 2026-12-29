using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text.Json;

namespace NativePauseApp;

internal static class Program
{
    // Test-only opt-in facts for the NCD-037 lifecycle observer. Every variable
    // name is fixed here; the ambient environment is never enumerated.
    private const string FactsVariable = "NCD037_FACTS";
    private const string FactsPrefix = "NCD037_FACTS ";
    private static readonly string[] FactEnvironmentNames =
    [
        "NCD037_ENV_A",
        "NCD037_ENV_B",
        "NCD037_ENV_C",
    ];

    private static void Main()
    {
        Console.WriteLine("NATIVE_PAUSE_READY"); // NATIVE_PAUSE_BREAKPOINT
        if (Environment.GetEnvironmentVariable("NCD_INSTALL_ENTRY_RECEIPT") is { } token)
        {
            try { RecordEntry(token); }
            catch (Exception error) when (error is IOException or UnauthorizedAccessException or System.ComponentModel.Win32Exception)
            {
                Console.Error.WriteLine("NCD_INSTALL_ENTRY_UNAVAILABLE");
            }
        }
        if (Environment.GetEnvironmentVariable("NCD037_ATTACH_ORACLE_DIR") is { Length: > 0 } directory)
        {
            WriteLifecycleFacts();
            ObserveAttachedLifetime(directory);
            return;
        }
        var marker = Environment.GetEnvironmentVariable("NCD_INSTALL_PROFILE");
        if (marker is "from-profile" or "from-tool")
            Console.WriteLine($"NATIVE_INSTALL_PROFILE={marker}");
        RunLoop();
    }

    private static void RecordEntry(string token)
    {
        if (!Guid.TryParseExact(token, "N", out var nonce)) return;
        using var self = Process.GetCurrentProcess();
        var started = self.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks;
        var observed = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds();
        using var file = new FileStream($".ncd-entry-{nonce:N}.json", FileMode.CreateNew, FileAccess.Write, FileShare.Read);
        using var text = new StreamWriter(file);
        text.Write(FormattableString.Invariant($"{{\"token\":\"{nonce:N}\",\"pid\":{Environment.ProcessId},\"writerStartUnixTicks\":{started},\"utcUnixMs\":{observed}}}"));
    }

    private static void ObserveAttachedLifetime(string directory)
    {
        var birth = StartUnixMs();
        int next = 1;
        byte[]? heldMemory = null;
        var memoryRequest = Path.Combine(directory, "allocate-memory.request");
        while (!File.Exists(Path.Combine(directory, "finish")))
        {
            if (heldMemory is null && File.Exists(memoryRequest))
            {
                heldMemory = new byte[32 * 1024 * 1024];
                for (int page = 0; page < heldMemory.Length; page += Environment.SystemPageSize)
                    heldMemory[page] = 1;
                var receipt = Path.Combine(directory, "allocated-memory.json");
                File.WriteAllText(receipt + ".tmp", JsonSerializer.Serialize(new
                {
                    pid = Environment.ProcessId, startedUnixMs = birth, allocatedBytes = heldMemory.Length,
                }));
                File.Move(receipt + ".tmp", receipt);
            }
            if (File.Exists(Path.Combine(directory, $"sample-{next}.request")))
            {
                var path = Path.Combine(directory, $"sample-{next}.json");
                File.WriteAllText(path + ".tmp", JsonSerializer.Serialize(new
                {
                    sequence = next,
                    pid = Environment.ProcessId,
                    startedUnixMs = birth,
                    debuggerAttached = Debugger.IsAttached,
                }));
                File.Move(path + ".tmp", path);
                next++;
            }
            Thread.Sleep(50);
        }
        GC.KeepAlive(heldMemory);
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void WriteLifecycleFacts()
    {
        var generation = Environment.GetEnvironmentVariable(FactsVariable);
        if (string.IsNullOrEmpty(generation))
        {
            return;
        }

        var environment = new Dictionary<string, string?>(StringComparer.Ordinal);
        foreach (var name in FactEnvironmentNames)
        {
            environment[name] = Environment.GetEnvironmentVariable(name);
        }

        var facts = new
        {
            generation,
            pid = Environment.ProcessId,
            startedUnixMs = StartUnixMs(),
            cwd = Environment.CurrentDirectory,
            argv = Environment.GetCommandLineArgs(),
            inheritedEnvironmentAbsent = Environment.GetEnvironmentVariable("NCD037_INHERITED_ENV") is null,
            env = environment,
        };
        Console.WriteLine(FactsPrefix + JsonSerializer.Serialize(facts));
    }

    private static long StartUnixMs()
    {
        try
        {
            return new DateTimeOffset(Process.GetCurrentProcess().StartTime).ToUnixTimeMilliseconds();
        }
        catch (Exception exception) when (exception is InvalidOperationException or NotSupportedException
            or System.ComponentModel.Win32Exception or IOException)
        {
            // Zero is not a valid start time, so the observer rejects the line instead of
            // accepting an unverified identity.
            return 0;
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void RunHygieneEpisode(string directory, int sequence)
    {
        try
        {
            throw new InvalidOperationException($"NCD037_HYGIENE_CAUGHT_{sequence}"); // NCD037_HYGIENE_THROW
        }
        catch (InvalidOperationException)
        {
            var path = Path.Combine(directory, $"sample-{sequence}.json");
            File.WriteAllText(path + ".tmp", JsonSerializer.Serialize(new
            {
                sequence,
                pid = Environment.ProcessId,
                startedUnixMs = StartUnixMs(),
                generation = Environment.GetEnvironmentVariable(FactsVariable),
            }));
            File.Move(path + ".tmp", path);
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void RunLoop()
    {
        WriteLifecycleFacts();
        var hygieneDirectory = Environment.GetEnvironmentVariable("NCD037_HYGIENE_ORACLE_DIR");
        // A 20-iteration heartbeat must arrive well inside the default 1 s activity window.
        int sleepMs = Environment.GetEnvironmentVariable("NCD037_LAUNCH_OPTIONS_HEARTBEAT") == "1" ? 10 : 50;
        int hygieneSequence = 1;
        long iteration = 0;
        while (true)
        {
            Thread.Sleep(sleepMs);
            if (!string.IsNullOrEmpty(hygieneDirectory) && hygieneSequence <= 2 &&
                File.Exists(Path.Combine(hygieneDirectory, $"sample-{hygieneSequence}.request")))
            {
                RunHygieneEpisode(hygieneDirectory, hygieneSequence);
                hygieneSequence++; // NCD037_HYGIENE_AFTER_CATCH
            }
            iteration = unchecked(iteration + 1);
            if (iteration % 20 == 0)
            {
                Console.WriteLine($"NATIVE_PAUSE_HEARTBEAT iteration={iteration}");
            }
        }
    }
}
