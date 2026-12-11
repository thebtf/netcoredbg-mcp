"""Store window-discovery observations so a fresh judge can replay each claimed profile."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .native_replacement_verify import check_equal, encoded, frozen, load, require, save
from .native_window_fallback_consumer import (
    clamped,
    find_facts as alternate_find_facts,
    query_facts as alternate_query_facts,
    single_tree_facts,
    switch_facts as alternate_switch_facts,
    wait_facts as alternate_wait_facts,
)
from .native_window_discovery_consumer import (
    ABSENT_ID,
    ABSENT_WINDOW,
    WAIT_BOUND,
    CASE_DELTA,
    DELTA_CELLS,
    MARKERS,
    WIDE_PAGE_ERROR,
    TITLES,
    EMPTY_GRID_ID,
    GRID_TYPE,
    grid_selection_facts,
    selected_grid_pair,
    ObservationError,
    SELECTED_GRID_ID,
    compare_facts,
    MARKER_ID,
    Call,
    depth,
    find_facts,
    query_facts,
    wait_facts,
    validate_scoped_post,
    nested_dialogs,
    normalize,
    refusal_pair,
    retained_record,
    state,
    switch_facts,
    tree_facts,
)

CARD = "NCD-028"
TOOLS = ("ui_find_element", "ui_get_window_tree", "ui_query", "ui_switch_window", "ui_wait_for")
CASES = ("AC-028-1", "AC-028-2")
FRAMEWORKS = {"wpf", "winforms", "avalonia"}


def profiles():
    definitions = frozen("catalog")["catalog"]["tools"]
    return [
        key
        for tool in TOOLS
        for key in (
            "tool:" + tool,
            *(f"tool:{tool}/{arg}" for arg in definitions[tool]["inputSchema"]["properties"]),
        )
    ]


def _header(stamp):
    require(stamp["card"] in (CARD, "NCD-006") and stamp["platform"] == "windows-x64", "wrong discovery cell")
    return {key: stamp[key] for key in ("card", "platform", "sourceSha", "packageSha256")}


def _locator(key):
    return "traces/" + key.replace(":", "-").replace("/", "-") + ".json"


def _backend_pairs(framework, key, reference, candidate):
    required = {("primary", "primary"), ("fallback", "fallback")}
    if framework == "wpf": required.add(("primary", "restored"))
    cells = [(r.get("cell"), c.get("cell")) for r, c in zip(reference, candidate, strict=True)]
    require(set(cells) == required and len(cells) == len(required), f"missing or duplicate backend observations for {framework}/{key}")


def _pack(key, samples):
    require(isinstance(samples, list) and samples, f"no observations for {key}")
    require(
        {sample["framework"] for sample in samples} == FRAMEWORKS,
        f"incomplete framework coverage for {key}",
    )
    observed = []
    values = {name: {} for name in ("request", "reference", "actual")}
    for sample in samples:
        framework = sample["framework"]
        text = sample["observed"]
        require(isinstance(text, str) and text.strip(), f"missing observation for {key}")
        observed.append(f"{framework}: {text}")
        for name, groups in values.items():
            item = sample[name]
            require(isinstance(item, dict) and item, f"missing {name} for {key}")
            groups.setdefault(framework, []).append(item)
    for framework in FRAMEWORKS:
        _backend_pairs(framework, key, values["reference"][framework], values["actual"][framework])
    _check_requests(key, values["request"])
    return {"id": key, "observed": " | ".join(observed), **values}


def _tool_arguments(value, tool):
    if isinstance(value, dict):
        params = value.get("params")
        if (
            value.get("method") == "tools/call"
            and isinstance(params, dict)
            and params.get("name") == tool
            and isinstance(params.get("arguments"), dict)
        ):
            yield params["arguments"]
        else:
            for nested in value.values():
                yield from _tool_arguments(nested, tool)
    elif isinstance(value, list):
        for item in value:
            yield from _tool_arguments(item, tool)


def _check_requests(key, requests):
    if not key.startswith("tool:"):
        return
    name, _, parameter = key.removeprefix("tool:").partition("/")
    for framework in FRAMEWORKS:
        require(
            any(
                not parameter or parameter in args
                for args in _tool_arguments(requests[framework], name)
            ),
            f"no matching public call for {key} on {framework}",
        )


def _index_row(record):
    return {
        "id": record["id"],
        "source": _locator(record["id"]),
        "observed": record["observed"],
        "status": "PRODUCT_WORKS",
    }


def _cleanup(proof):
    require(set(proof) == FRAMEWORKS, "missing framework cleanup")
    for framework, cells in proof.items():
        require(set(cells) == _cells(framework), f"missing backend cleanup for {framework}")
        for cell, peers in cells.items():
            expected = {"candidate", "candidateDecoy"}
            if cell != "restored":
                expected.update(("reference", "referenceDecoy"))
            require(set(peers) == expected, f"missing process owners for {framework}/{cell}")
            for peer, result in peers.items():
                require(
                    type(result.get("exit_code")) is int
                    and result["exit_code"] == 0
                    and type(result.get("remaining_observed_processes")) is int
                    and result["remaining_observed_processes"] == 0
                    and result.get("forced") is False,
                    f"unclean exit for {framework}/{cell}/{peer}",
                )


def _cells(framework):
    return {"primary", "fallback", "restored"} if framework == "wpf" else {"primary", "fallback"}


def _summary(stamp, rows):
    return {
        **stamp,
        "coverage": {"tools": list(TOOLS), "prompts": [], "resources": []},
        "artifact": f"{stamp['card']}-windows-x64-{stamp['runId']}-{stamp['attempt']}",
        "ownedCleanup": True,
        "cases": [rows[key] for key in CASES],
    }


def write_evidence(output: Path, stamp: dict, observations: dict, cleanup: dict):
    header = _header(stamp)
    _cleanup(cleanup)
    required = [*CASES, *profiles()]
    require(set(observations) == set(required), "missing or unexpected discovery profile")
    output.mkdir(parents=True, exist_ok=True)
    traces = output / "traces"
    traces.mkdir()
    rows = {}
    for key in required:
        record = _pack(key, observations[key])
        trace = {**header, "records": [record]}
        require(len(encoded(trace)) <= 4 * 1024**2, f"oversized trace for {key}")
        save(output / _locator(key), trace)
        rows[key] = _index_row(record)
    save(output / "profiles.json", {**header, "rows": [rows[key] for key in profiles()]})
    save(output / "cleanup.json", {**header, "peers": cleanup})
    save(output / "summary.json", _summary(stamp, rows))
    return verify_evidence(output, stamp)


def _wire(output):
    indexes = {}
    budget = 64 * 1024**2
    for framework in FRAMEWORKS:
        for side, cell in (
            (side, cell)
            for cell in _cells(framework)
            for side in (("candidate",) if cell == "restored" else ("reference", "candidate"))
        ):
            prefix = "" if cell == "primary" else cell + "-"
            path = output / "raw" / f"{prefix}{framework}-{side}-wire.json"
            budget -= path.stat().st_size
            require(budget >= 0, "raw wire evidence exceeds its budget")
            index = {}
            for frame in load(path):
                message = json.loads(frame["text"])
                identity = message.get("id")
                if identity is None:
                    continue
                key = (frame["direction"], identity)
                require(key not in index, "duplicate wire identity")
                index[key] = message
            indexes[framework, side, cell] = index
    return indexes


def _captured_call(pair):
    request = pair["request"]
    params = request["params"]
    return Call(params["name"], params["arguments"], request, pair["response"])





def _ground_reference(key, capture, index, fixture):
    retained = capture["facts"]["refusal"]
    calls = []
    for item in retained["calls"]:
        observed = _captured_call(item)
        identity = observed.request["id"]
        check_equal(index.get(("sent", identity)), observed.request, f"retained refusal request for {key}")
        check_equal(index.get(("received", identity)), observed.response, f"retained refusal reply for {key}")
        calls.append(refusal_pair("reference", observed, observed.arguments))
    trees = [_captured_call(pair) for pair in capture["calls"] if pair["request"]["params"]["name"] == "ui_get_window_tree"]
    require(trees, f"no reference window tree for {key}")
    shown = nested_dialogs(trees[-1].body, fixture["windows"], ("modal", "popup"))
    require(set(shown) == {"modal", "popup"}, "reference did not show both nested dialogs")
    check_equal(retained, normalize(retained_record(trees[-1], shown, fixture, calls)), f"grounded reference observation for {key}")


def _witnesses(output, framework, side, cell, kind):
    prefix = "" if cell == "primary" else cell + "-"
    path = output / "raw" / f"{prefix}{framework}-{side}-{kind}-witnesses.jsonl"
    require(path.is_file() and path.stat().st_size <= 4 * 1024**2, f"missing or oversized {kind} witnesses: {path.name}")
    with path.open(encoding="utf-8") as stream:
        return [json.loads(line) for line in stream]


def _event(events, label, required=None):
    matches = [e for e in events if e.get("label") == label]
    require(len(matches) == 1, f"expected a single {label} witness")
    event = matches[0]
    value = event["observation"]
    return event.get("nextRequest"), state(value, required=required) if required else value


def _ground_foreign(calls, events, fixture, fallback):
    before_id, before = _event(events, "before-foreign-refusal")
    after_id, after = _event(events, "after-foreign-refusal")
    require(type(before_id) is int and after_id == before_id + 1, "foreign refusal request was not bracketed")
    require(before.get("role") == "decoy" and before.get("visible") is True
            and before.get("pid") != fixture["pid"] and before.get("processStartTicks")
            and before.get("handle") not in {w["hwnd"] for w in fixture["windows"].values()}
            and set(before.get("events", {})) == {"activated", "focus", "invoke", "key", "mouse"}
            and set(before.get("childEvents", {})) == {"focus", "mouse"}
            and before.get("marker", {}).get("text") == "Decoy marker", "foreign window changed or is not a distinct decoy")
    # Both observations must be the decoy's acknowledgement of the sample it was asked for,
    # and the second must follow the first: a stale or missing acknowledgement is exactly
    # what a reader would mistake for "unchanged since the refusal".
    before_seq, after_seq = before.get("sampledSeq"), after.get("sampledSeq")
    require(type(before_seq) is int and type(after_seq) is int and after_seq == before_seq + 1,
            "the decoy samples were not consecutive acknowledgements")
    require(before.get("seq") == before_seq and after.get("seq") == after_seq,
            "a decoy observation did not acknowledge the sample it was asked for")
    # Only the sampled sequence may differ: every identity field and every counter the
    # refused call must not touch is compared, including pid, birth identity and HWND.
    sequence_fields = {"seq", "sampledSeq"}
    require({k: v for k, v in before.items() if k not in sequence_fields}
            == {k: v for k, v in after.items() if k not in sequence_fields},
            "the foreign window changed its identity, marker or counters")
    method, selector = (("ui_find_element", {"name": before["marker"]["text"]}) if fallback else
                        ("ui_switch_window", {"name": before["title"], "automation_id": before["automationId"]}))
    matching = [c for c in calls if c.request["id"] == before_id and c.name == method and c.arguments == selector]
    require(len(matching) == 1 and matching[0].error, "missing recorded foreign-window refusal")


def _ground_popup_lifecycle(calls, events):
    post_id, original = _event(events, "post-enter", ("main", "modal", "popup"))
    validate_scoped_post(original)
    stale_id, closed = _event(events, "modal", ("main", "modal"))
    reopen_id, reopened = _event(events, "open-popup", ("main", "modal", "popup"))
    require(all(type(n) is int for n in (post_id, stale_id, reopen_id)) and post_id < stale_id < reopen_id,
            "missing ordered request marks for owned popup generations")
    require(original["seq"] < closed["seq"] < reopened["seq"] and original["started"] not in ("", "None", "0")
            and all((s["pid"], s["started"]) == (original["pid"], original["started"]) for s in (closed, reopened))
            and original["windows"]["popup"]["hwnd"] == closed["closed"].get("popup")
            and all(s["windows"][role]["hwnd"] == original["windows"][role]["hwnd"] for role in ("main", "modal") for s in (closed, reopened)),
            "missing original-close-reopen continuity in fixture evidence")
    lookup = lambda c: c.name == "ui_find_element" and c.arguments == {"automation_id": MARKER_ID}
    stale = [c for c in calls if lookup(c) and c.request["id"] == stale_id]
    fresh = [c for c in calls if lookup(c) and c.request["id"] > reopen_id]
    switches = [c for c in calls if c.name == "ui_switch_window" and c.arguments == {"name": TITLES["popup"]}]
    require(len(stale) == len(fresh) == 1 and len(switches) == 2
            and switches[0].request["id"] < stale_id and switches[1].request["id"] == reopen_id,
            "stale lookup or fresh selection is not bound to the fixture's popup generation")
    require(all(switch_facts(c).get("title") == TITLES["popup"] for c in switches)
            and (stale[0].error is not None or find_facts(stale[0]).get("found") is False)
            and find_facts(fresh[0]).get("name") == reopened["windows"]["popup"]["marker"],
            "wrong stale refusal or reopened popup marker")
    return reopened


def _ground_candidate(key, capture, events):
    calls = sorted((_captured_call(pair) for pair in capture["calls"]), key=lambda call: call.request["id"])
    if key == "AC-028-1":
        trees = [tree_facts(call.body)["roots"] for call in calls if call.name == "ui_get_window_tree"]
        require(len(trees) == 2, "missing candidate modal or popup tree")
        for roots, roles in zip(trees, (("main", "modal"), ("main", "modal", "popup")), strict=True):
            wanted = {TITLES[role]: [MARKERS[role]] for role in roles}
            require(len(roots) == len(roles) and {root["title"]: [m["name"] for m in root["markers"]] for root in roots} == wanted,
                    "a candidate tree lost a root or included another window's marker")
        selected = None
        reads = []
        scoped = {}
        for call in calls:
            if call.name == "ui_switch_window":
                selected = switch_facts(call).get("title")
            elif call.name == "ui_find_element" and call.arguments == {"automation_id": MARKER_ID}:
                reads.append({"window": selected, "name": find_facts(call).get("name")})
            elif call.name == "ui_query" and call.arguments == {"automation_id": MARKER_ID, "fields": ["text"]}:
                texts = query_facts(call).get("texts")
                require(isinstance(texts, list) and len(texts) == 1, "expected one selected-window query record")
                scoped.setdefault(selected, {})["query"] = texts[0]
            elif call.name == "ui_wait_for" and call.arguments == {"automation_id": MARKER_ID}:
                wait = wait_facts(call)
                require(wait.get("elementFound") is True, "wait returned no selected element")
                scoped.setdefault(selected, {})["wait"] = wait.get("elementName")
        wanted = {TITLES[r]: {"query": MARKERS[r], "wait": MARKERS[r]} for r in ("modal", "popup")}
        check_equal(scoped, wanted, "wire query/wait results from the selected roots")
        check_equal({r: scoped[TITLES[r]] for r in ("modal", "popup")}, capture["facts"]["selectedReads"], "selected read facts")
        check_equal(reads, capture["facts"]["reads"], "actual selected windows and marker reads")
    else:
        _ground_popup_lifecycle(calls, events)


def _ground_case(key, framework, side, capture, index, output):
    cell = capture["cell"]
    calls = sorted((_captured_call(p) for p in capture["calls"]), key=lambda c: c.request["id"])
    fixtures = _witnesses(output, framework, side, cell, "fixture")
    if cell != "fallback":
        if side == "reference" and capture["facts"].get("refusal"):
            _, popup = _event(fixtures, "post-enter", ("main", "modal", "popup"))
            validate_scoped_post(popup)
            _ground_reference(key, capture, index, popup)
        else:
            _ground_candidate(key, capture, fixtures)
    else:
        from .native_window_fallback_consumer import single_tree_facts, find_facts as fallback_find
        _, modal = _event(fixtures, "open-modal", ("main", "modal"))
        if key == "AC-028-1":
            trees = [single_tree_facts(c) for c in calls if c.name == "ui_get_window_tree"]
            require(len(trees) == 3, "missing fallback main, bounded or modal tree")
            role = next((r for r, w in modal["windows"].items() if w["title"] == trees[-1]["rootName"]), None)
            require(role and all(m["name"] in modal["markers"].values() for m in trees[-1]["markers"]), "wrong fallback root")
            marker = [fallback_find(c).get("name") for c in calls if c.name == "ui_find_element" and c.arguments == {"automation_id": MARKER_ID, "name": MARKERS[role]}]
            require(marker == [MARKERS[role]] and capture["facts"].get("secondMarker") == marker[0], "incorrect scoped fallback marker")
        else:
            marks = [e for e in fixtures if e.get("label") == "main"]
            require(len(marks) == 2, "missing initial and post-close fallback root")
            closed = state(marks[-1]["observation"], required=("main",))
            stale_id = marks[-1].get("nextRequest")
            require(type(stale_id) is int and closed["closed"].get("modal") == modal["windows"]["modal"]["hwnd"]
                    and (closed["pid"], closed["started"]) == (modal["pid"], modal["started"]) and closed["seq"] > modal["seq"],
                    "missing fallback modal closure")
            stale = [c for c in calls if c.name == "ui_find_element" and c.arguments == {"name": MARKERS["modal"]} and c.request["id"] == stale_id]
            survivor = [c for c in calls if c.name == "ui_find_element" and c.arguments == {"name": MARKERS["main"]} and c.request["id"] > stale_id]
            require(len(stale) == len(survivor) == 1 and fallback_find(stale[0]).get("refused") is True
                    and fallback_find(survivor[0]).get("name") == MARKERS["main"], "missing stale or surviving fallback read")
    if key == "AC-028-2":
        _, target = _event(fixtures, "open-modal", ("main", "modal"))
        _ground_foreign(calls, _witnesses(output, framework, side, cell, "decoy"), target, cell == "fallback")


# ── profile grounding ───────────────────────────────────────────────────────────


#: Selector arguments the five tools accept; a recorded selector may only name these.
_SELECTOR_KEYS = ("automation_id", "control_type", "name", "root_id", "xpath")

#: Facts a consumer records from its own fixture observation or a separately asserted
#: cutoff rather than from the tool response. They stay in the saved evidence but cannot
#: be re-derived from one wire body; every other recorded fact must be reproduced by the
#: response that was actually received for that profile.
_PROFILE_EXTRAS = {
    ("fallback", "tool:ui_get_window_tree"): {"liveWindows"},
    ("primary", "tool:ui_get_window_tree/max_depth"): {"omitted"},
    ("primary", "tool:ui_get_window_tree/max_children"): {"omitted"},
    ("primary", "tool:ui_query/max_results"): {"omitted"},

}


def _named(calls, name):
    return [c for c in calls if c.name == name]


def _one(matches, key):
    require(len(matches) == 1, f"ambiguous raw call for {key}: {len(matches)}")
    return matches[0]


def _response(tool, call, alternate):
    """Recompute one tool's normalised facts from the response actually received."""
    if tool == "ui_find_element":
        return alternate_find_facts(call) if alternate else find_facts(call)
    if tool == "ui_query":
        return alternate_query_facts(call) if alternate else query_facts(call)
    if tool == "ui_switch_window":
        return alternate_switch_facts(call) if alternate else switch_facts(call)
    if tool == "ui_wait_for":
        return alternate_wait_facts(call) if alternate else wait_facts(call)
    return single_tree_facts(call) if alternate else tree_facts(call.body)


#: Argument names another profile owns; a call carrying one belongs to that profile.
_OWNED = (*_SELECTOR_KEYS, "max_results", "timeout")


def _pick(calls, key, parameter=None):
    """The single call that produced a parameter profile.

    A call carrying a different profile's argument belongs to that profile: the bare
    ``automation_id`` profile is the call with no other selector, and ``control_type``
    is not the bounded or timed probe. When no call is that clean, the call is taken
    from the remaining ones, which still has to be unique.
    """
    pool = [c for c in calls if parameter is None or parameter in c.arguments]
    others = [name for name in _OWNED if name != parameter]
    clean = [c for c in pool if not any(name in c.arguments for name in others)]
    if clean:
        pool = clean
    return _one(pool, key)


def _selector(parameter, call):
    return {"selector": {parameter: call.arguments[parameter]}}


def _grid_calls(calls):
    return [
        c for c in calls
        if c.arguments.get("automation_id") in (SELECTED_GRID_ID, EMPTY_GRID_ID)
        or c.arguments.get("control_type") == GRID_TYPE
    ]


def _grounded_find(key, calls, alternate):
    parameter = key.partition("/")[2]
    tool = "ui_find_element"
    if not parameter:
        return _response(tool, calls[0], alternate), calls[0]
    if alternate and parameter == "root_id":
        root_only = _one([c for c in calls if set(c.arguments) == {"root_id"}], f"{key}: the root-only probe")
        scoped = _one([c for c in calls if "automation_id" in c.arguments], f"{key}: the scoped probe")
        return ({"selector": {"root_id": root_only.arguments["root_id"]},
                 "root_only": _response(tool, root_only, alternate),
                 "with_automation_id": _response(tool, scoped, alternate)}, root_only)
    target = _pick(calls, f"{key}: {parameter}", parameter)
    return {**_selector(parameter, target), **_response(tool, target, alternate)}, target


def _grounded_tree(key, calls, alternate):
    parameter = key.partition("/")[2]
    tool = "ui_get_window_tree"
    if not parameter:
        default = _one([c for c in calls if not c.arguments], f"{key}: the default tree")
        return {"explicit": False, **_response(tool, default, alternate)}, default
    target = _pick(calls, f"{key}: {parameter}", parameter)
    explicit = target.arguments[parameter]
    if alternate:
        facts = single_tree_facts(target)
        if parameter == "max_depth":
            return ({"explicit": explicit, "measured": facts["depth"],
                     "rootName": facts["rootName"], "markers": facts["markers"]}, target)
        return ({"explicit": explicit, "rootName": facts["rootName"],
                 "markers": facts["markers"]}, target)
    facts = tree_facts(target.body)
    measured = depth(target.body["windows"][0])
    if parameter == "max_depth":
        return {"explicit": explicit, "measured": measured, "roots": facts["roots"]}, target
    default = _one([c for c in calls if not c.arguments], f"{key}: the default tree")
    page_root, = target.body["windows"]
    full_root, = default.body["windows"]
    page, full = page_root["children"], full_root["children"]
    def identity(node):
        return node.get("automationId"), node.get("controlType"), node.get("name")
    require(explicit == 1 and identity(full_root) == identity(page_root)
            and len(full) > explicit and not any(c.get("truncated") for c in full)
            and len(page) == explicit + 1 and identity(page[0]) == identity(full[0])
            and page[-1] == {"truncated": True, "total": len(full)},
            f"{key}: the page did not match the full tree")
    return ({"explicit": explicit, "returnedChildren": len(page) - 1,
             "totalChildren": page[-1]["total"], "roots": facts["roots"]}, target)


def _grounded_query(key, calls, alternate):
    parameter = key.partition("/")[2]
    tool = "ui_query"
    if not parameter:
        return _response(tool, calls[0], alternate), calls[0]
    if parameter == "fields":
        grid = _grid_calls(calls)
        target = _pick([c for c in calls if c not in grid], f"{key}: the marker projection",
                       "fields")
        grounded = {"requested": target.arguments["fields"], **_response(tool, target, alternate)}
        if alternate:
            blocked = _one(grid, f"{key}: the fallback DataGrid refusal")
            require(blocked.arguments == {"control_type": GRID_TYPE, "fields": ["selection"]}, "wrong fallback DataGrid request")
            grounded["grid"] = {"selector": {"control_type": GRID_TYPE}, **_response(tool, blocked, True)}
        elif grid:
            raw = {}
            for c in grid:
                identity = c.arguments.get("automation_id")
                require(identity in (SELECTED_GRID_ID, EMPTY_GRID_ID) and identity not in raw and
                        c.arguments == {"fields": ["selection"], "control_type": GRID_TYPE, "automation_id": identity}, "wrong grid probe")
                raw[identity] = grid_selection_facts(c, identity)
            require(set(raw) == {SELECTED_GRID_ID, EMPTY_GRID_ID}, "missing selected or empty WPF grid reply")
            grounded["grid"] = selected_grid_pair(raw[SELECTED_GRID_ID], raw[EMPTY_GRID_ID])
        return grounded, target
    if parameter == "max_results":
        limited = [c for c in calls if "max_results" in c.arguments]
        require(limited, f"{key}: no call exercised max_results")
        if alternate:
            requested = {str(c.arguments["max_results"]): _response(tool, c, alternate) for c in limited}
            require(len(requested) == len(limited), f"{key}: duplicate max_results probe")
            return {"requestedLimits": requested}, limited[0]
        bounded = _one([c for c in limited if c.arguments["max_results"] == 1], f"{key}: the bounded projection")
        wide = _one([c for c in limited if c.arguments["max_results"] == 2**31], f"{key}: the out-of-range probe")
        require(wide.error == WIDE_PAGE_ERROR, f"{key}: the released conversion error was not observed")
        return ({"explicit": 1, "outOfRange": _response(tool, wide, alternate),
                 **_response(tool, bounded, alternate)}, bounded)
    target = _pick(calls, f"{key}: {parameter}", parameter)
    return {**_selector(parameter, target), **_response(tool, target, alternate)}, target


def _grounded_switch(key, calls, alternate):
    parameter = key.partition("/")[2]
    tool = "ui_switch_window"
    if not parameter:
        pool = [c for c in calls if not c.arguments] or calls
        target = _one(pool, key)
        facts = _response(tool, target, alternate)
        return (facts if alternate else {"explicit": True, **facts}), target
    if parameter == "automation_id" and not alternate:
        selected = _one(
            [c for c in calls if "automation_id" in c.arguments
             and c.arguments["automation_id"] != ABSENT_WINDOW],
            f"{key}: the selected window",
        )
        absent = _one(
            [c for c in calls if c.arguments.get("automation_id") == ABSENT_WINDOW],
            f"{key}: the absent window",
        )
        return ({"selected": _response(tool, selected, alternate),
                 "absent_refused": absent.error is not None}, selected)
    target = _pick(calls, f"{key}: {parameter}", parameter)
    return {**_selector(parameter, target), **_response(tool, target, alternate)}, target


def _grounded_wait(key, calls, alternate):
    parameter = key.partition("/")[2]
    tool = "ui_wait_for"
    if not parameter:
        return _response(tool, calls[0], alternate), calls[0]
    if parameter == "timeout":
        default = _one(
            [c for c in calls if c.arguments == {"automation_id": MARKER_ID}],
            f"{key}: the default wait",
        )
        grounded = {"default": _response(tool, default, alternate)}
        if alternate:
            low = _one([c for c in calls if c.arguments.get("timeout") == 0.01], f"{key}: the lower clamp")
            miss = _one([c for c in calls if c.arguments.get("timeout") == 2.0], f"{key}: the in-range miss")
            grounded["lower_clamp"] = {"requested": low.arguments["timeout"],
                                       "clamped": clamped(low.arguments["timeout"]),
                                       **_response(tool, low, alternate)}
            grounded["in_range"] = {"requested": miss.arguments["timeout"],
                                    "clamped": clamped(miss.arguments["timeout"]),
                                    **_response(tool, miss, alternate)}
        else:
            miss = _one([c for c in calls if c.arguments.get("automation_id") == ABSENT_ID],
                        f"{key}: the bounded miss")
            require(miss.arguments.get("timeout") == 0.5, f"{key}: the miss was not bounded")
            invalid = _one([c for c in calls if c.arguments.get("xpath") == "//["], f"{key}: the clamp")
            bound = WAIT_BOUND.search(invalid.error or "")
            require(bound is not None, f"{key}: the call did not report a clamped deadline")
            grounded["miss"] = _response(tool, miss, alternate)
            grounded["minimum_timeout"] = float(bound.group(1))
        return grounded, default
    if alternate and parameter == "control_type":
        calls = [c for c in calls if "timeout" not in c.arguments]
    target = _pick(calls, f"{key}: {parameter}", parameter)
    return {**_selector(parameter, target), **_response(tool, target, alternate)}, target


_GROUNDING = {
    "ui_find_element": _grounded_find,
    "ui_get_window_tree": _grounded_tree,
    "ui_query": _grounded_query,
    "ui_switch_window": _grounded_switch,
    "ui_wait_for": _grounded_wait,
}


def _profile_grounding(key, pairs, cell):
    """Recompute a profile's facts, and the call that produced them, from the raw pairs.

    The pairing cell decides which payload shape to expect: the bridge-less fallback cell
    answers the released alternate payload, every other cell the primary one.
    """
    kind = "fallback" if cell == "fallback" else "primary"
    tool = key.removeprefix("tool:").partition("/")[0]
    calls = _named([_captured_call(pair) for pair in pairs], tool)
    require(calls, f"no {tool} call was recorded for {key}")
    grounded, source = _GROUNDING[tool](key, calls, kind == "fallback")
    return grounded, source, _PROFILE_EXTRAS.get((kind, key), set())


def _ground_profile(side, key, pairs, capture):
    """Bind a stored profile to the bodies that produced it, not to its own summary.

    Each derived fact must equal what the recorded response says, every recorded selector
    key must be one the request really carried, and no fact outside :data:`_PROFILE_EXTRAS`
    may appear. Editing a stored ``facts`` value, or copying another profile's summary,
    therefore fails here even when the exchanged frames were left untouched.
    """
    require("cell" in capture, f"{side} {key}: the capture has no pairing cell")
    grounded, source, extras = _profile_grounding(key, pairs, capture["cell"])
    stored = capture["facts"]
    normalized = normalize(grounded)
    missing = sorted(set(grounded) - set(stored))
    require(not missing, f"{side} {key}: the raw call did not ground {missing}")
    for fact, value in grounded.items():
        if fact == "selector":
            _ground_selector(side, key, stored.get(fact), value, source)
            continue
        # The recorder stores normalized facts, so the re-derivation must be normalized too:
        # volatile identities stay recorded but are compared for relation, not value.
        check_equal(
            stored[fact],
            normalized[fact],
            f"{side} {key}: the recorded {fact} is not the observed answer",
        )
    ungrounded = sorted(set(stored) - set(grounded) - extras)
    require(not ungrounded, f"{side} {key}: facts the observed call does not support: {ungrounded}")


def _ground_selector(side, key, stored, minimal, source):
    require(isinstance(stored, dict) and stored, f"{side} {key}: no recorded selector")
    unknown = sorted(set(stored) - set(_SELECTOR_KEYS))
    require(not unknown, f"{side} {key}: unknown selector {unknown}")
    require(
        set(minimal) <= set(stored),
        f"{side} {key}: the recorded selector {stored} does not name the exercised "
        f"{sorted(minimal)}",
    )
    for name, value in stored.items():
        require(
            source.arguments.get(name) == value,
            f"{side} {key}: the request carried {name}={source.arguments.get(name)!r}, "
            f"not the recorded {value!r}",
        )


def _paired_calls(key, framework, requests, reference, actual, wire, output):
    require(
        isinstance(reference.get("facts"), dict) and reference["facts"],
        f"no observed facts for {key}",
    )
    cell = (reference.get("cell"), actual.get("cell"))
    retained = key in CASE_DELTA and bool(reference["facts"].get("refusal"))
    if retained:
        require(
            cell in DELTA_CELLS,
            f"observed facts for {key}: the retained reference refusal may only be paired with "
            f"the primary or restored candidate, not {cell[0]}/{cell[1]}",
        )
    try:
        compare_facts(key, reference["facts"], actual["facts"])
    except ObservationError as exc:
        raise ValueError(str(exc)) from exc

    for side, capture in (("reference", reference), ("candidate", actual)):
        pairs = capture.get("calls")
        require(isinstance(pairs, list) and pairs, f"missing {side} calls for {key}")
        index = wire[framework, side, capture["cell"]]
        for pair in pairs:
            request = pair["request"]
            identity = request.get("id")
            require(
                request.get("method") == "tools/call" and type(identity) is int,
                f"invalid observed call for {key}",
            )
            check_equal(index.get(("sent", identity)), request, f"{side} wire request for {key}")
            check_equal(
                index.get(("received", identity)),
                pair["response"],
                f"{side} wire response for {key}",
            )

        if side == "candidate":
            check_equal(
                requests["calls"],
                [pair["request"] for pair in pairs],
                f"actual request list for {key}",
            )
        if key.startswith("tool:"):
            name, _, parameter = key.removeprefix("tool:").partition("/")
            require(
                any(
                    not parameter or parameter in args
                    for pair in pairs
                    for args in _tool_arguments(pair["request"], name)
                ),
                f"missing {side} profile call for {key}",
            )
            if key == "tool:ui_query/fields" and framework == "wpf" and capture["cell"] != "fallback":
                require("grid" in capture["facts"], "missing installed WPF selected-row projection")
            _ground_profile(side, key, pairs, capture)

    if key in CASES:
        for side, capture in (("reference", reference), ("candidate", actual)):
            _ground_case(key, framework, side, capture, wire[framework, side, capture["cell"]], output)


def verify_evidence(output: Path, stamp: dict):
    header = _header(stamp)
    keys = [*CASES, *profiles()]
    profile_index = load(output / "profiles.json")
    check_equal([row["id"] for row in profile_index["rows"]], profiles(), "discovery profile index")
    wire = _wire(output)
    rows = {}
    budget = 64 * 1024**2
    for key in keys:
        path = output / _locator(key)
        size = path.stat().st_size
        budget -= size
        require(0 < size <= 4 * 1024**2 and budget >= 0, f"trace size violation for {key}")
        trace = load(path)
        check_equal({k: trace[k] for k in header}, header, "window trace provenance")
        (record,) = trace["records"]
        require(
            record["id"] == key
            and isinstance(record["observed"], str)
            and record["observed"].strip(),
            f"wrong trace for {key}",
        )
        _check_requests(key, record["request"])
        for framework in FRAMEWORKS:
            arrays = [record[k][framework] for k in ("request", "reference", "actual")]
            require(
                all(
                    isinstance(a, list) and a and all(isinstance(v, dict) and v for v in a)
                    for a in arrays
                )
                and len({len(a) for a in arrays}) == 1,
                f"unpaired capture for {key} on {framework}",
            )
            _backend_pairs(framework, key, arrays[1], arrays[2])
            for request, reference, actual in zip(*arrays, strict=True):
                _paired_calls(key, framework, request, reference, actual, wire, output)
        rows[key] = _index_row(record)
    check_equal(
        profile_index,
        {**header, "rows": [rows[key] for key in profiles()]},
        "discovery profile index",
    )
    cleanup = load(output / "cleanup.json")
    check_equal({k: cleanup[k] for k in header}, header, "cleanup provenance")
    _cleanup(cleanup["peers"])
    expected = _summary(stamp, rows)
    check_equal(load(output / "summary.json"), expected, "discovery summary")
    return expected


def receipt(output: Path, stamp: dict, archive_sha256: str):
    require(stamp["card"] == CARD, "only the standalone discovery job can print its receipt")
    require(re.fullmatch(r"[a-f0-9]{64}", archive_sha256), "missing uploaded archive digest")
    result = {**verify_evidence(output, stamp), "archiveSha256": archive_sha256}
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))
