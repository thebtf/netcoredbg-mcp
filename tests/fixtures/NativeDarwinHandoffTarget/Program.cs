using System.Diagnostics;
using System.Text.Json;

if (args.Length != 2 || !Guid.TryParseExact(args[1], "N", out var nonce) || !Directory.Exists(args[0]))
    throw new ArgumentException("Expected an existing private oracle directory and a nonce.");

var directory = args[0];
using var process = Process.GetCurrentProcess();
var startedUnixMs = new DateTimeOffset(process.StartTime).ToUnixTimeMilliseconds();
var lifetime = Stopwatch.StartNew();
var sequence = 1;
while (lifetime.Elapsed < TimeSpan.FromMinutes(2))
{
    if (File.Exists(Path.Combine(directory, "finish")))
    {
        Publish("finished.json", new { nonce = nonce.ToString("N"), pid = process.Id, startedUnixMs });
        return 0;
    }
    if (File.Exists(Path.Combine(directory, $"sample-{sequence}.request")))
    {
        Publish($"sample-{sequence}.json", new { nonce = nonce.ToString("N"), pid = process.Id, startedUnixMs, sequence, debuggerAttached = Debugger.IsAttached });
        sequence++;
    }
    Thread.Sleep(25);
}
return 2;

void Publish(string name, object receipt)
{
    var path = Path.Combine(directory, name);
    File.WriteAllText(path + ".tmp", JsonSerializer.Serialize(receipt));
    File.Move(path + ".tmp", path);
}
