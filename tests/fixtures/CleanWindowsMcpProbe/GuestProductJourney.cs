using System.Diagnostics;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol;
using ModelContextProtocol.Client;
using ModelContextProtocol.Protocol;

namespace CleanWindowsMcpProbe;

internal sealed class GuestProductJourney(string workspace, StagedPayload staged, Evidence evidence)
{
    internal static readonly string[] Tools = ["get_source_context", "start_debug", "get_threads", "get_debug_state",
        "ui_invoke", "runtime_smoke_run_plan", "runtime_smoke_evidence_bundle", "runtime_smoke_stop",
        "runtime_smoke_wait_for_result", "runtime_smoke_get_result", "runtime_smoke_tail_events", "stop_debug", "attach_debug"];
    private const string RunPlan = "runtime_smoke_run_plan";
    private const string WaitResult = "runtime_smoke_wait_for_result";
    private readonly TaskCompletionSource _heldRoots = new(TaskCreationOptions.RunContinuationsAsynchronously);
    private int _rootsCalls;

    internal void AdvertiseRoots(McpClientOptions options)
    {
#pragma warning disable MCP9005 // Exercise roots on the ordinary initialize-era SDK client.
        options.Capabilities = new ClientCapabilities { Roots = new RootsCapability() };
        options.Handlers = new McpClientHandlers { RootsHandler = async (_, token) =>
        {
            if (Interlocked.Increment(ref _rootsCalls) == 1)
            {
                _heldRoots.TrySetResult();
                await Task.Delay(Timeout.InfiniteTimeSpan, token);
            }
            return new ListRootsResult { Roots = [new Root { Uri = new Uri(workspace).AbsoluteUri, Name = "clean-guest" }] };
        } };
#pragma warning restore MCP9005
    }

    internal async Task CheckRootsAsync(McpClient client, CancellationToken token)
    {
        const string filename = "WindowsGuestMarker.cs";
        var line = $"class Marker_{Guid.NewGuid():N} {{ }}";
        var source = Path.Combine(workspace, filename);
        await File.WriteAllTextAsync(source, line + "\n", token);
        evidence.Bytes(filename, File.ReadAllBytes(source));
        var arguments = new Dictionary<string, object?> { ["file"] = filename, ["line"] = 1, ["radius"] = 0 };
        using var cancel = CancellationTokenSource.CreateLinkedTokenSource(token);
        var requestId = new RequestId("held-source");
        var pending = client.SendRequestAsync(new JsonRpcRequest
        {
            Id = requestId,
            Method = "tools/call",
            Params = new JsonObject { ["name"] = "get_source_context", ["arguments"] = JsonSerializer.SerializeToNode(arguments) },
        }, cancel.Token);
        await _heldRoots.Task.WaitAsync(token);
        Probe.Require(!pending.IsCompleted, "The source request did not wait for the real roots callback.");
        await client.SendNotificationAsync(NotificationMethods.CancelledNotification,
            new CancelledNotificationParams { RequestId = requestId }, cancellationToken: token);
        cancel.Cancel();
        try
        {
            await pending;
            throw new InvalidDataException("The held SDK request did not cancel.");
        }
        catch (OperationCanceledException) when (!token.IsCancellationRequested) { }
        catch (McpProtocolException error) when ((int)error.ErrorCode == 0 && error.Message == "Request cancelled") { }
        var recovered = await DataAsync(client, "get_source_context", arguments, token);
        Probe.Require(Probe.SamePath(recovered.GetProperty("project_root").GetString()!, workspace) &&
            recovered.GetProperty("lines").EnumerateArray().Single().GetProperty("text").GetString() == line,
            "The next request did not recover the unique source marker through client roots.");
        SaveInstalledManifest();
    }

    internal async Task<Observation> CheckLiveAsync(McpClient client, Process fixture, Receiver receiver, long hwnd, CancellationToken token)
    {
        var identity = ProcessIdentity.Read(fixture);
        var threads = await DataAsync(client, "get_threads", null, token);
        Probe.Require(threads.GetArrayLength() > 0 && threads.EnumerateArray().All(row => row.GetProperty("id").GetInt32() > 0),
            "The stock debugger did not enumerate any live threads for the original receiver.");
        var state = await DataAsync(client, "get_debug_state", null, token);
        Probe.Require(state.GetProperty("debuggeePid").GetInt32() == fixture.Id && state.GetProperty("debuggeeAlive").GetBoolean(),
            "The public debugger's live PID differs from the original receiver.");

        var effect = Path.Combine(staged.Oracle, "smoke-effect.json");
        var absent = Path.Combine(staged.Oracle, "never-published.json");
        Probe.Require(!File.Exists(effect) && !File.Exists(absent), "A fresh smoke witness path already exists.");
        var heldRun = await StartPlanAsync(client, "held", new JsonObject
        {
            ["probes"] = new JsonArray(new JsonObject
            {
                ["kind"] = "app_diagnostics", ["phase"] = "after", ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1",
                ["app"] = new JsonObject { ["name"] = "CleanWindowsReceiver" }, ["status"] = "PASS",
                ["observations"] = new JsonArray(), ["redaction"] = new JsonObject { ["omit_fields"] = new JsonArray() },
                ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32768 },
                ["wait_json"] = new JsonObject { ["path"] = absent, ["timeout_ms"] = 14000, ["poll_interval_ms"] = 40 },
            }),
        }, token);
        var held = new Dictionary<string, object?> { ["run_id"] = heldRun };
        using (var waiting = CancellationTokenSource.CreateLinkedTokenSource(token))
        {
            waiting.CancelAfter(TimeSpan.FromSeconds(7));
            while (true)
            {
                var active = await DataAsync(client, "runtime_smoke_evidence_bundle", held, waiting.Token);
                Probe.Require(SameRun(active, heldRun, final: false) && !File.Exists(absent) && !File.Exists(effect),
                    "The original smoke run did not remain waiting on the absent fixture report.");
                if (active.GetProperty("event_cursor").TryGetProperty("sources", out var sources) &&
                    sources.TryGetProperty("app_diagnostics", out var diagnostics) &&
                    diagnostics.GetProperty("entry_count").GetInt32() > 0)
                    break;
                await Task.Delay(60, waiting.Token);
            }
        }
        var stopped = await DataAsync(client, "runtime_smoke_stop", held, token);
        RequireStopped(stopped, heldRun);
        var retained = await DataAsync(client, "runtime_smoke_get_result", held, token);
        RequireStopped(retained, heldRun);
        var tail = await DataAsync(client, "runtime_smoke_tail_events", held, token);
        Probe.Require(tail.GetProperty("events").EnumerateArray().Select(row => row.GetProperty("kind").GetString())
                .SequenceEqual(new[] { "started", "stop_requested", "stopped" }) && !File.Exists(effect) && !File.Exists(absent) &&
            !fixture.HasExited && ProcessIdentity.Read(fixture) == identity,
            "Cancellation did not retire only the held run while preserving the original fixture.");
        evidence.Json("held-file-check.json", new { runId = heldRun, path = absent, existedAfterStop = File.Exists(absent), receiver = identity });

        receiver.Send("smoke-arm");
        var armed = await receiver.WaitAsync("receiver-effect-armed.json", token);
        armed.RequireIdentity(identity);
        var controls = armed.Raw.GetProperty("smokeControls");
        var arm = controls.GetProperty("arm").GetString();
        Probe.Require(armed.LiveWindow() == hwnd && controls.GetProperty("automationId").GetString() == "SmokeInvoke",
            "The armed receiver did not expose the original SmokeInvoke selector.");
        Probe.Require(Probe.SamePath(controls.GetProperty("path").GetString()!, effect),
            "The armed receiver publication path differs from the file plan path.");
        Probe.Require(controls.GetProperty("publication").GetString() == "armed" &&
            Guid.TryParseExact(arm, "N", out _) && !File.Exists(effect),
            "The original receiver did not arm a fresh file for SmokeInvoke at the plan path.");

        var effectRun = await StartPlanAsync(client, "effect", new JsonObject
        {
            ["action"] = new JsonObject { ["kind"] = "ui.invoke", ["selector"] = new JsonObject
                { ["automation_id"] = "SmokeInvoke", ["root_id"] = "ScopedRoot" } },
            ["probes"] = new JsonArray(new JsonObject
            {
                ["kind"] = "app_diagnostics", ["phase"] = "after", ["name"] = "receiver-publication",
                ["schema"] = "netcoredbg.runtime_smoke.diagnostics.v1",
                ["app"] = new JsonObject { ["name"] = "CleanWindowsReceiver" }, ["status"] = "PASS",
                ["observations"] = new JsonArray(), ["redaction"] = new JsonObject { ["omit_fields"] = new JsonArray() },
                ["limits"] = new JsonObject { ["max_text_length"] = 240, ["max_list_items"] = 8, ["max_json_bytes"] = 32768 },
                ["wait_json"] = new JsonObject
                {
                    ["path"] = effect, ["timeout_ms"] = 4000, ["poll_interval_ms"] = 40,
                    ["condition"] = new JsonObject { ["jsonpath"] = "$.arm", ["expected"] = arm },
                },
            }, new JsonObject
            {
                ["kind"] = "file.json", ["phase"] = "after", ["path"] = effect, ["name"] = "owned-receiver",
                ["jsonpath"] = "$.pid", ["expected"] = fixture.Id,
            }),
        }, token);
        Probe.Require(heldRun != effectRun, "Recovery did not issue a distinct smoke run.");
        var waited = await DataAsync(client, WaitResult, new() { ["run_id"] = effectRun, ["timeout_ms"] = 10000 }, token);
        var result = await DataAsync(client, "runtime_smoke_get_result", new() { ["run_id"] = effectRun }, token);
        receiver.Send("pattern-sample");
        var settled = await receiver.WaitAsync("receiver-effect-settled.json", token);
        settled.RequireIdentity(identity);
        Probe.Require(settled.LiveWindow() == hwnd, "The receiver changed during the file plan.");
        var settledControls = settled.Raw.GetProperty("smokeControls");
        byte[]? original = null;
        try { original = File.ReadAllBytes(effect); }
        catch (FileNotFoundException) { }
        if (original is not null)
            evidence.Bytes("smoke-effect.json", original);

        Probe.Require(SameRun(waited, effectRun, final: true) && waited.GetProperty("status").GetString() == "PASS" &&
            SameRun(result, effectRun, final: true) && result.GetProperty("status").GetString() == "PASS" &&
            result.GetProperty("cleanup").GetProperty("status").GetString() == "PASS",
            $"The file plan did not pass. Tool: {waited.GetProperty("reason").GetString()}; receiver: {settledControls}.");
        Probe.Require(original is not null && settledControls.GetProperty("arm").GetString() == arm &&
            settledControls.GetProperty("publication").GetString() == "published" &&
            settledControls.GetProperty("invokeCount").GetInt32() == 1 && settledControls.GetProperty("pointerCount").GetInt32() == 0,
            "The original receiver did not finish one non-pointer publication.");
        using var captured = JsonDocument.Parse(original!);
        var outcome = captured.RootElement;
        Probe.Require(outcome.GetProperty("pid").GetInt32() == identity.Pid &&
            outcome.GetProperty("processStartTicks").GetString() == identity.StartTicks && outcome.GetProperty("arm").GetString() == arm &&
            outcome.GetProperty("invokeCount").GetInt32() == 1 && outcome.GetProperty("pointerCount").GetInt32() == 0 &&
            !fixture.HasExited, "The admitted receiver did not independently record exactly one non-pointer smoke Invoke.");
        return settled;
    }

    internal async Task CheckIdleAsync(McpClient client, CancellationToken token)
    {
        var result = await DataAsync(client, "get_debug_state", null, token);
        Probe.Require(result.GetProperty("state").GetString() == "idle" && !result.GetProperty("debuggeeAlive").GetBoolean() &&
            result.GetProperty("debuggeePid").ValueKind == JsonValueKind.Null, "The installed debugger was not idle before EOF.");
    }

    private async Task<string> StartPlanAsync(McpClient client, string label, JsonObject transition, CancellationToken token)
    {
        transition["id"] = label;
        transition["settle"] = new JsonObject { ["idle_ms"] = 0 };
        var local = Path.Combine(workspace, label + ".json");
        var bytes = JsonSerializer.SerializeToUtf8Bytes(new JsonObject
        {
            ["schema"] = "netcoredbg.runtime_smoke.v2", ["name"] = label,
            ["input_policy"] = new JsonObject { ["no_global_input"] = true },
            ["cases"] = new JsonArray(new JsonObject { ["id"] = label, ["transitions"] = new JsonArray(transition) }),
        });
        await File.WriteAllBytesAsync(local, bytes, token);
        evidence.Bytes(label + "-plan.json", bytes);
        var admitted = await DataAsync(client, RunPlan, new() { ["plan_path"] = local }, token);
        var id = admitted.GetProperty("run_id").GetString();
        Probe.Require(!string.IsNullOrEmpty(id) && SameRun(admitted, id, final: false), "File plan did not admit a durable run.");
        return id!;
    }

    private static bool SameRun(JsonElement data, string id, bool final) =>
        data.GetProperty("run_id").GetString() == id && data.GetProperty("final").GetBoolean() == final;

    private static void RequireStopped(JsonElement result, string id) => Probe.Require(SameRun(result, id, final: true) &&
        result.GetProperty("lifecycle_status").GetString() == "STOPPED" &&
        result.GetProperty("cleanup").GetProperty("status").GetString() == "PASS", "The owned smoke run did not stop cleanly.");

    private static async Task<JsonElement> DataAsync(McpClient client, string tool, Dictionary<string, object?>? arguments, CancellationToken token) =>
        InstalledSession.RequireEnvelope(await client.CallToolAsync(tool, arguments, cancellationToken: token), tool).GetProperty("data");

    private void SaveInstalledManifest()
    {
        var installed = Path.GetDirectoryName(staged.Host)!;
        var members = Directory.EnumerateFiles(installed, "*", SearchOption.AllDirectories)
            .ToDictionary(path => Path.GetRelativePath(installed, path).Replace('\\', '/'), Hash, StringComparer.Ordinal);
        evidence.Json("guest-installed-members.json", members);
    }

    private static string Hash(string path)
    {
        using var stream = File.OpenRead(path);
        return Convert.ToHexString(SHA256.HashData(stream)).ToLowerInvariant();
    }
}
