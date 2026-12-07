using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text.Json;

namespace NativeInstrumentApp;

internal static class Program
{
    private static int Main()
    {
        var directory = Environment.GetEnvironmentVariable("NCD039_ORACLE_DIR");
        var rawNonce = Environment.GetEnvironmentVariable("NCD039_ORACLE_NONCE");
        if (directory is null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory)
            || !Guid.TryParseExact(rawNonce, "N", out var nonce))
        {
            Console.Error.WriteLine("An owned NCD-039 witness directory and nonce are required.");
            return 2;
        }

        using var oracle = new Oracle(directory, nonce.ToString("N"));
        oracle.Record("ready", "ready");
        foreach (var phase in new[] { "first", "second" })
        {
            if (!oracle.WaitFor(phase)) return 3;
            RunPass(oracle, phase);
        }
        if (!oracle.WaitFor("exit")) return 3; // NCD039_EXIT_GATE
        oracle.Record("exit", "exit");
        return 0;
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void RunPass(Oracle oracle, string phase)
    {
        oracle.Record(phase, "before-function");
        var sum = FunctionSite(7);
        oracle.Record(phase, "after-function", value: sum);
        sum += ControlSites.OtherFile(12);
        oracle.Record(phase, "after-other-file", value: sum);

        for (var iteration = 1; iteration <= 3; iteration++)
        {
            var sample = 10 + iteration;
            oracle.Record(phase, "before-iteration", iteration, sample);
            var condition = sample + 1; // NCD039_CONDITIONAL
            var counter = condition * 2; // NCD039_HIT_COUNT
            var traced = counter - 1; // NCD039_TRACE
            var grouped = traced + 5; // NCD039_GROUP_TRACE
            oracle.Record(phase, "after-iteration", iteration, grouped);
            sum += grouped;
            // Both peers limit each tracepoint to one evaluation per 100 ms.
            if (iteration < 3) Thread.Sleep(150);
        }

        oracle.Record(phase, "before-group-point", value: sum);
        GC.KeepAlive(sum); // NCD039_GROUP_POINT
        if (oracle.IsReleased("caught-throws")) ProbeCaughtThrow(phase);
        oracle.Record(phase, "before-checkpoint", value: sum);
        GC.KeepAlive(sum); // NCD039_CHECKPOINT
        oracle.Record(phase, "completed", value: sum);
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void ProbeCaughtThrow(string phase)
    {
        try
        {
            throw new InvalidOperationException($"NCD043_CAUGHT_{phase}"); // NCD039_CAUGHT_THROW
        }
        catch (InvalidOperationException caught)
        {
            GC.KeepAlive(caught);
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static int FunctionSite(int value)
    {
        return value * 3; // NCD039_FUNCTION
    }

    private sealed class Oracle : IDisposable
    {
        private readonly StreamWriter _writer;
        private readonly string _prefix;
        private readonly string _nonce;
        private readonly int _pid;
        private readonly long _birthUnixTicks;
        private int _ordinal;

        public Oracle(string directory, string nonce)
        {
            using var self = Process.GetCurrentProcess();
            _nonce = nonce;
            _pid = self.Id;
            _birthUnixTicks = self.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks;
            _prefix = Path.Combine(directory, FormattableString.Invariant($"{nonce}-{_pid}-{_birthUnixTicks}"));
            _writer = new StreamWriter(new FileStream(_prefix + ".jsonl", FileMode.CreateNew, FileAccess.Write, FileShare.Read))
            {
                AutoFlush = true,
            };
        }

        public void Record(string phase, string site, int? iteration = null, int? value = null) =>
            _writer.WriteLine(JsonSerializer.Serialize(new
            {
                nonce = _nonce,
                pid = _pid,
                birthUnixTicks = _birthUnixTicks,
                ordinal = ++_ordinal,
                monotonicNs = (long)(Stopwatch.GetTimestamp() * (1_000_000_000d / Stopwatch.Frequency)),
                phase,
                site,
                iteration,
                value,
            }));

        public bool IsReleased(string phase) => File.Exists(_prefix + "." + phase + ".release");

        public bool WaitFor(string phase)
        {
            var expected = _prefix + "." + phase + ".release";
            var wait = Stopwatch.StartNew();
            while (wait.Elapsed < TimeSpan.FromSeconds(60))
            {
                if (File.Exists(expected)) return true;
                Thread.Sleep(25);
            }
            Console.Error.WriteLine($"NCD-039 witness release not received for {phase}.");
            return false;
        }

        public void Dispose() => _writer.Dispose();
    }
}
