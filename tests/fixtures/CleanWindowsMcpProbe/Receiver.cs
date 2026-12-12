using System.Diagnostics;
using System.Globalization;
using System.Text.Json;
using System.Text.Json.Nodes;

namespace CleanWindowsMcpProbe;

internal sealed record ProcessIdentity(int Pid, int SessionId, string ImagePath, string StartTicks)
{
    internal static Process OpenObservedReceiver(int pid)
    {
        var process = Process.GetProcessById(pid);
        try
        {
            _ = process.SafeHandle;
            return process;
        }
        catch
        {
            process.Dispose();
            throw;
        }
    }

    internal static ProcessIdentity Read(Process process) => new(process.Id, process.SessionId,
        process.MainModule?.FileName ?? throw new InvalidDataException("Process image is unavailable."),
        process.StartTime.ToUniversalTime().Ticks.ToString(CultureInfo.InvariantCulture));
}

internal sealed class Receiver(string oracle, Evidence evidence, string prefix = "")
{
    private readonly string _snapshot = Path.Combine(oracle, "observation.json");
    private int _seq;

    internal async Task<Observation> WaitAsync(string name, CancellationToken cancellationToken) =>
        (await WaitUntilAsync(name, null, cancellationToken))!;

    internal async Task<Observation?> WaitUntilAsync(string name, Task? terminal, CancellationToken cancellationToken)
    {
        while (true)
        {
            if (ReadOriginal() is { } original)
            {
                using var document = JsonDocument.Parse(original);
                var root = document.RootElement;
                var observedSeq = root.GetProperty("seq").GetInt32();
                if (observedSeq >= _seq)
                {
                    evidence.Bytes(name, original);
                    Probe.Require(observedSeq == _seq && root.GetProperty("schemaVersion").GetInt32() == 1 &&
                        root.GetProperty("rejections").GetArrayLength() == 0, "Receiver sequence or schema is invalid.");
                    return new Observation(root.Clone());
                }
            }
            if (terminal?.IsCompleted == true)
                return null;
            var delay = Task.Delay(80, cancellationToken);
            if (terminal is null) await delay;
            else await Task.WhenAny(delay, terminal).WaitAsync(cancellationToken);
        }
    }

    internal void Send(string action)
    {
        var staging = Path.Combine(oracle, "command.tmp");
        var command = JsonSerializer.SerializeToUtf8Bytes(new { seq = ++_seq, action });
        evidence.Bytes($"{prefix}receiver-command-{_seq}.json", command);
        File.WriteAllBytes(staging, command);
        File.Move(staging, Path.Combine(oracle, "command.json"), overwrite: true);
    }

    internal void RetainLast()
    {
        if (ReadOriginal() is { } original) evidence.Bytes("receiver-last.json", original);
    }

    private byte[]? ReadOriginal()
    {
        try
        {
            using var source = new FileStream(_snapshot, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete);
            using var original = new MemoryStream();
            source.CopyTo(original);
            return original.ToArray();
        }
        catch (IOException) { return null; }
    }
}

internal sealed record Observation(JsonElement Raw)
{
    private JsonElement Controls => Raw.GetProperty("patternControls");
    internal int Pid => Raw.GetProperty("pid").GetInt32();

    internal void RequireIdentity(ProcessIdentity fixture) => Probe.Require(Pid == fixture.Pid &&
        Raw.GetProperty("processStartTicks").GetString() == fixture.StartTicks, "Receiver process lifetime changed.");

    internal long LiveWindow()
    {
        var windows = Raw.GetProperty("windows");
        Probe.Require(Raw.GetProperty("phase").GetString() == "main" &&
            Raw.GetProperty("exitRequested").ValueKind == JsonValueKind.False && windows.GetArrayLength() == 1,
            "Receiver did not publish one live main window.");
        var window = windows[0];
        Probe.Require(window.GetProperty("role").GetString() == "main" &&
            window.GetProperty("title").GetString() == "Discovery Main" &&
            window.GetProperty("identityKind").GetString() == "hwnd" && window.GetProperty("visible").GetBoolean() &&
            window.GetProperty("root").GetProperty("automationId").GetString() == "ScopedRoot" &&
            long.TryParse(window.GetProperty("handle").GetString(), NumberStyles.None, CultureInfo.InvariantCulture, out _),
            "Receiver did not identify the expected visible WPF window.");
        return long.Parse(window.GetProperty("handle").GetString()!, CultureInfo.InvariantCulture);
    }

    internal void RequireFresh() => Probe.Require(Controls.GetProperty("invokeCount").GetInt32() == 0 &&
        Controls.GetProperty("buttonPointerCount").GetInt32() == 0 && Controls.GetProperty("replacementInvokeCount").GetInt32() == 0,
        "The original WPF button was already used.");

    internal void RequireOneInvoke(Observation before)
    {
        var expected = JsonNode.Parse(before.Controls.GetRawText())!.AsObject();
        expected["invokeCount"] = 1;
        Probe.Require(JsonNode.DeepEquals(JsonNode.Parse(Controls.GetRawText()), expected),
            "The original WPF button did not record exactly one Invoke with all other controls unchanged.");
    }

    internal void RequireExit(Observation after)
    {
        Probe.Require(Raw.GetProperty("phase").GetString() == "exited" && Raw.GetProperty("exitRequested").GetBoolean() &&
            Raw.GetProperty("cleanup").GetString() == "closed-all" && Raw.GetProperty("windows").GetArrayLength() == 0 &&
            JsonNode.DeepEquals(JsonNode.Parse(Controls.GetRawText()), JsonNode.Parse(after.Controls.GetRawText())) &&
            (!after.Raw.TryGetProperty("smokeControls", out var smoke) ||
             JsonNode.DeepEquals(JsonNode.Parse(Raw.GetProperty("smokeControls").GetRawText()), JsonNode.Parse(smoke.GetRawText()))),
            "Receiver did not close voluntarily with the same final effect.");
    }
}
