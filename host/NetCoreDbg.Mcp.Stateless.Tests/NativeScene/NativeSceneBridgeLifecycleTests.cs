using System.Buffers.Binary;
using System.IO.Pipes;
using System.Reflection;
using System.Runtime.Loader;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

public sealed class NativeSceneBridgeLifecycleTests
{
    private const string AuthorizationNonce = "native-scene-test-nonce";
    private const int MaximumRequestBytes = 1_024;
    private const int MaximumResponseBytes = 2_048;
    private const int FakeFrameLimit = 8_192;
    private static readonly TimeSpan ConnectTimeout = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan WriteTimeout = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan ReadTimeout = TimeSpan.FromSeconds(2);
    private static readonly TimeSpan TestTimeout = TimeSpan.FromSeconds(5);

    [Fact]
    public async Task SendAsync_SerializesConcurrentNonceAuthorizedRequests_AndWritesNothingToStdout()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var originalStdout = Console.Out;
        using var stdout = new StringWriter();
        Console.SetOut(stdout);
        try
        {
            var first = client.SendAsync(AuthorizationNonce, Request("first"), deadline.Token);
            var firstRequest = await observer.ReadRequestAsync(deadline.Token);

            Assert.Equal(AuthorizationNonce, firstRequest.Nonce);
            Assert.False(string.IsNullOrWhiteSpace(firstRequest.CorrelationId));
            Assert.NotEqual(AuthorizationNonce, firstRequest.CorrelationId);
            Assert.Equal("first", Text(firstRequest.Request["operation"]));

            var secondRead = observer.ReadRequestAsync(deadline.Token);
            var second = client.SendAsync(AuthorizationNonce, Request("second"), deadline.Token);

            await Task.Yield();
            Assert.False(secondRead.IsCompleted, "The second request reached the synchronous bridge before the first response was written.");

            await observer.WriteResponseAsync(ResponseFor(firstRequest, Result("first")), deadline.Token);
            var secondRequest = await secondRead;
            await observer.WriteResponseAsync(ResponseFor(secondRequest, Result("second")), deadline.Token);

            Assert.Equal(1, observer.RequestsObservedBeforeFirstResponse);
            AssertAvailable(await first, "first");
            AssertAvailable(await second, "second");
        }
        finally
        {
            Console.SetOut(originalStdout);
        }

        Assert.Equal(string.Empty, stdout.ToString());
    }

    [Fact]
    public async Task SendAsync_ReturnsObserverUnavailable_WhenConnectCannotBeEstablishedWithinItsBound()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var client = NativeSceneBridgeClientDriver.Create($"native-scene-missing-{Guid.NewGuid():N}");

        AssertUnavailable(await client.SendAsync(AuthorizationNonce, Request("connect"), deadline.Token));
    }

    [Fact]
    public async Task SendAsync_ReturnsObserverUnavailable_WhenTheRequestExceedsTheWriteFrameLimit_WithoutWritingIt()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        using var observerStop = new CancellationTokenSource();
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var observedRequest = observer.TryReadRequestUntilStoppedAsync(observerStop.Token);
        var result = await client.SendAsync(
            AuthorizationNonce,
            new JsonObject { ["operation"] = new string('x', MaximumRequestBytes) },
            deadline.Token);

        observerStop.Cancel();
        AssertUnavailable(result);
        Assert.Null(await observedRequest);
    }

    [Theory]
    [InlineData("nonce")]
    [InlineData("correlationId")]
    public async Task SendAsync_ReturnsObserverUnavailable_WhenTheResponseAuthorizationOrCorrelationDoesNotMatch(string mismatchedMember)
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var pending = client.SendAsync(AuthorizationNonce, Request(mismatchedMember), deadline.Token);
        var request = await observer.ReadRequestAsync(deadline.Token);
        var response = mismatchedMember switch
        {
            "nonce" => ResponseFor(request, Result("ignored"), nonce: "wrong-nonce"),
            "correlationId" => ResponseFor(request, Result("ignored"), correlationId: "wrong-correlation"),
            _ => throw new InvalidOperationException($"Unexpected mismatch selector '{mismatchedMember}'."),
        };

        await observer.WriteResponseAsync(response, deadline.Token);

        AssertUnavailable(await pending);
        await observer.AssertClientDisconnectedAsync(deadline.Token);
    }

    [Fact]
    public async Task SendAsync_ReturnsObserverUnavailable_WhenTheObserverDisconnectsBeforeResponding()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var pending = client.SendAsync(AuthorizationNonce, Request("disconnect"), deadline.Token);
        _ = await observer.ReadRequestAsync(deadline.Token);
        await observer.DisposeAsync();

        AssertUnavailable(await pending);
    }

    [Fact]
    public async Task SendAsync_ReturnsObserverUnavailable_WhenTheResponseFrameExceedsTheReadLimit_AndClosesThePipe()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var pending = client.SendAsync(AuthorizationNonce, Request("oversized-response"), deadline.Token);
        _ = await observer.ReadRequestAsync(deadline.Token);
        await observer.WriteResponseLengthAsync(MaximumResponseBytes + 1, deadline.Token);

        AssertUnavailable(await pending);
        await observer.AssertClientDisconnectedAsync(deadline.Token);
    }

    [Fact]
    public async Task SendAsync_ReturnsObserverUnavailable_WhenTheObserverNeverCompletesTheBoundedRead_AndClosesThePipe()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var pending = client.SendAsync(AuthorizationNonce, Request("read-timeout"), deadline.Token);
        _ = await observer.ReadRequestAsync(deadline.Token);
        var disconnected = observer.AssertClientDisconnectedAsync(deadline.Token);

        AssertUnavailable(await pending);
        await disconnected;
    }

    [Fact]
    public async Task SendAsync_CancellationReturnsObserverUnavailable_AndClosesThePipe()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(deadline.Token);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var pending = client.SendAsync(AuthorizationNonce, Request("cancel"), cancellation.Token);
        _ = await observer.ReadRequestAsync(deadline.Token);
        var disconnected = observer.AssertClientDisconnectedAsync(deadline.Token);
        cancellation.Cancel();

        AssertUnavailable(await pending);
        await disconnected;
    }

    [Fact]
    public async Task DisposeAsync_ClosesAnInflightPipeRequest_AndReturnsObserverUnavailable()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeSceneBridgeClientDriver.Create(observer.PipeName);

        var pending = client.SendAsync(AuthorizationNonce, Request("dispose"), deadline.Token);
        _ = await observer.ReadRequestAsync(deadline.Token);
        var disconnected = observer.AssertClientDisconnectedAsync(deadline.Token);
        var disposal = client.DisposeAsync().AsTask();

        AssertUnavailable(await pending);
        await disposal;
        await disconnected;
    }

    [Fact]
    public async Task ObserveAsync_ReturnsDiscoveryLimitExceeded_WhenTheResponseFrameExceedsTheReadLimit_WithoutNodes_AndClosesThePipe()
    {
        const int maximumDiscoveryResponseBytes = 262_144;
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);

        var pending = client.ObserveAsync(
            AuthorizationNonce,
            new JsonObject { ["operation"] = "get_window_tree" },
            deadline.Token);
        _ = await observer.ReadRequestAsync(deadline.Token);
        await observer.WriteResponseLengthAsync(maximumDiscoveryResponseBytes + 1, deadline.Token);

        var result = await pending;

        Assert.Equal("tool_error", Text(result["kind"]));
        Assert.Equal("ui_get_window_tree", Text(result["tool"]));
        Assert.Equal("UI_DISCOVERY_LIMIT_EXCEEDED", Text(result["code"]));
        Assert.False(result.ContainsKey("nodes"));
        await observer.AssertClientDisconnectedAsync(deadline.Token);
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(false, true)]
    public async Task ActionPipe_CancellationPreservesTheCommitBoundary(bool gesture, bool afterCommit)
    {
        if (gesture && !OperatingSystem.IsWindows()) return;
        using var deadline = new CancellationTokenSource(TestTimeout);
        using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(deadline.Token);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        using var helper = System.Diagnostics.Process.GetCurrentProcess();
        var request = new JsonObject { ["operation"] = "prepare_action", ["action"] = "toggle", ["selector"] = new JsonObject { ["automation_id"] = "Check" } };
        var pending = gesture
            ? client.SendGridGestureAsync(AuthorizationNonce, request, helper, cancellation.Token)
            : client.SendActionAsync(AuthorizationNonce, request, cancellation.Token);
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        if (afterCommit)
        {
            await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject
            {
                ["status"] = "ready", ["elementRuntimeId"] = new JsonArray(3, 17),
            }), deadline.Token);
            Assert.Equal("action", Text((await observer.ReadRequestAsync(deadline.Token)).Request["operation"]));
        }
        cancellation.Cancel();
        if (afterCommit) Assert.Equal("unknown", Text((await pending)["status"]));
        else await Assert.ThrowsAnyAsync<OperationCanceledException>(() => pending);
        await observer.AssertClientDisconnectedAsync(deadline.Token);
    }

    [Theory]
    [InlineData("UI_ACTION_TIMEOUT", true, false, "timed out")]
    [InlineData("UI_ACTION_CANCELLED", false, true, "timed out")]
    [InlineData("UI_ACTION_CANCELLED", false, false, "was cancelled")]
    public void ActionCompletion_ReportsInterruptionBeforeDispatch(string code, bool current, bool deadlineExpired, string reason)
    {
        var refusal = new JsonObject { ["status"] = "refused", ["code"] = code };
        var completion = PublicActionCompletion(refusal, current, deadlineExpired: deadlineExpired);
        var error = completion.StructuredContent!.Value.GetProperty("error").GetString();
        Assert.Equal($"The UI action {reason} before dispatch.", error);
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task ActionPipe_PreservesAnExplicitProviderFailure(bool afterCommit)
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        var request = new JsonObject
        {
            ["operation"] = "prepare_action",
            ["action"] = "expand",
            ["selector"] = new JsonObject { ["automation_id"] = "Branch" }
        };
        var pending = client.SendActionAsync(AuthorizationNonce, request, deadline.Token);
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        var frame = prepare;
        if (afterCommit)
        {
            var id = new JsonArray(40, 0, 17);
            await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject { ["status"] = "ready", ["elementRuntimeId"] = id }), deadline.Token);
            frame = await observer.ReadRequestAsync(deadline.Token);
            Assert.Equal(prepare.Nonce, frame.Nonce);
            Assert.Equal(prepare.CorrelationId, frame.CorrelationId);
            Assert.True(JsonNode.DeepEquals(id, frame.Request["elementRuntimeId"]));
        }
        var refusal = new JsonObject { ["status"] = "failed", ["message"] = "Element has no ExpandCollapsePattern" };
        await observer.WriteResponseAsync(ResponseFor(frame, refusal), deadline.Token);
        Assert.True(JsonNode.DeepEquals(refusal, await pending));
        await observer.AssertClientDisconnectedAsync(deadline.Token);
    }

    private static ModelContextProtocol.Protocol.CallToolResult PublicActionCompletion(JsonObject transport, bool current, string action = "Toggle", bool deadlineExpired = false)
    {
        const string assemblyName = "NetCoreDbg.Mcp.Stateless";
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", assemblyName), assemblyName));
        var type = assembly.GetType(assemblyName + ".Program+DebugSessionRegistry", throwOnError: true)!;
        var method = type.GetMethod("LegacyActionCompletionIssue", BindingFlags.Static | BindingFlags.NonPublic)!;
        var kind = Enum.Parse(method.GetParameters()[0].ParameterType, action);
        return (ModelContextProtocol.Protocol.CallToolResult)method.Invoke(null, [kind, transport, current, "running", deadlineExpired])!;
    }

    [Fact]
    public async Task ActionPipe_LostFileDialogReplyRetainsPossibleDispatchWithoutAcknowledgment()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        var request = new JsonObject
        {
            ["operation"] = "prepare_action",
            ["action"] = "file_dialog",
            ["selector"] = new JsonObject { ["path"] = @"C:\evidence\owned.txt", ["accept_button"] = "Open" },
        };
        var pending = client.SendActionAsync(AuthorizationNonce, request, deadline.Token);
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        var id = new JsonArray(3, 17);
        await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject { ["status"] = "ready", ["elementRuntimeId"] = id }), deadline.Token);
        var commit = await observer.ReadRequestAsync(deadline.Token);
        Assert.Equal(AuthorizationNonce, prepare.Nonce);
        Assert.Equal(prepare.Nonce, commit.Nonce);
        Assert.Equal(prepare.CorrelationId, commit.CorrelationId);
        Assert.Equal("action", Text(commit.Request["operation"]));
        Assert.True(JsonNode.DeepEquals(id, commit.Request["elementRuntimeId"]));
        await observer.DisposeAsync();

        var response = PublicActionCompletion(await pending, current: true, action: "FileDialog").StructuredContent!.Value;
        Assert.Contains("do not automatically retry", response.GetProperty("error").GetString());
        var data = response.GetProperty("data");
        Assert.Equal("unknown", data.GetProperty("input_status").GetString());
        Assert.Equal("unconfirmed", data.GetProperty("application_outcome").GetString());
        Assert.False(data.TryGetProperty("completed", out _));
        Assert.False(data.TryGetProperty("path", out _));
        Assert.Equal("refused", Text((await client.SendActionAsync(AuthorizationNonce, request, deadline.Token))["status"]));
        Assert.Equal(2, observer.RequestsObserved);
    }

    [Fact]
    public async Task ActionPipe_StaleFileDialogKeepsCorrelatedInvocationWithoutPath()
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        var request = new JsonObject
        {
            ["operation"] = "prepare_action", ["action"] = "file_dialog",
            ["selector"] = new JsonObject { ["path"] = @"C:\evidence\owned.txt", ["accept_button"] = "Save" },
        };
        var pending = client.SendActionAsync(AuthorizationNonce, request, deadline.Token);
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        var id = new JsonArray(3, 17);
        await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject { ["status"] = "ready", ["elementRuntimeId"] = id }), deadline.Token);
        var commit = await observer.ReadRequestAsync(deadline.Token);
        Assert.Equal("action", Text(commit.Request["operation"]));
        Assert.True(JsonNode.DeepEquals(id, commit.Request["elementRuntimeId"]));
        await observer.WriteResponseAsync(ResponseFor(commit, JsonNode.Parse("""
            {"status":"succeeded","result":{"completed":true,"path":"C:/evidence/owned.txt",
             "editMethod":"set_value(id=1148)","buttonMethod":"invoke(id=1)","input_status":"acknowledged",
             "application_outcome":"unconfirmed","readback_confirmed":true,"submit_invocation_returned":true}}
            """)!.AsObject()), deadline.Token);

        var response = PublicActionCompletion(await pending, current: false, action: "FileDialog").StructuredContent!.Value;
        Assert.Equal("unknown", response.GetProperty("state").GetString());
        Assert.Contains("Do not automatically retry", response.GetProperty("error").GetString());
        var data = response.GetProperty("data");
        Assert.Equal("acknowledged", data.GetProperty("input_status").GetString());
        Assert.Equal("unconfirmed", data.GetProperty("application_outcome").GetString());
        Assert.True(data.GetProperty("readback_confirmed").GetBoolean());
        Assert.True(data.GetProperty("submit_invocation_returned").GetBoolean());
        Assert.Equal(new[] { "application_outcome", "input_status", "readback_confirmed", "submit_invocation_returned" },
            data.EnumerateObject().Select(property => property.Name).OrderBy(name => name, StringComparer.Ordinal));
        await observer.AssertClientDisconnectedAsync(deadline.Token);
        Assert.Equal(2, observer.RequestsObserved);
    }

    [Fact]
    public void ActionCompletion_StaleFileDialogRefusalDoesNotClaimInvocation()
    {
        var refused = new JsonObject { ["status"] = "refused", ["code"] = "UI_ACTION_TARGET_CHANGED" };
        var response = PublicActionCompletion(refused, current: false, action: "FileDialog").StructuredContent!.Value;
        var data = response.GetProperty("data");
        Assert.Equal("not_dispatched", data.GetProperty("input_status").GetString());
        Assert.Equal("not_attempted", data.GetProperty("application_outcome").GetString());
        Assert.Equal(new[] { "application_outcome", "input_status" },
            data.EnumerateObject().Select(property => property.Name).OrderBy(name => name, StringComparer.Ordinal));
    }

    [Theory]
    [InlineData("succeeded", """{"status":"PASS","pointer_submitted":true,"application_delivery_confirmed":false,"click_result":{"x":1,"y":2,"rightClicked":true,"row":{"name":"private"}}}""")]
    [InlineData("blocked", """{"status":"BLOCKED","action_skipped":true,"cursor_moved":true,"viewport_effect_unconfirmed":false}""")]
    [InlineData("unknown", """{"status":"FAIL","action_skipped":false,"pointer_effect_unconfirmed":true,"release_accepted":true}""")]
    public void ActionCompletion_StaleGridKeepsOnlyEffectReceipts(string status, string receipt)
    {
        var data = JsonNode.Parse(receipt)!.AsObject();
        data["row_index"] = 4;
        data["row"] = new JsonObject { ["name"] = "private" };
        data["resolved_row"] = data["row"]!.DeepClone();
        data["column"] = "private";
        data["actual_column"] = "private";
        data["ensure_visible_result"] = JsonNode.Parse("""
            {"resolved_row":{"name":"private"},"viewport_delta":{
              "before":{"rows":[{"name":"private"}]},"comparison":{"viewport_moved":true}}}
            """);
        var reply = new JsonObject { ["status"] = status, ["result"] = data };

        var response = PublicActionCompletion(reply, current: false, action: "GridRightClick").StructuredContent!.Value;
        Assert.Equal("unknown", response.GetProperty("state").GetString());
        Assert.Contains("original session is no longer current", response.GetProperty("error").GetString());
        var expected = JsonNode.Parse(receipt)!.AsObject();
        if (expected["click_result"] is JsonObject click) click.Remove("row");
        expected["viewport_moved"] = true;
        Assert.True(JsonNode.DeepEquals(expected, JsonNode.Parse(response.GetProperty("data").GetRawText())));
    }

    [Theory]
    [InlineData(true, false)]
    [InlineData(false, false)]
    [InlineData(false, true)]
    public async Task ActionPipe_LostToggleReplyCannotBecomeANondeliveryClaim(bool current, bool cleanupUnconfirmed)
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        var request = new JsonObject { ["operation"] = "prepare_action", ["action"] = "toggle", ["selector"] = new JsonObject { ["automation_id"] = "Check" } };
        var pending = client.SendActionAsync(AuthorizationNonce, request, deadline.Token);
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        var id = new JsonArray(3, 17);
        await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject { ["status"] = "ready", ["elementRuntimeId"] = id }), deadline.Token);
        var commit = await observer.ReadRequestAsync(deadline.Token);
        Assert.Equal("action", Text(commit.Request["operation"]));
        Assert.True(JsonNode.DeepEquals(id, commit.Request["elementRuntimeId"]));
        await observer.DisposeAsync();
        var transport = await pending;
        Assert.Equal("unknown", Text(transport["status"]));
        if (cleanupUnconfirmed) transport["cleanupUnconfirmed"] = true;
        var completion = PublicActionCompletion(transport, current);
        var body = completion.StructuredContent!.Value;
        var message = body.GetProperty("message").GetString()!;
        Assert.Contains("TogglePattern may have run", message);
        Assert.Equal(body.GetProperty("error").GetString(), LegacyCancellationMessage(completion));
        Assert.Contains("do not automatically retry", message, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("Try one of the suggested", message);
        Assert.Equal(current ? "running" : "unknown", body.GetProperty("state").GetString());
        Assert.Equal(cleanupUnconfirmed, message.Contains("cleanup", StringComparison.OrdinalIgnoreCase));
        Assert.False(body.TryGetProperty("data", out _));
        var reuse = await client.SendActionAsync(AuthorizationNonce, request, deadline.Token);
        Assert.Equal("refused", Text(reuse["status"]));
        Assert.Equal(2, observer.RequestsObserved);
    }

    [Fact]
    public void ObservedBitBlt_CancelledWithLostReplyPreservesUnconfirmedEffect()
    {
        const string hostName = "NetCoreDbg.Mcp.Stateless";
        var host = AssemblyLoadContext.Default.LoadFromAssemblyPath(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", hostName), hostName));
        var registry = host.GetType(hostName + ".Program+DebugSessionRegistry", throwOnError: true)!;
        var errorType = host.GetType(hostName + ".NativeScene.ObservedBitBltOutcomeUnknownException", throwOnError: true)!;
        var completion = registry.GetMethod("LegacyBitBltOutcomeUnknown", BindingFlags.Static | BindingFlags.NonPublic)!;
        var result = (ModelContextProtocol.Protocol.CallToolResult)completion.Invoke(null,
            [Activator.CreateInstance(errorType, nonPublic: true), "running"])!;

        const string warning = "The capture result or foreground restoration could not be confirmed. Do not retry automatically.";
        Assert.Equal(warning, LegacyCancellationMessage(result));
        Assert.Equal(warning, result.StructuredContent!.Value.GetProperty("error").GetString());
        Assert.False(result.StructuredContent.Value.TryGetProperty("data", out _));
    }

    private static string LegacyCancellationMessage(ModelContextProtocol.Protocol.CallToolResult result)
    {
        const string assemblyName = "NetCoreDbg.Mcp.Stateless";
        var host = AssemblyLoadContext.Default.LoadFromAssemblyPath(TestOutputPathResolver.ResolveManagedAssembly(
            RepositoryLayout.Root, Path.Combine("host", assemblyName), assemblyName));
        var program = host.GetType(assemblyName + ".Program", throwOnError: true)!;
        return (string)program.GetMethod("LegacyCancellationMessage", BindingFlags.Static | BindingFlags.NonPublic)!
            .Invoke(null, [result])!;
    }

    [Fact]
    public void ActionPipe_PreDispatchCancellationDoesNotClaimTheProviderRan()
    {
        var result = PublicActionCompletion(new JsonObject { ["status"] = "refused" }, current: false);
        Assert.Equal("Request cancelled", LegacyCancellationMessage(result));
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public void ActionPipe_CleanupDoesNotEraseAnAcknowledgedResponseOrExposeItAcrossSessions(bool current)
    {
        var transport = new JsonObject { ["status"] = "succeeded", ["result"] = new JsonObject { ["toggleState"] = "On" }, ["cleanupUnconfirmed"] = true };
        var completion = PublicActionCompletion(transport, current);
        var body = completion.StructuredContent!.Value;
        Assert.Equal(body.GetProperty("error").GetString(), LegacyCancellationMessage(completion));
        Assert.Equal(current, body.TryGetProperty("data", out var data));
        if (current) Assert.Equal("On", data.GetProperty("toggleState").GetString());
        var message = body.GetProperty("message").GetString()!;
        Assert.Contains("confirmed its response", message);
        Assert.Contains("cleanup", message, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("could not be dispatched", message);
        Assert.DoesNotContain("Try one of the suggested", message);
    }

    [Theory]
    [InlineData("disconnect", "prepare", "ui_invoke")]
    [InlineData("cancel", "prepare", "ui_invoke")]
    [InlineData("timeout", "prepare", "ui_invoke")]
    [InlineData("disconnect", "prepare_observed", "ui_invoke_observed")]
    [InlineData("cancel", "prepare_observed", "ui_invoke_observed")]
    [InlineData("timeout", "prepare_observed", "ui_invoke_observed")]
    public async Task UiInvoke_LostPostDispatchResponse_IsUnknownAndNeverRetried(string failure, string operation, string expectedTool)
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        using var cancellation = CancellationTokenSource.CreateLinkedTokenSource(deadline.Token);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        var request = new JsonObject
        {
            ["operation"] = operation,
            ["processId"] = 4242,
            ["processIdentity"] = "process_4242_start_1",
            ["hwnd"] = 1234,
            ["automationId"] = "SaveButton",
        };
        var pending = client.SendAsync(AuthorizationNonce, request, cancellation.Token);
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        Assert.Equal(operation, Text(prepare.Request["operation"]));
        await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject { ["status"] = "ready" }), deadline.Token);
        var commit = await observer.ReadRequestAsync(deadline.Token);
        Assert.Equal("invoke", Text(commit.Request["operation"]));
        Assert.Equal(prepare.Nonce, commit.Nonce);
        Assert.Equal(prepare.CorrelationId, commit.CorrelationId);

        Task? disconnected = null;
        if (failure == "disconnect")
            await observer.DisposeAsync();
        else
            disconnected = observer.AssertClientDisconnectedAsync(deadline.Token);
        if (failure == "cancel")
            cancellation.Cancel();

        var result = await pending;
        Assert.Equal(expectedTool, Text(result["tool"]));
        Assert.Equal("UI_INVOKE_OUTCOME_UNKNOWN", Text(result["code"]));
        Assert.Equal("unknown", Text(result["outcome"]));
        Assert.False(result.ContainsKey("invoked"));

        var cleanupUnconfirmed = client.CleanupUnconfirmed(result, operation == "prepare_observed");
        Assert.Equal(expectedTool, Text(cleanupUnconfirmed["tool"]));
        Assert.Equal("UI_INVOKE_CLEANUP_UNCONFIRMED", Text(cleanupUnconfirmed["code"]));
        Assert.Equal("unknown", Text(cleanupUnconfirmed["outcome"]));

        if (disconnected is not null)
            await disconnected;
        var attemptedReuse = await client.SendAsync(AuthorizationNonce, request, deadline.Token);
        Assert.Equal("UI_INVOKE_ALREADY_USED", Text(attemptedReuse["code"]));
        Assert.Equal(expectedTool, Text(attemptedReuse["tool"]));
        Assert.Equal("not_invoked", Text(attemptedReuse["outcome"]));
        Assert.Equal(2, observer.RequestsObserved);
    }

    [Theory]
    [InlineData("prepare", "ui_invoke")]
    [InlineData("prepare_observed", "ui_invoke_observed")]
    public async Task UiInvoke_AuthorityRevokedDuringPreparation_DoesNotSendCommit(string operation, string expectedTool)
    {
        using var deadline = new CancellationTokenSource(TestTimeout);
        await using var observer = new LocalNamedPipeObserver();
        await using var client = NativeUiInvokeBridgeClientDriver.Create(observer.PipeName);
        var authorized = true;
        var pending = client.SendAsync(
            AuthorizationNonce,
            new JsonObject { ["operation"] = operation, ["automationId"] = "SaveButton" },
            deadline.Token,
            () => Volatile.Read(ref authorized));
        var prepare = await observer.ReadRequestAsync(deadline.Token);
        Assert.Equal(operation, Text(prepare.Request["operation"]));
        Volatile.Write(ref authorized, false);
        await observer.WriteResponseAsync(ResponseFor(prepare, new JsonObject { ["status"] = "ready" }), deadline.Token);

        var result = await pending;
        Assert.Equal(expectedTool, Text(result["tool"]));

        Assert.Equal("UI_INVOKE_TARGET_CHANGED", Text(result["code"]));
        Assert.Equal("not_invoked", Text(result["outcome"]));
        await observer.AssertClientDisconnectedAsync(deadline.Token);
        Assert.Equal(1, observer.RequestsObserved);
    }

    [Fact]
    public async Task UiObservation_DisposeWithUnconfirmedOwnedHelperDrain_ReportsFailureRetainsOwnerAndAllowsRetry()
    {
        if (!OperatingSystem.IsWindows()) return;

        const BindingFlags members = BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic;
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(
            TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
                Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
        var sessionType = assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeSession", throwOnError: true)!;
        var identityType = assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneTargetIdentity", throwOnError: true)!;
        var constructor = sessionType.GetConstructor(members, binder: null, types: [typeof(Func<Task, Task>)], modifiers: null)!;
        var observe = sessionType.GetMethod("ObserveAsync", members)!;
        var retainedLaunchField = sessionType.GetField("_pendingCleanup", members)!;
        var retainedDrainField = sessionType.GetField("_pendingDrains", members)!;
        var adapter = TestOutputPathResolver.ResolveProcess(RepositoryLayout.ControlledAdapterDirectory, "ControlledDapAdapter");
        Assert.Empty(adapter.Arguments);
        var target = Activator.CreateInstance(identityType, members, binder: null,
            args: [1, "controlled-target", adapter.Command, new string('0', 64), null, null], culture: null)!;
        var drainReached = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        var releaseDrain = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        using var cancel = new CancellationTokenSource();
        async Task HoldDrain(Task drained)
        {
            Assert.True(drained.IsCompletedSuccessfully);
            drainReached.TrySetResult(true);
            await releaseDrain.Task;
        }

        var owner = Assert.IsAssignableFrom<IAsyncDisposable>(constructor.Invoke([(Func<Task, Task>)HoldDrain]));
        Task<JsonObject>? pending = null;
        try
        {
            pending = Assert.IsAssignableFrom<Task<JsonObject>>(observe.Invoke(owner,
            [adapter.Command, target, 1L, 1, 1, (Func<bool>)(() => { cancel.Cancel(); return true; }), cancel.Token]));
            await drainReached.Task.WaitAsync(TimeSpan.FromSeconds(15));
            var result = await pending.WaitAsync(TimeSpan.FromSeconds(15));
            Assert.Equal("UI_DISCOVERY_CLEANUP_UNCONFIRMED", Text(result["code"]));

            var retained = retainedLaunchField.GetValue(owner);
            Assert.NotNull(retained);
            var process = Assert.IsType<System.Diagnostics.Process>(retained.GetType().GetProperty("Process", members)!.GetValue(retained));
            var handle = process.SafeHandle;
            var drains = Assert.IsAssignableFrom<Task>(retainedDrainField.GetValue(owner));
            Assert.True(process.HasExited);
            Assert.False(handle.IsClosed);
            Assert.False(drains.IsCompleted);

            var authorizations = 0;
            var blocked = Assert.IsAssignableFrom<Task<JsonObject>>(observe.Invoke(owner,
            [adapter.Command, target, 1L, 1, 1, (Func<bool>)(() => { authorizations++; return true; }), CancellationToken.None]));
            Assert.Equal("UI_DISCOVERY_CLEANUP_UNCONFIRMED", Text((await blocked.WaitAsync(TimeSpan.FromSeconds(5)))["code"]));
            Assert.Equal(0, authorizations);
            Assert.Same(retained, retainedLaunchField.GetValue(owner));

            await Assert.ThrowsAnyAsync<Exception>(async () => await owner.DisposeAsync().AsTask());
            Assert.Same(retained, retainedLaunchField.GetValue(owner));
            Assert.Same(drains, retainedDrainField.GetValue(owner));
            Assert.False(handle.IsClosed);

            releaseDrain.TrySetResult(true);
            await drains.WaitAsync(TimeSpan.FromSeconds(5));
            await owner.DisposeAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
            Assert.Null(retainedLaunchField.GetValue(owner));
            Assert.True(handle.IsClosed);
        }
        finally
        {
            releaseDrain.TrySetResult(true);
            if (pending is not null)
                await pending.WaitAsync(TimeSpan.FromSeconds(15));
            if (retainedDrainField.GetValue(owner) is Task cleanupDrain)
                await cleanupDrain.WaitAsync(TimeSpan.FromSeconds(5));
            await owner.DisposeAsync().AsTask().WaitAsync(TimeSpan.FromSeconds(5));
        }
    }

    private static JsonObject Request(string operation) => new()
    {
        ["operation"] = operation,
        ["candidate"] = new JsonObject
        {
            ["processId"] = 4242,
            ["windowHandle"] = "0x0000000000001234",
        },
    };

    private static JsonObject Result(string operation) => new()
    {
        ["operation"] = operation,
        ["state"] = "observed",
    };

    private static JsonObject ResponseFor(BridgeRequest request, JsonObject payload, string? nonce = null, string? correlationId = null) => new()
    {
        ["nonce"] = nonce ?? request.Nonce,
        ["correlationId"] = correlationId ?? request.CorrelationId,
        ["response"] = payload,
    };

    private static void AssertAvailable(NativeSceneBridgeCallResult result, string expectedOperation)
    {
        Assert.True(result.IsAvailable);
        Assert.Null(result.Code);
        Assert.NotNull(result.Payload);
        Assert.Equal(expectedOperation, Text(result.Payload!["operation"]));
        Assert.Equal("observed", Text(result.Payload["state"]));
    }

    private static void AssertUnavailable(NativeSceneBridgeCallResult result)
    {
        Assert.False(result.IsAvailable);
        Assert.Equal("OBSERVER_UNAVAILABLE", result.Code);
        Assert.Null(result.Payload);
    }

    private static string Text(JsonNode? node) => Assert.IsAssignableFrom<JsonValue>(node).GetValue<string>();

    private sealed class LocalNamedPipeObserver : IAsyncDisposable
    {
        private readonly NamedPipeServerStream _server;
        private Task? _connection;
        private int _requestsObserved;

        public LocalNamedPipeObserver()
        {
            PipeName = $"native-scene-bridge-{Guid.NewGuid():N}";
            _server = new NamedPipeServerStream(
                PipeName,
                PipeDirection.InOut,
                maxNumberOfServerInstances: 1,
                PipeTransmissionMode.Byte,
                PipeOptions.Asynchronous);
        }

        public string PipeName { get; }
        public int RequestsObserved => _requestsObserved;

        public int RequestsObservedBeforeFirstResponse { get; private set; }

        public bool HasWrittenResponse { get; private set; }

        public async Task<BridgeRequest> ReadRequestAsync(CancellationToken cancellationToken)
        {
            var request = await ReadRequestOrEndAsync(cancellationToken);
            return request ?? throw new EndOfStreamException("The bridge closed its pipe before writing a complete request frame.");
        }

        public async Task<BridgeRequest?> TryReadRequestUntilStoppedAsync(CancellationToken stopToken)
        {
            try
            {
                return await ReadRequestOrEndAsync(stopToken);
            }
            catch (OperationCanceledException) when (stopToken.IsCancellationRequested)
            {
                return null;
            }
        }

        public async Task WriteResponseAsync(JsonObject response, CancellationToken cancellationToken)
        {
            HasWrittenResponse = true;
            await WriteFrameAsync(_server, JsonSerializer.SerializeToUtf8Bytes(response), cancellationToken);
        }

        public async Task WriteResponseLengthAsync(int length, CancellationToken cancellationToken)
        {
            HasWrittenResponse = true;
            var header = new byte[sizeof(int)];
            BinaryPrimitives.WriteInt32LittleEndian(header, length);
            await _server.WriteAsync(header, cancellationToken);
            await _server.FlushAsync(cancellationToken);
        }

        public async Task AssertClientDisconnectedAsync(CancellationToken cancellationToken)
        {
            var buffer = new byte[1];
            var read = await _server.ReadAsync(buffer, cancellationToken);
            Assert.Equal(0, read);
        }

        public ValueTask DisposeAsync()
        {
            _server.Dispose();
            return ValueTask.CompletedTask;
        }

        private async Task<BridgeRequest?> ReadRequestOrEndAsync(CancellationToken cancellationToken)
        {
            await EnsureConnectionAsync(cancellationToken);
            var payload = await ReadFrameOrEndAsync(_server, FakeFrameLimit, cancellationToken);
            if (payload is null)
            {
                return null;
            }

            var document = JsonNode.Parse(payload) as JsonObject
                ?? throw new InvalidDataException("The bridge request frame must be a JSON object.");
            var request = new BridgeRequest(
                Text(document["nonce"]),
                Text(document["correlationId"]),
                document["request"] as JsonObject
                    ?? throw new InvalidDataException("The bridge request frame is missing its JSON object request."));

            _requestsObserved++;
            if (!HasWrittenResponse)
            {
                RequestsObservedBeforeFirstResponse++;
            }

            return request;
        }

        private Task EnsureConnectionAsync(CancellationToken cancellationToken) =>
            _connection ??= _server.WaitForConnectionAsync(cancellationToken);
    }

    private sealed class NativeSceneBridgeClientDriver : IAsyncDisposable
    {
        private const string ProductionAssemblyName = "NetCoreDbg.Mcp.Stateless";
        private const string ClientTypeName = "NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneBridgeClient";

        private readonly IAsyncDisposable _client;
        private readonly object _instance;
        private readonly MethodInfo _sendAsync;

        private NativeSceneBridgeClientDriver(IAsyncDisposable client, object instance, MethodInfo sendAsync)
        {
            _client = client;
            _instance = instance;
            _sendAsync = sendAsync;
        }

        public static NativeSceneBridgeClientDriver Create(string pipeName)
        {
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(
                TestOutputPathResolver.ResolveManagedAssembly(
                    RepositoryLayout.Root,
                    Path.Combine("host", ProductionAssemblyName),
                    ProductionAssemblyName));
            var clientType = assembly.GetType(ClientTypeName, throwOnError: false)
                ?? throw new InvalidOperationException(
                    $"Missing production contract: type '{ClientTypeName}' is absent from '{assembly.Location}'. " +
                    "T017 must implement it without changing this RED suite.");
            var constructor = clientType.GetConstructor(
                BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null,
                types:
                [
                    typeof(string),
                    typeof(TimeSpan),
                    typeof(TimeSpan),
                    typeof(TimeSpan),
                    typeof(int),
                    typeof(int),
                ],
                modifiers: null)
                ?? throw new InvalidOperationException(
                    "NativeSceneBridgeClient must accept pipeName, connect timeout, write timeout, read timeout, maximum request bytes, and maximum response bytes.");
            var sendAsync = clientType.GetMethod(
                "SendAsync",
                BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null,
                types: [typeof(string), typeof(JsonObject), typeof(CancellationToken)],
                modifiers: null)
                ?? throw new InvalidOperationException(
                    "NativeSceneBridgeClient must expose SendAsync(string authorizationNonce, JsonObject request, CancellationToken cancellationToken).");
            var instance = constructor.Invoke(
            [
                pipeName,
                ConnectTimeout,
                WriteTimeout,
                ReadTimeout,
                MaximumRequestBytes,
                MaximumResponseBytes,
            ]);
            var client = instance as IAsyncDisposable
                ?? throw new InvalidOperationException("NativeSceneBridgeClient must implement IAsyncDisposable for bounded pipe cleanup.");

            return new NativeSceneBridgeClientDriver(client, instance, sendAsync);
        }

        public async Task<NativeSceneBridgeCallResult> SendAsync(string authorizationNonce, JsonObject request, CancellationToken cancellationToken)
        {
            var value = await AwaitResultAsync(
                _sendAsync.Invoke(_instance, [authorizationNonce, request, cancellationToken]),
                "NativeSceneBridgeClient.SendAsync");
            var resultType = value.GetType();
            var isAvailable = RequireReadableProperty(resultType, "IsAvailable", typeof(bool));
            var code = RequireReadableProperty(resultType, "Code", typeof(string));
            var payload = RequireReadableProperty(resultType, "Payload", typeof(JsonObject));

            return new NativeSceneBridgeCallResult(
                Assert.IsType<bool>(isAvailable.GetValue(value)),
                code.GetValue(value) as string,
                payload.GetValue(value) as JsonObject);
        }

        public ValueTask DisposeAsync() => _client.DisposeAsync();

        private static async Task<object> AwaitResultAsync(object? pending, string memberName)
        {
            if (pending is null)
            {
                throw new InvalidOperationException($"{memberName} returned null instead of Task<T> or ValueTask<T>.");
            }

            Task task;
            if (pending is Task directTask)
            {
                task = directTask;
            }
            else
            {
                var asTask = pending.GetType().GetMethod("AsTask", Type.EmptyTypes)
                    ?? throw new InvalidOperationException($"{memberName} must return Task<T> or ValueTask<T>.");
                task = asTask.Invoke(pending, []) as Task
                    ?? throw new InvalidOperationException($"{memberName}.AsTask() did not return a Task.");
            }

            await task.ConfigureAwait(false);
            var result = task.GetType().GetProperty("Result", BindingFlags.Instance | BindingFlags.Public)?.GetValue(task);
            return result ?? throw new InvalidOperationException($"{memberName} must return Task<T> or ValueTask<T>.");
        }

        private static PropertyInfo RequireReadableProperty(Type resultType, string name, Type expectedType)
        {
            var property = resultType.GetProperty(name, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)
                ?? throw new InvalidOperationException($"NativeSceneBridgeCallResult is missing readable {name}.");
            if (!property.CanRead || property.PropertyType != expectedType)
            {
                throw new InvalidOperationException($"NativeSceneBridgeCallResult.{name} must be readable {expectedType.Name}.");
            }

            return property;
        }
    }

    private sealed class NativeUiInvokeBridgeClientDriver : IAsyncDisposable
    {
        private readonly IAsyncDisposable _client;
        private readonly MethodInfo _sendAsync;
        private readonly MethodInfo _observeAsync;

        private NativeUiInvokeBridgeClientDriver(IAsyncDisposable client, MethodInfo sendAsync, MethodInfo observeAsync)
        {
            _client = client;
            _sendAsync = sendAsync;
            _observeAsync = observeAsync;
        }

        internal static NativeUiInvokeBridgeClientDriver Create(string pipeName)
        {
            const string assemblyName = "NetCoreDbg.Mcp.Stateless";
            var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(
                TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root, Path.Combine("host", assemblyName), assemblyName));
            var type = assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeBridgeClient", throwOnError: true)!;
            var instance = Activator.CreateInstance(
                type, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null, args: [pipeName, ReadTimeout], culture: null);
            var client = Assert.IsAssignableFrom<IAsyncDisposable>(instance);
            var sendAsync = type.GetMethod("SendAsync", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)
                ?? throw new InvalidOperationException("Missing one-shot invoke transport.");
            var observeAsync = type.GetMethod(
                "ObserveAsync", BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null, types: [typeof(string), typeof(JsonObject), typeof(CancellationToken)], modifiers: null)
                ?? throw new InvalidOperationException("Missing read-only discovery transport.");
            return new NativeUiInvokeBridgeClientDriver(client, sendAsync, observeAsync);
        }

        internal Task<JsonObject> SendAsync(
            string nonce, JsonObject request, CancellationToken cancellationToken, Func<bool>? authorizeDispatch = null) =>
            Assert.IsAssignableFrom<Task<JsonObject>>(
                _sendAsync.Invoke(_client, [nonce, request, authorizeDispatch ?? (Func<bool>)(() => true), cancellationToken]));

        internal Task<JsonObject> SendGridGestureAsync(string nonce, JsonObject request, System.Diagnostics.Process helper, CancellationToken token) =>
            Assert.IsAssignableFrom<Task<JsonObject>>(_client.GetType().GetMethod("SendGridGestureAsync",
                BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(_client, [nonce, request, (Func<bool>)(() => true), helper, token]));

        internal Task<JsonObject> SendActionAsync(string nonce, JsonObject request, CancellationToken token) =>
            Assert.IsAssignableFrom<Task<JsonObject>>(_client.GetType().GetMethod("SendActionAsync",
                BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(_client, [nonce, request, (Func<bool>)(() => true), token]));

        internal Task<JsonObject> ObserveAsync(string nonce, JsonObject request, CancellationToken cancellationToken) =>
            Assert.IsAssignableFrom<Task<JsonObject>>(
                _observeAsync.Invoke(_client, [nonce, request, cancellationToken]));

        internal JsonObject CleanupUnconfirmed(JsonObject previous, bool observed)
        {
            var resultType = _client.GetType().Assembly.GetType(
                "NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeResult", throwOnError: true)!;
            var method = resultType.GetMethod(
                "CleanupUnconfirmed", BindingFlags.Static | BindingFlags.Public | BindingFlags.NonPublic,
                binder: null, types: [typeof(JsonObject), typeof(bool)], modifiers: null)
                ?? throw new InvalidOperationException("Missing invoke cleanup outcome mapper.");
            return Assert.IsAssignableFrom<JsonObject>(method.Invoke(null, [previous, observed]));
        }

        public ValueTask DisposeAsync() => _client.DisposeAsync();
    }

    private sealed record BridgeRequest(string Nonce, string CorrelationId, JsonObject Request);

    private sealed record NativeSceneBridgeCallResult(bool IsAvailable, string? Code, JsonObject? Payload);

    private static async Task<byte[]?> ReadFrameOrEndAsync(Stream stream, int maximumPayloadBytes, CancellationToken cancellationToken)
    {
        var header = new byte[sizeof(int)];
        var firstRead = await stream.ReadAsync(header.AsMemory(0, 1), cancellationToken);
        if (firstRead == 0)
        {
            return null;
        }

        await ReadExactlyAsync(stream, header.AsMemory(firstRead), cancellationToken);
        var length = BinaryPrimitives.ReadInt32LittleEndian(header);
        if (length <= 0 || length > maximumPayloadBytes)
        {
            throw new InvalidDataException($"Pipe frame length {length} is outside 1..{maximumPayloadBytes}.");
        }

        var payload = new byte[length];
        await ReadExactlyAsync(stream, payload, cancellationToken);
        return payload;
    }

    private static async Task WriteFrameAsync(Stream stream, byte[] payload, CancellationToken cancellationToken)
    {
        var header = new byte[sizeof(int)];
        BinaryPrimitives.WriteInt32LittleEndian(header, payload.Length);
        await stream.WriteAsync(header, cancellationToken);
        await stream.WriteAsync(payload, cancellationToken);
        await stream.FlushAsync(cancellationToken);
    }

    private static async Task ReadExactlyAsync(Stream stream, Memory<byte> buffer, CancellationToken cancellationToken)
    {
        var offset = 0;
        while (offset < buffer.Length)
        {
            var read = await stream.ReadAsync(buffer[offset..], cancellationToken);
            if (read == 0)
            {
                throw new EndOfStreamException("Pipe frame ended before all declared bytes were received.");
            }

            offset += read;
        }
    }
}
