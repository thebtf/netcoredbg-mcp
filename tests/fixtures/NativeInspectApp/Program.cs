using System.Diagnostics;
using System.Runtime.CompilerServices;
using System.Text.Json;

namespace NativeInspectApp;

internal static class Program
{
    private static void Main()
    {
        var directory = Environment.GetEnvironmentVariable("NCD038_ORACLE_DIR");
        if (directory is null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory)
            || !Guid.TryParseExact(Environment.GetEnvironmentVariable("NCD038_ORACLE_NONCE"), "N", out var nonce))
        {
            throw new InvalidOperationException("Missing private inspection witness.");
        }

        using var process = Process.GetCurrentProcess();
        using var oracle = new Oracle(directory, nonce, process.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks);
        var workerA = new Thread(() => WorkerA(oracle)) { Name = "inspection-a", IsBackground = true };
        var workerB = new Thread(() => WorkerBAtDepth(oracle, 24)) { Name = "inspection-b" };
        workerA.Start();
        workerB.Start();
        workerB.Join();
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void WorkerA(Oracle oracle)
    {
        oracle.Write("a-ready");
        oracle.WaitFor("a-call");
        var seed = 41;
        var value = Outer(oracle, Inner(oracle, seed)); // A_CALL
        oracle.Write("a-running-1", value);
        oracle.WaitFor("a-resume-1");
        oracle.Write("a-running-2", value);
        oracle.WaitFor("a-resume-2");
        oracle.Write("a-parked", value);
        oracle.WaitFor("finish");
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static int Inner(Oracle oracle, int seed)
    {
        var next = seed + 1; // INNER_VALUE
        oracle.Write("inner", next); // INNER_EFFECT
        return next;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static int Outer(Oracle oracle, int input)
    {
        var result = input * 2; // OUTER_VALUE
        oracle.Write("outer", result); // OUTER_EFFECT
        return result;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void WorkerBAtDepth(Oracle oracle, int depth)
    {
        if (depth == 0) WorkerB(oracle);
        else WorkerBAtDepth(oracle, depth - 1);
        GC.KeepAlive(oracle);
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void WorkerB(Oracle oracle)
    {
        oracle.Write("b-ready");
        oracle.WaitFor("b-begin");
        oracle.Write("b-begin"); // B_BEGIN
        Catch(oracle, "omitted-filter");
        oracle.Write("b-omitted-checkpoint"); // B_AFTER_OMITTED
        Catch(oracle, "null-filter");
        oracle.Write("b-null-checkpoint"); // B_AFTER_NULL
        Catch(oracle, "filtered");
        oracle.Write("b-filtered-checkpoint"); // B_AFTER_FILTERED
        Catch(oracle, "caught-1");
        Catch(oracle, "caught-2");
        oracle.Write("b-before-fatal"); // B_BEFORE_FATAL
        Catch(oracle, "terminal-filter-sentinel");
        oracle.Write("b-fatal-about-to-throw");
        Throw("fatal");
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void Catch(Oracle oracle, string episode)
    {
        oracle.Write($"throw-{episode}");
        try
        {
            Throw(episode);
        }
        catch (InvalidOperationException failure) when (failure.Message == $"outer-{episode}")
        {
            oracle.Write($"catch-{episode}");
        }
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void Throw(string episode)
    {
        var inner = new ArgumentException($"inner-{episode}");
        throw new InvalidOperationException($"outer-{episode}", inner); // B_THROW
    }

    private sealed class Oracle : IDisposable
    {
        private readonly string _directory;
        private readonly Guid _nonce;
        private readonly long _birthUnixTicks;
        private readonly StreamWriter _journal;
        private readonly object _gate = new();
        private int _sequence;

        internal Oracle(string directory, Guid nonce, long birthUnixTicks)
        {
            _directory = directory;
            _nonce = nonce;
            _birthUnixTicks = birthUnixTicks;
            var file = new FileStream(Path.Combine(directory, $"{nonce:N}.jsonl"), FileMode.CreateNew, FileAccess.Write, FileShare.Read);
            _journal = new StreamWriter(file) { AutoFlush = true };
        }

        internal void Write(string phase, int? value = null)
        {
            lock (_gate)
            {
                _journal.WriteLine(JsonSerializer.Serialize(new
                {
                    nonce = _nonce.ToString("N"),
                    sequence = ++_sequence,
                    pid = Environment.ProcessId,
                    birthUnixTicks = _birthUnixTicks,
                    thread = Thread.CurrentThread.Name,
                    managedThreadId = Environment.CurrentManagedThreadId,
                    phase,
                    value,
                }));
                Console.WriteLine($"NCD038:{phase}");
            }
        }

        internal void WaitFor(string phase)
        {
            var name = $"{_nonce:N}.{phase}.release";
            var path = Path.Combine(_directory, name);
            var arrived = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
            using var watcher = new FileSystemWatcher(_directory, name) { NotifyFilter = NotifyFilters.FileName };
            watcher.Created += (_, _) => arrived.TrySetResult();
            watcher.Renamed += (_, _) => arrived.TrySetResult();
            watcher.Error += (_, failure) => arrived.TrySetException(failure.GetException());
            watcher.EnableRaisingEvents = true;
            if (!File.Exists(path)) arrived.Task.WaitAsync(TimeSpan.FromMinutes(3)).GetAwaiter().GetResult();
            if (!File.Exists(path)) throw new IOException($"Missing inspection gate: {phase}");
        }

        public void Dispose() => _journal.Dispose();
    }
}
