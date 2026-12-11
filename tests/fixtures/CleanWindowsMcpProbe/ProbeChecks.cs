using System.Diagnostics;
using System.Globalization;
using System.Text;
using System.Text.Json;
using ModelContextProtocol.Protocol;

namespace CleanWindowsMcpProbe;

internal static class ProbeChecks
{
    private static readonly Dictionary<string, string> TestReceiverEnvironment = new()
    {
        ["NATIVE_DISCOVERY_ORACLE_DIR"] = "direct-oracle",
        ["NATIVE_DISCOVERY_PATTERNS"] = "1",
    };
    internal static async Task<int> RunAsync()
    {
        var response = new CallToolResult
        {
            IsError = false,
            Content = [new TextContentBlock
            {
                Text = """{"error":"DEBUG_SESSION_NOT_FOUND","state":"idle","next_actions":["start_debug","attach_debug","get_progress"],"message":"Error: DEBUG_SESSION_NOT_FOUND"}""",
            }],
        };
        try
        {
            _ = InstalledSession.RequireEnvelope(response, "start_debug");
            throw new InvalidDataException("Legacy refusal was accepted as success.");
        }
        catch (LegacyRefusal error)
        {
            Probe.Require(error is { Tool: "start_debug", Code: "DEBUG_SESSION_NOT_FOUND", State: "idle" },
                "Legacy refusal lost the original code or state.");
        }
        Console.WriteLine("Legacy refusal preserved with outer IsError=false.");
        response.Content = [new TextContentBlock { Text = """{"state":"running","data":{"success":true}}""" }];
        Probe.Require(InstalledSession.RequireEnvelope(response, "start_debug").GetProperty("data").GetProperty("success").GetBoolean(),
            "Ordinary successful start was refused.");

        var scratch = Directory.CreateTempSubdirectory("ncd051-headless-");
        try
        {
            var evidence = new Evidence(scratch.FullName);
            using var current = Process.GetCurrentProcess();
            var client = ProcessIdentity.Read(current);
            evidence.Json("ordinary-retirement.json", new { status = "retired", clientPid = client.Pid + 1 });
            await DirectStock.CompareAsync(new StagedPayload("", "", "", "", "", [], []), scratch.FullName, evidence, client);
            using var receipt = JsonDocument.Parse(File.ReadAllBytes(evidence.PathFor("direct-comparison.json")));
            Probe.Require(receipt.RootElement.GetProperty("outcome").GetString() == "not-run" &&
                !File.Exists(evidence.PathFor("direct-dap-to-stock.bin")), "A different client's retirement authorized direct stock.");
        }
        finally { scratch.Delete(recursive: true); }
        Console.WriteLine("Wrong-client witness does not open the direct arm.");

        using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(12));
        foreach (var role in new[] { "dap-ok", "dap-eof", "dap-partial-header", "dap-partial-payload" })
        {
            using var adapter = StartChild(role);
            using var capture = new MemoryStream();
            var stdout = new RecordedPipe(adapter.StandardOutput.BaseStream, capture);
            using var dap = new StockFrames(adapter.StandardInput.BaseStream, stdout, deadline.Token);
            await dap.InitializeAsync(deadline.Token);
            try
            {
                await dap.LaunchAsync("fixture.exe", TestReceiverEnvironment, deadline.Token);
                Probe.Require(role == "dap-ok", "An EOF before configuration reply passed the launch check.");
            }
            catch (EndOfStreamException) when (role != "dap-ok")
            {
                Probe.Require(stdout.Eof.IsCompletedSuccessfully && dap.ConfigurationWritten &&
                    dap.ReplySuccesses()["configurationDone"] is null, "EOF promoted an incomplete configuration reply.");
            }
            await dap.Completion.WaitAsync(deadline.Token);
            await adapter.WaitForExitAsync(deadline.Token);
            Probe.Require(adapter.ExitCode == 0, "The headless adapter did not observe the required request sequence.");
        }
        Console.WriteLine("DAP request order, out-of-order replies, and startup EOF with and without a partial frame observed on real pipes.");
        await CheckReceiverStartupAsync(deadline.Token);
        if (OperatingSystem.IsWindows())
        {
            await CheckObservedReceiverExitAsync(deadline.Token);
            await CheckWindowsJobAsync(deadline.Token);
            await CheckStockFirstAsync();
        }
        return 0;
    }

    private static async Task CheckReceiverStartupAsync(CancellationToken token)
    {
        var scratch = Directory.CreateTempSubdirectory("ncd051-direct-ready-");
        try
        {
            var receiver = new Receiver(scratch.FullName, new Evidence(scratch.FullName));
            foreach (var role in new[] { "dap-target-exit", "dap-target-eof", "dap-target-pending" })
            {
                using var adapter = StartChild(role);
                using var dap = new StockFrames(adapter.StandardInput.BaseStream, adapter.StandardOutput.BaseStream, token);
                await dap.InitializeAsync(token);
                await dap.LaunchAsync("fixture.exe", TestReceiverEnvironment, token);
                using var readyDeadline = CancellationTokenSource.CreateLinkedTokenSource(token);
                if (role == "dap-target-pending") readyDeadline.CancelAfter(200);
                try
                {
                    var ready = await DirectStock.WaitForReadyAsync(receiver, dap, readyDeadline.Token);
                    Probe.Require(role == "dap-target-exit" && ready.Observation is null &&
                        ready.TargetExit is { Pid: 4528, ExitCode: 2 } && !adapter.HasExited && !dap.Completion.IsCompleted,
                        "An accepted launch did not distinguish early target exit from adapter EOF.");
                }
                catch (EndOfStreamException) when (role == "dap-target-eof") { }
                catch (OperationCanceledException) when (role == "dap-target-pending" && !token.IsCancellationRequested) { }
                finally { adapter.StandardInput.Close(); await adapter.WaitForExitAsync(token); }
                Probe.Require(adapter.ExitCode == 0, "The headless target-exit adapter did not retire naturally.");
            }
        }
        finally { scratch.Delete(recursive: true); }
        Console.WriteLine("Accepted target exit, adapter EOF and pending readiness distinguished on real pipes.");
    }

    private static async Task CheckStockFirstAsync()
    {
        var scratch = Directory.CreateTempSubdirectory("ncd051-stock-first-");
        try
        {
            var media = scratch.CreateSubdirectory("media");
            foreach (var (folder, file) in new[] { ("stock", Payload.StockName), ("fixture", Payload.FixtureName) })
                File.WriteAllText(Path.Combine(media.CreateSubdirectory(folder).FullName, file), "not an executable");
            var archive = Path.Combine(media.FullName, "candidate.zip");
            using (var zip = System.IO.Compression.ZipFile.Open(archive, System.IO.Compression.ZipArchiveMode.Create))
                foreach (var file in new[] { Payload.HostName, "coreclr.dll", "bridge/FlaUIBridge.exe" })
                    using (var entry = zip.CreateEntry(file).Open()) entry.WriteByte(1);
            File.WriteAllText(Path.Combine(media.FullName, "candidate.sha256"),
                Convert.ToHexString(System.Security.Cryptography.SHA256.HashData(File.ReadAllBytes(archive))).ToLowerInvariant() + "\n");

            foreach (var loose in new[] { false, true })
            {
                if (loose)
                    foreach (var extension in new[] { ".dll", ".runtimeconfig.json" })
                        File.WriteAllText(Path.Combine(media.FullName, "fixture", Path.ChangeExtension(Payload.FixtureName, extension)),
                            "loose fixture sidecar");
                foreach (var stockFirst in new[] { true, false })
                {
                    var arm = scratch.CreateSubdirectory($"loose-{loose}-direct-{stockFirst}");
                    var evidence = Path.Combine(arm.FullName, "evidence");
                    string[] args = [media.FullName, Path.Combine(arm.FullName, "workspace"), evidence];
                    var exit = await Probe.Main(stockFirst ? [.. args, "--stock-first"] : args);
                    var error = File.ReadAllText(Path.Combine(evidence, "failure.json"));
                    var expected = stockFirst ? Payload.StockName : loose ? "Publish the fixture as a self-contained single file" : Payload.HostName;
                    Probe.Require(exit == 1 && error.Contains(expected, StringComparison.Ordinal),
                        "The selected route did not enforce its fixture packing admission.");
                    Probe.Require(File.Exists(Path.Combine(evidence, "direct-dap-to-stock.bin")) == stockFirst &&
                        !File.Exists(Path.Combine(evidence, "peer-process.json")), "The stock-first choice did not enter direct stdio first.");
                }
            }
        }
        finally { scratch.Delete(recursive: true); }
        Console.WriteLine("Stock-first and ordinary select different first executable launches. Neither invalid image produced a peer.");
    }

    private static async Task CheckObservedReceiverExitAsync(CancellationToken token)
    {
        using var launcher = StartChild("observed-exit");
        using var observed = ProcessIdentity.OpenObservedReceiver(launcher.Id);
        var identity = ProcessIdentity.Read(observed);
        launcher.StandardInput.Close();
        await launcher.WaitForExitAsync(token);
        launcher.Dispose();
        await observed.WaitForExitAsync(token);
        Probe.Require(observed.Id == identity.Pid && observed.ExitCode == 37,
            "The observer lost the exit code of the original receiver.");
        Console.WriteLine("The observation preserved the original receiver's nonzero exit after its launching handle closed.");
    }

    private static async Task CheckWindowsJobAsync(CancellationToken token)
    {
        using var job = OwnedStockJob.Create();
        using (var natural = StartChild("natural"))
        {
            job.Assign(natural);
            natural.StandardInput.Close();
            await DirectStock.WaitForRetirementAsync(natural, job, token);
            Probe.Require(natural.ExitCode == 0 && job.ActiveProcesses == 0, "Natural EOF did not retire the job.");
        }
        using var root = StartChild("tree");
        job.Assign(root);
        await root.StandardInput.WriteLineAsync("spawn".AsMemory(), token);
        var childPid = int.Parse((await root.StandardOutput.ReadLineAsync(token))!, CultureInfo.InvariantCulture);
        using var descendant = Process.GetProcessById(childPid);
        _ = descendant.SafeHandle;
        Probe.Require(job.Contains(descendant), "The later descendant was not contained by the original job.");
        root.StandardInput.Close();
        await root.WaitForExitAsync(token);
        using var premature = CancellationTokenSource.CreateLinkedTokenSource(token);
        premature.CancelAfter(100);
        try
        {
            await DirectStock.WaitForRetirementAsync(root, job, premature.Token);
            throw new InvalidDataException("Root exit alone was treated as descendant retirement.");
        }
        catch (OperationCanceledException) when (!token.IsCancellationRequested) { }
        job.Terminate();
        await DirectStock.WaitForRetirementAsync(root, job, token);
        await descendant.WaitForExitAsync(token);
        Probe.Require(root.ExitCode == 0 && descendant.ExitCode == 0xDEAD && job.ActiveProcesses == 0,
            "Forced cleanup did not retire exactly the still-owned descendant.");
        Console.WriteLine("Windows job proved natural EOF, surviving descendant after root exit, and confirmed forced descendant retirement.");
    }

    private static Process StartChild(string role)
    {
        var executable = Environment.ProcessPath!;
        string[] arguments = Path.GetFileNameWithoutExtension(executable) == "dotnet"
            ? [typeof(Probe).Assembly.Location, "--self-test-child", role] : ["--self-test-child", role];
        return Process.Start(new ClientSettings(executable, arguments, new()).StartInfo(Environment.CurrentDirectory))!;
    }

    internal static async Task<int> ChildAsync(string role)
    {
        if (role == "natural") return await Console.In.ReadLineAsync() is null ? 0 : 1;
        if (role == "observed-exit") return await Console.In.ReadLineAsync() is null ? 37 : 1;
        if (role == "hold") { await Task.Delay(TimeSpan.FromSeconds(20)); return 19; }
        if (role == "tree")
        {
            if (await Console.In.ReadLineAsync() != "spawn") return 1;
            using var descendant = StartChild("hold");
            Console.WriteLine(descendant.Id);
            return await Console.In.ReadLineAsync() is null ? 0 : 1;
        }
        if (role is not ("dap-ok" or "dap-eof" or "dap-partial-header" or "dap-partial-payload" or
            "dap-target-exit" or "dap-target-eof" or "dap-target-pending")) return 1;
        using var input = Console.OpenStandardInput();
        using var output = Console.OpenStandardOutput();
        using var initialize = ReadRequest(input, "initialize", 1);
        WriteReply(output, """{"type":"response","request_seq":1,"command":"initialize","success":true,"body":{"supportsConfigurationDoneRequest":true}}""");
        WriteReply(output, """{"type":"event","event":"initialized"}""");
        using var launch = ReadRequest(input, "launch", 2);
        var args = launch.RootElement.GetProperty("arguments");
        Probe.Require(args.GetProperty("program").GetString() == "fixture.exe" &&
            args.GetProperty("env").GetProperty("NATIVE_DISCOVERY_ORACLE_DIR").GetString() == "direct-oracle" &&
            !args.GetProperty("stopAtEntry").GetBoolean(), "Direct launch options did not reach the adapter.");
        using var configuration = ReadRequest(input, "configurationDone", 3);
        if (role == "dap-eof") return 0;
        if (role == "dap-partial-header")
        {
            output.Write("Content-Len"u8);
            return 0;
        }
        if (role == "dap-partial-payload")
        {
            output.Write("Content-Length: 120\r\n\r\n{\"type\":\"response\",\"request_seq\":3"u8);
            return 0;
        }
        WriteReply(output, """{"type":"response","request_seq":3,"command":"configurationDone","success":true}""");
        WriteReply(output, """{"type":"response","request_seq":2,"command":"launch","success":true}""");
        if (role is "dap-target-exit" or "dap-target-pending")
        {
            WriteReply(output, """{"type":"event","event":"process","body":{"name":"fixture.exe","systemProcessId":4528,"isLocalProcess":true,"startMethod":"launch"}}""");
            if (role == "dap-target-exit")
                WriteReply(output, """{"type":"event","event":"exited","body":{"exitCode":2}}""");
            return input.ReadByte() == -1 ? 0 : 1;
        }
        return 0;
    }

    private static JsonDocument ReadRequest(Stream input, string command, int id)
    {
        var header = new StringBuilder();
        while (!header.ToString().EndsWith("\r\n\r\n", StringComparison.Ordinal))
        {
            var value = input.ReadByte();
            if (value < 0) throw new EndOfStreamException();
            header.Append((char)value);
        }
        var count = int.Parse(header.ToString().Split(':')[1], CultureInfo.InvariantCulture);
        var payload = new byte[count];
        input.ReadExactly(payload);
        var request = JsonDocument.Parse(payload);
        Probe.Require(request.RootElement.GetProperty("command").GetString() == command &&
            request.RootElement.GetProperty("seq").GetInt32() == id, $"Expected {command} request {id}.");
        return request;
    }

    private static void WriteReply(Stream output, string reply)
    {
        var payload = Encoding.UTF8.GetBytes(reply);
        output.Write(Encoding.ASCII.GetBytes(FormattableString.Invariant($"Content-Length: {payload.Length}\r\n\r\n")));
        output.Write(payload);
        output.Flush();
    }
}
