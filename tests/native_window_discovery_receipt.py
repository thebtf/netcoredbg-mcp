"""Store window-discovery observations so a fresh judge can replay each claimed profile."""

from __future__ import annotations

import json
import re
from pathlib import Path

from .native_replacement_verify import check_equal, encoded, frozen, load, require, save
from .native_window_discovery_consumer import (
    CASE_DELTA,
    DELTA_CELLS,
    MARKERS,
    TITLES,
    ObservationError,
    compare_facts,
    MARKER_ID,
    Call,
    find_facts,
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
    require(stamp["card"] == CARD and stamp["platform"] == "windows-x64", "wrong discovery cell")
    return {key: stamp[key] for key in ("card", "platform", "sourceSha", "packageSha256")}


def _locator(key):
    return "traces/" + key.replace(":", "-").replace("/", "-") + ".json"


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
        "artifact": f"{CARD}-windows-x64-{stamp['runId']}-{stamp['attempt']}",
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


def _popup_witness(output, framework):
    path = output / "raw" / f"{framework}-reference-fixture-witnesses.jsonl"
    with path.open(encoding="utf-8") as stream:
        events = [event["observation"] for line in stream if (event := json.loads(line))["label"] == "post-enter"]
    require(len(events) == 1, "missing or ambiguous reference popup witness")
    return state(events[0], required=("main", "modal", "popup"))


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


def _ground_candidate(key, capture):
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
        for call in calls:
            if call.name == "ui_switch_window":
                selected = switch_facts(call).get("title")
            elif call.name == "ui_find_element" and call.arguments == {"automation_id": MARKER_ID}:
                reads.append({"window": selected, "name": find_facts(call).get("name")})
        check_equal(reads, capture["facts"]["reads"], "actual selected windows and marker reads")
    else:
        popup = TITLES["popup"]
        switches = [call for call in calls if call.name == "ui_switch_window" and call.arguments == {"name": popup}]
        lookups = [call for call in calls if call.name == "ui_find_element" and call.arguments == {"automation_id": MARKER_ID}]
        require(len(switches) == len(lookups) == 2 and all(switch_facts(c).get("title") == popup for c in switches),
                "missing original or reopened popup selection")
        require(switches[0].request["id"] < lookups[0].request["id"] < switches[1].request["id"] < lookups[1].request["id"],
                "stale and fresh marker observations out of order")
        stale, fresh = map(find_facts, lookups)
        require(stale.get("refused") is True or stale.get("found") is False, "stale lookup resolved a live control")
        require(fresh.get("name") == MARKERS["popup"], "reopened popup marker was not observed")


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
    if retained:
        _ground_reference(key, reference, wire[framework, "reference", reference["cell"]], _popup_witness(output, framework))
        _ground_candidate(key, actual)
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


def verify_evidence(output: Path, stamp: dict):
    header = _header(stamp)
    keys = [*CASES, *profiles()]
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
            required = {("primary", "primary"), ("fallback", "fallback")}
            if framework == "wpf":
                required.add(("primary", "restored"))
            pairs = {
                (r.get("cell"), a.get("cell")) for r, a in zip(arrays[1], arrays[2], strict=True)
            }
            require(required <= pairs, f"missing backend observations for {framework}/{key}")
            for request, reference, actual in zip(*arrays, strict=True):
                _paired_calls(key, framework, request, reference, actual, wire, output)
        rows[key] = _index_row(record)
    check_equal(
        load(output / "profiles.json"),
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
    require(re.fullmatch(r"[a-f0-9]{64}", archive_sha256), "missing uploaded archive digest")
    result = {**verify_evidence(output, stamp), "archiveSha256": archive_sha256}
    print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps(result, separators=(",", ":")))
