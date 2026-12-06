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
