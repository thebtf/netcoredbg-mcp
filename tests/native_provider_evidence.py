"""Bind composed provider rows to the original MCP and independent decoy journals."""

import argparse
import json
import math
import re
import zipfile
from pathlib import Path

from .native_replacement_verify import load, require, sha256
from .native_window_discovery_consumer import Call, compare_facts, require_fresh_pair, state


def stage_for(key):
    if key.startswith("selected-selectors/"):
        return "selected-selectors"
    if key.startswith("selectors/"):
        return "selectors/before-selector-reads", "selectors/after-selector-reads"
    if key.startswith("selector-precedence/"):
        return "selector-precedence/before-selector-reads", "selector-precedence/after-selector-reads"
    if key.startswith("edges/tool:"):
        return "pattern-edges"
    if key.startswith("candidate-safety/tool:"):
        return "duplicate-actions"
    if key == "candidate-safety/idless-invoke":
        return "named"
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
                    and originals.get(ident) == pair,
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

    batches = (([0], None), ([2], "add"), ([2, 0, 2], "RePlAcE"), ([1], "replace"), ([1, 99], None))
    paths = {"reference": [[2], [0, 2], [0, 2], [0, 2], [0, 1, 2], [0, 1, 2]],
             "candidate": [[2], [0], [0, 2], [0, 2], [1], [1]]}
    error = ("FlaUI bridge error: Internal error: Specified argument was out of the range of valid values. "
             "(Parameter 'Index 99 out of range (0..2)')")
    result = {}
    for side, path in paths.items():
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
            require(pair["request"]["params"] == params, "wrong WinForms ten selection request")
            answer = Call(params["name"], args, pair["request"], pair["response"])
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


def review_capture(output, source):
    """Report independently replayable cells and mismatches, even in a red diagnostic."""
    from .native_provider_coverage import definitions, replay_selected_xpath, request_coverage
    from .native_provider_reads_consumer import FRAMEWORKS, SIDES
    from .native_window_read_pair import drained

    stamp = load(output / "identity.json")
    journey = stamp.get("journey")
    require(re.fullmatch(r"[0-9a-f]{40}", source) and stamp.get("sourceSha") == source
            and journey in ("assembled-provider-matrix", "assembled-wpf-diagnostic", "selection-removal"),
            "not the requested assembled source")
    if journey == "selection-removal":
        require(stamp.get("card") == "NCD-030" and stamp.get("platform") == "windows-x64"
                and stamp.get("requestedProfiles") == ["primary"] and stamp.get("requestedReferenceFrameworks") == ["winforms"],
                "wrong paired WinForms ten scope")
        return {"sourceSha": source, "productStatus": "NOT_QUALIFIED", "winforms10": replay_winforms10_replacement(output)}
    if journey == "assembled-wpf-diagnostic":
        require(stamp.get("requestedReferenceFrameworks") == ["wpf"]
                and stamp.get("requestedProfiles") == ["primary", "fallback"], "wrong paired WPF scope")
        frameworks = ("wpf",)
    else:
        frameworks = FRAMEWORKS
    tools = definitions()
    expected = {"tool:" + name + ("/" + field if field else "")
                for name, fields in tools.items() for field in ("", *fields)}
    input_coverage = request_coverage(output, stamp, tools)["cells"]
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
                    selected = replay_selected_xpath(wire, fixture_samples, framework, side, profile)
                    for key, row in selected.items():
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
                        collect_profile_locators(verified, tools, key, left[key]["calls"], right[key]["calls"],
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
