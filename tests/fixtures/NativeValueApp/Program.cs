using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text.Json;

namespace NativeValueApp;

internal static class Program
{
    private static int Main()
    {
        var directory = Environment.GetEnvironmentVariable("NCD040_ORACLE_DIR");
        if (directory is null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory)
            || !Guid.TryParseExact(Environment.GetEnvironmentVariable("NCD040_ORACLE_NONCE"), "N", out var nonce))
            return 2;

        using var oracle = new Oracle(directory, nonce);
        if (Environment.GetEnvironmentVariable("NCD043_LITERAL_COUNT") == "1")
        {
            InspectCount(oracle, nonce.ToByteArray()[0]);
            return 0;
        }

        var callerSentinel = 909;
        oracle.Write("entry", callerSentinel);
        Inspect(oracle);
        oracle.Write("caller-after", callerSentinel);
        return 0;
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void Inspect(Oracle oracle)
    {
        var selectedValue = 41;
        var numbers = new[] { 5, 2, 5, -4, 9, 13, 2 };
        var model = new Model(new Nested(new Leaf(17), "NCD040-child"), "NCD040-root");
        oracle.Write("before", selectedValue);
        oracle.Write("after", selectedValue); // NCD040_VALUE_STOP
        Console.WriteLine($"NCD040_VALUE={selectedValue}");

        var deadline = Stopwatch.StartNew();
        var iteration = 0;
        while (!oracle.FinishRequested() && deadline.Elapsed < TimeSpan.FromSeconds(60))
        {
            oracle.Write("running", ++iteration);
            Thread.Sleep(125);
        }
        if (!oracle.FinishRequested()) throw new TimeoutException("The independent consumer did not request fixture completion.");
        oracle.Write("final", selectedValue + numbers[3] + model.Child.Branch.Number);
    }

    [MethodImpl(MethodImplOptions.NoInlining | MethodImplOptions.NoOptimization)]
    private static void InspectCount(Oracle oracle, int seed)
    {
        var collection = new List<int>(Enumerable.Range(0, 11 + seed % 17));
        oracle.Write("before", collection.Count);
        oracle.Write("after", collection.Count); // NCD043_LITERAL_COUNT_STOP
    }

    private sealed class Model(Nested child, string name)
    {
        public readonly Nested Child = child;
        public readonly string Name = name;
    }

    private sealed class Nested(Leaf branch, string label)
    {
        public readonly Leaf Branch = branch;
        public readonly string Label = label;
    }

    private sealed class Leaf(int number)
    {
        public readonly int Number = number;
    }

    private sealed class Oracle : IDisposable
    {
        private readonly StreamWriter _writer;
        private readonly Guid _nonce;
        private readonly string _finish;
        private readonly long _birthUnixTicks;
        private int _sequence;

        public Oracle(string directory, Guid nonce)
        {
            _nonce = nonce;
            _finish = Path.Combine(directory, $"{nonce:N}.finish");
            using var self = Process.GetCurrentProcess();
            _birthUnixTicks = self.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks;
            _writer = new StreamWriter(new FileStream(Path.Combine(directory, $"{nonce:N}.jsonl"),
                FileMode.CreateNew, FileAccess.Write, FileShare.Read))
            { AutoFlush = true };
        }

        public void Write(string phase, int value) => _writer.WriteLine(JsonSerializer.Serialize(new
        {
            sequence = ++_sequence,
            nonce = _nonce.ToString("N"),
            pid = Environment.ProcessId,
            birthUnixTicks = _birthUnixTicks,
            phase,
            value,
        }));

        public bool FinishRequested() => File.Exists(_finish);

        public void Dispose() => _writer.Dispose();
    }
}
