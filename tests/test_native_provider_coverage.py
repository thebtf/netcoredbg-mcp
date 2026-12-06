import json

import pytest

from .native_provider_coverage import definitions, indexed_calls, request_coverage
from .native_replacement_verify import save


STAMP = {"card": "NCD-030", "platform": "windows-x64", "sourceSha": "a" * 40, "packageSha256": "b" * 64}


def exchange(i, args, reply=True):
    sent = {"id": i, "method": "tools/call", "params": {"name": "ui_property", "arguments": args}}
    received = {"id": i, "result": {"isError": True, "content": []}}
    return [{"direction": direction, "text": json.dumps(msg)} for direction, msg in
            (("sent", sent), ("received", received)) if reply or direction == "sent"]


def test_coverage_requires_identical_arguments_and_replies_from_both_installed_peers(tmp_path):
    tools = {"ui_property": {"property", "name", "xpath", "root_id"}}
    save(tmp_path / 'wpf-reference-wire.json', exchange(4, {"property": "Name"}) + exchange(5, {"name": "one"}) +
         exchange(6, {"xpath": "missing"}) + exchange(7, {"root_id": None}))
    save(tmp_path / 'wpf-candidate-wire.json', exchange(14, {"property": "Name"}) + exchange(15, {"name": "two"}) +
         exchange(16, {"xpath": "missing"}, reply=False) + exchange(17, {}))
    result = request_coverage(tmp_path, STAMP, tools)
    primary = result['cells']['wpf/primary']
    assert primary['pairedRequests'] == [{"tool": "ui_property", "arguments": {"property": "Name"}, "requestIds": [[4, 14]]}]
    assert primary['missingAnchors'] == ['tool:ui_property/name', 'tool:ui_property/root_id', 'tool:ui_property/xpath']
    assert primary['unanswered']['candidate'] == [16]
    assert result['cells']['wpf/fallback']['peers'] == []
    assert len(result['cells']['wpf/fallback']['missingAnchors']) == 5
    assert result['productStatus'] == 'NOT_QUALIFIED'  # A replied-to request can still be an error.


def test_a_different_card_or_duplicated_frame_cannot_supply_an_observation(tmp_path):
    with pytest.raises(ValueError, match='identified NCD-030'):
        request_coverage(tmp_path, {**STAMP, "card": "NCD-028"})
    frames = exchange(5, {})
    for duplicate in (frames[0], frames[1]):
        with pytest.raises(ValueError, match='duplicate'):
            indexed_calls([*frames, duplicate], {"ui_property"})


def test_released_window_requests_refuse_new_sdk_metadata_even_with_the_same_tool_body():
    frames = exchange(5, {"property": "Name"})
    inventory, unanswered = indexed_calls(frames, {"ui_property"}, released_wire=True)
    assert list(inventory.values()) == [[5]] and unanswered == []
    for key, value in (("resultType", "complete"), ("structuredContent", {"state": "running"})):
        changed = json.loads(frames[1]["text"])
        changed["result"][key] = value
        with pytest.raises(ValueError, match="expected released text-only wire envelope"):
            indexed_calls([frames[0], {**frames[1], "text": json.dumps(changed)}],
                          {"ui_property"}, released_wire=True)


def test_missing_required_wire_distinguishes_validation_from_an_application_refusal():
    from .native_provider_argument_probe import cases, observations

    expected = cases()
    assert len(expected) == 8
    frames = []
    for number, (label, (field, params)) in enumerate(expected.items(), 1):
        assert field not in params["arguments"]
        structured = {"error": "Unsupported or invalid argument."}
        tool_error = label == "ui_set_value.value"
        error_text = "value: Field required" if tool_error else json.dumps(structured)
        sent = {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}
        result = {"jsonrpc": "2.0", "id": number, "result": {"isError": tool_error, "content": [{"type": "text", "text": error_text}]}}
        if not tool_error:
            result["result"]["structuredContent"] = structured
        frames += [{"direction": direction, "text": json.dumps(message)}
                   for direction, message in (("sent", sent), ("received", result))]
    rows = observations(frames, expected)
    assert rows["ui_set_value.value"]["channel"] == "tool-error" and rows["ui_set_value.value"]["namedField"]
    assert rows["ui_property.action"]["channel"] == "tool-body-error" and not rows["ui_property.action"]["namedField"]
    with pytest.raises(ValueError, match="correlated reply"):
        observations(frames[:-1], expected)
    with pytest.raises(ValueError, match="duplicated or invalid tool reply"):
        observations([*frames, frames[-1]], expected)


def test_released_validation_keeps_the_error_channel_without_copying_input_values():
    from .native_provider_argument_probe import require_released_validation

    label = "ui_select_items.indices"
    expected = {"channel": "tool-error", "wireKeys": ["content", "isError"], "namedField": True, "echoedInput": True}
    native = {**expected, "echoedInput": False}
    require_released_validation({"reference": {label: expected}, "candidate": {label: native}}, [label])
    for wrong in ({"echoedInput": True}, {"namedField": False}, {"wireKeys": ["content", "isError", "resultType"]}):
        with pytest.raises(ValueError, match="released argument-error channel and field"):
            require_released_validation({"reference": {label: expected}, "candidate": {label: {**native, **wrong}}}, [label])


def test_successful_action_cannot_count_as_a_missing_argument_refusal():
    from .native_provider_argument_probe import refusal

    reply = {"result": {"isError": False, "content": [{"type": "text", "text": json.dumps({"invoked": True})}]}}
    with pytest.raises(ValueError, match="incomplete request was not refused"):
        refusal(reply, "automation_id")


@pytest.mark.parametrize("gap", [None, "other-request", "body-refusal"])
def test_omissions_bind_to_the_recent_requests_on_an_existing_wire(gap):
    import asyncio

    from .native_provider_argument_probe import capture_omissions, cases

    def frame(direction, **fields):
        return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **fields})}

    class Connection:
        def __init__(self):
            self.next_id = 16
            self.frames = [frame("sent", id=15, method="tools/call",
                                 params={"name": "get_debug_state", "arguments": {}}),
                           frame("received", id=15, result={})]

        async def call(self, method, params):
            request_id = self.next_id
            self.next_id += 1
            self.frames.append(frame("sent", id=request_id, method=method, params=params))
            is_error = gap != "body-refusal"
            text = "indices: Field required" if is_error else json.dumps({"error": "Invalid argument"})
            self.frames.append(frame("received", id=15 if gap == "other-request" else request_id, result={
                "isError": is_error, "content": [{"type": "text", "text": text}],
            }))

    label = "ui_select_items.indices"
    expected = {label: cases()[label]}
    if gap:
        with pytest.raises(ValueError, match="correlated reply" if gap == "other-request" else "released argument-error"):
            asyncio.run(capture_omissions(Connection(), expected, side="candidate"))
    else:
        row = asyncio.run(capture_omissions(Connection(), expected, side="candidate"))[label]
        assert row["id"] == 16 and row["namedField"] and row["channel"] == "tool-error"


@pytest.mark.parametrize("gap", [None, "success", "ambiguous-catalog", "after-launch", "reply-first"])
def test_idle_replay_requires_original_refusals_before_owned_launch(gap):
    from .native_provider_argument_probe import cases, replay_idle_contract
    from .native_replacement_verify import frozen

    def frame(direction, **fields):
        return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **fields})}

    tools = definitions()
    catalog = frozen("catalog")["catalog"]["tools"]
    entries = [catalog[name] for name in tools]
    if gap == "ambiguous-catalog":
        entries.append(entries[0])
    frames = [frame("sent", id=2, method="tools/list", params={}),
              frame("received", id=2, result={"tools": entries})]
    if gap == "reply-first":
        frames.reverse()
    for ident, (label, (field, params)) in enumerate(cases().items(), 3):
        success = gap == "success" and label == "ui_select_items.indices"
        frames.extend((frame("sent", id=ident, method="tools/call", params=params),
                       frame("received", id=ident, result={"isError": not success, "content": [{"type": "text",
                             "text": json.dumps({"data": {"selected": 1}}) if success else f"{field}: Field required"}]})))
    launch = frame("sent", id=ident + 1, method="tools/call", params={"name": "start_debug", "arguments": {}})
    frames.insert(2 if gap == "after-launch" else len(frames), launch)
    if gap is None:
        replay = replay_idle_contract(frames, tools, "reference")
        assert replay["descriptors"]["ui_get_selected_item"] == catalog["ui_get_selected_item"]
        assert replay["omissions"]["ui_select_items.indices"]["reportedError"] == "indices: Field required"
    else:
        with pytest.raises(ValueError):
            replay_idle_contract(frames, tools, "reference")


def test_provider_descriptors_do_not_mask_contract_drift_as_an_invoke_safety_change():
    from .native_provider_argument_probe import require_provider_descriptors
    from .native_replacement_verify import frozen

    catalog = frozen("catalog")["catalog"]["tools"]
    reference = {name: catalog[name] for name in definitions()}
    candidate = {**reference, "ui_invoke": {**reference["ui_invoke"],
        "description": "Invoke the selected control through InvokePattern. A prior observation remains pinned. No physical click or automatic retry.",
        "annotations": {"openWorldHint": False, "readOnlyHint": False}}}
    require_provider_descriptors(reference, reference, side="reference")
    require_provider_descriptors(candidate, reference, side="candidate")
    for wrong in ({**candidate["ui_invoke"], "description": reference["ui_invoke"]["description"]},
                  {**candidate["ui_invoke"], "inputSchema": {**candidate["ui_invoke"]["inputSchema"], "required": ["xpath"]}},
                  {**candidate["ui_invoke"], "annotations": {"openWorldHint": False, "readOnlyHint": True}}):
        with pytest.raises(ValueError, match="candidate provider descriptor differs"):
            require_provider_descriptors({**candidate, "ui_invoke": wrong}, reference, side="candidate")


@pytest.mark.parametrize("gap", [None, "other-stage", "other-selector", "same-sample", "other-owner", "changed-selection",
                                 "ordered-primary", "repeated-primary"])
def test_selected_xpath_replay_binds_the_original_request_to_its_own_fresh_receiver(gap):
    from .native_provider_coverage import replay_selected_xpath
    from .native_provider_reads_consumer import released_envelope, selected_xpath_cases
    from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES

    def exchange_at(ident, name, args, data):
        request = {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                   "params": {"name": name, "arguments": args}}
        response = {"jsonrpc": "2.0", "id": ident, "result": {"structuredContent": {**released_envelope("running"), "data": data}}}
        return [{"direction": direction, "text": json.dumps(message)}
                for direction, message in (("sent", request), ("received", response))]

    primary = gap in ("ordered-primary", "repeated-primary")
    case, args = next(selected_xpath_cases(not primary))
    receiver = {"schemaVersion": 1, "exitRequested": False, "phase": "main", "pid": 47, "processStartTicks": 200,
                "rootAutomationId": ROOT_ID, "markerAutomationId": MARKER_ID, "markerNames": MARKERS,
                "windows": [{"role": "main", "title": TITLES["main"], "visible": True, "handle": "500", "identityKind": "hwnd",
                             "automationId": "DiscoveryMainWindow", "root": {"automationId": ROOT_ID},
                             "marker": {"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}}],
                "markers": [{"windowRole": "main", "automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}],
                "input": {"mainPointer": 0}, "patternControls": {"selected": [2]}}
    starts = exchange_at(7, "get_debug_state", {}, {"debuggeePid": 47})
    selected = {"index": 2, "automationId": "PatternItem2", "name": "Pattern item 2", "controlType": "ListItem"}
    if primary:
        selected.update(selected=True, selected_count=1, method="SelectionPattern")
    actual = exchange_at(8, "ui_get_selected_item", {**args, "xpath": "Wrong"} if gap == "other-selector" else args, selected)
    frames = starts + actual + exchange_at(9, "ui_get_selected_item", args, selected)
    before = {"label": f"selected-selectors/{case}:before", "nextRequest": 8, "observation": {**receiver, "seq": 1}}
    after = {"label": f"selected-selectors/{case}:after", "nextRequest": 9, "observation": {**receiver, "seq": 2}}
    if gap == "other-stage":
        before["nextRequest"], after["nextRequest"] = 9, 10
    elif gap == "same-sample":
        after["observation"]["seq"] = 1
    elif gap == "other-owner":
        after["observation"]["pid"] = 48
    elif gap == "changed-selection":
        after["observation"]["patternControls"] = {"selected": []}
    samples, profile = [before, after], "fallback"
    if primary:
        profile = "primary"
        backstop, backstop_args = list(selected_xpath_cases(False))[1]
        frames = starts + actual + exchange_at(9, "ui_get_selected_item", backstop_args, selected)
        offset = 2 if gap == "ordered-primary" else 0
        samples.extend(({"label": f"selected-selectors/{backstop}:before", "nextRequest": 9,
                         "observation": {**receiver, "seq": 1 + offset}},
                        {"label": f"selected-selectors/{backstop}:after", "nextRequest": 10,
                         "observation": {**receiver, "seq": 2 + offset}}))
    if gap is None or gap == "ordered-primary":
        replay = replay_selected_xpath(frames, samples, "wpf", "candidate", profile)
        row = replay["selected-selectors/xpath"]
        assert row["calls"][0]["request"]["id"] == 8 and row["fixtureSequences"] == [1, 2]
        if primary:
            assert replay["selected-selectors/xpath-backstop"]["fixtureSequences"] == [3, 4]
    else:
        with pytest.raises(ValueError):
            replay_selected_xpath(frames, samples, "wpf", "candidate", profile)


def test_a_reference_false_empty_is_replayable_but_not_equivalent_to_the_right_row():
    from .native_pattern_actions_consumer import selected_row_observation

    empty = {"index": -1, "automationId": "", "controlType": "", "name": ""}
    actual = {"index": 2, "automationId": "PatternItem2", "controlType": "ListItem", "name": "Pattern item 2"}
    reference = selected_row_observation(empty, [2], True, "avalonia", "reference")
    assert reference == {"reply": empty, "receiver": [2], "falseEmpty": True}
    assert reference != selected_row_observation(actual, [2], True, "avalonia", "candidate")
    with pytest.raises(ValueError, match="wrong first selected receiver"):
        selected_row_observation(empty, [2], True, "avalonia", "candidate")


def test_inventory_uses_the_frozen_per_tool_denominator():
    tools = definitions()
    assert len(tools) == 9 and sum(1 + len(fields) for fields in tools.values()) == 41
