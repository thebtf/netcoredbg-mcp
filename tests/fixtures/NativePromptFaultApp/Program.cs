using System.Diagnostics;
using System.Runtime.CompilerServices;

namespace NativePromptFaultApp;

internal static class Program
{
    private static int Main()
    {
        string mode = Environment.GetEnvironmentVariable("NCD043_FAULT_MODE")!;
        var witness = new Witness();
        witness.Write($"{mode}-ready");
        switch (mode)
        {
            case "null": Dereference(witness); break;
            case "dispose": UseAfterDispose(witness); break;
            case "crash": Crash(witness); break;
            case "cancellation": CancelAndCatch(witness); break;
            case "exit-output":
                witness.Write("exit-with-diagnostic", standardError: true);
                return 23;
            default: throw new ArgumentException("Unknown NCD-043 fixture mode.");
        }
        witness.Write("normal-exit");
        return 0;
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static object? FindSuspect() => null;

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void Dereference(Witness witness)
    {
        object? suspect = FindSuspect(); // NULL_ASSIGNMENT
        witness.Write("null-about-to-dereference"); // NULL_BEFORE_USE
        string actualType = suspect!.GetType().FullName!; // NULL_THROW
        if (actualType == "System.Object")
            witness.Write("null-used-system-object");
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void UseAfterDispose(Witness witness)
    {
        var resource = new OwnedResource(witness);
        witness.Write("before-dispose");
        resource.Dispose(); // DISPOSE_CALLER
        witness.Write("disposed");
        witness.Write("before-disposed-use");
        resource.Use(); // DISPOSE_USE_CALLER
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void Crash(Witness witness)
    {
        string crashCause = "NCD043_FATAL_THROW";
        witness.Write("fatal-about-to-throw");
        throw new InvalidOperationException(crashCause); // FATAL_THROW
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void CancelAndCatch(Witness witness)
    {
        var source = new CancellationTokenSource();
        CancellationToken token = source.Token;
        witness.Write("token-initial", token.IsCancellationRequested);
        source.Cancel();
        bool cancellationRequested = token.IsCancellationRequested;
        witness.Write("cancelled-by-fixture", cancellationRequested);
        try
        {
            ThrowCancellation(token); // CANCELLATION_CALLER
        }
        catch (OperationCanceledException error) when (error.CancellationToken == token)
        {
            witness.Write("cancellation-caught", cancellationRequested);
        }
        source.Dispose();
    }

    [MethodImpl(MethodImplOptions.NoInlining)]
    private static void ThrowCancellation(CancellationToken token)
    {
        token.ThrowIfCancellationRequested(); // CANCELLATION_THROW
    }

    private sealed class OwnedResource(Witness witness)
    {
        private bool _disposed;

        [MethodImpl(MethodImplOptions.NoInlining)]
        public void Dispose() // DISPOSE_DEFINITION
        {
            witness.Write("dispose-entered"); // DISPOSE_BODY
            _disposed = true;
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        public void Use()
        {
            if (_disposed)
                throw new ObjectDisposedException("NCD043_OWNED_RESOURCE"); // DISPOSE_THROW
        }
    }

    private sealed class Witness
    {
        private readonly string _nonce;
        private readonly long _birth;
        private readonly StreamWriter _journal;
        private int _sequence;

        internal Witness()
        {
            string directory = Environment.GetEnvironmentVariable("NCD043_FAULT_DIR")!;
            _nonce = Guid.ParseExact(Environment.GetEnvironmentVariable("NCD043_FAULT_NONCE")!, "N").ToString("N");
            _birth = Process.GetCurrentProcess().StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks;
            string name = FormattableString.Invariant($"{_nonce}.{Environment.ProcessId}.{_birth}.jsonl");
            var file = new FileStream(Path.Combine(directory, name), FileMode.CreateNew, FileAccess.Write, FileShare.Read);
            _journal = new StreamWriter(file) { AutoFlush = true };
        }

        internal void Write(string phase, bool? value = null, bool standardError = false)
        {
            string boolean = value is true ? "true" : value is false ? "false" : "null";
            _journal.WriteLine(FormattableString.Invariant($$"""{"nonce":"{{_nonce}}","sequence":{{++_sequence}},"pid":{{Environment.ProcessId}},"birthUnixTicks":{{_birth}},"phase":"{{phase}}","value":{{boolean}}}"""));
            var output = standardError ? Console.Error : Console.Out;
            output.WriteLine(FormattableString.Invariant($"NCD043:{_nonce}:{Environment.ProcessId}:{_birth}:{phase}"));
        }
    }
}
