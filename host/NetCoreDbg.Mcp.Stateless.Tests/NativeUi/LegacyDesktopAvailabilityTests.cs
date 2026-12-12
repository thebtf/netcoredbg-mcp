using System.Collections;
using System.Reflection;
using System.Runtime.CompilerServices;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using ModelContextProtocol.Server;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class LegacyDesktopAvailabilityTests
{
    private const string Unavailable = "UI_DESKTOP_BACKEND_UNAVAILABLE";
    private const BindingFlags Instance = BindingFlags.Instance | BindingFlags.NonPublic;
    private static readonly Assembly Host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"));
    private static readonly Type Registry = Host.GetType("NetCoreDbg.Mcp.Stateless.Program+DebugSessionRegistry", true)!;

    [Theory]
    [InlineData("ui_get_held_modifiers", "{}")]
    [InlineData("ui_get_window_tree", "{}")]
    [InlineData("ui_resize_window", """{"width":640,"height":480}""")]
    [InlineData("ui_clipboard_read", "{}")]
    [InlineData("ui_wait_for", """{"automation_id":"OwnedField"}""")]
    [InlineData("ui_toggle", """{"xpath":"//*[@AutomationId='OwnedField']"}""")]
    public async Task DesktopRequest_ActiveConsoleSession_ReportsUnavailable(string tool, string arguments)
    {
        await using var target = new ToolSession(active: true);

        var reply = await target.CallAsync(tool, arguments);

        Assert.Equal(("running", Unavailable, "The desktop UI backend is available only on Windows."),
            (Text(reply, "state"), Text(reply, "code"), Text(reply, "error")));
    }

    [Fact]
    public async Task Invoke_AfterUnavailableFind_ReportsUnavailableRatherThanInventingASelection()
    {
        await using var target = new ToolSession(active: true);
        const string selector = """{"automation_id":"OwnedField"}""";
        var find = await target.CallAsync("ui_find_element", selector);
        var invoke = await target.CallAsync("ui_invoke", selector);

        Assert.Equal((Unavailable, Unavailable), (Text(find, "code"), Text(invoke, "code")));
    }

    [Theory]
    [InlineData("""{"path":"/tmp/owned/dialog.txt"}""")]
    [InlineData("""{"path":"/tmp/owned/dialog.txt","accept_button":"Save"}""")]
    public async Task FileDialog_OwnedPosixPath_ReportsNoDispatch(string arguments)
    {
        await using var target = new ToolSession(active: true);

        var reply = await target.CallAsync("ui_file_dialog", arguments);
        var receipt = reply.GetProperty("data");

        Assert.Equal((Unavailable, "not_dispatched", "not_attempted"),
            (Text(reply, "code"), Text(receipt, "input_status"), Text(receipt, "application_outcome")));
    }

    [Fact]
    public async Task TextWrite_ProviderValueWithNoDesktopBackend_ReportsNoEffect()
    {
        await using var target = new ToolSession(active: true);

        var reply = await target.CallAsync("ui_text",
            """{"action":"set_text","replacement_mode":"provider_value","automation_id":"OwnedField","text":"new"}""");
        var data = reply.GetProperty("data");

        Assert.Equal((Unavailable, "BLOCKED", "not_started", "desktop_ui_backend_unavailable", false),
            (Text(reply, "code"), Text(data, "status"), Text(data, "effect_state"), Text(data, "reason"), data.GetProperty("verified").GetBoolean()));
    }

    [Theory]
    [InlineData("ui_get_held_modifiers", "{}", false, "error", "No debug session is active. Start debugging first.")]
    [InlineData("ui_hold_modifiers", """{"modifiers":["space"]}""", true, "error", "Unknown modifier names: space. Accepted values: alt, ctrl, shift, win")]
    [InlineData("ui_resize_window", """{"width":0,"height":480}""", true, "error", "width must be positive, got 0")]
    [InlineData("ui_file_dialog", """{"path":"/tmp/owned/dialog.txt","accept_button":" "}""", true, "error", "accept_button is required")]
    [InlineData("ui_file_dialog", """{"path":"/tmp/owned/"}""", true, "error", "path must be a full Windows file path, not a device or directory")]
    [InlineData("ui_send_keys", """{"automation_id":"OwnedField","keys":"{"}""", true, "error", "Unclosed brace at position 0")]
    [InlineData("ui_click_annotated", """{"element_id":1}""", true, "error", "No annotation data. Call ui_take_annotated_screenshot first.")]
    [InlineData("ui_drag", """{"from_automation_id":"Source","to_automation_id":"Destination"}""", true, "error", "Drag endpoints are not verified. For AutomationIds, refresh the selected window tree first.")]
    [InlineData("ui_query", """{"fields":["name"]}""", true, "reason", "unknown UI fields")]
    [InlineData("ui_monitor_poll", """{"monitor_id":"missing"}""", true, "reason", "event buffer not found")]
    [InlineData("ui_diff", """{"before":"missing1","after":"missing2","fields":["focus"]}""", true, "reason", "snapshot not found")]
    [InlineData("ui_text", """{"action":"set_text","automation_id":"OwnedField","text":"new"}""", true, "reason", "replacement_mode_required")]
    public async Task DesktopIndependentRefusal_MissingBackend_PreservesSpecificReply(
        string tool, string arguments, bool active, string field, string expected)
    {
        await using var target = new ToolSession(active);

        var reply = await target.CallAsync(tool, arguments);

        Assert.Equal((null, expected), (Text(reply, "code"), Text(field == "error" ? reply : reply.GetProperty("data"), field)));
    }

    [Fact]
    public async Task ListDebuggerSnapshots_MissingDesktopBackend_RemainsAvailable()
    {
        await using var target = new ToolSession(active: true);

        var reply = await target.CallAsync("list_snapshots", "{}");

        Assert.Empty(reply.GetProperty("data").GetProperty("snapshots").EnumerateArray());
    }

    [Fact]
    public async Task HeldModifiers_WindowsWithoutBridge_ReturnsEmptyLedger()
    {
        await using var target = new ToolSession(active: true, desktopAvailable: true);

        var reply = await target.CallAsync("ui_get_held_modifiers", "{}");

        Assert.Empty(reply.GetProperty("data").GetProperty("modifiers").EnumerateArray());
    }

    [Theory]
    [InlineData("""{"path":"C:\\owned\\dialog.txt"}""", "The packaged provider is required for an owned file dialog.")]
    [InlineData("""{"path":"/tmp/owned/dialog.txt"}""", "path must be a full Windows file path, not a device or directory")]
    public async Task FileDialog_WindowsWithoutBridge_PreservesSpecificRefusal(string arguments, string expected)
    {
        await using var target = new ToolSession(active: true, desktopAvailable: true);

        var reply = await target.CallAsync("ui_file_dialog", arguments);
        var receipt = reply.GetProperty("data");

        Assert.Equal((null, expected, "not_dispatched", "not_attempted"),
            (Text(reply, "code"), Text(reply, "error"), Text(receipt, "input_status"), Text(receipt, "application_outcome")));
    }

    private static string? Text(JsonElement reply, string field) => reply.TryGetProperty(field, out var value) ? value.GetString() : null;

    private sealed class ToolSession : IAsyncDisposable
    {
        private const string Id = "console-session";
        private readonly IAsyncDisposable _registry;
        private readonly IAsyncDisposable? _binding;

        internal ToolSession(bool active, bool desktopAvailable = false)
        {
            _registry = (IAsyncDisposable)Registry.GetConstructor(Instance, [typeof(string), typeof(string), typeof(string)])!
                .Invoke([null, null, null]);
            Registry.GetField("_desktopUiAvailable", Instance)!.SetValue(_registry, desktopAvailable);
            if (!active) return;

            var sessionType = Host.GetType("NetCoreDbg.Mcp.Stateless.DebugAdapter.NetCoreDbgSession", true)!;
            var session = RuntimeHelpers.GetUninitializedObject(sessionType);
            sessionType.GetField("_stateGate", Instance)!.SetValue(session, new object());
            sessionType.GetField("_state", Instance)!.SetValue(session,
                sessionType.GetField("LegacyLaunchRunningState", BindingFlags.Static | BindingFlags.NonPublic)!.GetValue(null));
            sessionType.GetField("_readerTask", Instance)!.SetValue(session, Task.CompletedTask);
            _binding = (IAsyncDisposable)Host.GetType("NetCoreDbg.Mcp.Stateless.NativeScene.NativeSceneSessionBinding", true)!
                .GetConstructor(Instance, [typeof(string), typeof(string), typeof(string), typeof(bool)])!.Invoke([Id, null, null, false]);
            var slot = Assert.Single(Registry.GetNestedType("SessionSlot", BindingFlags.NonPublic)!.GetConstructors(Instance))
                .Invoke([TimeSpan.FromSeconds(1), (Func<CancellationToken, Task>)(_ => Task.CompletedTask),
                    (Func<ValueTask>)(() => ValueTask.CompletedTask), (Action)(() => { }), null, null]);
            Entries("_sessions").Add(Id, session);
            Entries("_slots").Add(Id, slot);
            Entries("_nativeSceneBindings").Add(Id, _binding);
            Registry.GetField("_legacySessionId", Instance)!.SetValue(_registry, Id);
        }

        internal async Task<JsonElement> CallAsync(string tool, string arguments)
        {
            await using var server = McpServer.Create(new StreamServerTransport(new MemoryStream(), new MemoryStream()), new McpServerOptions());
            var parameters = new CallToolRequestParams
            {
                Name = tool,
                Arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(arguments)!,
            };
            var request = new JsonRpcRequest { Id = new RequestId(1), Method = "tools/call", Params = JsonSerializer.SerializeToNode(parameters) };
            var context = new RequestContext<CallToolRequestParams>(server, request, parameters);
            var reply = await (ValueTask<CallToolResult>)Registry.GetMethod("CallLegacyAsync", Instance)!
                .Invoke(_registry, [context, CancellationToken.None])!;
            return Assert.IsType<JsonElement>(reply.StructuredContent);
        }

        public async ValueTask DisposeAsync()
        {
            Entries("_sessions").Remove(Id);
            Entries("_nativeSceneBindings").Remove(Id);
            await _registry.DisposeAsync();
            if (_binding is not null) await _binding.DisposeAsync();
        }

        private IDictionary Entries(string name) => (IDictionary)Registry.GetField(name, Instance)!.GetValue(_registry)!;
    }
}
