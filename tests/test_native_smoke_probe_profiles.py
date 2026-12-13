import json
import os
import subprocess
import sys

import pytest

from . import native_smoke_probe_profiles as profiles


@pytest.mark.skipif(os.name != "nt", reason="requires native Windows process handles")
def test_guard_binds_the_exact_windows_birth_and_distinguishes_normal_exit():
    with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read(1)"],
                          stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as child:
        try:
            raw = subprocess.check_output(
                ["pwsh", "-NoProfile", "-Command", f"(Get-Process -Id {child.pid}).StartTime.ToUniversalTime().Ticks"],
                timeout=8, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            birth = int(raw.strip()) - 621355968000000000
            with pytest.raises(ValueError, match="fixture birth did not match"):
                profiles.WindowsGuardLifetime(child.pid, birth + 1)
            original = profiles.WindowsGuardLifetime(child.pid, birth)
            try:
                assert original.live()
                child.stdin.close()
                assert child.wait(timeout=4) == 0
                assert not original.live()
            finally:
                original.close()
        finally:
            if child.poll() is None:
                child.stdin.close()
                child.wait(timeout=4)


def generated_reply(probe_kind, probe_name, plan_name, phase):
    return {
        "probe": {"name": probe_name, "kind": probe_kind},
        "generated_plan": {"schema": "netcoredbg.runtime_smoke.v2", "plan_name": plan_name,
                           "case_count": 1, "transition_count": 1, "action_kind": "ui.noop",
                           "probe_kind": probe_kind, "probe_name": probe_name, "probe_phase": phase},
    }


def guidance(tool, args):
    return {"profile": "compact", "primary_next_action": tool,
            "next_request": {"tool": tool, "arguments": args},
            "defaults": {"profile": "agent", "event_limit": 20,
                         "raw_evidence": {"include_raw_dumps": False, "tree_dump_policy": "omit",
                                          "screenshot_policy": "artifact-reference"}}}


@pytest.mark.parametrize("change", [None, "default-phase", "echoed-name", "dropped-budget", "created-run"])
def test_malformed_budget_refuses_without_work_and_guides_to_validation(change):
    args = {"probe": {"kind": "file.json", "name": "probe", "path": "marker.json"},
            "name": "plan", "phase": "before", "agent_mode": True,
            "budgets": {"max_actions": "not-an-integer", "max_elapsed_seconds": 8}}
    reply = generated_reply("file.json", "probe", "plan", "before")
    reply.update(status="INVALID_SETUP", can_run=False, run_created=False,
                 validation_errors=["budgets.max_actions must be an integer"],
                 agent_mode=guidance("runtime_smoke_validate_probe", dict(args)))
    if change == "default-phase":
        reply["generated_plan"]["probe_phase"] = "after"
    if change == "echoed-name":
        reply["generated_plan"]["plan_name"] = "probe"
    if change == "dropped-budget":
        reply["agent_mode"]["next_request"]["arguments"].pop("budgets")
    if change == "created-run":
        reply["run_id"] = "unexpected"
    assert (profiles.validation_error(reply, args, malformed=True) is None) == (change is None)


@pytest.mark.parametrize("change", [None, "wrong-run", "unbounded-guidance", "guide-on-omission"])
def test_run_advice_binds_the_original_run_but_is_gated_by_agent_mode(change):
    reply = {"status": "RUNNING", "final": False,
             "validation": {"status": "PASS", "can_run": True, "case_count": 1, "validation_errors": []},
             "agent_mode": guidance("runtime_smoke_evidence_bundle", {"run_id": "run", "agent_mode": True,
                                                                      "event_limit": 20})}
    if change == "wrong-run":
        reply["agent_mode"]["next_request"]["arguments"]["run_id"] = "a different run"
    if change == "unbounded-guidance":
        reply["agent_mode"]["next_request"]["arguments"].pop("event_limit")
    assert (profiles.admission_error(reply, "run", agent_mode=change != "guide-on-omission") is None) == (change is None)
    del reply["agent_mode"]
    assert profiles.admission_error(reply, "run", agent_mode=False) is None


@pytest.mark.parametrize(("actions", "running", "accepted"), [
    (["start_debug", "runtime_smoke_evidence_bundle", "runtime_smoke_wait_for_result",
      "runtime_smoke_tail_events", "runtime_smoke_get_result", "runtime_smoke_stop"], True, True),
    (["runtime_smoke_wait_for_result", "runtime_smoke_get_result", "runtime_smoke_stop"], True, False),
    (["runtime_smoke_validate_probe", "runtime_smoke_validate_plan"], False, True),
    (["runtime_smoke_validate_probe", "runtime_smoke_stop"], False, False),
])
def test_public_admission_hints_distinguish_a_run_from_refusal(actions, running, accepted):
    assert (profiles.admission_hints_error({"next_actions": actions}, running=running) is None) is accepted


@pytest.mark.parametrize(("expected", "observed", "matches"), [
    (None, 1, True), (None, 0, False), (0, 0, True), (0, 1, False), (0, False, False),
])
def test_terminal_bundle_matches_the_issued_action_count(expected, observed, matches):
    cursor = {"run_id": "run", "after_cursor": 2, "next_cursor": 2, "oldest_cursor": 1,
              "dropped_count": 0, "stale_cursor": False}
    arguments = {"cursor": cursor, "agent_mode": True, "event_limit": 20}
    packet = {"run_id": "run", "status": "PASS", "lifecycle_status": "PASS", "final": True,
              "events": [{"run_id": "run", "cursor": 1, "kind": "started", "status": "RUNNING"},
                         {"run_id": "run", "cursor": 2, "kind": "completed", "status": "PASS"}],
              "event_cursor": {**{key: value for key, value in cursor.items() if key != "run_id"},
                               "after_cursor": 0, "limit": 20},
              "result": {"status": "PASS", "action_count": observed, "cleanup": {"status": "PASS"}},
              "agent_mode": {**guidance(profiles.EVENT_DELTA, arguments), "cursor": cursor}}
    options = {} if expected is None else {"expected_action_count": expected}
    if matches:
        assert profiles.bundle_followup(packet, "run", **options)["arguments"] == arguments
    else:
        with pytest.raises(ValueError, match="in a bounded result"):
            profiles.bundle_followup(packet, "run", **options)


def terminal(probe, cleanup):
    action = {"route": "noop", "status": "PASS"}
    return {"run_id": "run", "status": "PASS", "final": True, "action_count": 1, "cleanup": cleanup,
            "cases": [{"id": "run_probe", "status": "PASS", "actions": [action],
                       "transitions": [{"id": "probe", "status": "PASS", "actions": [action],
                                        "probes": {"before": [probe], "after": []}}]}]}


@pytest.mark.parametrize("change", [None, "wrong-run", "wrong-phase", "false-noop", "invented-value", "replaced-file"])
def test_named_file_probe_needs_the_original_phase_run_and_file(tmp_path, change):
    marker, archive = (tmp_path / name for name in ("marker.json", "archive.json"))
    original = json.dumps({"run_id": "nonce"}).encode()
    marker.write_bytes(original)
    archive.write_bytes(original)
    probe = {"kind": "file.json", "name": "reader", "status": "PASS", "jsonpath": "$.run_id",
             "resolved_path": str(marker), "value": "nonce"}
    result = terminal(probe, {"status": "PASS"})
    if change == "wrong-run":
        result["run_id"] = "other"
    if change == "wrong-phase":
        result["cases"][0]["transitions"][0]["probes"] = {"before": [], "after": [probe]}
    if change == "false-noop":
        result["cases"][0]["actions"][0]["route"] = "wait"
    if change == "invented-value":
        probe["value"] = "invented"
    if change == "replaced-file":
        marker.write_text('{"run_id": "other"}', encoding="utf-8")

    def verify():
        profiles.verify_file_effect(result, "run", marker, archive, "nonce", "reader", "before",
                                    case_id="run_probe", transition_id="probe")

    if change is None:
        verify()
    else:
        with pytest.raises(ValueError):
            verify()


@pytest.mark.parametrize("change", [None, "success-without-removal", "cleared-history", "caller-id", "invented-hit"])
def test_guard_receipt_requires_one_exact_case_removal_without_a_hit(tmp_path, change):
    probe = {"status": "PASS", "kind": "debug.tracepoint", "name": "wrapper-guarded-sum",
             "evidence_ref": "tracepoint:guard", "value": {"hit_count": 0, "logs": []}}
    cleanup = {"status": "PASS", "tracepoints_removed": 1, "failures": [],
               "attempted": ["case:run_probe:debug.tracepoint.remove:Program.cs:12"]}
    result = terminal(probe, cleanup)
    if change == "success-without-removal":
        cleanup["tracepoints_removed"] = 0
    if change == "cleared-history":
        cleanup["attempted"].append("case:run_probe:debug.trace_log.clear")
    if change == "caller-id":
        probe["evidence_ref"] = "tracepoint:caller"
    if change == "invented-hit":
        probe["value"]["hit_count"] = 1

    def verify():
        return profiles.verify_guard_result(result, "run", 12, tmp_path / "Program.cs", "caller")

    if change is None:
        assert verify() == "guard"
    else:
        with pytest.raises(ValueError):
            verify()


@pytest.mark.parametrize("change", [None, "erased-prior", "guard-still-fires", "fewer-caller-hits", "replayed-prior", "no-checkpoint"])
def test_guard_effect_requires_preserved_history_and_three_new_caller_hits(tmp_path, change):
    source = tmp_path / "Program.cs"

    def journal(phase):
        return [{"phase": phase, "site": "after-iteration", "iteration": i, "value": 26 + 2 * i}
                for i in (1, 2, 3)] + [{"phase": phase, "site": site}
                                       for site in ("before-group-point", "before-checkpoint")]

    def hits(offset):
        return [{"tracepoint_id": "caller", "file": str(source), "line": 8, "expression": "counter",
                 "value": str(value), "thread_id": 1, "timestamp": offset + step}
                for step, value in enumerate((24, 26, 28))]

    first, second = journal("first"), journal("second")
    prior = hits(0)
    retained = [] if change == "erased-prior" else prior.copy()
    later = prior + hits(10)
    if change == "guard-still-fires":
        later.append({**later[-1], "tracepoint_id": "guard", "line": 12})
    if change == "fewer-caller-hits":
        later.pop()
    if change == "replayed-prior":
        later = prior + prior
    if change == "no-checkpoint":
        second.pop()

    def verify():
        profiles.verify_guard_history(prior, retained, later, first, second, source, 8, "caller")

    if change is None:
        verify()
    else:
        with pytest.raises(ValueError):
            verify()
