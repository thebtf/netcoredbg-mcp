"""Observe an installed stock debugger's managed values and original target lifetime."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import psutil

from .installed_reference_consumer import PROTOCOL
from .native_inspection_runner import InspectionWire, data
from .native_install_journey import Family, private_env, same_file
from .native_install_preservation import run
from .native_install_runner import prepare, require, save, sha256
from .native_smoke_plan_files import plan_source, validation_error

FIXTURE = "NativeValueApp"
PLATFORMS = ("windows-x64", "linux-x64")
NUMBERS = (5, 2, 5, -4, 9, 13, 2)


def only(rows, field, expected):
    found = [row for row in rows if row.get(field) == expected]
    require(len(found) == 1, f"Expected one {field}={expected!r}, found {len(found)}")
    return found[0]


def fixture_rows(raw, nonce, target, *, closed=False):
    pid, birth = target
    rows = []
    for raw_row in raw.splitlines(keepends=True):
        if not raw_row.endswith(b"\n"):
            require(not closed, "Incomplete final fixture row")
            break
        row = json.loads(raw_row)
        require(type(row["sequence"]) is int and row["sequence"] == len(rows) + 1 and row["nonce"] == nonce
                and row["pid"] == pid and abs(row["birthUnixTicks"] / 10_000_000 - birth) < 1,
                "Fixture progress was not from the original owned birth")
        rows.append(row)
    return rows


def require_snapshot_effect(diff, snapshots):
    require([row["name"] for row in snapshots] == ["before", "after"] and all("Inspect" in row["frame"] for row in snapshots),
            "Snapshot listing does not retain both captures of the selected frame")
    selected = only(diff["changed"], "name", "selectedValue")
    require((diff["snapshot1"], diff["snapshot2"], selected["old_value"], selected["new_value"]) == ("before", "after", "41", "73"),
            "Snapshot diff did not retain the independently known old and new selected values")
    require("callerSentinel" not in {row["name"] for row in (*diff["changed"], *diff["added"], *diff["removed"])},
            "Snapshot incorporated a value from the caller")


def require_collection(summary, sample):
    def elements(field):
        return tuple(int(item["value"]) for item in summary[field])
    require(summary["count"] == len(NUMBERS) and summary["sum"] == sum(NUMBERS)
            and summary["min"] == min(NUMBERS) and summary["max"] == max(NUMBERS)
            and summary["duplicate_count"] == len(NUMBERS) - len(set(NUMBERS))
            and elements("first_items") == NUMBERS[:sample] and elements("last_items") == NUMBERS[-sample:],
            "Collection sample or statistics do not match independently known fixture contents")


def require_object_depth(default, shallow, limited):
    leaf = "Child.Branch.Number"
    deep_properties, shallow_properties, limited_properties = (item["properties"] for item in (default, shallow, limited))
    require(default["depth_reached"] == 2 and shallow["depth_reached"] == 1
            and only(shallow_properties, "path", "Child.Label")["value"] == '"NCD040-child"'
            and only(deep_properties, "path", leaf)["value"] == "17"
            and not any(row["path"] == leaf for row in shallow_properties)
            and limited["truncated"] is True and limited_properties == deep_properties[:1],
            "Object depth or property limits did not change the witnessed path")


def running_evaluation_outcome(reply, side):
    if (side == "reference" and reply.get("state") == "running"
            and reply.get("error") == "Program did not pause within 5 seconds"
            and "data" not in reply and "protocolError" not in reply):
        return "released-pause-timeout"
    require(data(reply, state="running")["result"] == "42", "Quick evaluation failed to resume its own pause stop")
    return "evaluated-and-resumed"


class ValueWitness:
    def __init__(self, path, nonce, family, program):
        self.path, self.nonce, self.family, self.program = path, nonce, family, program
        self.target = None

    def sample(self):
        self.family.sample(self.program)
        targets = self.family.current_targets()
        if targets:
            require(len(targets) == 1 and self.target in (None, targets[0]), "Fixture identity is ambiguous")
            self.target = targets[0]

    def live(self):
        if self.target is None:
            return False
        try:
            process = self.family.process(self.target[0])
            return process.create_time() == self.target[1] and process.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    def rows(self, *, closed=False):
        if self.target is None or not self.path.is_file():
            return []
        return fixture_rows(self.path.read_bytes(), self.nonce, self.target, closed=closed)

    async def until(self, condition, diagnostic):
        try:
            async with asyncio.timeout(12):
                while True:
                    self.sample()
                    rows = self.rows()
                    if condition(rows):
                        return rows
                    await asyncio.sleep(.075)
        except TimeoutError as exc:
            raise TimeoutError(diagnostic) from exc


async def launch_value_fixture(wire, witness, source):
    launch = asyncio.create_task(wire.tool("launch", "start_debug", program=str(witness.program), cwd=str(source.parent), pre_build=False,
        env={"NCD040_ORACLE_DIR": str(witness.path.parent), "NCD040_ORACLE_NONCE": witness.nonce}))
    try:
        while not launch.done():
            witness.sample()
            await asyncio.wait((launch,), timeout=.05)
        require(data(await launch)["success"] is True, "Fixture launch was refused")
    finally:
        if not launch.done():
            launch.cancel()
            await asyncio.gather(launch, return_exceptions=True)


async def select_value_frame(wire, witness, source, marker):
    point = data(await wire.tool("set-inspection-breakpoint", "add_breakpoint", file=str(source), line=marker))
    require(point["line"] == marker, "Fixture breakpoint was registered on a different line")
    await launch_value_fixture(wire, witness, source)
    await witness.until(lambda rows: witness.live() and any(row["phase"] == "before" for row in rows), "Fixture never reached the breakpoint")
    async with asyncio.timeout(12):
        for ordinal in range(1, 150):
            state = data(await wire.tool(f"stop-{ordinal}", "get_debug_state"))
            if state["state"] == "stopped":
                break
            require(state["state"] == "running", "Target exited before observing the requested stop")
            await asyncio.sleep(.075)
        else:
            raise ValueError("The original fixture did not report a stopped state")
    require(state["state"] == "stopped" and state["stopReason"] == "breakpoint" and state["debuggeePid"] == witness.target[0]
            and [(r["phase"], r["value"]) for r in witness.rows()] == [("entry", 909), ("before", 41)],
            "The stop was not the original selected value frame")
    frames = data(await wire.tool("frames", "get_call_stack", levels=3), state="stopped")["frames"]
    selected, caller = frames[:2]
    selected_source = selected["source"]
    if isinstance(selected_source, dict):
        selected_source = selected_source["path"]
    require("Inspect" in selected["name"] and "Main" in caller["name"] and selected["line"] == marker
            and isinstance(selected_source, str) and same_file(selected_source, source), "Wrong selected and caller frames")
    return selected, caller


async def inspect_values(wire, witness, source, marker, *, side):
    _, caller = await select_value_frame(wire, witness, source, marker)
    locs = data(await wire.tool("default-frame-scopes", "get_scopes"), state="stopped")
    reference = only(locs, "name", "Locals")["variablesReference"]
    parent = only(data(await wire.tool("caller-scopes", "get_scopes", frame_id=caller["id"]), state="stopped"), "name", "Locals")
    parent_vars = data(await wire.tool("caller-values", "get_variables", variables_reference=parent["variablesReference"]), state="stopped")
    require(only(parent_vars, "name", "callerSentinel")["value"] == "909", "Explicit caller frame did not expose its original sentinel")
    variables = data(await wire.tool("selected-values", "get_variables", variables_reference=reference), state="stopped")
    require(only(variables, "name", "selectedValue")["value"] == "41", "Selected stopped value differs from fixture evidence")
    numbers = only(variables, "name", "numbers")["variablesReference"]
    model = only(variables, "name", "model")["variablesReference"]
    for label, args, size in (("collection-default", {}, 5), ("collection-selected", {"sample_size": 2}, 2)):
        require_collection(data(await wire.tool(label, "analyze_collection", variables_reference=numbers, **args), state="stopped"), size)
    default_summary = data(await wire.tool("object-default", "summarize_object", variables_reference=model), state="stopped")
    shallow_summary = data(await wire.tool("object-shallow", "summarize_object", variables_reference=model, max_depth=1), state="stopped")
    short_summary = data(await wire.tool("object-limited", "summarize_object", variables_reference=model, max_properties=1), state="stopped")
    require_object_depth(default_summary, shallow_summary, short_summary)
    for label, args, expected in (("evaluate-selected", {"expression": "selectedValue + 1"}, "42"),
                                  ("evaluate-caller", {"expression": "callerSentinel", "frame_id": caller["id"]}, "909")):
        require(data(await wire.tool(label, "evaluate_expression", **args), state="stopped")["result"] == expected,
                "Evaluation did not read the intended frame")
    require(data(await wire.tool("snapshot-before", "create_snapshot", name="before"), state="stopped")["name"] == "before",
            "Initial snapshot not committed")
    renewed = data(await wire.tool("before-write-frames", "get_call_stack", levels=1), state="stopped")["frames"][0]
    scope = only(data(await wire.tool("before-write-scope", "get_scopes", frame_id=renewed["id"]), state="stopped"), "name", "Locals")
    mutated = data(await wire.tool("set-selected", "set_variable", variables_reference=scope["variablesReference"], name="selectedValue", value="73"), state="stopped")
    require(mutated["value"] == "73", "The debugger did not report the requested value")
    require(data(await wire.tool("snapshot-after", "create_snapshot", name="after"), state="stopped")["name"] == "after", "Changed snapshot not committed")
    listing = data(await wire.tool("snapshot-list", "list_snapshots"), state="stopped")["snapshots"]
    diff = data(await wire.tool("snapshot-diff", "diff_snapshots", name1="before", name2="after"), state="stopped")
    require_snapshot_effect(diff, listing)

    pending = await wire.request_tool("continue-to-running", "continue_execution")
    try:
        running = await witness.until(lambda rows: sum(row["phase"] == "running" for row in rows) >= 3, "Changed target made no progress")
        require(only(running, "phase", "after")["value"] == 73, "Original target did not record the changed value")
        output = data(await wire.tool("changed-output", "get_output_tail", lines=10, category="stdout"), state="running")
        require("NCD040_VALUE=73" in output["output"].splitlines(), "Captured stdout omitted the changed value")
        observed = await wire.tool("running-evaluation", "quick_evaluate", expression="6 * 7")
        evaluation = running_evaluation_outcome(observed, side)
        after_evaluation = len(witness.rows())
        await witness.until(lambda rows: witness.live() and len(rows) >= after_evaluation + 3, "Target made no progress after evaluation")
    finally:
        witness.path.with_suffix(".finish").touch(exist_ok=False)
    await wire.take(pending)
    final = await witness.until(lambda rows: not witness.live() and any(r["phase"] == "caller-after" for r in rows), "Original value target did not exit naturally")
    require(only(final, "phase", "final")["value"] == 86 and only(final, "phase", "caller-after")["value"] == 909,
            "Fixture observed an unrelated write or lost its nested values")
    async with witness.family.monitor_shutdown():
        closed = await wire.tool("close-session", "stop_debug")
    require(data(closed, state="idle")["success"] is True, "Session was not retired after target exit")
    return evaluation


SMOKE_EVALUATION_PATH = "debug.evaluate.answer"


def require_smoke_evaluation(result, target_value):
    actual = str(target_value + 1)
    require(result["status"] == "FAIL" and result["action_count"] == 0 and result["cleanup"]["status"] == "PASS",
            "Smoke evaluation did not stop on the after assertion")
    case, = result["cases"]
    transition, = case["transitions"]
    require(case["id"] == "stopped" and transition["id"] == "sample"
            and case["status"] == transition["status"] == "FAIL", "Wrong retained case or transition")
    for phase, status in (("before", "PASS"), ("after", "FAIL")):
        row, = transition["probes"][phase]
        require(row["kind"] == "debug.evaluate" and row["path"] == SMOKE_EVALUATION_PATH and row["name"] == "answer"
                and row["value"] == actual and row["expected"] == "43" and row["status"] == status
                and row.get("reason") == (None if phase == "before" else "expected value did not match")
                and transition[phase] == {SMOKE_EVALUATION_PATH: actual},
                f"The {phase} evaluation does not match the original fixture or phase semantics")
    require(transition["diff"] == {}, "Identical observed values produced a diff")


async def inspect_smoke_evaluation(wire, witness, source, marker):
    await select_value_frame(wire, witness, source, marker)
    before = witness.rows()
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "stopped", "transitions": [{
        "id": "sample", "settle": {"idle_ms": 0}, "probes": [{
            "kind": "debug.evaluate", "name": "answer", "expression": "selectedValue + 1", "expected": "43",
        }],
    }]}]}
    validated = data(await wire.tool("smoke-validate", "runtime_smoke_validate_plan", plan=plan))
    require(validated["status"] == "PASS" and validated["can_run"] is True, f"Smoke plan refused at validation: {validated}")
    result = data(await wire.tool("smoke-evaluate", "run_runtime_smoke", plan=plan))
    require_smoke_evaluation(result, only(before, "phase", "before")["value"])
    await retire_stopped_smoke_fixture(wire, witness, before)
    return result


async def retire_stopped_smoke_fixture(wire, witness, before):
    require(witness.live() and witness.rows() == before, "Smoke observation resumed or replaced the actual stopped target")
    witness.path.with_suffix(".finish").touch(exist_ok=False)
    pending = await wire.request_tool("continue-after-smoke", "continue_execution")
    final = await witness.until(lambda rows: not witness.live() and any(r["phase"] == "caller-after" for r in rows),
                                "Original fixture did not exit after the separate continue")
    await wire.take(pending)
    require(only(final, "phase", "after")["value"] == 41 and only(final, "phase", "final")["value"] == 54,
            "Smoke evaluation changed the independently observed selected value")
    async with witness.family.monitor_shutdown():
        closed = await wire.tool("close-session", "stop_debug")
    require(data(closed, state="idle")["success"] is True, "Session was not retired after target exit")


async def inspect_nested_oracles(wire, witness, source, marker, out, *, diagnostic_only=False, plan_from_file=False):
    from .native_smoke_app_diagnostics import CONDITION, SCHEMA

    await select_value_frame(wire, witness, source, marker)
    before = witness.rows()
    pid, birth = witness.target
    artifact = source.parent / f"{witness.nonce}-nested-diagnostic.json"
    limits = {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32_768}
    redaction = {"omit_fields": ["raw_tree"]}
    artifact_payload = {"schema": SCHEMA, "app": {"name": FIXTURE, "process_id": pid}, "status": "PASS",
                        "observations": [{"id": "ready", "status": "PASS",
                                          "value": {"ready": True, "nonce": witness.nonce}}],
                        "limits": limits, "redaction": redaction}
    save(artifact, artifact_payload)
    shutil.copyfile(artifact, out / "original-diagnostic.json")

    def pack(identifier, phase, leaf):
        return {"kind": "oracle_pack", "phase": phase, "name": identifier, "schema": SCHEMA, "id": identifier,
                "status": "PASS", "checks": [], "limits": limits, "sources": [{"id": identifier, "probe": leaf}]}

    plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "nested", "transitions": [{
        "id": "sample", "action": {"kind": "wait", "idle_ms": 1}, "settle": {"idle_ms": 0}, "probes": [
            pack("memory", "both", {"kind": "process.metric", "pid": pid}),
            pack("evaluation", "after", {"kind": "debug.evaluate", "expression": "selectedValue + 1"}),
            pack("diagnostic", "after", {"kind": "app_diagnostics", "schema": SCHEMA, "status": "PASS",
                "app": {"name": FIXTURE}, "limits": limits, "observations": [], "redaction": redaction,
                "wait_json": {"path": str(artifact), "timeout_ms": 0, "condition": {"jsonpath": CONDITION, "expected": True}}}),
        ],
    }]}]}
    includes_memory = not diagnostic_only and not plan_from_file
    if not includes_memory:
        probes = plan["cases"][0]["transitions"][0]["probes"]
        del probes[:2 if diagnostic_only else 1]
    retained = out / "nested-plan.json"
    path = source.parent / f"{witness.nonce}-{retained.name}" if plan_from_file else None
    if path is None:
        save(retained, plan)
        arguments = {"plan": plan}
    else:
        save(path, plan)
        shutil.copyfile(path, retained)
        arguments = {"plan_path": str(path)}

    def require_file_admission(validation):
        if path is not None:
            reason = validation_error(validation, plan_source(path, "json"))
            require(reason is None, f"Nested file plan admission: {reason}")

    validation = data(await wire.tool("nested-validate", "runtime_smoke_validate_plan", **arguments))
    require_file_admission(validation)
    require(validation["can_run"] is True and not validation.get("run_id") and witness.rows() == before,
            "Oracle validation refused the plan or advanced the target")

    def sample():
        process = witness.family.process(pid)
        require(witness.live() and process.create_time() == birth, "The original fixture was not available for the memory bracket")
        memory = process.memory_info()
        return memory.rss, memory.private

    low = sample() if includes_memory else None
    started = data(await wire.tool("nested-admit", "runtime_smoke_run_plan", **arguments))
    require_file_admission(started.get("validation", {}))
    run_id = started["run_id"]
    waited = data(await wire.tool("nested-wait", "runtime_smoke_wait_for_result", run_id=run_id, timeout_ms=8000))
    require(waited["run_id"] == run_id and waited["final"] is True, "Oracle wait did not finish the original run")
    result = data(await wire.tool("nested-result", "runtime_smoke_get_result", run_id=run_id))
    high = sample() if includes_memory else None
    if includes_memory:
        save(out / "memory-bracket.json", {"pid": pid, "birth": birth, "beforeBytes": low, "afterBytes": high})
    require(result["run_id"] == run_id and result["final"] is True and result["status"] == "PASS" and
            result["action_count"] == 1 and result["cleanup"]["status"] == "PASS", "Wrong original oracle run outcome")
    case, = result["cases"]
    transition, = case["transitions"]
    require(case["status"] == transition["status"] == "PASS", "A nested source failed its transition")
    phases = transition["probes"]
    diagnostic = phases["after"][-1]

    def observed(probe, identifier, kind):
        source_value, = probe["value"]["sources"]
        manifest, = probe["value"]["manifest"]["sources"]
        require(probe["kind"] == "oracle_pack" and probe["name"] == identifier and probe["status"] == "PASS" and
                source_value["kind"] == kind and source_value["id"] == identifier and source_value["status"] == "PASS" and
                manifest["id"] == identifier and manifest["classification"] == "ORACLE_SOURCE_PASS", "Wrong nested source or manifest")
        return source_value["value"]

    if not includes_memory:
        require(phases["before"] == [] and len(phases["after"]) == (1 if diagnostic_only else 2),
                "The nested plan dispatched another source")
    else:
        memory_before, = phases["before"]
        memory_after = phases["after"][0]
        require(len(phases["after"]) == 3, "The nested plan did not retain all three sources")
        assert low is not None and high is not None
        snapshot = observed(memory_before, "memory", "process.metric")
        difference = observed(memory_after, "memory", "process.metric")
        for i, base, change in ((0, "working_set_mb", "working_set_delta_mb"), (1, "private_bytes_mb", "private_bytes_delta_mb")):
            baseline, delta = snapshot[base], difference[change]
            left, right = sorted((low[i] / 1048576, high[i] / 1048576))
            require(type(baseline) in (int, float) and type(delta) in (int, float) and
                    all(0 < bound and left - 1 <= bound <= right + 1 for bound in (baseline, baseline + delta)),
                    "Nested metric did not match the original fixture memory")
        require(type(difference["action_latency_ms"]) is int, "The nested metric lost its elapsed latency")
    if not diagnostic_only:
        evaluation = phases["after"][-2]
        require(observed(evaluation, "evaluation", "debug.evaluate") == str(only(before, "phase", "before")["value"] + 1),
                "The nested expression did not read the original stopped frame")
    diagnostic_value = observed(diagnostic, "diagnostic", "app_diagnostics")
    freshness = diagnostic_value["freshness"]
    require(diagnostic_value["observations"] == artifact_payload["observations"] and
            diagnostic_value["wait_json"]["condition"] == {"jsonpath": CONDITION, "expected": True, "matched": True, "value": True} and
            diagnostic_value["manifest"]["sources"][0]["classification"] == "APP_DIAGNOSTICS_OBSERVED" and
            freshness["status"] == "PASS" and freshness["process"]["process_id"] == freshness["process"]["expected_process_id"] == pid,
            "The nested diagnostic did not return and check the original scoped artifact")
    if path is not None:
        require(path.read_bytes() == retained.read_bytes(), "The admitted nested plan file changed")
    await retire_stopped_smoke_fixture(wire, witness, before)
    return result


def require_running_smoke_evaluation(result, expected):
    require(result["status"] == "PASS" and result["action_count"] == 0 and result["cleanup"]["status"] == "PASS",
            f"Running smoke probe did not complete: {result}")
    case, = result["cases"]
    transition, = case["transitions"]
    sample, = transition["probes"]["after"]
    require(case["id"] == "running" and transition["id"] == "sample" and case["status"] == transition["status"] == "PASS"
            and not transition["probes"]["before"] and transition["before"] == {}
            and (sample["path"], sample["kind"], sample["name"], sample["status"], sample["value"])
            == (SMOKE_EVALUATION_PATH, "debug.evaluate", "answer", "PASS", expected)
            and "expected" not in sample and transition["after"] == {SMOKE_EVALUATION_PATH: expected},
            "The after probe did not retain the result of the requested calculation")


async def inspect_running_smoke_evaluation(wire, witness, source):
    await launch_value_fixture(wire, witness, source)
    finish = witness.path.with_suffix(".finish")
    try:
        await witness.until(lambda rows: witness.live() and sum(row["phase"] == "running" for row in rows) >= 3,
                            "Original console never began running before the smoke probe")
        state = data(await wire.tool("before-running-smoke", "get_debug_state"), state="running")
        require(state["debuggeePid"] == witness.target[0], "MCP did not report the original running target")
        operand = int(witness.nonce[:3], 16)
        plan = {"schema": "netcoredbg.runtime_smoke.v2", "cases": [{"id": "running", "transitions": [{
            "id": "sample", "settle": {"idle_ms": 0}, "probes": [{
                "kind": "debug.evaluate", "name": "answer", "phase": "after", "expression": f"{operand} * 13 + 7",
            }],
        }]}]}
        validation = data(await wire.tool("running-smoke-validate", "runtime_smoke_validate_plan", plan=plan), state="running")
        require(validation["can_run"] is True and not validation.get("run_id"), "Validation did not admit the running smoke plan")
        result = data(await wire.tool("running-smoke-run", "run_runtime_smoke", plan=plan), state="running")
        require_running_smoke_evaluation(result, str(operand * 13 + 7))
        after_probe = len(witness.rows())
        await witness.until(lambda rows: witness.live() and len(rows) >= after_probe + 3,
                            "The original console did not continue after the smoke result")
    finally:
        finish.touch(exist_ok=False)
    final = await witness.until(lambda rows: not witness.live() and any(row["phase"] == "caller-after" for row in rows),
                                "The original console did not exit on its independent finish marker")
    require(only(final, "phase", "before")["value"] == only(final, "phase", "after")["value"] == 41
            and only(final, "phase", "final")["value"] == 54, "The evaluation changed the original fixture values")
    async with witness.family.monitor_shutdown():
        closed = await wire.tool("close-session", "stop_debug")
    require(data(closed, state="idle")["success"] is True, "Original debugger session did not retire")
    return result


NAMED_V1_OPERATIONS = ("debug.evaluate", "process.registry.count", "debug.stop", "process.registry.count")


def require_named_v1_smoke(result, *, side, target_value, thread, frame, registry_pids):
    require(result["status"] == "PASS" and type(result["action_count"]) is int and result["action_count"] == 4
            and result["failed_assertions"] == [], f"Named v1 plan did not pass all four assertions: {result}")
    steps = result["completed_steps"]
    require([(step["phase"], step["name"], step["status"]) for step in steps] ==
            [("assertion", name, "PASS") for name in NAMED_V1_OPERATIONS], "Wrong ordered named assertions")
    evaluated, before, stop, after = (step["result"] for step in steps)
    actual = str(target_value + 1)
    # v0.23.17 reads the current stopped frame and ignores selector arguments.
    # The candidate retains the exact frame ID inside result and mirrors positive IDs outside.
    inner_selector = {"thread_id": thread, "frame_id": frame} if side == "candidate" else {}
    outer_selector = {key: value for key, value in inner_selector.items() if value > 0}
    inner = evaluated["result"]
    expected = {"status": "PASS", "value": actual, "type": "int", **outer_selector,
                "result": {"result": actual, "type": "int", "variablesReference": 0, **inner_selector}}
    require(evaluated == expected and type(inner["variablesReference"]) is int
            and all(type(evaluated[key]) is int for key in outer_selector)
            and all(type(inner[key]) is int for key in inner_selector),
            f"The {side} evaluation did not bind the stopped local to its public result: {evaluated}")
    rows = before["alive"]
    require(before["status"] == "PASS" and type(before["count"]) is int and before["count"] == len(rows) == len(registry_pids)
            and type(before["remaining_owners"]) is int and before["remaining_owners"] == 1
            and all(row["alive"] is True and type(row["pid"]) is int for row in rows)
            and {(row["role"], row["pid"]) for row in rows} == set(registry_pids.items()),
            f"The pre-stop count did not report the original registry identities: {before}")
    require(stop == {"status": "PASS", "mode": "graceful", "result": {"success": True}}
            and stop["result"]["success"] is True, f"The named graceful stop returned the wrong receipt: {stop}")
    require(after == {"status": "PASS", "count": 0, "alive": [], "remaining_owners": 0}
            and type(after["count"]) is type(after["remaining_owners"]) is int,
            f"The named stop did not leave an empty registry: {after}")
    require(result["cleanup"] == {"status": "PASS", "attempted": ["runtime_smoke_reset"], "failures": [],
                                 "restored_files": [], "debug_stop": None, "reset_failures": [],
                                 "remaining_runtime_smoke_state": {"instrumentation_groups": [], "output_checkpoints": []}},
            f"Expected exact cleanup without another stop: {result['cleanup']}")


async def inspect_named_v1_smoke(wire, witness, source, marker, adapter, out, *, side):
    selected, _ = await select_value_frame(wire, witness, source, marker)
    stopped = data(await wire.tool("named-v1-context", "get_stop_context", include_output_tail=0), state="stopped")
    thread, frame = stopped["threadId"], selected["id"]
    require(stopped["reason"] == "breakpoint" and type(thread) is int and thread > 0 and type(frame) is int
            and stopped["frames"][0]["id"] == frame, "The fixture breakpoint lost its stopped thread or Inspect frame")
    frames = data(await wire.tool("named-v1-thread-frames", "get_call_stack", thread_id=thread, levels=32), state="stopped")["frames"]
    require(only(frames, "name", selected["name"])["id"] == frame, "The Inspect frame was not unique on the stopped thread")
    raw_before = witness.path.read_bytes()
    target = witness.target
    target_value = only(fixture_rows(raw_before, witness.nonce, target, closed=True), "phase", "before")["value"]
    require(only(stopped["locals"], "name", "selectedValue")["value"] == str(target_value) == "41",
            "The original stopped local disagrees with the fixture bytes")

    family = witness.family
    witness.sample()
    adapter_identity, = family.current_adapters(str(adapter))
    originals = {"target": target, "stockAdapter": adapter_identity}
    registry_pids = {"debuggee": target[0]}
    if side == "candidate" and os.name == "posix":
        guardian = family.process(adapter_identity[0]).ppid()
        originals["adapterGuardian"] = (guardian, family.process(guardian).create_time())
        require(originals["adapterGuardian"] in family.seen, "The registry guardian was not an observed stock-adapter parent")
        registry_pids["adapter_guardian"] = guardian
    else:
        registry_pids["netcoredbg"] = adapter_identity[0]

    def alive(identity):
        pid, birth = identity
        try:
            process = family.process(pid)
            return process.create_time() == birth and process.status() != psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            return False

    plan = {"schema": "netcoredbg.runtime_smoke.v1", "assertions": [
        {"name": name, "args": args} for name, args in zip(NAMED_V1_OPERATIONS, (
            {"expression": "selectedValue + 1", "thread_id": thread, "frame_name": selected["name"]},
            {}, {"mode": "graceful"}, {},
        ), strict=True)
    ]}
    validated = data(await wire.tool("named-v1-validate", "runtime_smoke_validate_plan", plan=plan), state="stopped")
    require(validated["status"] == "PASS" and validated["can_run"] is True and validated["validation_errors"] == []
            and not any(field in validated for field in ("run_id", "completed_steps", "action_count", "cleanup")),
            f"Validation did not return a validate-only v1 receipt: {validated}")
    after_validation = data(await wire.tool("named-v1-validated-context", "get_stop_context", include_output_tail=0), state="stopped")
    require(after_validation["threadId"] == thread and after_validation["reason"] == "breakpoint"
            and after_validation["frames"][0] == stopped["frames"][0]
            and only(after_validation["locals"], "name", "selectedValue") == only(stopped["locals"], "name", "selectedValue")
            and all(alive(identity) for identity in originals.values()) and witness.path.read_bytes() == raw_before,
            "Validation changed the original stopped frame, local, fixture bytes or debugger lifetime")

    async with family.monitor_shutdown():
        reply = await wire.tool("named-v1-result", "run_runtime_smoke", plan=plan)
    raw_after = witness.path.read_bytes()
    after_liveness = {role: alive(identity) for role, identity in originals.items()}
    finish_exists = witness.path.with_suffix(".finish").exists()
    family_complete = family.sample(witness.program)
    stdin_open = not wire.process.stdin.is_closing() and wire.process.returncode is None
    save(out / "named-v1.json", {"identities": originals, "registryPids": registry_pids,
         "threadId": thread, "frameId": frame, "frameName": selected["name"], "localValue": target_value,
         "validationRequestId": wire.calls["named-v1-validate"], "resultRequestId": wire.calls["named-v1-result"],
         "witnessBeforeHex": raw_before.hex(), "witnessAfterHex": raw_after.hex(),
         "aliveBeforeEof": after_liveness, "familyCompleteBeforeEof": family_complete,
         "stdinOpen": stdin_open, "finishMarkerExists": finish_exists})
    result = data(reply, state="idle")
    require(stdin_open and family_complete and not any(after_liveness.values()) and family.current_targets() == [target]
            and family.current_adapters(str(adapter)) == [adapter_identity],
            "The original stopped target, stock adapter or its owner did not drain before EOF without replacement")
    require(raw_after == raw_before and not finish_exists, "The named plan advanced the fixture or used a separate finish signal")
    require_named_v1_smoke(result, side=side, target_value=target_value, thread=thread, frame=frame, registry_pids=registry_pids)
    return result


async def observe(side, entry, adapter, environment, cwd, out, program, source, marker, *, exercise=None, smoke_evaluation=None):
    require(exercise is None or smoke_evaluation is None, "Select a console exercise or smoke evaluation, not both")
    evaluation_key = "scenario" if exercise is not None else (
        "smokeEvaluation" if smoke_evaluation is not None else "runningEvaluation")
    family = Family()
    nonce = uuid4().hex
    witness = ValueWitness(cwd / f"{nonce}.jsonl", nonce, family, program)
    args = ["--legacy-compat"] if side == "candidate" else []
    args += ["--project", str(source.parent)]
    out.mkdir()
    with (out / "stderr.log").open("xb") as stderr:
        proc = await asyncio.create_subprocess_exec(str(entry), *args, cwd=cwd,
            env={**environment, "NETCOREDBG_PATH": str(adapter)}, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=4 * 1024 * 1024)
        wire = InspectionWire(proc)
        failure, evaluation, eof, forced = None, None, False, False
        try:
            init = await wire.request("initialize", {"protocolVersion": PROTOCOL,
                "clientInfo": {"name": "native-values", "version": "1"}, "capabilities": {}})
            require(init.get("protocolVersion") == PROTOCOL, "Wrong installed MCP dialect")
            await wire.send(method="notifications/initialized", params={})
            family.sample()
            family.begin()
            if exercise is not None:
                evaluation = await exercise(wire, witness, source, marker)
            elif smoke_evaluation == "running":
                evaluation = await inspect_running_smoke_evaluation(wire, witness, source)
            elif smoke_evaluation == "named-v1":
                evaluation = await inspect_named_v1_smoke(wire, witness, source, marker, adapter, out, side=side)
            elif smoke_evaluation == "stopped":
                evaluation = await inspect_smoke_evaluation(wire, witness, source, marker)
            elif smoke_evaluation in ("nested", "nested-diagnostic", "nested-plan-file"):
                evaluation = await inspect_nested_oracles(wire, witness, source, marker, out,
                                                          diagnostic_only=smoke_evaluation == "nested-diagnostic",
                                                          plan_from_file=smoke_evaluation == "nested-plan-file")
            else:
                evaluation = await inspect_values(wire, witness, source, marker, side=side)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError) as exc:
            failure = f"{type(exc).__name__}: {exc}"
        finally:
            assert proc.stdin is not None and proc.stdout is not None
            async with family.monitor_shutdown():
                proc.stdin.close()
                try:
                    async with asyncio.timeout(10):
                        tail = await proc.stdout.read()
                        if tail:
                            (out / "unclaimed-stdout.log").write_bytes(tail)
                        require(not tail, "Unclaimed MCP reply after stdin EOF")
                        await proc.wait()
                        eof = True
                except (TimeoutError, ValueError) as exc:
                    failure = failure or f"{type(exc).__name__}: {exc}"
                    if proc.returncode is None:
                        forced = True
                        proc.kill()
                        await proc.wait()
            cleanup = await family.closed()
            save(out / "frames.json", wire.frames)
            if witness.path.is_file():
                shutil.copyfile(witness.path, out / "fixture.jsonl")
            save(out / "observation.json", {"side": side, "peer": str(entry), "arguments": args,
                 "connection": {"pid": proc.pid, "observerPid": family.owner},
                 "calls": wire.calls, "target": witness.target, "nonce": nonce, "eof": eof, "forced": forced,
                 "peerExit": proc.returncode, "cleanup": cleanup, "failure": failure,
                 evaluation_key: evaluation})
    require(failure is None, f"{side} stock values: {failure}")
    require(eof and not forced and proc.returncode == 0 and cleanup["complete"] and not cleanup["remaining"]
            and witness.target is not None and family.current_adapters(str(adapter)), "Original value family did not drain")
    witness.rows(closed=True)
    if side == "candidate":
        require(any(row["image"] and same_file(row["image"], entry) for row in cleanup["observed"])
                and not any(Path(row["image"] or "").name.lower().startswith(("python", "pypy")) for row in cleanup["observed"]),
                "Native value inspection delegated outside the standalone product")
    return evaluation


async def capture_stock(root, inputs, evidence, *, smoke_evaluation=None):
    platform = inputs["platform"]
    native, wheel, project, sdk = (Path(inputs[k]) for k in ("host", "reference", "project", "buildSdk"))
    source = project.with_name("Program.cs")
    program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    marker, = (i for i, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1) if line.endswith("// NCD040_VALUE_STOP"))
    shutil.copyfile(source, evidence / "fixture-source.cs")
    setup_dir = root / "stock-setup"
    setup_dir.mkdir()
    setup = await run(native, ["--legacy-compat", "--setup"], cwd=setup_dir, env=private_env(setup_dir, platform, sdk, native, True))
    save(evidence / "stock-setup.json", setup)
    require(setup["code"] == 0, "Could not provision stock debugger on isolated worker")
    stock = Path(json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]["env"]["NETCOREDBG_PATH"]).resolve(strict=True)
    require(stock.is_relative_to(setup_dir / "home"), "Stock adapter is not in the private install")
    digest = sha256(stock)
    save(evidence / "identity.json", {**inputs, "stockSha256": digest, "fixtureSha256": sha256(program),
         "pdbSha256": sha256(program.with_suffix(".pdb")), "sourceSha256": sha256(source), "sourceMarker": marker})
    failures, evaluations = [], {}
    for side, entry in (("candidate", native), ("reference", wheel)):
        directory = root / side
        directory.mkdir()
        private = private_env(directory, platform, sdk, entry, side == "candidate")
        shutil.copytree(stock.parent, directory / "stock")
        adapter = directory / "stock" / stock.name
        require(sha256(adapter) == digest, "Stock peers use different binaries")
        try:
            evaluations[side] = await observe(side, entry, adapter, private, directory, evidence / side, program, source,
                                              marker, smoke_evaluation=smoke_evaluation)
        except ValueError as exc:
            failures.append(str(exc))
    save(evidence / "summary.json", {"card": "NCD-044" if smoke_evaluation else "NCD-040",
         "diagnostic": {"running": "smoke-running-evaluation", "stopped": "smoke-evaluation", "nested": "nested-oracles",
                        "nested-diagnostic": "nested-diagnostic", "named-v1": "smoke-named-v1"}.get(smoke_evaluation, "stock-values"),
         "failures": failures,
         ("smokeEvaluations" if smoke_evaluation else "runningEvaluations"): evaluations, "receipt": None})
    require(not failures, "; ".join(failures))


async def capture(platform, *, include_buffer, smoke_evaluation=None):
    root, inputs = prepare(platform, FIXTURE)
    evidence = root / "evidence"
    if not include_buffer:
        await capture_stock(root, inputs, evidence, smoke_evaluation=smoke_evaluation)
        return

    from .native_value_memory import capture_buffer

    for name, observe in (("stock", capture_stock), ("buffer", capture_buffer)):
        custody, output = root / name, evidence / name
        custody.mkdir()
        output.mkdir()
        await observe(custody, inputs, output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    journey = parser.add_mutually_exclusive_group()
    journey.add_argument("--include-buffer", action="store_true", help="Use the same installed bytes for the stock and artificial trials")
    journey.add_argument("--smoke-evaluation", dest="smoke_evaluation", action="store_const", const="stopped",
                         help="Compare only the two-phase stopped smoke probe")
    journey.add_argument("--smoke-running-evaluation", dest="smoke_evaluation", action="store_const", const="running",
                         help="Compare only the running smoke probe")
    journey.add_argument("--smoke-nested-oracles", dest="smoke_evaluation", action="store_const", const="nested",
                         help="Compare nested smoke sources on one original stopped Windows target")
    journey.add_argument("--smoke-nested-diagnostic", dest="smoke_evaluation", action="store_const", const="nested-diagnostic",
                         help="Compare only the nested app diagnostic on the original stopped Windows target")
    journey.add_argument("--smoke-named-v1", dest="smoke_evaluation", action="store_const", const="named-v1",
                         help="Compare the named v1 stopped evaluation and graceful registry shutdown")
    args = parser.parse_args()
    if args.smoke_evaluation in ("nested", "nested-diagnostic") and args.platform != "windows-x64":
        parser.error("The nested oracle stock launch proof requires Windows x64")
    asyncio.run(capture(args.platform, include_buffer=args.include_buffer, smoke_evaluation=args.smoke_evaluation))
