using System.Diagnostics;
using System.Text.Json;
using ModelContextProtocol.Client;
using ModelContextProtocol.Protocol;

namespace CleanWindowsMcpProbe;

internal sealed record ClientSettings(string Command, string[] Args, Dictionary<string, string> Environment)
{
    internal ProcessStartInfo StartInfo(string workspace)
    {
        var info = new ProcessStartInfo(Command)
        {
            WorkingDirectory = workspace,
            UseShellExecute = false,
            CreateNoWindow = true,
            RedirectStandardInput = true,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };
        foreach (var arg in Args) info.ArgumentList.Add(arg);
        foreach (var (key, value) in Environment) info.Environment[key] = value;
        return info;
    }
}

internal sealed class LegacyRefusal(string tool, string? code, string? state)
    : Exception($"The MCP peer refused {tool}: {code} (state: {state}).")
{
    internal string Tool { get; } = tool;
    internal string? Code { get; } = code;
    internal string? State { get; } = state;
}

internal sealed class InstalledSession(ClientSettings settings, StagedPayload staged, string workspace, Evidence evidence, ProcessIdentity consumer)
{
    private const string Protocol = "2025-11-25";
    private const string Button = "PatternInvoke";
    private static readonly TimeSpan CleanupLimit = TimeSpan.FromSeconds(15);

    internal static async Task<ClientSettings> SetupAsync(StagedPayload staged, string workspace, Evidence evidence)
    {
        var setup = new ClientSettings(staged.Host, ["--legacy-compat", "--setup"], staged.AdapterEnvironment());
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(45));
        using var process = Launch(setup, workspace);
        int? code = null;
        try
        {
            process.StandardInput.Close();
            code = await CaptureSetupAsync(process, evidence, timeout.Token);
        }
        finally
        {
            evidence.Json("setup-process.json", new { pid = process.Id, imagePath = staged.Host, exitCode = code });
        }
        Probe.Require(code == 0, "The staged apphost's public setup failed.");

        using var config = JsonDocument.Parse(File.ReadAllBytes(evidence.PathFor("setup.stdout.json")));
        var entry = config.RootElement.GetProperty("mcpServers").GetProperty("netcoredbg");
        var command = entry.GetProperty("command").GetString();
        var args = entry.GetProperty("args").Deserialize<string[]>();
        var env = entry.GetProperty("env").Deserialize<Dictionary<string, string>>();
        Probe.Require(command is not null && Probe.SamePath(command, staged.Host) &&
            args is ["--legacy-compat", "--project-from-cwd"] && env?.Count == 2 &&
            env.TryGetValue("NETCOREDBG_PATH", out var stock) && Probe.SamePath(stock, staged.Stock) &&
            env.TryGetValue("FLAUI_BRIDGE_PATH", out var bridge) && Probe.SamePath(bridge, staged.Bridge),
            "Public setup did not emit the standalone MCP apphost, stock debugger, and staged bridge configuration.");
        return new ClientSettings(command!, args!, env!);
    }

    internal async Task RunAsync(bool productJourney)
    {
        using var deadline = new CancellationTokenSource(TimeSpan.FromMinutes(3));
        var token = deadline.Token;
        var receiver = new Receiver(staged.Oracle, evidence);
        var journey = productJourney ? new GuestProductJourney(workspace, staged, evidence) : null;
        await using var outbound = evidence.Create("stdio.client-to-server.jsonl");
        await using var inbound = evidence.Create("stdio.server-to-client.jsonl");
        await using var errorLog = evidence.Create("stdio.stderr.log");
        using var peerProcess = Launch(settings, workspace);
        using var stderrLifetime = new CancellationTokenSource();
        var stderr = peerProcess.StandardError.BaseStream.CopyToAsync(errorLog, stderrLifetime.Token);
        var requests = new RecordedPipe(peerProcess.StandardInput.BaseStream, outbound);
        var responses = new RecordedPipe(peerProcess.StandardOutput.BaseStream, inbound);
        McpClient? client = null;
        Process? fixtureProcess = null;
        GuestModuleObserver? modules = null;
        GuestAttachJourney? attach = null;
        bool eofSent = false;
        bool invokeAttempted = false;
        bool invokeReplyObserved = false;
        DateTime? launchStartedUtc = null;
        ProcessIdentity? peer = null;
        try
        {
            peer = ProcessIdentity.Read(peerProcess);
            evidence.Json("peer-process.json", peer);
            Probe.Require(peer.SessionId == consumer.SessionId && Probe.SamePath(peer.ImagePath, staged.Host),
                "The SDK pipes did not bind the installed apphost in the client's session.");
            var clientOptions = new McpClientOptions
            {
                ProtocolVersion = Protocol,
                ClientInfo = new Implementation { Name = "CleanWindowsMcpProbe", Version = "1.0.0" },
            };
            journey?.AdvertiseRoots(clientOptions);
            client = await McpClient.CreateAsync(new StreamClientTransport(requests, responses), clientOptions, cancellationToken: token);
            Probe.Require(client.NegotiatedProtocolVersion == Protocol, "The peer did not initialize with the requested MCP protocol.");
            var catalog = await client.ListToolsAsync(new ListToolsRequestParams(), token);
            var requiredTools = journey is null ? ["start_debug", "ui_invoke", "stop_debug"] : GuestProductJourney.Tools;
            Probe.Require(catalog.NextCursor is null && requiredTools.All(
                name => catalog.Tools.Count(tool => tool.Name == name) == 1), "The installed MCP catalog lacks the required tools.");
            if (journey is not null)
            {
                await journey.CheckRootsAsync(client, token);
                modules = new GuestModuleObserver(staged, evidence, consumer.SessionId);
                await modules.Armed.WaitAsync(token);
                using var current = Process.GetCurrentProcess();
                modules.Observe("client", current, consumer);
                modules.Observe("peer", peerProcess, peer);
            }

            launchStartedUtc = DateTime.UtcNow;
            var start = await client.CallToolAsync("start_debug", new Dictionary<string, object?>
            {
                ["program"] = staged.Fixture,
                ["cwd"] = Path.GetDirectoryName(staged.Fixture),
                ["pre_build"] = false,
                ["stop_at_entry"] = false,
                ["env"] = staged.ReceiverEnvironment(staged.Oracle),
            }, cancellationToken: token);
            var launchData = RequireEnvelope(start, "start_debug").GetProperty("data");
            Probe.Require(launchData.GetProperty("success").GetBoolean() &&
                Probe.SamePath(launchData.GetProperty("program").GetString()!, staged.Fixture),
                "The debugger did not acknowledge the owned fixture apphost.");

            var ready = await receiver.WaitAsync("receiver-ready.json", token);
            fixtureProcess = ProcessIdentity.OpenObservedReceiver(ready.Pid);
            var fixture = ProcessIdentity.Read(fixtureProcess);
            evidence.Json("fixture-process.json", fixture);
            ready.RequireIdentity(fixture);
            var handle = ready.LiveWindow();
            Probe.Require(fixture.SessionId == consumer.SessionId && Probe.SamePath(fixture.ImagePath, staged.Fixture) &&
                long.Parse(fixture.StartTicks, System.Globalization.CultureInfo.InvariantCulture) >= long.Parse(peer.StartTicks, System.Globalization.CultureInfo.InvariantCulture) &&
                handle > 0 && fixtureProcess.MainWindowHandle.ToInt64() == handle,
                "The original receiver HWND and staged fixture process did not bind the client's session.");
            modules?.Observe("fixture", fixtureProcess, fixture);

            receiver.Send("pattern-sample");
            var before = await receiver.WaitAsync("receiver-before.json", token);
            before.RequireIdentity(fixture);
            Probe.Require(before.LiveWindow() == handle, "The fixture window changed before Invoke.");
            before.RequireFresh();

            invokeAttempted = true;
            var invoke = await client.CallToolAsync("ui_invoke", new Dictionary<string, object?> { ["automation_id"] = Button }, cancellationToken: token);
            invokeReplyObserved = true;
            receiver.Send("pattern-sample");
            var after = await receiver.WaitAsync("receiver-after.json", token);
            after.RequireIdentity(fixture);
            Probe.Require(after.LiveWindow() == handle, "The fixture window changed after Invoke.");
            after.RequireOneInvoke(before);
            var invokeResult = RequireEnvelope(invoke, "ui_invoke").GetProperty("data");
            Probe.Require(invokeResult.GetProperty("invoked").GetBoolean() &&
                invokeResult.GetProperty("method").GetString() == "InvokePattern" &&
                invokeResult.GetProperty("automationId").GetString() == Button &&
                invokeResult.GetProperty("name").GetString() == "Pattern action" &&
                invokeResult.GetProperty("controlType").GetString() == "Button", "The MCP response did not identify the original PatternInvoke button.");

            if (journey is not null)
                after = await journey.CheckLiveAsync(client, fixtureProcess, receiver, handle, token);

            receiver.Send("exit");
            var exited = await receiver.WaitAsync("receiver-exit.json", token);
            exited.RequireIdentity(fixture);
            exited.RequireExit(after);
            await fixtureProcess.WaitForExitAsync(token);
            Probe.Require(fixtureProcess.ExitCode == 0, "The owned fixture did not exit naturally with code zero.");

            var stop = RequireEnvelope(await client.CallToolAsync("stop_debug", cancellationToken: token), "stop_debug");
            Probe.Require(stop.GetProperty("state").GetString() == "idle" && stop.GetProperty("data").GetProperty("success").GetBoolean(),
                "The public debugger did not confirm a clean stop.");
            if (journey is not null)
            {
                await journey.CheckIdleAsync(client, token);
                attach = new GuestAttachJourney(workspace, staged, evidence);
                await attach.RunAsync(client, consumer, modules!, token);
            }
            peerProcess.StandardInput.Close();
            eofSent = true;
            await Task.WhenAll(responses.Eof, peerProcess.WaitForExitAsync(token), stderr).WaitAsync(CleanupLimit, token);
            Probe.Require(peerProcess.ExitCode == 0, "The installed apphost did not exit naturally with code zero after EOF.");
            var completedClient = client;
            client = null;
            await completedClient.DisposeAsync().AsTask().WaitAsync(CleanupLimit, token);
            await outbound.FlushAsync(token);
            await inbound.FlushAsync(token);
            await errorLog.FlushAsync(token);
            evidence.Json("terminal.json", new
            {
                client = consumer, peer, fixture, receiverHwnd = handle,
                peerExitCode = peerProcess.ExitCode, fixtureExitCode = fixtureProcess.ExitCode,
                stdinClosed = eofSent, stdoutEof = responses.Eof.IsCompletedSuccessfully, forcedCleanup = false,
            });
        }
        catch (Exception failure)
        {
            var cleanupErrors = new List<string>();
            try
            {
                if (!eofSent)
                {
                    peerProcess.StandardInput.Close();
                    eofSent = true;
                }
            }
            catch (IOException error) { cleanupErrors.Add(error.ToString()); }

            using var cleanup = new CancellationTokenSource(CleanupLimit);
            var attachRetirement = attach?.RetireAfterFailureAsync(cleanup.Token);
            try { await Task.WhenAll(peerProcess.WaitForExitAsync(cleanup.Token), stderr.WaitAsync(cleanup.Token)); }
            catch (Exception error) { cleanupErrors.Add(error.ToString()); }
            stderrLifetime.Cancel();
            if (client is not null)
            {
                try { await client.DisposeAsync().AsTask().WaitAsync(cleanup.Token); }
                catch (Exception error) { cleanupErrors.Add(error.ToString()); }
            }
            if (attachRetirement is not null)
            {
                try { await attachRetirement; }
                catch (Exception error) { cleanupErrors.Add(error.ToString()); }
            }
            receiver.RetainLast();
            evidence.Json("failed-terminal.json", new
            {
                peerPid = peerProcess.Id, peerExited = peerProcess.HasExited,
                fixturePid = fixtureProcess?.Id, fixtureExited = fixtureProcess?.HasExited,
                stdinClosed = eofSent, stdoutEof = responses.Eof.IsCompletedSuccessfully, forcedCleanup = false,
                invokeAttempted, invokeReplyObserved, cleanupErrors,
            });
            if (failure is LegacyRefusal refusal && launchStartedUtc is { } started && peer is not null)
                evidence.Json("ordinary-launch-refusal.json", new
                {
                    refusal.Tool, refusal.Code, refusal.State, startedUtc = started, endedUtc = DateTime.UtcNow,
                    peer, client = consumer, staged.Stock, staged.Fixture,
                    peerExited = peerProcess.HasExited, peerExitCode = peerProcess.HasExited ? peerProcess.ExitCode : (int?)null,
                    stdinClosed = eofSent, stdoutEof = responses.Eof.IsCompletedSuccessfully,
                    invokeAttempted, cleanupErrors,
                });
            throw;
        }
        finally
        {
            attach?.Dispose();
            fixtureProcess?.Dispose();
            if (modules is not null) await modules.SaveAsync();
        }
    }

    private static Process Launch(ClientSettings config, string workspace) => Process.Start(config.StartInfo(workspace))
        ?? throw new InvalidOperationException("The staged apphost could not be started.");

    private static async Task<int> CaptureSetupAsync(Process process, Evidence evidence, CancellationToken token)
    {
        await using var log = evidence.Create("setup.stderr.log");
        await using var stdout = evidence.Create("setup.stdout.json");
        await Task.WhenAll(process.StandardOutput.BaseStream.CopyToAsync(stdout, token),
            process.StandardError.BaseStream.CopyToAsync(log, token), process.WaitForExitAsync(token));
        return process.ExitCode;
    }

    internal static JsonElement RequireEnvelope(CallToolResult response, string tool)
    {
        Probe.Require(response.Content is [TextContentBlock], $"The MCP peer did not return one {tool} result.");
        using var document = JsonDocument.Parse(((TextContentBlock)response.Content[0]).Text);
        var envelope = document.RootElement;
        if (envelope.TryGetProperty("error", out var error) && error.ValueKind != JsonValueKind.Null)
        {
            var state = envelope.TryGetProperty("state", out var value) ? value.GetString() : null;
            throw new LegacyRefusal(tool, error.GetString(), state);
        }
        Probe.Require(response.IsError != true, $"The MCP peer did not return a successful {tool} result.");
        return envelope.Clone();
    }
}
