using System.Reflection;
using System.Text.Json;
using System.Text.Json.Nodes;
using ModelContextProtocol.Protocol;
using NetCoreDbg.Mcp.Stateless.Tests.DebugAdapter;
using Xunit;

namespace NetCoreDbg.Mcp.Stateless.Tests.NativeUi;

public sealed class NativeUiGridContractTests
{
    private const BindingFlags Static = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Static;
    private const string HostName = "NetCoreDbg.Mcp.Stateless";
    private static readonly Assembly Host = Assembly.LoadFrom(TestOutputPathResolver.ResolveManagedAssembly(
        RepositoryLayout.Root, Path.Combine("host", HostName), HostName));
    private static readonly Type Registry = Host.GetType(HostName + ".Program+DebugSessionRegistry", throwOnError: true)!;

    [Theory]
    [InlineData("current", 1, true)]
    [InlineData("replaced", 2, true)]
    [InlineData("detached", 2, false)]
    [InlineData("lost-owner", 1, false)]
    [InlineData("changed-during-refresh", 2, false)]
    public void DetachedGridSnapshotNeverSplicesRowsAcrossSources(string mode, int expectedReads, bool available)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", true)!;
        var read = grid.GetMethod("ReadAttachedSnapshot", Static)!
            .CreateDelegate<Func<Func<JsonObject>, Func<bool>, JsonObject?>>();
        var reads = 0;
        bool Current() => mode switch
        {
            "lost-owner" => reads < 1,
            "changed-during-refresh" => reads < 2,
            _ => true,
        };
        JsonObject Sample()
        {
            reads++;
            var attached = mode == "current" || reads == 2 && mode != "detached";
            return new JsonObject
            {
                ["visible_rows"] = new JsonArray(
                    new JsonObject { ["row_index"] = 0, ["cells"] = new JsonObject { ["Effect"] = attached ? "disabled" : "enabled" } },
                    new JsonObject { ["row_index"] = attached ? 1 : -1,
                        ["cells"] = new JsonObject { ["Identity"] = attached ? "decoy" : "Item: , Column Display Index: 0" } }),
            };
        }
        var snapshot = read(Sample, Current);
        Assert.Equal(expectedReads, reads);
        Assert.Equal(available, snapshot is not null);
        if (!available) return;
        Assert.Equal("disabled", (string?)snapshot!["visible_rows"]![0]!["cells"]!["Effect"]);
        Assert.Equal("decoy", (string?)snapshot["visible_rows"]![1]!["cells"]!["Identity"]);
    }

    [Theory]
    [InlineData("complete", "", 1, true)]
    [InlineData("recoverable", "", 2, true)]
    [InlineData("optional", null, 2, true)]
    [InlineData("lost-owner", null, 2, false)]
    public void GridSnapshotRequestsNamedCellsWithoutSplicingGenerations(
        string mode, string? expectedNote, int expectedReads, bool available)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", true)!;
        var read = grid.GetMethod("ReadCoveredSnapshot", Static)!
            .CreateDelegate<Func<Func<JsonObject>, Func<bool>, List<string>, JsonObject?>>();
        var reads = 0;
        JsonObject Sample()
        {
            reads++;
            var cells = new JsonObject { ["Name"] = "Virtual row 0", ["column_2"] = "Original row details" };
            if (mode == "complete" || (mode == "recoverable" && reads == 2)) cells["Note"] = "";
            return new JsonObject
            {
                ["visible_rows"] = new JsonArray(
                    new JsonObject { ["row_index"] = 0, ["cells"] = cells },
                    new JsonObject { ["row_index"] = 1, ["cells"] = new JsonObject
                        { ["Name"] = "Virtual row 1", ["Note"] = reads == 1 ? "First sample" : "Note 1" } }),
            };
        }

        var snapshot = read(Sample, () => mode != "lost-owner" || reads < 2, ["Name", "Note"]);

        Assert.Equal(expectedReads, reads);
        Assert.Equal(available, snapshot is not null);
        if (!available) return;
        var row = snapshot!["visible_rows"]![0]!["cells"]!.AsObject();
        Assert.Equal("Virtual row 0", (string?)row["Name"]);
        Assert.Equal("Original row details", (string?)row["column_2"]);
        Assert.Equal(expectedNote, (string?)row["Note"]);
        Assert.Equal(expectedNote is not null, row.ContainsKey("Note"));
        Assert.Equal(expectedReads == 1 ? "First sample" : "Note 1",
            (string?)snapshot["visible_rows"]![1]!["cells"]!["Note"]);
    }

    [Fact]
    public void BoundedGridScanSkipsSyntheticKeyButFindsTheSameRealAutomationId()
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var matches = grid.GetMethod("MatchesOwnedVisibilityRow", Static)!
            .CreateDelegate<Func<JsonObject, int?, string?, List<string>, bool, bool>>();
        var anonymousRow = JsonNode.Parse("""{"row_index":7,"cells":{}}""")!.AsObject();
        var actualRow = JsonNode.Parse("""{"row_index":120,"automation_id":"row:7","cells":{}}""")!.AsObject();
        var identityColumns = new List<string>();

        Assert.False(matches(anonymousRow, null, "row:7", identityColumns, true));
        Assert.True(matches(actualRow, null, "row:7", identityColumns, true));
        Assert.True(matches(anonymousRow, null, "row:7", identityColumns, false));
    }

    [Fact]
    public void ReleasedCatalogMatchesGridDescriptionSchemaAndAnnotations()
    {
        var catalog = Host.GetType(HostName + ".Program+ToolCatalog", throwOnError: true)!;
        var listed = (ListToolsResult)catalog.GetMethod("LegacyList", Static)!.Invoke(null, null)!;
        var tool = Assert.Single(listed.Tools, entry => entry.Name == "ui_grid");
        var released = JsonNode.Parse(File.ReadAllText(Path.Combine(RepositoryLayout.Root,
            "tests", "fixtures", "installed_python_0.23.17", "catalog.json")))!["catalog"]!["tools"]!["ui_grid"]!;
        Assert.Equal(released["description"]!.GetValue<string>(), tool.Description);
        Assert.True(JsonNode.DeepEquals(released["inputSchema"], JsonNode.Parse(tool.InputSchema.GetRawText())));
        Assert.Equal(released["annotations"]!["openWorldHint"]!.GetValue<bool>(), tool.Annotations!.OpenWorldHint);
        Assert.Null(tool.Annotations.ReadOnlyHint);
        Assert.Null(tool.Annotations.IdempotentHint);
        Assert.False(tool.OutputSchema.HasValue);
    }

    [Theory]
    [InlineData("visible_rows", "visible_rows")]
    [InlineData("rows", "visible_rows")]
    [InlineData("snapshot", "snapshot")]
    [InlineData("cells", "snapshot")]
    [InlineData("cell_values", "snapshot")]
    [InlineData("selected_rows", "selected_rows")]
    [InlineData("selected", "selected_rows")]
    [InlineData("selection", "selected_rows")]
    [InlineData("get_state", "get_state")]
    [InlineData("state", "get_state")]
    [InlineData("assert_range", "assert_range")]
    public void PublicReadsNormalizeToAnAdmittedClaimedWindowRequest(string action, string canonical)
    {
        var args = Parse($$"""{"action":"{{action}}","automation_id":"Grid","name":"Grid Name","control_type":"DataGrid","root_id":"Window","xpath":"//*[@Name='unrelated']","start_index":0e0,"end_index":2.0,"columns":["Name"],"identity":{"column":"Name"},"ensure_visible":true}""");
        Assert.True(Valid(args));
        var (result, observation) = Admit(args);
        Assert.Null(result);
        var expected = new JsonObject
        {
            ["action"] = canonical,
            ["automation_id"] = "Grid",
            ["name"] = "Grid Name",
            ["control_type"] = "DataGrid",
            ["root_id"] = "Window",
        };
        if (canonical is "snapshot" or "selected_rows" or "get_state") expected["columns"] = new JsonArray("Name");
        if (canonical == "get_state") expected["identity"] = new JsonObject { ["column"] = "Name" };
        if (canonical == "assert_range")
        {
            expected["start_index"] = 0;
            expected["end_index"] = 2;
        }
        Assert.True(JsonNode.DeepEquals(expected, observation));
        Assert.True(BridgeAccepts(observation!));
        Assert.False(BridgeAccepts(observation!, claimWindow: false));
    }

    [Fact]
    public void XPathOnlyIsAPublicSelectorButDoesNotNarrowTheGridRead()
    {
        var (result, observation) = Admit(Parse("""{"action":"rows","xpath":"//*[@AutomationId='not-used']"}"""));
        Assert.Null(result);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"action":"visible_rows"}"""), observation));
        Assert.True(BridgeAccepts(observation!));
    }

    [Fact]
    public void EmptySelectorTakesPrecedenceOverUnknownAction()
    {
        var (result, observation) = Admit(Parse("""{"action":"ROWS","name":"","automation_id":null}"""));
        Assert.Null(observation);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""{"status":"FAIL","reason":"invalid selector"}"""), result));
    }

    [Fact]
    public void UnknownActionReportsTheCompleteReleasedVocabulary()
    {
        var (result, observation) = Admit(Parse("""{"action":"ROWS","automation_id":"Grid"}"""));
        Assert.Null(observation);
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""
            {"status":"FAIL","reason":"unknown grid action","action":"ROWS",
            "accepted_actions":["visible_rows","rows","snapshot","cells","cell_values","selected_rows","selected","selection","ensure_visible","viewport","select_range","select_row","click_row","right_click_row","double_click_row","assert_range","get_state","state"],
            "aliases":{"rows":"visible_rows","cells":"snapshot","cell_values":"snapshot","selected":"selected_rows","selection":"selected_rows","state":"get_state"},
            "next_step":"Use one of the accepted ui_grid actions."}
            """), result));
    }

    [Theory]
    [InlineData("click_row")]
    [InlineData("right_click_row")]
    [InlineData("double_click_row")]
    public void GridGestureRequiresItsOwnWriteKindAndCannotCrossObservationPipe(string action)
    {
        var (result, request) = Admit(Parse($$"""{"action":"{{action}}","automation_id":"Grid","root_id":"Pane","row_index":120,"row_key":"Other","column":"Name","columns":["Name"],"ensure_visible":true,"max_scrolls":2}"""));
        Assert.Null(result);
        Assert.NotNull(request);
        Assert.Equal("Name", (string?)request["column"]);
        Assert.Equal(120, (int?)request["row_index"]);
        var contract = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.NativeUiActionContract", throwOnError: true)!;
        var read = contract.GetMethod("TryReadSelector", Static)!;
        var kind = read.GetParameters()[0].ParameterType;
        var expected = Enum.Parse(kind, action switch
        {
            "click_row" => "GridClick", "right_click_row" => "GridRightClick", _ => "GridDoubleClick",
        });
        Assert.True((bool)read.Invoke(null, [expected, request, null])!);
        Assert.False((bool)read.Invoke(null, [Enum.Parse(kind, "GridSingle"), request, null])!);
        Assert.False(BridgeAccepts(request));
        request["row_witness"] = new JsonObject();
        Assert.False((bool)read.Invoke(null, [expected, request, null])!);
    }

    [Theory]
    [InlineData("\"indices\":[2,0]", true)]
    [InlineData("\"row_identities\":[\"A\",\"C\"],\"rows\":{\"visible_only\":true},\"columns\":[\"Order\"],\"identity\":{\"column\":\"Order\"}", true)]
    [InlineData("\"indices\":[]", false)]
    [InlineData("\"indices\":[0,0]", false)]
    [InlineData("\"indices\":[\"0\",2]", false)]
    [InlineData("\"indices\":[-1]", false)]
    [InlineData("\"indices\":[null]", false)]
    [InlineData("\"row_identities\":[]", false)]
    [InlineData("\"row_identities\":[\"\"]", false)]
    [InlineData("\"row_identities\":[\"A\",\"A\"]", false)]
    [InlineData("\"row_identities\":[\" A \" ]", false)]
    [InlineData("\"indices\":[0],\"row_identities\":[\"A\"]", false)]
    [InlineData("\"indices\":[0],\"row_identities\":null", false)]
    [InlineData("\"indices\":[0],\"ensure_visible\":true", false)]
    [InlineData("\"indices\":[0],\"xpath\":\"ignored\"", false)]
    public void OnlyPrivateGridActionAdmitsOneNormalizedSelectionList(string members, bool admitted)
    {
        const string action = "select_set";
        var request = JsonNode.Parse($$"""{"action":"{{action}}","automation_id":"Grid",{{members}}}""")!.AsObject();
        var contract = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.NativeUiActionContract", throwOnError: true)!;
        var read = contract.GetMethod("TryReadSelector", Static)!;
        var kindType = read.GetParameters()[0].ParameterType;
        var kind = Enum.Parse(kindType, "GridSelectSet");
        var frame = new JsonObject { ["operation"] = "prepare_action", ["action"] = "grid_select_set", ["selector"] = request.DeepClone() };
        Assert.Equal("grid_select_set", contract.GetMethod("Name", Static)!.Invoke(null, [kind]));
        Assert.True((bool)contract.GetMethod("IsGridActionRequest", Static)!.Invoke(null, [frame])!);
        Assert.Equal(admitted, (bool)read.Invoke(null, [kind, request, null])!);
        Assert.False((bool)read.Invoke(null, [Enum.Parse(kindType, "GridRange"), request, null])!);
        Assert.False(Valid(Parse(request.ToJsonString())));
        Assert.Null(Admit(Parse("""{"action":"select_set","automation_id":"Grid"}""")).Observation);
        Assert.False(BridgeAccepts(request));
    }

    [Theory]
    [InlineData("selectedHwnd", "99")]
    [InlineData("logicalIndex", "2")]
    [InlineData("searchRootRuntimeId", "[]")]
    [InlineData("point", "{\"x\":99,\"y\":3}")]
    [InlineData("column", "null")]
    [InlineData("receiverHwnd", "0")]
    public void PointerPermitRejectsAnUnboundWindowRowColumnOrPoint(string key, string value)
    {
        var contract = Host.GetType("FlaUIBridge.Commands.NativeUiGridContract", throwOnError: true)!;
        var valid = contract.GetMethod("ValidGestureWitness", Static)!.CreateDelegate<Func<JsonObject, JsonObject, bool, bool>>();
        var request = JsonNode.Parse("""
            {"hwnd":81,"expectedTarget":{"rootRuntimeId":[42]},
             "selector":{"action":"right_click_row","row_index":120,"column":"Label"}}
            """)!.AsObject();
        var witness = JsonNode.Parse("""
            {"gesture":"right_click_row","selectedHwnd":81,"rootRuntimeId":[42],"searchRootRuntimeId":[43],"gridRuntimeId":[44],
             "rowRuntimeId":[45],"logicalIndex":120,"visibleOrdinal":3,
             "rowIdentityDigest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
             "column":{"requested":"Label","actual":"Label","gridColumn":1,"cellRuntimeId":[46]},
             "point":{"x":2,"y":3},"targetBounds":{"left":1,"top":2,"right":5,"bottom":7},
             "windowBounds":{"left":0,"top":0,"right":30,"bottom":30},"dpi":96,"hitRuntimeId":[47],"receiverHwnd":81}
            """)!.AsObject();
        Assert.True(valid(witness, request, false));
        Assert.False(valid(witness, request, true));
        witness[key] = JsonNode.Parse(value);
        Assert.False(valid(witness, request, false));
    }

    [Theory]
    [InlineData("column", "null")]
    [InlineData("column", "{\"requested\":null,\"actual\":\"Name\",\"gridColumn\":0,\"cellRuntimeId\":[]}")]
    [InlineData("point", "{\"x\":262,\"y\":461}")]
    [InlineData("targetBounds", "{\"left\":261,\"top\":471,\"right\":546,\"bottom\":473}")]
    public void DoubleClickWithoutAColumnStillRequiresAnExactCellInterior(string key, string changed)
    {
        var contract = Host.GetType("FlaUIBridge.Commands.NativeUiGridContract", throwOnError: true)!;
        var valid = contract.GetMethod("ValidGestureWitness", Static)!.CreateDelegate<Func<JsonObject, JsonObject, bool, bool>>();
        var request = JsonNode.Parse("""
            {"hwnd":81,"expectedTarget":{"rootRuntimeId":[42]},"selector":{"action":"double_click_row","row_index":120}}
            """)!.AsObject();
        var witness = JsonNode.Parse("""
            {"gesture":"double_click_row","selectedHwnd":81,"rootRuntimeId":[42],"searchRootRuntimeId":[43],"gridRuntimeId":[44],
             "rowRuntimeId":[45],"logicalIndex":120,"visibleOrdinal":3,
             "rowIdentityDigest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
             "column":{"requested":null,"actual":"Name","gridColumn":0,"cellRuntimeId":[46]},
             "point":{"x":403,"y":472},"targetBounds":{"left":261,"top":460,"right":546,"bottom":484},
             "windowBounds":{"left":255,"top":400,"right":690,"bottom":550},"dpi":96,"hitRuntimeId":[47],"receiverHwnd":81}
            """)!.AsObject();
        Assert.True(valid(witness, request, false));
        witness[key] = JsonNode.Parse(changed);
        Assert.False(valid(witness, request, false));
    }

    [Theory]
    [InlineData("select_range")]
    [InlineData("select_row")]
    [InlineData("ensure_visible")]
    [InlineData("click_row")]
    [InlineData("right_click_row")]
    [InlineData("double_click_row")]
    public void AGridWriteNeverDropsXPathAndMutatesTheFirstGrid(string action)
    {
        var args = Parse($$"""{"action":"{{action}}","xpath":"//*[@AutomationId='OtherGrid']","row_index":0,"start_index":0,"end_index":0}""");
        var (refused, request) = Admit(args);
        Assert.Null(request);
        Assert.Equal("BLOCKED", (string?)refused!["status"]);
        args["automation_id"] = JsonSerializer.SerializeToElement("Orders");
        var (mixed, mixedRequest) = Admit(args);
        Assert.Null(mixedRequest);
        Assert.Equal("BLOCKED", (string?)mixed!["status"]);
    }

    [Theory]
    [InlineData("select_set", false, "refused", "Refused")]
    [InlineData("select_range", false, "unknown", "Unknown")]
    [InlineData("select_row", false, "refused", "Refused")]
    [InlineData("select_set", true, "unknown", "Unknown")]
    [InlineData("select_range", true, "refused", "Refused")]
    public async Task SmokeSelectionHonorsTheEarlierDeadline(string action, bool cancelPlan, string status, string delivery)
    {
        var clock = new Microsoft.Extensions.Time.Testing.FakeTimeProvider();
        using var plan = new CancellationTokenSource();
        var response = new TaskCompletionSource<JsonObject>(TaskCreationOptions.RunContinuationsAsynchronously);
        CancellationToken dispatched = default;
        Task<JsonObject> Dispatch(CancellationToken token)
        {
            dispatched = token;
            return response.Task;
        }
        var pending = (Task)Registry.GetMethod("SmokeGridActionAsync", Static)!.Invoke(null,
            [new JsonObject { ["action"] = action }, clock, plan.Token, (Func<bool>)(() => true),
                (Func<CancellationToken, Task<JsonObject>>)Dispatch, (Func<JsonObject, bool>)(_ => true)])!;
        clock.Advance(TimeSpan.FromSeconds(cancelPlan ? 1 : 14));
        Assert.False(dispatched.IsCancellationRequested);
        if (cancelPlan) plan.Cancel();
        else clock.Advance(TimeSpan.FromSeconds(1));
        Assert.True(dispatched.IsCancellationRequested);
        response.SetResult(new JsonObject { ["status"] = status, ["code"] = "UI_ACTION_CANCELLED" });
        await pending;
        var reply = pending.GetType().GetProperty("Result")!.GetValue(pending)!;
        Assert.Equal(delivery, reply.GetType().GetProperty("Delivery")!.GetValue(reply)!.ToString());
        if (status == "refused")
            Assert.Contains(cancelPlan ? "cancelled" : "timed out", (string)reply.GetType().GetProperty("Reason")!.GetValue(reply)!);
    }

    [Fact]
    public void SelectionRangeCannotCrossTheObservationPipe()
    {
        var (result, request) = Admit(Parse("""
            {"action":"select_range","automation_id":"Orders","start_index":0,"end_index":1,"columns":["Name"]}
            """));
        Assert.Null(result);
        Assert.NotNull(request);
        Assert.Equal(0, (int?)request["start_index"]);
        Assert.Equal(1, (int?)request["end_index"]);
        Assert.False(BridgeAccepts(request));
        var (invalid, rejected) = Admit(Parse("""
            {"action":"select_range","automation_id":"Orders","start_index":2,"end_index":1}
            """));
        Assert.Null(rejected);
        Assert.Equal("invalid grid request", (string?)invalid!["reason"]);
    }

    [Fact]
    public void ViewportCarriesOnlyItsReadOnlySelectionExpectationAndNormalizedIdentity()
    {
        var (result, observation) = Admit(Parse("""
            {"action":"viewport","automation_id":"Grid","phase":"after","probe_name":"orders",
             "expect":{"selected_payload_preserved":true},"identity":{"column":7,"columns":[false,"name",0]}}
            """));
        Assert.Null(result);
        Assert.NotNull(observation);
        Assert.True(BridgeAccepts(observation));
        Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""
            {"action":"viewport","automation_id":"Grid","identity":{"column":"7","columns":["name"]},
             "phase":"after","probe_name":"orders","expect":{"selected_payload_preserved":true}}
            """), observation));
        observation["expect"]!["another_expectation"] = true;
        Assert.False(BridgeAccepts(observation));
    }

    [Theory]
    [InlineData(null)]
    [InlineData(0)]
    public void ViewportPositionRequiresAProviderIndex(int? providerIndex)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var projection = new JsonObject
        {
            ["index"] = 7,
            ["row_index"] = providerIndex,
            ["automation_id"] = "order-a",
        };
        object?[] arguments = [projection, null, null, null];

        var row = (JsonObject)grid.GetMethod("ProjectViewportRow", Static)!.Invoke(null, arguments)!;
        var compact = (JsonObject)grid.GetMethod("CompactOwnedVisibilityRow", Static)!.Invoke(null, [projection, new List<string>()])!;

        Assert.True(row.ContainsKey("index"));
        Assert.Equal(providerIndex, (int?)row["index"]);
        Assert.Equal(providerIndex, (int?)arguments[2]);
        Assert.Equal("order-a", (string?)row["identity"]);
        Assert.Equal(providerIndex, (int?)compact["row_index"]);
        Assert.Equal(providerIndex.HasValue ? 7 : (int?)null, (int?)compact["index"]);
    }

    [Theory]
    [InlineData("click_row", null, "clicked", "clicked")]
    [InlineData("right_click_row", "right", "right_clicked", "rightClicked")]
    [InlineData("double_click_row", "double", "double_clicked", "doubleClicked")]
    public void GridGestureReturnsReleasedClickFlagsWithoutClaimingDelivery(string action, string? kind, string topFlag, string resultFlag)
    {
        var bridge = NativeUiActionContractTests.Bridge;
        var grid = bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var pointer = bridge.GetType("FlaUIBridge.Commands.OwnedPointerInput", throwOnError: true)!;
        const BindingFlags nested = BindingFlags.NonPublic;
        var row = JsonNode.Parse("""{"index":2,"row_index":20,"automation_id":"order-a","cells":{"Name":"Order A"}}""")!.AsObject();
        var id = new[] { 1, 20 };
        var match = Activator.CreateInstance(grid.GetNestedType("RowMatch", nested)!, [null, row, id]);
        var binding = Activator.CreateInstance(grid.GetNestedType("OwnedRowBinding", nested)!, [match, id, 20]);
        var point = Activator.CreateInstance(pointer.GetNestedType("Point", nested)!, [-45, 75]);
        var bounds = Activator.CreateInstance(pointer.GetNestedType("Rect", nested)!);
        var receiver = Activator.CreateInstance(pointer.GetNestedType("Receiver", nested)!, [(nint)101, bounds]);
        var target = Activator.CreateInstance(grid.GetNestedType("GestureTarget", nested)!,
            [binding, null, null, id, point, bounds, receiver, 96]);

        var payload = (JsonObject)grid.GetMethod("ProjectGesture", Static)!.Invoke(null, [target, action, new JsonObject()])!;
        var expectedClick = new JsonObject { ["x"] = -45, ["y"] = 75, [resultFlag] = true };
        Assert.Equal("PASS", (string?)payload["status"]);
        Assert.Equal(kind, (string?)payload["click_kind"]);
        Assert.True((bool?)payload[topFlag]);
        Assert.True(JsonNode.DeepEquals(expectedClick, payload["click_result"]));
        Assert.True((bool?)payload["pointer_submitted"]);
        Assert.False((bool?)payload["application_delivery_confirmed"]);
        Assert.Equal("pre_dispatch", (string?)payload["target_evidence"]);

        var contract = bridge.GetType("FlaUIBridge.Commands.NativeUiGridContract", throwOnError: true)!;
        var admit = contract.GetMethod("TryAdmitGestureResult", Static)!.CreateDelegate<Func<JsonObject, JsonObject, bool>>();
        var digest = contract.GetMethod("GestureIdentityDigest", Static)!.CreateDelegate<Func<JsonObject, string>>();
        var witness = new JsonObject
        {
            ["gesture"] = action,
            ["visibleOrdinal"] = 2,
            ["logicalIndex"] = 20,
            ["rowIdentityDigest"] = digest(row),
            ["point"] = new JsonObject { ["x"] = -45, ["y"] = 75 },
        };
        var configuredReply = payload.DeepClone().AsObject();
        configuredReply.Remove("target_evidence");
        if (kind != "double")
        {
            configuredReply.Remove("pointer_submitted");
            configuredReply.Remove("application_delivery_confirmed");
        }
        Assert.True(admit(witness, configuredReply));
        Assert.True(JsonNode.DeepEquals(payload, configuredReply));
        var contradictory = payload.DeepClone().AsObject();
        contradictory["application_delivery_confirmed"] = true;
        Assert.False(admit(witness, contradictory));
        contradictory = payload.DeepClone().AsObject();
        contradictory["target_evidence"] = "post_dispatch";
        Assert.False(admit(witness, contradictory));
        if (kind == "double")
        {
            contradictory = configuredReply.DeepClone().AsObject();
            contradictory.Remove("pointer_submitted");
            Assert.False(admit(witness, contradictory));
        }
    }

    [Fact]
    public void GridRevealAcceptsAnOrdinalChangeOnlyForTheSameBoundRow()
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", true)!;
        var matchType = grid.GetNestedType("RowMatch", BindingFlags.NonPublic)!;
        var bindingType = grid.GetNestedType("OwnedRowBinding", BindingFlags.NonPublic)!;
        var match = grid.GetMethod("MatchesRevealedGestureRow", Static)!;
        var row = JsonNode.Parse("""{"index":2,"row_index":20,"automation_id":"order-a","cells":{"Name":"Order A"}}""")!.AsObject();
        var original = Bind(row, [1, 20], 20);
        var fresh = row.DeepClone().AsObject();
        fresh["index"] = 5;
        Assert.True((bool)match.Invoke(null, [original, Bind(fresh, [1, 20], 20)])!);
        Assert.False((bool)match.Invoke(null, [original, Bind(fresh, [1, 21], 20)])!);
        Assert.False((bool)match.Invoke(null, [original, Bind(fresh, [1, 20], 21)])!);
        fresh["cells"]!["Name"] = "Another order";
        Assert.False((bool)match.Invoke(null, [original, Bind(fresh, [1, 20], 20)])!);

        object Bind(JsonObject evidence, int[] id, int logicalIndex) => Activator.CreateInstance(bindingType,
            [Activator.CreateInstance(matchType, [null, evidence, id]), id, logicalIndex])!;
    }

    [Theory]
    [InlineData(false, false)]
    [InlineData(false, true)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public void GridViewportStopsAtTheFirstStaleScopeOrDisconnectedEffect(bool alreadyScrolled, bool scopeReplaced)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var dispatch = grid.GetMethod("TryDispatchOwnedViewport", Static)!
            .CreateDelegate<Func<Func<bool>, Func<bool>?, Action, bool>>();
        using var connection = new CancellationTokenSource();
        var offsets = new List<int>();
        var nestedScope = new object();
        var attachedScope = nestedScope;
        bool Connected() => !connection.IsCancellationRequested;
        bool OwnsGrid() => ReferenceEquals(attachedScope, nestedScope);
        if (alreadyScrolled)
            Assert.True(dispatch(OwnsGrid, Connected, () => offsets.Add(4)));

        if (scopeReplaced)
            attachedScope = new object();
        var submitted = dispatch(() =>
        {
            if (!scopeReplaced) connection.Cancel();
            return OwnsGrid();
        }, Connected, () => offsets.Add(8));

        Assert.False(submitted);
        int[] expected = alreadyScrolled ? [4] : [];
        Assert.Equal(expected, offsets);
    }

    [Theory]
    [InlineData("stable")]
    [InlineData("other-active-selection")]
    [InlineData("wrong-before-write")]
    [InlineData("target-recycled-during-sibling-read")]
    [InlineData("first-recycled")]
    [InlineData("last-recycled")]
    [InlineData("ambiguous-write")]
    public void SparseGridSelectionReportsOnlyTheObservedOriginalSet(string control)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var apply = grid.GetMethod("ApplyOwnedRangeWrites", Static)!.MakeGenericMethod(typeof(string))
            .CreateDelegate<Func<int, Func<int, Func<int, string?>?>, Func<bool>, Action<int, string>, Func<JsonObject?>,
                Func<JsonObject>, JsonObject?>>();
        int[] requested = [2, 0];
        string[] prepared = ["A", "B", "C"];
        var current = (string[])prepared.Clone();
        var selected = new SortedSet<int> { 1 };
        var writes = new List<string>();
        if (control == "wrong-before-write") current[0] = "wrong peer";
        string? BoundMember(int position)
        {
            if (control == "target-recycled-during-sibling-read" && writes.Count == 1 && position == 0)
                current[requested[1]] = "recycled A";
            var ordinal = requested[position];
            return current[ordinal] == prepared[ordinal] ? current[ordinal] : null;
        }
        void Select(int position, string row)
        {
            writes.Add(row);
            if (position == 0 && control != "other-active-selection") selected.Clear();
            selected.Add(requested[position]);
            if (position != 0) return;
            if (control == "first-recycled") current[2] = "recycled C";
            if (control == "last-recycled") current[0] = "recycled A";
            if (control == "ambiguous-write") throw new InvalidOperationException("lost provider reply");
        }
        JsonObject Refused() => new() { ["status"] = "BLOCKED", ["selection_mutated"] = false };

        var result = apply(requested.Length, _ => BoundMember, () => true, Select,
            () => SetResult(grid, requested, selected), Refused);

        switch (control)
        {
            case "stable":
                Assert.Equal(new[] { "C", "A" }, writes);
                Assert.True((bool?)result!["confirmed_selection"]);
                Assert.Equal(new[] { 0, 2 }, selected);
                Assert.True(JsonNode.DeepEquals(new JsonArray(0, 2), result["observed_selected_indices"]));
                Assert.True(JsonNode.DeepEquals(new JsonArray(2, 0), result["selected_indices"]));
                break;
            case "other-active-selection":
                Assert.Equal(new[] { "C", "A" }, writes);
                Assert.Equal("FAIL", (string?)result!["status"]);
                Assert.False((bool?)result["confirmed_selection"]);
                Assert.True(JsonNode.DeepEquals(new JsonArray(0, 1, 2), result["observed_selected_indices"]));
                break;
            case "wrong-before-write":
                Assert.Empty(writes);
                Assert.Equal(new[] { 1 }, selected);
                Assert.False((bool?)result!["selection_mutated"]);
                break;
            default:
                Assert.Equal(new[] { "C" }, writes);
                Assert.Equal(new[] { 2 }, selected);
                Assert.Null(result);
                break;
        }
    }

    [Theory]
    [InlineData("stable", null)]
    [InlineData("ambiguous", "AMBIGUOUS")]
    [InlineData("offscreen", "BLOCKED")]
    public void IdentitySelectionBindsOnlyUniqueRowsInTheSameVisibleProjection(string control, string? refusal)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var bind = grid.GetMethod("MatchOwnedSetIdentities", Static)!;
        JsonObject?[] rows =
        [
            JsonNode.Parse("""{"index":0,"row_index":40,"cells":{"Label":"First","Order":"A"}}""")!.AsObject(),
            JsonNode.Parse("""{"index":1,"row_index":41,"cells":{"Label":"Gap","Order":"B"}}""")!.AsObject(),
            JsonNode.Parse("""{"index":2,"row_index":42,"cells":{"Label":"Third","Order":"C"}}""")!.AsObject(),
        ];
        if (control == "ambiguous") rows[1]!["cells"]!["Order"] = "C";
        if (control == "offscreen") rows[2] = null;
        object?[] operands = [new[] { "C", "A" }, rows, new List<string> { "Order" }, null, null];

        var denied = (JsonObject?)bind.Invoke(null, operands);

        Assert.Equal(refusal, (string?)denied?["status"]);
        if (denied is null)
        {
            Assert.Equal(new[] { 2, 0 }, (int[])operands[3]!);
            Assert.True(JsonNode.DeepEquals(JsonNode.Parse("""[{"index":2,"row_index":42,"identity":"C"},{"index":0,"row_index":40,"identity":"A"}]"""),
                (JsonArray)operands[4]!));
        }
        else
        {
            Assert.False((bool?)denied["selection_mutated"]);
            if (refusal == "AMBIGUOUS") Assert.Equal(2, denied["matches"]!.AsArray().Count);
        }
    }

    [Fact]
    public void GridRowBindingRejectsARecycledPeerEvenAtTheSameLogicalIndex()
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var row = grid.GetNestedType("OwnedRangeRow", BindingFlags.NonPublic)!;
        var cell = grid.GetNestedType("OwnedRangeCell", BindingFlags.NonPublic)!;
        var kind = Enum.Parse(row.GetConstructors().Single().GetParameters()[2].ParameterType, "DataItem");
        var matches = row.GetMethod("Matches", BindingFlags.Instance | BindingFlags.NonPublic)!;
        object Bind(int peer, string value)
        {
            var cells = Array.CreateInstance(cell, 1);
            cells.SetValue(Activator.CreateInstance(cell, [0, value]), 0);
            return Activator.CreateInstance(row, [new[] { 100, peer }, 7, kind, "Row", "Order", cells])!;
        }

        var first = Bind(31, "original order");
        Assert.True((bool)matches.Invoke(first, [Bind(31, "original order")])!);
        Assert.False((bool)matches.Invoke(first, [Bind(32, "original order")])!);
        Assert.False((bool)matches.Invoke(first, [Bind(31, "recycled order")])!);
    }

    [Fact]
    public void SparseGridSelectionDoesNotCreditAnEqualCountWithAWrongRow()
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var result = SetResult(grid, [0, 2], [0, 1]);
        Assert.Equal("FAIL", (string?)result["status"]);
        Assert.False((bool?)result["confirmed_selection"]);
        Assert.True(JsonNode.DeepEquals(new JsonArray(0, 1), result["observed_selected_indices"]));
    }

    [Theory]
    [InlineData("B", "D", true)]
    [InlineData("D", "B", false)]
    [InlineData("B", null, false)]
    public void SelectedIdentitiesMustStayAtTheirBoundOrdinals(string first, string? last, bool confirmed)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var resolved = JsonNode.Parse("""[{"index":3,"identity":"D"},{"index":1,"identity":"B"}]""")!.AsArray();
        var columns = new List<string> { "Order" };
        var set = Activator.CreateInstance(grid.GetNestedType("OwnedSet", BindingFlags.NonPublic)!,
            [new[] { 3, 1 }, true, columns, columns, resolved])!;
        var indices = new JsonArray(1);
        var rows = new JsonArray(new JsonObject { ["index"] = 1, ["cells"] = new JsonObject { ["Order"] = first } });
        if (last is not null)
        {
            indices.Add(3);
            rows.Add(new JsonObject { ["index"] = 3, ["cells"] = new JsonObject { ["Order"] = last } });
        }

        var result = (JsonObject)grid.GetMethod("OwnedSetResult", Static)!.Invoke(null, [set, indices, rows])!;

        Assert.Equal(confirmed, (bool?)result["confirmed_selection"]);
        Assert.Equal(confirmed ? "PASS" : "FAIL", (string?)result["status"]);
    }

    private static JsonObject SetResult(Type grid, int[] requested, IEnumerable<int> selected)
    {
        var ordinals = new JsonArray();
        var rows = new JsonArray();
        foreach (var index in selected)
        {
            ordinals.Add(index);
            rows.Add(new JsonObject { ["index"] = index, ["selected"] = true });
        }
        var set = Activator.CreateInstance(grid.GetNestedType("OwnedSet", BindingFlags.NonPublic)!,
            [requested, true, new List<string>(), null, null])!;
        return (JsonObject)grid.GetMethod("OwnedSetResult", Static)!.Invoke(null, [set, ordinals, rows])!;
    }

    [Theory]
    [InlineData(null)]
    [InlineData("grid")]
    [InlineData("rowCount")]
    [InlineData("bounds")]
    [InlineData("viewportMembers")]
    [InlineData("rowPeer")]
    [InlineData("rowData")]
    [InlineData("rowIndex")]
    [InlineData("rowBounds")]
    [InlineData("selection")]
    [InlineData("realizedSelection")]
    public void ViewportPreservationRejectsMixedObservations(string? changed)
    {
        var grid = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.GridCommands", throwOnError: true)!;
        var observation = grid.GetNestedType("OwnedViewportObservation", BindingFlags.NonPublic)!;
        var rowMatch = grid.GetNestedType("RowMatch", BindingFlags.NonPublic)!;
        var same = observation.GetMethod("Matches", BindingFlags.Instance | BindingFlags.NonPublic)!;
        object Sample(string? change)
        {
            var members = Array.CreateInstance(rowMatch, change == "viewportMembers" ? 0 : 1);
            if (members.Length > 0)
            {
                var row = JsonNode.Parse("""{"index":0,"row_index":2,"name":"Order A","selected":false,"bounds":{"x":0,"y":25,"width":100,"height":20},"cells":{"Name":"Order A"}}""")!.AsObject();
                if (change == "rowIndex") row["row_index"] = 52;
                if (change == "rowData") row["cells"]!["Name"] = "Order B";
                if (change == "rowBounds") row["bounds"]!["y"] = 30;
                if (change == "selection") row["selected"] = true;
                members.SetValue(Activator.CreateInstance(rowMatch, [null, row, new[] { change == "rowPeer" ? 3 : 2 }]), 0);
            }
            var bounds = new JsonObject { ["x"] = 0, ["y"] = 0, ["width"] = 100, ["height"] = change == "bounds" ? 50 : 100 };
            var selection = Array.CreateInstance(rowMatch, change == "realizedSelection" ? 1 : 0);
            if (selection.Length > 0)
                selection.SetValue(Activator.CreateInstance(rowMatch, [null, new JsonObject { ["name"] = "Order Z" }, new[] { 7 }]), 0);
            return Activator.CreateInstance(observation, [new[] { change == "grid" ? 9 : 1 }, change == "rowCount" ? 99 : 100, bounds, members, selection])!;
        }

        Assert.Equal(changed is null, (bool)same.Invoke(Sample(null), [Sample(changed)])!);
    }

    [Fact]
    public void ViewportComparisonExpectationsAreRefusedWithoutDispatch()
    {
        var (result, observation) = Admit(Parse("""{"action":"viewport","automation_id":"Grid","expect":{"z_unknown":true,"selected_payload_preserved":true,"a_unknown":true}}"""));
        Assert.Null(observation);
        Assert.Equal("unsupported viewport expectations for direct ui_grid helper", (string?)result!["reason"]);
        Assert.Equal("viewport", (string?)result["requested_action"]);
        Assert.Equal("viewport", (string?)result["canonical_action"]);
        Assert.True(JsonNode.DeepEquals(new JsonArray("a_unknown", "z_unknown"), result["requested"]!["unsupported_expectations"]));
        Assert.True(JsonNode.DeepEquals(new JsonArray("selected_payload_preserved"), result["accepted"]!["direct_expectations"]));
    }

    [Theory]
    [InlineData("null", "1", "start_index and end_index are required for range actions")]
    [InlineData("-1", "1", "start_index and end_index must be non-negative")]
    [InlineData("2", "1", "end_index must be greater than or equal to start_index")]
    [InlineData("0", "2147483648", "start_index and end_index must fit the native grid index range")]
    public void InvalidRangeIsRefusedBeforeWindowAdmission(string start, string end, string error)
    {
        var args = Parse($$"""{"action":"assert_range","name":"Grid","start_index":{{start}},"end_index":{{end}}}""");
        var (result, observation) = Admit(args);
        Assert.Null(observation);
        Assert.True(JsonNode.DeepEquals(new JsonObject
        {
            ["status"] = "FAIL",
            ["reason"] = "invalid grid request",
            ["error"] = error,
        }, result));
    }

    [Theory]
    [InlineData("{}")]
    [InlineData("{\"action\":null}")]
    [InlineData("{\"action\":\"snapshot\",\"xpath\":false}")]
    [InlineData("{\"action\":\"snapshot\",\"columns\":[\"Name\",12]}")]
    [InlineData("{\"action\":\"snapshot\",\"rows\":[]}")]
    [InlineData("{\"action\":\"get_state\",\"identity\":\"Name\"}")]
    [InlineData("{\"action\":\"viewport\",\"ensure_visible\":null}")]
    [InlineData("{\"action\":\"visible_rows\",\"row_index\":1.25}")]
    [InlineData("{\"action\":\"visible_rows\",\"unpublished\":1}")]
    public void PublicGridSchemaRejectsMismatchedTypes(string json) => Assert.False(Valid(Parse(json)));

    [Theory]
    [InlineData("""{"action":"rows"}""")]
    [InlineData("""{"action":"snapshot","xpath":"ignored"}""")]
    [InlineData("""{"action":"selected_rows","ensure_visible":true}""")]
    [InlineData("""{"action":"assert_range","start_index":0,"end_index":-1}""")]
    [InlineData("""{"action":"assert_range","start_index":0,"end_index":2147483648}""")]
    public void PrivateGridReadTransportRefusesUnprojectedInputs(string json) =>
        Assert.False(BridgeAccepts(JsonNode.Parse(json)!.AsObject()));

    private static Dictionary<string, JsonElement> Parse(string json) =>
        JsonSerializer.Deserialize<Dictionary<string, JsonElement>>(json)!;

    private static bool Valid(Dictionary<string, JsonElement> args) =>
        (bool)Registry.GetMethod("ValidLegacyGridArguments", Static)!.Invoke(null, [args])!;

    private static (JsonObject? Result, JsonObject? Observation) Admit(Dictionary<string, JsonElement> args)
    {
        object?[] slots = [args, "running", null];
        var result = (CallToolResult?)Registry.GetMethod("AdmitLegacyGrid", Static)!.Invoke(null, slots);
        var payload = result is null ? null : JsonNode.Parse(result.StructuredContent!.Value.GetRawText())!["data"]!.AsObject();
        return (payload, (JsonObject?)slots[2]);
    }

    private static bool BridgeAccepts(JsonObject observation, bool claimWindow = true)
    {
        var command = NativeUiActionContractTests.Bridge.GetType("FlaUIBridge.Commands.NativeUiLegacyDiscoveryCommand", throwOnError: true)!;
        var request = new JsonObject
        {
            ["operation"] = "legacy_discovery",
            ["processId"] = 42,
            ["processIdentity"] = "fixture",
            ["hwnd"] = 101L,
            ["tool"] = "ui_grid",
            ["arguments"] = observation.DeepClone(),
            ["selectedWindow"] = claimWindow ? new JsonObject { ["hwnd"] = "101", ["runtimeId"] = new JsonArray(1, 2, 3) } : null,
        };
        return (bool)command.GetMethod("TryParseEnvelope", Static)!.Invoke(null, [request, 42, null])!;
    }
}
