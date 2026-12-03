"""Diagnose one WinForms modal read on hosted Windows; this never emits a parity receipt."""

from __future__ import annotations

import asyncio
import os
import shutil
import tempfile
from pathlib import Path

from .installed_reference_consumer import PROTOCOL
from .native_replacement_bootstrap import unpack
from .native_replacement_probe import RecordingWire
from .native_replacement_verify import require, save
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import MARKERS, TITLES, Oracle, call, tree_facts, wait_for_phase
from .native_window_discovery_runner import fixture_runtime, installed_entry, managed, private_environment


async def diagnose(host, bridge, adapter, runtime, fixture, work, output):
    profile, directory = work / "profile", work / "fixture"
    profile.mkdir()
    directory.mkdir()
    env = private_environment(profile, host, adapter, None, runtime)
    command, env = installed_entry(host, env, fixture, bridge, output / "setup.json")
    env["NETCOREDBG_MCP_WINDOW_TRACE"] = "1"
    proof, observation = {}, {}
    oracle = Oracle(directory)
    frames = []
    try:
        with (output / "peer.stderr").open("wb") as stderr:
            async with managed(command, fixture.parent, env, stderr, proof) as (process, _):
                wire = RecordingWire(process)
                frames = wire.frames
                hello = await wire.request("initialize", {"protocolVersion": PROTOCOL, "clientInfo": {"name": "winforms-modal-diagnostic", "version": "1"}, "capabilities": {}})
                require(hello["protocolVersion"] == PROTOCOL, "wrong protocol")
                await wire.send(method="notifications/initialized", params={})
                started = await call(wire, "start_debug", {"program": str(fixture), "cwd": str(fixture.parent), "env": {"NATIVE_DISCOVERY_ORACLE_DIR": str(directory)}, "pre_build": False, "stop_at_entry": False})
                require(started.body.get("success") is True, "fixture did not start")
                async def stop_and_record():
                    stop = await call(wire, "stop_debug")
                    observation["stop"] = stop.envelope
                    require(stop.error is None and stop.body.get("success") is True, "owned debug session did not stop")

                try:
                    main = await wait_for_phase(oracle, "main", required=("main",))
                    state = await call(wire, "get_debug_state")
                    require(state.body.get("debuggeePid") == main["pid"], "fixture PID is not the bound debuggee")
                    initial = await call(wire, "ui_get_window_tree")
                    require(tree_facts(initial.body)["count"] == 1, "expected initial main root")
                    for args in ({"name": TITLES["main"]}, {"automation_id": main["windows"]["main"]["automationId"]}):
                        require((await call(wire, "ui_switch_window", args)).body.get("switched") is True, "initial selection changed")
                    require((await call(wire, "ui_switch_window", {"automation_id": "discoveryWindowThatIsNotThere"})).error is not None, "unexpected selection")
                    modal = await oracle.settled("open-modal", required=("main", "modal"))
                    observation["fixture"] = modal
                    seen = await call(wire, "ui_get_window_tree")
                    observation["response"] = seen.envelope
                    require(seen.error is None, f"installed modal read refused: {seen.error}")
                    roots = tree_facts(seen.body)["roots"]
                    require(len(roots) == 2 and {r["title"]: [m["name"] for m in r["markers"]] for r in roots} ==
                            {TITLES[r]: [MARKERS[r]] for r in ("main", "modal")}, "wrong owned roots or markers")
                except BaseException as primary:
                    try:
                        await stop_and_record()
                    except Exception as cleanup:
                        observation["stopError"] = repr(cleanup)
                        primary.add_note(f"Additional stop failure: {cleanup!r}")
                    raise
                else:
                    await stop_and_record()
    finally:
        save(output / "wire.json", frames)
        save(output / "observations.json", observation)
        save(output / "processes.json", proof)
        if (directory / "witnesses.jsonl").is_file():
            shutil.copyfile(directory / "witnesses.jsonl", output / "fixture-witnesses.jsonl")


def main():
    require_runner(os.environ["GITHUB_SHA"])
    root = Path(os.environ["PARITY_SCRATCH"]).resolve(strict=True)
    temp = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True)
    require(root.parent == temp and root.name == f"native-replacement-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}", "not this runner's scratch")
    output = root / "diagnostic"
    output.mkdir()
    fixture = root / "SmokeTestApp/SmokeTestApp.dll"
    with tempfile.TemporaryDirectory(dir=root) as staging:
        work = Path(staging)
        host = unpack(Path(os.environ["PARITY_PACKAGE"]), work / "installed")
        runtime = fixture_runtime(Path(shutil.which("dotnet") or "").resolve(strict=True), work / "runtime")
        asyncio.run(asyncio.wait_for(diagnose(host, host.parent / "bridge/FlaUIBridge.exe",
                          Path(os.environ["PARITY_DEBUGGER"]), runtime, fixture, work, output), 120))


if __name__ == "__main__":
    main()
