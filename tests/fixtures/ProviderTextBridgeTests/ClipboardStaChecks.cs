using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Runtime.Loader;
using System.Text.Json.Nodes;

internal static class ClipboardStaChecks
{
    internal static void Run(string path)
    {
        var bridge = AssemblyLoadContext.Default.LoadFromAssemblyPath(Path.GetFullPath(path));
        var type = bridge.GetType("FlaUIBridge.Commands.ClipboardCommands", throwOnError: true)!;
        var retry = type.GetMethod("RunStaWithRetry", BindingFlags.NonPublic | BindingFlags.Static)!.CreateDelegate<Func<Func<JsonObject>, JsonObject>>();
        var original = new IOException("controlled non-COM failure after synthetic side effect");
        var calls = 0;
        try { retry(() => { ++calls; throw original; }); throw new InvalidOperationException("lost original exception"); }
        catch (IOException error) when (ReferenceEquals(error, original) && calls == 1) { }
        Console.WriteLine("PASS clipboard STA propagated the original non-busy error with one synthetic write");
        calls = 0;
        var busy = retry(() => { ++calls; throw new COMException("synthetic busy", unchecked((int)0x800401D0)); });
        if (calls != 3 || (string?)busy["reason"] != "clipboard busy" || (bool?)busy["success"] != false) throw new InvalidOperationException("busy retry mismatch");
        calls = 0;
        var ok = retry(() => ++calls < 3 ? throw new COMException("synthetic busy", unchecked((int)0x800401D0)) : new JsonObject { ["sta"] = Thread.CurrentThread.GetApartmentState() == ApartmentState.STA });
        if (calls != 3 || (bool?)ok["sta"] != true) throw new InvalidOperationException("final STA attempt not delivered");
        Console.WriteLine("PASS clipboard STA retries only a busy clipboard and keeps the third attempt");
        var write = type.GetMethod("PublishOwnedText", BindingFlags.NonPublic | BindingFlags.Static)!
            .CreateDelegate<Func<int, Action, Action, JsonObject>>();
        var retries = 0;
        var publications = 0;
        var flushes = 0;
        var locked = new COMException("synthetic clipboard busy", unchecked((int)0x800401D0));
        try
        {
            write(5, () => { if (++retries == 1) throw locked; ++publications; }, () => { ++flushes; throw locked; });
            throw new InvalidOperationException("unknown flush acknowledged a definitive effect");
        }
        catch (COMException error) when (ReferenceEquals(error, locked) && retries == 2 && publications == 1 && flushes == 1) { }
        var stillBusy = write(5, () => throw locked, () => throw new InvalidOperationException("unpublished text flushed"));
        if ((bool?)stillBusy["written"] != false || (string?)stillBusy["reason"] != "clipboard busy")
            throw new InvalidOperationException("pre-publication refusal was lost");
        Console.WriteLine("PASS clipboard publication is never retried after a flush failure");
    }
}
