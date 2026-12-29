using System.Diagnostics;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;

namespace NetCoreDbg.Mcp.Stateless.Tests.ModernMcp;

/// <summary>One uninitialized official stdio connection for asserting the literal first wire request.</summary>
internal sealed class ModernMcpFirstWireDriver : IAsyncDisposable
{
    private static readonly TimeSpan RequestTimeout = TimeSpan.FromSeconds(2);

    private readonly FixtureProcess _fixture;
    private readonly string _scratchDirectory;
    private readonly ITransport _transport;
    private readonly object _disposeGate = new();
    private Task? _disposeTask;
    private bool _startUnconfirmed;
    private bool _multipleUnconfirmedStarts;
    private int _requestInFlight;

    internal ModernMcpFirstWireDriver(FixtureProcess fixture, string scratchDirectory, ITransport transport, string inertProgramPath)
    {
        _fixture = fixture;
        _scratchDirectory = scratchDirectory;
        _transport = transport;
        InertProgramPath = inertProgramPath;
    }

    internal string InertProgramPath { get; }

    private void EnterRequest()
    {
        if (Interlocked.CompareExchange(ref _requestInFlight, 1, 0) != 0)
        {
            throw new InvalidOperationException("The first-wire driver accepts one request at a time.");
        }
    }

    internal async Task<JsonRpcMessage> ExchangeUntilNextIdAsync(JsonRpcMessage outgoing, CancellationToken token)
    {
        EnterRequest();
        try
        {
            await _transport.SendMessageAsync(outgoing, token).ConfigureAwait(false);
            JsonRpcMessage incoming;
            do
            {
                incoming = await _transport.MessageReader.ReadAsync(token).ConfigureAwait(false);
            } while (incoming is JsonRpcNotification);
            return incoming;
        }
        finally
        {
            Volatile.Write(ref _requestInFlight, 0);
        }
    }

    internal async Task<JsonRpcMessage> SendFirstRequestAsync(
        string method,
        JsonNode? parameters,
        RequestId id,
        CancellationToken cancellationToken = default, TimeSpan? timeout = null,
        Func<JsonRpcRequest, JsonRpcMessage>? answerServerRequest = null,
        Action<JsonRpcNotification>? observeNotification = null)
    {
        EnterRequest();
        try
        {
            return await SendFirstRequestCoreAsync(method, parameters, id, cancellationToken, timeout, answerServerRequest,
                observeNotification).ConfigureAwait(false);
        }
        finally
        {
            Volatile.Write(ref _requestInFlight, 0);
        }
    }

    internal Task SendNotificationAsync(string method, CancellationToken cancellationToken, JsonObject? parameters = null) =>
        _transport.SendMessageAsync(new JsonRpcNotification { Method = method, Params = parameters }, cancellationToken);

    internal Task WaitForFixtureStopAsync(CancellationToken cancellationToken) =>
        _fixture.WaitForEventAsync("stopped", cancellationToken);

    internal Task WaitForHeldNextAsync(CancellationToken cancellationToken) =>
        WaitForFixtureRecordAsync("next-response-gated", cancellationToken);

    internal Task WaitForFixtureRecordAsync(string kind, CancellationToken cancellationToken) =>
        _fixture.WaitForTranscriptKindAsync(kind, cancellationToken);

    internal void ReleaseNextResponse() => _fixture.ReleaseNextResponse();

    internal async Task<Process> CaptureSingleAdapterAsync()
    {
        var transcript = await _fixture.ReadTranscriptAsync().ConfigureAwait(false);
        var startup = transcript.Single(static entry => entry.Kind == "startup");
        var adapter = Process.GetProcessById(startup.ProcessId ?? throw new InvalidOperationException("Adapter identity is missing."));
        try
        {
            ModernMcpProcessDriver.ValidateWitness(adapter, startup);
            return adapter;
        }
        catch
        {
            adapter.Dispose();
            throw;
        }
    }

    private async Task<JsonRpcMessage> SendFirstRequestCoreAsync(
        string method, JsonNode? parameters, RequestId id, CancellationToken cancellationToken, TimeSpan? timeout,
        Func<JsonRpcRequest, JsonRpcMessage>? answerServerRequest, Action<JsonRpcNotification>? observeNotification)
    {
        var start = method == "tools/call"
            && parameters?["name"] is JsonValue name
            && name.TryGetValue<string>(out var toolName)
            && toolName == "start_debug";
        var priorStartUnconfirmed = _startUnconfirmed;
        if (start)
        {
            _multipleUnconfirmedStarts |= priorStartUnconfirmed;
            _startUnconfirmed = true;
            _fixture.MarkAdapterStartAttempted();
        }

        using var deadline = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        deadline.CancelAfter(timeout ?? RequestTimeout);
        var token = deadline.Token;

        await _transport.SendMessageAsync(
            new JsonRpcRequest
            {
                Id = id,
                Method = method,
                Params = parameters?.DeepClone(),
            },
            token).ConfigureAwait(false);

        while (true)
        {
            var incoming = await _transport.MessageReader.ReadAsync(token).ConfigureAwait(false);
            if (incoming is JsonRpcRequest serverRequest && answerServerRequest is not null)
            {
                await _transport.SendMessageAsync(answerServerRequest(serverRequest), token).ConfigureAwait(false);
                continue;
            }
            if (incoming is JsonRpcNotification notification) observeNotification?.Invoke(notification);
            if (incoming is JsonRpcMessageWithId correlated && correlated.Id == id)
            {
                if (start && !priorStartUnconfirmed
                    && incoming is JsonRpcResponse { Result: JsonObject result }
                    && (ModernMcpProcessDriver.IsPreLaunchStartResult(result)
                        || ModernMcpProcessDriver.IsOwnerCleanedStartFailure(result)))
                {
                    _startUnconfirmed = false;
                    _fixture.MarkCleanupConfirmed();
                }
                return incoming;
            }
        }
    }

    internal async Task StopSingleControlledSessionAsync(string sessionId)
    {
        var transcript = await _fixture.ReadTranscriptAsync().ConfigureAwait(false);
        if (transcript.Count(static entry => entry.Kind == "startup") != 1)
        {
            throw new InvalidOperationException("Expected exactly one controlled adapter for cleanup.");
        }
        var message = await SendFirstRequestAsync("tools/call", new JsonObject
        {
            ["name"] = "stop_debug",
            ["arguments"] = new JsonObject { ["debugSessionId"] = sessionId },
            ["_meta"] = ModernMcpProcessDriver.CurrentMeta(),
        }, new RequestId("first-wire-cleanup")).ConfigureAwait(false);
        if (message is not JsonRpcResponse { Result: JsonObject result }
            || result["resultType"]?.GetValue<string>() != "complete"
            || result["isError"]?.GetValue<bool>() == true
            || result["structuredContent"]?["kind"]?.GetValue<string>() != "stop_debug_success")
        {
            throw new InvalidOperationException("The controlled session did not confirm cleanup.");
        }
        ConfirmSingleControlledStop();
    }

    internal async Task StopSingleLegacySessionAsync(JsonObject owner, Process adapter, CancellationToken cancellationToken)
    {
        var message = await SendFirstRequestAsync("tools/call", new JsonObject
        {
            ["name"] = "stop_debug",
            ["arguments"] = new JsonObject(),
            ["_meta"] = owner.DeepClone(),
        }, new RequestId("first-wire-legacy-cleanup"), cancellationToken, timeout: TimeSpan.FromSeconds(10)).ConfigureAwait(false);
        if (message is not JsonRpcResponse { Result: JsonObject result }
            || ModernMcpProcessDriver.LegacyPayload(result) is not { } payload
            || payload["state"]?.GetValue<string>() != "idle" || payload["data"]?["success"]?.GetValue<bool>() != true)
        {
            throw new InvalidOperationException("The controlled legacy session did not confirm cleanup.");
        }
        await adapter.WaitForExitAsync(cancellationToken).ConfigureAwait(false);
        var transcript = await _fixture.ReadTranscriptAsync().ConfigureAwait(false);
        if (transcript.Single(static entry => entry.Kind == "startup").ProcessId != adapter.Id
            || transcript.Any(static entry => entry.Kind is "descendant" or "second-windowed-descendant-published"))
        {
            throw new InvalidOperationException("The exit witness does not cover the controlled adapter family.");
        }
        ConfirmSingleControlledStop();
    }

    private void ConfirmSingleControlledStop()
    {
        if (_multipleUnconfirmedStarts)
        {
            throw new InvalidOperationException("A prior controlled start remains unresolved.");
        }
        _fixture.MarkCleanupConfirmed();
        _startUnconfirmed = false;
    }

    internal async Task<IReadOnlyList<ModernNativeAction>> ReadNativeActionsAsync(CancellationToken cancellationToken = default)
    {
        cancellationToken.ThrowIfCancellationRequested();
        var transcript = await _fixture.ReadTranscriptAsync().ConfigureAwait(false);
        return transcript
            .Where(static entry => entry.Kind is "startup" or "request")
            .Select(static entry => new ModernNativeAction(entry.Kind, entry.Command, entry.RawPayload))
            .ToArray();
    }

    public ValueTask DisposeAsync()
    {
        lock (_disposeGate)
        {
            return new ValueTask(_disposeTask ??= DisposeCoreAsync());
        }
    }

    private async Task DisposeCoreAsync()
    {
        Exception? cleanupFailure = null;
        var fixtureCleaned = false;
        try
        {
            await _transport.DisposeAsync().ConfigureAwait(false);
        }
        catch (Exception exception)
        {
            cleanupFailure = exception;
        }

        try
        {
            await _fixture.DisposeAsync().ConfigureAwait(false);
            fixtureCleaned = true;
        }
        catch (Exception exception)
        {
            if (cleanupFailure is null) cleanupFailure = exception;
            else cleanupFailure.Data["FixtureCleanupFailure"] = exception;
        }

        if (fixtureCleaned)
        {
            try
            {
                await ModernMcpScratchDirectory.DeleteAsync(_scratchDirectory).ConfigureAwait(false);
            }
            catch (Exception exception)
            {
                if (cleanupFailure is null) cleanupFailure = exception;
                else cleanupFailure.Data["ScratchCleanupFailure"] = exception;
            }
        }

        if (cleanupFailure is not null)
        {
            throw cleanupFailure;
        }
    }
}
