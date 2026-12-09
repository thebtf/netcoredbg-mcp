using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeKeySequenceTests
{
    private static readonly Type Contract = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless")).GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeKeySequence", true)!;

    private static bool Read(Dictionary<string, JsonElement> arguments, out JsonObject sequence, out JsonObject invalid)
    {
        object?[] parameters = [arguments, null, null];
        var accepted = (bool)Contract.GetMethod("TryRead", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, parameters)!;
        sequence = Assert.IsType<JsonObject>(parameters[1]);
        invalid = Assert.IsType<JsonObject>(parameters[2]);
        return accepted;
    }

    private static bool IsReport(JsonObject request, JsonObject report) =>
        (bool)Contract.GetMethod("IsReport", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [request, report])!;

    [Theory]
    [InlineData("""{"modifiers":["control"],"keys":"ENTER"}""", "keys", "invalid_field")]
    [InlineData("""{"modifiers":["control"],"keys":["ENTER"]}""", "control", "invalid_modifier")]
    [InlineData("""{"modifiers":[],"keys":["NUMPADDEL"]}""", "NUMPADDEL", "invalid_key")]
    public void PublicValidation_RefusesWithoutAdmittingInput(string json, string unexpected, string field)
    {
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(json)!;
        Assert.False(Read(arguments, out _, out var invalid));
        Assert.Equal(unexpected, (string?)invalid[field]);
        Assert.Equal(0, (int?)invalid["sent_count"]);
    }

    [Theory]
    [InlineData("after-pair", "FAIL", "F8", "ctrl", "original:ctrl:down,original:F8:down,original:F8:up")]
    [InlineData("after-down", "FAIL", "F8", "ctrl,F8", "original:ctrl:down,original:F8:down")]
    [InlineData("cancel", "FAIL", "F8", "", "original:ctrl:down,original:shift:down,original:F8:down,original:F8:up,original:shift:up,original:ctrl:up")]
    [InlineData("pre-existing", "PASS", "F8", "", "original:F8:down,original:F8:up")]
    [InlineData("submenu", "PASS", "ENTER", "", "original:ctrl:down,original:ENTER:down,original:ENTER:up,original:ctrl:up")]
    [InlineData("control-changed", "FAIL", "F8", "", "original:ctrl:down,original:F8:down,original:F8:up,original:ctrl:up")]
    public async Task Dispatch_ReportsAcceptedPrefixAndNeverReleasesIntoDecoy(string scenario, string status,
        string prefix, string remaining, string packets)
    {
        using var cancellation = new CancellationTokenSource();
        var sent = new List<string>();
        var down = new HashSet<string>();
        if (scenario == "pre-existing") down.Add("ctrl");
        var receiver = "original";
        var controlFocused = true;
        var bridge = Contract.Assembly.GetType("FlaUIBridge.Commands.ScopedKeyDispatch", true)!;
        Func<Task> admit = () => receiver == "original" && controlFocused ? Task.CompletedTask :
            Task.FromException(new InvalidOperationException("Exact focus lost."));
        Func<Task<bool>> releaseAuthority = () => Task.FromResult(receiver == "original");
        Func<string, bool> isDown = down.Contains;
        Action<string, bool> send = (name, up) =>
        {
            sent.Add($"{receiver}:{name}:{(up ? "up" : "down")}");
            if (up) down.Remove(name);
            else down.Add(name);
            if (scenario == "after-down" && name == "F8" && !up) receiver = "decoy";
            if (!up && name == "ENTER") controlFocused = false;
            if (up && name == "F8")
            {
                if (scenario == "after-pair") receiver = "decoy";
                if (scenario == "cancel") cancellation.Cancel();
                if (scenario == "control-changed") controlFocused = false;
            }
        };
        var keys = scenario switch { "submenu" => new[] { "ENTER" }, "after-down" or "pre-existing" => ["F8"], _ => ["F8", "F9"] };
        string[] modifiers = scenario == "cancel" ? ["ctrl", "shift"] : ["ctrl"];
        var result = await (Task<JsonObject>)bridge.GetMethod("DispatchAsync", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null,
            [modifiers, keys, new JsonObject(), admit, releaseAuthority, isDown, send, cancellation.Token])!;
        Assert.Equal(status, (string?)result["status"]);
        Assert.Equal(prefix, Names(result["sent_keys"]));
        Assert.Equal(remaining, Names(result["unreleased_keys"]));
        Assert.Equal(string.IsNullOrEmpty(remaining), (bool?)result["release_result"]?["released"]);
        Assert.Equal(packets, string.Join(',', sent));
    }

    private static readonly BindingFlags Instance = BindingFlags.NonPublic | BindingFlags.Public | BindingFlags.Instance;

    private static (JsonObject Sequence, JsonObject Window, JsonObject Reply) InterruptedTerminal()
    {
        var sequence = JsonNode.Parse("""{"modifiers":["ctrl"],"keys":["NUMPADENTER"]}""")!.AsObject();
        var window = JsonNode.Parse("""{"hwnd":"123","runtimeId":[42,123]}""")!.AsObject();
        var reply = JsonNode.Parse("""
            {"status":"complete","data":{"sent_keys":["NUMPADENTER"],"unreleased_keys":["ctrl","NUMPADENTER"],
            "final_held_modifiers":["ctrl"]},"releaseDebt":{"window":{"hwnd":"123","runtimeId":[42,123]},"threadId":17,
            "keys":[{"name":"ctrl","scan":29,"extended":false},{"name":"NUMPADENTER","scan":28,"extended":true}]}}
            """)!.AsObject();
        return (sequence, window, reply);
    }

    private static object ReadDebt(JsonObject sequence, JsonObject window, JsonObject reply) =>
        Contract.GetMethod("ReadDebt", BindingFlags.NonPublic | BindingFlags.Static)!.Invoke(null, [sequence, window, (uint)17, reply])!;

    private static Task Recover(object release, bool authorized, bool settled, Func<Task<bool>> pinCurrent, Func<bool> foreground,
        Action<string, ushort, bool> send) =>
        (Task)release.GetType().GetMethod("RecoverAsync", Instance)!.Invoke(release, [authorized, settled, pinCurrent, foreground, send])!;

    [Fact]
    public async Task Recovery_RequiresOwnerAndSettlementAndRevalidatesBeforeEachEncodedUp()
    {
        var (sequence, window, reply) = InterruptedTerminal();
        var release = ReadDebt(sequence, window, reply);
        var sent = new List<string>();
        var originalInForeground = false;
        var originalPinCurrent = true;
        Action<string, ushort, bool> send = (name, scan, extended) =>
        {
            sent.Add($"{name}:{scan}:{extended}");
            originalInForeground = false;
        };
        Task Try(bool authorized = true, bool settled = true) => Recover(release, authorized, settled,
            () => Task.FromResult(originalPinCurrent), () => originalInForeground, send);
        await Try();
        originalInForeground = true;
        await Try(authorized: false);
        await Try(settled: false);
        originalPinCurrent = false;
        await Try();
        Assert.Empty(sent);
        originalPinCurrent = true;
        await Try();
        Assert.Equal(["NUMPADENTER:28:True"], sent);
        originalInForeground = true;
        await Try();
        Assert.Equal(["NUMPADENTER:28:True", "ctrl:29:False"], sent);
        originalInForeground = true;
        await Try();
        Assert.Equal(["NUMPADENTER:28:True", "ctrl:29:False"], sent);
    }

    [Fact]
    public void Retirement_RefusesForLiveOwnerAndWarnsWhenOriginalIsGone()
    {
        var (sequence, window, reply) = InterruptedTerminal();
        var release = ReadDebt(sequence, window, reply);
        var retire = release.GetType().GetMethod("Retire", Instance)!;
        var live = retire.Invoke(release, [true, false])!;
        var unsettled = retire.Invoke(release, [false, true])!;
        var gone = retire.Invoke(release, [true, true])!;
        Assert.NotNull(live.GetType().GetProperty("Blocker", Instance)!.GetValue(live));
        Assert.NotNull(unsettled.GetType().GetProperty("Blocker", Instance)!.GetValue(unsettled));
        Assert.Null(gone.GetType().GetProperty("Blocker", Instance)!.GetValue(gone));
        var warning = Assert.IsType<string>(gone.GetType().GetProperty("Warning", Instance)!.GetValue(gone));
        Assert.Contains("unconfirmed for ctrl, NUMPADENTER", warning);
        Assert.Contains("No compensating key up", warning);
    }

    [Theory]
    [InlineData("missing")]
    [InlineData("thread")]
    [InlineData("pin")]
    [InlineData("encoding")]
    [InlineData("order")]
    public async Task InvalidTerminalFrame_DoesNotBecomeKnownReleaseDebt(string change)
    {
        var (sequence, window, reply) = InterruptedTerminal();
        var debt = reply["releaseDebt"]!;
        switch (change)
        {
            case "missing": reply.Remove("releaseDebt"); break;
            case "thread": debt["threadId"] = 18; break;
            case "pin": debt["window"]!["hwnd"] = "132"; break;
            case "encoding": debt["keys"]![1]!["extended"] = false; break;
            case "order":
                var keys = debt["keys"]!.AsArray();
                (keys[0], keys[1]) = (keys[1]!.DeepClone(), keys[0]!.DeepClone());
                break;
        }
        var release = ReadDebt(sequence, window, reply);
        Assert.False((bool)release.GetType().GetProperty("Known", Instance)!.GetValue(release)!);
        var sent = new List<string>();
        await Recover(release, true, true, () => Task.FromResult(true), () => true, (name, _, _) => sent.Add(name));
        Assert.Empty(sent);
    }

    private static string Names(JsonNode? node) => string.Join(',', node!.AsArray().Select(value => (string?)value));

    [Fact]
    public void InterruptedReply_OnlyAcceptsTheRequestedOrderedPrefix()
    {
        var arguments = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(
            """{"modifiers":[" SHIFT ","shift"],"keys":["{numpadenter}","ENTER","é"],"automation_id":"exact"}""")!;
        Assert.True(Read(arguments, out var sequence, out _));
        var request = new JsonObject { ["keySequence"] = sequence };
        var report = JsonNode.Parse("""
            {"status":"FAIL","reason":"focus changed","sent_count":1,"sent_keys":["NUMPADENTER"],
            "held_modifiers_during_sequence":["shift"],"focused":{},"unreleased_keys":[],"final_held_modifiers":[],
            "release_result":{"released":true,"modifiers":[]}}
            """)!.AsObject();
        Assert.True(IsReport(request, report));
        report["sent_keys"] = new JsonArray("ENTER");
        Assert.False(IsReport(request, report));
        report["sent_keys"] = new JsonArray("NUMPADENTER");
        report["status"] = "PASS";
        Assert.False(IsReport(request, report));
    }
}
