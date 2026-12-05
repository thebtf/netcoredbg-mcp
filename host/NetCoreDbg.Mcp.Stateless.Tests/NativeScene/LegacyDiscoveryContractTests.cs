using System.Reflection;
using System.Runtime.Loader;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeScene;

public sealed class LegacyDiscoveryContractTests
{
    private static bool Accept(JsonObject response, JsonObject request, long? attestedOwnedWindow = null)
    {
        const string assemblyName = "NetCoreDbg.Mcp.Stateless";
        var path = TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root, Path.Combine("host", assemblyName), assemblyName);
        var assembly = AssemblyLoadContext.Default.LoadFromAssemblyPath(path);
        var type = assembly.GetType(assemblyName + ".NativeUi.NativeUiDiscoveryContract", throwOnError: true)!;
        return (bool)type.GetMethod("IsLegacyObservation", BindingFlags.NonPublic | BindingFlags.Static)!
            .Invoke(null, [response, request, "owned-creation", 100L, attestedOwnedWindow])!;
    }

    private static JsonObject Window(string hwnd, int root) => new() { ["hwnd"] = hwnd, ["runtimeId"] = new JsonArray(root) };

    [Fact]
    public void ReadAfterSwitchRequiresBothTheSelectedHandleAndItsRuntimeIdentity()
    {
        var child = Window("101", 2);
        var request = new JsonObject { ["tool"] = "ui_query", ["selectedWindow"] = child.DeepClone() };
        var response = new JsonObject { ["kind"] = "legacy_discovery", ["window"] = child, ["data"] = new JsonObject() };
        Assert.True(Accept(response, request));
        response["window"] = Window("101", 3);
        Assert.False(Accept(response, request));
        response["window"] = Window("100", 2);
        Assert.False(Accept(response, request));
    }

    [Fact]
    public void UnconfirmedSwitchCannotAuthorizeAWindow()
    {
        var request = new JsonObject { ["tool"] = "ui_switch_window", ["arguments"] = new JsonObject { ["automation_id"] = "Dialog" } };
        var data = new JsonObject { ["switched"] = false, ["automationId"] = "Dialog", ["title"] = "Settings" };
        var result = new JsonObject { ["kind"] = "legacy_discovery", ["window"] = Window("102", 5), ["data"] = data };
        Assert.False(Accept(result, request));
        data["switched"] = true;
        Assert.True(Accept(result, request));
    }

    [Fact]
    public void NamedObservationRequiresAFoundIdlessElementInTheOriginalWindow()
    {
        var request = new JsonObject { ["tool"] = "ui_find_element" };
        var snapshot = new JsonObject { ["processIdentity"] = "owned-creation", ["hwnd"] = "100", ["rootRuntimeId"] = new JsonArray(1), ["elementRuntimeId"] = new JsonArray(7) };
        var data = new JsonObject { ["found"] = true, ["automationId"] = "", ["name"] = "Run" };
        var result = new JsonObject { ["kind"] = "legacy_discovery", ["window"] = Window("100", 1), ["data"] = data, ["namedObservation"] = snapshot };
        Assert.True(Accept(result, request));
        data.Remove("automationId");
        Assert.False(Accept(result, request));
        data["automationId"] = "other";
        Assert.False(Accept(result, request));
        data["automationId"] = "";
        result["target"] = snapshot.DeepClone();
        Assert.False(Accept(result, request));
        result.Remove("target");
        result["window"] = Window("101", 1);
        request["selectedWindow"] = result["window"]!.DeepClone();
        snapshot["hwnd"] = "101";
        Assert.False(Accept(result, request));
    }

    [Fact]
    public void AFindResultCannotSupplyAnActionTargetFromADifferentRootOrProcess()
    {
        var request = new JsonObject { ["tool"] = "ui_find_element" };
        var target = new JsonObject { ["processIdentity"] = "owned-creation", ["hwnd"] = "100", ["rootRuntimeId"] = new JsonArray(1), ["elementRuntimeId"] = new JsonArray(3) };
        var response = new JsonObject { ["kind"] = "legacy_discovery", ["window"] = Window("100", 1), ["data"] = new JsonObject(), ["target"] = target };
        Assert.True(Accept(response, request));
        target["processIdentity"] = "other-creation";
        Assert.False(Accept(response, request));
        target["processIdentity"] = "owned-creation";
        target["rootRuntimeId"] = new JsonArray(5);
        Assert.False(Accept(response, request));
        response["error"] = "missing";
        Assert.False(Accept(response, request));
    }
}
