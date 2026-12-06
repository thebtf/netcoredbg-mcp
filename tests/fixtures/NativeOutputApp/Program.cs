using System.Diagnostics;
using System.Text;

var directory = Environment.GetEnvironmentVariable("NCD042_OUTPUT_DIR");
if (directory is null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory)
    || !Guid.TryParseExact(Environment.GetEnvironmentVariable("NCD042_OUTPUT_NONCE"), "N", out var nonce))
    return 2;

var prefix = Path.Combine(directory, nonce.ToString("N"));
using var self = Process.GetCurrentProcess();
using (var receipt = new StreamWriter(new FileStream(prefix + ".identity", FileMode.CreateNew)))
    receipt.WriteLine(FormattableString.Invariant($"{self.Id} {self.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks}"));

Console.OutputEncoding = Encoding.UTF8;
Console.WriteLine("NCD042 before [β]");
Console.Error.WriteLine("NCD042 before stderr");
Console.WriteLine("NCD042 before barrier");
if (!Released("after")) return 3;
Console.Error.WriteLine("NCD042 after [β]");
Console.WriteLine("NCD042 before [β]");
for (var index = 1; index <= 52; index++)
    Console.WriteLine(FormattableString.Invariant($"NCD042 sample-{index:D2} Σ"));
if (Environment.GetEnvironmentVariable("NCD042_SMOKE_ORACLE") == "1")
    Console.WriteLine($"source=oracle reason=ready marker={nonce:N}");
Console.Error.WriteLine("NCD042 final stderr");
Console.WriteLine("NCD042 after barrier");
return Released("exit") ? 0 : 3;

bool Released(string phase)
{
    var started = Stopwatch.GetTimestamp();
    while (Stopwatch.GetElapsedTime(started) < TimeSpan.FromSeconds(45))
    {
        if (File.Exists(prefix + "." + phase)) return true;
        Thread.Sleep(20);
    }
    return false;
}
