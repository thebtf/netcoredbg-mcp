"""Observe logical owner resumption, generation replacement and cleanup through installed MCP."""

import asyncio
from time import monotonic
from typing import cast
from uuid import uuid4

from .installed_reference_consumer import CLIENT, PROTOCOL
from .native_inspection_runner import InspectionWire, data
from .native_install_runner import require, save
from .native_smoke_app_diagnostics import SCHEMA

JOURNEY = "smoke-cursor-ownership"
OWNER = "ncd045-owner"
FOREIGN = "ncd045-foreign"


async def exercise(call, family, program, workspace, evidence, original, ticks, nonce, wait_outputs, stop_fixture):
    async def read(tool, label, **arguments):
        return data(await call(tool, label, **arguments))

    project = program.parents[3]
    pending = project / f"{nonce}.unwritten.json"
    waiting = {"schema": "netcoredbg.runtime_smoke.v2", "name": "pending-owned-file", "cases": [{
        "id": "blocked-read", "transitions": [{"id": "hold", "settle": {"idle_ms": 0}, "probes": [{
            "kind": "app_diagnostics", "phase": "after", "schema": SCHEMA, "app": {"name": "NativeOutputApp"},
            "status": "PASS", "observations": [], "redaction": {"omit_fields": []},
            "limits": {"max_text_length": 240, "max_list_items": 8, "max_json_bytes": 32768},
            "wait_json": {"path": str(pending), "timeout_ms": 14000, "poll_interval_ms": 40},
        }]}],
    }]}
    started = await read("runtime_smoke_start", "start-held-owner-run", plan=waiting)
    run_id = started["run_id"]
    async with asyncio.timeout(7):
        while True:
            current = await read("runtime_smoke_evidence_bundle", "original-run-held", run_id=run_id)
            require(current["run_id"] == run_id and current["final"] is False and not pending.exists(),
                    "The original run was not held awaiting its real file")
            if current["event_cursor"].get("sources", {}).get("app_diagnostics", {}).get("entry_count"):
                break
            await asyncio.sleep(.04)
    marked = await read("runtime_smoke_mark_event_cursor", "original-owner-mark", run_id=run_id, agent_mode=True)
    cursor = marked["cursor"]
    require(cursor["run_id"] == run_id and set(cursor["sources"]) == {"debug_output", "trace_source", "app_diagnostics"},
            "The original run did not issue a genuine three-source token")
    denied = await call("runtime_smoke_get_event_delta", "foreign-actual-token", mux_owner=FOREIGN, cursor=cursor)
    require(denied.get("error") == "Debug session is owned by another agent." and "data" not in denied,
            "A foreign logical owner received evidence from the live original runtime")
    resumed = await read("runtime_smoke_get_event_delta", "same-owner-actual-token", cursor=cursor)
    require(resumed["run_id"] == run_id and resumed["final"] is False
            and all(not page["stale_cursor"] for page in resumed["source_deltas"].values()),
            "The owner could not resume the same original live cursor")
    stopped = await read("runtime_smoke_stop", "cancel-only-the-held-plan", run_id=run_id)
    final = await read("runtime_smoke_get_result", "retrieve-stopped-original", run_id=run_id)
    tail = await read("runtime_smoke_tail_events", "tail-of-stopped-original", run_id=run_id)
    require(stopped["final"] is True and final["final"] is True and stopped["run_id"] == final["run_id"] == run_id
            and final["lifecycle_status"] == "STOPPED" and final["cleanup"]["status"] == "PASS"
            and [row["kind"] for row in tail["events"]] == ["started", "stop_requested", "stopped"]
            and all(row["run_id"] == run_id for row in tail["events"])
            and not pending.exists() and family.process(original[0]).create_time() == original[1],
            "The held read was not canceled exactly once while keeping the original debugger alive")
    retired = await stop_fixture(call, family, original, ticks, nonce)

    second_nonce = uuid4().hex
    family.begin()
    launch = await read("start_debug", "start-replacement-generation", program=str(program), cwd=str(program.parent),
                        pre_build=False, stop_at_entry=False,
                        env={"NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": second_nonce})
    require(launch["success"] is True, "Independent replacement debugger did not start")
    await wait_outputs("NCD042 before barrier", "NCD042 before stderr")
    new_pid, new_ticks = map(int, (workspace / f"{second_nonce}.identity").read_text(encoding="utf-8").split())
    (replacement,) = [row for row in family.current_targets() if row[0] == new_pid]
    require(replacement != original and abs(replacement[1] - new_ticks / 10_000_000) < 1,
            "Replacement process was not a different independently observed lifetime")
    stale = await read("runtime_smoke_get_event_delta", "actual-original-token-after-replacement", cursor=cursor)
    require(stale["run_id"] == run_id and stale["final"] is True
            and all(stale["source_deltas"][key]["stale_cursor"] is True and stale["source_deltas"][key]["entries"] == []
                    for key in ("debug_output", "trace_source")),
            "An original token accessed the newer debugger's output or trace")

    guard_file = project / f"{second_nonce}.observed.json"
    save(guard_file, {"nonce": second_nonce})
    (evidence / "registry-control-report.json").write_bytes(guard_file.read_bytes())
    plan = {"schema": "netcoredbg.runtime_smoke.v2", "name": "owned-registry-refusal", "cases": [{
        "id": "actual-file", "transitions": [{"id": "file", "settle": {"idle_ms": 0}, "probes": [{
            "kind": "file.json", "path": str(guard_file), "jsonpath": "$.nonce", "expected": second_nonce,
        }]}],
    }], "cleanup": {"steps": [{"kind": "process.registry.assert_empty"}]}}
    admitted = await read("runtime_smoke_start", "start-confirmed-cleanup-refusal", plan=plan)
    failure_id = admitted["run_id"]
    rejected = await read("runtime_smoke_wait_for_result", "wait-for-real-cleanup-refusal", run_id=failure_id, timeout_ms=5000)
    require(failure_id != run_id and rejected["run_id"] == failure_id and rejected["final"] is True
            and rejected["status"] == "FAIL" and rejected["cleanup"]["status"] == "FAIL"
            and rejected["contaminated"] is True and family.process(new_pid).create_time() == replacement[1],
            "The real registry did not refuse while the independently owned debugger was still live")
    bad_cleanup = await call("runtime_smoke_cleanup_contract", "foreign-cleanup-refusal", mux_owner=FOREIGN)
    require(bad_cleanup.get("error") == "Debug session is owned by another agent." and "data" not in bad_cleanup,
            "The foreign client acquired cleanup authority")
    recovered = await read("runtime_smoke_cleanup_contract", "same-owner-confirmed-cleanup-recovery")
    require(recovered["status"] == "PASS" and recovered["contaminated"] is False
            and family.process(new_pid).create_time() == replacement[1],
            "Recovery disturbed the replacement debugger or left contamination behind")
    retired_replacement = await stop_fixture(call, family, replacement, new_ticks, second_nonce)
    return {"ownedCursor": cursor, "original": retired, "replacement": retired_replacement,
            "stoppedRunId": run_id, "cleanupRunId": failure_id, "cleanupRecovered": True}


async def require_retired_host_refusal(command, cwd, environment, evidence, cursor):
    with (evidence / "retired-host-stderr.log").open("xb") as err:
        process = await asyncio.create_subprocess_exec(
            *command, cwd=cwd, env=environment, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=err,
        )
        wire = InspectionWire(process)
        received = None
        forced = False
        began = monotonic()
        try:
            async with asyncio.timeout(10):
                initialized = await wire.request("initialize", {"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {}})
                require(initialized["protocolVersion"] == PROTOCOL, "Replacement host used a different MCP protocol")
                await wire.send(method="notifications/initialized", params={})
                received = data(await wire.tool("old-token-after-eof", "runtime_smoke_get_event_delta", mux_owner=OWNER, cursor=cursor))
                require(received["run_id"] == cursor["run_id"] and received["status"] == "FAIL"
                        and received["reason"] == "runtime smoke run not found" and received["events"] == []
                        and "source_deltas" not in received, "A fresh host exposed the retired run's evidence")
        finally:
            cast(asyncio.StreamWriter, process.stdin).close()
            try:
                async with asyncio.timeout(10):
                    tail = await cast(asyncio.StreamReader, process.stdout).read(65536)
                    await process.wait()
                    require(not tail, "Replacement host emitted unexpected output after EOF")
            except TimeoutError:
                if process.returncode is None:
                    forced = True
                    process.kill()
                    await process.wait()
            finally:
                save(evidence / "retired-host-frames.json", wire.frames)
                save(evidence / "retired-host-observation.json", {"pid": process.pid, "reply": received,
                     "exit": process.returncode, "forced": forced, "durationSeconds": monotonic() - began})
        require(not forced and process.returncode == 0, "Replacement host did not retire naturally")
