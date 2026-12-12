from pathlib import Path

import pytest

from tests import native_smoke_plan_files as smoke


def test_cleanup_preserves_the_original_failure_and_each_release_outcome():
    with pytest.raises(ValueError, match="original refusal") as problem:
        try:
            raise ValueError("original refusal")
        finally:
            with smoke.cleanup_step("stop run"):
                raise TimeoutError("sensitive stop detail")
            with smoke.cleanup_step("retire debugger"):
                raise OSError("sensitive host detail")
    assert problem.value.__notes__ == ["stop run: TimeoutError", "retire debugger: OSError"]


def test_process_inspection_failure_keeps_the_original_result_and_only_safe_notes():
    import psutil

    with pytest.raises(ValueError, match="original refusal") as problem:
        try:
            raise ValueError("original refusal")
        finally:
            with smoke.cleanup_step("inspect receiver"):
                raise psutil.AccessDenied(pid=429, msg="sensitive diagnostic")
    assert problem.value.__notes__ == ["inspect receiver: AccessDenied"]
    with pytest.raises(psutil.AccessDenied):
        with smoke.cleanup_step("inspect receiver"):
            raise psutil.AccessDenied(pid=429)


def test_failed_teardown_without_prior_failure_is_a_failure():
    with pytest.raises(TimeoutError):
        with smoke.cleanup_step("close client"):
            raise TimeoutError()


def test_asyncio_timeout_keeps_the_original_failure_on_python_310():
    import asyncio

    with pytest.raises(ValueError, match="original refusal") as problem:
        try:
            raise ValueError("original refusal")
        finally:
            with smoke.cleanup_step("close client"):
                raise asyncio.TimeoutError()
    assert problem.value.__notes__ == ["close client: TimeoutError"]
    with pytest.raises(asyncio.TimeoutError):
        with smoke.cleanup_step("close client"):
            raise asyncio.TimeoutError()


def test_unconfirmed_input_release_is_its_own_signal():
    assert issubclass(smoke.InputReleaseUnconfirmed, RuntimeError)
    assert not issubclass(smoke.InputReleaseUnconfirmed, (ValueError, TimeoutError))
    with pytest.raises(smoke.InputReleaseUnconfirmed):
        with smoke.cleanup_step("check input release"):
            raise smoke.InputReleaseUnconfirmed("shared input was not released")


def test_exact_plan_source_is_required_for_admitted_file(tmp_path: Path):
    source = smoke.plan_source(tmp_path / "plan.yaml", "yaml")
    reply = {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []}
    assert smoke.validation_error({**reply, "plan_source": source}, source) is None
    assert smoke.validation_error(reply, source)
    assert smoke.validation_error({**reply, "plan_source": {**source, "format": "json"}}, source)
    assert smoke.validation_error({**reply, "plan_source": source, "run_id": "early"}, source)
    assert smoke.validation_error({**reply, "plan_source": source}, None)


def test_outside_refusal_cannot_be_replaced_by_unrelated_failure(tmp_path: Path):
    source = smoke.plan_source(tmp_path / "outside.json", "json")
    reason = "plan_path validation failed"
    reply = {"status": "INVALID_SETUP", "can_run": False, "plan_source": source}
    denied = {**reply, "validation_errors": [f"{reason}: outside project root"]}
    assert smoke.validation_error(denied, source, reason) is None
    assert smoke.validation_error({**denied, "active_run_id": "unexpected"}, source, reason)
    assert smoke.validation_error({**reply, "validation_errors": ["JSON parse failed"]}, source, reason)
    assert smoke.validation_error({**denied, "plan_source": None}, source, reason)


@pytest.mark.parametrize("field, wrong", [("status", "FAIL"), ("value", "copied-from-plan"),
                                           ("jsonpath", "$.other"), ("resolved_path", "other.json")])
def test_durable_result_requires_the_actual_file_observation(tmp_path: Path, field, wrong):
    marker = tmp_path / "sentinel.json"
    value = "observed-only-on-disk"
    probe = {"kind": "file.json", "status": "PASS", "value": value,
             "resolved_path": str(marker), "jsonpath": "$.run_id"}
    reply = {"status": "PASS", "final": True, "run_id": "saved-id", "cleanup": {"status": "PASS"},
             "cases": [{"transitions": [{"probes": {"before": [], "after": [probe]}}]}]}
    assert smoke.result_error(reply, "saved-id", marker, value) is None
    assert smoke.result_error({**reply, "final": False}, "saved-id", marker, value)
    assert smoke.result_error(reply, "other-id", marker, value)
    assert smoke.result_error({**reply, "cleanup": {"status": "FAIL"}}, "saved-id", marker, value)
    probe[field] = wrong
    assert smoke.result_error(reply, "saved-id", marker, value)


def test_negative_row_with_only_one_refusal_is_a_compatibility_gap():
    native = {"error": None}
    reference = {"error": "expected INVALID_SETUP; got a durable run"}
    assert smoke.compare_row(native, reference) == "COMPATIBILITY_GAP"
    assert smoke.compare_row(native, native) == "MATCH"
    assert smoke.compare_row(reference, reference) == "UNPROVEN"
    assert smoke.compare_row(native, None) == "UNPROVEN"

def test_restore_validation_requires_zero_cases_and_no_run(tmp_path: Path):
    source = smoke.plan_source(tmp_path / "restore.json", "json")
    admitted = {"status": "PASS", "can_run": True, "case_count": 0, "validation_errors": [], "plan_source": source}
    assert smoke.validation_error(admitted, source, case_count=0) is None
    assert smoke.validation_error({**admitted, "case_count": 1}, source, case_count=0)
    assert smoke.validation_error({**admitted, "run_created": True}, source, case_count=0)


def test_restore_receipt_requires_code_point_counts_and_cleanup_order(tmp_path: Path):
    files = {name: tmp_path / name for name in ("created", "restored", "baseline")}
    restored_path = str(files["restored"])
    step = {"phase": "step", "name": "fixture.restore", "status": "PASS", "result": {
        "status": "PASS", "path": str(files["created"]), "source": "baseline_text", "char_count": 2, "byte_count": 6,
    }}
    restored = [
        {"status": "PASS", "path": restored_path, "source": "baseline_text", "char_count": 10, "byte_count": 11},
        {"status": "PASS", "path": restored_path, "source": "baseline_file", "char_count": 16, "byte_count": 19,
         "baseline_file": str(files["baseline"])},
    ]
    cleanup = {"status": "PASS", "failures": [], "restored_files": restored,
               "attempted": [f"restore_file:{restored_path}"] * 2}
    result = {"status": "PASS", "lifecycle_status": "PASS", "run_id": "original", "final": True,
              "action_count": 1, "failed_assertions": [], "completed_steps": [step], "cleanup": cleanup}
    assert smoke.restore_result_error(result, "original", files, outside=False) is None
    assert smoke.restore_result_error(result, "other", files, outside=False)
    assert smoke.restore_result_error({**result, "cleanup": {**cleanup, "restored_files": restored[::-1]}},
                                      "original", files, outside=False)
    assert smoke.restore_result_error({**result, "cleanup": {**cleanup, "attempted": cleanup["attempted"][:1]}},
                                      "original", files, outside=False)
    step["result"]["char_count"] = 3
    assert smoke.restore_result_error(result, "original", files, outside=False)


def test_outside_restore_requires_a_final_path_refusal_before_any_action(tmp_path: Path):
    outside = tmp_path / "outside.txt"
    files = {"outside": outside}
    cleanup = {"status": "PASS", "failures": [], "attempted": ["runtime_smoke_reset"], "restored_files": []}
    result = {"status": "FAIL", "lifecycle_status": "FAIL", "final": True, "run_id": "original", "action_count": 0,
              "failed_assertions": [], "completed_steps": [], "cleanup": cleanup,
              "validation_errors": [f"steps[1].path validation failed: Restore path outside project root: {outside}"]}
    assert smoke.restore_result_error(result, "original", files, outside=True) is None
    for wrong in ({"action_count": 1}, {"final": False}, {"validation_errors": ["unsupported operation"]}):
        assert smoke.restore_result_error({**result, **wrong}, "original", files, outside=True)


def test_restore_snapshot_detects_early_and_outside_writes(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    _, files = smoke.make_restore_inputs(project, evidence)
    before = smoke.restore_snapshot(files, evidence, "before")
    assert before["earlier"] is None
    assert before["outside"] is not None
    files["earlier"].write_bytes(b"unexpected action")
    files["outside"].write_bytes(b"unexpected overwrite")
    after = smoke.restore_snapshot(files, evidence, "after")
    assert smoke.restore_bytes_error(after, before, "after") == "after: unexpected file bytes or presence for earlier, outside"
    assert (evidence / "before-outside.bin").read_bytes() == b"harness-owned outside sentinel"
    assert (evidence / "after-outside.bin").read_bytes() == b"unexpected overwrite"


def test_v2_restore_requires_the_baseline_receipt_and_restored_json_value(tmp_path: Path):
    destination = tmp_path / "destination.json"
    content = '{"run_id": "é😀"}'.encode("utf-8")
    step = {"id": "restore", "kind": "fixture.restore", "status": "PASS", "result": {
        "status": "PASS", "path": str(destination), "source": "baseline_file", "char_count": 16, "byte_count": 20,
    }}
    probe = {"kind": "file.json", "status": "PASS", "value": "é😀", "jsonpath": "$.run_id",
             "resolved_path": str(destination)}
    reply = {"status": "PASS", "final": True, "run_id": "saved-id", "cleanup": {"status": "PASS"},
             "action_count": 0, "baseline": {"status": "PASS", "steps": [step]},
             "cases": [{"transitions": [{"probes": {"before": [], "after": [probe]}}]}]}
    assert smoke.restore_v2_result_error(reply, "saved-id", "restore", destination, content, outside=False) is None
    assert smoke.restore_v2_result_error({**reply, "baseline": None}, "saved-id", "restore", destination,
                                         content, outside=False)
    probe["value"] = "stale-destination-value"
    assert smoke.restore_v2_result_error(reply, "saved-id", "restore", destination, content, outside=False)


def test_v2_outside_restore_requires_a_durable_baseline_failure_and_no_cases(tmp_path: Path):
    destination = tmp_path / "outside.json"
    step = {"id": "outside-restore", "kind": "fixture.restore", "status": "BLOCKED", "result": {
        "status": "BLOCKED", "reason": "Restore path outside project root",
    }}
    baseline = {"status": "BLOCKED", "failed_step_id": "outside-restore", "failed_step": step, "steps": [step]}
    reply = {"status": "INVALID_SETUP", "reason": "baseline setup failed", "final": True, "run_id": "saved-id",
             "cases": [], "action_count": 0, "cleanup": {"status": "PASS"}, "baseline": baseline}
    assert smoke.restore_v2_result_error(reply, "saved-id", "outside-restore", destination, b"{}", outside=True) is None
    for wrong in ({"baseline": None}, {"cases": [{}]}, {"run_id": "another-id"}, {"action_count": 1}):
        assert smoke.restore_v2_result_error({**reply, **wrong}, "saved-id", "outside-restore",
                                             destination, b"{}", outside=True)
    step["result"]["reason"] = "unsupported baseline step kind"
    assert smoke.restore_v2_result_error(reply, "saved-id", "outside-restore", destination, b"{}", outside=True)


@pytest.fixture
def restore_worker_evidence(tmp_path):
    executable = str(tmp_path / "netcoredbg-mcp-native")
    server = {"pid": 100, "create_time": 10.0, "executable": executable}
    child = {"pid": 101, "create_time": 11.0, "executable": executable, "parent": (100, 10.0), "role": "server"}
    witness = {**child, "ppid": 100, "argv": [executable, "--linux-file-observation-worker"],
               "status": "sleeping", "seenNs": 21,
               "exit": {"pid": 101, "create_time": None, "atNs": 22}}
    evidence = {"server": server, "windowNs": [20, 23], "children": [witness], "errors": []}
    return executable, [server, child], evidence


def test_v2_accepts_only_a_witnessed_worker_with_original_exit(restore_worker_evidence):
    executable, observed, evidence = restore_worker_evidence
    assert smoke.restore_worker_error(evidence, observed, Path(executable)) is None
    assert smoke.restore_worker_error({**evidence, "children": []}, observed[:1], Path(executable))
    assert smoke.restore_worker_error({**evidence, "errors": ["unclassified child"]}, observed, Path(executable))
    unrelated = {**observed[1], "pid": 102}
    assert smoke.restore_worker_error(evidence, [*observed, unrelated], Path(executable))


@pytest.mark.parametrize("change", [
    {"seenNs": 19}, {"seenNs": 24}, {"parent": (100, 9.0)}, {"ppid": 99},
    {"pid": 102}, {"create_time": 12.0}, {"executable": "other"}, {"role": "debugger"},
    {"argv": None}, {"argv": ["other", "--linux-file-observation-worker"]},
    {"argv": ["--linux-file-observation-worker"]}, {"status": "zombie"},
    {"exit": None}, {"exit": {"pid": 102, "create_time": None, "atNs": 22}},
    {"exit": {"pid": 101, "create_time": 11.0, "atNs": 22}},
    {"exit": {"pid": 101, "create_time": None, "atNs": 24}},
])
def test_v2_rejects_misattributed_worker_evidence(restore_worker_evidence, change):
    executable, observed, evidence = restore_worker_evidence
    worker, = evidence["children"]
    assert smoke.restore_worker_error({**evidence, "children": [{**worker, **change}]}, observed, Path(executable))


def test_v2_rejects_extra_worker_arguments_and_unproven_server(restore_worker_evidence):
    executable, observed, evidence = restore_worker_evidence
    worker, = evidence["children"]
    wrong_argv = {**worker, "argv": [*worker["argv"], "--other"]}
    assert smoke.restore_worker_error({**evidence, "children": [wrong_argv]}, observed, Path(executable))
    wrong_server = {**evidence["server"], "create_time": 9.0}
    assert smoke.restore_worker_error({**evidence, "server": wrong_server}, observed, Path(executable))
    assert smoke.restore_worker_error(evidence, observed, Path(executable).with_name("other"))
