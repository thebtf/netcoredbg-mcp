using System.Diagnostics;
using System.Text.Json.Nodes;
using FlaUIBridge.Commands;
using NetCoreDbg.Mcp.Stateless.DebugAdapter;
using NetCoreDbg.Mcp.Stateless.NativeScene;
using NetCoreDbg.Mcp.Stateless.NativeUi;
using static NetCoreDbg.Mcp.Stateless.DebugAdapter.LegacySmokeDragPlan;

namespace NetCoreDbg.Mcp.Stateless;

internal static partial class Program
{
    private sealed partial class DebugSessionRegistry
    {
        private static async Task<LegacySmokeUiReply> ExecuteLegacySmokeDragAsync(LegacyWpfScope scope,
            NativeSceneSessionBinding binding, JsonObject window, NativeSceneSessionBinding.InitialStateRoot original,
            Func<bool> current, StealthRestoreHandoff handoff, LegacySmokeDragPlan plan, CancellationToken token)
        {
            var timer = Stopwatch.StartNew();
            using var deadline = CancellationTokenSource.CreateLinkedTokenSource(token);
            deadline.CancelAfter(TimeSpan.FromSeconds(60));
            var ct = deadline.Token;
            bool Current() => !ct.IsCancellationRequested && current();
            var route = new JsonObject();
            var evidence = new JsonObject
            {
                ["status"] = "BLOCKED", ["route"] = "drag", ["route_evidence"] = route,
                ["source"] = plan.Action["source"]?.DeepClone(), ["path"] = plan.Action["path"]!.DeepClone(),
                ["drop"] = plan.Action["drop"]?.DeepClone() ?? new JsonObject(),
                ["modifiers"] = new JsonArray(plan.Modifiers.Select(key => (JsonNode?)JsonValue.Create(key)).ToArray()),
            };
            if (plan.Escape) evidence["cancel"] = new JsonObject { ["key"] = "escape" };
            if (plan.Identity.Count != 0) evidence["identity"] = plan.Identity.DeepClone();
            bool dragDispatched = false;
            bool revealInFlight = false;
            JsonNode? selectionGrid = null;
            JsonObject? sourceGrid = null, dropGrid = null;
            int? sourceLogicalIndex = null;
            try
            {
                if (plan.Source is Endpoint.Row { Reveal: not null } sourceRow)
                {
                    evidence["ensure_visible"] = true;
                    foreach (var key in new[] { "max_scrolls", "scroll_settle_ms" })
                        if (plan.Action[key] is { } option) evidence[key] = option.DeepClone();
                    if (await RevealAsync(sourceRow, "ensure_visible_result").ConfigureAwait(false) is { } denied) return denied;
                }

                var selectedSelector = plan.Source.Scope ?? plan.Drop.Scope;
                string[]? selectedBefore = null;
                if (True(plan.Expect["selected_payload_preserved"]))
                {
                    if (selectedSelector is null || await ReadSelectionAsync(selectedSelector).ConfigureAwait(false) is not { } before)
                        return NoDrag("selected payload evidence unavailable before drag");
                    selectedBefore = before;
                    evidence["selected_payload"] = new JsonObject { ["before"] = Strings(before) };
                }

                var (source, sourceFailure) = await ResolveAsync(plan.Source).ConfigureAwait(false);
                if (sourceFailure is not null) return NoDrag(sourceFailure);
                if (source is not null) route["source_element"] = source.DeepClone();
                JsonObject prepared;
                if (plan.UsesHeldGridRoute)
                {
                    if (ObservedElement(source) is not { } from || ObservedElement(sourceGrid) is not { } grid ||
                        plan.Drop is not Endpoint.Row heldDrop || !Current())
                        return NoDrag("The held Grid drag source or viewport could not be pinned.");
                    var columns = (plan.Action["drop"] as JsonObject)?["columns"] is JsonArray ? heldDrop.Reveal!.Columns : IdentityColumns(plan.Identity);
                    var held = NativePhysicalClick.PrepareHeldGridDragArguments(new(Center(from.Bounds), from), grid,
                        heldDrop.Selector.ToWire(), RowRevealRequest(heldDrop, new JsonObject(), plan.Identity, columns),
                        sourceLogicalIndex, plan.Modifiers, plan.Duration, Math.Max(0, 60_000 - (int)timer.ElapsedMilliseconds));
                    if (held is null) return NoDrag("The held Grid drag could not be admitted in the original viewport.");
                    prepared = held;
                }
                else
                {
                    var resolved = await ResolveShapeAsync(source).ConfigureAwait(false);
                    if (resolved.Failure is { } failure) return failure;
                    prepared = resolved.Request!;
                }
                var shape = prepared["shape"]!.AsObject();
                if (!Current() || NativePhysicalClick.ShapedDragWait(prepared).TotalMilliseconds >= 60_000 - timer.ElapsedMilliseconds)
                    return NoDrag("The resolved drag cannot fit within the released caller deadline.");
                dragDispatched = true;
                var reply = await binding.ChangeControlAsync(NativePhysicalClick.DragTool, prepared, window, original,
                    Current, handoff, ct).ConfigureAwait(false);
                var status = Text(reply["status"]);
                var message = Text(reply["message"]);
                dragDispatched = status is "complete" or "unknown";
                if (!dragDispatched) return NoDrag(message ?? NativePhysicalClick.DragRefused);
                evidence["replayable"] = false;
                if (status == "unknown" && reply["releaseAccepted"] is JsonValue released && released.TryGetValue<bool>(out var accepted))
                    evidence["cleanup"] = new JsonObject { ["release_accepted"] = accepted };
                if (status != "complete" || !Current() || reply["data"] is not JsonObject data || !True(data["dragged"]) ||
                    data["execution"] is not JsonObject execution || !JsonNode.DeepEquals(execution["intent"], shape) ||
                    data["path_points"] is not JsonArray { Count: > 1 } || data["final_pointer"] is not JsonObject)
                    return Unknown(message ?? NativePhysicalClick.DragUnknown);

                MergeActualRoute(data, route);
                if (data["drop_ensure_visible_result"] is { } reveal) evidence["drop_ensure_visible_result"] = reveal.DeepClone();
                evidence["dispatch_outcome"] = Text(execution["outcome"]);
                evidence["cleanup"] = new JsonObject
                {
                    ["modifier_cleanup"] = data["modifier_cleanup"]?.DeepClone(),
                    ["pointer_cleanup"] = data["pointer_cleanup"]?.DeepClone(),
                };
                if (data["no_op"] is { } noOp) evidence["no_op"] = noOp.DeepClone();
                if (data["cancel"] is { } cancel)
                {
                    route["cancel"] = cancel.DeepClone();
                    evidence["cancel"] = cancel.DeepClone();
                }
                if (selectedBefore is not null)
                {
                    string[]? after = null;
                    for (var attempt = 0; attempt < 10; attempt++)
                    {
                        after = await ReadSelectionAsync(selectedSelector!).ConfigureAwait(false);
                        if (after is null) return Unknown("Drag executed, but its selected payload could not be read back. Do not automatically retry.");
                        if (SelectionPreserved(selectedBefore, after)) break;
                        if (attempt < 9) await Task.Delay(100, ct).ConfigureAwait(false);
                    }
                    var preserved = SelectionPreserved(selectedBefore, after!);
                    var selected = new JsonObject { ["before"] = Strings(selectedBefore), ["after"] = Strings(after!), ["preserved"] = preserved };
                    evidence["selected_payload"] = selected;
                    route["selected_payload"] = selected.DeepClone();
                    if (!preserved) return Finish("FAIL", "selected payload was not preserved after drag");
                }
                if (True(plan.Expect["no_op"]))
                {
                    if (data["no_op"] is not JsonObject outcome) return Finish("BLOCKED", "no-op evidence unavailable");
                    if (!True(outcome["expected"]) || plan.Expect["no_op_reason"] is { } expected && !JsonNode.DeepEquals(expected, outcome["reason"]))
                        return Finish("FAIL", "no-op expectation failed");
                }
                return Finish("PASS", null);
            }
            catch (OperationCanceledException) when (dragDispatched || revealInFlight)
            {
                return Unknown("The drag or viewport reveal may have executed before cancellation. Do not automatically retry.");
            }
            catch (OperationCanceledException) when (!token.IsCancellationRequested)
            {
                return NoDrag("The released drag caller deadline expired before pointer dispatch.");
            }

            async Task<(JsonObject? Request, LegacySmokeUiReply? Failure)> ResolveShapeAsync(JsonObject? source)
            {
                if (plan.Drop is Endpoint.Row { Reveal: not null } dropRow)
                {
                    if (await RevealAsync(dropRow, "drop_ensure_visible_result").ConfigureAwait(false) is { } denied) return (null, denied);
                    var (refreshed, refreshFailure) = await ResolveAsync(plan.Source).ConfigureAwait(false);
                    if (refreshFailure is not null)
                        return (null, NoDrag(plan.Source is Endpoint.Row ? "drag source row no longer visible after target ensure-visible" : refreshFailure));
                    if (source is not null && !JsonNode.DeepEquals(source["runtimeId"], refreshed?["runtimeId"]))
                        return (null, NoDrag("The drag source identity changed during target ensure-visible."));
                    source = refreshed;
                }
                var (drop, dropFailure) = await ResolveAsync(plan.Drop).ConfigureAwait(false);
                if (dropFailure is not null) return (null, NoDrag(dropFailure));
                var viewports = new JsonObject?[plan.Path.Length];
                var observedViewports = new Dictionary<Selector, JsonObject>();
                if (plan.PathAware)
                {
                    var partial = new JsonArray();
                    for (var i = 0; i < plan.Path.Length; i++)
                    {
                        if (plan.Path[i].Viewport is not { } selector) continue;
                        if (!observedViewports.TryGetValue(selector, out var viewport))
                        {
                            var (read, reason) = await ObserveEndpointAsync("viewport", selector).ConfigureAwait(false);
                            if (read?["element"] is not JsonObject admitted || ObservedElement(admitted) is null)
                                return (null, NoDrag(reason ?? "The drag waypoint viewport could not be read in the original window."));
                            viewport = admitted;
                            observedViewports.Add(selector, admitted);
                        }
                        viewports[i] = viewport;
                        if (partial.Count == 0) route["waypoint_viewports"] = partial;
                        partial.Add(new JsonObject { ["path_index"] = i, ["element"] = viewport.DeepClone() });
                    }
                }
                if (plan.TryPrepare(source, drop, viewports, sourceGrid, dropGrid, out var prepareFailure) is not { } prepared)
                    return (null, NoDrag(prepareFailure!));
                if (source is not null) route["source_element"] = source.DeepClone();
                if (drop is not null) route["target_element"] = drop.DeepClone();
                return (prepared, null);
            }

            LegacySmokeUiReply Finish(string status, string? reason)
            {
                evidence["status"] = status;
                if (reason is not null) evidence["reason"] = reason;
                return LegacySmokeUiReply.Completed(evidence);
            }

            LegacySmokeUiReply Unknown(string reason)
            {
                evidence["status"] = "BLOCKED";
                evidence["replayable"] = false;
                evidence["dispatch_outcome"] ??= "unknown";
                return LegacySmokeUiReply.Unknown(reason, evidence);
            }

            LegacySmokeUiReply NoDrag(string reason)
            {
                evidence["action_skipped"] = true;
                return LegacySmokeUiReply.Refused(reason, evidence);
            }

            async Task<LegacySmokeUiReply?> RevealAsync(Endpoint.Row row, string field)
            {
                if (!binding.ActionsUseConfiguredBridge) return NoDrag("Owned Grid row reveal requires a configured Grid provider.");
                var request = RowRevealRequest(row, row.Selector.ToWire(), row.IdentityOptions);
                if (!Current() || !NativeUiGridContract.TryGetWriteKind(request, out var kind))
                    return NoDrag("The exact Grid row reveal could not be admitted.");
                revealInFlight = true;
                var reply = await binding.ActAsync(kind, new UiActionRequest(kind, null, null, null, null, null, GridRequest: request),
                    Current, ct, window).ConfigureAwait(false);
                revealInFlight = false;
                var read = reply["result"] as JsonObject;
                if (read is not null) evidence[field] = read.DeepClone();
                var status = NativeUiActionContract.ReadStatus(reply);
                if (status == "succeeded" && Current() && Text(read?["status"]) == "PASS" && !True(reply["cleanupUnconfirmed"])) return null;
                evidence["action_skipped"] = true;
                var reason = NativeUiActionContract.ReadMessage(reply) ?? Text(read?["reason"]) ?? "Grid ensure-visible failed before drag.";
                return status is "succeeded" or "unknown" or "failed" ? Unknown(reason) : NoDrag(reason);
            }

            async Task<(JsonObject? Element, string? Failure)> ResolveAsync(Endpoint endpoint)
            {
                switch (endpoint)
                {
                    case Endpoint.Point point when point.Position.Viewport is { } viewport:
                        return Element(await ObserveEndpointAsync("viewport", viewport).ConfigureAwait(false));
                    case Endpoint.Point:
                        return (null, null);
                    case Endpoint.Element element:
                        return Element(await ObserveEndpointAsync("element", element.Selector).ConfigureAwait(false));
                    case Endpoint.Cached cached:
                        if (cached.Bounds is not { } box)
                        {
                            var entry = scope.GestureCache is { } cache && JsonNode.DeepEquals(cache.Window, window)
                                ? cache.Entries[cached.Id!] as JsonObject : null;
                            return ObservedElement(entry) is not null ? (entry, null) : (null, "The original window's cached element is unavailable.");
                        }
                        var request = new JsonObject
                        {
                            ["kind"] = "cached", ["automation_id"] = cached.Id,
                            ["bounds"] = new JsonObject { ["left"] = box.Left, ["top"] = box.Top, ["right"] = box.Right, ["bottom"] = box.Bottom },
                        };
                        return Element(await ObserveAsync(NativeUiReadContract.SmokeDrag, request).ConfigureAwait(false));
                    case Endpoint.Guarded guarded:
                        var (resolved, reason) = await ObserveAsync(NativeUiReadContract.SmokeDrag, new JsonObject
                        {
                            ["kind"] = "guarded", ["parent"] = guarded.Parent.ToWire(), ["predicate"] = guarded.Predicate.ToWire(),
                            ["maximum_nodes"] = guarded.MaximumNodes,
                        }).ConfigureAwait(false);
                        if (resolved?["admission"] is JsonObject admission)
                        {
                            route["admitted_target"] = admission["target"]?.DeepClone();
                            route["admitted_window"] = admission["window"]?.DeepClone();
                            route["admission_stability"] = admission["stability"]?.DeepClone();
                        }
                        return Element((resolved, reason));
                    case Endpoint.Row row:
                        var (grid, gridReason) = await ObserveEndpointAsync("row", row.Selector, IdentityColumns(row.IdentityOptions)).ConfigureAwait(false);
                        if (grid?["visible_rows"] is not JsonArray rows)
                            return (null, gridReason ?? Text(grid?["reason"]) ?? "Visible Grid row evidence is unavailable.");
                        var matches = rows.OfType<JsonObject>().Where(item => RowMatches(item, row)).Take(2).ToArray();
                        if (matches.Length == 1 && ReferenceEquals(endpoint, plan.Source))
                        {
                            sourceGrid = grid["element"] as JsonObject;
                            if (JsonIntegerInput.TryRead(matches[0]["row_index"], out var index) && index is >= 0 and <= int.MaxValue)
                                sourceLogicalIndex = (int)index;
                        }
                        else if (matches.Length == 1) dropGrid = grid["element"] as JsonObject;
                        return matches.Length switch
                        {
                            1 when matches[0]["element"] is JsonObject rowElement && ObservedElement(rowElement) is not null => (rowElement, null),
                            1 => (null, "The visible Grid row has no exact provider identity and bounds."),
                            0 => (null, "The exact Grid row is not visible."),
                            _ => (null, "The Grid row identity is not unique in the visible viewport."),
                        };
                    default:
                        throw new InvalidOperationException("Unknown smoke drag operand.");
                }
            }

            async Task<string[]?> ReadSelectionAsync(Selector selector)
            {
                if (!binding.ActionsUseConfiguredBridge || selector.XPath is not null) return null;
                var args = selector.ToWire();
                args["action"] = "viewport";
                args["smoke_viewport"] = true;
                args["identity"] = plan.Identity.DeepClone();
                args["expect"] = new JsonObject { ["selected_payload_preserved"] = true };
                var (reply, _) = await ObserveAsync(NativeUiGridContract.ToolGrid, args).ConfigureAwait(false);
                if (reply is null || Text(reply["status"]) != "PASS" || NativeUiActionContract.ReadPreparedRuntimeId(reply["gridRuntimeId"]).Length == 0 ||
                    reply["snapshot"] is not JsonObject snapshot || snapshot["selected_rows"] is not JsonArray rows) return null;
                if (selectionGrid is not null && !JsonNode.DeepEquals(selectionGrid, reply["gridRuntimeId"])) return null;
                selectionGrid ??= reply["gridRuntimeId"];
                var identities = rows.Select(item => item is JsonObject row ? Text(row["identity"]) : null).ToArray();
                return identities.All(item => item is not null) ? identities.OfType<string>().ToArray() : null;
            }

            Task<(JsonObject? Data, string? Failure)> ObserveEndpointAsync(string kind, Selector selector, IReadOnlyList<string>? columns = null)
            {
                if (!binding.ActionsUseConfiguredBridge && kind is ("element" or "viewport"))
                    return ObserveAsync("ui_find_element", selector.ToWire());
                var args = new JsonObject { ["kind"] = kind, ["selector"] = selector.ToWire() };
                if (columns is not null) args["columns"] = Strings(columns);
                return ObserveAsync(NativeUiReadContract.SmokeDrag, args);
            }

            async Task<(JsonObject? Data, string? Failure)> ObserveAsync(string tool, JsonObject request)
            {
                if (!binding.ActionsUseConfiguredBridge && tool != "ui_find_element" &&
                    (tool != NativeUiReadContract.SmokeDrag || Text(request["kind"]) != "cached"))
                    return (null, "This drag operand requires the configured UI provider.");
                ct.ThrowIfCancellationRequested();
                if (!Current()) return (null, "The original owned window is no longer current.");
                var reply = await binding.ObserveLegacyDiscoveryAsync(tool, request, window, original, Current, ct).ConfigureAwait(false);
                if (!Current() || Text(reply["kind"]) != "legacy_discovery" || !JsonNode.DeepEquals(reply["window"], window) ||
                    reply["data"] is not JsonObject data)
                    return (null, Text(reply["error"]) ?? Text(reply["message"]) ?? "The drag operand could not be observed in the original owned window.");
                if (tool == "ui_find_element")
                {
                    if (!True(data["isVisible"]) || !True(data["isEnabled"]) || data["rectangle"] is not JsonObject rectangle ||
                        reply["observedElement"] is not JsonArray runtimeId)
                        return (null, "The packaged provider did not establish one usable drag element.");
                    var pin = rectangle.DeepClone().AsObject();
                    pin["runtimeId"] = runtimeId.DeepClone();
                    return (new JsonObject { ["element"] = pin }, null);
                }
                return (data, null);
            }

            static (JsonObject? Element, string? Failure) Element((JsonObject? Data, string? Failure) read) =>
                read.Data?["element"] is JsonObject observed && ObservedElement(observed) is not null
                    ? (observed, null) : (null, read.Failure ?? "The resolved element has no usable runtime identity and bounds.");
        }

        private static JsonObject RowRevealRequest(Endpoint.Row row, JsonObject request, JsonObject identity, IReadOnlyList<string>? columns = null)
        {
            var options = row.Reveal!;
            request["action"] = "ensure_visible";
            if (row.Index is int index) request["row_index"] = index;
            else request["row_key"] = row.Identity;
            request["identity"] = identity.DeepClone();
            request["columns"] = Strings(columns ?? options.Columns);
            if (options.MaxScrolls is int max) request["max_scrolls"] = max;
            if (options.ScrollSettleMs is int settle) request["scroll_settle_ms"] = settle;
            return request;
        }

        private static JsonArray Strings(IEnumerable<string> values) => new(values.Select(value => (JsonNode?)JsonValue.Create(value)).ToArray());

        private static bool SelectionPreserved(string[] before, string[] after) => before.Length != 0 &&
            before.Distinct(StringComparer.Ordinal).Count() == before.Length && before.SequenceEqual(after, StringComparer.Ordinal);

        private static bool RowMatches(JsonObject item, Endpoint.Row row)
        {
            if (row.Index is int index)
                return JsonIntegerInput.TryRead(item["row_index"] ?? item["index"], out var observed) && observed == index;
            var expected = row.Identity;
            return Text(item["automation_id"]) == expected || Text(item["name"]) == expected ||
                item["cells"] is JsonObject cells && cells.Any(cell => Text(cell.Value) == expected) ||
                item["cell_values"] is JsonArray values && values.OfType<JsonObject>().Any(cell => Text(cell["text"]) == expected);
        }

        private static void MergeActualRoute(JsonObject data, JsonObject route)
        {
            if (data["route_evidence"] is JsonObject additional)
                foreach (var (key, value) in additional) route[key] = value?.DeepClone();
            var points = (JsonArray)data["path_points"]!;
            route["start"] = points[0]!.DeepClone();
            route["drop"] = data["final_pointer"]!.DeepClone();
            route["move_points"] = points.DeepClone();
            route["hold_points"] = data["hold_points"]?.DeepClone();
            route["final_pointer"] = data["final_pointer"]!.DeepClone();
            route["execution"] = data["execution"]!.DeepClone();
        }
    }
}
