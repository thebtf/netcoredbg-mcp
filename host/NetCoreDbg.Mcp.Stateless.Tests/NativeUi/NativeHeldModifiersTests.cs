using System.Diagnostics;
using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeHeldModifiersTests
{
    private const ushort LeftAlt = 0xA4, LeftCtrl = 0xA2, LeftShift = 0xA0;
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;
    private static readonly Type Contract = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless")).GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeHeldModifiers", true)!;

    [Fact]
    public void SeparateRequests_ReadOwnedSetAndOnlyReleaseItsRequestedKeys()
    {
        var packets = new List<(ushort, bool)>();
        var owner = Start(() => true, _ => false, (key, up) => packets.Add((key, up)));

        Assert.Null(Acquire(owner, [LeftCtrl, LeftShift], () => true));
        Assert.Null(Acquire(owner, [LeftCtrl, LeftAlt], () => true));
        Assert.Equal(new[] { "alt", "ctrl", "shift" }, Held(owner));
        Assert.Null(Release(owner, [LeftShift, LeftCtrl]));
        Assert.Equal(new[] { "alt" }, Held(owner));
        Assert.Null(Release(owner, null));
        Assert.Empty(Held(owner));
        Assert.Equal(new[] { (LeftCtrl, false), (LeftShift, false), (LeftAlt, false),
            (LeftCtrl, true), (LeftShift, true), (LeftAlt, true) }, packets);
    }

    [Fact]
    public void Acquire_WhenAnExternalKeyIsAlreadyDown_SendsNothingAndDoesNotAdoptIt()
    {
        var packets = new List<(ushort, bool)>();
        const ushort ctrlState = 0x11;
        var owner = Start(() => true, key => key == ctrlState, (key, up) => packets.Add((key, up)));

        Assert.NotNull(Acquire(owner, [LeftAlt, LeftCtrl], () => true));
        Assert.Null(Release(owner, null));
        Assert.Empty(packets);
    }

    [Fact]
    public void CancelAfterFirstDown_ReleasesOnlyTheNewlyInsertedPrefix()
    {
        var packets = new List<(ushort, bool)>();
        var live = true;
        var owner = Start(() => true, _ => false, (key, up) =>
        {
            packets.Add((key, up));
            if (key == LeftCtrl && !up) live = false;
        });
        Assert.Null(Acquire(owner, [LeftShift], () => live));

        Assert.NotNull(Acquire(owner, [LeftCtrl, LeftAlt], () => live));
        Assert.Equal(new[] { (LeftShift, false), (LeftCtrl, false), (LeftCtrl, true) }, packets);
        Assert.Equal(new[] { "shift" }, Held(owner));
    }

    [Fact]
    public void ReleaseWithForeignForeground_EmitsNoPacketAndCanStillReleaseOnTheOriginal()
    {
        var packets = new List<(ushort, bool)>();
        var originalForeground = true;
        var owner = Start(() => originalForeground, _ => false, (key, up) => packets.Add((key, up)));
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        originalForeground = false;

        Assert.NotNull(Release(owner, null));
        Assert.Equal(new[] { (LeftCtrl, false) }, packets);
        Assert.Equal(new[] { "ctrl" }, Held(owner));
        originalForeground = true;
        Assert.Null(Release(owner, null));
        Assert.Equal(new[] { (LeftCtrl, false), (LeftCtrl, true) }, packets);
        Assert.Empty(Held(owner));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void Retire_OnlyTerminalLossAllowsStoppingWithoutAnUnsafeKeyUp(bool originalGone)
    {
        var foreground = true;
        var packets = new List<(ushort, bool)>();
        var owner = Start(() => foreground, _ => false, (key, up) => packets.Add((key, up)), () => originalGone);
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        foreground = false;

        var outcome = Contract.GetMethod("Retire", Instance)!.Invoke(owner, null)!;

        Assert.Equal(originalGone, outcome.GetType().GetProperty("Blocker")!.GetValue(outcome) is null);
        Assert.Equal(originalGone, outcome.GetType().GetProperty("Warning")!.GetValue(outcome) is string);
        Assert.Equal(new[] { (LeftCtrl, false) }, packets);
        Assert.Equal(originalGone ? Array.Empty<string>() : new[] { "ctrl" }, Held(owner));
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task RetirementCannotReleaseCtrlWhileAnAdmittedWindowOperationCanStillDispatch(bool force)
    {
        var packets = new List<(ushort, bool)>();
        var owner = Start(() => true, _ => false, (key, up) => packets.Add((key, up)));
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        await using var registry = SeedRegistry(owner, out var scope);
        Assert.True((bool)scope.GetType().GetMethod("TryEnter", Instance)!.Invoke(scope, null)!);
        var retirement = (CancellationToken)scope.GetType().GetProperty("Retirement", Instance)!.GetValue(scope)!;
        var retire = registry.GetType().GetMethod("RetireLegacyWpfScope", Instance, [typeof(string).MakeByRefType(), typeof(bool)])!;
        try
        {
            Assert.NotNull(retire.Invoke(registry, [null, force]));
            Assert.Equal(force, retirement.IsCancellationRequested);
            Assert.Equal(new[] { (LeftCtrl, false) }, packets);
            Assert.Equal(new[] { "ctrl" }, Held(owner));
        }
        finally { scope.GetType().GetMethod("Exit", Instance)!.Invoke(scope, null); }
        Assert.Null(retire.Invoke(registry, [null, false]));
        Assert.True(retirement.IsCancellationRequested);
        Assert.Equal(new[] { (LeftCtrl, false), (LeftCtrl, true) }, packets);
    }

    [Theory]
    [InlineData("stop_debug", false)]
    [InlineData("stop_debug", true)]
    [InlineData("cleanup_processes", false)]
    [InlineData("cleanup_processes", true)]
    [InlineData("restart_debug", true)]
    [InlineData("terminate_debug", true)]
    public async Task LifecycleResultKeepsTerminalReceiverWarningRegardlessOfDebuggerOutcome(string tool, bool missingSlot)
    {
        var packets = new List<(ushort, bool)>();
        var originalGone = false;
        var owner = Start(() => !originalGone, _ => false, (key, up) => packets.Add((key, up)), () => originalGone);
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        await using var registry = SeedRegistry(owner, out _);
        if (missingSlot) registry.GetType().GetField("_legacySessionId", Instance)!.SetValue(registry, "held-session");
        originalGone = true;

        var arguments = new JsonObject();
        if (tool == "cleanup_processes") arguments["force"] = true;
        if (tool == "restart_debug")
        {
            arguments["rebuild"] = false;
            registry.GetType().GetField("_legacyLaunchConfig", Instance)!.SetValue(registry,
                new Dictionary<string, JsonElement>());
        }
        var result = await CallLegacy(registry, tool, arguments);

        var body = result.StructuredContent!.Value;
        Assert.False(result.IsError == true);
        Assert.Equal(missingSlot, body.TryGetProperty("error", out _));
        var warning = body.GetProperty("modifier_cleanup_warning").GetString();
        Assert.StartsWith("Held modifier cleanup is unconfirmed (ctrl).", warning, StringComparison.Ordinal);
        Assert.Contains(warning!, body.GetProperty("message").GetString(), StringComparison.Ordinal);
        Assert.Equal(new[] { (LeftCtrl, false) }, packets);
        Assert.Empty(Held(owner));
    }

    [Theory]
    [InlineData("ui_bring_to_front")]
    [InlineData("ui_release_modifiers")]
    public async Task ExpiredOwnerCanReachRecoveryWhileAnotherOwnerCannotDrainOrAdoptCtrl(string tool)
    {
        var packets = new List<(ushort, bool)>();
        var foreground = true;
        var owner = Start(() => foreground, _ => false, (key, up) => packets.Add((key, up)));
        Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        await using var registry = SeedRegistry(owner, out var scope);
        var type = registry.GetType();
        type.GetField("_legacySessionId", Instance)!.SetValue(registry, "held-session");
        type.GetField("_legacyHasOwner", Instance)!.SetValue(registry, true);
        type.GetField("_legacyOwner", Instance)!.SetValue(registry, "original");
        var activity = type.GetField("_legacyOwnerActivity", Instance)!;
        var expired = Stopwatch.GetTimestamp() - Stopwatch.Frequency * 86_400 * 30;
        activity.SetValue(registry, expired);
        foreground = false;
        JsonObject Args() => tool == "ui_release_modifiers" ? new() { ["modifiers"] = "all" } : new();
        try
        {
            var original = await CallLegacy(registry, tool, Args(), "original");
            Assert.Equal("An owned local launch is required.", original.StructuredContent!.Value.GetProperty("error").GetString());
            Assert.Same(scope, type.GetField("_legacyWpfScope", Instance)!.GetValue(registry));

            // Regaining foreground does not let a different mux owner implicitly release the key.
            foreground = true;
            activity.SetValue(registry, expired);
            var foreign = await CallLegacy(registry, tool, Args(), "foreign");
            Assert.Equal("Debug session is owned by another agent.", foreign.StructuredContent!.Value.GetProperty("error").GetString());
            Assert.Equal(new[] { (LeftCtrl, false) }, packets);
            Assert.Equal(new[] { "ctrl" }, Held(owner));
        }
        finally { foreground = true; }
    }

    [Theory]
    [InlineData(false, false, true)]
    [InlineData(true, true, true)]
    [InlineData(true, false, false)]
    public async Task HeldInputAdmissionDoesNotWaitForRegistryLifetimeLock(bool leased, bool foreground, bool allowed)
    {
        var canReceive = true;
        var owner = Start(() => canReceive, _ => false, (_, _) => { });
        if (leased) Assert.Null(Acquire(owner, [LeftCtrl], () => true));
        await using var registry = SeedRegistry(owner, out var scope);
        var type = registry.GetType();
        if (!leased) type.GetField("_heldModifierLease", Instance)!.SetValue(registry, null);
        canReceive = foreground;
        var lifetimeGate = type.GetField("_lifetimeGate", Instance)!.GetValue(registry)!;
        var matches = type.GetMethod("HeldInputMatches", Instance)!;
        var entered = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        using var release = new ManualResetEventSlim();
        var holder = Task.Run(() =>
        {
            lock (lifetimeGate)
            {
                entered.SetResult();
                release.Wait();
            }
        });
        var timeout = TimeSpan.FromSeconds(5);
        try
        {
            await entered.Task.WaitAsync(timeout);
            var check = Task.Run(() => (bool)matches.Invoke(registry, [scope])!);
            Assert.Equal(allowed, await check.WaitAsync(timeout));
        }
        finally
        {
            release.Set();
            await holder.WaitAsync(timeout);
            canReceive = true;
        }
    }

    private static IAsyncDisposable SeedRegistry(object owner, out object scope)
    {
        var type = Contract.Assembly.GetType("NetCoreDbg.Mcp.Stateless.Program", true)!
            .GetNestedType("DebugSessionRegistry", BindingFlags.NonPublic)!;
        var registry = (IAsyncDisposable)type.GetConstructor(Instance, [typeof(string), typeof(string), typeof(string)])!
            .Invoke([null, null, null]);
        scope = Activator.CreateInstance(type.GetNestedType("LegacyWpfScope", BindingFlags.NonPublic)!,
            Instance | BindingFlags.Public, null, ["held-session", "original"], null)!;
        type.GetField("_legacyWpfScope", Instance)!.SetValue(registry, scope);
        var lease = type.GetField("_heldModifierLease", Instance)!;
        var constructor = Assert.Single(lease.FieldType.GetConstructors(Instance | BindingFlags.Public));
        var recipient = Activator.CreateInstance(constructor.GetParameters()[2].ParameterType);
        lease.SetValue(registry, constructor.Invoke([scope, owner, recipient]));
        return registry;
    }

    private static async Task<CallToolResult> CallLegacy(IAsyncDisposable registry, string tool, JsonObject arguments, string? mux = null)
    {
        await using var server = McpServer.Create(new StreamServerTransport(new MemoryStream(), new MemoryStream()), new McpServerOptions());
        var parameters = new CallToolRequestParams
        {
            Name = tool,
            Arguments = arguments.ToDictionary(static pair => pair.Key, static pair => JsonSerializer.SerializeToElement(pair.Value)),
            Meta = mux is null ? null : new JsonObject { ["muxSessionId"] = mux },
        };
        var request = new JsonRpcRequest { Id = new RequestId(1), Method = "tools/call", Params = JsonSerializer.SerializeToNode(parameters) };
        var context = new RequestContext<CallToolRequestParams>(server, request, parameters);
        return await (ValueTask<CallToolResult>)registry.GetType().GetMethod("CallLegacyAsync", Instance)!.Invoke(registry, [context, CancellationToken.None])!;
    }

    private static object Start(Func<bool> canReceive, Func<ushort, bool> down, Action<ushort, bool> send,
        Func<bool>? recipientGone = null) =>
        Activator.CreateInstance(Contract, Instance | BindingFlags.Public, null, [canReceive, down, send, recipientGone ?? (() => false)], null)!;

    private static object? Acquire(object owner, ushort[] requested, Func<bool> current) =>
        Contract.GetMethod("Acquire", Instance)!.Invoke(owner, [requested, current]);

    private static object? Release(object owner, ushort[]? requested) =>
        Contract.GetMethod("ReleaseOwned", Instance)!.Invoke(owner, [requested, null, 0]);

    private static string[] Held(object owner) => ((JsonObject)Contract.GetMethod("Snapshot", Instance)!
        .Invoke(owner, ["ui_get_held_modifiers"])!)["modifiers"]!.AsArray().Select(item => item!.GetValue<string>()).ToArray();
}
