using System.Diagnostics;
using System.Text;
using System.Text.Json;

var directory = Environment.GetEnvironmentVariable("NCD042_OUTPUT_DIR");
if (directory is null || !Path.IsPathFullyQualified(directory) || !Directory.Exists(directory)
    || !Guid.TryParseExact(Environment.GetEnvironmentVariable("NCD042_OUTPUT_NONCE"), "N", out var nonce))
    return 2;

var prefix = Path.Combine(directory, nonce.ToString("N"));
using var self = Process.GetCurrentProcess();
using (var receipt = new StreamWriter(new FileStream(prefix + ".identity", FileMode.CreateNew)))
    receipt.WriteLine(FormattableString.Invariant($"{self.Id} {self.StartTime.ToUniversalTime().Ticks - DateTime.UnixEpoch.Ticks}"));

if (Environment.GetEnvironmentVariable("NCD044_PUBLISH_LAUNCH_DIAGNOSTIC") == "1")
{
    var advertisedDirectory = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_APP_DIAGNOSTICS_DIR");
    var advertisedPath = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_APP_DIAGNOSTICS_PATH");
    var schema = Environment.GetEnvironmentVariable("NETCOREDBG_MCP_APP_DIAGNOSTICS_SCHEMA");
    if (advertisedDirectory is null || advertisedPath is null || schema != "netcoredbg.runtime_smoke.diagnostics.v1") return 4;
    var stage = Path.Combine(advertisedDirectory, "live-report.stage");
    File.WriteAllText(stage, JsonSerializer.Serialize(new
    {
        schema, app = new { name = "NativeOutputApp", process_id = self.Id }, status = "PASS",
        observations = new[] { new { kind = "app.snapshot", status = "PASS", value = new
        {
            marker = Guid.NewGuid().ToString("N"), advertisedDirectory, advertisedPath, launchNonce = nonce.ToString("N"),
        } } },
    }));
    File.Move(stage, Path.Combine(advertisedDirectory, "live-report.json"));
}

var diagnosticPath = Environment.GetEnvironmentVariable("NCD044_DIAGNOSTIC_FILE");
if (diagnosticPath is not null) WriteDiagnostic(ready: false, self.Id);

Console.OutputEncoding = Encoding.UTF8;
Console.WriteLine("NCD042 before [β]");
Console.Error.WriteLine("NCD042 before stderr");
Console.WriteLine("NCD042 before barrier");
if (!Released("after")) return 3;
Console.Error.WriteLine("NCD042 after [β]");
Console.WriteLine("NCD042 before [β]");
var sampleCount = Environment.GetEnvironmentVariable("NCD045_CURSOR_CONTROL") == "1" ? 2 : 52;
for (var index = 1; index <= sampleCount; index++)
    Console.WriteLine(FormattableString.Invariant($"NCD042 sample-{index:D2} Σ"));
if (Environment.GetEnvironmentVariable("NCD042_SMOKE_ORACLE") == "1")
    Console.WriteLine($"source=oracle reason=ready marker={nonce:N}");
Console.Error.WriteLine("NCD042 final stderr");
Console.WriteLine("NCD042 after barrier");
if (diagnosticPath is not null)
{
    if (!Released("diagnostic-ready")) return 3;
    WriteDiagnostic(ready: true, self.Id);
    File.WriteAllText(prefix + ".diagnostic-ready-published", string.Empty);
    if (!Released("diagnostic-mismatch")) return 3;
    WriteDiagnostic(ready: true, self.Id + 1);
    File.WriteAllText(prefix + ".diagnostic-mismatch-published", string.Empty);
}
return Released("exit") ? 0 : 3;

void WriteDiagnostic(bool ready, int pid)
{
    var stage = diagnosticPath + ".stage";
    File.WriteAllText(stage, JsonSerializer.Serialize(new
    {
        schema = "netcoredbg.runtime_smoke.diagnostics.v1",
        app = new { name = "NativeOutputApp", process_id = pid },
        status = "PASS",
        observations = new[] { new { kind = "app.snapshot", status = "PASS", value = new { ready, marker = Guid.NewGuid().ToString("N") } } },
    }));
    var started = Stopwatch.GetTimestamp();
    try
    {
        File.Move(stage, diagnosticPath!, overwrite: true);
    }
    catch (Exception error) when (OperatingSystem.IsWindows() && IsMoveContention(error) && File.Exists(stage))
    {
        if (ready && pid == self.Id)
            File.WriteAllText(prefix + ".diagnostic-ready-contended", FormattableString.Invariant($"{error.HResult & 0xFFFF}"));

        var timeout = TimeSpan.FromSeconds(2);
        var retryDelay = TimeSpan.FromMilliseconds(20);
        while (true)
        {
            var remaining = timeout - Stopwatch.GetElapsedTime(started);
            if (remaining <= TimeSpan.Zero) break;
            Thread.Sleep(remaining < retryDelay ? remaining : retryDelay);
            if (!File.Exists(stage) || Stopwatch.GetElapsedTime(started) >= timeout) break;

            try
            {
                File.Move(stage, diagnosticPath!, overwrite: true);
                return;
            }
            catch (Exception retryError) when (IsMoveContention(retryError))
            {
                continue;
            }
        }
        throw;
    }
}

static bool IsMoveContention(Exception error) =>
    error is IOException or UnauthorizedAccessException
    && (error.HResult == unchecked((int)0x80070005) || error.HResult == unchecked((int)0x80070020));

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
