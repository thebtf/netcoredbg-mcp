"""Observe one ordinary Linux start and stop through the freshly installed MCP entry."""

from __future__ import annotations

import argparse
import asyncio
import os
import shutil
from functools import partial
from pathlib import Path

from . import native_inspection_runner as inspection
from . import native_installed_pair as pair
from . import native_protocol_active as active
from . import native_protocol_prompt_console as console
from .installed_reference_consumer import require

CARD = "NCD-043"
SCOPE = "console-stock-guardian"
LABEL = f"043-{SCOPE}"
PLATFORM = "linux-x64"


def require_handoff(owners, host_pid, adapter):
    guardian, stock, target = (owners[role] for role in ("guardian", "adapter", "target"))
    require(len({host_pid, guardian["pid"], stock["pid"], target["pid"]}) == 4
            and guardian["parent"] == host_pid and stock["parent"] == guardian["pid"]
            and guardian["argv"][1:-2] == ["--unix-process-group-proxy", str(adapter)]
            and guardian["argv"][-1].isdecimal() and int(guardian["argv"][-1]) > 2
            and Path(stock["image"]) == adapter and stock["argv"] == [str(adapter), "--interpreter=vscode"]
            and guardian["stdout"] == "/dev/null" and stock["stdout"].startswith("pipe:["),
            "The installed peer did not hand stdout to its direct stock adapter through its guardian")


async def exercise(wire, journal, source, program, _lines, *, entry, adapter):
    family = journal.family
    host_pid = wire.process.pid

    def sight(identity, *, handoff=False):
        pid, birth = identity
        process = family.process(pid)
        require(process.create_time() == birth and process.is_running(), "The observed process lifetime changed")
        row = {"pid": pid, "birth": birth, "image": process.exe()}
        if handoff:
            row.update(parent=process.ppid(), argv=process.cmdline(), stdout=os.readlink(f"/proc/{pid}/fd/1"))
        require(family.process(pid).create_time() == birth, "The PID was reused during observation")
        return row

    async with asyncio.timeout(60):
        await inspection.start_and_observe_entry(wire, journal, source, program)
        adapters = family.current_adapters(str(adapter))
        require(len(adapters) == 1, "Expected one original stock adapter lifetime")
        stock = sight(adapters[0], handoff=True)
        guardians = [key for key in family.current_adapters(str(entry)) if key[0] == stock["parent"]]
        require(len(guardians) == 1 and journal.target is not None, "Missing original guardian or fixture lifetime")
        owners = {"guardian": sight(guardians[0], handoff=True), "adapter": stock, "target": sight(journal.target)}
        require_handoff(owners, host_pid, adapter)

        async with family.monitor_shutdown():
            stopped = await wire.tool("ordinary-stop", "stop_debug")
            require(inspection.data(stopped, state="idle")["success"] is True, "Ordinary stop refused the owned session")
            exits = await asyncio.gather(*(active.termination({"pid": row["pid"], "createTime": row["birth"]})
                                           for row in owners.values()))
        retired = dict(zip(owners, exits, strict=True))
        require(all(row["terminated"] is True for row in retired.values()), "Original processes survived ordinary stop")
        inspection.data(await wire.tool("idle-after-stop", "get_debug_state"), state="idle")
    return {"hostPid": host_pid, "owners": owners, "retiredBeforeInputEof": retired}


def verify(capture, *, source, program, entry, adapter, session):
    records, observed = console.closed_capture(capture)
    scenario = observed["scenario"]
    owners = scenario["owners"]
    require_handoff(owners, scenario["hostPid"], adapter)
    children = observed["cleanup"]["observed"]
    require(any(row["pid"] == scenario["hostPid"] and row["image"] == str(entry) for row in children)
            and observed["peer"] == str(entry) and observed["arguments"] == ["--legacy-compat", "--project", str(source.parent)]
            and observed["side"] == "candidate", "Unexpected installed MCP entry")
    for role, owner in owners.items():
        require(any((row["pid"], row["birth"], row["image"]) == (owner["pid"], owner["birth"], owner["image"])
                    for row in children), f"Cleanup lost the original {role} lifetime")
        retired = scenario["retiredBeforeInputEof"][role]
        require(retired["pid"] == owner["pid"] and retired["terminated"] is True and retired["error"] is None,
                f"Ordinary stop did not retire the original {role} before input EOF")

    tools = [row for row in records.values() if row["request"]["method"] == "tools/call"]
    require(len(tools) >= 4, "Missing original start, state and stop requests")
    started, *states, stopped, idle = tools
    console.requested(started, "start_debug", {"program": str(program), "cwd": str(source.parent), "pre_build": False,
                       "stop_at_entry": True, "env": {"NCD038_ORACLE_DIR": str(session),
                                                       "NCD038_ORACLE_NONCE": observed["nonce"]}})
    require(inspection.data(console.tool_body(started))["success"] is True, "Installed MCP did not start the fixture")
    for row in (*states, idle):
        console.requested(row, "get_debug_state", {})
    state = inspection.data(console.tool_body(states[-1]), state="stopped")
    target = owners["target"]
    require(state["state"] == "stopped" and state["stopReason"] == "entry" and state["debuggeePid"] == target["pid"]
            and type(state["currentThreadId"]) is int and state["currentThreadId"] > 0
            and observed["target"] == [target["pid"], target["birth"]]
            and any(row["target"] and [row["pid"], row["birth"]] == observed["target"] for row in children),
            "Initial entry state did not identify the original owned fixture")
    console.requested(stopped, "stop_debug", {})
    require(inspection.data(console.tool_body(stopped), state="idle")["success"] is True,
            "The original ordinary stop did not succeed")
    inspection.data(console.tool_body(idle), state="idle")
    require(all(first["sent"] < first["received"] < second["sent"] for first, second in zip(tools, tools[1:])),
            "Start, state and ordinary stop were not sequential")
    return {**scenario, "startRequestId": started["request"]["id"], "entryStateRequestId": states[-1]["request"]["id"],
            "stopRequestId": stopped["request"]["id"], "idleRequestId": idle["request"]["id"], "naturalEof": True}


def run(checkout, stamp):
    run_id, attempt = stamp["runId"], stamp["attempt"]
    output = pair.owned_evidence(LABEL, PLATFORM, run_id, attempt)
    work = pair.owned_scratch(LABEL, PLATFORM, run_id, attempt)
    work.mkdir()
    output.mkdir()
    pair.save(output / "run.json", {**stamp, "scope": SCOPE, "receipt": None})
    package = pair.build(PLATFORM, checkout, work)
    host = pair.HOSTS[PLATFORM]
    entry = pair.unpack(package, work / "install", host)
    digest = pair.sha256(entry)
    require(digest == pair.packaged_host_sha(package, host), "Installed MCP bytes differ from the archive")
    adapter = pair.stock_adapter(PLATFORM, work).resolve()
    pair.save(output / "package.json", {"packageSha256": pair.sha256(package), "hostSha256": digest,
                                       "stockAdapterSha256": pair.sha256(adapter)})
    source, program = console.stage_fixture(checkout, work / "fixture", inspection.FIXTURE)
    session = work / "session"
    session.mkdir()
    env = pair.environment(session, entry, adapter)
    pair.require_no_python(env)
    capture = output / "candidate"
    asyncio.run(inspection.observe("candidate", entry, adapter, env, session, capture, program, source, {},
                                   exercise=partial(exercise, entry=entry, adapter=adapter)))
    result = verify(capture, source=source, program=program, entry=entry, adapter=adapter, session=session)
    pair.save(output / "summary.json", {**stamp, "scope": SCOPE, **result, "receipt": None})
    shutil.rmtree(work)
    print(f"Installed stock guardian evidence: {output}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", required=True, choices=(SCOPE,))
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.environ.get("GITHUB_SHA") == args.source_sha, "Expected the exact hosted stock guardian dispatch")
    checkout = Path(__file__).resolve().parent.parent
    stamp = pair.admission(CARD, PLATFORM, checkout, args.source_sha, run_id=args.run_id, attempt=args.attempt,
                           owned_children=1)
    run(checkout, stamp)


if __name__ == "__main__":
    main()
