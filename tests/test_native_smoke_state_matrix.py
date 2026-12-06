import json
from copy import deepcopy
from pathlib import Path

import pytest

from tests import native_smoke_state_matrix as matrix


def inputs(scenario):
    cases = matrix.make_cases(Path.cwd() / scenario.name, scenario)
    return cases, matrix.make_plan(scenario, cases)


def fixture_result(scenario, cases, plan):
    rows = []
    for index, case in enumerate(cases[:scenario.completed + int(scenario.held)]):
        held = index == scenario.completed
        status = "IMPASSE" if held else "PASS"
        actions = [] if held else [{"route": "wait", "idle_ms": case.wait_ms,
                                     "duration_ms": case.wait_ms, "status": "PASS"}]
        probes = [] if held else [
            {"name": "row_count", "status": "PASS", "kind": "file.json", "resolved_path": str(case.marker),
             "jsonpath": "$.row_count", "value": case.count, "expected": case.count},
            {"name": "witness", "status": "PASS", "kind": "file.json", "resolved_path": str(case.marker),
             "jsonpath": "$.witness", "value": case.witness},
        ]
        row = {"id": case.id, "status": status, "actions": actions,
               "transitions": [{"status": status, "reason": scenario.reason if held else None,
                                "actions": actions, "probes": {"before": [], "after": probes}}]}
        if index:
            row["rendered_from"] = deepcopy(plan["generate"]["matrix"][index - 1])
        rows.append(row)
    return {"status": "IMPASSE" if scenario.reason else "PASS", "reason": scenario.reason,
            "run_id": "correlated", "final": True, "action_count": scenario.completed,
            "generated_case_count": 2, "cleanup": {"status": "PASS"}, "cases": rows}


def test_matrix_uses_independent_files_and_keeps_witnesses_out_of_the_plan():
    scenario = matrix.SCENARIOS[0]
    cases, plan = inputs(scenario)
    declared, = plan["cases"]
    assert declared["id"] == "declared"
    assert declared["transitions"][0]["action"] == {"kind": "wait", "idle_ms": 1200}
    generated = plan["generate"]["matrix"]
    assert [(row["group"], row["route"], row["row_count"], row["wait_ms"]) for row in generated] == [
        ("enter_commit", "enter", 1011, 1200), ("enter_commit", "arrow_down", 1022, 1200),
    ]
    assert len({case.marker for case in cases}) == len({case.witness for case in cases}) == 3
    assert not any(case.witness in str(plan) for case in cases)


@pytest.mark.parametrize("change", ["order", "typed-value", "typed-variable", "witness", "wrong-path", "run-id"])
def test_success_rejects_incorrect_wire_evidence(change):
    scenario = matrix.SCENARIOS[1]
    cases, plan = inputs(scenario)
    result = fixture_result(scenario, cases, plan)
    assert matrix.result_errors(result, scenario, cases, plan, "correlated") == []
    row = result["cases"][1]
    count, witness = row["transitions"][0]["probes"]["after"]
    if change == "order":
        result["cases"].reverse()
    elif change == "typed-value":
        count["value"] = float(count["value"])
    elif change == "typed-variable":
        row["rendered_from"]["row_count"] = float(row["rendered_from"]["row_count"])
    elif change == "witness":
        witness["value"] = cases[2].witness
    elif change == "wrong-path":
        witness["resolved_path"] = str(cases[2].marker)
    else:
        result["run_id"] = "uncorrelated"
    assert matrix.result_errors(result, scenario, cases, plan, "correlated")


def test_action_budget_cannot_be_reported_after_a_later_case():
    scenario = matrix.SCENARIOS[2]
    cases, plan = inputs(scenario)
    result = fixture_result(scenario, cases, plan)
    assert matrix.result_errors(result, scenario, cases, plan, "correlated") == []
    result["cases"].append({"id": "enter_commit.enter"})
    assert matrix.result_errors(result, scenario, cases, plan, "correlated")


def test_elapsed_budget_must_reach_held_wait_without_observing_its_file():
    scenario = matrix.SCENARIOS[3]
    cases, plan = inputs(scenario)
    assert 1200 < plan["budgets"]["max_elapsed_seconds"] * 1000 < cases[1].wait_ms
    result = fixture_result(scenario, cases, plan)
    assert matrix.result_errors(result, scenario, cases, plan, "correlated") == []
    result["cases"][1]["transitions"][0]["probes"]["after"] = [{"name": "witness"}]
    assert matrix.result_errors(result, scenario, cases, plan, "correlated")
    result["cases"].pop()
    assert matrix.result_errors(result, scenario, cases, plan, "correlated")


@pytest.mark.parametrize("change", ["early", "late", "missing", "foreign", "reported-only"])
def test_artifact_grader_checks_publication_chronology_and_contents(change):
    scenario = matrix.SCENARIOS[0]
    cases, _ = inputs(scenario)
    row = {"presentBeforeValidation": [], "presentAfterValidation": [], "presentBeforeRun": [],
           "dispatchAt": 1, "terminalAt": 5,
           "publications": [{"id": case.id, "at": index + 2, "path": str(case.marker)}
                            for index, case in enumerate(cases)],
           "terminalFiles": {case.id: matrix.payload(case) for case in cases}}
    assert matrix.artifact_errors(row, cases, 3) == []
    if change == "early":
        row["publications"][0]["at"] = row["dispatchAt"]
    elif change == "late":
        row["publications"][-1]["at"] = row["terminalAt"]
    elif change == "missing":
        del row["terminalFiles"][cases[1].id]
    elif change == "foreign":
        row["terminalFiles"][cases[1].id] = matrix.payload(cases[2])
    else:
        row["publications"].clear()
    assert matrix.artifact_errors(row, cases, 3)


def test_held_budget_artifacts_require_a_real_deadline_and_no_later_publication():
    cases, _ = inputs(matrix.SCENARIOS[3])
    first, held, _ = cases
    row = {"presentBeforeValidation": [], "presentAfterValidation": [], "presentBeforeRun": [],
           "dispatchAt": 1, "terminalAt": 5,
           "publications": [{"id": first.id, "at": 1.45, "path": str(first.marker)}],
           "terminalFiles": {first.id: matrix.payload(first)}}
    assert matrix.artifact_errors(row, cases, 1, held=True) == []
    assert matrix.artifact_errors({**row, "terminalAt": 2.3}, cases, 1, held=True)
    assert matrix.artifact_errors({**row, "terminalAt": 9.5}, cases, 1, held=True)
    row["terminalFiles"][held.id] = matrix.payload(held)
    assert matrix.artifact_errors(row, cases, 1, held=True)


def test_native_refusal_never_substitutes_for_the_installed_reference_observation():
    refused = {"errors": ["wrong terminal status"], "observedRefusal": True}
    assert matrix.grade(refused, {}) == "REFERENCE_UNPROVEN"
    assert matrix.grade(refused, refused) == "REFERENCE_UNPROVEN"
    assert matrix.grade(refused, {"errors": []}) == "NATIVE_BLOCKED"
    assert matrix.grade({"errors": ["missing evidence"]}, {"errors": []}) == "NATIVE_UNPROVEN"
    assert matrix.grade({"errors": []}, {"errors": []}) == "MATCH"
    baseline = {"status": "BLOCKED", "reason": "unsupported plan field", "can_run": False}
    assert matrix.blocked(baseline, admission=True)
    assert not matrix.blocked({**baseline, "reason": "access denied"}, admission=True)
    assert not matrix.blocked({**baseline, "run_id": "unexpected"}, admission=True)


@pytest.fixture
def phase_evidence():
    marker = Path.cwd() / "state.json"
    plan_path = marker.with_name("plan.json")
    initial = {"generation": "first-generation", "tag": "first-tag"}
    final = {"generation": "second-generation", "tag": "second-tag"}
    source = {"kind": "file", "path": str(plan_path), "format": "json"}
    validation = {"status": "PASS", "can_run": True, "validation_errors": [], "case_count": 1,
                  "generated_case_count": 0, "plan_source": source}
    admission = {"run_id": "one-run", "final": False, "validation": validation}
    probes = {phase: [{"name": key, "kind": "file.json", "status": "PASS", "path": f"file.json.{key}",
                       "jsonpath": f"$.{key}", "resolved_path": str(marker), "value": value}
                      for key, value in state.items()]
              for phase, state in (("before", initial), ("after", final))}
    snapshots = {"before": {"file.json.generation": "first-generation", "file.json.tag": "first-tag"},
                 "after": {"file.json.generation": "second-generation", "file.json.tag": "second-tag"},
                 "diff": {"file.json.generation": {"from": "first-generation", "to": "second-generation"},
                          "file.json.tag": {"from": "first-tag", "to": "second-tag"}}}
    action = {"route": "wait", "status": "PASS", "idle_ms": 4000, "duration_ms": 4008}
    transition = {"id": "observe-wait", "status": "PASS", "actions": [action], "probes": probes, **snapshots}
    case = {"id": "phases", "status": "PASS", "actions": [action], "transitions": [transition], **snapshots}
    result = {"run_id": "one-run", "final": True, "status": "PASS", "action_count": 1,
              "cleanup": {"status": "PASS"}, "cases": [case], "generated_case_count": 0}
    exchanges = [("runtime_smoke_validate_plan", {"plan_path": str(plan_path)}, validation),
                 ("runtime_smoke_run_plan", {"plan_path": str(plan_path)}, admission),
                 ("runtime_smoke_get_result", {"run_id": "one-run"}, result)]
    frames = []
    for id_, (name, args, data) in enumerate(exchanges, start=3):
        frames += [
            {"direction": "sent", "text": json.dumps({"jsonrpc": "2.0", "id": id_, "method": "tools/call",
                                                       "params": {"name": name, "arguments": args}}) + "\n"},
            {"direction": "received", "text": json.dumps({"jsonrpc": "2.0", "id": id_,
                                                           "result": {"structuredContent": {"data": data}}}) + "\n"},
        ]
    row = {"beforeValidation": initial, "afterValidation": initial,
           "validationElapsed": 0.01, "terminalFile": final, "publishedFile": final, "dispatchAt": 10.0, "admittedAt": 10.1,
           "replaceStartedAt": 11.4, "replaceEndedAt": 11.41, "resultDispatchAt": 14.6, "terminalAt": 14.7}
    return frames, row, marker, plan_path


def test_phase_journey_plan_and_matching_public_evidence(phase_evidence):
    _, row, marker, _ = phase_evidence
    plan = matrix.make_phase_plan(marker)
    probes = plan["cases"][0]["transitions"][0]["probes"]
    assert [probe["phase"] for probe in probes] == ["both", "both"]
    assert {probe["path"] for probe in probes} == {str(marker)}
    assert not any(value in json.dumps(plan) for key in ("beforeValidation", "terminalFile")
                   for value in row[key].values())
    assert matrix.phase_errors(*phase_evidence) == []


def test_phase_journey_allows_wire_order_with_same_tick_receipts(phase_evidence):
    frames, row, marker, plan_path = phase_evidence
    row.update(admittedAt=row["dispatchAt"], terminalAt=row["resultDispatchAt"])
    assert matrix.phase_errors(frames, row, marker, plan_path) == []

    frames[-2], frames[-1] = frames[-1], frames[-2]
    assert matrix.phase_errors(frames, row, marker, plan_path)


@pytest.mark.parametrize("change", ["same-sample", "reversed", "phase-label", "foreign-path", "missing-diff",
                                    "case-diff-elided", "foreign-run", "validator-action", "validator-run",
                                    "reordered-replies", "duplicate-reply", "missing-inbound", "extra-result",
                                    "early-publication", "late-publication", "validation-mutated-file",
                                    "witness-contradiction", "validator-wait-duration"])
def test_phase_journey_rejects_false_evidence(phase_evidence, change):
    frames, row, marker, plan_path = phase_evidence
    original = json.loads(frames[-1]["text"])
    result = original["result"]["structuredContent"]["data"]
    case = result["cases"][0]
    (transition,) = case["transitions"]
    probes = transition["probes"]
    if change == "same-sample":
        probes["after"] = deepcopy(probes["before"])
    elif change == "reversed":
        probes["before"], probes["after"] = probes["after"], probes["before"]
    elif change == "phase-label":
        probes["after"][0]["phase"] = "before"
    elif change == "foreign-path":
        probes["after"][0]["resolved_path"] = str(marker.with_name("other.json"))
    elif change == "missing-diff":
        transition["diff"] = {}
    elif change == "case-diff-elided":
        del case["diff"]
    elif change == "foreign-run":
        result["run_id"] = "another-run"
    frames[-1]["text"] = json.dumps(original) + "\n"
    if change in {"validator-action", "validator-run"}:
        reply = json.loads(frames[1]["text"])
        validation = reply["result"]["structuredContent"]["data"]
        validation.update({"action_count": 1} if change == "validator-action" else {"run_created": True})
        frames[1]["text"] = json.dumps(reply) + "\n"
    elif change == "reordered-replies":
        frames[1], frames[3] = frames[3], frames[1]
    elif change == "duplicate-reply":
        frames.append(frames[-1])
    elif change == "missing-inbound":
        frames[-1]["direction"] = "sent"
    elif change == "extra-result":
        duplicate = json.loads(frames[-2]["text"])
        duplicate["id"] += 1
        frames.append({"direction": "sent", "text": json.dumps(duplicate) + "\n"})
    elif change == "early-publication":
        row.update(replaceStartedAt=10.2, replaceEndedAt=10.21)
    elif change == "late-publication":
        row.update(replaceStartedAt=14.2, replaceEndedAt=14.21)
    elif change == "validation-mutated-file":
        row["afterValidation"] = row["terminalFile"]
    elif change == "validator-wait-duration":
        row["validationElapsed"] = 4.0
    elif change == "witness-contradiction":
        row["publishedFile"] = {**row["publishedFile"], "tag": "not-the-terminal-tag"}
    errors = matrix.phase_errors(frames, row, marker, plan_path)
    assert errors
    if change in {"early-publication", "late-publication"}:
        assert any("capture timing ambiguous" in error for error in errors)
