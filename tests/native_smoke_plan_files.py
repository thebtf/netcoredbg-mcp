"""Compare installed plan-file handling on the isolated NCD-044 hosted matrix."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PurePath

import psutil

from . import native_installed_pair as pair
from .installed_python_reference import DIGEST, RELEASE, fetch_wheel, install_reference, release_dependencies
from .installed_reference_consumer import PROTOCOL, require
from .native_expression_consumer import Owned, Peer, file_json_plan, same_path, spawn_options, tool_envelope
from .native_expression_family import consumer_family, family_empty

LABEL = "044-smoke-plans"
VALIDATE = "runtime_smoke_validate_plan"
RUN = "runtime_smoke_run_plan"
RESULT = "runtime_smoke_get_result"
STATE = "get_debug_state"
EXPRESSION = "$.run_id"
WORKER_ARGUMENT = "--linux-file-observation-worker"
POSITIVE = ("inline", "json", "yaml", "relative-in-project")
NEGATIVE = {
    "bad-json": "plan_path JSON parse failed",
    "bad-yaml": "plan_path YAML parse failed",
    "outside": "plan_path validation failed: Plan path outside project root",
    "relative-outside": "plan_path validation failed: Plan path outside project root",
}
ROW_NAMES = tuple(f"{name}/{step}" for name in (*POSITIVE, *NEGATIVE) for step in ("validate", "run"))
RESTORE_TEXT = "é😀"
TEARDOWN_TEXT = "teardown β"
CLEANUP_TEXT = "cleanup Ω\nline 二"
RESTORE_SEEDS = {
    "restored": b"original in-project fixture content",
    "baseline": CLEANUP_TEXT.replace("\n", "\r\n").encode("utf-8"),
    "outside": b"harness-owned outside sentinel",
}
RESTORE_ROWS = tuple(f"{name}/{step}" for name in ("restore", "outside-restore") for step in ("validate", "run"))
RESTORE_V2_SEEDS = {
    "baseline": '{"run_id": "baseline é😀"}'.encode("utf-8"),
    "restored": b'{"run_id": "original destination"}',
    "outside": RESTORE_SEEDS["outside"],
}


def plan_source(path: PurePath, kind: str) -> dict:
    return {"kind": "file", "path": str(path), "format": kind}


def run_id_of(data: dict) -> str | None:
    key = data.get("run_id")
    return key if isinstance(key, str) and key else None


def validation_error(data: dict, source: dict | None, refusal: str | None = None,
                     *, case_count: int = 1) -> str | None:
    if any(data.get(key) is not None for key in ("run_id", "active_run_id")) or data.get("run_created") is True:
        return "response disclosed a run identity or reported run creation"
    if ("plan_source" in data if source is None else data.get("plan_source") != source):
        return "plan_source does not exactly describe the submitted input"
    errors = data.get("validation_errors")
    if refusal is not None:
        if (data.get("status") != "INVALID_SETUP" or data.get("can_run") is not False or
                not isinstance(errors, list) or not any(isinstance(item, str) and item.startswith(refusal) for item in errors)):
            return f"expected INVALID_SETUP for {refusal}"
    elif (data.get("status") != "PASS" or data.get("can_run") is not True or
          type(data.get("case_count")) is not int or data["case_count"] != case_count or errors != []):
        return f"expected validate-only readiness for {case_count} case(s)"
    return None


def result_error(data: dict, run_id: str, marker: PurePath, value: str) -> str | None:
    if data.get("final") is not True or data.get("run_id") != run_id or data.get("status") != "PASS":
        return "durable result did not finish successfully for the returned run ID"
    try:
        (case,) = data["cases"]
        (transition,) = case["transitions"]
        (probe,) = transition["probes"]["after"]
        if transition["probes"]["before"]:
            return "the durable result included an unexpected before probe"
        if data["cleanup"]["status"] != "PASS":
            return "the durable result did not confirm cleanup"
        if any(probe.get(key) != expected for key, expected in (
            ("kind", "file.json"), ("status", "PASS"), ("jsonpath", EXPRESSION),
            ("resolved_path", str(marker)), ("value", value),
        )):
            return "the durable result did not observe $.run_id from the sentinel file"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "the durable result did not contain one complete after probe and cleanup"
    return None


def compare_row(native: dict | None, reference: dict | None) -> str:
    if native is None or reference is None:
        return "UNPROVEN"
    if native["error"] is None and reference["error"] is None:
        return "MATCH"
    if (native["error"] is None) != (reference["error"] is None):
        return "COMPATIBILITY_GAP"
    return "UNPROVEN"


def make_inputs(workspace: Path, evidence: Path, marker: Path, safe_marker: Path) -> dict:
    project = marker.parent
    plan = file_json_plan({"id": "plan-file-sentinel", "expression": EXPRESSION}, marker)
    plan["cases"][0]["transitions"][0]["settle"] = {"idle_ms": 0}
    outside_plan = file_json_plan({"id": "outside-safe-sentinel", "expression": EXPRESSION}, safe_marker)
    inputs: dict[str, tuple[dict, dict | None]] = {"inline": ({"plan": plan}, None)}
    for name, path, kind, text in (
        ("json", project / "plan.json", "json", json.dumps(plan)),
        ("yaml", project / "plan.yaml", "yaml",
         f"schema: {plan['schema']}\ncases:\n  - {json.dumps(plan['cases'][0])}\n"),
        ("bad-json", project / "bad.json", "json", "{"),
        ("bad-yaml", project / "bad.yaml", "yaml", "schema: ["),
        ("outside", workspace / "outside.json", "json", json.dumps(outside_plan)),
    ):
        path.write_bytes(text.encode("utf-8"))
        shutil.copyfile(path, evidence / path.name)
        inputs[name] = ({"plan_path": str(path)}, plan_source(path, kind))
    inside = project / "plan.json"
    inputs["relative-in-project"] = ({"plan_path": str(inside.relative_to(workspace))}, plan_source(inside, "json"))
    shadow = workspace / inside.name
    shutil.copyfile(workspace / "outside.json", shadow)
    shutil.copyfile(shadow, evidence / "outside-relative-plan.json")
    inputs["relative-outside"] = ({"plan_path": shadow.name}, plan_source(Path(shadow.name), "json"))
    return inputs


def make_restore_inputs(project: Path, evidence: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    files = {
        "created": project / "created-é😀.txt",
        "restored": project / "restored.txt",
        "baseline": project.parent / "outside-baseline.txt",
        "earlier": project / "must-not-create.txt",
        "outside": project.parent / "outside-sentinel.txt",
    }
    for name, content in RESTORE_SEEDS.items():
        with files[name].open("xb") as stream:
            stream.write(content)
    schema = "netcoredbg.runtime_smoke.v1"
    op = "fixture.restore"
    plans = {
        "restore": {
            "schema": schema,
            "steps": [{"op": op, "path": str(files["created"]), "baseline_text": RESTORE_TEXT}],
            "teardown": {"restore_files": [{"path": str(files["restored"]), "baseline_text": TEARDOWN_TEXT}]},
            "cleanup": {"restore_files": [{"path": str(files["restored"]), "baseline_file": str(files["baseline"])}],
                        "reset_runtime_smoke": False},
        },
        "outside-restore": {
            "schema": schema,
            "steps": [
                {"op": op, "path": str(files["earlier"]), "baseline_text": "earlier action ran"},
                {"op": op, "path": str(files["outside"]), "baseline_text": "outside sentinel overwritten"},
            ],
        },
    }
    paths = {}
    for name, plan in plans.items():
        path = paths[name] = project / f"{name}.json"
        path.write_bytes(json.dumps(plan, ensure_ascii=False).encode("utf-8"))
        shutil.copyfile(path, evidence / path.name)
    return paths, files


def make_restore_v2_inputs(project: Path, evidence: Path) -> tuple[dict[str, Path], dict[str, Path]]:
    files = {
        "baseline": project / "baseline.json",
        "restored": project / "restored.json",
        "outside": project.parent / "outside-sentinel.txt",
    }
    for name, content in RESTORE_V2_SEEDS.items():
        with files[name].open("xb") as stream:
            stream.write(content)
    paths = {}
    for name, target in (("outside-restore", files["outside"]), ("restore", files["restored"])):
        plan = file_json_plan({"id": name, "expression": EXPRESSION}, files["restored"])
        plan["cases"][0]["transitions"][0]["settle"] = {"idle_ms": 0}
        plan["baseline"] = {"steps": [{"id": name, "kind": "fixture.restore", "path": str(target),
                                      "baseline_file": str(files["baseline"])}]}
        path = paths[name] = project / f"{name}.json"
        path.write_bytes(json.dumps(plan).encode("utf-8"))
        shutil.copyfile(path, evidence / path.name)
    return paths, files


def restore_snapshot(files: dict[str, Path], evidence: Path, stage: str) -> dict[str, str | None]:
    evidence.mkdir(exist_ok=True)
    snapshots = {}
    for name, path in files.items():
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            snapshots[name] = None
        else:
            (evidence / f"{stage}-{name}.bin").write_bytes(data)
            snapshots[name] = data.hex()
    return snapshots


def restore_bytes_error(actual: dict, expected: dict, stage: str) -> str | None:
    if changed := [name for name, value in expected.items() if name not in actual or actual[name] != value]:
        return f"{stage}: unexpected file bytes or presence for {', '.join(changed)}"
    return None


def restore_result_error(data: dict, run_id: str, files: dict[str, Path], *, outside: bool) -> str | None:
    status = "FAIL" if outside else "PASS"
    if (data.get("final") is not True or data.get("run_id") != run_id or data.get("stopped") is True or
            data.get("status") != status or data.get("lifecycle_status") != status):
        return f"expected the original, uncancelled durable result with status {status}"
    if data.get("failed_assertions") != [] or type(data.get("action_count")) is not int:
        return "missing v1 operation accounting"
    cleanup = data.get("cleanup")
    if not isinstance(cleanup, dict) or cleanup.get("status") != "PASS" or cleanup.get("failures") != []:
        return "missing successful cleanup receipt"
    if outside:
        errors = data.get("validation_errors")
        if (not isinstance(errors, list) or not any(
                isinstance(error, str) and error.startswith("steps[1].path validation failed:")
                and "outside project root" in error.lower() and str(files["outside"]) in error
                for error in errors)):
            return "missing execution-time refusal for the outside destination"
        if (data["action_count"] != 0 or data.get("completed_steps") != [] or
                cleanup.get("restored_files") != [] or cleanup.get("attempted") != ["runtime_smoke_reset"]):
            return "outside destination refusal did not precede all restore writes"
        return None

    created, restored, baseline = (str(files[name]) for name in ("created", "restored", "baseline"))
    step = {"phase": "step", "name": "fixture.restore", "status": "PASS",
            "result": {"status": "PASS", "path": created, "source": "baseline_text", "char_count": 2, "byte_count": 6}}
    if data["action_count"] != 1 or data.get("completed_steps") != [step]:
        return "missing fixture.restore step with the resolved path and 2 characters / 6 bytes"
    if cleanup.get("attempted") != [f"restore_file:{restored}", f"restore_file:{restored}"]:
        return "missing ordered teardown and cleanup restore attempts"
    expected = [
        {"status": "PASS", "path": restored, "source": "baseline_text",
         "char_count": len(TEARDOWN_TEXT), "byte_count": len(TEARDOWN_TEXT.encode("utf-8"))},
        {"status": "PASS", "path": restored, "source": "baseline_file", "baseline_file": baseline,
         "char_count": len(CLEANUP_TEXT), "byte_count": len(CLEANUP_TEXT.encode("utf-8"))},
    ]
    if cleanup.get("restored_files") != expected:
        return "missing ordered text and outside-baseline restoration receipts"
    return None


def restore_v2_result_error(data: dict, run_id: str, step_id: str, destination: Path,
                            content: bytes, *, outside: bool) -> str | None:
    status = "INVALID_SETUP" if outside else "PASS"
    if (data.get("final") is not True or data.get("run_id") != run_id or data.get("stopped") is True or
            data.get("status") != status):
        return f"expected the original, uncancelled durable v2 result with status {status}"
    try:
        baseline = data["baseline"]
        (step,) = baseline["steps"]
        result = step["result"]
        step_status = "BLOCKED" if outside else "PASS"
        if (baseline["status"] != step_status or step["status"] != step_status or
                step["id"] != step_id or step["kind"] != "fixture.restore" or result["status"] != step_status):
            return "wrong baseline step identity or status for fixture.restore"
        if type(data.get("action_count")) is not int or data["action_count"] != 0 or data["cleanup"]["status"] != "PASS":
            return "v2 fixture restore did not finish with zero case actions and successful cleanup"
        if outside:
            if (baseline["failed_step_id"] != step_id or baseline["failed_step"] != step or
                    data["reason"] != "baseline setup failed" or data["cases"] != [] or
                    "outside project root" not in result["reason"].lower()):
                return "outside destination was not refused by the named baseline step before any case"
            return None
        if (result["path"] != str(destination) or result["source"] != "baseline_file" or
                result["char_count"] != len(content.decode("utf-8")) or result["byte_count"] != len(content)):
            return "baseline receipt did not describe the restored UTF-8 file"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "missing complete v2 fixture.restore baseline receipt"
    return result_error(data, run_id, destination, json.loads(content)["run_id"])
async def call(peer: Peer, tool: str, arguments: dict) -> tuple[int, dict, dict]:
    exchange = await peer.call_raw(tool, arguments)
    reply = exchange["response"].get("result")
    data, envelope = tool_envelope(reply) if isinstance(reply, dict) and reply.get("isError") is not True else ({}, {})
    return exchange["request"]["id"], data, envelope


async def durable(peer: Peer, run_id: str, row: dict) -> dict:
    ids = row["resultRequestIds"] = []
    deadline = time.monotonic() + 10
    while True:
        request, data, _ = await call(peer, RESULT, {"run_id": run_id})
        ids.append(request)
        if data.get("final") is not False or time.monotonic() >= deadline:
            row["durableResult"] = data
            return data
        await asyncio.sleep(0.1)


async def idle(peer: Peer) -> dict:
    request, _, envelope = await call(peer, STATE, {})
    state = envelope.get("state")
    return {"requestId": request, "state": state.get("event") if isinstance(state, dict) else state}


async def exercise(peer: Peer, owned: Owned, inputs: dict, marker: Path, safe_marker: Path,
                   record: dict, value: str) -> None:
    rows = record["rows"]
    record["beforeValidation"] = await idle(peer)
    for name in POSITIVE:
        arguments, source = inputs[name]
        absent_before = not marker.exists()
        request, data, _ = await call(peer, VALIDATE, arguments)
        absent_after = not marker.exists()
        samples = owned.observe()
        error = validation_error(data, source)
        if not (absent_before and absent_after):
            error = "validation did not leave the sentinel absent"
        rows[f"{name}/validate"] = {
            "requestId": request, "error": error, "data": data,
            "sentinelAbsentBefore": absent_before, "sentinelAbsentAfter": absent_after,
            "observedProcesses": samples,
        }
    record["afterValidation"] = await idle(peer)
    pair.save(marker, {"run_id": value})
    safe_value = f"safe-outside-control-{value}"
    pair.save(safe_marker, {"run_id": safe_value})
    record["sentinels"] = {str(marker): {"run_id": value}, str(safe_marker): {"run_id": safe_value}}
    seen_run_ids = set()
    for name in (*POSITIVE, *NEGATIVE):
        arguments, source = inputs[name]
        refusal = NEGATIVE.get(name)
        if refusal:
            request, data, _ = await call(peer, VALIDATE, arguments)
            rows[f"{name}/validate"] = {"requestId": request, "data": data, "error": validation_error(data, source, refusal)}
        request, data, _ = await call(peer, RUN, arguments)
        row = rows[f"{name}/run"] = {"requestId": request, "data": data, "error": "durable result not captured"}
        run_id = run_id_of(data)
        if refusal:
            row["error"] = validation_error(data, source, refusal)
            if run_id:
                result = await durable(peer, run_id, row)
                if name in {"outside", "relative-outside"}:
                    row["safeMarkerObserved"] = result_error(result, run_id, safe_marker, safe_value) is None
            continue
        if not run_id or run_id in seen_run_ids:
            row["error"] = "run_plan did not return a fresh durable run ID"
            continue
        seen_run_ids.add(run_id)
        validation = data.get("validation")
        admission_error = validation_error(validation, source) if isinstance(validation, dict) else "missing run admission validation"
        result = await durable(peer, run_id, row)
        row["error"] = admission_error or result_error(result, run_id, marker, value)
    record["afterRuns"] = await idle(peer)


class _RestoreWorkerOwned(Owned):
    def __init__(self, executable: Path, debugger: Path, fixture: Path) -> None:
        super().__init__(executable, debugger, fixture)
        self.window: list[int] = []
        self.children: dict[tuple[int, float], dict] = {}
        self.errors: list[str] = []

    def bind(self, pid: int) -> None:
        super().bind(pid)
        (self.server,) = self.rows.values()

    def admit(self, parent: tuple[int, float], process: psutil.Process) -> None:
        if parent == self.client:
            super().admit(parent, process)
            return
        try:
            identity = (process.pid, process.create_time())
            if identity in self.children:
                if identity not in self.rows:
                    super().admit(parent, process)
                return
            row = self.children[identity] = {"pid": identity[0], "create_time": identity[1],
                                             "parent": parent, "seenNs": time.monotonic_ns()}
            super().admit(parent, process)
            live = self.live(identity)
            if live is None:
                raise ValueError("original child exited before its argv was captured")
            row.update(self.rows[identity], ppid=live.ppid(), argv=live.cmdline(),
                       executable=live.exe(), status=live.status())
            require(self.live(identity) is not None and self.live(parent) is not None
                    and live.ppid() == parent[0], "child or parent changed while capturing argv")
        except (psutil.Error, OSError, ValueError, RuntimeError) as error:
            self.errors.append(f"PID {process.pid}: {type(error).__name__}: {error}")

    def capture(self) -> None:
        super().capture()
        for (pid, birth), row in self.children.items():
            if "exit" in row:
                continue
            try:
                observed_birth = psutil.Process(pid).create_time()
            except psutil.ZombieProcess:
                continue
            except psutil.NoSuchProcess:
                observed_birth = None
            except (psutil.Error, OSError) as error:
                self.errors.append(f"PID {pid}: could not observe original child exit: {error}")
                continue
            if observed_birth is None or observed_birth > birth:
                row["exit"] = {"pid": pid, "create_time": observed_birth, "atNs": time.monotonic_ns()}

    def evidence(self) -> dict:
        return {"server": self.server, "windowNs": self.window,
                "children": list(self.children.values()), "errors": self.errors}


def restore_worker_error(evidence: dict, observed: list[dict], executable: Path) -> str | None:
    try:
        if evidence["errors"]:
            return "the process observer could not classify a new child"
        server = evidence["server"]
        parent = (server["pid"], server["create_time"])
        if server not in observed or not same_path(server["executable"], executable):
            return "the originally bound installed server was not confirmed"
        (worker,) = evidence["children"]
        (admitted,) = [row for row in observed if row != server]
        start, end = evidence["windowNs"]
        pid, birth = worker["pid"], worker["create_time"]
        argv = worker["argv"]
        if not (
            start <= worker["seenNs"] <= end
            and (admitted["pid"], admitted["create_time"]) == (pid, birth)
            and pid != parent[0] and birth >= parent[1]
            and tuple(admitted["parent"]) == tuple(worker["parent"]) == parent
            and worker["ppid"] == parent[0] and admitted["role"] == worker["role"] == "server"
            and same_path(admitted["executable"], executable) and same_path(worker["executable"], executable)
            and argv == [str(executable), WORKER_ARGUMENT]
            and isinstance(worker["status"], str) and worker["status"]
            and worker["status"] not in {psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD}
        ):
            return "the new descendant was not the installed server's original file worker in the positive run"
        exit_sample = worker["exit"]
        exit_birth = exit_sample["create_time"]
        if not (exit_sample["pid"] == pid and worker["seenNs"] <= exit_sample["atNs"] <= end
                and (exit_birth is None or exit_birth > birth)):
            return "the original file worker's exit was not observed in the positive run"
    except (KeyError, TypeError, ValueError):
        return "incomplete or unexpected process evidence for the positive restore run"
    return None


async def exercise_restore(peer: Peer, owned: Owned, project: Path, evidence: Path, record: dict,
                           *, version: int) -> None:
    v2 = version == 2
    paths, files = (make_restore_v2_inputs if v2 else make_restore_inputs)(project, evidence)
    case_count = 1 if v2 else 0
    seeds = RESTORE_V2_SEEDS if v2 else RESTORE_SEEDS
    record["restoreFiles"] = {name: str(path) for name, path in files.items()}
    record["beforeValidation"] = await idle(peer)
    record["initialProcesses"] = owned.observe()
    expected = {name: seeds[name].hex() if name in seeds else None for name in files}
    snapshots = evidence / "fixture-bytes"
    rows = record["rows"]
    for name, path in paths.items():
        source = plan_source(path, "json")
        arguments = {"plan_path": str(path)}
        before = restore_snapshot(files, snapshots, f"{name}-before-validation")
        request, data, _ = await call(peer, VALIDATE, arguments)
        after = restore_snapshot(files, snapshots, f"{name}-after-validation")
        rows[f"{name}/validate"] = {
            "requestId": request, "data": data, "beforeBytes": before, "afterBytes": after,
            "error": (restore_bytes_error(before, expected, "validation input") or
                      restore_bytes_error(after, before, "validation mutated a fixture") or
                      validation_error(data, source, case_count=case_count)),
        }
    record["afterValidation"] = await idle(peer)
    seen_run_ids = set()
    for name, path in paths.items():
        outside = name == "outside-restore"
        before = restore_snapshot(files, snapshots, f"{name}-before-run")
        witness = owned if not outside and isinstance(owned, _RestoreWorkerOwned) else None
        if witness is not None:
            witness.capture()
            witness.window.append(time.monotonic_ns())
        request, data, _ = await call(peer, RUN, {"plan_path": str(path)})
        row = rows[f"{name}/run"] = {"requestId": request, "data": data, "beforeBytes": before}
        run_id = run_id_of(data)
        error = "run_plan did not return a fresh durable run ID"
        if run_id and run_id not in seen_run_ids:
            seen_run_ids.add(run_id)
            validation = data.get("validation")
            result = await durable(peer, run_id, row)
            error = (validation_error(validation, plan_source(path, "json"), case_count=case_count)
                     if isinstance(validation, dict) else "missing run admission validation")
            if v2:
                target = files["outside" if outside else "restored"]
                error = error or restore_v2_result_error(result, run_id, name, target, seeds["baseline"], outside=outside)
            else:
                error = error or restore_result_error(result, run_id, files, outside=outside)
        if witness is not None:
            witness.capture()
            witness.window.append(time.monotonic_ns())
        after = restore_snapshot(files, snapshots, f"{name}-after-run")
        row["afterBytes"] = after
        if v2:
            expected_after = before if outside else {**expected, "restored": seeds["baseline"].hex()}
            row["error"] = (error or restore_bytes_error(before, expected, "run input") or
                            restore_bytes_error(after, expected_after, "run output"))
            continue
        expected_before = {key: expected[key] for key in ("earlier", "outside")} if outside else expected
        expected_after = before | expected_before if outside else {
            **expected, "created": RESTORE_TEXT.encode("utf-8").hex(),
            "restored": CLEANUP_TEXT.replace("\n", os.linesep).encode("utf-8").hex(),
        }
        row["error"] = (error or restore_bytes_error(before, expected_before, "run input") or
                        restore_bytes_error(after, expected_after, "run output"))
    record["afterRuns"] = await idle(peer)


async def sample(owned: Owned) -> None:
    interval = 0.001 if isinstance(owned, _RestoreWorkerOwned) else 0.02
    while True:
        owned.capture()
        await asyncio.sleep(interval)


class InputReleaseUnconfirmed(RuntimeError):
    """The shared desktop may still hold a lifetime's input; no next launch is safe."""


def cleanup_notes(error):
    notes = []
    if isinstance(error, TimeoutError) and isinstance(error.__cause__, asyncio.CancelledError):
        notes.extend(getattr(error.__cause__, "__notes__", ()))
    notes.extend(getattr(error, "__notes__", ()))
    return notes


@contextmanager
def cleanup_step(stage):
    primary = sys.exc_info()[1]
    try:
        yield
    except (AssertionError, OSError, RuntimeError, TypeError, ValueError, KeyError, psutil.Error,
            asyncio.TimeoutError) as secondary:
        if primary is None:
            raise
        note = f"{stage}: {type(secondary).__name__}"
        primary.__notes__ = [*getattr(primary, "__notes__", ()), note]


async def close_peer(process: asyncio.subprocess.Process, owned: Owned, cleanup: dict) -> None:
    with cleanup_step("close MCP peer"):
        assert process.stdin is not None and process.stdout is not None
        process.stdin.close()
        tail = asyncio.create_task(process.stdout.read())
        try:
            cleanup["exitCode"] = await asyncio.wait_for(process.wait(), 15)
            cleanup["stdoutTail"] = (await asyncio.wait_for(tail, 5)).decode("utf-8", errors="replace")
        finally:
            if not tail.done():
                tail.cancel()
                await asyncio.gather(tail, return_exceptions=True)
            deadline = time.monotonic() + 5
            while any(owned.live(identity) is not None for identity in owned.rows) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            cleanup.update(owned.cleanup())
            await asyncio.wait_for(process.wait(), 5)


async def observe(side: str, executable: Path, adapter: Path, workspace: Path, evidence: Path,
                  stamp: dict, *, restore_version: int | None = None) -> dict:
    workspace.mkdir()
    evidence.mkdir()
    project = workspace / "project"
    project.mkdir()
    marker = project / "sentinel.json"
    safe_marker = project / "safe-outside-sentinel.json"
    record = {"rows": {}, "cleanup": {}, "issues": []}
    frames = []
    worker_owner = None
    try:
        inputs = {} if restore_version else make_inputs(workspace, evidence, marker, safe_marker)
        env = pair.environment(workspace, executable, adapter)
        command = [str(executable)]
        if side == "candidate":
            directories = pair.require_no_python(env)
            lookups = {name: shutil.which(name, path=env["PATH"]) for name in sorted(pair.PYTHON_NAMES)}
            require(not any(lookups.values()), "a Python entry is discoverable on candidate PATH")
            record["pythonPathProbe"] = {"directories": directories, "lookups": lookups}
            command.append("--legacy-compat")
        command += ["--project", str(project)]
        record["command"] = command
        record["project"] = str(project)
        record["cwd"] = str(workspace)
        fixture = project / "unused-debuggee.dll"
        if restore_version == 2 and side == "candidate" and sys.platform == "linux":
            worker_owner = _RestoreWorkerOwned(executable, adapter, fixture)
        owned = worker_owner if worker_owner is not None else Owned(executable, adapter, fixture)
        with (evidence / "stderr.txt").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=workspace, env=env, stdin=-1, stdout=-1, stderr=stderr,
                limit=4 * 1024 * 1024, **spawn_options(),
            )
            sampler = None
            try:
                owned.bind(process.pid)
                if side == "candidate":
                    (server,) = owned.rows.values()
                    require(same_path(server["executable"], executable),
                            "candidate PID does not identify the unpacked executable")
                sampler = asyncio.create_task(sample(owned))
                peer = Peer(process, project)
                frames = peer.frames
                async with asyncio.timeout(120):
                    init = await peer.initialize()
                    require(init.get("protocolVersion") == PROTOCOL, "protocol negotiation failed")
                    tools = await peer.load_tools()
                    require(all(tool in tools for tool in (VALIDATE, RUN, RESULT, STATE)),
                            "peer did not advertise the required public tools")
                    if restore_version is not None:
                        await exercise_restore(peer, owned, project, evidence, record, version=restore_version)
                    else:
                        value = f"ncd044-{stamp['runId']}-{stamp['attempt']}-{side}"
                        await exercise(peer, owned, inputs, marker, safe_marker, record, value)
                        if side == "candidate" and stamp.get("captureMode") == "qualification":
                            observed = psutil.Process(process.pid)
                            require(same_path(observed.exe(), executable) and same_path(observed.cwd(), workspace),
                                    "installed process image or consumer cwd changed")
                            record["installedProcess"] = {
                                "pid": observed.pid, "birth": observed.create_time(), "parentPid": observed.ppid(),
                                "image": observed.exe(), "cwd": observed.cwd(),
                                "mapped": sorted({row.path for row in observed.memory_maps()}),
                            }
                    require(not peer.late_replies, "uncorrelated late public replies")
            finally:
                try:
                    await close_peer(process, owned, record["cleanup"])
                finally:
                    if sampler is not None:
                        sampler.cancel()
                        try:
                            await sampler
                        except asyncio.CancelledError:
                            pass
    except (OSError, ValueError, RuntimeError, psutil.Error) as error:
        record["issues"].append(f"{type(error).__name__}: {error}")
        record["cleanupNotes"] = cleanup_notes(error)
    finally:
        pair.save(evidence / "frames.json", frames)
        cleanup = record["cleanup"]
        if (cleanup.get("exitCode") != 0 or cleanup.get("stdoutTail") != "" or
                cleanup.get("remaining") != 0 or cleanup.get("forced_terminations") != 0 or
                cleanup.get("unowned_suspects") != 0 or not cleanup.get("lookalike_scan", {}).get("performed")):
            record["issues"].append("natural MCP EOF and observed process cleanup not confirmed")
        if {"debugger", "debuggee"}.intersection(cleanup.get("roles", [])):
            record["issues"].append("adapter or debuggee activity was observed in the peer's process tree")
        if worker_owner is not None and hasattr(worker_owner, "server"):
            worker_evidence = record["fileWorker"] = worker_owner.evidence()
            if error := restore_worker_error(worker_evidence, cleanup.get("observed", []), executable):
                record["issues"].append(error)
        elif restore_version and "initialProcesses" in record:
            initial = {(proc["pid"], proc["create_time"]) for proc in record["initialProcesses"]}
            if any((proc["pid"], proc["create_time"]) not in initial for proc in cleanup.get("observed", [])):
                record["issues"].append("a new descendant appeared after fixture-restore validation began")
        for name in ("beforeValidation", "afterValidation", "afterRuns"):
            if record.get(name, {}).get("state") != "idle":
                record["issues"].append(f"{name}: public debugger state was not idle")
        pair.save(evidence / "observations.json", record)
    return record


async def observe_pair(entries: dict, adapter: Path, work: Path, archive: Path, stamp: dict,
                       *, restore_version: int | None = None) -> dict:
    return {side: await observe(side, executable, adapter, work / side, archive / side, stamp,
                                restore_version=restore_version)
            for side, executable in entries.items()}


def run(args: argparse.Namespace) -> int:
    checkout = Path(__file__).resolve().parent.parent
    require(os.environ.get("GITHUB_ACTIONS") == "true", "a hosted GitHub Actions job is required")
    stamp = pair.admission("NCD-044", args.platform, checkout, args.source_sha,
                           run_id=args.run_id, attempt=args.attempt, owned_children=2)
    label = {1: f"{LABEL}-fixture-restore", 2: f"{LABEL}-fixture-restore-v2"}.get(args.restore_version, LABEL)
    rows = RESTORE_ROWS if args.restore_version else ROW_NAMES
    scratch = pair.owned_scratch(label, args.platform, args.run_id, args.attempt)
    archive = pair.owned_evidence(label, args.platform, args.run_id, args.attempt)
    archive.mkdir()
    summary = {
        **stamp, "diagnostic": True, "productStatus": "NOT_QUALIFIED", "receipt": None,
        "observationScope": "Public MCP state and sampled process identities; kernel process-family check at EOF.",
    }
    try:
        scratch.mkdir()
        try:
            package = pair.build(args.platform, checkout, scratch)
            host = pair.HOSTS[args.platform]
            candidate = pair.unpack(package, scratch / "native-install", host)
            host_hash = pair.sha256(candidate)
            require(host_hash == pair.packaged_host_sha(package, host), "installed host differs from package")
            wheel = fetch_wheel(scratch)
            wheel_hash = pair.sha256(wheel)
            require(wheel_hash == DIGEST, "wheel is not the pinned v0.23.17 release")
            interpreter, reference = install_reference(scratch / "wheel-install", wheel, release_dependencies(scratch))
            require(interpreter.is_file() and reference.is_file(), "reference install did not produce the public CLI")
            adapter = pair.stock_adapter(args.platform, scratch)
            identity = {**stamp, "package": package.name, "packageSha256": pair.sha256(package),
                        "hostSha256": host_hash, "wheel": wheel.name, "wheelSha256": wheel_hash,
                        "referenceVersion": "0.23.17", "referenceReleaseCommit": RELEASE,
                        "referenceEntrySha256": pair.sha256(reference), "stockRelease": pair.STOCK_RELEASE,
                        "stockAdapterSha256": pair.sha256(adapter)}
            pair.save(archive / "identity.json", identity)
            with consumer_family() as family:
                observed = asyncio.run(observe_pair({"candidate": candidate, "reference": reference},
                                                   adapter, scratch, archive, stamp,
                                                   restore_version=args.restore_version))
                summary["processFamily"] = family()
            native, released = observed["candidate"], observed["reference"]
            summary["rows"] = {name: compare_row(native["rows"].get(name), released["rows"].get(name)) for name in rows}
            summary["issues"] = {side: item["issues"] for side, item in observed.items()}
            summary["matchesExpectedDiagnostic"] = (
                all(value == "MATCH" for value in summary["rows"].values())
                and not any(summary["issues"].values())
                and family_empty(args.platform, summary["processFamily"])
            )
        finally:
            shutil.rmtree(scratch)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        summary.update(matchesExpectedDiagnostic=False, error=f"{type(error).__name__}: {error}")
    finally:
        pair.save(archive / "summary.json", summary)
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary.get("matchesExpectedDiagnostic") else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=tuple(pair.HOSTS), required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    restore = parser.add_mutually_exclusive_group()
    restore.add_argument("--fixture-restore", dest="restore_version", action="store_const", const=1,
                         help="Run only the v1 fixture restore comparison")
    restore.add_argument("--fixture-restore-v2", dest="restore_version", action="store_const", const=2,
                         help="Run only the v2 baseline fixture restore comparison")
    return run(parser.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
