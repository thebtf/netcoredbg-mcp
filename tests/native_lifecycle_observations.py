"""Pure shaping and judging for three ordinary read-only lifecycle tools.

The slice is exactly these calls: a launch-compatibility inspection before anything
starts, a freshness and an activity observation while the first owned console runs, and
the same two tools again after that console's existing stop. Nothing here starts,
signals, attaches to or reads another process: every expectation is compared against the
one fixture this run owns, and the only deliberate mismatch is a harmless label aimed at
that same target.

The native stateless host and the released Python CLI differ in transport (structured
content versus a text mirror) but agree on these field names, so one normalizer reads
either reply. A field a peer does not send stays absent in the record instead of being
filled in from the other peer.
"""

from __future__ import annotations

import math
import os
import re
from pathlib import Path
from typing import Any

INSPECT = "inspect_debug_launch_compatibility"
FRESHNESS = "verify_debug_freshness"
ACTIVITY = "debuggee_activity"
CONTINUE = "continue_execution"
STATE = "get_debug_state"

# An entry stop is the one stop this fixture can guarantee before it prints anything: the
# assembly's entry point runs before ``RunLoop`` writes the facts line. Both peers project
# that stop as ``stopped`` with reason ``entry`` and exec state ``stopped-at-breakpoint``,
# because each maps the DAP entry reason into its breakpoint bucket.
ENTRY_STOP_REASON = "entry"
ENTRY_EXEC_STATE = "stopped-at-breakpoint"

# The public liveness contract, measured on a live session in run 47140543404-1: a session
# that holds a debuggee PID and is neither idle nor terminated reports ``debuggeeAlive: true``
# on both peers, and ``null`` only while the execution outcome itself is unknown. This fixture
# is always a known live console here, so the strict judge admits exactly ``true``; a ``null``
# is now a peer defect rather than an accepted variant.
LIVE_ALIVENESS = (True,)

# Resuming a fixture that never returns to a breakpoint cannot produce a stop, so the
# ordinary continue call ends in its own bounded wait. That ending is the live program, not an
# unknown one: run 47140543404-1 showed the released wheel reporting ``running``, and the
# native host is expected to project the same observed state. Only a session that genuinely
# could not say may report ``unknown``, and that is not the case for this known live fixture.
RESUMED_STATES = frozenset({"running"})

# A label that is not a process name anywhere: comparing it against the owned target
# produces a mismatch inside that target, never a lookup of somebody else's process.
MISMATCH_LABEL = "ncd037-not-this-target"
# The fixture writes one heartbeat per second; the window must be wide enough to contain
# at least one even when the reading starts just after one.
ACTIVITY_WINDOW_MS = 2500
HEARTBEAT_PREFIX = "NATIVE_PAUSE_HEARTBEAT iteration="
HEARTBEAT_LINE = re.compile(rf"^{re.escape(HEARTBEAT_PREFIX)}([1-9][0-9]*)\r?\n", re.MULTILINE)

# ``debuggee_activity`` promises a bounded window, not a minimum: the released tool sleeps
# ``window_ms / 1000`` and reports the unrounded monotonic difference, and the native host
# awaits ``Task.Delay((int)windowMs)`` between two Stopwatch readings. Both therefore report
# the real interval, which a timer may cut short. On Windows the default timer resolution is
# 15.625 ms (64 Hz), and a wait that rounds to the nearest tick can return up to that much
# early; on Unix the kernel wakes a sleep at or after its deadline. The bound below is that
# documented granularity, so it admits a real timer tick while still rejecting a window that
# was not actually waited out - it is not a tolerance fitted to an observation.
TIMER_GRANULARITY_MS = 15.625
# The two clocks the peer reports must explain its elapsed time. The RPC has its own
# timeout; a runnable continuation can resume more than one tick late on a busy runner.
ELAPSED_CONSISTENCY_MS = 1e-6
# Client overhead is inside the bracket. Allow one nanosecond for clock conversion.
CLIENT_CLOCK_TOLERANCE_MS = 1e-6

VERDICTS = frozenset(
    {
        "compatible",
        "compatible_after_swap",
        "blocked_no_matching_shim",
        "unknown",
    }
)


def _normalized(path: str | Path) -> str:
    return os.path.normcase(os.path.abspath(os.path.normpath(os.fspath(path))))


def same_path(left: str | Path, right: str | Path) -> bool:
    return _normalized(left) == _normalized(right)


# ----------------------------------------------------------------- requests


def request_inspection(program: Path) -> dict[str, Any]:
    """The inspection takes one required argument and nothing else."""
    return {"program": str(program)}


def request_freshness(
    *,
    process_id: int | None = None,
    process_name: str | None = None,
    workspace: str | Path | None = None,
    sources: list[Path] | None = None,
    modules: list[Path] | None = None,
    artifacts: list[Path] | None = None,
    require_active: bool = False,
) -> dict[str, Any]:
    """Only the expectations this call actually judges; the rest keep their defaults."""
    request: dict[str, Any] = {}
    if process_id is not None:
        request["expected_process_id"] = process_id
    if process_name is not None:
        request["expected_process_name"] = process_name
    if workspace is not None:
        request["expected_workspace"] = str(workspace)
    if sources is not None:
        request["expected_sources"] = [str(path) for path in sources]
    if modules is not None:
        request["expected_modules"] = [str(path) for path in modules]
    if artifacts is not None:
        request["expected_artifacts"] = [str(path) for path in artifacts]
    if require_active:
        request["require_active_process"] = True
    return request


def request_activity(window_ms: int = ACTIVITY_WINDOW_MS) -> dict[str, Any]:
    return {"window_ms": window_ms}


def request_continue() -> dict[str, Any]:
    """Resume the stopped thread both peers already selected; no thread id is guessed."""
    return {}


def request_state() -> dict[str, Any]:
    return {}


# --------------------------------------------------------------- normalizers


def _object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"The reply carries no {field} object: {value!r}")
    return value


def _kinds(entries: Any, field: str) -> list[str]:
    if entries is None:
        return []
    if not isinstance(entries, list):
        raise ValueError(f"{field} is not a list: {entries!r}")
    kinds = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str):
            raise ValueError(f"{field} entry has no kind: {entry!r}")
        kinds.append(entry["kind"])
    return kinds


def _data(payload: dict[str, Any]) -> dict[str, Any]:
    """One unwrap of the ``data`` envelope both peers nest these payloads in."""
    nested = payload.get("data")
    return nested if isinstance(nested, dict) else payload


def inspection(payload: dict[str, Any]) -> dict[str, Any]:
    """Both peers return the verdict and its evidence under the same camelCase names."""
    data = _data(payload)
    verdict = data.get("verdict")
    if not isinstance(verdict, str):
        raise ValueError(f"The inspection reply carries no verdict: {payload!r}")
    return {
        "verdict": verdict,
        "program": data.get("program"),
        "targetRuntime": _object(data.get("targetRuntime"), "targetRuntime"),
        "activeDbgshim": _object(data.get("activeDbgshim"), "activeDbgshim"),
        "cachedCandidate": _object(data.get("cachedCandidate"), "cachedCandidate"),
        "compatible": data.get("compatible"),
        "willMutateSharedDebugger": data.get("willMutateSharedDebugger"),
        "mutationPerformed": data.get("mutationPerformed"),
        "warning": data.get("warning"),
    }


def freshness(payload: dict[str, Any]) -> dict[str, Any]:
    """The shared freshness payload; nested records keep the keys both peers send."""
    data = _data(payload)
    status = data.get("status")
    if status not in {"PASS", "WARN", "FAIL"}:
        raise ValueError(f"The freshness reply carries no status: {payload!r}")
    process = _object(data.get("process"), "process")
    workspace = _object(data.get("workspace"), "workspace")
    modules = _object(data.get("modules"), "modules")
    artifacts = _object(data.get("artifacts"), "artifacts")
    loaded = _object(data.get("loaded_sources"), "loaded_sources")
    return {
        "status": status,
        "reason": data.get("reason"),
        "process": {
            "process_id": process.get("process_id"),
            "process_name": process.get("process_name"),
            "expected_process_id": process.get("expected_process_id"),
            "expected_process_name": process.get("expected_process_name"),
        },
        "workspace": {
            "expected": workspace.get("expected"),
            "session_project_path": workspace.get("session_project_path"),
            "matched": workspace.get("matched"),
        },
        "loaded_sources": {
            "count": loaded.get("count"),
            "paths": list(loaded.get("paths") or []),
            "expected": list(loaded.get("expected") or []),
        },
        "modules": {
            "count": modules.get("count"),
            "paths": [path for path in modules.get("paths") or [] if isinstance(path, str)],
            "names": [name for name in modules.get("names") or [] if isinstance(name, str)],
            "expected": list(modules.get("expected") or []),
        },
        "artifacts": {
            "existing": [path for path in artifacts.get("existing") or [] if isinstance(path, str)],
            "missing": [path for path in artifacts.get("missing") or [] if isinstance(path, str)],
        },
        "warnings": _kinds(data.get("warnings"), "warnings"),
        "mismatches": _kinds(data.get("mismatches"), "mismatches"),
        "warningRecords": list(data.get("warnings") or []),
        "mismatchRecords": list(data.get("mismatches") or []),
    }


def activity(payload: dict[str, Any]) -> dict[str, Any]:
    """The bounded activity payload, with the interval the peer says it observed."""
    data = _data(payload)
    window = data.get("windowMs")
    if not isinstance(window, int) or isinstance(window, bool):
        raise ValueError(f"The activity reply carries no windowMs: {payload!r}")
    deltas = _object(data.get("deltas"), "deltas")
    module_events = _object(deltas.get("moduleEvents"), "moduleEvents")
    start = _object(data.get("start"), "start")
    end = _object(data.get("end"), "end")
    return {
        "windowMs": window,
        "startedAt": data.get("startedAt"),
        "endedAt": data.get("endedAt"),
        "elapsedMs": data.get("elapsedMs"),
        "start": {
            "state": start.get("state"),
            "execState": start.get("execState"),
            "stopReason": start.get("stopReason"),
            "debuggeePid": start.get("debuggeePid"),
        },
        "end": {
            "state": end.get("state"),
            "execState": end.get("execState"),
            "stopReason": end.get("stopReason"),
            "debuggeePid": end.get("debuggeePid"),
        },
        "deltas": {
            "continuedEvents": deltas.get("continuedEvents"),
            "stoppedEvents": deltas.get("stoppedEvents"),
            "stepStops": deltas.get("stepStops"),
            "outputEvents": deltas.get("outputEvents"),
            "moduleEvents": dict(module_events),
            "traceEntries": deltas.get("traceEntries"),
        },
        "observedActivity": data.get("observedActivity"),
        "activitySignals": [
            name for name in data.get("activitySignals") or [] if isinstance(name, str)
        ],
        "instructionsExecuted": data.get("instructionsExecuted"),
    }


def stopped_state(payload: dict[str, Any]) -> dict[str, Any]:
    """The public stopped state, read from the envelope both peers nest it in."""
    data = _data(payload)
    state = data.get("state")
    require(isinstance(state, str) and state, f"The reply carries no state: {payload!r}")
    return {
        "state": state,
        "execState": data.get("execState"),
        "stopReason": data.get("stopReason"),
        "debuggeePid": data.get("debuggeePid"),
        "debuggeeAlive": data.get("debuggeeAlive"),
        "currentThreadId": data.get("currentThreadId"),
        "processName": data.get("processName"),
        "exitCode": data.get("exitCode"),
    }


def resume_outcome(payload: dict[str, Any]) -> dict[str, Any]:
    """What the ordinary resume call itself reported, before any later state read."""
    data = _data(payload)
    return {
        "state": data.get("state"),
        "reason": data.get("reason", data.get("stopReason")),
        "timedOut": data.get("timed_out", data.get("timedOut")),
        "threadId": data.get("thread_id", data.get("threadId")),
        "exitCode": data.get("exit_code", data.get("exitCode")),
        "message": data.get("message"),
        # The actions the reply itself offers. A program that is still running can be
        # paused, so the reply advertising only reads and a stop is a defect the archive
        # shows: the released wheel offers pause_execution here.
        "nextActions": data.get("next_actions"),
        "fields": sorted(payload),
        "description": data.get("description"),
        "text": data.get("text"),
    }


# ------------------------------------------------------------------- judges


def expected_inspection(
    record: dict[str, Any], *, mutates_shared: bool
) -> dict[str, Any]:
    """The verdict this evidence must produce under the released decision tree.

    The tree is the released ``build_debug_launch_compatibility``
    (src/netcoredbg_mcp/setup/dbgshim.py). It is reproduced here rather than called so the
    expectation stays pure: the observer has no product import and this module starts
    nothing. ``mutates_shared`` is the one branch where the two peers legitimately differ.
    Native launch stages a copy inside the session and never replaces the shared debugger
    directory, so a selected candidate cannot make it claim ``compatible_after_swap``; it
    reports ``unknown`` with a warning that names the reason. The wheel replaces the shared
    copy, so the same evidence is ``compatible_after_swap`` for it.
    """
    target, active = record["targetRuntime"], record["activeDbgshim"]
    target_known = target.get("status") == "known"
    active_known = active.get("status") == "known"
    require(not target_known or type(target.get("major")) is int, "The target runtime's known major must be an integer")
    require(not active_known or type(active.get("major")) is int, "The active dbgshim's known major must be an integer")
    candidate_status = record["cachedCandidate"].get("status")
    selected = record["cachedCandidate"].get("path") is not None
    same_major = target_known and active_known and target["major"] == active["major"]

    if not target_known:
        return {"verdict": "unknown", "compatible": None, "willMutateSharedDebugger": False}
    if selected and candidate_status != "known":
        return {
            "verdict": "unknown",
            "compatible": None,
            "willMutateSharedDebugger": mutates_shared,
        }
    if not active_known:
        return {
            "verdict": "unknown",
            "compatible": None,
            "willMutateSharedDebugger": selected and mutates_shared,
        }
    if same_major:
        return {
            "verdict": "compatible",
            "compatible": True,
            "willMutateSharedDebugger": selected and mutates_shared,
        }
    if selected and mutates_shared:
        return {
            "verdict": "compatible_after_swap",
            "compatible": True,
            "willMutateSharedDebugger": True,
        }
    if selected:
        return {"verdict": "unknown", "compatible": None, "willMutateSharedDebugger": False}
    if candidate_status == "unreadable":
        return {"verdict": "unknown", "compatible": None, "willMutateSharedDebugger": False}
    return {
        "verdict": "blocked_no_matching_shim",
        "compatible": False,
        "willMutateSharedDebugger": False,
    }


def require_inspection(
    record: dict[str, Any], program: Path, *, mutates_shared: bool
) -> dict[str, Any]:
    """A read-only verdict that names this program, matches its evidence, changed nothing."""
    require(record["verdict"] in VERDICTS, f"Unknown inspection verdict {record['verdict']!r}")
    require(
        isinstance(record["program"], str) and same_path(record["program"], program),
        f"The inspection resolved {record['program']!r}, not the owned {program}",
    )
    require(
        record["mutationPerformed"] is False,
        f"The inspection reports mutationPerformed={record['mutationPerformed']!r}",
    )
    require(
        record["targetRuntime"].get("status") in {"known", "unknown"},
        f"The inspection target status is {record['targetRuntime'].get('status')!r}",
    )
    expected = expected_inspection(record, mutates_shared=mutates_shared)
    require(
        record["verdict"] == expected["verdict"],
        f"The inspection returned {record['verdict']!r} for evidence whose released "
        f"verdict is {expected['verdict']!r}",
    )
    require(
        record["compatible"] == expected["compatible"],
        f"The inspection returned compatible={record['compatible']!r} with verdict "
        f"{record['verdict']!r}; the released tree returns {expected['compatible']!r}",
    )
    require(
        record["willMutateSharedDebugger"] == expected["willMutateSharedDebugger"],
        f"The inspection returned willMutateSharedDebugger="
        f"{record['willMutateSharedDebugger']!r}; this peer performs no shared mutation, so "
        f"the verdict for this evidence must be "
        f"{expected['willMutateSharedDebugger']!r}",
    )
    if record["verdict"] != "compatible":
        require(
            isinstance(record["warning"], str) and record["warning"].strip(),
            f"Verdict {record['verdict']!r} carries no warning explaining it",
        )
    return {
        "verdict": record["verdict"],
        "compatible": record["compatible"],
        "program": record["program"],
        "targetRuntime": {
            "version": record["targetRuntime"].get("version"),
            "major": record["targetRuntime"].get("major"),
            "status": record["targetRuntime"].get("status"),
            "source": record["targetRuntime"].get("source"),
        },
        "activeDbgshim": {
            "version": record["activeDbgshim"].get("version"),
            "major": record["activeDbgshim"].get("major"),
            "status": record["activeDbgshim"].get("status"),
            "source": record["activeDbgshim"].get("source"),
        },
        "cachedCandidate": {
            "status": record["cachedCandidate"].get("status"),
            "selection": record["cachedCandidate"].get("selection"),
            "version": record["cachedCandidate"].get("version"),
        },
        "willMutateSharedDebugger": record["willMutateSharedDebugger"],
        "mutationPerformed": record["mutationPerformed"],
        "warning": record["warning"],
    }


def require_entry_stop(
    record: dict[str, Any], pid: int, program: Path
) -> dict[str, Any]:
    """The launch stopped at entry on this target, before the fixture printed its facts.

    An entry stop is only usable if it is the real public stop of the lifetime this run
    owns: the reported debuggee PID is the one the OS shows running the staged assembly,
    the state is ``stopped``, and the reason is the DAP ``entry`` reason. A stop without
    that PID is not bound to this target and is refused rather than accepted on shape.
    """
    require(
        record["state"] == "stopped",
        f"stop_at_entry reported state {record['state']!r}, not stopped",
    )
    require(
        record["stopReason"] == ENTRY_STOP_REASON,
        f"stop_at_entry stopped for {record['stopReason']!r}, not {ENTRY_STOP_REASON!r}",
    )
    require(
        record["execState"] == ENTRY_EXEC_STATE,
        f"An entry stop reported execState {record['execState']!r}, not "
        f"{ENTRY_EXEC_STATE!r}",
    )
    require(
        record["debuggeePid"] == pid,
        f"The entry stop names debuggeePid {record['debuggeePid']!r}, not the owned {pid}",
    )
    require(
        record["debuggeeAlive"] in LIVE_ALIVENESS,
        f"The entry stop reports debuggeeAlive={record['debuggeeAlive']!r} for a live "
        f"debuggee PID",
    )
    return {
        "state": record["state"],
        "execState": record["execState"],
        "stopReason": record["stopReason"],
        "threadId": record["currentThreadId"],
        "debuggeePid": record["debuggeePid"],
        "debuggeeAlive": record["debuggeeAlive"],
        "program": str(program),
    }


def require_resume(outcome: dict[str, Any]) -> dict[str, Any]:
    """The resume's own reply names the live program it actually left running.

    A fixture that never returns to a breakpoint cannot produce a stop, so the bounded wait
    inside the resume call elapses. That ending is reported as the state the session reached
    - ``running`` for a program that is still executing - and never as ``unknown``, which is
    reserved for a session that genuinely could not say. The reply must also carry the
    original field set: no invented fields, and no stale thread for a running program.
    """
    require(
        outcome["state"] in RESUMED_STATES,
        f"The resume reported state {outcome['state']!r} for a program its own wait observed "
        f"still running",
    )
    require(
        outcome["timedOut"] is True,
        f"The resume reported timed_out={outcome['timedOut']!r}; this fixture cannot stop "
        f"within the wait",
    )
    require(
        outcome["threadId"] is None,
        f"The resume reported thread_id={outcome['threadId']!r} for a running program; that "
        f"thread belonged to the stop it just left",
    )
    require(
        outcome["reason"] is None,
        f"The resume reported reason={outcome['reason']!r} for a running program",
    )
    require(
        outcome["exitCode"] is None,
        f"The resume reported exit code {outcome['exitCode']!r}; the fixture exited",
    )
    require(
        isinstance(outcome["message"], str) and outcome["message"].strip(),
        f"The resume carried no message: {outcome['message']!r}",
    )
    require(
        "pause_execution" in (outcome["nextActions"] or ()),
        f"The resume offers {outcome['nextActions']!r} for a program that is still running; "
        f"it can be paused",
    )
    require(
        "get_debug_state" in (outcome["nextActions"] or ()),
        f"The resume offers {outcome['nextActions']!r} without a way to re-read the state",
    )
    require(outcome["message"] == "Program is still running after timeout. Breakpoint may not have been reached."
            and outcome["nextActions"] == ["get_output", "pause_execution", "get_debug_state", "stop_debug"],
            "The running timeout changed the released message or recovery action order")
    require(outcome["fields"] == sorted(("state", "reason", "thread_id", "timed_out", "message", "next_actions",
                                         "description", "text")) and outcome["description"] == outcome["text"] == "",
            "The running timeout changed the released field set or last-stop text")
    return outcome


def require_resumed_lifetime(
    record: dict[str, Any], pid: int, program: Path
) -> dict[str, Any]:
    """After the entry stop cleared, the same lifetime is executing this target."""
    require(
        record["state"] == "running",
        f"The session after resume is {record['state']!r}, not running",
    )
    require(
        record["debuggeePid"] == pid,
        f"The resumed session names debuggeePid {record['debuggeePid']!r}, not {pid}",
    )
    require(
        record["debuggeeAlive"] in LIVE_ALIVENESS,
        f"The resumed session reports debuggeeAlive={record['debuggeeAlive']!r} for a live "
        f"debuggee PID",
    )
    require(
        record["execState"] == "running",
        f"The resumed lifetime reports execState {record['execState']!r}",
    )
    return {
        "state": record["state"],
        "execState": record["execState"],
        "debuggeePid": record["debuggeePid"],
        "debuggeeAlive": record["debuggeeAlive"],
        "program": str(program),
    }


def require_same_lifetime(
    facts: dict[str, Any], at_entry: int, program: Path
) -> dict[str, Any]:
    """The facts line belongs to the PID the entry stop named, not a replacement.

    The fixture prints its facts only after resuming, so this is the first proof that the
    lifetime which stopped at entry is the one now running. The PID is compared exactly;
    the start time it reports is carried for the caller's OS check.
    """
    require(
        facts["pid"] == at_entry,
        f"The fixture reports PID {facts['pid']}, not the entry-stopped {at_entry}",
    )
    require(
        isinstance(facts["startedUnixMs"], int) and facts["startedUnixMs"] > 0,
        f"The fixture reported start time {facts['startedUnixMs']!r}",
    )
    require(
        isinstance(facts["argv"], list) and facts["argv"],
        f"The fixture reported no argv: {facts['argv']!r}",
    )
    require(
        any(
            isinstance(argument, str) and same_path(argument, program)
            for argument in facts["argv"][:1]
        ),
        f"The fixture's own argv does not name {program}: {facts['argv'][:1]!r}",
    )
    return {
        "pid": facts["pid"],
        "startedUnixMs": facts["startedUnixMs"],
        "generation": facts["generation"],
        "program": str(program),
    }


def require_matching_freshness(
    record: dict[str, Any], pid: int, program: Path, *, source: Path | None = None
) -> dict[str, Any]:
    """The session's own recorded identity, project and module are this target's."""
    require(
        not record["mismatches"],
        f"Freshness mismatched on its own target: {record['mismatchRecords']!r}",
    )
    require(
        record["status"] in {"PASS", "WARN"},
        f"Freshness reported {record['status']!r} with no mismatch",
    )
    if record["status"] == "WARN":
        require(
            bool(record["warnings"]),
            "Freshness warned without naming what evidence was incomplete",
        )
    require(
        record["process"]["process_id"] == pid,
        f"Freshness saw PID {record['process']['process_id']!r}, not the owned {pid}",
    )
    require(
        record["workspace"]["matched"] is True,
        f"Freshness workspace matched={record['workspace']['matched']!r}",
    )
    require(
        any(same_path(path, program) for path in record["modules"]["paths"]),
        f"The owned module {program} is not in the reported module paths "
        f"{record['modules']['paths']!r}",
    )
    require(
        any(same_path(path, program) for path in record["artifacts"]["existing"]),
        f"The owned artifact {program} is not among the existing artifacts "
        f"{record['artifacts']['existing']!r}",
    )
    if source is not None:
        loaded = record["loaded_sources"]
        expected = loaded["expected"]
        require(len(expected) == 1 and same_path(expected[0], source),
                "Freshness did not retain the owned source expectation")
        paths = loaded["paths"]
        if paths:
            require(any(same_path(path, source) for path in paths), "Freshness did not observe the expected owned source")
        else:
            require(record["status"] == "WARN" and "loaded_sources_unavailable" in record["warnings"],
                    "Freshness claimed the expected source was checked without an inventory")
    return {
        "status": record["status"],
        "processId": record["process"]["process_id"],
        "processName": record["process"]["process_name"],
        "workspaceMatched": record["workspace"]["matched"],
        "moduleCount": record["modules"]["count"],
        "moduleNamed": True,
        "artifactPresent": True,
        "loadedSourceCount": record["loaded_sources"]["count"],
        "warnings": record["warnings"],
        "mismatches": record["mismatches"],
    }


def require_mismatched_freshness(
    record: dict[str, Any], pid: int, label: str
) -> dict[str, Any]:
    """A label that is not this target's name fails, and only that label fails."""
    require(record["status"] == "FAIL", f"A wrong label reported {record['status']!r}, not FAIL")
    require(
        record["mismatches"] == ["process_name_mismatch"],
        f"A wrong label produced {record['mismatches']!r}, not one name mismatch",
    )
    mismatch = next(
        entry
        for entry in record["mismatchRecords"]
        if entry.get("kind") == "process_name_mismatch"
    )
    require(
        mismatch.get("expected") == label,
        f"The mismatch recorded expected={mismatch.get('expected')!r}, not {label!r}",
    )
    actual = record["process"]["process_name"]
    require(
        bool(isinstance(actual, str) and actual and actual.casefold() != label.casefold()),
        f"The mismatch actual {mismatch.get('actual')!r} is not the target's own name",
    )
    require(
        mismatch.get("actual") == actual,
        f"The mismatch actual {mismatch.get('actual')!r} disagrees with the reported "
        f"process name {actual!r}",
    )
    require(
        record["process"]["process_id"] == pid,
        f"The mismatch case compared PID {record['process']['process_id']!r}, not {pid}",
    )
    require(
        record["workspace"]["matched"] is True,
        "The mismatch case was not addressed to this session's workspace",
    )
    return {
        "status": record["status"],
        "processId": record["process"]["process_id"],
        "processName": actual,
        "label": label,
        "mismatches": record["mismatches"],
        "workspaceMatched": record["workspace"]["matched"],
    }


def require_activity(record: dict[str, Any], pid: int, window_ms: int) -> dict[str, Any]:
    """A plausible measurement for the requested window on the owned PID that emitted output."""
    require(
        record["windowMs"] == window_ms,
        f"The activity reply observed {record['windowMs']} ms, not {window_ms}",
    )
    elapsed = record["elapsedMs"]
    require(
        isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool),
        f"The activity reply carries no numeric elapsedMs: {elapsed!r}",
    )
    require(
        math.isfinite(elapsed) and elapsed > 0,
        f"The measured interval {elapsed!r} ms is not a real positive duration",
    )
    started, ended = record["startedAt"], record["endedAt"]
    require(
        isinstance(started, (int, float)) and isinstance(ended, (int, float)),
        f"The activity reply carries no start/end readings: {started!r} to {ended!r}",
    )
    require(
        abs(elapsed - (ended - started) * 1000) <= ELAPSED_CONSISTENCY_MS,
        f"The reported interval {elapsed!r} ms disagrees with its own readings "
        f"{started!r} to {ended!r}",
    )
    require(
        elapsed >= window_ms - TIMER_GRANULARITY_MS,
        f"The measured interval {elapsed!r} ms is too short for a {window_ms} ms wait",
    )
    require(
        record["start"]["state"] == "running",
        f"The window started in state {record['start']['state']!r}, not running",
    )
    require(
        record["start"]["debuggeePid"] == pid and record["end"]["debuggeePid"] == pid,
        f"The window covers {record['start']['debuggeePid']!r} to "
        f"{record['end']['debuggeePid']!r}, not {pid}",
    )
    require(
        record["end"]["state"] == "running",
        f"The window ended in state {record['end']['state']!r}, not running",
    )
    require(
        record["observedActivity"] is True,
        "The window reports no activity while the fixture is sleeping in its loop",
    )
    require(
        isinstance(record["deltas"]["outputEvents"], int)
        and record["deltas"]["outputEvents"] >= 1,
        f"The window counted {record['deltas']['outputEvents']!r} output events",
    )
    require(
        "outputEvents" in record["activitySignals"],
        f"The window's signals {record['activitySignals']!r} do not name output",
    )
    require(
        record["instructionsExecuted"] == {
            "available": False,
            "reason": (
                "The current NetCoreDbg/DAP capability surface exposes no "
                "executed-instruction counter."
            ),
        },
        f"instructionsExecuted changed shape: {record['instructionsExecuted']!r}",
    )
    return {
        "windowMs": record["windowMs"],
        "elapsedMs": record["elapsedMs"],
        "start": record["start"],
        "end": record["end"],
        "deltas": record["deltas"],
        "observedActivity": record["observedActivity"],
        "activitySignals": record["activitySignals"],
    }


def heartbeat_iterations(text: str, *, start: int = 0) -> list[int]:
    return [int(match[1]) for match in HEARTBEAT_LINE.finditer(text, start)]


def heartbeat_candidate(before: str, after: str, *, after_iteration: int = 0) -> dict[str, Any] | None:
    """Return progress or wait for a complete qualifying line; reject inconsistent output."""
    require(after.startswith(before), "No new heartbeat can be attributed to a replaced output buffer")
    previous = heartbeat_iterations(before)
    # A line might start in the old snapshot and only become complete in the new one.
    fresh = heartbeat_iterations(after, start=before.rfind("\n") + 1)
    if not fresh:
        return None
    require(fresh[0] > max(previous, default=0) and
            all(first < second for first, second in zip(fresh, fresh[1:])),
            "No new heartbeat advanced during the window")
    if fresh[-1] <= after_iteration:
        return None
    return {
        "before": len(previous),
        "after": len(previous) + len(fresh),
        "new": len(fresh),
        "sample": f"{HEARTBEAT_PREFIX}{fresh[-1]}",
    }


def require_heartbeat(before: str, after: str) -> dict[str, Any]:
    """Require a heartbeat that became complete after the first output snapshot."""
    candidate = heartbeat_candidate(before, after)
    if candidate is None:
        raise ValueError("No new heartbeat advanced during the window")
    return candidate


def require_stopped_activity(refusal: str, state: str | None) -> dict[str, Any]:
    """The tool refuses outside a running session and names the requirement."""
    require(
        "RUNNING" in refusal.upper(),
        f"The stopped activity refusal {refusal!r} does not name the running requirement",
    )
    require(state == "idle", f"The stopped session reports state {state!r}, not idle")
    return {"refusal": refusal, "state": state}


def require_stopped_freshness(record: dict[str, Any]) -> dict[str, Any]:
    """After the stop the tool reports no live process instead of a stale one."""
    require(
        record["status"] == "WARN",
        f"A stopped session reported freshness {record['status']!r}",
    )
    require(
        record["warnings"] == ["process_id_unavailable"],
        f"A stopped session warned {record['warnings']!r}",
    )
    require(
        record["process"]["process_id"] is None,
        f"A stopped session still reports PID {record['process']['process_id']!r}",
    )
    require(
        not record["mismatches"],
        f"A stopped session mismatched on {record['mismatchRecords']!r}",
    )
    return {
        "status": record["status"],
        "reason": record["reason"],
        "processId": None,
        "warnings": record["warnings"],
        "mismatches": record["mismatches"],
    }


def require_not_live(state: dict[str, Any]) -> dict[str, Any]:
    """The stopped state names no live debuggee and does not claim liveness."""
    data = _data(state)
    require(data.get("state") == "idle", f"Stopped state is {data.get('state')!r}, not idle")
    require(
        data.get("debuggeePid") is None,
        f"Stopped state still reports debuggeePid={data.get('debuggeePid')!r}",
    )
    require(
        data.get("debuggeeAlive") is False,
        f"Stopped state reports debuggeeAlive={data.get('debuggeeAlive')!r}",
    )
    return {
        "state": data.get("state"),
        "debuggeePid": data.get("debuggeePid"),
        "debuggeeAlive": data.get("debuggeeAlive"),
    }


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)
