import json

import pytest

from .native_window_discovery_consumer import MARKERS, TITLES, switch_facts
from .native_window_discovery_receipt import (
    CASES,
    FRAMEWORKS,
    _ground_profile,
    _ground_candidate,
    _ground_foreign,
    _captured_call,
    _paired_calls,
    _check_requests,
    _pack,
    _wire,
    profiles,
    verify_evidence,
    write_evidence,
)


@pytest.fixture
def captured(tmp_path):
    stamp = {
        "card": "NCD-028",
        "platform": "windows-x64",
        "sourceSha": "1" * 40,
        "packageSha256": "2" * 64,
        "runId": 9,
        "attempt": 1,
        "jobId": 10,
    }
    samples = {}
    frames = []
    for index, key in enumerate((*CASES, *profiles()), 1):
        tool, _, arg = key.removeprefix("tool:").partition("/")
        request = {
            "jsonrpc": "2.0",
            "id": index,
            "method": "tools/call",
            "params": {
                "name": tool if key not in CASES else "ui_find_element",
                "arguments": {arg: "sample"} if arg else {},
            },
        }
        response = {
            "jsonrpc": "2.0",
            "id": index,
            "result": {"structuredContent": {"name": "Modal marker"}},
        }
        frames.extend(
            [
                {"direction": "sent", "text": json.dumps(request)},
                {"direction": "received", "text": json.dumps(response)},
            ]
        )
        side = {"calls": [{"request": request, "response": response}], "facts": {"marker": "modal"}}
        samples[key] = []
        for framework in FRAMEWORKS:
            for cell in ("primary", "fallback", "restored"):
                if cell == "restored" and framework != "wpf":
                    continue
                samples[key].append(
                    dict(
                        framework=framework,
                        observed=f"Observed modal marker for {key}",
                        request={"calls": [request]},
                        reference={**side, "cell": "primary" if cell == "restored" else cell},
                        actual={**side, "cell": cell},
                    )
                )
    raw = tmp_path / "raw"
    raw.mkdir()
    cleanup = {f: {} for f in FRAMEWORKS}
    for framework in FRAMEWORKS:
        for cell in (
            ["primary", "fallback", "restored"] if framework == "wpf" else ["primary", "fallback"]
        ):
            cleanup[framework][cell] = {}
            prefix = "" if cell == "primary" else cell + "-"
            for role in ["candidate"] if cell == "restored" else ["reference", "candidate"]:
                (raw / f"{prefix}{framework}-{role}-wire.json").write_text(
                    json.dumps(frames), encoding="utf-8"
                )
                for peer in (role, role + "Decoy"):
                    cleanup[framework][cell][peer] = {
                        "exit_code": 0,
                        "forced": False,
                        "remaining_observed_processes": 0,
                    }
    return stamp, samples, cleanup


def test_ungrounded_modal_observation_and_substituted_index_are_both_rejected(tmp_path, captured):
    stamp, samples, cleanup = captured
    # Matching labels alone cannot qualify a modal observation; its independent fixture witness is missing.
    with pytest.raises(ValueError, match="missing or oversized fixture witnesses"):
        write_evidence(tmp_path, stamp, samples, cleanup)
    index = tmp_path / "profiles.json"
    stored = json.loads(index.read_text(encoding="utf-8"))
    stored["rows"].pop()
    index.write_text(json.dumps(stored), encoding="utf-8")
    with pytest.raises(ValueError, match="discovery profile index"):
        verify_evidence(tmp_path, stamp)


def test_replaced_candidate_response_cannot_be_submitted_as_observed(tmp_path, captured):
    stamp, samples, cleanup = captured
    wire = tmp_path / "raw" / "wpf-candidate-wire.json"
    frames = json.loads(wire.read_text(encoding="utf-8"))
    response = json.loads(frames[1]["text"])
    response["result"] = {"structuredContent": {"name": "Unexpected window"}}
    frames[1]["text"] = json.dumps(response)
    wire.write_text(json.dumps(frames), encoding="utf-8")
    sample = samples["AC-028-1"][next(i for i, s in enumerate(samples["AC-028-1"]) if s["framework"] == "wpf" and s["actual"]["cell"] == "primary")]
    with pytest.raises(ValueError, match="wire response"):
        _paired_calls("AC-028-1", "wpf", sample["request"], sample["reference"], sample["actual"], _wire(tmp_path), tmp_path)


def test_disagreeing_observed_facts_block_receipt(tmp_path, captured):
    stamp, samples, cleanup = captured
    row = samples["AC-028-2"][0]
    row["actual"] = {**row["actual"], "facts": {"marker": "other"}}
    with pytest.raises(ValueError, match="observed facts"):
        _paired_calls("AC-028-2", row["framework"], row["request"], row["reference"], row["actual"], _wire(tmp_path), tmp_path)


def test_empty_foreign_decoy_cleanup_cannot_pass(tmp_path, captured):
    stamp, samples, cleanup = captured
    cleanup["wpf"]["fallback"]["candidateDecoy"]["remaining_observed_processes"] = 1
    with pytest.raises(ValueError, match="unclean exit for wpf/fallback/candidateDecoy"):
        write_evidence(tmp_path, stamp, samples, cleanup)


@pytest.mark.parametrize("key", ["tool:ui_find_element", "tool:ui_find_element/xpath"])
def test_primary_pass_does_not_cover_absent_fallback(tmp_path, captured, key):
    stamp, samples, cleanup = captured
    samples[key] = [
        s for s in samples[key] if s["framework"] != "winforms" or s["actual"]["cell"] != "fallback"
    ]
    with pytest.raises(
        ValueError, match="missing or duplicate backend observations for winforms/tool:ui_find_element"
    ):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_one_frameworks_pass_cannot_cover_another(tmp_path, captured):
    stamp, samples, cleanup = captured
    key = "tool:ui_switch_window/name"
    samples[key] = [s for s in samples[key] if s["framework"] != "avalonia"]
    with pytest.raises(ValueError, match="incomplete framework coverage"):
        write_evidence(tmp_path, stamp, samples, cleanup)


def test_default_only_call_cannot_cover_supplied_selector(tmp_path, captured):
    stamp, samples, cleanup = captured
    for sample in samples["tool:ui_find_element/xpath"]:
        sample["request"] = {
            "method": "tools/call",
            "params": {"name": "ui_find_element", "arguments": {"name": "wrong"}},
        }
    with pytest.raises(ValueError, match="no matching public call for tool:ui_find_element/xpath"):
        write_evidence(tmp_path, stamp, samples, cleanup)


def _popup_generations():
    from .test_native_window_fallback_consumer import _observation
    def snapshot(roles, seq, phase, mark):
        observation = _observation(windows=roles, seq=seq)
        observation["phase"] = phase
        if seq == 2:
            observation["post"] = {"dispatched": True, "delivery": "own-ui-thread", "sequence": seq, "generation": 1, "messageId": 256,
                                   "virtualKey": 13, "recipientPid": observation["pid"], "recipientHandle": "1001"}
            observation["input"] = {"generation": 1, "postSeq": seq, "atSeq": seq, "answersPost": True,
                                    "scoped": True, "openedPopup": True, "count": 1, "messageId": 256, "virtualKey": 13,
                                    "expectedPid": observation["pid"], "recipientHandle": "1001", "expectedHandle": "1001"}
        if seq >= 3:
            observation["closedWindows"] = [{"role": "popup", "handle": "1002"}]
        if seq == 4:
            observation["windows"][-1]["handle"] = "1902"
        return {"label": {2: "post-enter", 3: "modal", 4: "open-popup"}[seq], "observation": observation, "nextRequest": mark}
    return [snapshot(("main", "modal", "popup"), 2, "popup", 6),
            snapshot(("main", "modal"), 3, "modal", 12),
            snapshot(("main", "modal", "popup"), 4, "popup", 13)]


@pytest.mark.parametrize("fault", [None, "wrong-stale-window", "missing-reopen", "late-stale", "wrong-marker", "wrong-generation", "wrong-closed-handle", "wrong-peer", "unrelated-enter"])
def test_reopen_requires_ordered_refusal_and_fresh_read_from_wire(fault):
    popup = {"switched": True, "title": "Discovery Popup"}
    selector = {"automation_id": "ScopedMarker"}
    steps = [(11, "ui_switch_window", {"name": "Discovery Popup"}, popup),
             (12, "ui_find_element", selector, {"found": False}),
             (13, "ui_switch_window", {"name": "Discovery Popup"}, popup),
             (14, "ui_find_element", selector, {"found": True, "name": "Popup marker"})]
    if fault == "wrong-stale-window":
        steps[1][3].update(found=True, name="Main marker")
    if fault == "missing-reopen":
        del steps[2]
    if fault == "late-stale":
        steps[1] = (15, *steps[1][1:])
    if fault == "wrong-marker":
        steps[-1][3]["name"] = "Modal marker"
    calls = [{"request": {"id": i, "params": {"name": name, "arguments": args}},
              "response": {"id": i, "result": {"structuredContent": {"data": data}}}}
             for i, name, args, data in steps]
    events = _popup_generations()
    if fault == "unrelated-enter": events[0]["observation"]["input"]["postSeq"] -= 1
    if fault == "wrong-generation": events[-1]["nextRequest"] = 9
    if fault == "wrong-closed-handle": events[1]["observation"]["closedWindows"][0]["handle"] = "2222"
    if fault == "wrong-peer": events[-1]["observation"]["pid"] += 1
    if fault is None:
        _ground_candidate("AC-028-2", {"calls": calls}, events)
    else:
        with pytest.raises(ValueError):
            _ground_candidate("AC-028-2", {"calls": calls}, events)


@pytest.mark.parametrize("fault", [None, "missing", "answered_success", "changed_counter", "wrong_request",
                                   "stale_acknowledgement", "repeated_acknowledgement", "missing_acknowledgement",
                                   "changed_pid", "changed_birth", "changed_handle"])
def test_foreign_refusal_needs_the_decoys_own_observation_and_correlated_reply(fault):
    from .test_native_window_fallback_consumer import _decoy
    before = _decoy(seq=11)
    after = {**before, "seq": 12, "sampledSeq": 12}
    if fault == "changed_counter": after = {**after, "events": {**after["events"], "focus": 1}}
    if fault == "changed_pid": after = {**after, "pid": after["pid"] + 1}
    if fault == "changed_birth": after = {**after, "processStartTicks": "638000000000000009"}
    if fault == "changed_handle": after = {**after, "handle": "9002"}
    if fault == "stale_acknowledgement": after = {**after, "sampledSeq": 10, "seq": 10}
    if fault == "repeated_acknowledgement": after = {**before}
    if fault == "missing_acknowledgement": after = {k: v for k, v in after.items() if k != "sampledSeq"}
    events = [{"label": "before-foreign-refusal", "nextRequest": 19, "observation": before},
              {"label": "after-foreign-refusal", "nextRequest": 20, "observation": after}]
    req = {"id": 18 if fault == "wrong_request" else 19, "params": {"name": "ui_switch_window", "arguments": {
        "name": before["title"], "automation_id": before["automationId"]}}}
    body = {"data": {"switched": True}} if fault == "answered_success" else {"error": "No top-level window matches"}
    calls = [] if fault == "missing" else [_captured_call({"request": req, "response": {"result": {"structuredContent": body}}})]
    target = {"pid": before["pid"] + 1, "windows": {"main": {"hwnd": "1000"}}}
    if fault is None: _ground_foreign(calls, events, target, False)
    else:
        with pytest.raises(ValueError): _ground_foreign(calls, events, target, False)


def _retention(samples, facts):
    for sample in samples:
        sample["reference"] = {**sample["reference"], "facts": facts}
        sample["actual"] = {**sample["actual"], "facts": facts}


def _only(samples, framework, cell):
    return [
        sample
        for sample in samples
        if sample["framework"] == framework
        and sample["actual"]["cell"] == cell
        and sample["reference"]["cell"] == cell
    ]


def test_the_retained_refusal_cannot_be_paired_with_a_fallback_candidate(tmp_path, captured):
    stamp, samples, cleanup = captured
    retained = _only(samples["AC-028-1"], "wpf", "fallback")
    assert len(retained) == 1, "the fixture must carry one wpf fallback pair"
    _retention(retained, {"refusal": {"roots": ["Discovery Main"]}})
    with pytest.raises(
        ValueError,
        match="may only be paired with the primary or restored candidate, not fallback/fallback",
    ):
        s = retained[0]
        _paired_calls("AC-028-1", "wpf", s["request"], s["reference"], s["actual"], _wire(tmp_path), tmp_path)


def test_a_retained_refusal_still_requires_the_candidate_to_succeed(tmp_path, captured):
    stamp, samples, cleanup = captured
    nested = {
        "liveWindows": {
            "count": 3,
            "distinctWindows": True,
            "titles": sorted(TITLES.values()),
            "markers": sorted(MARKERS.values()),
        },
        "roots": ["Discovery Main"],
        "markers": {},
        "reads": [],
        "switches": {"main": "Discovery Main"},
        "escalation": [1, 1, 1],
        "nestedDialogs": {"modal": "DiscoveryModalWindow", "popup": "DiscoveryPopupWindow"},
        "refusal": {"roots": ["Discovery Main"]},
    }
    _retention(_only(samples["AC-028-1"], "wpf", "primary"), nested)
    with pytest.raises(ValueError, match="working peer reported a refusal"):
        s = _only(samples["AC-028-1"], "wpf", "primary")[0]
        _paired_calls("AC-028-1", "wpf", s["request"], s["reference"], s["actual"], _wire(tmp_path), tmp_path)



# ── profile grounding ───────────────────────────────────────────────────────────


def _pair(identity, name, arguments, body=None, error=None):
    request = {"jsonrpc": "2.0", "id": identity, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}
    result = {"structuredContent": {"error": error}} if error is not None else {
        "structuredContent": {"data": body}
    }
    return {"request": request, "response": {"jsonrpc": "2.0", "id": identity, "result": result}}


_RECT = {"left": 0, "top": 0, "right": 400, "bottom": 300}
_BOUNDS = {"left": 0, "top": 0, "width": 400, "height": 300}


def _marker(name):
    return {"automationId": "ScopedMarker", "name": name, "controlType": "Text"}


def _window(title, children):
    return {"name": title, "automationId": title.replace(" ", "") + "Window",
            "rect": dict(_BOUNDS), "controlType": "Window", "children": children}


def _tree_body(children, title="Discovery Main"):
    return {"count": 1, "primary": True, "windows": [_window(title, children)]}


def _primary(profile):
    if profile == "tool:ui_find_element":
        return [_pair(1, "ui_find_element", {"automation_id": "ScopedMarker"},
                      {"found": True, **_marker("Main marker")})]
    if profile == "tool:ui_get_window_tree/max_children":
        page = [_marker("Main marker"), {"truncated": True, "total": 2}]
        body = {"count": 1, "primary": True, "windows": [_window("Discovery Main", page)]}
        return [_pair(2, "ui_get_window_tree", {"max_depth": 1, "max_children": 1}, body),
                _pair(1, "ui_get_window_tree", {}, _tree_body([
                    _marker("Main marker"), {"automationId": "Other", "name": "Other", "controlType": "Button"}]))]
    if profile == "tool:ui_query/max_results":
        bounded = {"status": "PASS", "fields": ["text"], "returned_count": 1, "omitted_count": 2,
                   "invalid_fields": [], "elements": [{"text": "Main marker"}]}
        return [
            _pair(3, "ui_query", {"fields": ["text"], "control_type": "Text", "max_results": 1}, bounded),
            _pair(4, "ui_query", {"fields": ["text"], "control_type": "Text", "max_results": 2**31},
                  error="FlaUI bridge error: Internal error: One of the identified items was in an invalid format."),
        ]
    if profile == "tool:ui_switch_window/automation_id":
        return [
            _pair(5, "ui_switch_window", {"automation_id": "DiscoveryMainWindow"},
                  {"switched": True, "title": "Discovery Main", "automationId": "DiscoveryMainWindow"}),
            _pair(6, "ui_switch_window", {"automation_id": "discoveryWindowThatIsNotThere"},
                  error="No top-level window matches automationId=discoveryWindowThatIsNotThere"),
        ]
    if profile == "tool:ui_wait_for/timeout":
        found = {"found": True, "element": {"found": True, "name": "Main marker"}, "elapsed": 0.2}
        missing = {"found": True, "element": {"found": False, "name": None}, "elapsed": 0.5}
        return [
            _pair(7, "ui_wait_for", {"automation_id": "ScopedMarker"}, found),
            _pair(8, "ui_wait_for", {"automation_id": "discoveryMarkerThatIsNotThere", "timeout": 0.5},
                  missing),
            _pair(9, "ui_wait_for", {"xpath": "//[", "timeout": 0.1},
                  error="Element not found within 0.5s"),
        ]
    raise AssertionError(profile)


def _fallback(profile):
    element = {**_marker("Main marker"), "rectangle": dict(_RECT), "isEnabled": True,
               "isVisible": True, "hasKeyboardFocus": False, "childCount": 0, "children": []}
    if profile == "tool:ui_find_element/root_id":
        root = {"automationId": "ScopedRoot", "controlType": "Group", "name": "",
                "rectangle": dict(_RECT), "isEnabled": True, "isVisible": True,
                "hasKeyboardFocus": False, "childCount": 1, "children": [element]}
        return [
            _pair(11, "ui_find_element", {"root_id": "ScopedRoot"}, root),
            _pair(12, "ui_find_element", {"automation_id": "ScopedMarker", "root_id": "ScopedRoot"}, element),
        ]
    if profile == "tool:ui_switch_window":
        return [_pair(13, "ui_switch_window", {"name": "Discovery Main"},
                      error="switch_window requires the FlaUI bridge backend")]
    if profile == "tool:ui_query":
        blocked = {"status": "BLOCKED", "unsupported": True, "elements": [],
                   "fields": ["text"], "backend": "pywinauto", "invalid_fields": [],
                   "reason": "FlaUI bridge required for focused UI evidence"}
        return [_pair(14, "ui_query", {"fields": ["text"], "automation_id": "ScopedMarker"}, blocked)]
    raise AssertionError(profile)


def _derived(profile, calls, cell):
    """Record the facts the consumers themselves would derive from these bodies."""
    from .native_window_fallback_consumer import find_facts as fallback_find, \
        switch_facts as fallback_switch
    from .native_window_discovery_consumer import (
        depth, find_facts, query_facts, switch_facts, tree_facts, wait_facts,
    )
    alternate = cell == "fallback"
    made = [_captured_call(pair) for pair in calls]
    find = fallback_find if alternate else find_facts
    wait = wait_facts
    if profile in ("tool:ui_find_element", "tool:ui_find_element/control_type"):
        facts = find(made[0])
        if profile == "tool:ui_find_element":
            return facts
        return {"selector": {"control_type": made[0].arguments["control_type"]}, **facts}
    if profile == "tool:ui_get_window_tree":
        return {"explicit": False, **tree_facts(made[0].body)}
    if profile == "tool:ui_get_window_tree/max_depth":
        body = made[0].body
        return {"explicit": made[0].arguments["max_depth"],
                "measured": depth(body["windows"][0]), "roots": tree_facts(body)["roots"],
                **({"omitted": 3} if not alternate else {})}
    if profile == "tool:ui_get_window_tree/max_children":
        body = made[0].body
        page = body["windows"][0]["children"]
        return {"explicit": made[0].arguments["max_children"],
                "returnedChildren": len(page) - 1, "totalChildren": page[-1]["total"],
                "roots": tree_facts(body)["roots"]}
    if profile == "tool:ui_query":
        from .native_window_fallback_consumer import query_facts as fallback_query
        return (fallback_query if alternate else query_facts)(made[0])
    if profile == "tool:ui_query/root_id":
        from .native_window_fallback_consumer import query_facts as fallback_query
        facts = (fallback_query if alternate else query_facts)(made[0])
        return {"selector": {"root_id": made[0].arguments["root_id"]}, **facts}
    if profile == "tool:ui_query/max_results":
        facts = query_facts(made[0])
        return {"explicit": 1, "outOfRange": {"refused": True, "reason": made[1].error},
                "omitted": 20, **facts}
    if profile == "tool:ui_switch_window":
        if alternate:
            return fallback_switch(made[0])
        return {"explicit": True, **switch_facts(made[0])}
    if profile == "tool:ui_switch_window/automation_id":
        return {"selected": switch_facts(made[0]), "absent_refused": made[1].error is not None}
    if profile in ("tool:ui_wait_for", "tool:ui_wait_for/root_id"):
        facts = wait(made[0])
        if profile == "tool:ui_wait_for":
            return facts
        return {"selector": {"root_id": made[0].arguments["root_id"]}, **facts}
    if profile == "tool:ui_wait_for/timeout":
        return {"default": wait(made[0]), "miss": wait(made[1]), "minimum_timeout": 0.5}
    if profile == "tool:ui_query/fields" and alternate:
        blocked = {"status": "BLOCKED", "unsupported": True, "elementCount": 0,
                   "reportedFields": ["text"], "detail": {"reason": "x", "backend": "pywinauto",
                                                          "invalid_fields": []}}
        return {"requested": ["text", "enabled", "visible"], **blocked}
    if profile == "tool:ui_find_element/root_id":
        return {"selector": {"root_id": "ScopedRoot"},
                "root_only": fallback_find(made[0]), "with_automation_id": fallback_find(made[1])}
    if profile == "tool:ui_switch_window" and alternate:
        return fallback_switch(made[0])
    raise AssertionError(profile)


@pytest.mark.parametrize(
    "profile, cell, calls",
    [
        ("tool:ui_find_element", "primary", _primary("tool:ui_find_element")),
        ("tool:ui_get_window_tree/max_children", "primary", _primary("tool:ui_get_window_tree/max_children")),
        ("tool:ui_query/max_results", "primary", _primary("tool:ui_query/max_results")),
        ("tool:ui_switch_window/automation_id", "primary", _primary("tool:ui_switch_window/automation_id")),
        ("tool:ui_wait_for/timeout", "primary", _primary("tool:ui_wait_for/timeout")),
        ("tool:ui_find_element/root_id", "fallback", _fallback("tool:ui_find_element/root_id")),
        ("tool:ui_switch_window", "fallback", _fallback("tool:ui_switch_window")),
        ("tool:ui_query", "fallback", _fallback("tool:ui_query")),
    ],
)
def test_a_profile_fact_must_be_reproduced_by_its_own_response(profile, cell, calls):
    facts = _derived(profile, calls, cell)
    _ground_profile("candidate", profile, calls, {"cell": cell, "facts": facts})

    # A harmless edit of one stored fact is refused even though both frames stay intact.
    fact = next(name for name in facts if name != "selector")
    edited = json.loads(json.dumps(facts))
    edited[fact] = {"corrupted": "copied from another profile"}
    with pytest.raises(ValueError, match=f"the recorded {fact} is not the observed answer"):
        _ground_profile("candidate", profile, calls, {"cell": cell, "facts": edited})

    # A summary copied from a different profile cannot stand in for this one's answer.
    other = json.loads(json.dumps(facts))
    other["factsFromAnotherProfile"] = True
    with pytest.raises(ValueError, match="the observed call does not support"):
        _ground_profile("candidate", profile, calls, {"cell": cell, "facts": other})


def test_pagination_must_match_the_original_tree_even_if_the_summary_agrees_with_the_page():
    profile = "tool:ui_get_window_tree/max_children"
    calls = _primary(profile)
    calls[0]["response"]["result"]["structuredContent"]["data"]["windows"][0]["children"][-1]["total"] += 1
    with pytest.raises(ValueError, match="did not match the full tree"):
        _ground_profile("candidate", profile, calls, {"cell": "primary", "facts": _derived(profile, calls, "primary")})


@pytest.mark.parametrize("changed", ["limit", "error"])
def test_page_conversion_error_is_bound_to_its_input_and_released_error(changed):
    profile = "tool:ui_query/max_results"
    calls = _primary(profile)
    if changed == "limit":
        calls[1]["request"]["params"]["arguments"]["max_results"] = 2
    else:
        calls[1]["response"]["result"]["structuredContent"]["error"] = "FlaUI bridge error: Internal error: unrelated"
    with pytest.raises(ValueError, match="out-of-range probe|released conversion error"):
        _ground_profile("candidate", profile, calls, {"cell": "primary", "facts": _derived(profile, calls, "primary")})


def test_a_selector_the_request_never_carried_cannot_be_claimed():
    calls = [_pair(21, "ui_switch_window", {"name": "Discovery Main"},
                   {"switched": True, "title": "Discovery Main", "automationId": "DiscoveryMainWindow"})]
    facts = {"selector": {"name": "Discovery Main"}, **switch_facts(_captured_call(calls[0]))}
    _ground_profile("candidate", "tool:ui_switch_window/name", calls, {"cell": "primary", "facts": facts})
    wrong = {**facts, "selector": {"name": "Discovery Popup"}}
    with pytest.raises(ValueError, match="not the recorded 'Discovery Popup'"):
        _ground_profile("candidate", "tool:ui_switch_window/name", calls, {"cell": "primary", "facts": wrong})


def test_the_blocked_payloads_own_detail_is_grounded_not_dropped():
    """A refusal's backend wording and reason are part of the observation.

    ``detail`` stays in the evidence and must be reproduced by the recorded body: the two
    installed fallback peers answer the same legacy compatibility payload, and the
    informational cross-backend report is a separate operation that is never merged here.
    """
    calls = _fallback("tool:ui_query")
    facts = _derived("tool:ui_query", calls, "fallback")
    assert facts["detail"]["backend"] == "pywinauto"
    _ground_profile("candidate", "tool:ui_query", calls, {"cell": "fallback", "facts": facts})

    for field, value in (("backend", "native-uia"), ("reason", "something else")):
        edited = json.loads(json.dumps(facts))
        edited["detail"][field] = value
        with pytest.raises(ValueError, match="the recorded detail is not the observed answer"):
            _ground_profile("candidate", "tool:ui_query", calls, {"cell": "fallback", "facts": edited})

    dropped = json.loads(json.dumps(facts))
    del dropped["detail"]
    with pytest.raises(ValueError, match=r"did not ground \['detail'\]"):
        _ground_profile("candidate", "tool:ui_query", calls, {"cell": "fallback", "facts": dropped})


def _query_pass(texts):
    return {"status": "PASS", "fields": ["text"], "returned_count": len(texts),
            "omitted_count": 0, "invalid_fields": [], "elements": [{"text": t} for t in texts]}


def _recorded_pairs(profile):
    """One realistic recording per profile: exactly the calls its consumer records."""
    marker = {"automation_id": "ScopedMarker"}
    if profile == "tool:ui_find_element":
        return [_pair(1, "ui_find_element", marker, {"found": True, **_marker("Main marker")})]
    if profile == "tool:ui_find_element/control_type":
        return [_pair(2, "ui_find_element", {"control_type": "Text", "name": "Main marker"},
                      {"found": True, **_marker("Main marker")})]
    if profile == "tool:ui_get_window_tree":
        return [_pair(3, "ui_get_window_tree", {}, _tree_body([_marker("Main marker")]))]
    if profile == "tool:ui_get_window_tree/max_depth":
        return [_pair(4, "ui_get_window_tree", {"max_depth": 1, "max_children": 1},
                      _tree_body([_marker("Main marker"), {"truncated": True, "total": 3}]))]
    if profile == "tool:ui_query":
        return [_pair(5, "ui_query", {"fields": ["text", "enabled", "visible"], **marker},
                      _query_pass(["Main marker"]))]
    if profile == "tool:ui_query/root_id":
        return [_pair(6, "ui_query", {"fields": ["text"], **marker, "root_id": "ScopedRoot"},
                      _query_pass(["Main marker"]))]
    if profile == "tool:ui_wait_for":
        return [_pair(7, "ui_wait_for", marker,
                      {"found": True, "element": {"found": True, "name": "Main marker"}, "elapsed": 0.1})]
    if profile == "tool:ui_wait_for/root_id":
        return [_pair(8, "ui_wait_for", {**marker, "root_id": "ScopedRoot"},
                      {"found": True, "element": {"found": True, "name": "Main marker"}, "elapsed": 0.1})]
    if profile == "tool:ui_switch_window":
        return [_pair(9, "ui_switch_window", {"name": "Discovery Main"},
                      {"switched": True, "title": "Discovery Main", "automationId": "DiscoveryMainWindow"})]
    raise AssertionError(profile)


@pytest.mark.parametrize(
    "profile",
    [
        "tool:ui_find_element",
        "tool:ui_find_element/control_type",
        "tool:ui_get_window_tree",
        "tool:ui_get_window_tree/max_depth",
        "tool:ui_query",
        "tool:ui_query/root_id",
        "tool:ui_wait_for",
        "tool:ui_wait_for/root_id",
        "tool:ui_switch_window",
    ],
)
def test_each_primary_profile_binds_to_the_call_its_consumer_records(profile):
    calls = _recorded_pairs(profile)
    facts = _derived(profile, calls, "primary")
    _ground_profile("candidate", profile, calls, {"cell": "primary", "facts": facts})

    # A summary that does not match the recorded response is refused, not echoed back.
    edited = json.loads(json.dumps(facts))
    target = next(name for name in edited if name != "selector")
    edited[target] = [{"invented": True}]
    with pytest.raises(ValueError, match=f"the recorded {target} is not the observed answer"):
        _ground_profile("candidate", profile, calls, {"cell": "primary", "facts": edited})
