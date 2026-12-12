using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativePhysicalDragContractTests
{
    private static readonly Type Drag = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(RepositoryLayout.Root,
        Path.Combine("host", "NetCoreDbg.Mcp.Stateless"), "NetCoreDbg.Mcp.Stateless"))
        .GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativePhysicalClick", true)!;
    private const string Coordinates = """{"from_x":-20,"from_y":31,"to_x":-10,"to_y":31}""";
    private const string CachedSource = """{"from_automation_id":"Source","from_x":100,"to_x":-10,"to_y":31,"to_automation_id":"Missing"}""";
    private const string CachedTarget = """{"from_x":-20,"from_y":31,"from_automation_id":"Missing","to_automation_id":"Target","to_y":100}""";
    private const string Cache = """
        {"Source":{"left":-23,"top":29,"right":-16,"bottom":33,"runtimeId":[7,1]},
         "Target":{"left":-13,"top":29,"right":-6,"bottom":33,"runtimeId":[7,2]}}
        """;

    [Theory]
    [InlineData(Coordinates, true)]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target","speed_ms":20,"hold_modifiers":[" CTRL ","ctrl","shift","Alt","Win"]}""", true)]
    [InlineData("""{"from_x":-20,"from_y":31,"to_x":-10,"to_y":31,"speed_ms":19}""", false)]
    [InlineData("""{"from_x":-20,"from_y":31,"to_x":-20,"to_y":31}""", false)]
    [InlineData(CachedSource, true)]
    [InlineData(CachedTarget, true)]
    [InlineData("""{"from_automation_id":"Source","to_x":50}""", false)]
    [InlineData("""{"from_y":31,"from_automation_id":"","to_x":50,"to_y":80}""", false)]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target","hold_modifiers":["escape"]}""", false)]
    public void PublicArgumentsRequireTwoIndependentlySpecifiedEndpoints(string input, bool expected)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        Assert.Equal(expected, (bool)Invoke("ValidDragArguments", args)!);
    }

    [Theory]
    [InlineData(Coordinates, null, null)]
    [InlineData(CachedSource, "Source", null)]
    [InlineData(CachedTarget, null, "Target")]
    [InlineData("""{"from_automation_id":"Source","to_automation_id":"Target"}""", "Source", "Target")]
    public void PreparedDragUsesOnlyTheSelectedEndpointObservations(string input, string? source, string? target)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        var cache = JsonNode.Parse(Cache)!.AsObject();
        var prepared = Assert.IsType<JsonObject>(Invoke("PrepareDragArguments", args, cache));
        Assert.True(JsonNode.DeepEquals(prepared["fromCache"], source is null ? null : cache[source]));
        Assert.True(JsonNode.DeepEquals(prepared["toCache"], target is null ? null : cache[target]));

        var request = new JsonObject { ["tool"] = "ui_drag", ["dragRequest"] = prepared };
        var ready = new JsonObject { ["physicalDrag"] = new JsonObject
        {
            ["request"] = prepared.DeepClone(), ["receiver"] = 100L,
            ["route"] = new JsonArray(Enumerable.Range(-20, 11)
                .Select(x => (JsonNode)new JsonObject { ["x"] = x, ["y"] = 31 }).ToArray()),
        } };
        Assert.True((bool)Invoke("MatchesPrepared", request, ready)!);
    }

    [Theory]
    [InlineData(CachedSource, null)]
    [InlineData(CachedTarget, """{"Source":{"left":-23,"top":29,"right":-16,"bottom":33,"runtimeId":[7,1]}}""")]
    [InlineData(CachedTarget, """{"Target":{"left":-13,"top":29,"right":-6,"bottom":33,"runtimeId":[]}}""")]
    [InlineData("""{"from_automation_id":"Source","to_x":-20,"to_y":31}""", Cache)]
    public void UnobservedOrCoincidentEndpointsCannotBePrepared(string input, string? cache)
    {
        var args = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(input);
        Assert.Null(Invoke("PrepareDragArguments", args, cache is null ? null : JsonNode.Parse(cache)!.AsObject()));
    }

    [Theory]
    [InlineData("none", true)]
    [InlineData("middle-point", false)]
    [InlineData("destination", false)]
    [InlineData("duration", false)]
    [InlineData("missing-receiver", false)]
    public void PreparedRouteCannotReplaceAnEndpointOrTravelThroughADifferentPoint(string changed, bool expected)
    {
        var request = new JsonObject { ["tool"] = "ui_drag", ["dragRequest"] = new JsonObject
        {
            ["arguments"] = JsonNode.Parse(Coordinates), ["fromCache"] = null, ["toCache"] = null,
        } };
        var ready = new JsonObject { ["physicalDrag"] = new JsonObject
        {
            ["request"] = request["dragRequest"]!.DeepClone(), ["receiver"] = 100L,
            ["route"] = new JsonArray(Enumerable.Range(-20, 11)
                .Select(x => (JsonNode)new JsonObject { ["x"] = x, ["y"] = 31 }).ToArray()),
        } };
        var permit = ready["physicalDrag"]!;
        switch (changed)
        {
            case "middle-point": permit["route"]![6]!["y"] = 400; break;
            case "destination": permit["route"]![10]!["x"] = -5; break;
            case "duration": permit["request"]!["arguments"]!["speed_ms"] = 300; break;
            case "missing-receiver": permit["receiver"] = 0L; break;
        }
        Assert.Equal(expected, (bool)Invoke("MatchesPrepared", request, ready)!);
    }

    [Theory]
    [InlineData(199, false)]
    [InlineData(200, true)]
    public void DirectDragStillAcceptsTheOriginalTwoPointResult(int duration, bool accepted)
    {
        var request = new JsonObject { ["tool"] = "ui_drag", ["dragRequest"] = new JsonObject
        {
            ["arguments"] = JsonNode.Parse(Coordinates), ["fromCache"] = null, ["toCache"] = null,
        } };
        var result = new JsonObject
        {
            ["dragged"] = true, ["x1"] = -20, ["y1"] = 31, ["x2"] = -10, ["y2"] = 31,
            ["path_points"] = new JsonArray(Enumerable.Range(-20, 11)
                .Select(x => (JsonNode)new JsonObject { ["x"] = x, ["y"] = 31 }).ToArray()),
            ["final_pointer"] = new JsonObject { ["x"] = -10, ["y"] = 31 }, ["steps"] = 10, ["duration_ms"] = (long)duration,
        };
        Assert.Equal(accepted, (bool)Invoke("IsReport", request, result)!);
    }

    private const string Shaped = """
        {"shape":{
            "from":{"x":-20,"y":31,"element":{"left":-24,"top":29,"right":-14,"bottom":35,"runtimeId":[7,1]}},
            "to":{"x":-10,"y":31,"element":null},
            "points":[{"x":-20,"y":31,"elapsed_ms":0,"hold_ms":0},
                      {"x":-16,"y":39,"elapsed_ms":100,"hold_ms":130},
                      {"x":-10,"y":31,"elapsed_ms":160,"hold_ms":10}],
            "modifiers":["ctrl","alt","win"],"escape":true,"final_delay_ms":60}}
        """;

    [Theory]
    [InlineData("unchanged", true)]
    [InlineData("waypoint", false)]
    [InlineData("elapsed", false)]
    [InlineData("hold", false)]
    [InlineData("identity", false)]
    [InlineData("final-delay", false)]
    [InlineData("escape", false)]
    public void ShapedPermitBindsOriginalElementsAndEveryPointInOrder(string change, bool accepted)
    {
        var request = ShapedRequest();
        var shape = request["dragRequest"]!["shape"]!;
        var permit = new JsonObject
        {
            ["receiver"] = 100L,
            ["request"] = request["dragRequest"]!.DeepClone(),
            ["route"] = shape["points"]!.DeepClone(),
        };
        switch (change)
        {
            case "waypoint": permit["route"]![1]!["y"] = 31; break;
            case "elapsed": permit["route"]![1]!["elapsed_ms"] = 99; break;
            case "hold": permit["request"]!["shape"]!["points"]![1]!["hold_ms"] = 129; break;
            case "identity": permit["request"]!["shape"]!["from"]!["element"]!["runtimeId"]![1] = 2; break;
            case "final-delay": permit["request"]!["shape"]!["final_delay_ms"] = 61; break;
            case "escape": permit["request"]!["shape"]!["escape"] = false; break;
        }
        Assert.Equal(accepted, (bool)Invoke("MatchesPrepared", request, new JsonObject { ["physicalDrag"] = permit })!);
        var publicArgs = JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(Shaped);
        Assert.False((bool)Invoke("ValidDragArguments", publicArgs)!);
    }

    [Theory]
    [InlineData(null, true)]
    [InlineData("from", false)]
    [InlineData("to", false)]
    public void DragBetweenTwoGridsBindsEachEndpointToItsOwnGrid(string? substituted, bool allowed)
    {
        var request = ShapedRequest();
        var shape = request["dragRequest"]!["shape"]!;
        shape["from"]!["grid"] = JsonNode.Parse("""{"left":-30,"top":15,"right":-13,"bottom":55,"runtimeId":[7,10]}""");
        shape["to"]!["grid"] = JsonNode.Parse("""{"left":-13,"top":15,"right":5,"bottom":55,"runtimeId":[7,20]}""");
        shape["to"]!["element"] = JsonNode.Parse("""{"left":-12,"top":29,"right":-1,"bottom":35,"runtimeId":[7,21]}""");
        var permit = new JsonObject
        {
            ["receiver"] = 100L,
            ["request"] = request["dragRequest"]!.DeepClone(),
            ["route"] = shape["points"]!.DeepClone(),
        };
        if (substituted is not null) permit["request"]!["shape"]![substituted]!["grid"]!["runtimeId"]![1] = 30;
        Assert.Equal(allowed, Invoke("MatchesPrepared", request, new JsonObject { ["physicalDrag"] = permit }));
    }

    [Theory]
    [InlineData("outside-pin")]
    [InlineData("different-start")]
    [InlineData("different-end")]
    [InlineData("backward-time")]
    [InlineData("unbounded-hold")]
    public void ShapedDragRefusesInvalidGeometryAndTime(string change)
    {
        var request = ShapedRequest()["dragRequest"]!.AsObject();
        var shape = request["shape"]!;
        switch (change)
        {
            case "outside-pin": shape["from"]!["element"]!["left"] = -19; break;
            case "different-start": shape["points"]![0]!["y"] = 32; break;
            case "different-end": shape["points"]![2]!["x"] = -11; break;
            case "backward-time": shape["points"]![2]!["elapsed_ms"] = 80; break;
            case "unbounded-hold": shape["points"]![1]!["hold_ms"] = int.MaxValue; break;
        }
        Assert.Null(Invoke("ReadIntent", "ui_drag", request));
    }

    [Theory]
    [InlineData(-16, 31_000, true)]
    [InlineData(-20, 31_000, false)]
    [InlineData(-16, 60_000, false)]
    public void ShapedRouteAcceptsReturningToTheOriginWithinTheReleasedBudget(int intermediateX, int duration, bool admitted)
    {
        var request = ShapedRequest()["dragRequest"]!.AsObject();
        var shape = request["shape"]!;
        shape["to"]!["x"] = -20;
        shape["points"]![1]!["x"] = intermediateX;
        shape["points"]![1]!["y"] = 31;
        shape["points"]![2]!["x"] = -20;
        shape["points"]![2]!["elapsed_ms"] = duration;
        Assert.Equal(admitted, Invoke("ReadIntent", "ui_drag", request) is not null);
    }

    [Theory]
    [InlineData("unchanged", true)]
    [InlineData("forged-drop", false)]
    [InlineData("missing-abort", false)]
    [InlineData("wrong-readback", false)]
    [InlineData("short-hold", false)]
    [InlineData("short-travel", false)]
    [InlineData("mismatched-cleanup", false)]
    public void ShapedReportRequiresTheSignedAbortAndIndependentReadback(string change, bool accepted)
    {
        var request = ShapedRequest();
        var data = JsonNode.Parse("""
            {"dragged":true,"path_points":[{"x":-20,"y":31},{"x":-16,"y":39,"hold_ms":130},{"x":-10,"y":31,"hold_ms":10}],
             "hold_points":[{"x":-16,"y":39,"hold_ms":130},{"x":-10,"y":31,"hold_ms":10}],
             "final_pointer":{"x":-10,"y":31,"hold_ms":10},
             "modifier_cleanup":{"released":["CONTROL","ALT","LWIN"]},"pointer_cleanup":{"left_button_released":true},
             "steps":2,"duration_ms":545,"cancel":{"key":"escape","sent":true},
             "no_op":{"expected":true,"reason":"cancelled","route_attempted":true},
             "execution":{"outcome":"aborted","travel_ms":[0,101,61],"hold_ms":[0,131,11],"final_delay_ms":61,"settle_ms":180}}
            """)!.AsObject();
        data["execution"]!["intent"] = request["dragRequest"]!["shape"]!.DeepClone();
        switch (change)
        {
            case "forged-drop": data["execution"]!["outcome"] = "dropped"; break;
            case "missing-abort": data.Remove("cancel"); break;
            case "wrong-readback": data["final_pointer"]!["x"] = -11; break;
            case "short-hold": data["execution"]!["hold_ms"]![1] = 129; break;
            case "short-travel": data["execution"]!["travel_ms"]![2] = 59; break;
            case "mismatched-cleanup": data["modifier_cleanup"]!["released"]!.AsArray().RemoveAt(1); break;
        }
        Assert.Equal(accepted, (bool)Invoke("IsReport", request, data)!);
    }

    [Theory]
    [InlineData(-13, 34, false)]
    [InlineData(-13, 31, true)]
    public void ShapedSegmentChecksAnIntermediatePixelRatherThanTheStraightEndpointRoute(int coveredX, int coveredY, bool admitted)
    {
        var point = Drag.GetNestedType("PhysicalClick", BindingFlags.NonPublic)!;
        var first = Activator.CreateInstance(point, -16, 39)!;
        var last = Activator.CreateInstance(point, -10, 31)!;
        var sample = System.Linq.Expressions.Expression.Parameter(point);
        var covered = System.Linq.Expressions.Expression.Constant(Activator.CreateInstance(point, coveredX, coveredY), point);
        var receives = System.Linq.Expressions.Expression.Lambda(System.Linq.Expressions.Expression.NotEqual(sample, covered), sample).Compile();
        Assert.Equal(admitted, (bool)Invoke("AdmitsDragSegment", first, last, receives)!);
    }

    [Theory]
    [InlineData(0, 66086, 8712, 7540, false, "CLIPBRDWNDCLASS", true)]
    [InlineData(66086, 66086, 8712, 7540, false, "CLIPBRDWNDCLASS", true)]
    [InlineData(66086, 66087, 8712, 7540, false, "CLIPBRDWNDCLASS", false)]
    [InlineData(0, 66086, 8713, 7540, false, "CLIPBRDWNDCLASS", false)]
    [InlineData(0, 66086, 8712, 7541, false, "CLIPBRDWNDCLASS", false)]
    [InlineData(0, 66086, 8712, 7540, true, "CLIPBRDWNDCLASS", false)]
    [InlineData(0, 66086, 8712, 7540, false, "OtherWindow", false)]
    public void DragCaptureCannotTransferToAnotherWindow(int bound, int observed, int thread, int process,
        bool visible, string windowClass, bool admitted)
    {
        var accepted = (bool)Invoke("IsOwnedDragLoop", (nint)bound, (nint)observed, 8712u, 7540u, (uint)thread,
            (uint)process, visible, windowClass.ToCharArray(), windowClass.Length)!;
        Assert.Equal(admitted, accepted);
    }

    [Theory]
    [InlineData("[4,8]", " Dispatch: Foreground. Release: Cover.")]
    [InlineData("[5000,9]", null)]
    [InlineData("[5,9,4]", null)]
    [InlineData("[5,\"foreign\"]", null)]
    public void UncertainGestureOnlyNamesKnownFailedChecks(string input, string? expected) =>
        Assert.Equal(expected, (string?)Invoke("DragRejection", JsonNode.Parse(input)));

    [Theory]
    [InlineData(true, true, true)]
    [InlineData(false, true, false)]
    [InlineData(true, false, false)]
    public void RetiringAnOwnedGestureNeverReplaysAnEdge(bool owns, bool accepted, bool expected)
    {
        var edgeType = Drag.GetNestedType("DragEdges", BindingFlags.NonPublic)!;
        var packets = new List<string>();
        Func<bool, bool> mouse = up => { packets.Add(up ? "up" : "down"); return !up || accepted; };
        Func<ushort, bool, bool> key = (_, _) => throw new InvalidOperationException();
        var edges = Activator.CreateInstance(edgeType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
            null, [key, mouse], null)!;
        object? Edge(string name, params object?[] args) =>
            edgeType.GetMethod(name, BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(edges, args);
        Assert.True((bool)Edge("PressButton")!);
        Func<bool> permitted = () => owns;
        Assert.Equal(expected, (bool)Edge("Release", permitted, permitted)!);
        var original = owns ? new[] { "down", "up" } : new[] { "down" };
        owns = accepted = true;
        Assert.Equal(expected, (bool)Edge("Release", permitted, permitted)!);
        Assert.False((bool)Edge("PressButton")!);
        Assert.Equal(original, packets);
    }

    [Theory]
    [InlineData(true, true, "complete", "down,escape-down,escape-up,up")]
    [InlineData(false, true, "unknown", "down,escape-down,escape-up,up")]
    [InlineData(true, false, "unknown", "down,escape-down,escape-up")]
    public void CancelOwnsTheTerminalEvenWhenTheMotionFails(bool reachedEnd, bool loopExited, string status, string expected)
    {
        var edgeType = Drag.GetNestedType("DragEdges", BindingFlags.NonPublic)!;
        var packets = new List<string>();
        bool escape = false;
        Func<ushort, bool, bool> key = (code, up) =>
        {
            Assert.Equal(0x1b, code);
            packets.Add(up ? "escape-up" : "escape-down");
            escape = !up;
            return true;
        };
        Func<bool, bool> button = up => { packets.Add(up ? "up" : "down"); return true; };
        var edges = Activator.CreateInstance(edgeType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
            null, [key, button], null)!;
        Func<bool> owns = () => true;
        Func<bool> motion = () =>
        {
            edgeType.GetMethod("PressButton", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(edges, null);
            if (!reachedEnd) throw new InvalidOperationException("lost provider");
            return true;
        };
        Func<bool> cancel = () => (bool)Invoke("CancelBeforeRelease", edges, owns,
            (Func<bool>)(() => escape), (Func<bool>)(() => loopExited && escape))!;
        object?[] args = [edges, motion, cancel, owns, owns, null];
        Assert.Equal(status, Invoke("FinishDrag", args));
        Assert.Equal(expected, string.Join(",", packets));
        Assert.Equal(loopExited, args[^1]);
    }

    [Fact]
    public void HeldGridObservationCanEnterTheCorrelatedReplyOnlyOnce()
    {
        var take = Drag.Assembly.GetType("NetCoreDbg.Mcp.Stateless.NativeUi.NativeUiInvokeSession", true)!
            .GetMethod("TakeData", BindingFlags.NonPublic | BindingFlags.Static)!;
        var provider = JsonNode.Parse("""{"window":{"hwnd":7},"data":{"grid":{"id":7},"target":null,"scroll_percent":12}}""")!.AsObject();
        var frame = new JsonObject
        {
            ["operation"] = "observe_held_grid",
            ["data"] = (JsonObject?)take.Invoke(null, [provider]),
        };
        Assert.Equal(7, (int?)frame["data"]?["grid"]?["id"]);
        Assert.Equal(12, (int?)frame["data"]?["scroll_percent"]);
        Assert.Equal(7, (int?)provider["window"]?["hwnd"]);
        Assert.Null(take.Invoke(null, [provider]));
    }

    [Theory]
    [InlineData("owned-abort", "complete", true)]
    [InlineData("cancelled", "unknown", true)]
    [InlineData("takeover-on-escape", "unknown", false)]
    [InlineData("before-press", "failed", true)]
    public void DispatchNeverReplaysAndReleasesOnlyWithOriginalOwnership(string scenario, string status, bool released)
    {
        var edgeType = Drag.GetNestedType("DragEdges", BindingFlags.NonPublic)!;
        var sequence = new List<string>();
        bool original = true, escapeDown = false;
        Func<ushort, bool, bool> key = (code, up) =>
        {
            sequence.Add($"key:{code:x}:{up}");
            if (code == 0x1b)
            {
                escapeDown = !up;
                if (escapeDown && scenario == "takeover-on-escape") original = false;
            }
            return true;
        };
        Func<bool, bool> mouse = up => { sequence.Add($"left:{up}"); return true; };
        var edges = Activator.CreateInstance(edgeType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
            null, [key, mouse], null)!;
        object? Edge(string name, params object?[] input) =>
            edgeType.GetMethod(name, BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(edges, input);
        Func<bool> owns = () => original;
        Func<bool> dispatch = () =>
        {
            if (scenario == "before-press") return false;
            Edge("PressKey", (ushort)0xa2);
            Edge("PressKey", (ushort)0xa4);
            Edge("PressKey", (ushort)0x5b);
            Edge("PressButton");
            return scenario != "cancelled" && (bool)Invoke("CancelBeforeRelease", edges, owns, (Func<bool>)(() => escapeDown), owns)!;
        };
        object?[] args = [edges, dispatch, owns, owns, owns, null];
        Assert.Equal(status, Invoke("FinishDrag", args));
        Assert.Equal(released, args[^1]);
        string[] press = ["key:a2:False", "key:a4:False", "key:5b:False", "left:False"];
        string[] release = ["left:True", "key:5b:True", "key:a4:True", "key:a2:True"];
        string[] expected = scenario switch
        {
            "before-press" => [],
            "cancelled" => [.. press, .. release],
            "takeover-on-escape" => [.. press, "key:1b:False"],
            _ => [.. press, "key:1b:False", "key:1b:True", .. release],
        };
        Assert.Equal(expected, sequence);
    }

    [Theory]
    [InlineData("drop", "complete", "left:down,left:up")]
    [InlineData("cancelled-while-owned", "unknown", "left:down,escape:down,escape:up,left:up")]
    [InlineData("provider-error", "unknown", "left:down,escape:down,escape:up,left:up")]
    [InlineData("lost-receiver", "unknown", "left:down")]
    [InlineData("no-ack", "unknown", "left:down,escape:down,escape:up")]
    [InlineData("takeover-on-escape", "unknown", "left:down,escape:down")]
    public void HeldGridReleasesOnlyAnAdmittedDropOrAnOwnedEscape(string scenario, string status, string expectedInput)
    {
        var edgeType = Drag.GetNestedType("DragEdges", BindingFlags.NonPublic)!;
        var packets = new List<string>();
        bool ownsReceiver = scenario != "lost-receiver", escape = false;
        Func<ushort, bool, bool> emitKey = (_, up) =>
        {
            escape = !up;
            packets.Add(up ? "escape:up" : "escape:down");
            ownsReceiver &= scenario != "takeover-on-escape";
            return true;
        };
        Func<bool, bool> emitButton = up => { packets.Add(up ? "left:up" : "left:down"); return true; };
        var edges = Activator.CreateInstance(edgeType, BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic,
            null, [emitKey, emitButton], null)!;
        Func<bool> canDrop = () => scenario == "provider-error" ? throw new InvalidOperationException() : scenario == "drop";
        Func<bool> owns = () => ownsReceiver;
        Func<bool> escapeDown = () => escape;
        Func<bool> cancel = () => (bool)Invoke("CancelBeforeRelease", edges, owns, escapeDown,
            (Func<bool>)(() => scenario != "no-ack" && ownsReceiver && escape))!;
        Func<bool> release = () => (bool)Invoke("PermitHeldButtonRelease", canDrop, cancel, null)!;
        Func<bool> dispatch = () =>
        {
            edgeType.GetMethod("PressButton", BindingFlags.Instance | BindingFlags.NonPublic)!.Invoke(edges, null);
            return scenario == "drop";
        };
        Assert.Equal(status, Invoke("FinishDrag", edges, dispatch, release, owns, owns, null));
        Assert.Equal(expectedInput.Split(','), packets);
    }

    [Theory]
    [InlineData("visible", true, "30:36,50:55")]
    [InlineData("revealed", true, "30:36,50:95,51:95,49:95,50:95,50:52,50:55")]
    [InlineData("observer-lost", false, "30:36,50:95")]
    [InlineData("route-covered", false, "30:36")]
    [InlineData("substituted", false, "30:36,50:95,50:52")]
    [InlineData("stale-drop", false, "30:36,50:95,50:52,50:55")]
    public void HeldDragRequiresTheSameRowAtNeutralAndDrop(string scenario, bool complete, string path)
    {
        var intent = Invoke("ReadHeldGridDrag", HeldRequest())!;
        var grid = intent.GetType().GetProperty("HeldGrid")!.GetValue(intent);
        var row = JsonNode.Parse("""
            {"element":{"left":10,"top":45,"right":90,"bottom":65,"runtimeId":[7,3]},
             "row":{"bounds":{"x":10,"y":45,"width":80,"height":20}},
             "resolved_row":{"identity":"ROW-060","row_index":60},
             "neutral_down":{"x":50,"y":55},"visible_down":{"x":50,"y":55}}
            """)!.AsObject();
        var moves = new List<string>();
        bool Move(int x, int y)
        {
            if (scenario == "route-covered" && y == 95) return false;
            moves.Add($"{x}:{y}");
            return true;
        }
        int reads = 0;
        JsonObject? Observe()
        {
            reads++;
            if (scenario == "observer-lost") return null;
            if (scenario == "revealed" && reads == 1) return new JsonObject { ["target"] = null };
            var sample = row.DeepClone();
            if (scenario == "substituted" && reads == 2) sample["resolved_row"]!["identity"] = "ROW-061";
            if (scenario == "stale-drop" && reads == 3) sample["element"]!["runtimeId"]![1] = 4;
            return new JsonObject { ["target"] = sample };
        }
        var resolved = Invoke("TraverseHeldGrid", grid, scenario == "visible" ? row : null,
            (Func<int, int, bool>)Move, (Func<int, bool>)(_ => true), (Func<JsonObject?>)Observe,
            (Func<object, bool>)(_ => true), new JsonArray());
        Assert.Equal(complete, resolved is not null);
        Assert.Equal(path, string.Join(",", moves));
    }

    private static JsonObject HeldRequest() => JsonNode.Parse("""
        {"shape":{"from":{"x":30,"y":30,"element":{"left":10,"top":20,"right":90,"bottom":40,"runtimeId":[7,1]}},
        "grid":{"left":5,"top":5,"right":95,"bottom":100,"runtimeId":[7,2]},"selector":{"automation_id":"Grid"},
        "target":{"action":"ensure_visible","row_key":"ROW-060","max_scrolls":40,"columns":["Phrase"]},
        "source_logical_index":0,"modifiers":[],"duration_ms":200,"remaining_ms":5000}}
        """)!.AsObject();

    [Theory]
    [InlineData("original", true)]
    [InlineData("different-grid", false)]
    [InlineData("source-outside-grid", false)]
    [InlineData("unbounded-deadline", false)]
    [InlineData("ambiguous-target-kind", false)]
    public void HeldGridRequestAdmitsOnlyOneBoundSourceGridAndTarget(string scenario, bool admitted)
    {
        var input = HeldRequest();
        var shape = input["shape"]!;
        switch (scenario)
        {
            case "different-grid": shape["grid"]!["runtimeId"]![1] = 1; break;
            case "source-outside-grid": shape["grid"]!["left"] = 31; break;
            case "unbounded-deadline": shape["remaining_ms"] = 60_001; break;
            case "ambiguous-target-kind": shape["target"]!["row_index"] = 60; break;
        }
        Assert.Equal(admitted, Invoke("ReadIntent", "ui_drag", input) is not null);
    }

    private static JsonObject ShapedRequest() => new() { ["tool"] = "ui_drag", ["dragRequest"] = JsonNode.Parse(Shaped) };

    private static object? Invoke(string name, params object?[] arguments) =>
        Drag.GetMethod(name, BindingFlags.Static | BindingFlags.NonPublic)!.Invoke(null, arguments);
}
