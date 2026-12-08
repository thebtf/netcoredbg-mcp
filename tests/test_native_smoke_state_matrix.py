import asyncio
import json
import sys
import time
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from tests import native_smoke_state_matrix as matrix


def test_owned_settle_windows_samples_the_stopwatch_clock(tmp_path, monkeypatch):
    counters = SimpleNamespace(monotonic_ns=lambda: 10_000_000, perf_counter_ns=lambda: 50_000_000)
    monkeypatch.setattr(matrix, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(matrix, "time", counters)

    @contextmanager
    def watch(_paths, observations, *, clock_ns=None):
        def poll():
            observations["sampleNs"] = (clock_ns or counters.monotonic_ns)()
            return []
        yield poll

    async def refused(_peer, _tool, _args):
        return 1, {}, {}

    monkeypatch.setattr(matrix, "watch_relative_payloads", watch)
    monkeypatch.setattr(matrix.smoke, "call", refused)
    row = {"trace": {"armed": {"id": "owned-trace"}}}
    peer = cast(matrix.smoke.Peer, object())
    fixture = cast(matrix.instrumentation.Journey, object())
    with pytest.raises(ValueError, match="refused before run creation"):
        asyncio.run(matrix.exercise_settle_contract(peer, "candidate", tmp_path, tmp_path / "evidence", row,
                                                   matrix.OWNED_TRACEPOINT_SETTLE, fixture))
    assert row["dispatchNs"] == row["lastNoOpenNs"]["after"] == row["fileObservations"]["sampleNs"] == 50_000_000


@pytest.mark.parametrize(("last_closed_ns", "observed_after_ns", "linux_event", "kernel_after", "ordered"), [
    (700_000_000, 800_000_000, None, None, False),
    (900_000_000, 1_200_000_000, None, None, False),
    (1_000_000_000, 1_200_000_000, None, None, False),
    (1_100_000_000, 1_200_000_000, None, None, True),
    (1_100_000_000, 1_200_000_000, matrix.IN_ACCESS, None, False),
    (900_000_000, 1_200_000_000, matrix.IN_OPEN, None, False),
    (1_100_000_000, 1_200_000_000, matrix.IN_OPEN, None, True),
    (900_000_000, 1_200_000_000, None, 1_100_000_000, True),
    (900_000_000, 1_200_000_000, None, 1_000_000_000, False),
    (900_000_000, 1_200_000_000, None, 900_000_000, False),
])
def test_owned_settle_requires_after_open_interval_after_recorded_hit(last_closed_ns, observed_after_ns, linux_event,
                                                                       kernel_after, ordered):
    mode, trace_id, run_id = matrix.OWNED_TRACEPOINT_SETTLE, "tp-original", "original-run"
    paths = {phase: Path(f"{phase}.json") for phase in ("before", "after")}
    plan = matrix.settle_contract_plan(mode, paths, trace_id)
    declared = plan["cases"][0]["transitions"][0]
    witnesses = {phase: f"{phase}-value" for phase in paths}
    readiness = {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []}
    pending = {"status": "RUNNING", "run_id": run_id, "final": False}
    transition = {"id": mode, "status": "PASS", "actions": [{"route": "noop", "status": "PASS"}],
                  "settle": {"status": "PASS", **declared["settle"]}, "probes": {}}
    for marker in declared["probes"]:
        phase = marker["phase"]
        transition[phase] = {"file.json": witnesses[phase]}
        transition["probes"][phase] = [{**marker, "status": "PASS", "resolved_path": marker["path"],
                                        "value": witnesses[phase]}]
    case = {**transition, "transitions": [transition]}
    row = {"validation": readiness, "admission": {**pending, "validation": readiness}, "validationReads": [],
           "dispatchNs": 100_000_000, "finishedNs": 1_500_000_000,
           "firstOpenNs": {"before": 200_000_000, "after": observed_after_ns},
           "lastNoOpenNs": {"after": last_closed_ns}, "witnesses": witnesses,
           "runId": run_id, "pending": pending, "preHitPending": pending,
           "pendingNs": 300_000_000, "releaseNs": 400_000_000, "continueNs": 500_000_000,
           "trace": {"armed": {"id": trace_id}, "beforeHitSiteNs": 600_000_000,
                     "delta": {"entries": [{"tracepoint_id": trace_id, "timestamp": 1.0}]}},
           "durableResult": {"run_id": run_id, "final": True, "status": "PASS", "action_count": 1,
                             "cleanup": {"status": "PASS"}, "cases": [case]}}
    if linux_event is not None:
        row["fileObservations"] = {
            phase: {"path": str(paths[phase]), "watch": 1, "reads": [
                {"startedNs": last_closed_ns if phase == "after" else 150_000_000,
                 "atNs": last_closed_ns if phase == "after" else 150_000_000, "bytes": ""},
                {"atNs": row["firstOpenNs"][phase], "bytes": matrix.INOTIFY_EVENT.pack(1, linux_event, 0, 0).hex()},
            ]} for phase in paths
        }
    if kernel_after is not None:
        row["kernelOpens"] = {
            "ready": {"kind": "ready", "pid": 42, "birth": 100, "paths": [str(path) for path in paths.values()],
                      "qpc": 99_000_000, "frequency": 1_000_000_000},
            "result": {"kind": "completed", "pid": 42, "birth": 100, "frequency": 1_000_000_000, "stopped": True,
                       "EventsLost": 0, "LogBuffersLost": 0, "RealTimeBuffersLost": 0, "sourceEventsLost": 0,
                       "before": {"Pid": 42, "Tid": 43, "Qpc": 199_000_000},
                       "after": {"Pid": 42, "Tid": 43, "Qpc": kernel_after}},
        }
    if not ordered:
        with pytest.raises(ValueError, match="after witness .*follow(?:ed)? the exact owned hit|invalid file receiver event"):
            matrix.verify_settle_contract("candidate", mode, plan, row, linux=linux_event is not None)
    else:
        assert matrix.verify_settle_contract("candidate", mode, plan, row, linux=linux_event is not None) == "NATIVE_OWNED_TRACEPOINT_HIT"


@pytest.mark.parametrize("scenario", [None, "co-sampled-boundary", "wrong-run", "no-reads", "skipped-action-wait",
                                     "skipped-settle", "invented-value", "wrong-limit", "wrong-witness"])
def test_action_threshold_evidence_checks_completed_actions_and_retained_measurement(scenario):
    plan = matrix.action_threshold_plan({name: f"{name}.json" for name in matrix.THRESHOLD_MARKERS})
    wait_ms, settle_ms = matrix.THRESHOLD_WAITS
    wait = {"route": "wait", "idle_ms": wait_ms}
    noop = {"route": "noop"}
    witnesses = {name: f"original-{name}" for name in matrix.THRESHOLD_MARKERS}

    def probes(prefix):
        return {phase: [{"status": "PASS", "value": witnesses[f"{prefix}-{phase}"]}] for phase in ("before", "after")}

    first = {"id": "wait", "status": "PASS", "actions": [wait], "metrics": {"action_latency_ms": wait_ms},
             "probes": probes("wait")}
    second = {"id": "settle", "status": "PASS", "actions": [noop], "metrics": {"action_latency_ms": settle_ms},
              "settle": {"status": "PASS", "idle_ms": settle_ms}, "probes": probes("settle")}
    reason = "metric threshold exceeded"
    latency = wait_ms + settle_ms
    case = {"id": "threshold", "status": "FAIL", "reason": reason, "transitions": [first, second],
            "actions": [wait, noop], "metrics": {"action_latency_ms": latency}, "failed_assertions": [
                {"kind": "metric_threshold", "metric": "action_latency_ms", "value": latency,
                 "threshold": {side: bound}}
                for side, bound in plan["metrics_thresholds"]["action_latency_ms"].items()
            ]}
    result = {"run_id": "original", "final": True, "status": "FAIL", "reason": reason,
              "action_count": 2, "cleanup": {"status": "PASS"}, "cases": [case],
              "metrics_thresholds": deepcopy(plan["metrics_thresholds"])}
    reads = dict(zip(matrix.THRESHOLD_MARKERS, (10_000_000, 185_000_000, 205_000_000, 445_000_000), strict=True))
    timings = {"firstReadsNs": reads, "validationReads": [], "dispatchNs": 0, "externalMs": 600, "witnesses": witnesses}
    if scenario == "co-sampled-boundary":
        reads["settle-before"] = reads["wait-after"]
    elif scenario == "wrong-run":
        result["run_id"] = "different"
    elif scenario == "no-reads":
        reads.clear()
    elif scenario == "skipped-action-wait":
        reads["wait-after"] = reads["wait-before"] + 5_000_000
    elif scenario == "skipped-settle":
        reads["settle-after"] = reads["settle-before"] + 5_000_000
    elif scenario == "invented-value":
        case["failed_assertions"][0]["value"] = latency + 1
    elif scenario == "wrong-limit":
        case["failed_assertions"][1]["threshold"]["min"] = 1
    elif scenario == "wrong-witness":
        second["probes"]["after"][0]["value"] = "other"
    assert bool(matrix.action_threshold_errors(result, "original", plan, timings)) == (scenario not in {None, "co-sampled-boundary"})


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


@pytest.mark.parametrize("change", ["absolute-wire-path", "wrong-marker", "noncanonical-path", "skipped-run",
                                    "validation-read", "outside-read", "outside-action"])
def test_relative_probe_requires_original_wire_and_independent_file_evidence(tmp_path, change):
    project = tmp_path / "project"
    plan = matrix.relative_probe_plan(project)
    generated, = plan["generate"]["matrix"]
    assert generated["path"] == "project/Tmp/regression-protocols/evidence/{group}-{route}.json"
    target = project / "Tmp/regression-protocols/evidence/enter_commit-enter.json"
    markers = {"target": {"row_count": 1000, "witness": "cwd marker"},
               "decoy": {"row_count": 1000, "witness": "project marker"}}
    observed = {"outside validate": [], "outside result": [], "validate": [], "result": ["target"]}
    valid = {"status": "PASS", "can_run": True, "case_count": 1, "generated_case_count": 1,
             "validation_errors": []}
    action = {"route": "wait", "status": "PASS", "idle_ms": matrix.WAIT_MS}
    probes = [{"name": key, "kind": "file.json", "status": "PASS", "resolved_path": str(target.resolve()),
               "jsonpath": f"$.{key}", "evidence_ref": f"file:{target.name}:$.{key}", "value": value}
            for key, value in markers["target"].items()]
    result = {"run_id": "one-run", "status": "PASS", "final": True, "action_count": 1,
              "generated_case_count": 1, "cleanup": {"status": "PASS"}, "cases": [{
                  "id": "enter_commit.enter", "status": "PASS", "rendered_from": deepcopy(generated),
                  "actions": [action], "transitions": [{"status": "PASS", "actions": [action],
                                                        "probes": {"before": [], "after": probes}}],
              }]}
    arguments = {"plan": deepcopy(plan)}
    outside = {"plan": matrix.relative_nonfile_plan()}
    outside_valid = {**valid, "generated_case_count": 0}
    refusal = {"run_id": "outside-run", "status": "FAIL", "action_count": 0, "final": True,
               "cleanup": {"status": "PASS"}, "cases": [{"id": "nonfile", "status": "FAIL", "actions": [],
                   "transitions": [{"status": "FAIL", "actions": [], "probes": {"before": [], "after": [{
                       "kind": "file.json", "status": "FAIL", "resolved_path": str(tmp_path / "nonfile.json"),
                       "value": None, "missing_side": "file", "reason": "path is not a file",
                   }]}}]}]}
    exchanges = [(matrix.smoke.VALIDATE, outside, outside_valid),
                 (matrix.smoke.RUN, outside, {"run_id": "outside-run", "validation": outside_valid}),
                 (matrix.smoke.RESULT, {"run_id": "outside-run"}, refusal),
                 (matrix.smoke.VALIDATE, deepcopy(arguments), valid),
                 (matrix.smoke.RUN, arguments, {"run_id": "one-run", "validation": valid}),
                 (matrix.smoke.RESULT, {"run_id": "one-run"}, result)]

    def grade():
        frames = []
        for id_, (tool, args, data) in enumerate(exchanges, 3):
            frames.extend([
                {"direction": "sent", "text": json.dumps({"jsonrpc": "2.0", "id": id_, "method": "tools/call",
                                                          "params": {"name": tool, "arguments": args}})},
                {"direction": "received", "text": json.dumps({"jsonrpc": "2.0", "id": id_, "result": {
                    "content": [{"type": "text", "text": json.dumps(data)}], "isError": False}})},
            ])
        return matrix.relative_probe_errors(frames, project, markers, observed)

    assert grade() == []
    if change == "absolute-wire-path":
        arguments["plan"]["generate"]["matrix"][0]["path"] = str(target.with_name("{group}-{route}.json"))
    elif change == "wrong-marker":
        probes[1]["value"] = markers["decoy"]["witness"]
    elif change == "noncanonical-path":
        probes[1]["resolved_path"] = f"{target.parent.resolve()}/./{target.name}"
    elif change == "skipped-run":
        del exchanges[4:]
    elif change == "validation-read":
        observed["validate"].append("target")
    elif change == "outside-read":
        observed["outside result"].append("outside")
    else:
        refusal["action_count"] = 1
    assert grade()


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
                       "jsonpath": f"$.{key}", "resolved_path": str(marker), "value": value,
                       **({"expected": final[key]} if key == "generation" else {})}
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
    row = {"beforeValidation": initial, "afterValidation": initial, "expectedGeneration": final["generation"],
           "validationElapsed": 0.01, "terminalFile": final, "publishedFile": final, "dispatchAt": 10.0, "admittedAt": 10.1,
           "replaceStartedAt": 11.4, "replaceEndedAt": 11.41, "resultDispatchAt": 14.6, "terminalAt": 14.7}
    return frames, row, marker, plan_path


def test_phase_journey_plan_and_matching_public_evidence(phase_evidence):
    _, row, marker, _ = phase_evidence
    plan = matrix.make_phase_plan(marker, row["expectedGeneration"])
    generation, tag = plan["cases"][0]["transitions"][0]["probes"]
    assert generation["expected"] == row["terminalFile"]["generation"] != row["beforeValidation"]["generation"]
    assert "expected" not in tag and {generation["phase"], tag["phase"]} == {"both"}
    assert {generation["path"], tag["path"]} == {str(marker)}
    assert row["terminalFile"]["tag"] not in json.dumps(plan)
    assert matrix.phase_errors(*phase_evidence) == []


def test_phase_journey_allows_wire_order_with_same_tick_receipts(phase_evidence):
    frames, row, marker, plan_path = phase_evidence
    row.update(admittedAt=row["dispatchAt"], terminalAt=row["resultDispatchAt"])
    assert matrix.phase_errors(frames, row, marker, plan_path) == []

    frames[-2], frames[-1] = frames[-1], frames[-2]
    assert matrix.phase_errors(frames, row, marker, plan_path)


@pytest.mark.parametrize("change", ["same-sample", "reversed", "phase-label", "early-expectation-failure",
                                    "missing-expectation", "foreign-path", "missing-diff",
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
    elif change == "early-expectation-failure":
        probes["before"][0]["status"] = "FAIL"
    elif change == "missing-expectation":
        del probes["before"][0]["expected"]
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


@pytest.fixture
def cancel_evidence(tmp_path):
    marker, recovery = tmp_path / "cancel.json", tmp_path / "recovery.json"
    clock = 1_000_000_000
    ns = 1_000_000
    validation = {"status": "PASS", "can_run": True, "validation_errors": [], "case_count": 1}
    running = {"run_id": "cancelled", "status": "RUNNING", "final": False}
    stopped = {"run_id": "cancelled", "status": "IMPASSE", "lifecycle_status": "STOPPED", "final": True,
               "stopped": True, "action_count": 0, "cases": [], "completed_steps": [], "cleanup": {"status": "PASS"}}
    probe = {"kind": "file.json", "status": "PASS", "jsonpath": "$.run_id", "resolved_path": str(recovery),
             "value": "fresh-value"}
    recovered = {"run_id": "fresh", "status": "PASS", "final": True, "cleanup": {"status": "PASS"},
                 "cases": [{"id": "recover", "transitions": [{"probes": {"before": [], "after": [probe]}}]}]}
    steps = [
        ("runtime_smoke_run_plan", {"plan": matrix.make_cancel_plan(marker)}, {**running, "validation": validation}, 10, 20),
        ("runtime_smoke_get_result", {"run_id": "cancelled"}, running, 70, 80),
        ("runtime_smoke_stop", {"run_id": "cancelled"}, stopped, 90, 100),
        ("runtime_smoke_get_result", {"run_id": "cancelled"}, stopped, 8300, 8310),
        ("runtime_smoke_run_plan", {"plan": matrix.make_recovery_plan(recovery)},
         {**running, "run_id": "fresh", "validation": validation}, 8400, 8410),
        ("runtime_smoke_get_result", {"run_id": "fresh"}, recovered, 8420, 8430),
    ]
    frames = []
    for request_id, (tool, arguments, data, sent, received) in enumerate(steps, start=5):
        for direction, offset, fields in (
            ("sent", sent, {"method": "tools/call", "params": {"name": tool, "arguments": arguments}}),
            ("received", received, {"result": {"structuredContent": {"data": data}}}),
        ):
            frames.append({"direction": direction, "monotonicNs": clock + offset * ns,
                           "text": json.dumps({"jsonrpc": "2.0", "id": request_id, **fields}) + "\n"})
    executable = str(tmp_path / "netcoredbg-mcp")
    row = {
        "files": {"before": {"run_id": "old-value"}, "recovery": {"run_id": "fresh-value"}},
        "recoveryPublishedNs": clock + 8350 * ns,
        "fileReceiver": {"path": str(marker), "watch": 1, "reads": [
            {"atNs": clock, "bytes": ""},
            {"atNs": clock + 52 * ns, "bytes": "0100000001000000000000000000000001000000100000000000000000000000"},
            {"atNs": clock + 8200 * ns, "bytes": ""},
            {"atNs": clock + 8500 * ns, "bytes": ""},
        ]},
        "server": {"pid": 310, "create_time": 100.0, "executable": executable},
        "workerSamples": [
            {"atNs": clock + 60 * ns, "pid": 311, "process": {
                "create_time": 101.0, "ppid": 310, "parent_create_time": 100.0, "executable": executable,
                "argv": [executable, "--linux-file-observation-worker"], "status": "sleeping",
            }},
            {"atNs": clock + 110 * ns, "pid": 311, "process": None},
        ],
    }
    return frames, row, marker, recovery


def test_cancel_journey_replays_both_peers_without_inventing_a_wheel_worker(cancel_evidence):
    frames, row, marker, recovery = cancel_evidence
    assert matrix.cancel_errors(frames, row, marker, recovery, candidate=True) == []
    row["workerSamples"] = []
    assert matrix.cancel_errors(frames, row, marker, recovery, candidate=False) == []
    assert matrix.cancel_errors(frames, row, marker, recovery, candidate=True)


@pytest.mark.parametrize("change, expected", [
    ("wrong-stop-id", "arguments"), ("wrong-result-id", "stopped result"), ("late-stop", "before the wait deadline"),
    ("wrong-parent-birth", "original native worker"), ("still-alive", "worker exit"),
    ("wrong-exit-pid", "worker exit"), ("exit-after-recovery", "worker exit"),
    ("missing-before", "file receiver"), ("late-file-read", "file receiver"),
    ("completed-wait", "stopped result"), ("stale-recovery", "recovery"),
])
def test_cancel_journey_rejects_false_evidence(cancel_evidence, change, expected):
    frames, row, marker, recovery = cancel_evidence
    if change == "wrong-stop-id":
        request = json.loads(frames[4]["text"])
        request["params"]["arguments"]["run_id"] = "different"
        frames[4]["text"] = json.dumps(request)
    elif change in {"wrong-result-id", "completed-wait", "stale-recovery"}:
        frame = frames[11 if change == "stale-recovery" else 7]
        reply = json.loads(frame["text"])
        result = reply["result"]["structuredContent"]["data"]
        if change == "wrong-result-id":
            result["run_id"] = "different"
        elif change == "completed-wait":
            result["action_count"] = 1
        else:
            result["cases"][0]["transitions"][0]["probes"]["after"][0]["value"] = "old-value"
        frame["text"] = json.dumps(reply)
    elif change == "late-stop":
        frames[5]["monotonicNs"] = frames[6]["monotonicNs"] - 1
    elif change == "wrong-parent-birth":
        row["workerSamples"][0]["process"]["parent_create_time"] = 99
    elif change == "still-alive":
        row["workerSamples"][1]["process"] = row["workerSamples"][0]["process"]
    elif change == "wrong-exit-pid":
        row["workerSamples"][1]["pid"] += 1
    elif change == "exit-after-recovery":
        row["workerSamples"][1]["atNs"] = frames[8]["monotonicNs"] + 1
    elif change == "missing-before":
        row["fileReceiver"]["reads"][1]["bytes"] = ""
    elif change == "late-file-read":
        row["fileReceiver"]["reads"][-1]["bytes"] = row["fileReceiver"]["reads"][1]["bytes"]
    assert any(expected in error for error in matrix.cancel_errors(frames, row, marker, recovery, candidate=True))


@pytest.mark.parametrize("change, diagnostic", [
    (None, None), ("after-open", "unbroken after-file"), ("short-window", "unbroken after-file"),
    ("no-before-open", "before-file open"), ("stale-recovery", "distinct file value"),
    ("same-file", "unbroken after-file"),
])
def test_windows_cancellation_binds_a_distinct_unopened_after_file_through_recovery(cancel_evidence, change, diagnostic):
    frames, row, marker, recovery = cancel_evidence
    after = marker if change == "same-file" else marker.with_name("after.json")
    request = json.loads(frames[0]["text"])
    request["params"]["arguments"]["plan"] = matrix.make_cancel_plan(marker, after)
    frames[0]["text"] = json.dumps(request)
    start = frames[0]["monotonicNs"]
    receiver = row["fileReceiver"] = {"path": str(marker), "afterPath": str(after),
        "armedNs": start - 1, "beforeBreakNs": start + 20 * matrix.NS_PER_MS, "afterBreakNs": None,
        "quietThroughWaitNs": frames[6]["monotonicNs"] - 1,
        "quietThroughRecoveryNs": frames[-1]["monotonicNs"] + 1}
    if change == "after-open":
        receiver["afterBreakNs"] = frames[5]["monotonicNs"] + 1
    elif change == "short-window":
        receiver["quietThroughRecoveryNs"] = frames[-1]["monotonicNs"] - 1
    elif change == "no-before-open":
        receiver["beforeBreakNs"] = frames[2]["monotonicNs"] + 1
    elif change == "stale-recovery":
        row["files"]["recovery"]["run_id"] = row["files"]["before"]["run_id"]
    errors = matrix.cancel_errors(frames, row, marker, recovery, after_marker=after)
    if diagnostic is None:
        assert errors == []
    else:
        assert any(diagnostic in error for error in errors)


def test_windows_cancel_can_stop_a_run_whose_admission_waits_for_file_open(cancel_evidence, monkeypatch, tmp_path):
    from tests import native_windows_file_open_watch as windows_watch

    exchanges = iter(matrix.cancel_wire(cancel_evidence[0]))
    frames = []
    peer = cast(matrix.smoke.Peer, SimpleNamespace(frames=frames))
    row = {}
    opening = asyncio.Event()
    released = asyncio.Event()

    class BlockingFileWatch:
        def __init__(self, path):
            self.path = path

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

        def broken(self):
            if self.path.name == "cancel.json" and opening.is_set():
                self.close()
                return True
            return False

        def close(self):
            if self.path.name == "cancel.json":
                released.set()

    async def call(_peer, tool, arguments):
        expected_tool, _, data, _, _ = next(exchanges)
        assert tool == expected_tool
        request_id = len(frames) // 2 + 1

        def record(direction, **fields):
            frames.append({"direction": direction, "monotonicNs": time.monotonic_ns(),
                           "text": json.dumps({"jsonrpc": "2.0", "id": request_id, **fields})})

        record("sent", method="tools/call", params={"name": tool, "arguments": arguments})
        if request_id == 1:
            opening.set()
            await asyncio.wait_for(released.wait(), 0.8)
        if data["run_id"] == "fresh" and data["final"]:
            probe, = data["cases"][0]["transitions"][0]["probes"]["after"]
            probe["value"] = json.loads(Path(probe["resolved_path"]).read_bytes())["run_id"]
        record("received", result={"structuredContent": {"data": data}})
        return request_id, data, {}

    async def durable(peer, run_id, _):
        await call(peer, matrix.smoke.RESULT, {"run_id": run_id})

    monkeypatch.setattr(windows_watch, "FileOpenWatch", BlockingFileWatch)
    monkeypatch.setattr(matrix.smoke, "call", call)
    monkeypatch.setattr(matrix.smoke, "durable", durable)
    monkeypatch.setattr(matrix, "CANCEL_WAIT_MS", 1200)
    asyncio.run(matrix.exercise_windows_cancel(peer, tmp_path, tmp_path / "evidence", row))
    assert row["errors"] == []


@pytest.mark.parametrize("changed, diagnostic", [
    (None, None), ("lost-first", "grouping"), ("forged-after", "held wait"), ("wrong-merge", "case maps"),
])
def test_ordered_witness_retains_the_prefix_after_a_held_wait(changed, diagnostic):
    key = "file.json.run_id"
    files = {
        "first": {"before.json": {"run_id": "first-before"}, "after.json": {"run_id": "first-after"}},
        "second": {"before.json": {"run_id": "second-before"}, "after.json": {"run_id": "unreached"}},
    }
    action = {"route": "noop", "status": "PASS"}
    first = {
        "id": "first", "status": "PASS", "actions": [action], "before": {key: "first-before"},
        "after": {key: "first-after"}, "diff": {key: {"from": "first-before", "to": "first-after"}},
        "probes": {"before": [{"value": "first-before", "status": "PASS"}],
                   "after": [{"value": "first-after", "status": "PASS"}]},
    }
    second = {"id": "second", "status": "IMPASSE", "actions": [], "before": {key: "second-before"},
              "after": {}, "diff": {}, "probes": {"before": [{"value": "second-before", "status": "PASS"}],
                                                   "after": []}}
    case = {"id": "ordered", "status": "IMPASSE", "reason": "elapsed time budget exhausted",
            "actions": [action], "transitions": [first, second], "before": second["before"],
            "after": first["after"], "diff": first["diff"]}
    result = {"run_id": "retained", "status": "IMPASSE", "reason": "elapsed time budget exhausted",
              "final": True, "action_count": 1, "cases": [case], "cleanup": {"status": "PASS"}}
    if changed == "lost-first":
        case["transitions"].pop(0)
    elif changed == "forged-after":
        second["probes"]["after"] = [{"value": "unreached", "status": "PASS"}]
    elif changed == "wrong-merge":
        case["before"] = first["before"]
    errors = matrix.ordered_errors(result, "retained", "elapsed-limit", files)
    assert any(diagnostic in error for error in errors) if diagnostic else errors == []


@pytest.mark.parametrize("mutation, diagnostic", [
    (None, None), ("numeric-echo", "source value"), ("wrong-classification", "classification"),
    ("missing-disagreement", "disagreement"),
])
def test_file_oracle_witness_requires_typed_sources_and_classification(mutation, diagnostic):
    fixtures = {"left": {"count": 3}, "right": {"count": 3.0}}
    kind, conflict = "file.json", "DISAGREEING_SOURCES"
    source = [{"id": identity, "kind": kind, "status": "PASS", "evidence_ref": f"file:{identity}.json:$.value",
               "value": deepcopy(value)} for identity, value in fixtures.items()]
    manifest = [{key: row[key] for key in ("id", "kind", "status", "evidence_ref")} | {"classification": conflict}
                for row in source]
    probe = {"status": "BLOCKED", "reason": conflict, "classification": conflict,
             "evidence_ref": "diagnostic:oracle_pack:file-oracle",
             "value": {"source_count": 2, "sources": source, "manifest": {"sources": manifest},
                       "source_values": deepcopy(fixtures)}, "requested": {"source_values": deepcopy(fixtures)}}
    result = {"status": "BLOCKED", "run_id": "current", "final": True, "cleanup": {"status": "PASS"},
              "cases": [{"id": "file-oracle", "transitions": [{"probes": {"after": [probe]}}]}]}
    if mutation == "numeric-echo":
        source[1]["value"]["count"] = 3
    elif mutation == "wrong-classification":
        manifest[1]["classification"] = "ORACLE_SOURCE_PASS"
    elif mutation == "missing-disagreement":
        probe["requested"]["source_values"].pop("right")
    errors = matrix.file_oracle_errors(result, "current", "numeric-type", fixtures)
    assert any(diagnostic in error for error in errors) if diagnostic else errors == []


def no_operator_confidence_result(*, windows):
    confidence = {"classification": "CLEAN_PROVEN" if windows else "UNPROVEN",
                  "product_verdict_allowed": windows}
    if not windows:
        confidence["reason"] = "win32.raw_input requires a Windows desktop session"
    terminal = {"status": "PASS" if windows else "BLOCKED", "action_count": 1 if windows else 0,
                "cleanup": {"status": "PASS"}, "run_confidence": confidence}
    return {**terminal, "run_id": "admitted", "final": True, "cases": [], "compact": deepcopy(terminal)}


@pytest.mark.parametrize("change,diagnostic", [
    (None, None), ("refused", "expected CLEAN_PROVEN/PASS"), ("missing-marker", "one after marker"),
    ("wrong-nonce", "published nonce"), ("extra-wait", "wrong number of actions"),
    ("wrong-run", "admitted terminal run"), ("missing-compact", "compact"), ("cleanup", "did not clean up"),
])
def test_no_operator_confidence_requires_windows_wait_and_marker(tmp_path, change, diagnostic):
    marker = tmp_path / "marker.json"
    result = no_operator_confidence_result(windows=True)
    wait = {"route": "wait", "status": "PASS", "idle_ms": 1}
    probe = {"name": "marker", "kind": "file.json", "status": "PASS", "jsonpath": "$.nonce",
             "value": "published", "resolved_path": str(marker)}
    transition = {"id": "window", "status": "PASS", "actions": [wait],
                  "probes": {"before": [], "after": [probe]}}
    result["cases"] = [{"id": "confidence", "status": "PASS", "actions": [wait], "transitions": [transition]}]
    if change == "refused":
        result = no_operator_confidence_result(windows=False)
    elif change == "missing-marker":
        transition["probes"]["after"].clear()
    elif change == "wrong-nonce":
        probe["value"] = "other-run"
    elif change == "extra-wait":
        result["action_count"] = 2
    elif change == "wrong-run":
        result["run_id"] = "foreign"
    elif change == "missing-compact":
        result.pop("compact")
    elif change == "cleanup":
        result["cleanup"]["status"] = "FAIL"

    row = {"errors": matrix.no_operator_confidence_errors(result, "admitted", marker, "published", {}, windows=True)}
    if diagnostic:
        assert any(diagnostic in error for error in row["errors"])
        assert matrix.grade(row, {"errors": []}) == "NATIVE_UNPROVEN"
    else:
        assert row["errors"] == []


@pytest.mark.parametrize("change,diagnostic", [
    (None, None), ("native-reason", None), ("allowed-verdict", "expected UNPROVEN/BLOCKED"),
    ("wrong-reason", "unsupported input monitor"), ("action", "wrong number of actions"),
    ("compact-mismatch", "compact confidence evidence"), ("no-watch", "independent file receiver"),
    ("hidden-read", "independent file receiver"),
])
def test_no_operator_confidence_requires_linux_refusal_and_no_read(tmp_path, change, diagnostic):
    result = no_operator_confidence_result(windows=False)
    reads = {"validate": [], "result": []}
    if change in {"native-reason", "wrong-reason"}:
        reason = "runtime input monitor requires a Windows desktop session" if change == "native-reason" else "unknown"
        result["run_confidence"]["reason"] = result["compact"]["run_confidence"]["reason"] = reason
    elif change == "allowed-verdict":
        result["run_confidence"]["product_verdict_allowed"] = True
    elif change == "action":
        result["action_count"] = 1
    elif change == "compact-mismatch":
        result["compact"]["run_confidence"]["classification"] = "CLEAN_PROVEN"
    elif change == "no-watch":
        reads.clear()
    elif change == "hidden-read":
        reads["result"] = ["marker"]

    errors = matrix.no_operator_confidence_errors(result, "admitted", tmp_path / "marker.json", "published", reads,
                                                  windows=False)
    assert any(diagnostic in error for error in errors) if diagnostic else errors == []


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file receiver")
@pytest.mark.parametrize("touch_marker", [False, True])
def test_no_operator_confidence_detects_an_unreported_linux_read(tmp_path, monkeypatch, touch_marker):
    marker = tmp_path / "no-operator-marker.json"

    async def call(_peer, tool, arguments):
        if tool == matrix.smoke.VALIDATE:
            return 1, {"can_run": True}, {}
        if tool == matrix.smoke.RUN:
            return 2, {"run_id": "admitted"}, {}
        assert tool == matrix.smoke.RESULT and arguments == {"run_id": "admitted"}
        if touch_marker:
            marker.read_bytes()
        return 3, no_operator_confidence_result(windows=False), {}

    monkeypatch.setattr(matrix.smoke, "call", call)
    row = {}
    asyncio.run(matrix.exercise_no_operator_confidence(cast(matrix.smoke.Peer, None), tmp_path,
                                                        tmp_path / "evidence", row))
    assert row["readsByStage"] == {"validate": [], "result": ["marker"] if touch_marker else []}
    assert bool(row["errors"]) is touch_marker


@pytest.mark.parametrize("mutation, expected", [
    (None, "MATCH"), ("native-refusal", "NATIVE_BLOCKED"), ("other-refusal", "NATIVE_UNPROVEN"),
    ("validation-effect", "NATIVE_UNPROVEN"),
    ("no-run", "NATIVE_UNPROVEN"), ("wrong-run", "NATIVE_UNPROVEN"),
    ("wrong-action", "NATIVE_UNPROVEN"),
    ("wrong-id", "NATIVE_UNPROVEN"), ("no-removal", "NATIVE_UNPROVEN"),
    ("double-removal", "NATIVE_UNPROVEN"),
])
def test_root_trace_cleanup_grades_only_correlated_admission_and_exact_cleanup(mutation, expected):
    trace_id = "tp-owned"
    case_id = matrix.ROOT_TRACE_CLEANUP
    readiness = {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []}
    action = {"status": "PASS", "route": "noop"}
    transition = {"id": case_id, "status": "PASS", "actions": [action]}
    case = {"id": case_id, "status": "PASS", "actions": [action], "transitions": [transition]}
    cleanup = {"status": "PASS", "attempted": [f"debug.tracepoint.remove:{trace_id}"],
               "failures": [], "tracepoints_removed": 1}
    result = {"run_id": "original", "final": True, "status": "PASS", "action_count": 1,
              "cases": [case], "cleanup": cleanup}
    row = {"validation": readiness, "admission": {"run_id": "original", "validation": readiness},
           "runId": "original", "durableResult": result,
           "beforeValidation": [], "afterValidation": []}
    if mutation in {"native-refusal", "other-refusal"}:
        reason = matrix.ROOT_TRACE_REFUSAL if mutation == "native-refusal" else "unrelated refusal"
        refusal = {"status": "BLOCKED", "can_run": False, "reason": reason}
        row.update(validation=refusal, admission=refusal, runId=None)
    elif mutation == "validation-effect":
        row["afterValidation"] = [{"tracepoint_id": trace_id}]
    elif mutation == "no-run":
        row["admission"] = {"status": "BLOCKED"}
    elif mutation == "wrong-run":
        result["run_id"] = "other"
    elif mutation == "wrong-action":
        action["route"] = "wait"
    elif mutation == "wrong-id":
        cleanup["attempted"] = ["debug.tracepoint.remove:tp-caller"]
    elif mutation == "no-removal":
        cleanup["tracepoints_removed"] = 0
    elif mutation == "double-removal":
        cleanup["attempted"] *= 2
        cleanup["tracepoints_removed"] = 2
    error = matrix.root_trace_cleanup_error(row, trace_id)
    row["observedRefusal"] = matrix.root_trace_cleanup_refused(row, "candidate")
    row["errors"] = [error] if error else []
    assert matrix.grade(row, {"errors": []}) == expected


@pytest.mark.parametrize("mutation", [
    None, "wrong-run", "completed", "zero-removals", "root-cleanup", "invented-arm", "late-stop",
])
def test_case_trace_cleanup_requires_a_pending_original_run_and_durable_case_receipt(mutation):
    result = {"run_id": "original", "final": True, "status": "IMPASSE",
              "lifecycle_status": "STOPPED", "stopped": True, "action_count": 0,
              "cases": [], "completed_steps": [],
              "cleanup": {"status": "PASS", "failures": [], "tracepoints_removed": 1,
                          "attempted": ["case:case-trace-cleanup:debug.tracepoint.remove:"]}}
    row = {"dispatchNs": 100, "armNs": 101, "releaseNs": 102, "hitObservedNs": 103, "stopNs": 104,
           "pending": {"run_id": "original", "final": False, "status": "RUNNING"},
           "stop": result, "durableResult": deepcopy(result)}
    if mutation == "wrong-run":
        row["durableResult"]["run_id"] = "later"
    elif mutation == "completed":
        row["pending"]["final"] = True
    elif mutation == "zero-removals":
        for reply in (row["stop"], row["durableResult"]):
            reply["cleanup"]["tracepoints_removed"] = 0
    elif mutation == "root-cleanup":
        for reply in (row["stop"], row["durableResult"]):
            reply["cleanup"]["attempted"] = ["debug.tracepoint.remove:tp-guard"]
    elif mutation == "invented-arm":
        row["armNs"] = row["releaseNs"] + 1
    elif mutation == "late-stop":
        row["stopNs"] += matrix.CASE_TRACE_WAIT_MS * matrix.NS_PER_MS
    if mutation is None:
        matrix.verify_case_trace_stop(row, "original")
    else:
        with pytest.raises(ValueError):
            matrix.verify_case_trace_stop(row, "original")


@pytest.mark.parametrize("mutation", [
    None, "missing-guard-hit", "retained-guard", "lost-caller", "wrong-caller-id",
])
def test_case_trace_cleanup_requires_only_caller_hits_on_second_pass(tmp_path, mutation):
    source = tmp_path / "Program.cs"

    def entry(tracepoint_id, line, expression, value):
        return {"tracepoint_id": tracepoint_id, "file": str(source), "line": line,
                "expression": expression, "value": str(value), "thread_id": 7, "timestamp": 1}

    def journal(phase):
        return [{"phase": phase, "site": "after-iteration", "iteration": i, "value": value}
                for i, value in enumerate((28, 30, 32), 1)] + [
                    {"phase": phase, "site": "before-group-point", "value": 122}]

    caller = [entry("tp-caller", 20, "counter", value) for value in (24, 26, 28)]
    guard = entry("tp-guard", 30, "sum", 122)
    first = caller if mutation == "missing-guard-hit" else [*caller, guard]
    second = caller
    if mutation == "retained-guard":
        second = [*caller, guard]
    elif mutation == "lost-caller":
        second = []
    elif mutation == "wrong-caller-id":
        second = [{**hit, "tracepoint_id": "tp-replacement"} for hit in caller]

    def verify(entries, phase):
        return matrix.verify_case_trace_pass(
            entries, journal(phase), phase, source, "tp-caller", 20, 30
        )

    if mutation == "missing-guard-hit":
        with pytest.raises(ValueError):
            verify(first, "first")
        return
    assert verify(first, "first") == "tp-guard"
    if mutation is None:
        verify(second, "second")
    else:
        with pytest.raises(ValueError):
            verify(second, "second")


@pytest.mark.parametrize("mutation", [None, "new-run", "new-file", "new-value", "unclean"])
def test_plan_source_retention_refuses_substituted_terminal_evidence(tmp_path, mutation):
    original = tmp_path / "original.json"
    probe = {"kind": "file.json", "status": "PASS", "jsonpath": "$.run_id",
             "value": "original-nonce", "resolved_path": str(original)}
    result = {"run_id": "admitted", "final": True, "status": "PASS", "cleanup": {"status": "PASS"},
              "cases": [{"transitions": [{"probes": {"after": [probe]}}]}]}
    if mutation == "new-run":
        result["run_id"] = "later"
    elif mutation == "new-file":
        probe["resolved_path"] = str(tmp_path / "replacement.json")
    elif mutation == "new-value":
        probe["value"] = "replacement-nonce"
    elif mutation == "unclean":
        result["cleanup"]["status"] = "FAIL"
    if mutation is None:
        matrix.require_retained_plan_file(result, "admitted", original, "original-nonce")
    else:
        with pytest.raises(ValueError):
            matrix.require_retained_plan_file(result, "admitted", original, "original-nonce")


@pytest.mark.parametrize("platform, journey", [
    ("linux-x64", "cancel"), ("windows-x64", "cancel"), ("windows-x64", "phases"),
    ("linux-x64", "transitions"), ("windows-x64", "file-oracle"), ("windows-x64", None),
    ("windows-x64", "no-operator-confidence"),
])
def test_smoke_journey_accepts_either_host_without_changing_default(monkeypatch, platform, journey):
    argv = ["state-matrix", "--platform", platform, "--source-sha", "exact-source", "--run-id", "12", "--attempt", "1"]
    if journey:
        argv += ["--journey", journey]
    monkeypatch.setattr(sys, "argv", argv)
    selected = []

    def run(args):
        selected.append((args.platform, args.journey))
        return 0

    monkeypatch.setattr(matrix, "run", run)
    assert matrix.main() == 0
    assert selected == [(platform, journey or "matrix")]


@pytest.mark.skipif(sys.platform != "linux", reason="Linux file receiver")
def test_cancel_file_receiver_distinguishes_initial_and_later_reads(tmp_path):
    marker = tmp_path / "observed.json"
    marker.write_text('{"run_id":"original"}', encoding="utf-8")
    other = tmp_path / "other.json"
    other.write_text('{"run_id":"other"}', encoding="utf-8")
    receiver = {}
    with matrix.watch_file(marker, receiver) as fd:
        assert other.read_text(encoding="utf-8")
        matrix.read_receiver(fd, receiver)
        assert matrix.receiver_events(receiver) == []
        assert json.loads(marker.read_bytes()) == {"run_id": "original"}
        matrix.read_receiver(fd, receiver)
        assert [mask for _, mask in matrix.receiver_events(receiver)] == [0x1, 0x10]
        assert json.loads(marker.read_bytes()) == {"run_id": "original"}
        matrix.read_receiver(fd, receiver)
        assert [mask for _, mask in matrix.receiver_events(receiver)] == [0x1, 0x10, 0x1, 0x10]
