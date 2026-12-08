import asyncio
import json
from pathlib import Path

import pytest

from .native_output_parity import (
    BEFORE,
    baseline_build_outputs,
    capture_cells,
    prepare_baseline_build,
    require_baseline_build_output,
    require_baseline_build_requests,
    require_unbuilt_baseline,
    read_v1_launch_result,
    read_v1_target_inputs,
    stock_launch_phase,
    require_bound_status,
    require_full_clear,
    require_limited_search,
    require_mixed_oracle,
    require_owned_cleanup,
    require_retired_checkpoint,
    require_v1_launch,
    require_v1_launch_lifetimes,
    require_v1_scope_breakpoint,
    require_v1_scope_result,
    require_v1_scope_modules,
    require_v2_preflight_output,
    require_v2_preflight_result,
)
from .native_smoke_app_diagnostics import (
    CONDITION,
    require_acquired,
    require_directory_poll_result,
    require_directory_poll_validation,
)


@pytest.mark.parametrize("defect", ["run identity", "action effect", "payload open"])
def test_directory_poll_validation_rejects_effects(defect):
    validation = {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []}
    require_directory_poll_validation(validation, [])
    opened = []
    if defect == "run identity":
        validation["active_run_id"] = "unexpected"
    elif defect == "action effect":
        validation["action_count"] = 1
    else:
        opened.append("diagnostic-c.json")
    with pytest.raises(ValueError, match="Validation"):
        require_directory_poll_validation(validation, opened)


@pytest.mark.parametrize("defect", ["run", "filename", "cursor", "marker", "manifest"])
def test_directory_poll_requires_original_result_and_elected_artifact(tmp_path, defect):
    directory = tmp_path / "reports"
    since = {"name": "diagnostic-a.json", "mtime_ns": 1_700_000_000_123_456_700}
    winner = {"path": str(directory / "diagnostic-c.json"), "mtime_ns": since["mtime_ns"],
              "document": {"observations": [{"kind": "app.snapshot", "status": "PASS", "value": "file-only"}]}}
    acquisition = {"path": str(directory), "pattern": "diagnostic-*.json", "since": since.copy(),
                   "timeout_ms": 0, "polls": 1, "observed": True, "matched_path": winner["path"],
                   "cursor": {"name": "diagnostic-c.json", "mtime_ns": winner["mtime_ns"]}}
    manifest = {"id": "app_diagnostics.poll", "classification": "APP_DIAGNOSTICS_OBSERVED",
                "status": "PASS", "artifact_path": "diagnostic-c.json"}
    value = {"poll": acquisition, "observations": [winner["document"]["observations"][0].copy()],
             "observation_count": 1, "manifest": {"sources": [manifest]}}
    result = {"status": "PASS", "action_count": 0, "cleanup": {"status": "PASS"}, "run_id": "original",
              "final": True, "cases": [{"transitions": [{"probes": {"after": [
                  {"kind": "app_diagnostics", "status": "PASS", "value": value},
              ]}}]}]}
    require_directory_poll_result(result, directory, since, run_id="original", winner=winner)
    if defect == "run":
        result["run_id"] = "replacement"
    elif defect == "filename":
        acquisition["matched_path"] = str(directory / "diagnostic-b.json")
    elif defect == "cursor":
        acquisition["cursor"]["mtime_ns"] += 100
    elif defect == "marker":
        value["observations"][0]["value"] = "runner substituted this"
    else:
        manifest["id"] = "app_diagnostics.wait_json"
    with pytest.raises(ValueError, match="Directory poll"):
        require_directory_poll_result(result, directory, since, run_id="original", winner=winner)


def test_directory_poll_stale_result_cannot_retain_the_equal_cursor_candidate(tmp_path):
    directory = tmp_path / "reports"
    since = {"name": "diagnostic-a.json", "mtime_ns": 1_700_000_000_123_456_700}
    reason = "diagnostic JSON not observed after since cursor"
    acquisition = {"path": str(directory), "pattern": "diagnostic-*.json", "since": since.copy(),
                   "timeout_ms": 0, "polls": 1, "observed": False, "reason": reason}
    manifest = {"id": "app_diagnostics.poll", "classification": "APP_DIAGNOSTICS_STALE",
                "status": "BLOCKED", "reason": reason}
    value = {"poll": acquisition, "observations": [], "observation_count": 0, "manifest": {"sources": [manifest]}}
    result = {"status": "BLOCKED", "action_count": 0, "cleanup": {"status": "PASS"},
              "cases": [{"transitions": [{"probes": {"after": [
                  {"kind": "app_diagnostics", "status": "BLOCKED", "reason": reason, "value": value},
              ]}}]}]}
    require_directory_poll_result(result, directory, since)
    acquisition["matched_path"] = str(directory / since["name"])
    with pytest.raises(ValueError, match="Directory poll"):
        require_directory_poll_result(result, directory, since)


def test_full_clear_rejects_lost_repeated_rows_even_when_it_empties_the_buffer():
    require_full_clear(
        "before\nwarning\nrepeat\nrepeat", "", ["before", "repeat", "repeat"], ["warning"]
    )
    with pytest.raises(ValueError, match="complete buffer"):
        require_full_clear(
            "before\nwarning\nrepeat", "", ["before", "repeat", "repeat"], ["warning"]
        )


def test_retired_checkpoint_is_not_an_assertion_against_an_empty_range():
    valid_empty = {"data": {"status": "PASS", "searched_range": {"line_count": 0}}}
    require_retired_checkpoint(valid_empty, "reference")
    with pytest.raises(ValueError, match="not explicitly retired"):
        require_retired_checkpoint(valid_empty, "candidate")


def test_limited_search_rejects_matches_shifted_across_the_retained_boundary():
    expected = [BEFORE, *(f"NCD042 sample-{i:02} Σ" for i in range(1, 53))]
    valid = [
        {"line_number": i + 2, "match": row, "context": [row]}
        for i, row in enumerate(expected[1:51])
    ]
    require_limited_search({"match_count": 52, "matches": valid}, expected)
    valid[0]["line_number"] = 1
    with pytest.raises(ValueError, match="line coordinates"):
        require_limited_search({"match_count": 52, "matches": valid}, expected)


def test_checkpoint_failure_needs_the_actual_forbidden_marker():
    with pytest.raises(ValueError, match="not the actual marker"):
        require_bound_status(
            {
                "data": {
                    "status": "FAIL",
                    "forbidden_matches": [
                        {"pattern": BEFORE, "text": "irrelevant from earlier output"},
                    ],
                }
            },
            "FAIL",
            BEFORE,
        )


def test_mixed_oracle_disagreement_rejects_relabelled_file_value_as_output():
    files = {"file": "different", "output": "live-output"}
    sources = [
        {"id": "file", "kind": "file.json", "status": "PASS", "value": files["file"]},
        {"id": "output", "kind": "output.field", "status": "PASS", "value": files["output"]},
    ]
    manifest = [{"id": row["id"], "kind": row["kind"], "classification": "DISAGREEING_SOURCES"} for row in sources]
    probe = {
        "status": "BLOCKED", "classification": "DISAGREEING_SOURCES", "reason": "DISAGREEING_SOURCES",
        "evidence_ref": "diagnostic:oracle_pack:mixed-output",
        "requested": {"source_values": files},
        "value": {"sources": sources, "manifest": {"sources": manifest}, "source_values": files},
    }
    result = {"status": "BLOCKED", "cleanup": {"status": "PASS"}, "cases": [
        {"id": "mixed-output", "transitions": [{"probes": {"after": [probe]}}]}
    ]}
    require_mixed_oracle(result, files["file"], files["output"], "output.field")
    sources[1]["value"] = files["file"]
    with pytest.raises(ValueError, match="written file and owned output"):
        require_mixed_oracle(result, files["file"], files["output"], "output.field")


def test_app_diagnostics_needs_the_pid_observed_outside_the_file():
    file = {"app": {"process_id": 44}, "observations": [{"value": {"ready": True, "marker": "reported"}}]}
    value = {
        "wait_json": {"observed": True, "polls": 2, "condition": {
            "jsonpath": CONDITION, "expected": True, "matched": True, "value": True,
        }},
        "observations": file["observations"],
        "freshness": {"status": "PASS", "process": {"process_id": 44, "expected_process_id": 44}},
        "manifest": {"sources": [{"classification": "APP_DIAGNOSTICS_OBSERVED", "artifact_path": "app.json"}]},
    }
    result = {"status": "PASS", "cleanup": {"status": "PASS"}, "cases": [
        {"transitions": [{"probes": {"after": [{"status": "PASS", "value": value}]}}]},
    ]}
    require_acquired(result, file, 44, "app.json", delayed=True)
    value["freshness"]["process"]["process_id"] = 45
    with pytest.raises(ValueError, match="live owned PID"):
        require_acquired(result, file, 44, "app.json", delayed=True)


@pytest.mark.parametrize("defect", ["order", "stop", "count", "run"])
def test_owned_cleanup_rejects_false_durable_receipts(defect):
    stop = {"status": "PASS", "mode": "graceful", "result": {"success": True}}
    cleanup = {
        "status": "PASS",
        "attempted": ["debug.stop:graceful", "process.registry.assert_empty"],
        "failures": [],
        "debug_stop": {"status": "PASS", "mode": "graceful", "result": stop},
        "process_registry_after": 0,
    }
    result = {
        "run_id": "owned", "status": "IMPASSE", "lifecycle_status": "STOPPED",
        "stopped": True, "final": True, "cleanup": cleanup,
    }
    require_owned_cleanup(result, "owned")
    if defect == "order":
        cleanup["attempted"].reverse()
    elif defect == "stop":
        stop["result"]["success"] = False
    elif defect == "count":
        cleanup["process_registry_after"] = False
    else:
        result["run_id"] = "other"
    with pytest.raises(ValueError, match="cleanup"):
        require_owned_cleanup(result, "owned")


@pytest.mark.parametrize(("phase", "run_id"), [("launch", None), ("step", "durable-launch")])
@pytest.mark.parametrize("defect", [None, "phase", "program", "checkpoint", "stop", "run"])
def test_v1_launch_requires_original_plan_and_confirmed_stop(tmp_path, phase, run_id, defect):
    program = tmp_path / "fixture.dll"
    launch = {"phase": phase, "name": "launch", "status": "PASS",
              "result": {"status": "PASS", "result": {"success": True, "program": str(program)}}}
    assertion = {"phase": "assertion", "name": "output_assert_since", "status": "PASS",
                 "result": {"checkpoint": "before", "status": "PASS", "forbidden_matches": [],
                            "missing_required": []}}
    stop = {"status": "PASS", "mode": "graceful", "result": {"success": True}}
    cleanup = {"status": "PASS", "attempted": ["stop_debug:graceful", "runtime_smoke_reset"],
               "failures": [], "reset_failures": [], "debug_stop": stop,
               "remaining_runtime_smoke_state": {"output_checkpoints": []}}
    result = {"status": "PASS", "action_count": 2, "completed_steps": [launch, assertion],
              "failed_assertions": [], "cleanup": cleanup}
    if run_id:
        result.update(run_id=run_id, final=True, lifecycle_status="PASS")
    if defect is None:
        require_v1_launch(result, program, phase=phase, run_id=run_id)
        return
    if defect == "phase":
        launch["phase"] = "action"
    elif defect == "program":
        launch["result"]["result"]["program"] = str(tmp_path / "impostor.dll")
    elif defect == "checkpoint":
        assertion["result"]["checkpoint"] = "default"
    elif defect == "stop":
        stop["result"]["success"] = False
    else:
        result["run_id"] = "other-run"
    with pytest.raises(ValueError, match="v1 launch"):
        require_v1_launch(result, program, phase=phase, run_id=run_id)


@pytest.mark.parametrize("defect", [None, "wrong-parent", "replacement", "old-adapter-live", "released", "neighbor-died"])
def test_v1_launch_rejects_unbound_lifetimes(defect):
    target = {"pid": 41, "birth": 100.0, "live": True}
    adapter = {"pid": 42, "birth": 99.0, "live": True}
    neighbor = {"pid": 43, "birth": 98.0, "parent": 10, "live": True}
    proof = {"driverPid": 10, "owned": {"target": (41, 100.0), "adapter": (42, 99.0)},
             "live": {"target": target, "adapter": adapter}, "livePeerDescendants": [41, 42],
             "afterCleanup": {"target": {"pid": 41, "birth": 101.0, "live": True},
                              "adapter": {"pid": 42, "birth": None, "live": False}},
             "afterCleanupPeerDescendants": [], "exitBarrierReleased": False,
             "neighbor": {"before": neighbor, "after": dict(neighbor), "exitBarrierReleased": False}}
    if defect is None:
        require_v1_launch_lifetimes(proof)
        return
    if defect == "wrong-parent":
        proof["livePeerDescendants"] = [42]
    elif defect == "replacement":
        target["birth"] = 101.0
    elif defect == "old-adapter-live":
        proof["afterCleanup"]["adapter"] = adapter
    elif defect == "released":
        proof["exitBarrierReleased"] = True
    else:
        proof["neighbor"]["after"]["live"] = False
    with pytest.raises(ValueError, match="v1 launch"):
        require_v1_launch_lifetimes(proof)


@pytest.mark.parametrize("defect", [None, "replacement", "missing-marker", "wrong-nonce", "default-cwd"])
def test_v1_target_inputs_require_same_lifetime_and_exact_markers(tmp_path, defect):
    expected_env = {"NCD042_OUTPUT_DIR": str(tmp_path), "NCD042_OUTPUT_NONCE": "original"}
    expected_cwd = tmp_path / "requested-cwd"
    original = (41, 100.0)
    births = iter((100.0, 101.0 if defect == "replacement" else 100.0))

    class Process:
        def __init__(self, pid):
            assert pid == original[0]
            self.birth = next(births)

        def create_time(self):
            return self.birth

        def is_running(self):
            return True

        def status(self):
            return "stopped"

        def cwd(self):
            return str(tmp_path if defect == "default-cwd" else expected_cwd)

        def environ(self):
            values = {**expected_env, "UNRELATED": "never retain"}
            if defect == "missing-marker":
                del values["NCD042_OUTPUT_DIR"]
            if defect == "wrong-nonce":
                values["NCD042_OUTPUT_NONCE"] = "foreign"
            return values

    observed = read_v1_target_inputs(Process, original, expected_cwd, expected_env)
    if defect is None:
        assert observed == {"cwd": str(expected_cwd), "env": expected_env}
    else:
        assert observed is None


@pytest.mark.parametrize("reply_terminated", [False, True])
def test_v1_launch_phase_retains_command_identity_without_payload(tmp_path, reply_terminated):
    trace = tmp_path / "stock-engine.log"
    assert stock_launch_phase(trace) == {"observed": False}

    def entry(prefix, **values):
        return prefix + json.dumps(values) + "\n"

    log = entry("-> (C) ", seq=1, command="configurationDone", arguments={"unrelated": "not for the receipt"})
    log += entry("<- (R) ", request_seq=1, command="configurationDone", success=True)
    log += entry("<- (E) ", event="process", body={"systemProcessId": 33, "commandLine": "not for the receipt"})
    log += entry("<- (R) ", request_seq=2, command="disconnect", success=True)
    log += entry("-> (C) ", seq=3, command="disconnect")
    expected = [
        {"kind": "request", "seq": 1, "command": "configurationDone"},
        {"kind": "response", "requestSeq": 1, "command": "configurationDone", "success": True},
        {"kind": "event", "event": "process", "pid": 33},
        {"kind": "request", "seq": 3, "command": "disconnect"},
    ]
    if reply_terminated:
        log += entry("<- (E) ", event="terminated")
        log += entry("<- (R) ", request_seq=3, command="disconnect", success=True)
        expected.extend([
            {"kind": "event", "event": "terminated"},
            {"kind": "response", "requestSeq": 3, "command": "disconnect", "success": True},
        ])
    trace.write_text(log + '<- (R) {"request_seq":', encoding="utf8", newline="\n")
    assert stock_launch_phase(trace) == {
        "observed": True, "truncated": False, "ignoredIncomplete": 1, "entries": expected,
    }


@pytest.mark.parametrize("outcome", ["timeout", "late-stop", "cleanup-timeout", "wrong-run", "already-final"])
def test_v1_durable_diagnostic_preserves_first_outcome_without_retry(outcome):
    run_id = "original"
    pending = {"run_id": run_id, "final": False, "status": "RUNNING"}
    expired = {**pending, "status": "BLOCKED", "reason": "runtime smoke wait timed out", "lifecycle_status": "RUNNING"}
    terminal = {"run_id": run_id, "final": True, "status": "PASS"}
    original_result = {**pending, "run_id": "foreign"} if outcome == "wrong-run" else pending
    if outcome == "already-final":
        original_result = terminal
    cleanup = {"error": "A debug session transition is in progress.", "state": "unknown"}
    calls, observations = [], []
    proof = {}

    async def call(name, _label, **args):
        calls.append((name, args))
        if name == "cleanup_processes":
            assert observations == ["before-eof"]
            if outcome == "cleanup-timeout":
                raise TimeoutError
            return cleanup
        assert args["run_id"] == run_id
        if name == "runtime_smoke_get_result":
            result = original_result
        elif len(calls) == 4 and outcome == "late-stop":
            result = terminal
        else:
            result = expired
        return {"state": "unknown", "data": result}

    probe = read_v1_launch_result(call, run_id, proof, lambda: observations.append("before-eof"))
    if outcome == "already-final":
        with pytest.raises(ValueError, match="settled only after the original wait timed out"):
            asyncio.run(probe)
    else:
        result = asyncio.run(probe)
        assert result == original_result
        with pytest.raises(ValueError, match="v1 launch.*'final': False"):
            require_v1_launch(result, None, phase="step", run_id=run_id)
    assert proof["wait"]["reply"]["data"] == expired
    assert proof["result"]["reply"]["data"] == original_result
    assert calls[:2] == [
        ("runtime_smoke_wait_for_result", {"run_id": run_id, "timeout_ms": 12000}),
        ("runtime_smoke_get_result", {"run_id": run_id}),
    ]
    if outcome in {"wrong-run", "already-final"}:
        assert len(calls) == 2 and observations == []
    else:
        assert calls[2:] == [("cleanup_processes", {"force": False})] + [
            ("runtime_smoke_wait_for_result", {"run_id": run_id, "timeout_ms": 12000})
        ] * (1 if outcome == "late-stop" else 2)
        if outcome == "cleanup-timeout":
            assert proof["cleanupStatus"]["failure"] == "TimeoutError"
        else:
            assert proof["cleanupStatus"]["reply"] == cleanup
        assert proof["lateWaits"][-1]["reply"]["data"] == (terminal if outcome == "late-stop" else expired)


@pytest.mark.parametrize("defect", [None, "unverified", "relocated", "wrong-source", "changed-intent"])
def test_v1_scope_arming_requires_a_verified_breakpoint_at_the_original_source(tmp_path, defect):
    source = tmp_path / "Program.cs"
    point = {"line": 30, "dap_line": None, "verified": True, "condition": None, "hit_count": 0}
    points = {str(source): [point]}
    if defect == "unverified":
        point["verified"] = False
    elif defect == "relocated":
        point["dap_line"] = 31
    elif defect == "wrong-source":
        points = {str(source.parent / "Other.cs"): [point]}
    elif defect == "changed-intent":
        point["condition"] = "false"
    if defect is None:
        require_v1_scope_breakpoint(points, source, 30)
    else:
        with pytest.raises(ValueError, match="exact verified breakpoint"):
            require_v1_scope_breakpoint(points, source, 30)


@pytest.mark.parametrize("defect", [None, "skipped-clear", "adapter-as-actual", "unexpected-stop", "other-run", "wrong-mismatch"])
def test_v1_scope_requires_the_exact_clear_and_owned_pid_outcomes(defect):
    negative = defect in {"adapter-as-actual", "other-run", "wrong-mismatch"}
    target, adapter = 41, 42
    expected_pid, status = (adapter, "FAIL") if negative else (target, "PASS")
    mismatch = {"kind": "process_id_mismatch", "expected": adapter, "actual": target}
    fresh = {"phase": "freshness", "name": "verify_debug_freshness", "status": status, "result": {
        "status": status, "process": {"process_id": target, "expected_process_id": expected_pid},
        "warnings": [], "mismatches": [mismatch] if negative else [],
    }}
    clear = {"phase": "preflight", "name": "debug_hygiene_preflight", "status": "PASS", "result": {
        "status": "PASS", "cleared": {"breakpoints": 1}, "remaining_breakpoints": [], "cleanup_errors": [],
    }}
    steps = [fresh] if negative else [clear, fresh]
    result = {"status": status, "reason": "debug freshness mismatch" if negative else "runtime smoke scenario passed",
              "action_count": len(steps), "completed_steps": steps, "failed_assertions": [],
              "cleanup": {"status": "PASS", "attempted": [], "failures": [], "debug_stop": None}}
    run_id = "original" if negative else None
    if negative:
        result.update(run_id=run_id, final=True, lifecycle_status="FAIL", stopped=False)
        require_v1_scope_result(result, target, expected_pid, run_id=run_id)
    if defect == "skipped-clear":
        clear["result"]["cleared"]["breakpoints"] = 0
    elif defect == "adapter-as-actual":
        fresh["result"]["process"]["process_id"] = adapter
    elif defect == "unexpected-stop":
        result["cleanup"]["debug_stop"] = {"status": "PASS"}
    elif defect == "other-run":
        result["run_id"] = "foreign"
    elif defect == "wrong-mismatch":
        mismatch["actual"] = adapter
    if defect is None:
        require_v1_scope_result(result, target, expected_pid, run_id=run_id)
    else:
        with pytest.raises(ValueError, match="v1 scope"):
            require_v1_scope_result(result, target, expected_pid, run_id=run_id)


def test_v1_scope_rejects_modules_absent_from_the_original_session_inventory(tmp_path):
    actual = {"name": "NativeOutputApp.dll", "path": str(tmp_path / "NativeOutputApp.dll")}
    inventory = {"count": 1, "modules": [actual]}
    modules = {"count": 1, "records": [dict(actual)], "paths": [actual["path"]],
               "names": [actual["name"].casefold()], "expected": []}
    require_v1_scope_modules(modules, inventory)
    modules["records"][0]["name"] = "invented.dll"
    with pytest.raises(ValueError, match="original session module inventory"):
        require_v1_scope_modules(modules, inventory)


@pytest.mark.parametrize("platform", ["windows-x64", "linux-x64"])
def test_v1_scope_runs_one_fixture_per_installed_peer(platform):
    assert capture_cells(platform, "smoke-v1-scope", diagnostic=False) == [
        ("candidate", None), ("reference", None),
    ]


@pytest.mark.parametrize("defect", [None, "other-run", "skipped-clear", "failed-baseline", "replayed-output"])
def test_v2_preflight_requires_original_durable_clear_and_output(defect):
    step = {"id": "debug_preflight", "kind": "debug_hygiene_preflight", "status": "PASS", "result": {
        "status": "PASS", "cleared": {"breakpoints": 1}, "remaining_breakpoints": [], "cleanup_errors": [],
    }}
    probe = {"path": "output.field.original", "status": "PASS", "value": "fixture-nonce"}
    transition = {"id": "probe", "status": "PASS", "actions": [{"status": "PASS"}],
                  "probes": {"before": [], "after": [probe]}}
    result = {"run_id": "admitted", "final": True, "status": "PASS", "lifecycle_status": "PASS",
              "baseline": {"status": "PASS", "steps": [step]}, "cleanup": {"status": "PASS"},
              "cases": [{"id": "run_probe", "status": "PASS", "transitions": [transition]}]}
    if defect == "other-run":
        result["run_id"] = "old-run"
    elif defect == "skipped-clear":
        step["result"]["cleared"]["breakpoints"] = 0
    elif defect == "failed-baseline":
        step["status"] = "FAIL"
    elif defect == "replayed-output":
        probe["value"] = "different-fixture"
    if defect is None:
        require_v2_preflight_result(result, "admitted", "fixture-nonce")
    else:
        with pytest.raises(ValueError, match="v2 preflight"):
            require_v2_preflight_result(result, "admitted", "fixture-nonce")


@pytest.mark.parametrize("defect", [None, "early-crossing", "duplicate-nonce", "changed-prefix"])
def test_v2_preflight_requires_new_output_past_the_cleared_line(defect):
    marker = "source=oracle reason=ready marker=original"
    paused = ["earlier output", marker]
    continued = [*paused, "NCD042 after barrier"]
    if defect == "early-crossing":
        paused.append("NCD042 after barrier")
    elif defect == "duplicate-nonce":
        continued.insert(-1, marker)
    elif defect == "changed-prefix":
        continued[0] = "replaced output"
    if defect is None:
        require_v2_preflight_output(paused, continued, marker)
    else:
        with pytest.raises(ValueError, match="v2 preflight"):
            require_v2_preflight_output(paused, continued, marker)


@pytest.mark.parametrize("platform", ["windows-x64", "linux-x64"])
def test_baseline_build_selects_only_one_direct_run_per_installed_peer(platform):
    assert capture_cells(platform, "smoke-baseline-build", diagnostic=False) == [
        ("candidate", "direct"), ("reference", "direct"),
    ]


def test_baseline_build_stages_console_source_without_the_prebuilt_binary(tmp_path):
    fixture = Path(__file__).parent / "fixtures" / "NativeOutputApp"
    project = tmp_path / "neighbor"
    prebuilt = project / "bin/Debug/net8.0/NativeOutputApp.dll"
    prebuilt.parent.mkdir(parents=True)
    prebuilt.write_bytes(b"neighbor's prebuilt output")
    for name in ("NativeOutputApp.csproj", "Program.cs"):
        (project / name).write_bytes((fixture / name).read_bytes())
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    program = prepare_baseline_build(prebuilt, tmp_path, evidence)
    assert program == tmp_path / "build-project/bin/Debug/net8.0/NativeOutputApp.dll"
    assert not program.exists()
    assert prebuilt.read_bytes() == b"neighbor's prebuilt output"
    source = (program.parents[3] / "Program.cs").read_bytes()
    assert source == (evidence / "Program.cs").read_bytes()
    assert b"source=smoke-build reason=fresh marker={nonce:N}" in source
    assert b"source=oracle reason=ready" not in source


@pytest.mark.parametrize("relative", ["obj/project.assets.json", "bin/Debug/net8.0/NativeOutputApp.dll"])
def test_baseline_build_refuses_stale_or_validation_created_output(tmp_path, relative):
    require_unbuilt_baseline(baseline_build_outputs(tmp_path))
    found = tmp_path / relative
    found.parent.mkdir(parents=True)
    found.write_bytes(b"artifact existed before execution")
    with pytest.raises(ValueError, match="already has build output"):
        require_unbuilt_baseline(baseline_build_outputs(tmp_path))


@pytest.mark.parametrize("wrong_request", [False, True])
def test_baseline_build_binds_the_actual_execution_request_to_validation(tmp_path, wrong_request):
    project = tmp_path / "NativeOutputApp.csproj"
    program = tmp_path / "bin/Debug/net8.0/NativeOutputApp.dll"
    launch = {"pre_build": True, "build_project": str(project), "program": str(program)}
    requests = []
    for number, tool in enumerate(("runtime_smoke_validate_plan", "run_runtime_smoke"), 2):
        plan = {"baseline": {"steps": [{"kind": "isolated_profile.launch", "launch": dict(launch)}]}}
        if wrong_request and number == 3:
            plan["baseline"]["steps"][0]["launch"]["pre_build"] = False
        request = {"id": number, "method": "tools/call", "params": {"name": tool, "arguments": {"plan": plan}}}
        requests.append({"direction": "sent", "text": json.dumps(request)})
    requests.append({"direction": "sent", "text": json.dumps({
        "id": 4, "method": "tools/call", "params": {"name": "get_debug_state", "arguments": {}},
    })})
    if wrong_request:
        with pytest.raises(ValueError, match="declared build request"):
            require_baseline_build_requests(requests, project, program)
    else:
        require_baseline_build_requests(requests, project, program)


@pytest.mark.parametrize("different_run_file", [False, True])
def test_baseline_build_file_only_executes_the_validated_file(tmp_path, different_run_file):
    project = tmp_path / "NativeOutputApp.csproj"
    program = tmp_path / "bin/Debug/net8.0/NativeOutputApp.dll"
    plan_path = tmp_path / "baseline-plan.json"
    plan_path.write_text(json.dumps({"baseline": {"steps": [{"kind": "isolated_profile.launch", "launch": {
        "pre_build": True, "build_project": str(project), "program": str(program),
    }}]}}), encoding="utf-8")
    filename = str(plan_path.with_name("other.json") if different_run_file else plan_path)
    sent = (
        ("runtime_smoke_validate_plan", {"plan_path": str(plan_path)}),
        ("runtime_smoke_run_plan", {"plan_path": filename}),
        ("runtime_smoke_wait_for_result", {"run_id": "original"}),
        ("runtime_smoke_get_result", {"run_id": "original"}),
        ("get_debug_state", {}),
    )
    frames = [{"direction": "sent", "text": json.dumps({"id": index, "method": "tools/call", "params": {
        "name": name, "arguments": arguments,
    }})} for index, (name, arguments) in enumerate(sent, 2)]
    if different_run_file:
        with pytest.raises(ValueError, match="differed from validation"):
            require_baseline_build_requests(frames, project, program, plan_path=plan_path)
    else:
        require_baseline_build_requests(frames, project, program, plan_path=plan_path)


def test_baseline_build_needs_the_observed_application_nonce():
    probe = {"kind": "output.field", "status": "PASS", "value": "fresh-fixture", "expected": "fresh-fixture"}
    require_baseline_build_output(probe, "fresh-fixture")
    probe["value"] = "prebuilt-fixture"
    with pytest.raises(ValueError, match="application nonce"):
        require_baseline_build_output(probe, "fresh-fixture")


def test_windows_diagnostic_only_exercises_the_native_direct_publication():
    assert capture_cells("windows-x64", "smoke-baseline-launch", diagnostic=True) == [("candidate", "direct")]
    with pytest.raises(ValueError, match="Diagnostic mode"):
        capture_cells("linux-x64", "smoke-baseline-launch", diagnostic=True)


def test_v1_diagnostic_selects_only_native_linux_durable():
    assert capture_cells("linux-x64", "smoke-v1-launch", diagnostic=True) == [("candidate", "durable")]
    assert capture_cells("linux-x64", "smoke-v1-launch", diagnostic=False) == [
        ("candidate", "direct"), ("candidate", "durable"), ("reference", "direct"), ("reference", "durable"),
    ]
    for platform, journey in (("windows-x64", "smoke-v1-launch"), ("linux-x64", "smoke-v1-output")):
        with pytest.raises(ValueError, match="Linux durable v1 launch"):
            capture_cells(platform, journey, diagnostic=True)
