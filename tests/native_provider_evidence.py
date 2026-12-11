"""Bind composed provider rows to the original MCP and independent decoy journals."""

import argparse
import json
import math
import re
import zipfile
from pathlib import Path

from .native_replacement_verify import load, require, sha256
from .native_window_discovery_consumer import Call, compare_facts, require_fresh_pair, state


def exact_json(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(exact_json(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(exact_json(a, b) for a, b in zip(left, right))
    return left == right


def stage_for(key):
    if key.startswith("selected-selectors/"):
        return "selected-selectors"
    if key.startswith("selectors/"):
        return "selectors/before-selector-reads", "selectors/after-selector-reads"
    if key.startswith("selector-precedence/"):
        return "selector-precedence/before-selector-reads", "selector-precedence/after-selector-reads"
    if key.startswith("edges/tool:"):
        return "pattern-edges"
    if key.startswith("provider-boundaries/") or key == "candidate-safety/unreadable-selector":
        return "provider-boundaries"
    if key.startswith("candidate-safety/tool:"):
        return "duplicate-actions"
    if key == "candidate-safety/idless-invoke":
        return "named"
    if key == "tool:ui_toggle/named-first":
        return "named-toggle"
    if key == "tool:ui_invoke/idless-name":
        return "fallback-idless"
    if key == "candidate-safety/fallback-idless-stale":
        return "fallback-idless-stale"
    if key == "candidate-safety/held-invoke":
        return "invoke-reply-loss"
    if key == "candidate-safety/hidden-root":
        return "hidden-root"
    if key in ("candidate-safety/foreign-invoke", "candidate-safety/wrong-root-invoke"):
        return "foreign-invoke"
    if key.startswith(("tool:ui_property", "tool:ui_read_text", "AC-030-")):
        return "reads"
    require(key.startswith("tool:") or key == "candidate-safety/stale-pin", f"unrecognized provider stage row {key}")
    return "patterns"


def original_tool_pairs(frames):
    pairs = {}
    for frame in frames:
        message = json.loads(frame["text"])
        ident = message.get("id")
        if frame["direction"] == "sent" and message.get("method") == "tools/call":
            require(type(ident) is int and ident not in pairs and message.get("jsonrpc") == "2.0",
                    "invalid or duplicate staged tool request")
            pairs[ident] = {"request": message}
        if frame["direction"] == "received" and type(ident) is int and ident in pairs:
            require("response" not in pairs[ident] and "method" not in message and message.get("jsonrpc") == "2.0"
                    and (("error" in message) != ("result" in message)), "invalid or duplicate staged tool reply")
            pairs[ident]["response"] = message
    require(pairs and all("response" in pair for pair in pairs.values()), "incomplete staged tool exchange")
    return pairs


def require_single_lifetime(originals, origins):
    controls = {}
    for ident, pair in originals.items():
        params = pair["request"].get("params", {})
        tool = params.get("name")
        if tool not in ("start_debug", "stop_debug"):
            continue
        require(tool not in controls, f"multiple {tool} calls in one provider cell")
        reply = Call(tool, params.get("arguments", {}), pair["request"], pair["response"])
        require(not reply.error and reply.body.get("success") is True
                and (tool != "stop_debug" or reply.envelope.get("state") == "idle"),
                f"provider lifetime {tool} failed")
        controls[tool] = ident
    require(set(controls) == {"start_debug", "stop_debug"}, "expected one launched and stopped target")
    start, stop = controls["start_debug"], controls["stop_debug"]
    require(origins and all(start < row["firstRequest"] < row["nextStageRequest"] <= stop for row in origins.values()),
            "provider stages were not bracketed by the same launch and stop")
    return controls


def retired_read_cases():
    from .native_pattern_actions_consumer import LIST
    from .native_provider_reads_consumer import TEXT_AUTOMATION_ID

    return {"ui_read_text": {"automation_id": TEXT_AUTOMATION_ID},
            "ui_get_selected_item": {"automation_id": LIST}}


def retired_read_facts(originals):
    from .native_provider_reads_consumer import require_envelope

    stops = [ident for ident, pair in originals.items() if pair["request"]["params"]["name"] == "stop_debug"]
    require(len(stops) == 1, "expected exactly one provider stop")
    stop = originals[stops[0]]
    ack = Call("stop_debug", {}, stop["request"], stop["response"])
    require(not ack.error and ack.envelope.get("state") == "idle" and ack.body.get("success") is True,
            "provider stop was not acknowledged")
    cases = retired_read_cases()
    expected = iter(cases.items())
    actual = {}
    for ident, pair in sorted(originals.items()):
        if ident <= stops[0]:
            continue
        name, arguments = next(expected, (None, None))
        params = pair["request"]["params"]
        require(params == {"name": name, "arguments": arguments}, "unexpected call after provider stop")
        answer = Call(name, arguments, pair["request"], pair["response"])
        error = "No debug session is active. Start debugging first."
        require(answer.error == error and "data" not in answer.envelope, "retired UI target answered a read")
        require_envelope(answer, "idle", error=error)
        actual[name] = pair
    require(actual.keys() == cases.keys(), "both retired provider reads were not observed")
    return actual


def bind_stage_rows(rows, originals, decoy_journal, bound, *, fixture_journal=()):
    """Use each wire occurrence only in the stage it actually reached."""
    marks = {}
    for mark in decoy_journal:
        label = mark["label"]
        require(label not in marks, f"duplicate decoy sample {label}")
        marks[label] = mark

    def bounds(stage):
        left, right = ("before-" + stage, "after-" + stage) if isinstance(stage, str) else stage
        require(left in marks and right in marks, f"missing receiver bracket: {left} / {right}")
        before, after = marks[left], marks[right]
        start, end = before["nextRequest"], after["nextRequest"]
        require(type(start) is int and type(end) is int and 0 < start < end, f"invalid request bracket: {left} / {right}")
        first, last = before["observation"], after["observation"]
        require_fresh_pair((first["seq"], first), (last["seq"], last), bound)
        return start, end

    received = {}
    for mark in fixture_journal:
        name = mark["label"]
        if name.startswith(("selectors/", "selector-precedence/")):
            require(name not in received, f"duplicate concrete selector sample: {name}")
            received[name] = mark

    brackets = {}
    origins = {}
    require(rows, "no staged observations")
    for key, row in rows.items():
        stage = stage_for(key)
        if stage not in brackets:
            brackets[stage] = bounds(stage)
        start, end = brackets[stage]
        ids = []
        for pair in row["calls"]:
            ident = pair["request"].get("id")
            require(type(ident) is int and start <= ident < end and (not ids or ids[-1] < ident)
                    and exact_json(originals.get(ident), pair),
                    f"{key}: request or reply is not the original occurrence from its stage")
            ids.append(ident)
        require(ids, f"{key}: missing installed call")
        group, _, tail = key.partition("/tool:")
        if group in ("selectors", "selector-precedence") and "/" in tail:
            mark = received.get(group + "/" + tail)
            require(len(ids) == 1 and mark is not None and mark["nextRequest"] == ids[0] + 1,
                    f"{key}: request does not match the concrete receiver sample")
            witness = state(mark["observation"], required=("main",))
            require(all(witness[field] == bound[field] for field in ("pid", "started", "windows", "input")),
                    f"{key}: wrong receiver for the selector case")
        origins[key] = {"requestIds": ids, "firstRequest": start, "nextStageRequest": end}
    return origins


def selection_controls(journal, request_id, *, winforms_major=None):
    samples, bound = journal
    controls, sequences = [], []
    for next_id in (request_id, request_id + 1):
        matched = [sample["observation"] for sample in samples
                   if sample["nextRequest"] == next_id and (sample["label"] == "pattern-sample"
                       or (winforms_major == 10 and sample["label"].startswith("selection-")))]
        require(matched, "missing selection receiver sample")
        control = matched[0]["patternControls"]
        seqs = []
        for snapshot in matched:
            observed = state(snapshot, required=("main",))
            require(all(observed[key] == bound[key] for key in ("pid", "started", "windows", "input")),
                    "selection receiver is not the bound fixture")
            require(snapshot["patternControls"] == control, "selection changed between samples with no request")
            if winforms_major is not None:
                require(snapshot.get("winFormsAssemblyMajor") == winforms_major
                        and snapshot.get("nativeListSelection") == control["selected"],
                        "WinForms runtime or managed/native selection disagrees")
            seqs.append(snapshot["seq"])
        require(all(left < right for left, right in zip(seqs, seqs[1:])), "selection samples were repeated or reordered")
        controls.append(control)
        sequences.append((seqs[0], seqs[-1]))
    require(sequences[0][-1] < sequences[1][0], "selection receiver samples did not advance")
    return controls


def invalid_selection_correction(reference, candidate, journals):
    from .native_pattern_actions_consumer import LIST, require_receiver
    from .native_provider_reads_consumer import require_envelope

    args = {"automation_id": LIST, "indices": [0, 99]}
    error = ("FlaUI bridge error: Internal error: Specified argument was out of the range of valid values. "
             "(Parameter 'Index 99 out of range (0..2)')")
    retained = []
    for side, row, selected in (("reference", reference, [0]), ("candidate", candidate, [0, 1, 2])):
        cases = row["facts"]["cases"]
        require(len(cases) == len(row["calls"]) == 3 and cases[-1] == {"error": error, "selected": selected},
                f"{side}: wrong invalid selection observation")
        pair = row["calls"][-1]
        name = "ui_select_items"
        require(pair["request"]["params"] == {"name": name, "arguments": args}, "wrong invalid selection request")
        answer = Call(name, args, pair["request"], pair["response"])
        require_envelope(answer, "running", error=error)
        require("data" not in answer.envelope, "invalid selection returned data")
        ident = pair["request"]["id"]
        before, after = selection_controls(journals[side], ident)
        require(before["selected"] == [0, 1, 2],
                "invalid selection did not reach the original preselected receiver")
        require_receiver(before, after, "selected", "selectionChangedCount", selected)
        retained.append(ident)
    require(reference["facts"]["cases"][:-1] == candidate["facts"]["cases"][:-1],
            "the valid selection cases must also match")
    return {"kind": "released-invalid-selection-changed-rows", "referenceRequestId": retained[0],
            "candidateRequestId": retained[1]}


def fallback_selection_boundary(reference, candidate, journals):
    from .native_pattern_actions_consumer import FALLBACK_SELECTION_ERROR, LIST, NATIVE_SELECTION_ERROR
    from .native_provider_reads_consumer import require_envelope

    batches = (([], "replace"), ([], "add"), ([0], None), ([2], "add"), ([1], "replace"))
    locators = {}
    for side, row, refusal in (("reference", reference, FALLBACK_SELECTION_ERROR),
                               ("candidate", candidate, NATIVE_SELECTION_ERROR)):
        observed = row["facts"]["observations"]
        require(len(observed) == len(row["calls"]) == len(batches), "incomplete optional selection trials")
        ids = []
        for ((indices, mode), pair, facts) in zip(batches, row["calls"], observed, strict=True):
            args = {"automation_id": LIST, "indices": indices}
            if mode is not None:
                args["mode"] = mode
            name = "ui_select_items"
            require(pair["request"]["params"] == {"name": name, "arguments": args}, "wrong optional selection request")
            answer = Call(name, args, pair["request"], pair["response"])
            if indices:
                require_envelope(answer, "running", error=refusal)
                require("data" not in answer.envelope, "a refused selection returned data")
                expected = {"error": refusal}
            else:
                require_envelope(answer, "running")
                expected = {"indices": [], "mode": mode, "method": "pattern", "selected": 0}
                require(answer.body == expected, "wrong empty selection reply")
            ident = pair["request"]["id"]
            before, after = selection_controls(journals[side], ident)
            require(before == after and after["selected"] == [2]
                    and facts == {"receiver": [2], "reply": expected}, "optional list or sibling changed")
            ids.append(ident)
        locators[side] = ids
    return {"kind": "optional-nonempty-selection-refused-without-effect", "requestIds": locators}


def avalonia_scoped_invoke_correction(reference, candidate, journals):
    from .native_pattern_actions_consumer import FALLBACK_SCOPED_INVOKE_TIMEOUT, invoke_observation
    from .native_pywinauto_invoke_witness import SELECTORS

    plan = [{"name": "ui_invoke", "arguments": args} for args in
            (*SELECTORS, {"xpath": "//*[@AutomationId='PatternInvoke']"})]
    scope_index = 2
    locators = {}
    for side, row in (("reference", reference), ("candidate", candidate)):
        calls, observations = row["calls"], row["facts"]["observations"]
        params = [pair["request"]["params"] for pair in calls]
        require(len(observations) == len(plan) and exact_json(params, plan),
                "wrong fallback Avalonia Invoke trials")
        ids = [pair["request"]["id"] for pair in calls]
        require(ids == list(range(ids[0], ids[0] + len(plan))),
                "fallback Avalonia Invoke trials were not consecutive")
        ident = ids[scope_index]
        answer = released_provider_call(calls[scope_index])
        before, after = selection_controls(journals[side], ident)
        reference_side = side == "reference"
        actual = invoke_observation(answer, before, after, fallback=True,
                                    pinned_fallback=reference_side)
        expected = {
            "selector": SELECTORS[scope_index],
            "error": FALLBACK_SCOPED_INVOKE_TIMEOUT if reference_side else None,
            "method": None if reference_side else "InvokePattern",
            "receiverDelta": 0 if reference_side else 1,
        }
        require(exact_json(actual, expected) and exact_json(observations[scope_index], expected),
                f"{side}: wrong fallback Avalonia scoped Invoke disposition")
        locators[side + "RequestId"] = ident
    left, right = (row["facts"]["observations"] for row in (reference, candidate))
    require(all(exact_json(a, b) for i, (a, b) in enumerate(zip(left, right, strict=True))
                if i != scope_index),
            "another fallback Avalonia Invoke observation differs")
    return {"kind": "released-avalonia-scoped-invoke-timed-out-before-effect", **locators}


def avalonia_selected_row_correction(key, reference, candidate, journals):
    from .native_pattern_actions_consumer import LIST, selected_row_observation
    from .native_provider_reads_consumer import require_envelope, selected_xpath_cases

    xpath_case = key == "selected-selectors/xpath"
    args = dict(selected_xpath_cases(True))["xpath"] if xpath_case else {"automation_id": LIST, "root_id": "PatternGroup"}
    locators = {}
    for side, row in (("reference", reference), ("candidate", candidate)):
        facts = [row["facts"]] if xpath_case else row["facts"]["observations"]
        require(len(facts) == len(row["calls"]) == (1 if xpath_case else 4), "wrong Avalonia selection readback count")
        ids = []
        for pair, sample in zip(row["calls"], facts, strict=True):
            name = "ui_get_selected_item"
            require(pair["request"]["params"] == {"name": name, "arguments": args}, "wrong Avalonia selected-list request")
            ident = pair["request"]["id"]
            answer = Call(name, args, pair["request"], pair["response"])
            require_envelope(answer, "running")
            expected = selected_row_observation(answer.body, [2], True, "avalonia", side)
            require(sample == expected and expected["falseEmpty"] is (side == "reference"),
                    "the reference false-empty or the actual row was not observed")
            if not xpath_case:
                before, after = selection_controls(journals[side], ident)
                require(before == after and after["selected"] == [2], "the selected-row read changed its receiver")
            ids.append(ident)
        locators[side] = ids
    return {"kind": "optional-avalonia-false-empty-corrected", "requestIds": locators}


def winforms8_selection_boundary(key, reference, candidate, journals):
    from .native_pattern_actions_consumer import LIST, primary_selection_observation, selected_row_observation
    from .native_provider_reads_consumer import require_envelope

    edges = key.startswith("edges/")
    readback = key == "tool:ui_get_selected_item"
    paths = {"reference": [[2], [0, 2], [0, 2], [0, 1, 2]], "candidate": [[2]] * 4}
    if readback:
        name = "ui_get_selected_item"
        arguments = [{"automation_id": LIST, "root_id": "PatternGroup"}] * 4
    else:
        name = "ui_select_items"
        if edges:
            batches = (([0, 2], "RePlAcE"), ([2, 1, 1], "ADD"), ([0, 99], None))
            paths = {"reference": [[0, 1, 2]] * 4, "candidate": [[2], [0, 2], [0, 1, 2], [0, 1, 2]]}
        else:
            batches = (([0], None), ([2], "add"), ([1], "replace"))
        arguments = [{"automation_id": LIST, "indices": indices, **({"mode": mode} if mode else {})}
                     for indices, mode in batches]
    locators = {}
    for side, row in (("reference", reference), ("candidate", candidate)):
        facts = row["facts"]["cases" if edges else "observations"]
        require(len(row["calls"]) == len(facts) == len(arguments), "wrong WinForms selection case count")
        path = paths[side]
        ids = []
        for i, (args, pair, sample) in enumerate(zip(arguments, row["calls"], facts, strict=True)):
            require(pair["request"]["params"] == {"name": name, "arguments": args}, "wrong WinForms selection request")
            ident = pair["request"]["id"]
            answer = Call(name, args, pair["request"], pair["response"])
            before, after = selection_controls(journals[side], ident, winforms_major=8)
            require(before["selected"] == path[i] and after["selected"] == path[i if readback else i + 1],
                    "WinForms receiver did not enter the observed selection state")
            if readback:
                require_envelope(answer, "running")
                require(before == after, "WinForms selected-row read changed a control")
                expected = selected_row_observation(answer.body, before["selected"], False, "winforms", side)
            elif edges and i == 2:
                error = ("FlaUI bridge error: Internal error: Specified argument was out of the range of valid values. "
                         "(Parameter 'Index 99 out of range (0..2)')")
                require_envelope(answer, "running", error=error)
                require(before == after and "data" not in answer.envelope, "WinForms invalid batch changed a control")
                expected = {"error": error, "selected": after["selected"]}
            else:
                expected = primary_selection_observation(answer, before, after, args["indices"],
                                                         args.get("mode", "replace").lower(), side, legacy_winforms=True)
                error = expected["reply"].get("error")
                require_envelope(answer, "running", error=error)
                require(not error or "data" not in answer.envelope, "a refused WinForms selection returned data")
                if not edges:
                    expected["receiver"] = expected.pop("selected")
            require(expected == sample, "WinForms selection facts differ from the wire or receiver")
            ids.append(ident)
        locators[side] = ids
    return {"kind": "winforms8-selection-limited-to-provider-effects", "requestIds": locators}


def require_receiver_cleanup(processes, fixture, decoy, decoy_samples):
    from .native_window_read_pair import drained

    require(drained(processes), "fixture or decoy did not exit naturally")
    fixture_pid, decoy_pid = fixture["pid"], decoy["pid"]
    decoy_birth = str(decoy["processStartTicks"])
    require(fixture_pid != decoy_pid and fixture_pid != processes["peer"]["pid"]
            and decoy_pid == processes["decoy"]["pid"] and decoy_samples
            and all(sample["observation"]["pid"] == decoy_pid
                    and str(sample["observation"]["processStartTicks"]) == decoy_birth for sample in decoy_samples),
            "cleanup is not for the original fixture and decoy")
    unix_epoch_ticks, ticks_per_second = 621355968000000000, 10_000_000
    for owner, pid, started in (("peer", fixture_pid, fixture["started"]), ("decoy", decoy_pid, decoy_birth)):
        rows = [row for row in processes[owner]["inventory"] if row["pid"] == pid]
        require(len(rows) == 1, f"{owner}: no unique receiver in cleanup inventory")
        birth = rows[0]["birth"]
        require(isinstance(birth, (int, float)) and math.isfinite(birth) and birth > 0 and started.isdecimal(),
                f"{owner}: invalid observed process birth")
        difference = abs(round(birth * ticks_per_second) - (int(started) - unix_epoch_ticks))
        require(difference <= math.ceil(2 * math.ulp(birth) * ticks_per_second), f"{owner}: different receiver lifetime exited")


def replay_winforms10_replacement(output):
    from .native_pattern_actions_consumer import LIST, primary_selection_observation
    from .native_provider_reads_consumer import require_envelope

    common = (([0], None), ([2], "add"), ([2, 0, 2], "RePlAcE"), ([1], "replace"))
    paths = {"reference": [[2], [0, 2], [0, 2], [0, 2], [0, 1, 2], [0, 1, 2]],
             "candidate": [[2], [0], [0, 2], [0, 2], [1], [1]]}
    error = ("FlaUI bridge error: Internal error: Specified argument was out of the range of valid values. "
             "(Parameter 'Index 99 out of range (0..2)')")
    result = {}
    for side, path in paths.items():
        batches = (*common, ([1, 99] if side == "reference" else [0, 99], None))
        label = "winforms-" + side
        processes = load(output / f"{label}-processes.json")
        row = load(output / f"{label}-selection-removal.json")
        originals = original_tool_pairs(load(output / f"{label}-wire.json"))
        with (output / f"{label}-fixture-witnesses.jsonl").open(encoding="utf-8") as raw:
            samples = [json.loads(line) for line in raw]
        initial = next((sample["observation"] for sample in samples if sample["label"] == "main"), None)
        bound = state(initial, required=("main",))
        with (output / f"{label}-decoy-witnesses.jsonl").open(encoding="utf-8") as raw:
            decoy_samples = [json.loads(line) for line in raw]
        require_receiver_cleanup(processes, bound, load(output / f"{label}-decoy.json"), decoy_samples)
        origins = bind_stage_rows({"tool:ui_select_items": row}, originals, decoy_samples, bound)
        lifetime = require_single_lifetime(originals, origins)
        require(len(row["calls"]) == len(batches), "wrong WinForms ten selection request count")
        cases = []
        for i, ((indices, mode), pair) in enumerate(zip(batches, row["calls"], strict=True)):
            args = {"automation_id": LIST, "indices": indices, **({"mode": mode} if mode else {})}
            params = {"name": "ui_select_items", "arguments": args}
            require(exact_json(pair["request"]["params"], params), "wrong WinForms ten selection request")
            answer = released_provider_call(pair)
            before, after = selection_controls((samples, bound), pair["request"]["id"], winforms_major=10)
            require(before["selected"] == path[i] and after["selected"] == path[i+1],
                    "WinForms ten selector did not produce its actual expected row transition")
            if i == len(batches) - 1:
                require_envelope(answer, "running", error=error)
                require("data" not in answer.envelope and before == after, "WinForms ten mixed invalid batch changed a control")
                continue
            require_envelope(answer, "running")
            effect = primary_selection_observation(answer, before, after, indices, (mode or "replace").lower(), side,
                                                   legacy_winforms=side == "reference")
            facts = {"before": before["selected"], "after": after["selected"], "request": args}
            if "difference" in effect:
                facts["difference"] = effect["difference"]
            cases.append(facts)
        require(row["facts"] == {"winFormsAssemblyMajor": 10, "unsupportedReplace": None,
                                 "cases": cases, "invalidError": error}, "WinForms ten report differs from its raw trace")
        result[side] = {"calls": row["calls"], "facts": row["facts"], "lifetime": lifetime}
    return result


def fallback_conflict_boundary(reference, candidate):
    from .native_provider_reads_consumer import ROOT_ID, SELECTOR_MISS_REASON, SELECTOR_NEXT_STEP, TEXT_AUTOMATION_ID
    from .native_provider_reads_consumer import property_facts, require_envelope

    tool = "ui_property"
    key = "selectors/tool:" + tool
    selector = {"automation_id": TEXT_AUTOMATION_ID, "name": "Absent marker name", "root_id": ROOT_ID}
    args = {"action": "read", "property": "Name", **selector}
    locators, other = {}, {}
    for side, rows in (("reference", reference), ("candidate", candidate)):
        require(key in rows and key + "/conflicting-name" in rows, "missing conflicting selector stage")
        specific, all_reads = rows[key + "/conflicting-name"], rows[key]
        require(len(specific["calls"]) == 1, "conflicting selector case must have one reply")
        pair = specific["calls"][0]
        require(pair["request"]["params"] == {"name": tool, "arguments": args}, "wrong conflicting selector request")
        answer = Call(tool, args, pair["request"], pair["response"])
        if side == "reference":
            require_envelope(answer, "running", error="timed out")
            require("data" not in answer.envelope, "conflicting selector returned reference data")
            facts = {"status": "TIMEOUT", "reason": "timed out"}
        else:
            require_envelope(answer, "running")
            facts = property_facts(answer)
            require(facts == {"status": "BLOCKED", "reason": SELECTOR_MISS_REASON, "requested": selector,
                              "next_step": SELECTOR_NEXT_STEP, "result": {
                                  "status": "BLOCKED", "reason": "Element not found with criteria "
                                  "{'auto_id': 'ScopedMarker', 'title': 'Absent marker name'}: timed out"}},
                    "conflicting selector matched a receiver or returned the wrong refusal")
        require(specific["facts"] == facts, "conflicting selector facts do not match the raw reply")
        aggregate = list(zip(all_reads["calls"], all_reads["facts"]["reads"], strict=True))
        require(aggregate.count((pair, facts)) == 1, "conflicting selector was not the same call in the aggregate")
        other[side] = [(exchange["request"]["params"], None if exchange == pair else projected)
                       for exchange, projected in aggregate]
        locators[side] = pair["request"]["id"]
    require(other["reference"] == other["candidate"], "another property observation differs")
    return {"kind": "fallback-conflicting-selector-refused", "requestIds": locators}


def released_provider_call(pair):
    request, response = pair["request"], pair["response"]
    name, args = request["params"]["name"], request["params"]["arguments"]
    result = response.get("result")
    require(isinstance(result, dict) and set(result) == {"content", "isError"} and result["isError"] is False,
            f"{name} request {request['id']}: expected released text-only result")
    blocks = result["content"]
    require(isinstance(blocks, list) and len(blocks) == 1 and isinstance(blocks[0], dict) and
            blocks[0].get("type") == "text" and isinstance(blocks[0].get("text"), str),
            f"{name} request {request['id']}: expected one released text block")
    return Call(name, args, request, response)


def replay_provider_boundary(case, row, journal):
    from .native_pattern_actions_consumer import (PROVIDER_BOUNDARY_REQUESTS, provider_boundary_observation,
                                                 require_armed_getter, require_empty_selection_witness, require_first_match_witness,
                                                 require_selector_fault_witness)

    samples, bound = journal
    label = "provider-boundaries/" + case
    plan = PROVIDER_BOUNDARY_REQUESTS[case]
    calls = row["calls"]
    require(exact_json([pair["request"]["params"] for pair in calls],
                       [{"name": tool, "arguments": args} for tool, args in plan]), "wrong provider boundary requests")
    ids = [pair["request"]["id"] for pair in calls]
    require(ids == list(range(ids[0], ids[0] + len(plan))), "provider boundary calls were not consecutive")
    marks = [mark for mark in samples if mark["label"] == label]
    require([mark["nextRequest"] for mark in marks] == [*ids, ids[-1] + 1],
            "provider boundary samples did not bracket their original requests")
    observations = [mark["observation"] for mark in marks]
    for observed in observations:
        receiver = state(observed, required=("main",))
        require(all(receiver[key] == bound[key] for key in ("pid", "started", "windows", "input")),
                "provider boundary sample changed its receiver or lifetime")
    require(all(a["seq"] < b["seq"] for a, b in zip(observations, observations[1:])),
            "provider boundary samples did not advance")
    if case in ("first-match", "empty-selection"):
        order = [mark for mark in samples if mark["label"] in (label, label + "/uia")]
        require([mark["label"] for mark in order] == [label, label + "/uia", *([label] * len(ids))] and
                order[1]["nextRequest"] == ids[0], "UIA target observation did not precede the first request")
        checker = require_first_match_witness if case == "first-match" else require_empty_selection_witness
        checker(order[1]["observation"], bound)
    if case == "unreadable":
        reading = [(idx, mark) for idx, mark in enumerate(samples) if mark["label"].startswith(label + "/")]
        phases = ("before", "armed", "observed", "disarmed", "restored", "observer-exit")
        require([mark["label"] for _, mark in reading] == [label + "/" + phase for phase in phases] and
                [mark["nextRequest"] for _, mark in reading] == [ids[0]] * 3 + [ids[0] + 1] * 3,
                "provider property failure was not observed on the exact action boundary")
        pre, armed, observed, disarmed, restored, exited = (index for index, _ in reading)
        first = next(index for index, mark in enumerate(samples) if mark is marks[0])
        last = next(index for index, mark in enumerate(samples) if mark is marks[-1])
        confirmed, released = (reading[index][1]["observation"] for index in (2, 3))
        require(pre < first < armed < observed < last < disarmed < restored < exited and
                observations[0]["seq"] < confirmed["seq"] < observations[-1]["seq"] < released["seq"] and
                released.get("selectorFaultArmed") is False, "provider selector fault was not armed and restored in order")
        for extra in (confirmed, released):
            actual = state(extra, required=("main",))
            require(all(actual[key] == bound[key] for key in ("pid", "started", "windows", "input")),
                    "provider selector fault sample belongs to another receiver")
        require(released["patternControls"] == observations[-1]["patternControls"] and
                released["input"] == observations[-1]["input"], "disarming changed the owned controls or input")
        identities = [require_selector_fault_witness(reading[index][1]["observation"], bound, armed=is_armed)
                      for index, is_armed in ((0, False), (1, True), (4, False))]
        require(identities[0] == identities[1] == identities[2], "selector fault changed its observer or automation element")
        require(exact_json(reading[5][1]["observation"], {"readerPid": identities[0][0], "exitCode": 0, "stdoutEof": True}),
                "original independent selector observer did not exit cleanly")
        require_armed_getter(observations[0], confirmed)
        require_armed_getter(confirmed, observations[-1])
    facts = [provider_boundary_observation(case, released_provider_call(pair), observations[index], observations[index + 1])
             for index, pair in enumerate(calls)]
    require(row["facts"] == {"cases": facts}, "saved provider boundary facts differ from raw evidence")
    return ids


def require_serial_provider_calls(wire, originals, ids, reason):
    expected = [(direction, originals[ident][key]) for ident in ids
                for direction, key in (("sent", "request"), ("received", "response"))]
    pending = set()
    actual = []
    active = False
    for frame in wire:
        direction, message = frame["direction"], json.loads(frame["text"])
        ident = message.get("id")
        if type(ident) is not int or ident not in originals:
            continue
        if direction == "sent":
            if ident == ids[0]:
                require(not pending, reason)
                active = True
            pending.add(ident)
        elif direction == "received":
            pending.discard(ident)
        if active:
            actual.append((direction, message))
            if direction == "received" and ident == ids[-1]:
                break
    require(actual == expected, reason)


def replay_provider_boundary_stage(rows, origins, originals, journal, side, *, wire):
    pairs = {"provider-boundaries/invalid-mode": "invalid-mode", "provider-boundaries/first-match": "first-match"}
    if "provider-boundaries/empty-selection" in rows:
        pairs["provider-boundaries/empty-selection"] = "empty-selection"
    if side == "candidate":
        pairs["candidate-safety/unreadable-selector"] = "unreadable"
    require(rows.keys() == pairs.keys(), "incomplete provider boundary cases")
    brackets = {(origins[key]["firstRequest"], origins[key]["nextStageRequest"]) for key in pairs}
    require(len(brackets) == 1, "provider boundary cases did not share one decoy bracket")
    start, end = next(iter(brackets))
    wanted = [ident for key in pairs for ident in origins[key]["requestIds"]]
    require([ident for ident in originals if start <= ident < end] == wanted,
            "unexpected original request or retry in the provider boundary stage")
    neighbors = [ident for ident in (start - 1, *wanted, end) if ident in originals]
    require_serial_provider_calls(wire, originals, neighbors, "provider boundary requests and replies did not occur serially")

    snapshots = [(mark["label"].startswith("provider-boundaries/"), mark["observation"]["seq"])
                 for mark in journal[0] if "seq" in mark["observation"]]
    boundary_seqs = [seq for in_stage, seq in snapshots if in_stage]
    elsewhere = {seq for in_stage, seq in snapshots if not in_stage}
    require(all(type(seq) is int for seq in boundary_seqs) and
            all(left < right for left, right in zip(boundary_seqs, boundary_seqs[1:])) and
            not elsewhere.intersection(boundary_seqs), "provider boundary reused or reordered fixture samples")
    result = {key: replay_provider_boundary(case, rows[key], journal) for key, case in pairs.items()}
    return result, (start, end)


def replay_named_toggle_first(row, journal, originals, *, origin, wire):
    from .native_pattern_actions_consumer import (SCOPED_NAMED_TOGGLE_SELECTOR, named_toggle_facts,
                                                 require_named_toggle_witness)

    pair, = row["calls"]
    ident = pair["request"]["id"]
    require(pair["request"]["params"] == {"name": "ui_toggle", "arguments": SCOPED_NAMED_TOGGLE_SELECTOR} and
            origin == {"firstRequest": ident, "nextStageRequest": ident + 1, "requestIds": [ident]},
            "named first-match Toggle did not reach its exact original bracket")
    require_serial_provider_calls(wire, originals, [ident], "named Toggle did not occur serially")
    samples, bound = journal
    marks = [mark for mark in samples if mark["label"].startswith("named-toggle/")]
    require([mark["label"] for mark in marks] == ["named-toggle/" + step for step in (
                "before", "targets", "after", "restored", "restored-targets")] and
            [mark["nextRequest"] for mark in marks] == [ident, ident, ident + 1, ident + 1, ident + 1],
            "the two eligible toggles were not measured around the original request")
    before, matches, after, restored, restored_matches = [mark["observation"] for mark in marks]
    elsewhere = {mark["observation"].get("seq") for mark in samples if not mark["label"].startswith("named-toggle/")}
    require(before["seq"] < after["seq"] < restored["seq"] and not elsewhere.intersection(
                (before["seq"], after["seq"], restored["seq"])), "named Toggle reused or reordered fixture samples")
    for sample in (before, after, restored):
        actual = state(sample, required=("main",))
        require(all(actual[key] == bound[key] for key in ("pid", "started", "windows", "input")),
                "named Toggle sample changed its bound receiver")
    require_named_toggle_witness(matches, bound, shared=True)
    require_named_toggle_witness(restored_matches, bound, shared=False)
    require(restored["patternControls"] == after["patternControls"], "restoring the automation name changed a receiver")
    facts = named_toggle_facts(released_provider_call(pair), before, after)
    require(row["facts"] == facts, "named Toggle facts differ from original receiver evidence")
    return facts


def replay_fallback_idless(row, journal, originals, *, origin, wire, stale=False):
    from .native_pattern_actions_consumer import FALLBACK_IDLESS_SELECTOR, fallback_idless_facts

    args = FALLBACK_IDLESS_SELECTOR
    calls = row["calls"]
    expected_tools = ("ui_find_element", "ui_invoke") if stale else ("ui_invoke",)
    require([pair["request"]["params"] for pair in calls] == [{"name": tool, "arguments": args} for tool in expected_tools],
            "fallback named requests were not the exact selector")
    ids = [pair["request"]["id"] for pair in calls]
    first, end = ids[0], ids[-1] + 1
    require((origin["firstRequest"], origin["nextStageRequest"], origin["requestIds"]) == (first, end, ids) and
            [ident for ident in originals if first <= ident < end] == ids, "unexpected original request or retry in fallback named stage")
    require_serial_provider_calls(wire, originals, ids, "fallback named requests and replies did not occur serially")
    if not stale:
        require(not any(pair["request"]["params"]["name"] == "ui_find_element" and ident < first
                        for ident, pair in originals.items()), "fallback direct name action used an earlier find")
    label = "fallback-idless-stale" if stale else "fallback-idless"
    samples, bound = journal
    marks = [mark for mark in samples if mark["label"] in (label, label + "/found")]
    names = [label, label + "/found", label, label] if stale else [label, label]
    require([mark["label"] for mark in marks] == names and
            [mark["nextRequest"] for mark in marks] == ([first, first + 1, first + 1, first + 2] if stale else [first, first + 1]) and
            calls[-1]["request"]["id"] == first + int(stale), "fallback named samples did not bracket their original calls")
    observed = [mark["observation"] for mark in marks]
    require(all(a["seq"] < b["seq"] for a, b in zip(observed, observed[1:])), "fallback named receiver samples did not advance")
    for sample in observed:
        actual = state(sample, required=("main",))
        require(all(actual[key] == bound[key] for key in ("pid", "started", "windows", "input")),
                "fallback named sample came from a different receiver")
    facts = fallback_idless_facts(released_provider_call(calls[-1]), observed,
                                 found=released_provider_call(calls[0]) if stale else None)
    require(row["facts"] == facts, "fallback named facts differ from the original evidence")
    return facts


def preceding_provider_find(wire, originals, action, journal, selector, label):
    from .native_provider_reads_consumer import require_envelope

    probe = action - 1
    pair = originals.get(probe)
    require(pair is not None and pair["request"]["params"] == {"name": "ui_find_element", "arguments": selector},
            f"missing original {label} immediately before the action")
    read_reply = "received", pair["response"]
    write_request = "sent", originals[action]["request"]
    messages = ((frame["direction"], json.loads(frame["text"])) for frame in wire)
    require([event for event in messages if event == read_reply or event == write_request] == [read_reply, write_request],
            f"{label} did not reply before write dispatch")
    answer = released_provider_call(pair)
    require_envelope(answer, "running", error=answer.error)
    before, after = selection_controls(journal, probe)
    require(before == after, f"{label} changed its bound receiver")
    return answer


def require_provider_cycle_order(wire, originals, row, origin, journal, *, avalonia_primary=False):
    from .native_pattern_actions_consumer import TRI_STATE_SELECTOR, has_tri_state_pattern

    if row["facts"]["cases"][0].get("cycleObserved") is False:
        return
    ids = origin["requestIds"]
    require_serial_provider_calls(wire, originals, ids, "three-state cycle requests and replies did not occur serially")
    if avalonia_primary:
        answer = preceding_provider_find(wire, originals, ids[0], journal, TRI_STATE_SELECTOR, "three-state capability probe")
        require(has_tri_state_pattern(answer), "three-state capability probe did not confirm the exact CheckBox and Toggle")


def require_read_only_range_probe(wire, originals, origin, journal, framework):
    from .native_pattern_actions_consumer import has_read_only_range, read_only_range_probe

    *prior, refusal = origin["requestIds"]
    require(prior and origin["firstRequest"] <= prior[-1] < refusal - 1 < refusal < origin["nextStageRequest"],
            "read-only range capability probe is outside the staged actions")
    answer = preceding_provider_find(wire, originals, refusal, journal, read_only_range_probe(framework),
                                     "read-only range capability probe")
    require(has_read_only_range(answer), "read-only range capability probe did not identify the exact ProgressBar and RangeValue")


def replay_pinned_fallback_invokes(row, journal):
    from .native_pattern_actions_consumer import FALLBACK_INVOKE_WITNESS, pinned_fallback_receiver
    from .native_pywinauto_invoke_witness import SELECTORS

    samples, bound = journal
    requests = [pair["request"] for pair in row["calls"] if "xpath" not in pair["request"]["params"]["arguments"]]
    require([request["params"] for request in requests] == [{"name": "ui_invoke", "arguments": selector} for selector in SELECTORS],
            "missing or changed pinned fallback invoke requests")
    reports = [(index, mark) for index, mark in enumerate(samples) if mark["label"] == FALLBACK_INVOKE_WITNESS]
    require([mark["nextRequest"] for _, mark in reports] == [request["id"] for request in requests],
            "missing, duplicated or reordered pinned fallback witness")
    first, last = {}, {}
    for index, mark in enumerate(samples):
        if mark["label"] == "pattern-sample":
            first.setdefault(mark["nextRequest"], index)
            last[mark["nextRequest"]] = index
    original = None
    for request, (index, mark) in zip(requests, reports, strict=True):
        ident = request["id"]
        require(last.get(ident, index) < index < first.get(ident + 1, index),
                "pinned fallback witness is outside the action's receiver samples")
        identity = pinned_fallback_receiver(mark["observation"], request["params"]["arguments"], bound)
        require(original is None or identity == original, "pinned fallback witness changed the original receiver")
        original = identity


def replay_avalonia_primary_invoke(row, journal, originals, wire):
    from .native_pattern_actions_consumer import INVOKE_XPATH, PRIMARY_INVOKE_WITNESS, primary_invoke_receiver
    from .native_pywinauto_invoke_witness import SELECTORS

    samples, bound = journal
    requests = [pair["request"] for pair in row["calls"]]
    require([request["params"] for request in requests] ==
            [{"name": "ui_invoke", "arguments": selector} for selector in (*SELECTORS, INVOKE_XPATH)],
            "missing or reordered primary Avalonia Invoke selectors")
    ids = [ident for request in requests for ident in (request["id"] - 1, request["id"])]
    require(all(ident in originals for ident in ids), "missing original primary Avalonia lookup or Invoke")
    require_serial_provider_calls(wire, originals, ids, "primary Avalonia lookup and Invoke pairs were not serial")
    proofs = [(i, mark) for i, mark in enumerate(samples) if mark["label"] == PRIMARY_INVOKE_WITNESS]
    require([mark["nextRequest"] for _, mark in proofs] == [request["id"] for request in requests],
            "missing, duplicated or reordered primary Avalonia Invoke witness")
    original = None
    for request, (i, proof) in zip(requests, proofs, strict=True):
        ident = request["id"]
        require(any(mark["label"] == "pattern-sample" and mark["nextRequest"] == ident for mark in samples[:i])
                and any(mark["label"] == "pattern-sample" and mark["nextRequest"] == ident + 1 for mark in samples[i+1:]),
                "primary Avalonia witness is outside the receiver bracket")
        selector = request["params"]["arguments"]
        lookup = preceding_provider_find(wire, originals, ident, journal, selector, "primary Avalonia Invoke lookup")
        identity = primary_invoke_receiver(lookup, selector, proof["observation"], bound)
        require(original is None or identity == original, "primary Avalonia Invoke changed the original receiver")
        original = identity


def replay_pattern_rows(rows, journal, framework, profile, side, *,
                        qualifying=False, inspect_avalonia=False):
    from . import native_pattern_actions_consumer as patterns
    from .native_provider_reads_consumer import require_envelope

    fallback = profile == "fallback"
    legacy_winforms = framework == "winforms" and not fallback
    released_avalonia_fallback = framework == "avalonia" and fallback and side == "reference"
    replayed = set()
    for stage, row in rows.items():
        edge = stage.startswith("edges/tool:")
        name = stage.removeprefix("edges/").removeprefix("tool:")
        if not (edge or stage.startswith("tool:")) or name not in patterns.TOOLS:
            continue
        key = "cases" if edge else "observations"
        pinned_fallback = released_avalonia_fallback and stage == "tool:ui_invoke"
        if qualifying and edge and name in ("ui_select_items", "ui_set_value"):
            plan = patterns.edge_selection_requests(fallback) if name == "ui_select_items" else patterns.edge_range_requests(fallback)
            expected = [{"name": name, "arguments": args} for args in plan]
            group = "selection" if name == "ui_select_items" else "range"
            require(exact_json([pair["request"]["params"] for pair in row["calls"]], expected),
                    f"missing or reordered {group} edge requests, or incorrect JSON operand types")
        if qualifying and not edge and name == "ui_toggle":
            require(any(pair["request"]["params"] == {"name": name, "arguments": patterns.named_toggle_selector(framework, fallback)}
                        for pair in row["calls"]), "no effective name-and-type Toggle without an ID or XPath")
        reconstructed = []
        for pair in row["calls"]:
            request = pair["request"]
            params = request["params"]
            tool, args = params["name"], params["arguments"]
            before, after = selection_controls(journal, request["id"], winforms_major=8 if legacy_winforms and
                                               name in ("ui_select_items", "ui_get_selected_item") else None)
            answer = released_provider_call(pair)
            if tool == "ui_find_element" and edge:
                # The Avalonia capability probe can suppress an unsafe action; it is not an action anchor.
                require(not qualifying, "a capability miss cannot qualify a required provider edge")
                require(framework == "avalonia" and not fallback and before == after, "wrong edge capability probe")
                if name == "ui_toggle" and args == patterns.TRI_STATE_SELECTOR:
                    require(not patterns.has_tri_state_pattern(answer), "available tri-state operation replaced with a read")
                    reconstructed.append({"cycleObserved": False,
                                          "read": {k: answer.body.get(k) for k in ("automationId", "patterns", "status")}})
                else:
                    require(name == "ui_set_value" and args == patterns.read_only_range_probe(framework) and
                            not patterns.has_read_only_range(answer),
                            "available read-only range operation replaced with a read")
                    reconstructed.append({"patternObserved": False, "providerFound": answer.body.get("found")})
                continue
            require(tool == name, f"{stage}: wrong action {tool}")
            if tool == "ui_invoke":
                reconstructed.append(patterns.invoke_observation(
                    answer, before, after, fallback=fallback, pinned_fallback=pinned_fallback))
                continue
            require_envelope(answer, "running", error=answer.error)
            if tool == "ui_toggle" and edge:
                require(args == {"automation_id": "PatternTriState"} and not answer.error,
                        "three-state action reached the wrong request or refused")
                if answer.body.get("status") == "BLOCKED":
                    require(before == after and not reconstructed and
                            answer.body.get("reason") == "selector result did not match exact automation_id" and
                            answer.body.get("requested", {}).get("automationId") == "PatternTriState", "wrong three-state refusal")
                    fact = {"blocked": answer.body, "state": after["edges"]["triState"], "cycleObserved": False}
                else:
                    patterns.require_tri_transition(before, after, answer.body)
                    fact = {"state": after["edges"]["triState"], "transitions": after["edges"]["triTransitions"]}
            elif tool in ("ui_toggle", "ui_expand", "ui_collapse"):
                if edge:
                    require(args == {"automation_id": "PatternInvoke"} and answer.error == patterns.missing_expansion_pattern_error(fallback)
                            and before == after, "missing expansion pattern returned the wrong outcome")
                    fact = {"error": answer.error, "missingPattern": "ExpandCollapsePattern"}
                else:
                    field = "checked" if tool == "ui_toggle" else "expanded"
                    refusal = patterns.NO_XPATH if tool == "ui_toggle" and fallback and "xpath" in args else None
                    if tool != "ui_toggle":
                        if fallback:
                            refusal = patterns.UNSUPPORTED
                        elif args.get("automation_id") == "AbsentPatternBranch":
                            refusal = "FlaUI bridge error: Internal error: Element not found: AbsentPatternBranch"
                    require(answer.error == refusal, "unexpected ordinary pattern refusal")
                    patterns.require_effect(before, after, tool, refused=refusal is not None)
                    if refusal:
                        reply = {"error": refusal}
                    elif tool == "ui_toggle":
                        reply = patterns.toggle_result(answer.body, after)
                    else:
                        reply = answer.body
                        require(reply.get("expanded" if tool == "ui_expand" else "collapsed") is True and
                                reply.get("automation_id") == patterns.BRANCH and reply.get("was_already") is (before == after),
                                "expand/collapse reply does not describe the receiver")
                    fact = {"reply": reply, "before": before[field], "after": after[field]}
            elif tool == "ui_set_value":
                selector, value = args["automation_id"], args["value"]
                if fallback or selector != patterns.RANGE:
                    require(answer.error and before == after, "unsupported range changed a control or claimed success")
                    if fallback:
                        require(answer.error == "FlaUI bridge required for RangeValuePattern", "wrong optional range refusal")
                    elif qualifying and edge:
                        require(answer.error == patterns.READ_ONLY_RANGE_REFUSAL, "wrong primary read-only range refusal")
                    fact = ({"error": answer.error, "value": after["edges"]["readOnlyValue"]} if edge else
                            {"reply": {"error": answer.error}, "observedValue": after["value" if fallback else "unsupportedValue"]})
                else:
                    within = 0 <= value <= 10
                    require(not answer.error and answer.body.get("set") is within and answer.body.get("automation_id") == patterns.RANGE
                            and answer.body.get("minimum") == 0 and answer.body.get("maximum") == 10
                            and (answer.body.get("value") == value if within else bool(answer.body.get("reason"))), "wrong range response")
                    patterns.require_receiver(before, after, "value", "valueChangedCount", value if within else before["value"])
                    fact = {"reply": answer.body, "value" if edge else "observedValue": after["value"]}
            elif tool == "ui_get_selected_item":
                require(not answer.error and before == after, "selected-item read refused or affected its receiver")
                fact = patterns.selected_row_observation(answer.body, before["selected"], fallback, framework, side)
            else:
                indices = args["indices"]
                mode = args.get("mode", "replace")
                require(args["automation_id"] == patterns.LIST, "selection addressed the wrong list")
                if fallback and not indices:
                    reply = {"selected": 0, "indices": [], "mode": mode, "method": "pattern"}
                    require(not answer.error and answer.body == reply and before == after, "empty fallback selection changed the receiver")
                    fact = {"reply": reply, "selected" if edge else "receiver": after["selected"]}
                elif fallback:
                    require(not edge, "unexpected nonempty optional edge selection")
                    patterns.selection_refusal(True, side, answer.error, before, after)
                    fact = {"reply": {"error": answer.error}, "receiver": after["selected"]}
                elif edge and any(i >= 3 for i in indices):
                    require(answer.error and "Index 99 out of range (0..2)" in answer.error, "invalid batch lacked its real refusal")
                    if side == "candidate":
                        require(before == after, "invalid batch changed a candidate row")
                    else:
                        require(after["selected"] in ([0], before["selected"]), "invalid reference batch changed an unrelated row")
                        patterns.require_receiver(before, after, "selected", "selectionChangedCount", after["selected"])
                    fact = {"error": answer.error, "selected": after["selected"]}
                else:
                    fact = patterns.primary_selection_observation(answer, before, after, indices, mode.lower(), side,
                                                                 legacy_winforms=legacy_winforms)
                    if not edge:
                        fact["receiver"] = fact.pop("selected")
            reconstructed.append(fact)
        if edge and name == "ui_toggle":
            transitions = [item for item in reconstructed if "transitions" in item]
            if transitions:
                ids = [pair["request"]["id"] for pair in row["calls"]]
                require(ids == list(range(ids[0], ids[0] + len(ids))), "intervening request in the three-state cycle")
                patterns.require_tri_cycle([item["state"] for item in transitions])
                require(transitions == reconstructed and [item["transitions"] for item in transitions] == [1, 2, 3],
                        "incomplete or reordered three-state receiver history")
            else:
                require(not qualifying, "qualification requires three real receiver transitions")
                require(len(reconstructed) == 1 and reconstructed[0].get("cycleObserved") is False,
                        "the unavailable three-state action lacks its exact observation")
        if pinned_fallback and (
            qualifying or inspect_avalonia
            or any(fact["error"] == patterns.FALLBACK_SCOPED_INVOKE_TIMEOUT
                   for fact in reconstructed)
        ):
            replay_pinned_fallback_invokes(row, journal)
        actual = {key: reconstructed}
        saved = row["facts"]
        matches = exact_json(saved, actual) if name == "ui_invoke" else saved == actual
        require(matches,
                f"{stage}: saved action facts differ from raw replies and receiver changes")
        replayed.add(stage)
    return replayed


def require_unchanged_read_receiver(samples, bound, fixture, scene, first_request, next_request, facts):
    before, after = [], []
    for mark in samples:
        if mark["label"] == "before-reads":
            require(mark["nextRequest"] == first_request, "receiver sample does not precede ordinary reads")
            before.append(mark["observation"])
        elif mark["label"] == "after-reads":
            require(mark["nextRequest"] == next_request, "receiver sample does not follow ordinary reads")
            after.append(mark["observation"])
    require(len(before) == len(after) == 1 and
            max([fixture["seq"], *(mark["seq"] for mark in scene.values())]) < before[0]["seq"] < after[0]["seq"],
            "missing fresh receiver samples around ordinary reads")
    for sample in (before[0], after[0]):
        observed = state(sample, required=("main",))
        require(all(observed[key] == bound[key] for key in ("pid", "started", "windows", "input")) and
                sample["patternControls"] == fixture["patternControls"] and
                sample.get("emptyReadMarker") == fixture.get("emptyReadMarker") and
                facts == {"input": observed["input"], "windows": sorted(observed["windows"])},
                "ordinary reads changed their bound receiver")


def replay_read_rows(rows, journal, fixture, framework, profile, side, *, qualifying=False, boundary_interval=None):
    from . import native_provider_reads_consumer as reads

    samples, bound = journal
    marker, = [row for row in fixture["markers"] if row["windowRole"] == "main"]
    selected, = fixture["patternControls"]["selected"]
    precedence = {f"selector-precedence/tool:{tool}/{key}": (tool, args)
                  for key, (tool, args) in reads.selector_precedence_requests(framework, selected, marker["name"]).items()}
    if qualifying and profile == "primary":
        require(precedence.keys() <= rows.keys(), "missing concrete competing selector requests")
    replayed = set()
    by_marker = {"action": "read", "property": "Name", "automation_id": reads.TEXT_AUTOMATION_ID}
    by_missing = {"action": "read", "property": "Name", "automation_id": reads.ABSENT_AUTOMATION_ID}
    ordinary_reads = {
        "AC-030-1": {**by_marker, "property": "AutomationId", "root_id": reads.ROOT_ID},
        "AC-030-2": by_missing,
        "tool:ui_property": by_marker,
        "tool:ui_property/action": {**by_marker, "action": "write"},
        "tool:ui_property/property": {"action": "read", "automation_id": reads.TEXT_AUTOMATION_ID},
        "tool:ui_property/selector": {"action": "read", "property": "Name"},
        **{"tool:ui_property/" + alias.lower(): {"action": "read", "property_name": alias, "automation_id": reads.TEXT_AUTOMATION_ID}
           for alias in ("Text", "Value")},
        "tool:ui_read_text": {"automation_id": reads.TEXT_AUTOMATION_ID},
        "tool:ui_read_text/miss": {"automation_id": reads.ABSENT_AUTOMATION_ID},
        "tool:ui_read_text/root_id": {"automation_id": reads.TEXT_AUTOMATION_ID, "name": marker["name"], "root_id": reads.ROOT_ID},
    }
    fallback_misses = {f"tool:ui_property/miss-{alias.lower()}": {**by_missing, "property": alias}
                       for alias in reads.FALLBACK_PROPERTY_MISS_ALIASES}
    if profile == "fallback" and (qualifying or fallback_misses.keys() & rows.keys()):
        ordinary_reads.update(fallback_misses)
    scoped_misses = reads.FALLBACK_SCOPED_TEXT_MISSES if framework == "wpf" and profile == "fallback" else {}
    if qualifying or scoped_misses.keys() & rows.keys():
        ordinary_reads.update({stage: arguments for stage, (arguments, _) in scoped_misses.items()})
    empty_selector = {"automation_id": reads.EMPTY_READ_MARKER_ID, "root_id": reads.ROOT_ID}
    empty_reads = {
        "selectors/tool:ui_read_text/empty-text": empty_selector,
        "selectors/tool:ui_property/present-empty-marker": {"action": "read", "property": "AutomationId", **empty_selector},
    }
    scene = {mark["label"]: mark["observation"] for mark in samples
             if mark["label"].startswith(("selectors/", "selector-precedence/"))}
    for stage, row in rows.items():
        if stage == "AC-030-2/fixture":
            require(ordinary_reads.keys() <= rows.keys(), "missing ordinary receiver reads")
            reads_in_order = sorted(read["request"]["id"] for key in ordinary_reads for read in rows[key]["calls"])
            first_id = rows["tool:ui_property"]["calls"][0]["request"]["id"]
            end_id = reads_in_order[-1] + 1
            first_invoke = rows["tool:ui_invoke"]["calls"][0]["request"]["id"]
            adjacent = (first_invoke == end_id if boundary_interval is None else
                        framework == "wpf" and profile == "primary" and boundary_interval == (end_id, first_invoke) and
                        end_id < first_invoke)
            require(reads_in_order == list(range(first_id, end_id)) and adjacent,
                    "ordinary reads are not a complete interval before provider actions")
            require_unchanged_read_receiver(samples, bound, fixture, scene, first_id, end_id, row["facts"])
            require(row["calls"] == rows["tool:ui_property"]["calls"] + rows["tool:ui_read_text"]["calls"],
                    "read-only fixture stage substituted a different request")
            replayed.add(stage)
            continue
        if stage.startswith(("selectors/", "selector-precedence/")) and "reads" in row["facts"]:
            atoms = [part for name, part in rows.items() if name.startswith(stage + "/")]
            by_id = {part["calls"][0]["request"]["id"]: part for part in atoms}
            require(len(by_id) == len(atoms) == len(row["calls"]) and
                    all(len(part["calls"]) == 1 for part in atoms), "aggregate reused a scoped read")
            require(all(pair["request"]["id"] in by_id for pair in row["calls"]), "aggregate omitted a concrete read")
            ordered = [by_id[pair["request"]["id"]] for pair in row["calls"]]
            require(all(part["calls"] == [pair] for part, pair in zip(ordered, row["calls"], strict=True)) and
                    row["facts"] == {"reads": [part["facts"] for part in ordered]}, "aggregate did not use each concrete read")
            replayed.add(stage)
            continue
        if not stage.startswith(("tool:ui_property", "tool:ui_read_text", "selectors/", "selector-precedence/", "AC-030-")):
            continue
        require(len(row["calls"]) == 1, f"{stage}: expected one concrete read")
        pair, = row["calls"]
        request = pair["request"]
        name, arguments = request["params"]["name"], request["params"]["arguments"]
        expected = "ui_property" if stage.startswith("AC-030-") else stage.split("tool:")[1].split("/")[0]
        require(name == expected and name in ("ui_property", "ui_read_text"), "wrong property/text request")
        if stage in ordinary_reads:
            require(arguments == ordinary_reads[stage], f"{stage}: not the expected ordinary read request")
        if stage in empty_reads:
            require(arguments == empty_reads[stage] and fixture.get("emptyReadMarker") == {
                    "automationId": reads.EMPTY_READ_MARKER_ID, "text": ""}, f"{stage}: no exact present empty receiver")
        if stage.startswith("selector-precedence/"):
            require(stage in precedence and exact_json([name, arguments], list(precedence[stage])),
                    f"{stage}: wrong competing selectors or common root")
        answer = released_provider_call(pair)
        reads.require_envelope(answer, "running", error=answer.error)
        variant = stage.rsplit("/", 1)[-1]
        if answer.error and profile == "fallback" and side == "reference" and (
            (variant == "conflicting-name" and answer.error == "timed out") or
            (variant == "name" and framework == "avalonia" and answer.error == "Get element info timed out after 5 seconds")
        ):
            actual = {"status": "TIMEOUT", "reason": answer.error}
        elif answer.error and profile == "fallback" and variant == "xpath":
            require(answer.error.startswith("XPath search requires FlaUI backend."), "wrong optional XPath refusal")
            actual = {"error": answer.error}
        elif name == "ui_read_text":
            actual = reads.text_facts(answer)
            if stage in scoped_misses:
                require(actual == {"refused": True, "reason": scoped_misses[stage][1]} and "data" not in answer.envelope,
                        "scoped text lookup reported the wrong failing step")
            elif arguments.get("automation_id") == reads.ABSENT_AUTOMATION_ID:
                require(actual["refused"] and bool(actual["reason"].strip()), "missing text target reported data")
            else:
                text = ("" if arguments.get("automation_id") == reads.EMPTY_READ_MARKER_ID else
                        f"Pattern item {selected}" if variant == "xpath-first" else marker["name"])
                reads.require_text_from_fixture(actual, text)
        else:
            actual = reads.property_facts(answer)
            prop = arguments.get("property_name") or arguments.get("property")
            miss = arguments.get("automation_id") == reads.ABSENT_AUTOMATION_ID or variant in ("conflicting-name", "conflicting-id-and-name")
            invalid_reason = (reads.UNKNOWN_ACTION_REASON if arguments.get("action") == "write" else
                              reads.INVALID_PROPERTY_REASON if prop is None else
                              reads.INVALID_SELECTOR_REASON if not any(arguments.get(key) for key in reads.SELECTOR_KEYS) else None)
            if invalid_reason:
                reads.require_property_refusal(actual, invalid_reason, action=arguments.get("action"))
            else:
                require(actual["status"] == "PASS" or (miss and actual["status"] == "BLOCKED"),
                        f"{stage}: property read did not reach its expected outcome")
            if actual["status"] == "PASS":
                if miss:
                    require(actual["value"] is None and actual.get("found") is not True, "missing property receiver returned a value")
                else:
                    value = ({"AutomationId": reads.EMPTY_READ_MARKER_ID} if variant == "present-empty-marker" else
                             {"Name": f"Pattern item {selected}", "Text": f"Pattern item {selected}"}
                             if variant in ("conflict-control", "text-xpath-first") else
                             {"AutomationId": marker["automationId"], "Name": marker["name"], "ControlType": marker["controlType"],
                              "Text": marker["name"], "Value": marker["name"]})
                    expected_value = value.get(prop)
                    if not isinstance(expected_value, str):
                        raise ValueError(f"{stage}: no fixture value for {prop!r}")
                    reads.require_property_from_fixture(actual, prop, expected_value)
            elif actual["status"] == "BLOCKED":
                require(actual["requested"] == {key: value for key, value in arguments.items() if key in reads.SELECTOR_KEYS and value is not None},
                        "blocked read did not identify the requested selector")
        if stage.startswith(("selectors/", "selector-precedence/")):
            witness = scene[stage.replace("/tool:", "/", 1)]
            require(witness["patternControls"] == fixture["patternControls"] and
                    witness.get("emptyReadMarker") == fixture.get("emptyReadMarker"), "scoped read changed its receiver")
        if stage == "AC-030-1":
            require(actual["status"] == "PASS" and actual["selector"] == {"automation_id": reads.TEXT_AUTOMATION_ID, "root_id": reads.ROOT_ID},
                    "scoped read did not reach its requested receiver")
        if stage == "AC-030-2":
            reads.require_missing_property(actual, {"automation_id": reads.ABSENT_AUTOMATION_ID})
        if stage in fallback_misses:
            require(profile == "fallback" and actual["status"] == "BLOCKED" and actual == rows["AC-030-2"]["facts"],
                    "fallback text-family property miss did not preserve blocked data")
        require(actual == row["facts"], f"{stage}: saved read facts differ from original reply")
        replayed.add(stage)
    return replayed


def collect_profile_locators(destination, tools, key, reference, candidate, *, basis):
    for left, right in zip(reference, candidate, strict=True):
        params = right["request"]["params"]
        name = params["name"]
        if name not in tools:
            continue
        location = {"stage": key, "basis": basis, "referenceRequestId": left["request"]["id"],
                    "candidateRequestId": right["request"]["id"]}
        anchor = "tool:" + name
        destination.setdefault(anchor, location)
        for field in tools[name]:
            if params["arguments"].get(field) is not None:
                destination.setdefault(anchor + "/" + field, location)


def require_qualification_stages(stages, tools, profile, framework):
    required = {f"tool:{name}" for name in tools} | {
        "AC-030-1", "AC-030-2", "AC-030-2/fixture",
        "selected-selectors/xpath", "selectors/tool:ui_property/present-empty-marker", "selectors/tool:ui_read_text/empty-text",
        "selectors/tool:ui_property", "selectors/tool:ui_read_text",
    }
    required.update(f"edges/tool:{name}" for name in ("ui_expand", "ui_collapse", "ui_toggle", "ui_set_value", "ui_select_items"))
    if profile == "primary":
        required.update(("selected-selectors/xpath-backstop", "selector-precedence/tool:ui_property", "selector-precedence/tool:ui_read_text"))
    if framework == "wpf":
        if profile == "primary":
            required.update(("provider-boundaries/first-match", "provider-boundaries/invalid-mode", "provider-boundaries/empty-selection",
                             "tool:ui_toggle/named-first"))
        else:
            from .native_provider_reads_consumer import FALLBACK_SCOPED_TEXT_MISSES

            required.update(FALLBACK_SCOPED_TEXT_MISSES)
    missing = required - stages.keys()
    require(not missing, f"missing mandatory provider stages: {sorted(missing)}")


def replay_foreign_invokes(safety, origins, journal, *, after_named_toggle=False):
    from .native_pattern_actions_consumer import FOREIGN_INVOKE_CASES, require_effect, require_scoped_invoke_refusal
    from .native_provider_reads_consumer import require_envelope

    samples, bound = journal
    history, positions, result = [], [], {}
    previous_end = None
    for key, args in FOREIGN_INVOKE_CASES:
        stage = f"candidate-safety/{key}-invoke"
        require(stage in safety and stage in origins, f"missing original {key} refusal")
        row = safety[stage]
        require(len(row["calls"]) == 1, f"{key} must reach exactly one request")
        origin = origins[stage]
        start, end = origin["firstRequest"], origin["nextStageRequest"]
        request = start + len(history) // 2
        require(end == start + len(FOREIGN_INVOKE_CASES) and origin["requestIds"] == [request],
                "foreign receiver controls did not occupy the complete admitted interval")
        pair, = row["calls"]
        require(pair["request"]["id"] == request and pair["request"]["params"] == {"name": "ui_invoke", "arguments": args},
                f"wrong {key} invocation request")
        reply = released_provider_call(pair)
        require_envelope(reply, "running", error=reply.error)
        require((reply.error is not None and "data" not in reply.envelope) or reply.body.get("status") == "BLOCKED",
                f"{key} invocation was not refused")
        reason = require_scoped_invoke_refusal(reply, args.get("root_id"))
        effects = []
        for phase, next_id in (("before", request), ("after", request + 1)):
            marks = [(index, mark) for index, mark in enumerate(samples) if mark["label"] == key + ":" + phase]
            require(len(marks) == 1 and marks[0][1]["nextRequest"] == next_id, "missing original foreign receiver bracket")
            index, mark = marks[0]
            positions.append(index)
            sample = mark["observation"]
            observed = state(sample, required=("main",))
            require(all(observed[field] == bound[field] for field in ("pid", "started", "windows", "input")),
                    "foreign receiver sample belongs to another window or lifetime")
            history.append(observed["seq"])
            effects.append(sample["patternControls"])
        if previous_end is not None:
            require(effects[0] == previous_end, "foreign receiver changed between adjacent refusal calls")
        require_effect(*effects, "ui_invoke", refused=True)
        previous_end = effects[1]
        require(row["facts"] == {"refusal": reason}, "saved foreign invocation refusal differs from original reply")
        result[key] = request
    first = positions[0]
    require(first > 0 and positions == list(range(first, first + len(positions))),
            "foreign receiver samples were not consecutive in their own journal")
    request = min(result.values())
    prior = samples[first - 1]
    if after_named_toggle:
        require(first >= 2 and prior["label"] == "named-toggle/restored-targets" and prior["nextRequest"] == request,
                "foreign refusals did not follow the replayed name restoration")
        prior = samples[first - 2]
    expected_label = "named-toggle/restored" if after_named_toggle else "pattern-sample"
    previous = prior["observation"]
    previous_seq = previous.get("seq")
    require(prior["label"] == expected_label and prior["nextRequest"] == request and
            type(previous_seq) is int and history == list(range(previous_seq + 1, previous_seq + 1 + len(history))) and
            previous.get("patternControls") == samples[first]["observation"]["patternControls"],
            "foreign receiver samples did not follow the bound preceding command")
    end = first + len(positions)
    outside = (mark for index, mark in enumerate(samples) if not first <= index < end)
    require(not set(history).intersection(mark["observation"].get("seq") for mark in outside),
            "foreign receiver samples were reused from another stage")
    return result


def replay_held_invoke(output, label, saved, origin, wire, originals, lifetime, journal):
    from .native_pattern_actions_consumer import HELD_INVOKE, require_held_invoke_effect

    first, end = origin["firstRequest"], origin["nextStageRequest"]
    invoke = first + 1
    require(end == lifetime["stop_debug"] == invoke + 1 and origin["requestIds"] == [first, invoke],
            "held invoke was not the single terminal dispatch")
    switch, action = originals[first], originals[invoke]
    require(saved["calls"] == [switch, action] and
            switch["request"]["params"] == {"name": "ui_switch_window", "arguments": {"name": "Discovery Main"}} and
            action["request"]["params"] == {"name": "ui_invoke", "arguments": {"automation_id": HELD_INVOKE}},
            "held invoke did not reach its rebound fixture")
    reply = released_provider_call(switch)
    require(not reply.error and reply.body.get("switched") is True, "held invoke requires successful window rebind")
    messages = [(frame["direction"], json.loads(frame["text"])) for frame in wire]
    terminal = next(i for i, entry in enumerate(messages) if entry == ("sent", switch["request"]))
    stop = originals[end]
    require(messages[terminal:] == [
        ("sent", switch["request"]), ("received", switch["response"]), ("sent", action["request"]),
        ("sent", {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": invoke}}),
        ("received", action["response"]), ("sent", stop["request"]), ("received", stop["response"]),
        *((direction, message) for pair in retired_read_facts(originals).values()
          for direction, message in (("sent", pair["request"]), ("received", pair["response"]))),
    ], "held invoke has an unexpected dispatch, cancellation or reply")
    before, unchanged = selection_controls(journal, first)
    rebound, after = selection_controls(journal, invoke)
    require(before == unchanged == rebound and
            before["buttonPointerCount"] == before["edges"]["pointerDown"] == before["edges"]["keyDown"] == 0,
            "receiver changed during held invoke rebind or recorded input")
    event_names = [f"{label}-invoke-effect-1.json", f"{label}-invoke-return-1.json"]
    events = sorted(path.name for path in output.iterdir() if path.name.startswith((f"{label}-invoke-effect-", f"{label}-invoke-return-"))
                    and path.name.endswith(".json"))
    require(events == event_names, "held invoke requires exactly one original fixture effect and return")
    effect = load(output / f"{label}-invoke-effect-1.json")
    returned = load(output / f"{label}-invoke-return-1.json")
    launch = originals[lifetime["start_debug"]]["request"]["params"]["arguments"]
    token = launch.get("env", {}).get("NATIVE_DISCOVERY_HELD_INVOKE")
    require(isinstance(token, str) and re.fullmatch(r"[0-9a-f]{32}", token), "held fixture token is absent")
    _, bound = journal
    require(type(effect.get("pid")) is int and type(effect.get("ordinal")) is int, "invalid held receiver identity")
    require_held_invoke_effect(before, after, action["response"].get("error", {}), effect,
                               {"pid": bound["pid"], "ordinal": 1, "token": token}, returned, cancelled=True)
    facts = {"effect": {**effect, "pid": "present"}, "afterClientReply": returned,
             "activations": after["invokeCount"] - before["invokeCount"]}
    require(saved["facts"] == facts, "saved held invoke facts differ from original receiver and reply")
    return facts


def review_capture(output, source, *, card="NCD-030"):
    """Report independently replayable cells and mismatches, even in a red diagnostic."""
    from .native_provider_coverage import definitions, replay_selected_xpath, request_coverage
    from .native_provider_reads_consumer import FRAMEWORKS, SIDES
    from .native_provider_safety_replay import replay_additional_safety
    from .native_window_read_pair import drained

    stamp = load(output / "identity.json")
    journey = stamp.get("journey")
    require(re.fullmatch(r"[0-9a-f]{40}", source) and stamp.get("sourceSha") == source
            and journey in ("assembled-provider-matrix", "assembled-wpf-diagnostic", "assembled-avalonia-diagnostic", "selection-removal"),
            "not the requested assembled source")
    if journey == "selection-removal":
        require(card == "NCD-030" and stamp.get("card") == card and stamp.get("platform") == "windows-x64"
                and stamp.get("requestedProfiles") == ["primary"] and stamp.get("requestedReferenceFrameworks") == ["winforms"],
                "wrong paired WinForms ten scope")
        return {"sourceSha": source, "productStatus": "NOT_QUALIFIED", "winforms10": replay_winforms10_replacement(output)}
    diagnostic_framework = {"assembled-wpf-diagnostic": "wpf", "assembled-avalonia-diagnostic": "avalonia"}.get(journey)
    if diagnostic_framework:
        require(stamp.get("requestedReferenceFrameworks") == [diagnostic_framework]
                and stamp.get("requestedProfiles") == ["primary", "fallback"], "wrong paired diagnostic scope")
        frameworks = (diagnostic_framework,)
    else:
        frameworks = FRAMEWORKS
    tools = definitions()
    expected = {"tool:" + name + ("/" + field if field else "")
                for name, fields in tools.items() for field in ("", *fields)}
    input_coverage = request_coverage(output, stamp, tools, card=card)["cells"]
    result = {}
    for framework in frameworks:
        for profile in ("primary", "fallback"):
            name = framework + "/" + profile
            sides, observations, journals = {}, {}, {}
            for side in SIDES:
                label = ("fallback-" if profile == "fallback" else "") + framework + "-" + side
                error = output / f"{label}-error.json"
                path = output / f"{label}-provider-stages.json"
                processes = output / f"{label}-processes.json"
                cleanup = processes.is_file() and drained(load(processes))
                side_result = {"cleanup": cleanup, "runnerError": load(error)["error"] if error.is_file() else None}
                sides[side] = side_result
                proof = output / f"{label}-provider-origins.json"
                safety_path = output / f"{label}-provider-safety.json"
                if not path.is_file() or not proof.is_file() or not cleanup or (side == "candidate" and not safety_path.is_file()):
                    side_result["status"] = "PARTIAL"
                    continue
                wire = load(output / f"{label}-wire.json")
                stages = load(path)
                safety = load(safety_path) if side == "candidate" else {}
                with (output / f"{label}-fixture-witnesses.jsonl").open(encoding="utf-8") as samples:
                    fixture_samples = [json.loads(line) for line in samples]
                fixture = next(sample["observation"] for sample in fixture_samples
                               if sample["label"] == "selected-selectors/xpath:before")
                try:
                    if stamp.get("scope") == "qualification":
                        require_qualification_stages(stages, tools, profile, framework)
                    selected = replay_selected_xpath(wire, fixture_samples, framework, side, profile)
                    for key, row in selected.items():
                        released_provider_call(row["calls"][0])
                        require({"facts": row["facts"], "calls": row["calls"]} == stages.get(key),
                                "saved selected row differs from original witness")
                    originals = original_tool_pairs(wire)
                    bound = state(fixture, required=("main",))
                    with (output / f"{label}-decoy-witnesses.jsonl").open(encoding="utf-8") as samples:
                        decoy_samples = [json.loads(line) for line in samples]
                    require_receiver_cleanup(load(processes), bound, load(output / f"{label}-decoy.json"), decoy_samples)
                    origins = bind_stage_rows({**stages, **safety}, originals, decoy_samples,
                                              bound, fixture_journal=fixture_samples)
                    lifetime = require_single_lifetime(originals, origins)
                    journal = fixture_samples, bound
                    held_key = "candidate-safety/held-invoke"
                    if framework == "wpf" and profile == "primary" and side == "candidate":
                        require(held_key in safety, "missing held invoke safety observation")
                        side_result["heldInvoke"] = replay_held_invoke(output, label, safety[held_key], origins[held_key],
                                                                      wire, originals, lifetime, journal)
                    boundary_interval = None
                    boundary_rows = {key for key in stages if key.startswith("provider-boundaries/")}
                    if framework == "wpf" and profile == "primary":
                        unreadable = "candidate-safety/unreadable-selector"
                        witnesses = {key: stages[key] for key in boundary_rows}
                        if unreadable in safety:
                            witnesses[unreadable] = safety[unreadable]
                        if witnesses or stamp.get("scope") == "qualification":
                            side_result["providerBoundaries"], boundary_interval = replay_provider_boundary_stage(
                                witnesses, origins, originals, journal, side, wire=wire)
                    else:
                        require(not boundary_rows, "unexpected primary WPF provider boundary witness")
                    named_stage, stale_stage = "tool:ui_invoke/idless-name", "candidate-safety/fallback-idless-stale"
                    named_replayed = set()
                    named_toggle = "tool:ui_toggle/named-first"
                    if named_toggle in stages:
                        require(framework == "wpf" and profile == "primary", "wrong same-name Toggle receipt profile")
                        side_result["namedToggleFirst"] = replay_named_toggle_first(
                            stages[named_toggle], journal, originals, origin=origins[named_toggle], wire=wire)
                        named_replayed.add(named_toggle)
                    if side == "candidate":
                        side_result["foreignInvokes"] = replay_foreign_invokes(
                            safety, origins, journal, after_named_toggle=named_toggle in named_replayed)
                        side_result["additionalSafety"] = replay_additional_safety(
                            safety, origins, journal, wire, originals, framework=framework, profile=profile)
                    if framework == "wpf" and profile == "fallback" and (named_stage in stages or stamp.get("scope") == "qualification"):
                        require(named_stage in stages, "missing fallback named invocation")
                        side_result["fallbackIdless"] = replay_fallback_idless(
                            stages[named_stage], journal, originals, origin=origins[named_stage], wire=wire)
                        named_replayed.add(named_stage)
                        if side == "candidate":
                            require(stale_stage in safety, "missing fallback stale named refusal")
                            side_result["fallbackIdlessStale"] = replay_fallback_idless(
                                safety[stale_stage], journal, originals, origin=origins[stale_stage], wire=wire, stale=True)
                    qualifying = stamp.get("scope") == "qualification"
                    inspect_avalonia = framework == "avalonia" and (
                        qualifying or journey == "assembled-avalonia-diagnostic")
                    replayed = (boundary_rows | named_replayed | selected.keys()
                                | replay_pattern_rows(stages, journal, framework, profile, side,
                                                      qualifying=qualifying,
                                                      inspect_avalonia=inspect_avalonia)
                                | replay_read_rows(
                                    stages, journal, fixture, framework, profile, side,
                                    qualifying=qualifying, boundary_interval=boundary_interval))
                    require(replayed == stages.keys(), f"unreplayed provider stages: {sorted(stages.keys() - replayed)}")
                    if stamp.get("scope") == "qualification" and profile == "primary":
                        require_read_only_range_probe(wire, originals, origins["edges/tool:ui_set_value"], journal, framework)
                    cycle = "edges/tool:ui_toggle"
                    if cycle in stages:
                        require_provider_cycle_order(wire, originals, stages[cycle], origins[cycle], journal,
                                                     avalonia_primary=inspect_avalonia and profile == "primary")
                    if inspect_avalonia and profile == "primary" and side == "reference":
                        replay_avalonia_primary_invoke(
                            stages["tool:ui_invoke"], journal, originals, wire)
                    retired = output / f"{label}-retired-reads.json"
                    if framework == "wpf" and journey == "assembled-wpf-diagnostic":
                        require(retired.is_file(), "missing WPF retired-provider exchanges")
                    if retired.is_file():
                        readbacks = retired_read_facts(originals)
                        require(framework == "wpf" and load(retired) == readbacks,
                                "saved retired reads differ from the original exchanges")
                        side_result["retiredReads"] = list(readbacks)
                    require(load(proof) == {"lifetime": lifetime, "stages": origins},
                            "saved stage identities differ from the original exchanges")
                except ValueError as exc:
                    side_result.update(status="INVALID", replayError=str(exc))
                    continue
                side_result.update(status="REPLAYED", pairedRows=len(stages), safetyRows=len(safety))
                observations[side] = stages
                journals[side] = fixture_samples, bound

            differences = {}
            corrections = {}
            boundaries = {}
            matched, verified = {}, {}
            if set(observations) == set(SIDES):
                left, right = (observations[side] for side in SIDES)
                for key in sorted(left.keys() | right.keys()):
                    if key not in left or key not in right:
                        differences[key] = "one peer did not observe this stage row"
                        continue
                    requests = [[pair["request"]["params"] for pair in rows[key]["calls"]] for rows in (left, right)]
                    if requests[0] != requests[1]:
                        differences[key] = "different staged requests"
                        continue
                    try:
                        compare_facts(key, left[key]["facts"], right[key]["facts"])
                    except ValueError as exc:
                        differences[key] = str(exc)
                        if (profile == "primary" and framework in ("wpf", "avalonia")
                                and key == "edges/tool:ui_select_items"):
                            try:
                                corrections[key] = invalid_selection_correction(left[key], right[key], journals)
                            except ValueError:
                                pass
                            else:
                                del differences[key]
                        elif (key == "tool:ui_invoke"
                              and (framework, profile) == ("avalonia", "fallback")):
                            try:
                                corrections[key] = avalonia_scoped_invoke_correction(
                                    left[key], right[key], journals)
                            except ValueError:
                                pass
                            else:
                                del differences[key]
                        elif (profile == "fallback" and framework == "avalonia"
                              and key in ("selected-selectors/xpath", "tool:ui_get_selected_item")):
                            try:
                                corrections[key] = avalonia_selected_row_correction(key, left[key], right[key], journals)
                            except ValueError:
                                pass
                            else:
                                del differences[key]
                        elif (profile == "primary" and framework == "winforms"
                              and key in ("tool:ui_select_items", "tool:ui_get_selected_item", "edges/tool:ui_select_items")):
                            try:
                                boundaries[key] = winforms8_selection_boundary(key, left[key], right[key], journals)
                            except ValueError:
                                pass
                            else:
                                del differences[key]
                        elif profile == "fallback" and key == "tool:ui_select_items":
                            try:
                                boundaries[key] = fallback_selection_boundary(left[key], right[key], journals)
                            except ValueError:
                                pass
                            else:
                                del differences[key]
                        continue
                    collect_profile_locators(matched, tools, key, left[key]["calls"], right[key]["calls"], basis="matched")
                property_rows = {"selectors/tool:ui_property", "selectors/tool:ui_property/conflicting-name"}
                if profile == "fallback" and property_rows <= differences.keys():
                    try:
                        boundaries["selectors/tool:ui_property/conflicting-name"] = fallback_conflict_boundary(left, right)
                    except ValueError:
                        pass
                    else:
                        for key in property_rows:
                            del differences[key]
                for observed in (corrections, boundaries):
                    for key, explanation in observed.items():
                        reference, candidate = left[key]["calls"], right[key]["calls"]
                        if key == "tool:ui_invoke":
                            for a, b in zip(reference, candidate, strict=True):
                                corrected = a["request"]["id"] == explanation["referenceRequestId"]
                                collect_profile_locators(
                                    verified if corrected else matched, tools, key, (a,), (b,),
                                    basis=explanation["kind"] if corrected else "matched")
                        else:
                            collect_profile_locators(verified, tools, key, reference, candidate,
                                                     basis=explanation["kind"])
            result[name] = {"sides": sides, "differences": differences, "verifiedCorrections": corrections,
                            "verifiedBoundaries": boundaries, "missingInputAnchors": input_coverage[name]["missingAnchors"],
                            "missingMatchedAnchors": sorted(expected - matched.keys()), "matchedLocators": matched,
                            "verifiedDifferenceLocators": verified}
    return {"sourceSha": source, "productStatus": "NOT_QUALIFIED", "cells": result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--archive-sha256")
    args = parser.parse_args()
    if args.capture.is_dir():
        report = review_capture(args.capture, args.source_sha)
    else:
        require(args.archive_sha256 and sha256(args.capture) == args.archive_sha256, "provider archive digest mismatch")
        with zipfile.ZipFile(args.capture) as archive:
            names = archive.namelist()
            require(len(names) == len(set(names)) and sum(row.file_size for row in archive.infolist()) <= 64 * 1024**2,
                    "duplicate members or oversized provider archive")
            report = review_capture(zipfile.Path(archive), args.source_sha)
    print(json.dumps(report, ensure_ascii=True, sort_keys=True))


if __name__ == "__main__":
    main()
