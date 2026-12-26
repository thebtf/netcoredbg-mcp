"""Exercise legacy MCP roots and durable file plans in an admitted clean Linux guest."""

from __future__ import annotations

import asyncio
import hashlib
import json
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager, suppress
from pathlib import Path, PurePosixPath

from .installed_reference_consumer import PROTOCOL, require
from .native_clean_linux_transport import (
    GUEST_HOST, await_guest, collect_after, describe_failure, docker, evidence,
    guest_quiet, require_execs, traced, verify_exec, write_json,
)
from .native_expression_consumer import file_json_plan, tool_envelope
from .native_protocol_subscriptions import NotificationWire
from .native_smoke_plan_files import EXPRESSION, plan_source, restore_v2_result_error, validation_error

if sys.version_info < (3, 11):
    from anyio import fail_after

    @asynccontextmanager
    async def _timeout(seconds):
        with fail_after(seconds):
            yield
else:
    from asyncio import timeout as _timeout

MARKER = "Marker.cs"
DESTINATION = "restored.json"
BASELINE = "baseline.json"
MISSING = "never-published.json"
INVALID = "invalid.json"
HELD = "held.json"
EFFECT = "effect.json"
VALIDATE = "runtime_smoke_validate_plan"
RUN = "runtime_smoke_run_plan"
RESULT = "runtime_smoke_get_result"
EVIDENCE = "runtime_smoke_evidence_bundle"
STOP = "runtime_smoke_stop"
TAIL = "runtime_smoke_tail_events"
WAIT = "runtime_smoke_wait_for_result"
WORKER_ARGUMENT = "--linux-file-observation-worker"
SOURCE = "get_source_context"
STATE = "get_debug_state"


def _json_bytes(value: dict) -> bytes:
    return (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")


def _inputs(root: PurePosixPath, nonce: str) -> dict[str, bytes]:
    held = {
        "schema": "netcoredbg.runtime_smoke.v2", "name": "held", "input_policy": {"no_global_input": True},
        "cases": [{"id": "held", "transitions": [{
            "id": "wait-for-file", "settle": {"idle_ms": 0}, "probes": [{
                "kind": "app_diagnostics", "phase": "after", "schema": "netcoredbg.runtime_smoke.diagnostics.v1",
                "app": {"name": "CleanLinuxGuest"}, "status": "PASS", "observations": [],
                "redaction": {"omit_fields": []},
                "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
                "wait_json": {"path": str(root / MISSING), "timeout_ms": 14000, "poll_interval_ms": 40},
            }],
        }]}],
    }
    value = f"restored-{nonce}-é"
    effect = file_json_plan({"id": "effect", "expression": EXPRESSION}, root / DESTINATION)
    effect.update(name="effect", input_policy={"no_global_input": True}, baseline={"steps": [{
        "id": "effect", "kind": "fixture.restore", "path": str(root / DESTINATION),
        "baseline_file": str(root / BASELINE),
    }]})
    transition, = effect["cases"][0]["transitions"]
    transition["settle"] = {"idle_ms": 0}
    transition["probes"][0]["expected"] = value
    return {
        MARKER: f"class Marker_{nonce} {{ }}\n".encode(), INVALID: b"{\n",
        HELD: _json_bytes(held), EFFECT: _json_bytes(effect),
        BASELINE: _json_bytes({"run_id": value}), DESTINATION: _json_bytes({"run_id": f"before-{nonce}"}),
    }


async def _exercise(wire, root, inputs, snapshot, record):
    init = await wire.request("initialize", {"protocolVersion": PROTOCOL,
        "clientInfo": {"name": "clean-linux-file-plans", "version": "1"}, "capabilities": {"roots": {}}})
    require(init.get("protocolVersion") == PROTOCOL, "The legacy MCP protocol was not negotiated")
    await wire.send(method="notifications/initialized", params={})
    catalog, _, _ = await wire.catalog("tools/list", "tools", "name")
    require({SOURCE, VALIDATE, RUN, RESULT, EVIDENCE, STOP, TAIL, WAIT, STATE} <= catalog.keys(),
            "The installed catalog did not admit the file-plan journey")
    callbacks = set()

    async def begin(name, arguments, *, roots):
        request = await wire.begin("tools/call", {"name": name, "arguments": arguments})
        if not roots:
            return request, None
        while True:
            frame = await wire.receive()
            if "id" in frame or "method" not in frame:
                break
        callback = frame.get("id")
        require(frame.get("method") == "roots/list" and type(callback) in (str, int) and callback not in callbacks,
                f"{name} did not ask for a fresh root on this connection: {frame}")
        callbacks.add(callback)
        return request, callback

    async def call(name, *, roots=False, **arguments):
        request, callback = await begin(name, arguments, roots=roots)
        if roots:
            await wire.send(id=callback, result={"roots": [{"uri": root.as_uri()}]})
        reply = await wire.response(request)
        require("result" in reply and reply["result"].get("isError") is not True,
                f"{name} did not return a tool result: {reply}")
        data, body = tool_envelope(reply["result"])
        require("error" not in body and isinstance(body.get("data"), dict), f"{name} did not return data: {body}")
        return data

    lookup = {"file": MARKER, "line": 1, "radius": 0}
    request, callback = await begin(SOURCE, lookup, roots=True)
    record.update(cancelledRequest=request, heldRootsCallback=callback)
    await wire.abandon(request, "Cancel the original source lookup while waiting for roots")
    recovered = await call(SOURCE, roots=True, **lookup)
    require(recovered["project_root"] == str(root) and
            [row["text"] for row in recovered["lines"]] == [inputs[MARKER].decode().rstrip("\n")],
            "The next request did not read the file granted by the roots callback")

    invalid = root / INVALID
    refusal = await call(VALIDATE, roots=True, plan_path=str(invalid))
    error = validation_error(refusal, plan_source(invalid, "json"), "plan_path JSON parse failed")
    require(error is None, error)
    effect = root / EFFECT
    ready = await call(VALIDATE, roots=True, plan_path=str(effect))
    error = validation_error(ready, plan_source(effect, "json"))
    require(error is None, error)
    require(snapshot("after-validation", DESTINATION) == inputs[DESTINATION], "Validation mutated the destination")

    async def start(filename):
        path = root / filename
        admission = await call(RUN, roots=True, plan_path=str(path))
        run = admission.get("run_id")
        require(isinstance(run, str) and run and admission.get("final") is False,
                f"{filename} did not admit a durable run: {admission}")
        error = validation_error(admission["validation"], plan_source(path, "json"))
        require(error is None, error)
        return run

    held = await start(HELD)
    record["heldRunId"] = held
    async with _timeout(7):
        while True:
            active = await call(EVIDENCE, run_id=held)
            require(active["run_id"] == held and active["final"] is False, "The original run did not remain pending")
            diagnostics = active["event_cursor"]["sources"].get("app_diagnostics", {})
            if diagnostics.get("entry_count", 0) > 0:
                break
            await asyncio.sleep(.05)
    require(snapshot("waiting", MISSING) is None, "The diagnostic file exists while the run is waiting")

    async def require_stopped(tool):
        data = await call(tool, run_id=held)
        require(data["run_id"] == held and data["final"] is True and data["stopped"] is True and
                data["lifecycle_status"] == "STOPPED" and data["cleanup"]["status"] == "PASS" and
                not data["cleanup"]["failures"], "The original cancelled plan did not stop cleanly")

    await require_stopped(STOP)
    await require_stopped(RESULT)
    tail = await call(TAIL, run_id=held)
    require(tail["run_id"] == held and tail["final"] is True and tail["dropped_count"] == 0 and
            [(event["run_id"], event["kind"]) for event in tail["events"]] ==
            [(held, "started"), (held, "stop_requested"), (held, "stopped")],
            "The original run did not retain its cancellation events")
    require(snapshot("after-stop", MISSING) is None and snapshot("after-stop", DESTINATION) == inputs[DESTINATION],
            "The cancelled plan changed the held file or the destination")

    run = await start(EFFECT)
    record["effectRunId"] = run
    require(run != held, "The recovery plan reused the cancelled run ID")
    waited = await call(WAIT, run_id=run, timeout_ms=10000)
    require(waited["run_id"] == run and waited["final"] is True and waited["status"] == "PASS",
            "The recovery plan did not reach successful terminal wait")
    effect_result = await call(RESULT, run_id=run)
    error = restore_v2_result_error(effect_result, run, "effect", root / DESTINATION, inputs[BASELINE], outside=False)
    require(error is None, error)
    require(not effect_result["cleanup"]["failures"], "The recovery plan reported cleanup failures")
    require(snapshot("after-effect", DESTINATION) == inputs[BASELINE], "The guest did not restore the real file bytes")
    require(snapshot("after-effect", MISSING) is None, "The halted plan later produced its diagnostic file")
    await require_stopped(RESULT)
    idle = await call(STATE)
    require(idle["state"] == "idle" and idle["debuggeePid"] is None and idle["debuggeeAlive"] is False,
            "The installed host is not idle before EOF")


def _cancel_reply(wire, request):
    late = [frame for row in wire.frames if row["direction"] == "received"
            and "method" not in (frame := json.loads(row["text"]))
            and type(frame.get("id")) is int and frame["id"] == request]
    require(len(late) <= 1 and all(frame.get("error") == {"code": 0, "message": "Request cancelled"} and
                                  "result" not in frame for frame in late),
            "The abandoned source lookup produced a success or a mismatched reply")
    return bool(late)


def _guest_bytes(container: str, path: PurePosixPath, content: bytes | None = None) -> bytes | None:
    if content is None:
        script = 'if [ -L "$1" ]; then exit 65; elif [ -f "$1" ]; then exec cat -- "$1"; elif [ -e "$1" ]; then exit 65; else exit 44; fi'
        args = []
    else:
        script = 'umask 077; set -C; cat > "$1"'
        args = ["-i"]
    result = subprocess.run(["docker", "exec", *args, container, "/bin/sh", "-c", script, "guest-plan-file", str(path)],
                            input=content, capture_output=True, timeout=10)
    if content is None and result.returncode == 44 and not result.stderr:
        return None
    result.check_returncode()
    return result.stdout


async def _session(command, output, root, inputs, snapshot, record):
    with (output / "stdio.stderr").open("xb") as stderr:
        proc = await asyncio.create_subprocess_exec(*command, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=stderr, limit=4 * 1024 * 1024)
        wire = NotificationWire(proc)
        try:
            async with _timeout(45):
                await _exercise(wire, root, inputs, snapshot, record)
        finally:
            try:
                with collect_after(record, "client EOF"):
                    try:
                        proc.stdin.close()
                        with (output / "after-eof.stdout").open("xb") as raw:
                            async with _timeout(12):
                                while chunk := await proc.stdout.read(4096):
                                    raw.write(chunk)
                                record["stdoutEof"] = True
                                record["peerExit"] = await proc.wait()
                        require(record["peerExit"] == 0, f"Installed peer exited with {record['peerExit']}")
                    except TimeoutError:
                        record["eofTimedOut"] = True
                        if proc.returncode is None:
                            # Kill only the local Docker connector. The guest owner retains the container.
                            with collect_after(record, "connector retirement"), suppress(ProcessLookupError):
                                proc.kill()
                                await asyncio.wait_for(proc.wait(), 5)
                        raise
            finally:
                with collect_after(record, "stdio.jsonl"):
                    with (output / "stdio.jsonl").open("x", encoding="utf-8", newline="\n") as trace:
                        for row in wire.frames:
                            trace.write(json.dumps(row) + "\n")
        wire.accept_tail((output / "after-eof.stdout").read_bytes())
        record["cancelReplyObserved"] = _cancel_reply(wire, record["cancelledRequest"])


def verify_worker_family(observed) -> list[int]:
    workers = [event for event in observed.execs[1:]
               if event.path == GUEST_HOST and event.argv == (GUEST_HOST, WORKER_ARGUMENT)]
    if not workers:
        raise ValueError("Trace did not show an exact installed file worker command")
    require_execs(observed, [observed.execs[0], *workers])
    worker_pids = [worker.pid for worker in workers]
    children = set(observed.thread_groups.values()) - {observed.root}
    if len(worker_pids) != len(children) or set(worker_pids) != children:
        raise ValueError("Expected one installed file worker exec per child process")
    if any(observed.thread_groups[observed.parents[pid]] != observed.root for pid in worker_pids):
        raise ValueError("File workers must be direct children of the original host")
    if any(status != 0 for status in observed.exits.values()):
        raise ValueError(f"File-plan host or worker did not retire naturally: {observed.exits}")
    return worker_pids


def observe(container: str, output: Path) -> dict:
    """Use the already verified, idle Linux container. Its owner still removes the container."""
    output.mkdir(parents=True, exist_ok=True)
    files = output / "files"
    files.mkdir()
    nonce = uuid.uuid4().hex
    workspace = PurePosixPath("/tmp") / f"n47-plans-{nonce}"
    root = workspace / "granted"
    inputs = _inputs(root, nonce)
    # Keep the startup project outside the granted root so CWD fallback cannot open a plan.
    remote_trace = str(workspace / "installed.exec")
    entry = (GUEST_HOST, "--legacy-compat")
    command = ["docker", "exec", "-i", "-w", "/opt/project", container,
               *traced(entry[0], remote_trace, *entry[1:], family=True)]
    record = {"container": container, "root": str(root), "command": command, "fileChecks": [],
              "qualification": False, "completed": False}

    def snapshot(stage, name):
        content = _guest_bytes(container, root / name)
        check = {"stage": stage, "guestPath": str(root / name), "present": content is not None}
        record["fileChecks"].append(check)
        if content is not None:
            artifact = files / f"{stage}-{name}"
            artifact.write_bytes(content)
            check.update(artifact=artifact.relative_to(output).as_posix(), sha256=hashlib.sha256(content).hexdigest())
        return content

    owned = False
    observed = False
    try:
        require(guest_quiet(container, output), "The admitted guest is not idle before the file-plan session")
        docker("exec", container, "mkdir", "-m", "700", str(workspace))
        owned = True
        docker("exec", container, "mkdir", "-m", "700", str(root))
        for name, content in inputs.items():
            _guest_bytes(container, root / name, content)
            require(snapshot("seed", name) == content, f"Guest input bytes differ: {name}")
        require(snapshot("seed", MISSING) is None, "A fresh guest diagnostic file already exists")
        try:
            asyncio.run(_session(command, output, root, inputs, snapshot, record))
        finally:
            with collect_after(record, "installed.exec"):
                raw = evidence(container, remote_trace, output / "installed.exec")
                trace = verify_exec(raw, GUEST_HOST, family=True, argv=entry, record=record)
                record["fileWorkerPids"] = verify_worker_family(trace)
        asyncio.run(await_guest(lambda: guest_quiet(container, output), "file-plan guest process retirement"))
        observed = True
    except Exception as error:
        record["error"] = describe_failure(error)
        raise
    finally:
        try:
            with collect_after(record, "workspace cleanup"):
                if owned and (observed or guest_quiet(container, output)):
                    docker("exec", container, "rm", "-r", "--", str(workspace))
                    docker("exec", container, "test", "!", "-e", str(workspace))
                    record["workspaceRemoved"] = True
        finally:
            record["completed"] = observed and record.get("workspaceRemoved") is True
            with collect_after(record, "observation.json"):
                write_json(output / "observation.json", record)
    return record
