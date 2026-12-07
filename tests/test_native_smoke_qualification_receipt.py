from __future__ import annotations

import json

import pytest

from tests import native_smoke_qualification_receipt as receipt


def wire_pair(ident, tool, args, data):
    return [
        {"direction": "sent", "jsonrpc": "2.0", "id": ident, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        {"direction": "received", "jsonrpc": "2.0", "id": ident,
         "result": {"content": [{"type": "text", "text": json.dumps({"data": data})}]}},
    ]


def test_probe_profile_reads_the_same_run_and_original_file(tmp_path):
    fixture = tmp_path / "probe-profiles"
    marker = fixture / "marker.json"
    receipt.pair.save(marker, {"run_id": "independent-file-value"})
    arguments = {"probe": {"kind": "file.json", "name": "sentinel", "path": str(marker),
                          "jsonpath": receipt.capture.plans.EXPRESSION}}
    observed = {"status": "PASS", "kind": "file.json", "name": "sentinel", "resolved_path": str(marker),
                "jsonpath": receipt.capture.plans.EXPRESSION, "value": "independent-file-value"}
    action = {"route": "noop", "status": "PASS"}
    terminal = {"run_id": "actual-run", "status": "PASS", "final": True, "action_count": 1,
                "cleanup": {"status": "PASS"}, "cases": [{"id": "run_probe", "status": "PASS", "actions": [action],
                "transitions": [{"id": "probe", "status": "PASS", "actions": [action],
                                  "probes": {"before": [], "after": [observed]}}]}]}
    start = {"run_id": "actual-run", "status": "RUNNING", "final": False, "run_created": True,
             "probe": {"kind": "file.json", "name": "sentinel"},
             "generated_plan": {"schema": receipt.probe.SCHEMA, "plan_name": "run-probe-sentinel", "case_count": 1,
                                "transition_count": 1, "action_kind": "ui.noop", "probe_kind": "file.json",
                                "probe_name": "sentinel", "probe_phase": "after"},
             "validation": {"status": "PASS", "can_run": True, "validation_errors": [], "case_count": 1}}
    rows = {"rows": {"probe-profiles": {"calls": {"default-run": 7, "default-run-result": 9},
            "runIds": {"default-run": "actual-run"}, "markers": {"default-run": {"artifact": marker.name,
            "path": str(marker), "value": "independent-file-value"}}}}}

    def replay(result_run):
        (tmp_path / "frames.json").write_text(json.dumps([*wire_pair(7, receipt.probe.RUN_PROBE, arguments, start),
                *wire_pair(9, receipt.capture.plans.RESULT, {"run_id": result_run}, terminal)]), encoding="utf-8")
        return receipt.probe_profile(tmp_path, rows, "default-run", receipt.probe.RUN_PROBE)

    assert replay("actual-run")["effect"]["sha256"] == receipt.pair.sha256(marker)
    with pytest.raises(ValueError, match="original arguments"):
        replay("substituted-run")
    marker.write_text(json.dumps({"run_id": "copied-file-value"}), encoding="utf-8")
    with pytest.raises(ValueError, match="original file value"):
        replay("actual-run")


def test_frozen_reference_rejects_a_substituted_archive_before_reading_it(tmp_path):
    archive = tmp_path / "16027952377.zip"
    archive.write_bytes(b"different content under the original artifact name")
    with pytest.raises(ValueError, match="frozen preflight archive digest differs"):
        receipt.frozen_preflight(archive, tmp_path, {}, {})


def test_original_exchange_rejects_a_fresh_connection_or_duplicate_request():
    request, reply = wire_pair(5, receipt.probe.VALIDATE_PROBE, {"probe": {}}, {"can_run": True})
    for raw in ([request, request, reply], [request, {"direction": "sent", "method": "initialize"}, reply],
                [reply, request]):
        with pytest.raises(ValueError, match="ambiguous|connection"):
            receipt.Connection(raw).take(5, receipt.probe.VALIDATE_PROBE)


def test_receipt_rejects_missing_and_duplicate_profiles_and_criteria():
    for inventory in (receipt.profile_inputs(), receipt.CRITERIA):
        rows = [{"id": ident, "observed": "observed", "request": {"id": ident},
                 "reference": {"case": ident}, "actual": {"case": ident}} for ident in inventory]
        receipt.row_sets(rows, inventory)
        for substituted in (rows[1:], [*rows[:-1], rows[0]]):
            with pytest.raises(ValueError, match="missing or duplicate"):
                receipt.row_sets(substituted, inventory)


def test_worker_reports_cannot_be_carried_to_another_job_or_bypass_natural_cleanup(tmp_path):
    identity = {"card": "NCD-044", "sourceSha": "a" * 40, "platform": "linux-x64", "jobId": 19, "runId": 4,
                "attempt": 2, "packageSha256": "a" * 64, "hostSha256": "b" * 64}
    folder = tmp_path / "candidate"
    receipt.pair.save(folder / "observations.json", {"issues": []})
    receipt.pair.save(folder / "frames.json", wire_pair(5, receipt.probe.VALIDATE_PROBE, {}, {"can_run": True}))
    report = {**identity, "scenario": "probe", "side": "candidate", "error": None, "members": receipt.members(folder),
              "processFamily": {"observerPid": 33, "kind": "child-subreaper", "waitStatus": "ECHILD"}}
    scenarios = {"probe": {"sides": {"candidate": {"workerExit": 0, "issues": [], "rowErrors": {},
                 "evidence": "candidate", "worker": "worker.json"}}}}
    receipt.pair.save(tmp_path / "worker.json", report)
    assert receipt.peer_cell(tmp_path, identity, scenarios, "probe", "candidate")[0] == folder
    for key, value in {"card": "NCD-045", "sourceSha": "b" * 40, "platform": "windows-x64", "jobId": 22,
                       "attempt": 3, "runId": 5, "packageSha256": "c" * 64}.items():
        with pytest.raises(ValueError, match="identity"):
            receipt.peer_cell(tmp_path, {**identity, key: value}, scenarios, "probe", "candidate")
    (tmp_path / "worker.json").write_text(json.dumps({**report, "processFamily": {
        **report["processFamily"], "waitStatus": "child-live"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="cleanup"):
        receipt.peer_cell(tmp_path, identity, scenarios, "probe", "candidate")
    (tmp_path / "worker.json").write_text(json.dumps(report), encoding="utf-8")
    (folder / "observations.json").write_text(json.dumps({"issues": [], "substitute": "copied from another process"}), encoding="utf-8")
    with pytest.raises(ValueError, match="original members"):
        receipt.peer_cell(tmp_path, identity, scenarios, "probe", "candidate")
