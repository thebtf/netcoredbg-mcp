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
        if (Environment.GetEnvironmentVariable("NCD037_ATTACH_ORACLE_DIR") is { Length: > 0 } directory)
        {
            ObserveAttachedLifetime(directory);
            return;
        }
        RunLoop();
    }

    private static void ObserveAttachedLifetime(string directory)
    {
        var birth = StartUnixMs();
        int next = 1;
        while (!File.Exists(Path.Combine(directory, "finish")))
        {
            if (File.Exists(Path.Combine(directory, $"sample-{next}.request")))
            {
                var path = Path.Combine(directory, $"sample-{next}.json");
                File.WriteAllText(path + ".tmp", JsonSerializer.Serialize(new
                {
                    sequence = next,
                    pid = Environment.ProcessId,
                    startedUnixMs = birth,
                }));
                File.Move(path + ".tmp", path);
                next++;
            }
            Thread.Sleep(50);
        }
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
    private static void RunLoop()
    {
        WriteLifecycleFacts();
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
