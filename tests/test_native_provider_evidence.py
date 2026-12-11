import json
from copy import deepcopy

import pytest

from .native_provider_evidence import bind_stage_rows, original_tool_pairs, require_single_lifetime


def exchange(ident):
    return {
        "request": {"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                    "params": {"name": "ui_set_value", "arguments": {"automation_id": "PatternRange", "value": 10}}},
        "response": {"jsonrpc": "2.0", "id": ident, "result": {"content": [{"type": "text", "text": "10"}], "isError": False}},
    }


def bracket(label, seq, next_request):
    return {"label": label, "nextRequest": next_request, "observation": {
        "pid": 47, "processStartTicks": "400", "handle": "1020", "seq": seq, "sampledSeq": seq,
        "events": {"mouse": 0}, "childEvents": {"focus": 0},
    }}


@pytest.mark.parametrize("gap", [None, "other-stage", "different-reply", "stale-decoy", "foreign-effects"])
def test_an_identical_request_from_another_stage_cannot_replace_the_original(gap):
    first, later = exchange(10), exchange(20)
    frames = [{"direction": direction, "text": json.dumps(call[key])} for call in (first, later)
              for direction, key in (("sent", "request"), ("received", "response"))]
    originals = original_tool_pairs(frames)
    marks = [bracket("before-patterns", 1, 10), bracket("after-patterns", 2, 11),
             bracket("before-pattern-edges", 3, 20), bracket("after-pattern-edges", 4, 21)]
    bound = {"pid": 49, "windows": {"main": {"hwnd": "2210"}}}
    rows = {"tool:ui_set_value": {"calls": [first]}, "edges/tool:ui_set_value": {"calls": [later]}}
    if gap == "other-stage":
        rows["tool:ui_set_value"]["calls"] = [later]
    elif gap == "different-reply":
        rows = deepcopy(rows)
        rows["tool:ui_set_value"]["calls"][0]["response"]["result"]["isError"] = True
    elif gap == "stale-decoy":
        marks[1]["observation"]["sampledSeq"] = 1
    elif gap == "foreign-effects":
        marks[1]["observation"]["events"]["mouse"] = 1
    if gap is None:
        origins = bind_stage_rows(rows, originals, marks, bound)
        assert origins["tool:ui_set_value"] == {"requestIds": [10], "firstRequest": 10, "nextStageRequest": 11}
        assert origins["edges/tool:ui_set_value"] == {"requestIds": [20], "firstRequest": 20, "nextStageRequest": 21}
    else:
        with pytest.raises(ValueError):
            bind_stage_rows(rows, originals, marks, bound)


def test_named_action_cannot_borrow_the_nearby_regular_pattern_exchange():
    original, earlier = exchange(20), exchange(10)
    marks = [bracket("before-patterns", 1, 10), bracket("after-patterns", 2, 11),
             bracket("before-named", 3, 20), bracket("after-named", 4, 21)]
    originals = {10: earlier, 20: original}
    bound = {"pid": 49, "windows": {"main": {"hwnd": "2210"}}}
    key = "candidate-safety/idless-invoke"
    origins = bind_stage_rows({key: {"calls": [original]}}, originals, marks, bound)
    assert origins[key]["requestIds"] == [20]
    with pytest.raises(ValueError, match="not the original occurrence"):
        bind_stage_rows({key: {"calls": [earlier]}}, originals, marks, bound)


@pytest.mark.parametrize("gap", [None, "premature", "stale-data", "failed-stop"])
def test_retired_ui_target_cannot_answer_read_or_reuse_a_pre_stop_reply(gap):
    from .native_provider_evidence import retired_read_cases, retired_read_facts
    from .native_provider_reads_consumer import released_envelope

    stop = exchange(10)
    stop["request"]["params"] = {"name": "stop_debug", "arguments": {}}
    stop["response"]["result"] = {"structuredContent": {"state": "idle", "data": {"success": True}}}
    originals = {10: stop}
    error = "No debug session is active. Start debugging first."
    for i, (name, args) in enumerate(retired_read_cases().items(), 11):
        pair = exchange(i)
        pair["request"]["params"] = {"name": name, "arguments": args}
        pair["response"]["result"] = {"structuredContent": released_envelope("idle", error=error)}
        originals[i] = pair
    if gap == "premature":
        before = originals.pop(11)
        before["request"]["id"] = before["response"]["id"] = 9
        originals[9] = before
    elif gap == "stale-data":
        originals[11]["response"]["result"]["structuredContent"]["data"] = {"text": "old field"}
    elif gap == "failed-stop":
        stop["response"]["result"]["structuredContent"]["state"] = "running"
    if gap is None:
        assert list(retired_read_facts(originals)) == ["ui_read_text", "ui_get_selected_item"]
    else:
        with pytest.raises(ValueError):
            retired_read_facts(originals)


def test_two_occurrences_inside_one_stage_cannot_share_a_named_selector_sample():
    first, missing = exchange(10), exchange(12)
    for pair, args in ((first, {"property": "Name", "automation_id": "ScopedMarker"}),
                       (missing, {"property": "Name", "automation_id": "NotThere"})):
        pair["request"]["params"] = {"name": "ui_property", "arguments": {"action": "read", **args}}
    marks = [bracket("selectors/before-selector-reads", 1, 10), bracket("selectors/after-selector-reads", 2, 13)]
    bound = {"pid": 49, "windows": {"main": {"hwnd": "2210"}}}
    fixture = [{"label": "selectors/ui_property/unscoped-name", "nextRequest": 11, "observation": {}}]
    with pytest.raises(ValueError, match="does not match the concrete receiver sample"):
        bind_stage_rows({"selectors/tool:ui_property/unscoped-name": {"calls": [missing]}}, {10: first, 12: missing},
                        marks, bound, fixture_journal=fixture)


@pytest.mark.parametrize("gap", [None, "reopened", "outside", "unacknowledged-stop", "running-stop"])
def test_only_one_bound_launch_and_stop_can_supply_a_provider_observation(gap):
    start = exchange(5)
    start["request"]["params"] = {"name": "start_debug", "arguments": {"pre_build": False}}
    start["response"]["result"] = {"structuredContent": {"data": {"success": True}}}
    stop = exchange(11)
    stop["request"]["params"] = {"name": "stop_debug", "arguments": {}}
    stop["response"]["result"] = {"structuredContent": {"state": "idle", "data": {"success": True}}}
    originals = {5: start, 10: exchange(10), 11: stop}
    origins = {"tool:ui_set_value": {"requestIds": [10], "firstRequest": 10, "nextStageRequest": 11}}
    if gap == "unacknowledged-stop":
        stop["response"]["result"]["structuredContent"]["data"]["success"] = False
    elif gap == "running-stop":
        stop["response"]["result"]["structuredContent"]["state"] = "running"
    elif gap == "reopened":
        originals[12] = deepcopy(start)
        originals[12]["request"]["id"] = 12
        originals[12]["response"]["id"] = 12
    if gap == "outside":
        origins["tool:ui_set_value"]["nextStageRequest"] = 12
    if gap is None:
        assert require_single_lifetime(originals, origins) == {"start_debug": 5, "stop_debug": 11}
    else:
        with pytest.raises(ValueError):
            require_single_lifetime(originals, origins)


def provider_selection_fixture():
    from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES

    marker = {"automationId": MARKER_ID, "name": MARKERS["main"], "controlType": MARKER_TYPE}
    return {"schemaVersion": 1, "exitRequested": False, "phase": "main", "pid": 47,
               "processStartTicks": "200", "rootAutomationId": ROOT_ID, "markerAutomationId": MARKER_ID,
               "markerNames": MARKERS, "input": {"mainPointer": 0},
               "windows": [{"role": "main", "title": TITLES["main"], "visible": True, "handle": "500",
                            "identityKind": "hwnd", "automationId": "DiscoveryMainWindow",
                            "root": {"automationId": ROOT_ID}, "marker": marker}],
               "markers": [{"windowRole": "main", **marker}]}


def released_tool_result(payload):
    return {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}


@pytest.mark.parametrize("gap", [None, "different-wire", "receiver-did-not-change", "other-window", "structured-result"])
def test_matched_invoke_must_replay_the_raw_method_and_owned_activation(gap):
    from .native_provider_evidence import replay_pattern_rows
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = provider_selection_fixture()
    args = {"automation_id": "PatternInvoke"}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_invoke", "arguments": args}
    payload = {**released_envelope("running"), "data": {
        "found": True, "automationId": "PatternInvoke", "name": "Pattern action", "controlType": "Button",
        "className": "Button", "rect": {"width": 30, "height": 15}, "invoked": True,
        "method": "OtherMethod" if gap == "different-wire" else "InvokePattern",
    }}
    pair["response"]["result"] = {"structuredContent": payload} if gap == "structured-result" else released_tool_result(payload)
    rows = {"tool:ui_invoke": {"calls": [pair], "facts": {"observations": [
        {"selector": args, "error": None, "method": "InvokePattern", "receiverDelta": 1},
    ]}}}
    before = {**fixture, "seq": 3, "patternControls": {"invokeCount": 2}}
    after = deepcopy(before)
    after.update(seq=4, patternControls={"invokeCount": 2 if gap == "receiver-did-not-change" else 3})
    if gap == "other-window":
        after["windows"][0]["handle"] = "600"
    samples = [{"label": "pattern-sample", "nextRequest": 10 + offset, "observation": sample}
               for offset, sample in enumerate((before, after))]
    bound = state(before, required=("main",))
    if gap is None:
        replay_pattern_rows(rows, (samples, bound), "wpf", "primary", "candidate")
    else:
        with pytest.raises(ValueError):
            replay_pattern_rows(rows, (samples, bound), "wpf", "primary", "candidate")


def scoped_invoke_trial(first_id, *, timeout=False, gap=None):
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 20}
    bound = state(fixture, required=("main",))
    selector = {"name": "Pattern action", "control_type": "Button", "root_id": "PatternGroup"}
    if gap == "selector":
        selector = {**selector, "root_id": "AnotherRoot"}
    plan = ({"automation_id": "PatternInvoke"}, {"name": "Pattern action"}, selector,
            {"xpath": "//*[@AutomationId='PatternInvoke']"})
    pre_effect = "Get element info timed out after 5 seconds"
    xpath_error = ("XPath search requires FlaUI backend. "
                   "Use automationId/name/controlType for invoke on pywinauto.")
    button = {"automationId": "PatternInvoke", "name": "Pattern action", "controlType": "Button"}
    body = {**button, "invoked": True, "method": "InvokePattern"}
    calls, observations, samples = [], [], []
    count = 0
    controls = {"invokeCount": count, "buttonPointerCount": 0}
    for index, args in enumerate(plan):
        ident = first_id + index
        samples.append({"label": "pattern-sample", "nextRequest": ident,
                        "observation": {**fixture, "seq": 20 + index, "patternControls": controls}})
        if index < 3 and not (gap == "missing-witness" and index == 2):
            report = {
                "pid": bound["pid"], "started": bound["started"],
                "hwnd": bound["windows"]["main"]["hwnd"], "readerPid": 123, "pywinauto": "0.6.9",
                "selector": args, "matchCount": 1, "rootRuntimeId": [7, 1],
                "scopeRuntimeId": [7, 2] if "root_id" in args else None,
                "receiver": {**button, "pid": bound["pid"], "wrapper": "ButtonWrapper",
                             "runtimeId": [7, 3], "enabled": True, "hasPattern": True},
            }
            samples.append({"label": "owned-provider-patterns/fallback-invoke",
                            "nextRequest": ident, "observation": report})
        error = xpath_error if index == 3 else pre_effect if index == 2 and timeout else None
        payload = released_envelope("running", error=error)
        if not error:
            payload["data"] = body
        if index == 2 and gap == "data":
            payload["data"] = None
        if index == 2 and gap == "wrong-error":
            payload = released_envelope("running", error="Invoke timed out after 5 seconds")
        pair = exchange(ident)
        pair["request"]["params"] = {"name": "ui_invoke", "arguments": args}
        pair["response"]["result"] = released_tool_result(payload)
        calls.append(pair)
        delta = int(not error)
        observations.append({"selector": args, "error": error,
                             "method": None if error else "InvokePattern", "receiverDelta": delta})
        if index == 2 and gap in ("unexpected-effect", "double-effect"):
            delta += 1
        if index == 2 and gap == "no-effect":
            delta = 0
        count += delta
        controls = {"invokeCount": count,
                    "buttonPointerCount": int(index >= 2 and gap == "pointer-effect")}
    samples.append({"label": "pattern-sample", "nextRequest": first_id + len(plan),
                    "observation": {**fixture, "seq": 20 + len(plan), "patternControls": controls}})
    if gap == "wrong-fact":
        observations[1]["receiverDelta"] = 0
    return {"calls": calls, "facts": {"observations": observations}}, (samples, bound)


@pytest.mark.parametrize(("gap", "framework", "profile", "side"), [
    (None, "avalonia", "fallback", "reference"),
    ("healthy", "avalonia", "fallback", "reference"),
    ("candidate", "avalonia", "fallback", "candidate"),
    ("primary", "avalonia", "primary", "reference"),
    ("framework", "wpf", "fallback", "reference"),
    *((gap, "avalonia", "fallback", "reference") for gap in (
        "selector", "wrong-error", "data", "unexpected-effect", "pointer-effect", "missing-witness",
        "wrong-stage",
    )),
])
def test_scoped_invoke_replay_requires_the_released_timeout(gap, framework, profile, side):
    from .native_provider_evidence import replay_pattern_rows

    row, journal = scoped_invoke_trial(34, timeout=gap != "healthy", gap=gap)
    if gap == "primary":
        for pair in row["calls"][:2]:
            payload = json.loads(pair["response"]["result"]["content"][0]["text"])
            payload["data"].update(found=True, className="Button", rect={"width": 30, "height": 15})
            pair["response"]["result"] = released_tool_result(payload)
    stage = "tool:ui_invoke"
    if gap == "wrong-stage":
        stage = "edges/tool:ui_invoke"
        row["facts"] = {"cases": row["facts"]["observations"]}
    inputs = {stage: row}, journal, framework, profile, side
    if gap in (None, "healthy"):
        assert replay_pattern_rows(*inputs, qualifying=True) == {stage}
    else:
        reason = "ui_invoke was an error|ui_invoke receiver|pinned fallback|pre-effect timeout"
        with pytest.raises(ValueError, match=reason):
            replay_pattern_rows(*inputs, qualifying=True)


@pytest.mark.parametrize("gap", [
    None, "healthy", "same-timeout", "no-effect", "double-effect", "wrong-fact", "interposed",
])
def test_scoped_invoke_correction_retains_only_the_original_different_requests(gap):
    from .native_provider_evidence import avalonia_scoped_invoke_correction

    reference, reference_journal = scoped_invoke_trial(34, timeout=gap != "healthy")
    candidate, candidate_journal = scoped_invoke_trial(56, timeout=gap == "same-timeout", gap=gap)
    if gap == "interposed":
        candidate["calls"][-1]["request"]["id"] += 1
    args = reference, candidate, {"reference": reference_journal, "candidate": candidate_journal}
    if gap is None:
        assert avalonia_scoped_invoke_correction(*args) == {
            "kind": "released-avalonia-scoped-invoke-timed-out-before-effect",
            "referenceRequestId": 36, "candidateRequestId": 58,
        }
    else:
        with pytest.raises(ValueError):
            avalonia_scoped_invoke_correction(*args)


@pytest.mark.parametrize("changed_reply", [False, True])
def test_property_value_must_match_the_original_read_and_fixture(changed_reply):
    from .native_provider_evidence import replay_read_rows
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"selected": [2]}}
    marker = fixture["markers"][0]
    args = {"action": "read", "automation_id": marker["automationId"], "property": "Name"}
    facts = {"status": "PASS", "value": marker["name"], "selector": {"automation_id": marker["automationId"]}, "property": "Name"}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_property", "arguments": args}
    data = {**facts, "value": "Other receiver"} if changed_reply else facts
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": data})
    rows = {"tool:ui_property": {"calls": [pair], "facts": facts}}
    journal = [], state(fixture, required=("main",))
    if changed_reply:
        with pytest.raises(ValueError, match="fixture publishes"):
            replay_read_rows(rows, journal, fixture, "wpf", "primary", "candidate")
    else:
        assert replay_read_rows(rows, journal, fixture, "wpf", "primary", "candidate") == set(rows)


@pytest.mark.parametrize("gap", [None, "substituted-miss", "matched-miss", "matched-fail"])
def test_scoped_read_criterion_cannot_borrow_a_missing_marker_read(gap):
    from .native_provider_evidence import replay_read_rows
    from .native_provider_reads_consumer import ABSENT_AUTOMATION_ID, released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"selected": [2]}}
    selector = {"automation_id": fixture["markerAutomationId"], "root_id": fixture["rootAutomationId"]}
    args = {"action": "read", "property": "AutomationId", **selector}
    facts = {"status": "PASS", "property": "AutomationId", "value": fixture["markerAutomationId"], "selector": selector}
    if gap == "substituted-miss":
        args = {"action": "read", "property": "Name", "automation_id": ABSENT_AUTOMATION_ID}
        facts = {"status": "PASS", "property": "Name", "value": None, "selector": {"automation_id": ABSENT_AUTOMATION_ID}}
    elif gap == "matched-miss":
        facts["value"] = None
    elif gap == "matched-fail":
        facts = {"status": "FAIL", "reason": "Provider read failed."}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_property", "arguments": args}
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": facts})
    rows = {"AC-030-1": {"calls": [pair], "facts": facts}}
    journal = [], state(fixture, required=("main",))
    if gap is None:
        assert replay_read_rows(rows, journal, fixture, "wpf", "primary", "candidate") == set(rows)
    else:
        with pytest.raises(ValueError):
            replay_read_rows(rows, journal, fixture, "wpf", "primary", "candidate")


@pytest.mark.parametrize("root", ["ProviderSelectorRoot", "ScopedRoot"])
def test_avalonia_precedence_cannot_borrow_the_marker_only_scope(root):
    from .native_provider_evidence import replay_read_rows
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"selected": [2]}}
    selector = {"automation_id": "PatternItem2", "root_id": root}
    args = {"action": "read", "property": "Name", **selector}
    facts = {"status": "PASS", "property": "Name", "value": "Pattern item 2", "selector": selector}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_property", "arguments": args}
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": facts})
    stage = "selector-precedence/tool:ui_property/conflict-control"
    rows = {stage: {"calls": [pair], "facts": facts}}
    journal = [{"label": "selector-precedence/ui_property/conflict-control", "nextRequest": 11,
                "observation": {**fixture, "seq": 4}}], state(fixture, required=("main",))
    if root == "ProviderSelectorRoot":
        assert replay_read_rows(rows, journal, fixture, "avalonia", "primary", "candidate") == {stage}
    else:
        with pytest.raises(ValueError, match="common root"):
            replay_read_rows(rows, journal, fixture, "avalonia", "primary", "candidate")


@pytest.mark.parametrize("gap", [None, "missing-xpath", "missing-name"])
def test_successful_text_is_not_a_substitute_for_competing_selector_arguments(gap):
    from .native_provider_evidence import replay_read_rows
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"selected": [2]}}
    args = {"automation_id": "ScopedMarker", "name": "Pattern item 2", "xpath": "//*[@AutomationId='PatternItem2']",
            "root_id": "ProviderSelectorRoot"}
    if gap:
        args.pop(gap.removeprefix("missing-"))
    facts = {"text": "Main marker", "source": "Name", "refused": False}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_read_text", "arguments": args}
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": {
        "text": facts["text"], "source": facts["source"]}})
    stage = "selector-precedence/tool:ui_read_text/id-first"
    rows = {stage: {"calls": [pair], "facts": facts}}
    samples = [{"label": "selector-precedence/ui_read_text/id-first", "nextRequest": 11,
                "observation": {**fixture, "seq": 4}}]
    verifier_args = (rows, (samples, state(fixture, required=("main",))), fixture, "avalonia", "primary", "candidate")
    if gap is None:
        assert replay_read_rows(*verifier_args) == {stage}
    else:
        with pytest.raises(ValueError, match="wrong competing selectors"):
            replay_read_rows(*verifier_args)


@pytest.mark.parametrize(("variant", "gap"), [(variant, gap) for variant in ("action", "property")
                                                 for gap in (None, "accepted", "next-step")] + [("action", "wrong-action")])
def test_replayed_invalid_input_keeps_released_recovery_fields(variant, gap):
    from . import native_provider_reads_consumer as reads
    from .native_provider_evidence import replay_read_rows
    from .native_window_discovery_consumer import Call, state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"selected": [2]}}
    args = {"action": "write" if variant == "action" else "read", "automation_id": reads.TEXT_AUTOMATION_ID}
    if variant == "action":
        args["property"] = "Name"
        body = {"status": "FAIL", "reason": reads.UNKNOWN_ACTION_REASON, "action": "write",
                "accepted_actions": reads.ACCEPTED_ACTIONS, "next_step": reads.UNKNOWN_ACTION_NEXT_STEP}
    else:
        body = {"status": "FAIL", "reason": reads.INVALID_PROPERTY_REASON,
                "accepted_properties": reads.ACCEPTED_PROPERTIES, "next_step": reads.INVALID_PROPERTY_NEXT_STEP}
    if gap == "next-step": body.pop("next_step")
    if gap == "accepted": body.pop("accepted_actions" if variant == "action" else "accepted_properties")
    if gap == "wrong-action" and variant == "action": body["action"] = "read"
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_property", "arguments": args}
    pair["response"]["result"] = released_tool_result({**reads.released_envelope("running"), "data": body})
    facts = reads.property_facts(Call("ui_property", args, pair["request"], pair["response"]))
    rows = {"tool:ui_property/" + variant: {"facts": facts, "calls": [pair]}}
    replay_args = (rows, ([], state(fixture, required=("main",))), fixture, "wpf", "primary", "candidate")
    if gap is None:
        assert replay_read_rows(*replay_args) == rows.keys()
    else:
        with pytest.raises(ValueError, match="recovery fields"):
            replay_read_rows(*replay_args)


@pytest.mark.parametrize("gap", [None, "stale", "later-effect", "wrong-request", "missing-before"])
def test_ordinary_reads_require_fresh_unchanged_receiver_around_the_requests(gap):
    from .native_provider_evidence import require_unchanged_read_receiver
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"invokeCount": 0}}
    before = {**fixture, "seq": 4}
    fresh = {**fixture, "seq": 4 if gap == "stale" else 5,
             "patternControls": {"invokeCount": 1 if gap == "later-effect" else 0}}
    samples = [{"label": "before-reads", "nextRequest": 7, "observation": before},
               {"label": "after-reads", "nextRequest": 10 if gap == "wrong-request" else 11, "observation": fresh}]
    if gap == "missing-before":
        samples.pop(0)
    bound = state(fixture, required=("main",))
    arguments = (samples, bound, fixture, {}, 7, 11, {"windows": ["main"], "input": fixture["input"]})
    if gap is None:
        require_unchanged_read_receiver(*arguments)
    else:
        with pytest.raises(ValueError):
            require_unchanged_read_receiver(*arguments)


@pytest.mark.parametrize("gap", [None, "success", "activation", "between", "reused", "stale", "wrong-selector", "borrowed-window",
                                  "after-named-restore", "after-changed-restore", "after-foreign-marker"])
def test_foreign_invoke_requires_the_original_refusal_and_unchanged_window(gap):
    from .native_pattern_actions_consumer import FOREIGN_INVOKE_CASES
    from .native_provider_evidence import replay_foreign_invokes
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 1}
    bound = state(fixture, required=("main",))
    reason = "No element matches the requested selector in the bound window."
    safety, origins = {}, {}
    samples = [{"label": "pattern-sample", "nextRequest": 10,
                "observation": {**fixture, "seq": 19, "patternControls": {"invokeCount": 4}}}]
    if gap == "reused":
        samples.insert(0, {"label": "pattern-sample", "nextRequest": 8,
                           "observation": {**fixture, "seq": 20, "patternControls": {"invokeCount": 2}}})
    for ident, (key, args) in enumerate(FOREIGN_INVOKE_CASES, 10):
        stage = f"candidate-safety/{key}-invoke"
        pair = exchange(ident)
        arguments = {"automation_id": "PatternInvoke"} if gap == "wrong-selector" and key == "foreign" else args
        pair["request"]["params"] = {"name": "ui_invoke", "arguments": arguments}
        payload = released_envelope("running", error=reason)
        if gap == "success" and key == "foreign":
            payload = {**released_envelope("running"), "data": {"invoked": True}}
        pair["response"]["result"] = released_tool_result(payload)
        safety[stage] = {"calls": [pair], "facts": {"refusal": reason}}
        origins[stage] = {"requestIds": [ident], "firstRequest": 10, "nextStageRequest": 12}
        for offset, phase in enumerate(("before", "after")):
            changed = key == "foreign" and phase == "after"
            snapshot = {**fixture, "seq": ident * 2 + (0 if gap == "stale" and changed else offset),
                        "pid": 49 if gap == "borrowed-window" and changed else 47,
                        "patternControls": {"invokeCount": 4 + (gap == "activation" and changed or
                                                                  gap == "between" and key == "wrong-root")}}
            samples.append({"label": key + ":" + phase, "nextRequest": ident + offset, "observation": snapshot})
    after_named = gap in ("after-named-restore", "after-changed-restore", "after-foreign-marker")
    if after_named:
        samples[0]["label"] = "named-toggle/restored"
        if gap == "after-changed-restore":
            samples[0]["observation"]["patternControls"]["invokeCount"] = 3
        samples.insert(1, {"label": "extra-marker" if gap == "after-foreign-marker" else "named-toggle/restored-targets",
                           "nextRequest": 10, "observation": {"toggleIds": ["PatternToggle"]}})
    if gap is None or gap == "after-named-restore":
        assert replay_foreign_invokes(safety, origins, (samples, bound), after_named_toggle=after_named) == {"foreign": 10, "wrong-root": 11}
    else:
        with pytest.raises(ValueError):
            replay_foreign_invokes(safety, origins, (samples, bound), after_named_toggle=after_named)


@pytest.mark.parametrize("gap", [None, "false-success", "stale-effect", "changed-birth", "invented-effect", "late-effect"])
def test_stale_pin_replays_exact_refusal_and_fresh_receiver(gap):
    from .native_pattern_actions_consumer import FALLBACK_IDLESS_STALE_ERROR
    from .native_provider_reads_consumer import released_envelope
    from .native_provider_safety_replay import replay_stale_pin
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 12, "rejections": []}
    bound = state(fixture, required=("main",))
    key = "candidate-safety/stale-pin"
    receiver = {"invokeCount": 3, "replacementInvokeCount": 0, "buttonPointerCount": 0}
    invoked = {**receiver, "invokeCount": 4}
    replacement = {**invoked, "replacementInvokeCount": 1}
    target = {"automationId": "PatternInvoke", "name": "Pattern action", "controlType": "Button"}
    success = {**target, "invoked": True, "method": "InvokePattern"}
    refusal = FALLBACK_IDLESS_STALE_ERROR
    calls = []
    for ident, (tool, payload, error) in enumerate([
            ("ui_find_element", {**target, "found": True}, None), ("ui_invoke", success, None),
            ("ui_invoke", success if gap == "false-success" else None, None if gap == "false-success" else refusal),
            ("ui_find_element", {**target, "found": True}, None), ("ui_invoke", success, None)], 20):
        item = exchange(ident)
        item["request"]["params"] = {"name": tool, "arguments": {"automation_id": "PatternInvoke"}}
        reply = released_envelope("running", error=error)
        if payload is not None:
            reply["data"] = payload
        item["response"]["result"] = released_tool_result(reply)
        calls.append(item)
    samples = [{"label": label, "nextRequest": ident, "observation": {**fixture, "seq": index + 12,
                "patternControls": controls, "processStartTicks": "201" if gap == "changed-birth" and ident == 23 else "200"}}
               for index, (ident, label, controls) in enumerate([
        (20, "pattern-sample", receiver), (21, "pattern-sample", receiver), (22, "pattern-sample", invoked),
        (22, "replace-pattern-button", invoked), (23, "pattern-sample", replacement if gap == "stale-effect" else invoked),
        (24, "pattern-sample", invoked), (25, "pattern-sample", replacement),
        (25, "pattern-sample", {**replacement, "replacementInvokeCount": 2} if gap == "late-effect" else replacement),
    ])]
    facts = {"originalBefore": receiver, "afterOriginal": invoked, "staleRefusal": refusal, "afterStale": invoked,
             "afterFreshFind": invoked, "afterFreshInvoke": invoked if gap == "invented-effect" else replacement}
    wire = [{"direction": direction, "text": json.dumps(pair[field])} for pair in calls
            for direction, field in (("sent", "request"), ("received", "response"))]
    args = ({key: {"calls": calls, "facts": facts}}, {key: {"firstRequest": 20, "nextStageRequest": 25}},
            (samples, bound), wire, original_tool_pairs(wire))
    if gap is None:
        assert replay_stale_pin(*args, fallback=True) == key
    else:
        with pytest.raises(ValueError):
            replay_stale_pin(*args, fallback=True)


@pytest.mark.parametrize("gap", [None, "missing-effect", "missing-return", "extra-effect", "wrong-cancellation",
                                 "duplicate-dispatch", "no-activation", "other-lifetime"])
def test_held_invoke_requires_the_effect_and_entire_mcp_interval(tmp_path, gap):
    from .native_pattern_actions_consumer import HELD_INVOKE, HELD_INVOKE_UNKNOWN
    from .native_provider_evidence import replay_held_invoke, retired_read_cases
    from .native_provider_reads_consumer import released_envelope
    from .native_replacement_verify import save
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 1}
    bound = state(fixture, required=("main",))
    label = "wpf-candidate"
    token = "a" * 32
    effect = {"automationId": HELD_INVOKE, "pid": fixture["pid"], "ordinal": 1, "token": token,
              "runtime": "8", "wpf": "8"}
    returned = {"released": True}
    if gap != "missing-effect":
        save(tmp_path / f"{label}-invoke-effect-1.json", effect)
    if gap != "missing-return":
        save(tmp_path / f"{label}-invoke-return-1.json", returned)
    if gap == "extra-effect":
        save(tmp_path / f"{label}-invoke-effect-2.json", {**effect, "ordinal": 2})

    def pair(ident, tool, args, data=None, *, status="running", error=None):
        call = exchange(ident)
        call["request"]["params"] = {"name": tool, "arguments": args}
        envelope = released_envelope(status, error=error)
        if data is not None:
            envelope["data"] = data
        call["response"]["result"] = released_tool_result(envelope)
        return call

    launch = pair(5, "start_debug", {"env": {"NATIVE_DISCOVERY_HELD_INVOKE": token}}, {"success": True})
    switch = pair(10, "ui_switch_window", {"name": "Discovery Main"}, {"switched": True})
    action = pair(11, "ui_invoke", {"automation_id": HELD_INVOKE})
    del action["response"]["result"]
    action["response"]["error"] = {"code": 0, "message": "Cancelled" if gap == "wrong-cancellation" else HELD_INVOKE_UNKNOWN}
    retry = gap == "duplicate-dispatch"
    stop_id = 12 + retry
    calls = [launch, switch, action]
    if retry:
        calls.append(pair(12, "ui_invoke", {"automation_id": HELD_INVOKE}, {"invoked": True}))
    calls.append(pair(stop_id, "stop_debug", {}, {"success": True}, status="idle"))
    for ident, (tool, args) in enumerate(retired_read_cases().items(), stop_id + 1):
        calls.append(pair(ident, tool, args, status="idle", error="No debug session is active. Start debugging first."))
    wire = [{"direction": direction, "text": json.dumps(call[key])} for call in calls
            for direction, key in (("sent", "request"), ("received", "response"))]
    wire.insert(5, {"direction": "sent", "text": json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled",
                                                              "params": {"requestId": 11}})})
    samples = []
    for seq, ident in enumerate((10, 11, stop_id), 2):
        controls = {"invokeCount": 4 + (ident == stop_id and gap != "no-activation"), "buttonPointerCount": 0,
                    "edges": {"pointerDown": 0, "keyDown": 0}}
        birth = "301" if ident == stop_id and gap == "other-lifetime" else fixture["processStartTicks"]
        samples.append({"label": "pattern-sample", "nextRequest": ident,
                        "observation": {**fixture, "processStartTicks": birth, "seq": seq, "patternControls": controls}})
    facts = {"effect": {**effect, "pid": "present"}, "afterClientReply": returned, "activations": 1}
    saved = {"facts": facts, "calls": [switch, action]}
    origin = {"requestIds": [10, 11], "firstRequest": 10, "nextStageRequest": stop_id}
    args = (tmp_path, label, saved, origin, wire, original_tool_pairs(wire), {"start_debug": 5, "stop_debug": stop_id},
            (samples, bound))
    if gap is None:
        assert replay_held_invoke(*args) == facts
    else:
        with pytest.raises(ValueError):
            replay_held_invoke(*args)


def test_a_valid_diagnostic_refusal_does_not_qualify_the_three_state_cycle():
    from .native_provider_evidence import replay_pattern_rows
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"edges": {"triState": "On"}}}
    bound = state(fixture, required=("main",))
    samples = [{"label": "pattern-sample", "nextRequest": 10 + i, "observation": {**fixture, "seq": 3 + i}}
               for i in (0, 1)]
    body = {"status": "BLOCKED", "reason": "selector result did not match exact automation_id",
            "requested": {"automationId": "PatternTriState"}}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_toggle", "arguments": {"automation_id": "PatternTriState"}}
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": body})
    rows = {"edges/tool:ui_toggle": {"calls": [pair], "facts": {"cases": [
        {"blocked": body, "state": "On", "cycleObserved": False}]}}}
    args = (rows, (samples, bound), "wpf", "primary", "candidate")
    assert replay_pattern_rows(*args) == rows.keys()
    with pytest.raises(ValueError, match="three real receiver transitions"):
        replay_pattern_rows(*args, qualifying=True)


def test_avalonia_missing_toggle_pattern_is_a_diagnostic_result_without_an_action():
    from .native_pattern_actions_consumer import TRI_STATE_SELECTOR
    from .native_provider_evidence import replay_pattern_rows, require_provider_cycle_order
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"edges": {"triState": "On"}}}
    journal = ([{"label": "pattern-sample", "nextRequest": 10 + i, "observation": {**fixture, "seq": 3 + i}}
                for i in (0, 1)], state(fixture, required=("main",)))
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_find_element", "arguments": TRI_STATE_SELECTOR}
    data = {"found": True, "automationId": "PatternTriState", "controlType": "CheckBox", "patterns": []}
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": data})
    key = "edges/tool:ui_toggle"
    row = {"calls": [pair], "facts": {"cases": [{"cycleObserved": False,
           "read": {"automationId": "PatternTriState", "patterns": [], "status": None}}]}}
    args = ({key: row}, journal, "avalonia", "primary", "candidate")
    assert replay_pattern_rows(*args) == {key}
    wire = [{"direction": direction, "text": json.dumps(pair[field])}
            for direction, field in (("sent", "request"), ("received", "response"))]
    require_provider_cycle_order(wire, original_tool_pairs(wire), row, {"requestIds": [10]}, journal, avalonia_primary=True)
    with pytest.raises(ValueError, match="capability miss cannot qualify"):
        replay_pattern_rows(*args, qualifying=True)


@pytest.mark.parametrize("gap", ["boolean-index", "missing-read-only"])
def test_qualification_checks_operand_types_and_read_only_range(gap):
    from .native_provider_evidence import replay_pattern_rows

    if gap == "boolean-index":
        tool = "ui_select_items"
        denied = [([False, 2], "RePlAcE"), ([2, 1, 1], "ADD"), ([0, 99], None)]
        args = [{"automation_id": "PatternList", "indices": indices, **({"mode": mode} if mode else {})}
                for indices, mode in denied]
        expected = "JSON operand types"
    else:
        tool = "ui_set_value"
        args = [{"automation_id": "PatternRange", "value": value} for value in (-1, 0, 10, 10)]
        expected = "missing or reordered range edge"
    pairs = [exchange(10 + index) for index in range(len(args))]
    for pair, arguments in zip(pairs, args, strict=True):
        pair["request"]["params"] = {"name": tool, "arguments": arguments}
    with pytest.raises(ValueError, match=expected):
        replay_pattern_rows({"edges/tool:" + tool: {"calls": pairs, "facts": {}}}, ([], {}),
                            "wpf", "primary", "candidate", qualifying=True)


@pytest.mark.parametrize("framework", ["wpf", "avalonia"])
@pytest.mark.parametrize("gap", [None, "missing", "selector", "receiver", "pattern", "moved", "late-reply", "changed"])
def test_read_only_refusal_needs_the_original_adjacent_capability_probe(gap, framework):
    from .native_provider_evidence import require_read_only_range_probe
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3, "patternControls": {"edges": {"readOnlyValue": 4}}}
    bound = state(fixture, required=("main",))
    changes = {"edges": {"readOnlyValue": 6}} if gap == "changed" else fixture["patternControls"]
    samples = [{"label": "pattern-sample", "nextRequest": ident,
                "observation": {**fixture, "seq": seq, "patternControls": controls}}
               for ident, seq, controls in ((10, 3, fixture["patternControls"]), (11, 4, changes))]
    expected = "PatternReadOnlyRange"
    probe = 8 if gap == "moved" else 10
    reply = exchange(probe)
    scope = {"root_id": "PatternGroup"} if framework == "avalonia" else {}
    reply["request"]["params"] = {"name": "ui_find_element", "arguments": {
        "automation_id": "OtherRange" if gap == "selector" else expected, **scope}}
    reply["response"]["result"] = released_tool_result({**released_envelope("running"), "data": {
        "found": True, "automationId": "OtherRange" if gap == "receiver" else expected,
        "controlType": "ProgressBar", "patterns": ["Value" if gap == "pattern" else "RangeValue"]}})
    write = exchange(11)
    originals = {11: write} if gap == "missing" else {probe: reply, 11: write}
    middle = [("received", reply["response"]), ("sent", write["request"])]
    if gap == "late-reply":
        middle.reverse()
    wire = [{"direction": direction, "text": json.dumps(message)} for direction, message in
            [("sent", reply["request"]), *middle, ("received", write["response"])]]
    args = (wire, originals, {"requestIds": [9, 11], "firstRequest": 8, "nextStageRequest": 12}, (samples, bound), framework)
    if gap is None:
        require_read_only_range_probe(*args)
    else:
        with pytest.raises(ValueError, match="read-only range capability probe"):
            require_read_only_range_probe(*args)


@pytest.mark.parametrize("profile", ["primary", "fallback"])
def test_qualification_rejects_an_edge_selection_without_its_final_case(profile):
    from .native_provider_evidence import replay_pattern_rows

    batches = (([], "ADD"), ([], "RePlAcE")) if profile == "fallback" else (([0, 2], "RePlAcE"), ([2, 1, 1], "ADD"))
    calls = [exchange(ident) for ident in (10, 11)]
    for pair, (indices, mode) in zip(calls, batches, strict=True):
        pair["request"]["params"] = {"name": "ui_select_items", "arguments": {
            "automation_id": "PatternList", "indices": indices, "mode": mode}}
    rows = {"edges/tool:ui_select_items": {"calls": calls, "facts": {}}}
    with pytest.raises(ValueError, match="missing or reordered selection edge requests"):
        replay_pattern_rows(rows, ([], {}), "wpf", profile, "candidate", qualifying=True)


@pytest.mark.parametrize(("framework", "states", "valid"), [
    ("wpf", ("Indeterminate", "Off", "On"), True),
    ("avalonia", ("Indeterminate", "Off", "On"), True),
    ("wpf", ("Indeterminate",), False),
    ("avalonia", ("Off", "Indeterminate", "On"), False),
])
def test_a_cycle_requires_three_ordered_receiver_transitions(framework, states, valid):
    from .native_provider_evidence import replay_pattern_rows, require_provider_cycle_order
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3}
    bound = state(fixture, required=("main",))
    samples, calls, facts = [], [], []
    args = {"automation_id": "PatternTriState"}
    for index, choice in enumerate(("On", *states)):
        snapshot = {**fixture, "seq": 3 + index, "patternControls": {"edges": {"triState": choice, "triTransitions": index}}}
        samples.append({"label": "pattern-sample", "nextRequest": 10 + index, "observation": snapshot})
        if index:
            pair = exchange(9 + index)
            pair["request"]["params"] = {"name": "ui_toggle", "arguments": args}
            data = {"newState": choice, "toggled": True, "automationId": "PatternTriState", "controlType": "CheckBox"}
            pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": data})
            calls.append(pair)
            facts.append({"state": choice, "transitions": index})
    rows = {"edges/tool:ui_toggle": {"calls": calls, "facts": {"cases": facts}}}
    if valid:
        assert replay_pattern_rows(rows, (samples, bound), framework, "primary", "candidate", qualifying=True) == set(rows)
        wire = [{"direction": direction, "text": json.dumps(pair[field])} for pair in calls
                for direction, field in (("sent", "request"), ("received", "response"))]
        originals = original_tool_pairs(wire)
        row = rows["edges/tool:ui_toggle"]
        origin = {"requestIds": [10, 11, 12]}
        require_provider_cycle_order(wire, originals, row, origin, (samples, bound))
        with pytest.raises(ValueError, match="occur serially"):
            require_provider_cycle_order(wire[::2] + wire[1::2], originals, row, origin, (samples, bound))
    else:
        with pytest.raises(ValueError, match="three-state cycle"):
            replay_pattern_rows(rows, (samples, bound), framework, "primary", "candidate", qualifying=True)


@pytest.mark.parametrize("gap", [None, "stale", "wrong-receiver", "fixture-reader", "duplicate", "wrong-scope", "old-reader"])
def test_fallback_invoke_admission_keeps_the_live_owned_button(gap):
    from .native_provider_evidence import replay_pinned_fallback_invokes
    from .native_pywinauto_invoke_witness import SELECTORS
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 3}
    bound = state(fixture, required=("main",))
    journal, calls = [], []
    for request_id, selector in enumerate(SELECTORS, 10):
        call = exchange(request_id)
        call["request"]["params"] = {"name": "ui_invoke", "arguments": selector}
        calls.append(call)
        sample = {"label": "pattern-sample", "nextRequest": request_id, "observation": fixture}
        receiver = {"pid": bound["pid"], "automationId": "PatternInvoke", "name": "Pattern action", "controlType": "Button",
                    "wrapper": "ButtonWrapper", "runtimeId": [7, 8 if gap == "wrong-receiver" and request_id == 12 else 9],
                    "enabled": True, "hasPattern": True}
        report = {"pid": bound["pid"], "started": bound["started"], "hwnd": bound["windows"]["main"]["hwnd"],
                  "readerPid": bound["pid"] if gap == "fixture-reader" else 123,
                  "pywinauto": "0.6.8" if gap == "old-reader" else "0.6.9", "selector": selector,
                  "rootRuntimeId": [7, 1], "scopeRuntimeId": [7, 1 if gap == "wrong-scope" else 2] if "root_id" in selector else None,
                  "matchCount": 2 if gap == "duplicate" else 1, "receiver": receiver}
        mark = {"label": "owned-provider-patterns/fallback-invoke", "nextRequest": request_id, "observation": report}
        journal.extend([mark, sample] if gap == "stale" else [sample, mark])
    journal.append({"label": "pattern-sample", "nextRequest": 13, "observation": fixture})
    if gap:
        with pytest.raises(ValueError, match="pinned fallback"):
            replay_pinned_fallback_invokes({"calls": calls}, (journal, bound))
    else:
        replay_pinned_fallback_invokes({"calls": calls}, (journal, bound))


@pytest.mark.parametrize("gap", [None, "no-pattern", "wrong-id", "changed-runtime", "foreign-birth",
                                  "late-read", "swapped-blocks", "duplicate", "missing", "outside-bracket",
                                  "result-before-witness", "late-before-sample"])
def test_primary_avalonia_admits_each_selector_only_with_its_original_receiver(gap):
    from .native_pattern_actions_consumer import INVOKE_XPATH, PRIMARY_INVOKE_WITNESS
    from .native_provider_evidence import replay_avalonia_primary_invoke
    from .native_provider_reads_consumer import released_envelope
    from .native_pywinauto_invoke_witness import SELECTORS
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 10}
    bound = state(fixture, required=("main",))
    identity = {"pid": bound["pid"], "started": bound["started"], "hwnd": bound["windows"]["main"]["hwnd"]}
    target = {"automationId": "PatternInvoke", "name": "Pattern action", "controlType": "Button"}

    def sample(ident, count):
        return {"label": "pattern-sample", "nextRequest": ident,
                "observation": {**fixture, "seq": ident, "patternControls": {"invokeCount": count}}}

    samples, calls, pairs = [sample(10, 0)], [], []
    for i, selector in enumerate((*SELECTORS, INVOKE_XPATH)):
        ident = 10 + i * 2
        find, invoke = exchange(ident), exchange(ident + 1)
        find["request"]["params"] = {"name": "ui_find_element", "arguments": selector}
        invoke["request"]["params"] = {"name": "ui_invoke", "arguments": selector}
        found = {**target, "found": True, "patterns": [] if i == 0 and gap == "no-pattern" else ["Invoke"]}
        if i == 0 and gap == "wrong-id":
            found["automationId"] = "OtherButton"
        find["response"]["result"] = released_tool_result({**released_envelope("running"), "data": found})
        calls.append(invoke)
        pairs.extend((find, invoke))
        report = {**identity, "readerPid": 123, "pywinauto": "0.6.9", "matchCount": 1,
                  "selector": SELECTORS[0] if selector == INVOKE_XPATH else selector,
                  "rootRuntimeId": [7, 1], "scopeRuntimeId": [7, 2] if "root_id" in selector else None,
                  "receiver": {**target, "pid": bound["pid"], "wrapper": "ButtonWrapper",
                               "runtimeId": [7, 4 if i == 1 and gap == "changed-runtime" else 3],
                               "enabled": True, "hasPattern": True}}
        if i == 0 and gap == "foreign-birth":
            report["started"] = "other"
        witness = {"label": PRIMARY_INVOKE_WITNESS, "nextRequest": ident + 1, "observation": report}
        samples.append(sample(ident + 1, i))
        if not (i == 0 and gap == "missing"):
            samples.insert(len(samples) - int(i == 0 and gap == "outside-bracket"), witness)
        if i == 0 and gap == "duplicate":
            samples.append(witness)
        if i == 0 and gap == "result-before-witness":
            samples.insert(-1, sample(ident + 2, i + 1))
        if i == 0 and gap == "late-before-sample":
            samples.append(sample(ident + 1, i))
        samples.append(sample(ident + 2, i + 1))
    for seq, mark in enumerate(samples, 10):
        if mark["label"] == "pattern-sample":
            mark["observation"]["seq"] = seq
    wire = [{"direction": direction, "text": json.dumps(pair[field])} for pair in pairs
            for direction, field in (("sent", "request"), ("received", "response"))]
    if gap == "late-read":
        wire[1], wire[2] = wire[2], wire[1]
    elif gap == "swapped-blocks":
        wire[:8] = wire[4:8] + wire[:4]
    inputs = ({"calls": calls}, (samples, bound), original_tool_pairs(wire), wire)
    if gap is None:
        assert replay_avalonia_primary_invoke(*inputs) == (10, 11)
    else:
        with pytest.raises(ValueError, match="primary Avalonia|owned window"):
            replay_avalonia_primary_invoke(*inputs)


@pytest.mark.parametrize("gap", [None, "copied-facts", "foreign-receiver", "stale-sample", "wrong-request"])
def test_invalid_selection_correction_needs_original_wire_and_receiver(gap):
    from .native_provider_evidence import invalid_selection_correction
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = provider_selection_fixture()
    error = ("FlaUI bridge error: Internal error: Specified argument was out of the range of valid values. "
             "(Parameter 'Index 99 out of range (0..2)')")
    journals, rows = {}, []
    for side, ident, selected in (("reference", 10, [0]), ("candidate", 20, [0, 1, 2])):
        pair = exchange(ident)
        pair["request"]["params"] = {"name": "ui_select_items", "arguments": {"automation_id": "PatternList", "indices": [0, 99]}}
        pair["response"]["result"] = {"structuredContent": released_envelope("running", error=error)}
        before = {**fixture, "seq": 3, "patternControls": {"selected": [0, 1, 2], "selectionChangedCount": 6}}
        after = {**fixture, "seq": 4, "patternControls": {"selected": selected, "selectionChangedCount": 7 if side == "reference" else 6}}
        journals[side] = ([{"label": "pattern-sample", "nextRequest": ident + offset, "observation": sample}
                           for offset, sample in enumerate((before, after))], state(before, required=("main",)))
        rows.append({"calls": [exchange(ident - 2), exchange(ident - 1), pair],
                     "facts": {"cases": [{"selected": [0, 2]}, {"selected": [0, 1, 2]}, {"error": error, "selected": selected}]}})
    candidate_after = journals["candidate"][0][-1]["observation"]
    if gap == "copied-facts":
        candidate_after["patternControls"] = {"selected": [0], "selectionChangedCount": 7}
    elif gap == "foreign-receiver":
        for sample in journals["candidate"][0]:
            sample["observation"]["pid"] = 48
    elif gap == "stale-sample":
        candidate_after["seq"] = 3
    elif gap == "wrong-request":
        rows[-1]["calls"][-1]["request"]["params"]["arguments"]["indices"] = [1, 99]
    reference, candidate = rows
    if gap is None:
        outcome = invalid_selection_correction(reference, candidate, journals)
        assert outcome == {"kind": "released-invalid-selection-changed-rows", "referenceRequestId": 10, "candidateRequestId": 20}
    else:
        with pytest.raises(ValueError):
            invalid_selection_correction(reference, candidate, journals)


@pytest.mark.parametrize("gap", [None, "changed-row", "false-success", "different-error"])
def test_unavailable_fallback_write_requires_a_real_refusal_and_no_effect(gap):
    from .native_provider_evidence import fallback_selection_boundary
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = provider_selection_fixture()
    rows, journals = {}, {}
    for side, refusal in (("reference", "'PywinautoBackend' object has no attribute '_element_cache'"),
                          ("candidate", "List selection requires the FlaUI bridge. No items were changed.")):
        calls, observations, samples = [], [], []
        batches = [([], "replace"), ([], "add"), ([0], None), ([2], "add"), ([1], "replace")]
        for index, (indices, mode) in enumerate(batches):
            ident = 10 + index * 2
            args = {"automation_id": "PatternList", "indices": indices}
            if mode is not None:
                args["mode"] = mode
            pair = exchange(ident)
            pair["request"]["params"] = {"name": "ui_select_items", "arguments": args}
            payload = released_envelope("running", error=refusal if indices else None)
            result = {"error": refusal} if indices else {"indices": [], "mode": mode, "method": "pattern", "selected": 0}
            if not indices:
                payload["data"] = result
            pair["response"]["result"] = {"structuredContent": payload}
            calls.append(pair)
            observations.append({"receiver": [2], "reply": result})
            for offset in range(2):
                snapshot = {**fixture, "seq": ident + offset,
                            "patternControls": {"selected": [2], "selectionChangedCount": 0}}
                samples.append({"label": "pattern-sample", "nextRequest": ident + offset, "observation": snapshot})
        rows[side] = {"calls": calls, "facts": {"observations": observations}}
        journals[side] = samples, state(samples[0]["observation"], required=("main",))
    if gap == "changed-row":
        journals["candidate"][0][-1]["observation"]["patternControls"]["selected"] = [1]
    elif gap in ("false-success", "different-error"):
        rows["candidate"]["calls"][-1]["response"]["result"]["structuredContent"] = released_envelope(
            "running", error="Unknown selection error." if gap == "different-error" else None)
    if gap is None:
        assert fallback_selection_boundary(rows["reference"], rows["candidate"], journals)["requestIds"] == {
            "reference": [10, 12, 14, 16, 18], "candidate": [10, 12, 14, 16, 18]}
    else:
        with pytest.raises(ValueError):
            fallback_selection_boundary(rows["reference"], rows["candidate"], journals)


@pytest.mark.parametrize("gap", [None, "different-selector", "returned-value", "different-neighbor"])
def test_conflicting_name_refusal_does_not_hide_other_property_differences(gap):
    from .native_provider_evidence import fallback_conflict_boundary
    from .native_provider_reads_consumer import SELECTOR_KEYS, property_facts, released_envelope
    from .native_window_discovery_consumer import Call

    tool = "ui_property"
    aggregate = "selectors/tool:" + tool
    selector = {"automation_id": "ScopedMarker", "name": "Absent marker name", "root_id": "ScopedRoot"}
    args = {"action": "read", "property": "Name", **selector}
    data = {"status": "BLOCKED", "reason": "selector not found", "requested": {"selector": selector},
            "next_step": "Inspect the fixture UI tree and update the selector.",
            "accepted": {"selector_keys": SELECTOR_KEYS}, "result": {"status": "BLOCKED",
                "reason": "Element not found with criteria {'auto_id': 'ScopedMarker', 'title': 'Absent marker name'}: timed out"}}
    rows = {}
    for side in ("reference", "candidate"):
        pair = exchange(10)
        pair["request"]["params"] = {"name": tool, "arguments": args}
        envelope = (released_envelope("running", error="timed out") if side == "reference"
                    else {**released_envelope("running"), "data": data})
        pair["response"]["result"] = {"structuredContent": envelope}
        facts = ({"status": "TIMEOUT", "reason": "timed out"} if side == "reference"
                 else property_facts(Call(tool, args, pair["request"], pair["response"])))
        neighbor = exchange(9)
        rows[side] = {aggregate: {"calls": [neighbor, pair], "facts": {"reads": [{"value": "Marker"}, facts]}},
                      aggregate + "/conflicting-name": {"calls": [pair], "facts": facts}}
    if gap == "different-selector":
        rows["candidate"][aggregate + "/conflicting-name"]["calls"][0]["request"]["params"]["arguments"] = {**args, "name": "Other"}
    elif gap == "returned-value":
        data["result"]["value"] = "Wrong receiver"
    elif gap == "different-neighbor":
        rows["candidate"][aggregate]["facts"]["reads"][0]["value"] = "Other marker"
    if gap is None:
        assert fallback_conflict_boundary(rows["reference"], rows["candidate"])["requestIds"] == {"reference": 10, "candidate": 10}
    else:
        with pytest.raises(ValueError):
            fallback_conflict_boundary(rows["reference"], rows["candidate"])


@pytest.mark.parametrize("gap", [None, "false-empty", "changed-before-next-request", "duplicate-sequence"])
def test_avalonia_readback_needs_the_row_and_consistent_samples(gap):
    from .native_provider_evidence import avalonia_selected_row_correction
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    empty = {"index": -1, "automationId": "", "name": "", "controlType": ""}
    selected = {"index": 2, "automationId": "PatternItem2", "name": "Pattern item 2", "controlType": "ListItem"}
    fixture = provider_selection_fixture()
    rows, journals = {}, {}
    for side, body in (("reference", empty), ("candidate", selected)):
        calls, facts, samples = [], [], []
        for ident in (10, 13, 16, 19):
            pair = exchange(ident)
            pair["request"]["params"] = {"name": "ui_get_selected_item", "arguments": {
                "automation_id": "PatternList", "root_id": "PatternGroup"}}
            pair["response"]["result"] = {"structuredContent": {**released_envelope("running"), "data": body}}
            calls.append(pair)
            facts.append({"reply": body, "receiver": [2], "falseEmpty": side == "reference"})
            for offset in range(3):
                snapshot = {**fixture, "seq": ident + offset,
                            "patternControls": {"selected": [2], "selectionChangedCount": 0}}
                samples.append({"label": "pattern-sample", "nextRequest": ident + min(offset, 1), "observation": snapshot})
        rows[side] = {"calls": calls, "facts": {"observations": facts}}
        journals[side] = samples, state(samples[0]["observation"], required=("main",))
    if gap == "false-empty":
        rows["candidate"]["calls"][-1]["response"]["result"]["structuredContent"]["data"] = empty
    elif gap == "changed-before-next-request":
        journals["candidate"][0][-1]["observation"]["patternControls"]["selected"] = [1]
    elif gap == "duplicate-sequence":
        journals["candidate"][0][-1]["observation"]["seq"] -= 1
    args = ("tool:ui_get_selected_item", rows["reference"], rows["candidate"], journals)
    if gap is None:
        assert avalonia_selected_row_correction(*args)["requestIds"]["candidate"] == [10, 13, 16, 19]
    else:
        with pytest.raises(ValueError):
            avalonia_selected_row_correction(*args)


@pytest.mark.parametrize("runtime", [8, 10])
@pytest.mark.parametrize("gap", [None, "different-runtime", "different-native-selection"])
def test_winforms_selection_cannot_borrow_a_runtime_or_native_row_mask(gap, runtime):
    from .native_provider_evidence import selection_controls
    from .native_window_discovery_consumer import state

    fixture = provider_selection_fixture()
    samples = []
    for i, indices in enumerate(([2], [0, 2])):
        label = "pattern-sample" if runtime == 8 else f"selection-{i}"
        snapshot = {**fixture, "seq": i + 1, "winFormsAssemblyMajor": runtime, "nativeListSelection": indices,
                    "patternControls": {"selected": indices, "selectionChangedCount": i}}
        samples.append({"label": label, "nextRequest": 10 + i, "observation": snapshot})
    if gap == "different-runtime":
        samples[-1]["observation"]["winFormsAssemblyMajor"] = 10 if runtime == 8 else 8
    elif gap == "different-native-selection":
        samples[-1]["observation"]["nativeListSelection"] = [2]
    bound = state(samples[0]["observation"], required=("main",))
    if gap is None:
        assert [sample["selected"] for sample in selection_controls((samples, bound), 10, winforms_major=runtime)] == [[2], [0, 2]]
    else:
        with pytest.raises(ValueError, match="managed/native selection disagrees"):
            selection_controls((samples, bound), 10, winforms_major=runtime)


@pytest.mark.parametrize("card", ["NCD-030", "NCD-006"])
def test_empty_assembled_capture_is_a_named_six_cell_gap_not_a_qualified_result(tmp_path, card):
    from .native_provider_evidence import review_capture
    from .native_replacement_verify import save

    sha = "a" * 40
    identity = {"card": card, "platform": "windows-x64", "sourceSha": sha,
                "packageSha256": "b" * 64, "journey": "assembled-provider-matrix"}
    save(tmp_path / "identity.json", identity)
    scope = {} if card == "NCD-030" else {"card": card}
    report = review_capture(tmp_path, sha, **scope)
    assert report["productStatus"] == "NOT_QUALIFIED"
    assert set(report["cells"]) == {f"{framework}/{profile}" for framework in ("wpf", "winforms", "avalonia")
                                    for profile in ("primary", "fallback")}
    assert all(side["status"] == "PARTIAL" for cell in report["cells"].values() for side in cell["sides"].values())
    assert all(not cell["matchedLocators"] and len(cell["missingMatchedAnchors"]) == 41
               for cell in report["cells"].values())
    with pytest.raises(ValueError, match="not the requested assembled source"):
        review_capture(tmp_path, "c" * 40)


@pytest.mark.parametrize("framework", ["wpf", "avalonia"])
@pytest.mark.parametrize("paired", [True, False])
def test_single_framework_diagnostic_cannot_stand_in_for_the_full_matrix(tmp_path, framework, paired):
    from .native_provider_evidence import review_capture
    from .native_replacement_verify import save

    sha = "a" * 40
    save(tmp_path / "identity.json", {"card": "NCD-030", "platform": "windows-x64", "sourceSha": sha,
                                      "packageSha256": "b" * 64, "journey": f"assembled-{framework}-diagnostic",
                                      "requestedReferenceFrameworks": [framework] if paired else ["wpf", "avalonia"],
                                      "requestedProfiles": ["primary", "fallback"]})
    if not paired:
        with pytest.raises(ValueError, match="wrong paired diagnostic scope"):
            review_capture(tmp_path, sha)
        return
    report = review_capture(tmp_path, sha)
    assert report["productStatus"] == "NOT_QUALIFIED"
    assert set(report["cells"]) == {f"{framework}/primary", f"{framework}/fallback"}
    assert all(not cell["matchedLocators"] for cell in report["cells"].values())


@pytest.mark.parametrize(("profile", "missing"), [
    ("primary", None), ("fallback", None),
    ("primary", "AC-030-2/fixture"), ("fallback", "AC-030-2/fixture"),
    ("primary", "edges/tool:ui_toggle"), ("primary", "selector-precedence/tool:ui_read_text"),
    ("primary", "selectors/tool:ui_read_text/empty-text"),
    ("primary", "provider-boundaries/first-match"), ("primary", "provider-boundaries/invalid-mode"),
    ("primary", "tool:ui_toggle/named-first"),
    ("fallback", "selectors/tool:ui_property/present-empty-marker"),
    ("fallback", "tool:ui_read_text/missing-root"), ("fallback", "tool:ui_read_text/missing-child"),
])
def test_paired_stages_do_not_count_as_a_complete_qualification_when_a_required_witness_is_omitted(profile, missing):
    from .native_provider_coverage import definitions
    from .native_provider_evidence import require_qualification_stages

    tools = definitions()
    names = [f"tool:{name}" for name in tools] + [
        "AC-030-1", "AC-030-2", "AC-030-2/fixture", "selected-selectors/xpath",
        "selectors/tool:ui_property", "selectors/tool:ui_read_text", "edges/tool:ui_expand",
        "selectors/tool:ui_property/present-empty-marker", "selectors/tool:ui_read_text/empty-text",
        "edges/tool:ui_collapse", "edges/tool:ui_toggle", "edges/tool:ui_set_value", "edges/tool:ui_select_items",
    ]
    if profile == "primary":
        names += ["selected-selectors/xpath-backstop", "selector-precedence/tool:ui_property", "selector-precedence/tool:ui_read_text",
                  "provider-boundaries/first-match", "provider-boundaries/invalid-mode", "provider-boundaries/empty-selection",
                  "tool:ui_toggle/named-first"]
    else:
        names += ["tool:ui_read_text/missing-root", "tool:ui_read_text/missing-child"]
    if missing:
        names.remove(missing)
        with pytest.raises(ValueError, match=f"missing mandatory provider stages.*{missing}"):
            require_qualification_stages(dict.fromkeys(names), tools, profile, "wpf")
    else:
        require_qualification_stages(dict.fromkeys(names), tools, profile, "wpf")


@pytest.mark.parametrize("stage", ["tool:ui_read_text/missing-root", "tool:ui_read_text/missing-child"])
@pytest.mark.parametrize("swapped", [False, True])
def test_fallback_scoped_text_miss_identifies_the_failed_lookup(stage, swapped):
    from .native_provider_evidence import replay_read_rows
    from .native_provider_reads_consumer import FALLBACK_SCOPED_TEXT_MISSES, released_envelope

    selector, error = FALLBACK_SCOPED_TEXT_MISSES[stage]
    wrong = next(reason for _, reason in FALLBACK_SCOPED_TEXT_MISSES.values() if reason != error)
    reply = wrong if swapped else error
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_read_text", "arguments": selector}
    pair["response"]["result"] = released_tool_result(released_envelope("running", error=reply))
    rows = {stage: {"calls": [pair], "facts": {"refused": True, "reason": reply}}}
    fixture = {**provider_selection_fixture(), "patternControls": {"selected": [2]}}
    args = (rows, ([], {}), fixture, "wpf", "fallback", "candidate")
    if swapped:
        with pytest.raises(ValueError, match="wrong failing step"):
            replay_read_rows(*args)
    else:
        assert replay_read_rows(*args) == rows.keys()


@pytest.mark.parametrize("omitted", [None, "reason", "next_step"])
def test_matching_blocked_property_replies_cannot_omit_recovery_fields(omitted):
    from .native_provider_evidence import released_provider_call, replay_read_rows
    from .native_provider_reads_consumer import (ABSENT_AUTOMATION_ID, SELECTOR_KEYS, SELECTOR_MISS_REASON, SELECTOR_NEXT_STEP,
                                                 property_facts, released_envelope)

    selector = {"automation_id": ABSENT_AUTOMATION_ID}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_property", "arguments": {"action": "read", "property": "Name", **selector}}
    data = {"status": "BLOCKED", "reason": SELECTOR_MISS_REASON, "next_step": SELECTOR_NEXT_STEP,
            "requested": {"selector": selector}, "accepted": {"selector_keys": SELECTOR_KEYS},
            "result": {"status": "BLOCKED", "reason": "Element not found"}}
    if omitted:
        del data[omitted]
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": data})
    rows = {"AC-030-2": {"calls": [pair], "facts": property_facts(released_provider_call(pair))}}
    fixture = {**provider_selection_fixture(), "patternControls": {"selected": [2]}}
    args = (rows, ([], {}), fixture, "wpf", "fallback", "reference")
    if omitted:
        with pytest.raises(ValueError, match="lost the released recovery fields"):
            replay_read_rows(*args)
    else:
        assert replay_read_rows(*args) == rows.keys()


@pytest.mark.parametrize(
    "outcome", ["startup-timeout", "timed-out-bytes", "timed-out-text", "child-exit", "success"],
)
def test_read_matches_observer_preserves_the_last_phase(monkeypatch, outcome):
    import asyncio
    import subprocess

    from . import native_pattern_actions_consumer as patterns

    command = ["observer", "-ReadMatches"]
    monkeypatch.setattr(patterns, "owned_pattern_command", lambda _bound, _proof: command)
    stderr = (
        "ReadMatches phase entered window-bind 5ms\r\n"
        "ReadMatches phase completed window-bind 6ms\r\n"
        + "provider error\r\n" * 50
        + "ReadMatches phase entered scope-lookup 7ms\r\n"
        "ReadMatches phase completed scope-lookup 10ms\r\n"
        "ReadMatches phase entered scoped-lookup 11ms\r\n"
        "ReadMatches phase completed scoped-lookup 11"
    )
    evidence = {"rootId": "AmbiguousReadScope", "readMatches": ["First", "Second"],
                "windowMatches": ["Outside", "First", "Second"]}

    def run(argv, *, timeout, **_):
        assert timeout == 12
        if outcome == "startup-timeout":
            raise subprocess.TimeoutExpired(argv, timeout)
        if outcome.startswith("timed-out"):
            captured = stderr.encode() if outcome.endswith("bytes") else stderr
            raise subprocess.TimeoutExpired(argv, timeout, stderr=captured)
        if outcome == "child-exit":
            return subprocess.CompletedProcess(argv, 1, "", stderr)
        return subprocess.CompletedProcess(argv, 0, json.dumps(evidence), stderr)

    monkeypatch.setattr(patterns.subprocess, "run", run)
    if outcome == "success":
        assert asyncio.run(patterns.inspect_owned_patterns({}, proof="ReadMatches")) == evidence
        return
    error_type = ValueError if outcome == "child-exit" else subprocess.TimeoutExpired
    with pytest.raises(error_type) as failure:
        asyncio.run(patterns.inspect_owned_patterns({}, proof="ReadMatches"))
    message = str(failure.value)
    if outcome == "startup-timeout":
        assert "last entered=none; last completed=none" in message
    else:
        assert "last entered=scoped-lookup 11ms; last completed=scope-lookup 10ms" in message
    assert len(message) < 800
    cause = "provider error" if outcome == "child-exit" else "timed out after 12 seconds"
    assert cause in message


@pytest.mark.parametrize(("case", "gap"), [
    ("first-match", None), ("first-match", "wrong-recipient"), ("first-match", "missing-second"),
    ("first-match", "root-does-not-change-the-first-match"),
    ("invalid-mode", None), ("invalid-mode", "selection-changed"),
    ("unreadable", None), ("unreadable", "property-still-readable"), ("unreadable", "other-window"),
    ("unreadable", "changed-runtime-id"), ("unreadable", "armed-getter-did-not-run"),
    ("unreadable", "different-observer"), ("unreadable", "fixture-is-observer"), ("unreadable", "observer-did-not-drain"),
    ("unreadable", "late-effect"),
])
def test_provider_boundary_replay_does_not_accept_plausible_but_incomplete_evidence(case, gap):
    from .native_pattern_actions_consumer import (AMBIGUOUS_READ, FIRST_MATCH_NAMES, INVALID_SELECTION_MODE_ERROR,
                                                 PROVIDER_BOUNDARY_REQUESTS, UNREADABLE_SELECTOR_ERROR)
    from .native_provider_evidence import replay_provider_boundary
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 10}
    bound = state(fixture, required=("main",))
    identity = {"pid": bound["pid"], "started": bound["started"], "hwnd": bound["windows"]["main"]["hwnd"]}
    label = "provider-boundaries/" + case
    def mark(suffix, ident, witness):
        return {"label": label + suffix, "nextRequest": ident, "observation": witness}
    def snapshot(seq):
        selection = [0] if gap == "selection-changed" and seq > 10 else [2]
        return {**fixture, "seq": seq, "patternControls": {"selected": selection, "checked": False},
                "selectorFaultArmed": case == "unreadable" and seq < 13,
                "selectorFaultReads": 0 if gap == "armed-getter-did-not-run" else min(seq - 10, 2),
                "ambiguousRead": {"rootId": AMBIGUOUS_READ["root_id"], "markers": [
                    {"automationId": AMBIGUOUS_READ["automation_id"], "name": text, "text": text}
                    for text in FIRST_MATCH_NAMES]}}

    args = PROVIDER_BOUNDARY_REQUESTS[case]
    calls, facts = [], []
    sample = [mark("", 10, snapshot(10))]
    if case == "first-match":
        sample.append(mark("/uia", 10, {**identity, "rootId": AMBIGUOUS_READ["root_id"],
                                      "readMatches": list(FIRST_MATCH_NAMES[:1] if gap == "missing-second" else FIRST_MATCH_NAMES),
                                      "windowMatches": list(FIRST_MATCH_NAMES) if gap == "root-does-not-change-the-first-match"
                                      else ["Outside requested scope", *FIRST_MATCH_NAMES]}))
    if case == "unreadable":
        reader_pid = bound["pid"] if gap == "fixture-is-observer" else 123
        readable = {**identity, "readerPid": reader_pid, "runtimeId": [42, 9], "property": "ArmableSelectorWitness", "unaffectedId": "PatternToggle"}
        broken = {**identity, "readerPid": 124 if gap == "different-observer" else reader_pid,
                  "runtimeId": [42, 8 if gap == "changed-runtime-id" else 9],
                  "propertyError": {"type": "System.Windows.Automation.ElementNotAvailableException", "hresult": -2147220991},
                  "unaffectedId": "PatternToggle"}
        sample.insert(0, mark("/before", 10, readable))
        sample.append(mark("/armed", 10, readable if gap == "property-still-readable" else
                           {**broken, "hwnd": "600"} if gap == "other-window" else broken))
        sample.append(mark("/observed", 10, snapshot(11)))
    for ident, (tool, arguments) in enumerate(args, 10):
        pair = exchange(ident)
        pair["request"]["params"] = {"name": tool, "arguments": arguments}
        payload = released_envelope("running")
        if case == "first-match":
            first = FIRST_MATCH_NAMES[0]
            if tool == "ui_property":
                result = {"status": "PASS", "property": "Name", "value": first, "selector": AMBIGUOUS_READ}
                facts.append(result)
            else:
                result = {"text": FIRST_MATCH_NAMES[1] if gap == "wrong-recipient" else first, "source": "Name"}
                facts.append({"refused": False, "text": first, "source": "Name"})
            payload["data"] = result
        else:
            error = INVALID_SELECTION_MODE_ERROR if case == "invalid-mode" else UNREADABLE_SELECTOR_ERROR
            payload = released_envelope("running", error=error)
            facts.append({"error": error, **({"selected": [2]} if case == "invalid-mode" else {"checked": False})})
        pair["response"]["result"] = released_tool_result(payload)
        calls.append(pair)
        sample.append(mark("", ident + 1, snapshot(ident + (2 if case == "unreadable" else 1))))
    if case == "unreadable":
        disarmed = snapshot(13)
        if gap == "late-effect":
            disarmed["patternControls"]["checked"] = True
        sample += [mark("/disarmed", 11, disarmed), mark("/restored", 11, readable),
                   mark("/observer-exit", 11, {"readerPid": reader_pid, "exitCode": 0,
                                                "stdoutEof": gap != "observer-did-not-drain"})]
    if gap:
        with pytest.raises(ValueError):
            replay_provider_boundary(case, {"calls": calls, "facts": {"cases": facts}}, (sample, bound))
    else:
        assert replay_provider_boundary(case, {"calls": calls, "facts": {"cases": facts}}, (sample, bound)) == list(range(10, 10 + len(args)))


@pytest.mark.parametrize("gap", [None, "pipelined", "prior-overlap", "serial-prefix", "borrowed", "copied-outside"])
def test_provider_boundary_stage_preserves_serial_calls_and_unique_samples(gap):
    from .native_pattern_actions_consumer import AMBIGUOUS_READ, FIRST_MATCH_NAMES, INVALID_SELECTION_MODE_ERROR, PROVIDER_BOUNDARY_REQUESTS
    from .native_provider_evidence import original_tool_pairs, replay_provider_boundary_stage
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 19, "patternControls": {"selected": [2]}}
    bound = state(fixture, required=("main",))
    def mark(label, next_request, seq):
        return {"label": label, "nextRequest": next_request, "observation": {**fixture, "seq": seq}}

    invalid, first = ("provider-boundaries/" + name for name in ("invalid-mode", "first-match"))
    rows, origins, wire = {}, {}, []
    arguments = (*PROVIDER_BOUNDARY_REQUESTS["invalid-mode"], *PROVIDER_BOUNDARY_REQUESTS["first-match"])
    first_name = FIRST_MATCH_NAMES[0]
    property_result = {"status": "PASS", "property": "Name", "value": first_name, "selector": AMBIGUOUS_READ}
    text_result = {"text": first_name, "source": "Name"}
    facts = ({"error": INVALID_SELECTION_MODE_ERROR, "selected": [2]}, property_result,
             {"refused": False, **text_result})
    for ident, ((tool, args), fact) in enumerate(zip(arguments, facts, strict=True), 10):
        label = invalid if ident == 10 else first
        pair = exchange(ident)
        pair["request"]["params"] = {"name": tool, "arguments": args}
        payload = released_envelope("running", error=INVALID_SELECTION_MODE_ERROR if ident == 10 else None)
        if ident > 10:
            payload["data"] = property_result if ident == 11 else text_result
        pair["response"]["result"] = released_tool_result(payload)
        wire.extend({"direction": direction, "text": json.dumps(pair[key])}
                    for direction, key in (("sent", "request"), ("received", "response")))
        row = rows.setdefault(label, {"calls": [], "facts": {"cases": []}})
        row["calls"].append(pair)
        row["facts"]["cases"].append(fact)
        origins.setdefault(label, {"firstRequest": 10, "nextStageRequest": 13, "requestIds": []})["requestIds"].append(ident)
    marker = {"rootId": AMBIGUOUS_READ["root_id"], "markers": [
        {"automationId": AMBIGUOUS_READ["automation_id"], "name": text, "text": text} for text in FIRST_MATCH_NAMES]}
    samples = [mark(invalid, 10, 22 if gap == "borrowed" else 20), mark(invalid, 11, 23 if gap == "borrowed" else 21),
               mark(first, 11, 22), mark(first, 12, 23), mark(first, 13, 24)]
    for sample in samples[2:]:
        sample["observation"]["ambiguousRead"] = marker
    samples.insert(3, {"label": first + "/uia", "nextRequest": 11, "observation": {
        "pid": bound["pid"], "started": bound["started"], "hwnd": bound["windows"]["main"]["hwnd"],
        "rootId": AMBIGUOUS_READ["root_id"], "readMatches": list(FIRST_MATCH_NAMES),
        "windowMatches": ["Outside requested scope", *FIRST_MATCH_NAMES]}})
    if gap == "pipelined":
        wire[1], wire[2] = wire[2], wire[1]
    if gap in ("prior-overlap", "serial-prefix"):
        older, neighbor = exchange(8), exchange(9)
        prefix = [{"direction": direction, "text": json.dumps(pair[key])} for pair in (older, neighbor)
                  for direction, key in (("sent", "request"), ("received", "response"))]
        if gap == "prior-overlap":
            wire.insert(1, prefix.pop(1))
        wire[:0] = prefix
    if gap == "copied-outside":
        samples.append(mark("pattern-sample", 13, 24))
    args = (rows, origins, original_tool_pairs(wire), (samples, bound), "reference")
    if gap in (None, "serial-prefix"):
        result, interval = replay_provider_boundary_stage(*args, wire=wire)
        assert result == {invalid: [10], first: [11, 12]} and interval == (10, 13)
    else:
        with pytest.raises(ValueError, match="occur serially" if gap in ("pipelined", "prior-overlap") else "reused or reordered"):
            replay_provider_boundary_stage(*args, wire=wire)


@pytest.mark.parametrize("gap", [None, "wrong-selector", "pointer-already-used", "late-input", "wrong-earlier-count", "extra-retry"])
@pytest.mark.parametrize("stale", [False, True])
def test_fallback_named_replay_requires_one_owned_effect_and_no_input(stale, gap):
    from .native_pattern_actions_consumer import FALLBACK_IDLESS_SELECTOR, FALLBACK_IDLESS_STALE_ERROR, IDLESS_NAME
    from .native_provider_evidence import replay_fallback_idless
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 19}
    bound = state(fixture, required=("main",))
    original = {"name": IDLESS_NAME, "automationId": "", "supportsInvoke": True, "hitTestVisible": False,
                "focusable": False, "activations": int(stale), "replacementActivations": 0,
                "duplicateActivations": 0, "pointerDown": 0, "keyDown": 0, "replaced": False}
    terminal = {**original, **({"replaced": True} if stale else {"activations": 1})}
    label = "fallback-idless-stale" if stale else "fallback-idless"
    marks = [(label, 10, original)]
    marks += [(label + "/found", 11, original), (label, 11, terminal), (label, 12, terminal)] if stale else [(label, 11, terminal)]
    samples = [{"label": step, "nextRequest": ident, "observation": {**fixture, "seq": seq,
                "patternControls": {"selected": [2]}, "namedButton": button.copy()}}
               for seq, (step, ident, button) in enumerate(marks, 20)]
    error = FALLBACK_IDLESS_STALE_ERROR if stale else None
    invoke = exchange(10 + int(stale))
    invoke["request"]["params"] = {"name": "ui_invoke", "arguments": dict(FALLBACK_IDLESS_SELECTOR)}
    answer = released_envelope("running", error=error)
    if not stale:
        answer["data"] = {"invoked": True, "name": IDLESS_NAME, "automationId": "", "controlType": "Button", "method": "InvokePattern"}
    invoke["response"]["result"] = released_tool_result(answer)
    calls = [invoke]
    if stale:
        find = exchange(10)
        find["request"]["params"] = {"name": "ui_find_element", "arguments": FALLBACK_IDLESS_SELECTOR}
        find["response"]["result"] = released_tool_result({**released_envelope("running"), "data": {
            "name": IDLESS_NAME, "automationId": "", "controlType": "Button", "isEnabled": True}})
        calls.insert(0, find)
    facts = {"replacementActivations": 0, "error": error} if stale else {"activations": 1, "method": "InvokePattern"}
    if gap == "wrong-selector":
        invoke["request"]["params"]["arguments"]["name"] = "Other receiver"
    elif gap == "late-input":
        samples[-1]["observation"]["namedButton"]["keyDown"] = 1
    elif gap in ("pointer-already-used", "wrong-earlier-count"):
        key, value = ("pointerDown", 1) if gap == "pointer-already-used" else ("activations", 2)
        for sample in samples:
            sample["observation"]["namedButton"][key] = value
    raw = calls.copy()
    end = 11 + int(stale)
    origin = {"firstRequest": 10, "nextStageRequest": end, "requestIds": list(range(10, end))}
    if gap == "extra-retry":
        extra = deepcopy(invoke)
        extra["request"]["id"] = extra["response"]["id"] = end
        raw.append(extra)
        origin["nextStageRequest"] += 1
    wire = [{"direction": direction, "text": json.dumps(pair[field])} for pair in raw
            for direction, field in (("sent", "request"), ("received", "response"))]
    args = ({"calls": calls, "facts": facts}, (samples, bound), original_tool_pairs(wire))
    if gap is None:
        assert replay_fallback_idless(*args, origin=origin, wire=wire, stale=stale) == facts
        if stale:
            wire[1], wire[2] = wire[2], wire[1]
            with pytest.raises(ValueError, match="did not occur serially"):
                replay_fallback_idless(*args, origin=origin, wire=wire, stale=True)
            wire[1], wire[2] = wire[2], wire[1]
            other = deepcopy(calls[0])
            other["response"]["result"] = released_tool_result({**released_envelope("running"), "data": {
                "name": IDLESS_NAME, "automationId": "", "controlType": "Edit", "isEnabled": True}})
            wire[1]["text"] = json.dumps(other["response"])
            with pytest.raises(ValueError, match="did not return the original enabled ID-less Button"):
                replay_fallback_idless({"calls": [other, invoke], "facts": facts}, (samples, bound), original_tool_pairs(wire),
                                       origin=origin, wire=wire, stale=True)
    else:
        with pytest.raises(ValueError, match="unexpected original request or retry" if gap == "extra-retry" else None):
            replay_fallback_idless(*args, origin=origin, wire=wire, stale=stale)


@pytest.mark.parametrize("gap", [None, "reversed", "wrong-receiver", "competitor-effect", "retry", "invalid-restoration"])
def test_named_toggle_uses_first_distinct_id_and_preserves_competitor(gap):
    from .native_pattern_actions_consumer import SCOPED_NAMED_TOGGLE_SELECTOR, TOGGLE
    from .native_provider_evidence import replay_named_toggle_first
    from .native_provider_reads_consumer import released_envelope
    from .native_window_discovery_consumer import state

    fixture = {**provider_selection_fixture(), "seq": 19}
    bound = state(fixture, required=("main",))
    original = {"checked": False, "checkedCount": 0, "edges": {"triState": "On", "triTransitions": 0}}
    changed = {**original, "checked": True, "checkedCount": 1}
    after = deepcopy(changed)
    if gap == "competitor-effect":
        after["edges"]["triState"] = "Indeterminate"
        after["edges"]["triTransitions"] = 1
    proof = {"pid": bound["pid"], "started": bound["started"], "hwnd": bound["windows"]["main"]["hwnd"], "readerPid": 99}
    ids = [TOGGLE, "PatternTriState"]
    if gap == "reversed":
        ids.reverse()
    def observe(seq, controls):
        return {**fixture, "seq": seq, "patternControls": controls}
    marks = [("before", 10, observe(20, original)), ("targets", 10, {**proof, "toggleIds": ids}),
             ("after", 11, observe(21, after)), ("restored", 11, observe(22, after)),
             ("restored-targets", 11, {**proof, "toggleIds": ids if gap == "invalid-restoration" else [TOGGLE]})]
    samples = [{"label": "named-toggle/" + name, "nextRequest": ident, "observation": sample} for name, ident, sample in marks]
    answer = {"toggled": True, "newState": "On", "automationId": TOGGLE, "name": "Pattern option", "controlType": "CheckBox"}
    pair = exchange(10)
    pair["request"]["params"] = {"name": "ui_toggle", "arguments": SCOPED_NAMED_TOGGLE_SELECTOR}
    pair["response"]["result"] = released_tool_result({**released_envelope("running"), "data": {
        **answer, "automationId": "PatternTriState" if gap == "wrong-receiver" else TOGGLE}})
    calls = [pair]
    origin = {"firstRequest": 10, "nextStageRequest": 11, "requestIds": [10]}
    if gap == "retry":
        extra = deepcopy(pair)
        extra["request"]["id"] = extra["response"]["id"] = 11
        calls.append(extra)
        origin["nextStageRequest"] = 12
    wire = [{"direction": direction, "text": json.dumps(call[field])} for call in calls
            for direction, field in (("sent", "request"), ("received", "response"))]
    facts = {"reply": answer, "firstChecked": True, "secondState": "On"}
    args = ({"calls": [pair], "facts": facts}, (samples, bound), original_tool_pairs(wire))
    if gap is None:
        assert replay_named_toggle_first(*args, wire=wire, origin=origin) == facts
    else:
        with pytest.raises(ValueError):
            replay_named_toggle_first(*args, wire=wire, origin=origin)


def test_unlisted_provider_request_inside_the_decoy_bracket_is_rejected():
    from .native_provider_evidence import replay_provider_boundary_stage

    names = ("provider-boundaries/invalid-mode", "provider-boundaries/first-match", "candidate-safety/unreadable-selector")
    rows = dict.fromkeys(names)
    origins = {name: {"firstRequest": 10, "nextStageRequest": 15, "requestIds": ids}
               for name, ids in zip(names, ([10], [11, 12], [13]), strict=True)}
    originals = {ident: exchange(ident) for ident in range(10, 15)}
    originals[14]["request"]["params"] = {"name": "ui_toggle", "arguments": {"automation_id": "PatternToggle"}}
    with pytest.raises(ValueError, match="unexpected original request or retry"):
        replay_provider_boundary_stage(rows, origins, originals, ([], {}), "candidate", wire=[])


@pytest.mark.parametrize("gap", ["wpf-only", "no-fallback", "no-winforms10", "diagnostic"])
def test_partial_provider_scope_cannot_produce_an_official_receipt(tmp_path, gap):
    from .native_provider_qualification_matrix import assembled_report

    fixtures = {"wpf": "a" * 64, "winforms": "b" * 64, "avalonia": "c" * 64}
    stamp = {"card": "NCD-030", "platform": "windows-x64", "scope": "qualification",
             "journey": "assembled-provider-matrix", "requestedReferenceFrameworks": list(fixtures),
             "requestedProfiles": ["primary", "fallback"], "fixtureDigests": fixtures,
             "winforms10FixtureSha256": "d" * 64, "sourceSha": "e" * 40}
    if gap == "wpf-only":
        stamp["requestedReferenceFrameworks"] = ["wpf"]
    elif gap == "no-fallback":
        stamp["requestedProfiles"] = ["primary"]
    elif gap == "no-winforms10":
        del stamp["winforms10FixtureSha256"]
    else:
        stamp["scope"] = "owned-reads"
    with pytest.raises(ValueError, match="not a complete provider qualification capture"):
        assembled_report(tmp_path, stamp)


@pytest.mark.parametrize("gap", [None, "changed-birth", "other-decoy", "unobserved-fixture"])
def test_provider_cleanup_belongs_to_the_same_fixture_and_decoy(gap):
    from .native_provider_evidence import require_receiver_cleanup

    fixture = {"pid": 47, "started": "638355968000000000"}
    decoy = {"pid": 51, "processStartTicks": "638355968010000000"}
    exit_report = {"exit_code": 0, "forced": False, "remaining_observed_processes": 0}
    processes = {"peer": {**exit_report, "pid": 44, "inventory": [{"pid": 47, "birth": 1700000000.0}]},
                 "decoy": {**exit_report, "pid": 51, "inventory": [{"pid": 51, "birth": 1700000001.0}]}}
    samples = [{"observation": decoy.copy()}]
    if gap == "changed-birth":
        processes["peer"]["inventory"][0]["birth"] += 1
    elif gap == "other-decoy":
        samples[0]["observation"]["pid"] = 52
    elif gap == "unobserved-fixture":
        processes["peer"]["inventory"].clear()
    if gap is None:
        require_receiver_cleanup(processes, fixture, decoy, samples)
    else:
        with pytest.raises(ValueError):
            require_receiver_cleanup(processes, fixture, decoy, samples)


def test_provider_anchor_cannot_be_borrowed_from_another_cell():
    from .native_provider_qualification_matrix import FRAMEWORKS, PROFILES, cell_locators

    anchor = "tool:ui_get_selected_item/xpath"
    cells = {f"{framework}/{profile}": {"matchedLocators": {anchor: {"candidateRequestId": 5}},
                                       "verifiedDifferenceLocators": {}} for framework in FRAMEWORKS for profile in PROFILES}
    cells["avalonia/fallback"]["matchedLocators"] = {}
    with pytest.raises(ValueError, match="avalonia/fallback: unproved provider anchors"):
        cell_locators(cells, {anchor})
    cells["avalonia/fallback"]["verifiedDifferenceLocators"][anchor] = {"candidateRequestId": 7}
    assert cell_locators(cells, {anchor})["avalonia/fallback"][anchor]["candidateRequestId"] == 7


@pytest.mark.parametrize("foreign_receiver", [False, True])
def test_prepared_anchor_exports_the_original_reply_and_its_own_receiver(tmp_path, monkeypatch, foreign_receiver):
    from . import native_provider_qualification_matrix as matrix
    from .native_replacement_verify import save

    monkeypatch.setattr(matrix, "definitions", lambda: {"ui_set_value": ("value",)})
    cells = {}
    for framework in matrix.FRAMEWORKS:
        for profile in matrix.PROFILES:
            cell = f"{framework}/{profile}"
            first_id = 20 + 10 * len(cells)
            location = {"stage": "edges/tool:ui_set_value", "basis": "matched",
                        "referenceRequestId": first_id, "candidateRequestId": first_id + 1}
            cells[cell] = {"matchedLocators": {anchor: location for anchor in ("tool:ui_set_value", "tool:ui_set_value/value")},
                           "verifiedDifferenceLocators": {}}
            for side, ident in (("reference", first_id), ("candidate", first_id + 1)):
                filename = matrix.label(cell, side)
                pair = exchange(ident)
                save(tmp_path / f"{filename}-wire.json", [
                    {"direction": direction, "text": json.dumps(pair[key])}
                    for direction, key in (("sent", "request"), ("received", "response"))
                ])
                bound = 21 if foreign_receiver and cell == "avalonia/fallback" and side == "candidate" else ident
                save(tmp_path / f"{filename}-provider-origins.json", {"stages": {location["stage"]: {"requestIds": [bound]}}})
    if foreign_receiver:
        with pytest.raises(ValueError, match="avalonia/fallback/candidate: reply has no receiver witness"):
            matrix._prepared_anchor_groups(tmp_path, {"cells": cells}, {})
        return
    groups = matrix._prepared_anchor_groups(tmp_path, {"cells": cells}, {})
    row, option = groups["ui_set_value"]
    assert (row["id"], option["id"], row["status"]) == ("tool:ui_set_value", "tool:ui_set_value/value", "PRODUCT_WORKS")
    assert set(row["request"]) == set(cells)
    assert row["request"]["avalonia/fallback"]["request"] == exchange(71)["request"]
    assert row["actual"]["avalonia/fallback"]["response"] == exchange(71)["response"]
    assert row["actual"]["avalonia/fallback"]["receiver"]["fixture"] == "fallback-avalonia-candidate-fixture-witnesses.jsonl"


def test_prepared_provider_matrix_stops_before_another_launch_when_cleanup_is_unconfirmed(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    from . import native_provider_argument_probe as idle_probe
    from . import native_provider_qualification_matrix as matrix
    from . import native_ui_qualification_pair as pair
    from . import native_window_read_pair as read_pair
    from .native_replacement_verify import load, save
    from .test_native_ui_qualification_pair import qualification_inputs

    omitted = idle_probe.cases()
    monkeypatch.setattr(idle_probe, "cases", lambda: omitted)
    scratch, package, wheel, reference_bridge, fixtures, _ = qualification_inputs(monkeypatch, tmp_path)
    for framework in ("winforms", "avalonia", "winforms10"):
        dll = scratch / f"{framework}.dll"
        dll.write_bytes(b"fixture")
        dll.with_suffix(".exe").write_bytes(b"fixture host")
        fixtures[framework] = dll
    debugger, runtime10 = scratch / "debugger.exe", scratch / "dotnet10.exe"
    debugger.write_bytes(b"stock debugger")
    runtime10.write_bytes(b"WinForms .NET 10 runtime")
    launched = []

    with pair.prepared_pair("a" * 40, package, wheel, reference_bridge, fixtures) as prepared:
        async def unclean_peer(side, framework, paths, _workspace, output, _cleanup, profile, **observers):
            launched.append((side, framework, profile, paths))
            assert os.environ["PARITY_CARD"] == "NCD-006"
            assert observers["at_idle"] is not None and observers["after_stop"] is not None
            save(output / f"{framework}-{side}-processes.json", {"peer": {"forced": True}, "decoy": {}})
            raise ValueError("receiver did not drain")

        monkeypatch.setattr(read_pair, "capture_side", unclean_peer)
        output = scratch / "provider-capture"
        with pytest.raises(ValueError, match="wpf-reference: cleanup unconfirmed"):
            matrix.capture_prepared_provider_matrix(prepared, debugger, output, winforms10_runtime=runtime10)
        assert launched == [("reference", "wpf", "primary", (fixtures["wpf"], Path(prepared.wheel["entry"]),
                            reference_bridge, debugger, prepared.fixture_runtime))]
        assert (output / "wpf-reference-error.json").is_file()
        identity = load(output / "identity.json")
        for field in ("card", "sourceSha", "runId", "attempt", "jobId", "platform"):
            assert identity[field] == prepared.boundary[field]
        assert not (output / "winforms10").exists()


def test_qualification_refuses_winforms_ten_removal_from_a_different_run(tmp_path):
    from . import native_provider_qualification_matrix as matrix
    from .native_replacement_verify import save

    stamp = {"sourceSha": "a" * 40, "packageSha256": "b" * 64, "runId": 17,
             "winforms10FixtureSha256": "c" * 64}
    variant = {**stamp, "journey": "selection-removal", "requestedProfiles": ["primary"],
               "requestedReferenceFrameworks": ["winforms"], "fixtureDigests": {"winforms": "c" * 64}}
    variant["runId"] = 16
    (tmp_path / "winforms10").mkdir()
    save(tmp_path / "winforms10" / "identity.json", variant)
    with pytest.raises(ValueError, match="run or product identity differs"):
        matrix.write_evidence(tmp_path, stamp, {})
    assert not (tmp_path / "traces").exists()


def test_review_checks_the_published_archive_digest_before_grading(tmp_path, monkeypatch, capsys):
    import hashlib
    import sys
    import zipfile

    from .native_provider_evidence import main

    archive = tmp_path / "assembled.zip"
    source = "a" * 40
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("identity.json", json.dumps({"card": "NCD-030", "platform": "windows-x64", "sourceSha": source,
                                                    "packageSha256": "b" * 64, "journey": "assembled-provider-matrix"}))
    flags = ["native_provider_evidence", str(archive), "--source-sha", source, "--archive-sha256"]
    monkeypatch.setattr(sys, "argv", [*flags, "c" * 64])
    with pytest.raises(ValueError, match="provider archive digest mismatch"):
        main()
    monkeypatch.setattr(sys, "argv", [*flags, hashlib.sha256(archive.read_bytes()).hexdigest()])
    main()
    report = json.loads(capsys.readouterr().out)
    assert report["sourceSha"] == source and report["productStatus"] == "NOT_QUALIFIED"


def test_original_tool_pairs_retain_terminal_wire_errors_but_refuse_a_second_reply():
    request = exchange(10)["request"]
    error = {"jsonrpc": "2.0", "id": 10, "error": {"code": 0, "message": "Request cancelled"}}
    frames = [{"direction": direction, "text": json.dumps(message)}
              for direction, message in (("sent", request), ("received", error))]
    assert original_tool_pairs(frames)[10] == {"request": request, "response": error}
    with pytest.raises(ValueError, match="duplicate staged tool reply"):
        original_tool_pairs([*frames, frames[-1]])
