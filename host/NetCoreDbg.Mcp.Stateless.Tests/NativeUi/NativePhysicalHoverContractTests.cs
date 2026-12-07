using System.Reflection;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativePhysicalHoverContractTests
{
    private static readonly Type Hover = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativePhysicalClick", true)!;

    [Theory]
    [InlineData("{}", 5000)]
    [InlineData("""{"timeout_ms":1,"xpath":"//Button[1]","root_id":"Scope"}""", 1)]
    [InlineData("""{"timeout_ms":30000,"control_type":"Button","name":"Target"}""", 30000)]
    [InlineData("""{"timeout_ms":0}""", 0)]
    [InlineData("""{"timeout_ms":30001}""", 0)]
    [InlineData("""{"timeout_ms":3.0}""", 0)]
    [InlineData("""{"timeout_ms":true}""", 0)]
    [InlineData("""{"x":10}""", 0)]
    public void UnsupportedBackendRetainsThePublicSelectorAndDeadline(string json, int timeout)
    {
        var args = Parse(json);
        var hover = Invoke("ReadHover", args);
        if (timeout == 0)
        {
            Assert.Null(hover);
            return;
        }
        var body = Assert.IsType<JsonObject>(Invoke("HoverUnsupported", hover));
        Assert.Equal("BLOCKED", (string?)body["status"]);
        Assert.Equal("pywinauto", (string?)body["backend"]);
        Assert.Equal(timeout, (int?)body["requested"]?["timeout_ms"]);
        args.Remove("timeout_ms");
        Assert.True(JsonNode.DeepEquals(args, body["requested"]?["selector"]));
    }

    [Theory]
    [InlineData(null, "null", true)]
    [InlineData("click", "true", false)]
    [InlineData("focusUnchanged", "false", false)]
    [InlineData("focusAfter", "{}", false)]
    [InlineData("foregroundHwndAfter", "88", false)]
    [InlineData("actualPointer", """{"x":-9,"y":31}""", false)]
    [InlineData("targetRect", """{"x":10,"y":30,"width":5,"height":5}""", false)]
    [InlineData("hitRelation", "\"unrelated\"", false)]
    [InlineData("elapsedMs", "5001", false)]
    public void CompletionRequiresTheActualSignedPointAndAnUnchangedFocus(string? field, string value, bool accepted)
    {
        var window = Parse("""{"hwnd":"98","runtimeId":[7,1]}""");
        var request = Parse("""{"processId":41,"hoverSelector":{"automation_id":"Target"}}""");
        request["selectedWindow"] = window.DeepClone();
        var permit = Parse("""{"point":{"x":-10,"y":31},"receiver":98,"elementRuntimeId":[7,2],"resolvedSelector":{"criterion":"automationId","automationId":"Target"}}""");
        var data = Parse("""
            {"status":"PASS","phase":"complete","pointerMutationState":"moved","timeoutMs":5000,"elapsedMs":50,
             "targetRootHwnd":98,"targetProcessId":41,"foregroundHwndBefore":98,"foregroundHwndAfter":98,"foregroundVerified":true,
             "target":{"automationId":"Target"},"targetRect":{"x":-12,"y":29,"width":5,"height":5},"matchCount":1,
             "resolvedSelector":{"criterion":"automationId","automationId":"Target"},"requestedPoint":{"x":-10,"y":31},
             "actualPointer":{"x":-10,"y":31},"focusBefore":{"automationId":"Edit"},"focusAfter":{"automationId":"Edit"},
             "focusUnchanged":true,"hitElement":{"automationId":"Target"},"hitRelation":"self","underPointer":true,
             "hovered":true,"click":false,"button":"none"}
            """);
        if (field is not null) data[field] = JsonNode.Parse(value);
        Assert.Equal(accepted, (bool)Invoke("IsHoverReport", request, permit, window, data)!);
    }

    [Theory]
    [InlineData("ui_hover", "//Button[@AutomationId='PointerTarget']", false, true, null)]
    [InlineData("ui_hover", "//Pane/Button[1]", false, true, null)]
    [InlineData("ui_hover", "//*[@Name='Target']", true, true, null)]
    [InlineData("ui_double_click", "//Button[@AutomationId='PointerTarget']", true, false, null)]
    [InlineData("ui_double_click", "//*[@Name='Target']", false, false, null)]
    [InlineData("ui_double_click", "//*[@Name='Target']", true, true, "Name")]
    public void HoverOwnsScopedXPathWhileClickStillRequiresAnOrdinarySelectorAndExactPredicate(
        string tool, string xpath, bool ordinary, bool accepted, string? attribute)
    {
        var selector = new JsonObject { ["xpath"] = xpath, ["root_id"] = "DiscoveryMainWindow" };
        if (ordinary) selector["automation_id"] = "PointerTarget";
        var wire = tool == "ui_hover" ? selector : new JsonObject { ["selector"] = selector, ["cache"] = null };
        var intent = Invoke("ReadIntent", tool, wire);
        Assert.NotNull(intent);
        var criteria = intent.GetType().GetProperty("Criteria")!.GetValue(intent);
        var focus = Hover.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeControlFocus", true)!;
        var read = focus.GetMethod("TryReadControlXPath", BindingFlags.Static | BindingFlags.NonPublic)!;
        object?[] args = [intent, criteria, null, null];
        Assert.Equal(accepted, (bool)read.Invoke(null, args)!);
        if (accepted) Assert.Equal(attribute, args[2]);
    }

    private static JsonObject Parse(string text) => JsonNode.Parse(text)!.AsObject();

    private static object? Invoke(string name, params object?[] args) =>
        Hover.GetMethod(name, BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, args);
}
