"""Capture the literal debug-gui grid example on the installed hosted candidate."""

import asyncio
import math
import os
from pathlib import Path

import psutil

from .native_protocol_prompt_grid import LABELS, PROFILE, PROMPT, ROW, _grid, prompt_steps, replay
from .native_replacement_verify import load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import DecoyOracle, Oracle, call, state, wait_for_phase
from .native_window_discovery_runner import capture_side, published_observation

CELL = "literal-prompt-grid"
TOOLS = ("start_debug", "ui_realize_virtualized_item", "ui_click", "stop_debug")


class GridOracle(Oracle):
    commands = ("virtual-grid-sample",)

    async def sample(self):
        path = self.directory / "observation.json"
        sequence = self.send(self.commands[0])

        async def wait_for_sample():
            while True:
                try:
                    observation = published_observation(path)
                except (FileNotFoundError, PermissionError):
                    pass
                else:
                    if observation["seq"] == sequence:
                        require(not observation["rejections"], "fixture refused the literal grid sample")
                        return observation
                await asyncio.sleep(0.05)

        return await asyncio.wait_for(wait_for_sample(), timeout=10)


async def capture_grid(source_sha, paths, workspace, output, proof):
    """Use the shared candidate custody after Grid and selector click have integrated."""
    require_runner(source_sha)
    run_scratch = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / (
        f"native-replacement-{int(os.environ['GITHUB_RUN_ID'])}-{int(os.environ['GITHUB_RUN_ATTEMPT'])}"
    )
    if os.environ.get("GITHUB_JOB") == "mcp-qualification":
        from .native_installed_pair import owned_evidence
        from .native_protocol_content_runner import scratch_root
        from .native_protocol_qualification_job import hosted

        job = hosted("windows-x64")
        require(job.source == source_sha, "Wrong formal Grid source")
        run_scratch = scratch_root(job.platform, job.run, job.attempt).resolve(strict=True)
        require(workspace == run_scratch / "work/ui/grid"
                and output == owned_evidence("043-qualification-diagnostic", job.platform, job.run, job.attempt) / "windows/grid",
                "Wrong formal Grid cell")
    else:
        require(output.resolve().is_relative_to(run_scratch), "Wrong diagnostic Grid output")
    require(all(path.resolve().is_relative_to(run_scratch) and path.resolve() != run_scratch
                for path in (*paths, workspace)), "grid capture paths must belong to this hosted run")
    program, _, bridge, _, _ = paths
    require(bridge.is_file(), "the installed primary provider is required")
    oracle = workspace / "fixture"
    label = f"{CELL}-wpf-candidate"
    sample_paths = {mark: output / f"{label}-{mark}.json" for mark in LABELS}
    retirement_path = output / f"{label}-retirement.json"

    async def journey(wire, fixture, directory, decoy_dir, _framework, _side):
        bindings = prompt_steps(await wire.call("prompts/get", PROMPT))
        digest = sha256(fixture)
        started = await call(wire, TOOLS[0], {
            "program": str(fixture), "cwd": str(fixture.parent), "pre_build": False, "stop_at_entry": False,
            "env": {**PROFILE, "NATIVE_DISCOVERY_ORACLE_DIR": str(directory)},
        })
        require(started.error is None and started.body.get("success") is True, "could not launch the original grid receiver")
        owned, decoy = GridOracle(directory), DecoyOracle(decoy_dir)
        bound = await wait_for_phase(owned, "main", required=("main",), next_request=wire.next_id)
        target = psutil.Process(bound["pid"])
        birth = (int(bound["started"]) - 621355968000000000) / 10_000_000
        require(math.isclose(target.create_time(), birth, abs_tol=0.01, rel_tol=0)
                and target in psutil.Process(wire.process.pid).children(recursive=True),
                "the fixture is not the original child of the installed peer")

        async def sample(mark):
            _, foreign = await decoy.bracket()
            own = await owned.sample()
            record = {"label": mark, "frameCount": len(wire.frames), "programSha256": sha256(fixture),
                      "observation": own, "decoy": foreign}
            save(sample_paths[mark], record)
            current = state(own, required=("main",))
            require(target.is_running() and all(current[key] == bound[key] for key in ("pid", "started", "windows"))
                    and record["programSha256"] == digest, "the original grid receiver changed during capture")
            return own

        before = _grid(await sample(LABELS[0]), realized=False)
        realized = await call(wire, **bindings[0]["params"])
        observed = await sample(LABELS[1])
        require(realized.error is None and realized.body.get("realized") is True
                and realized.body.get("element_id") == ROW, f"literal WPF realization failed: {realized.envelope}")
        middle = _grid(observed, realized=True)
        require(before["target"]["itemId"] == middle["target"]["itemId"]
                and before["selectionChanges"] == middle["selectionChanges"]
                and middle["selectedRowNames"] == [] and middle["targetPointerDown"] is None,
                "realization did not preserve the original unselected row")
        clicked = await call(wire, **bindings[1]["params"])
        await sample(LABELS[2])
        require(clicked.error is None and clicked.body.get("clicked") is True
                and clicked.body.get("method") != "InvokePattern", f"literal physical click failed: {clicked.envelope}")
        return target, {"pid": target.pid, "processStartTicks": bound["started"], "hwnd": bound["windows"]["main"]["hwnd"]}

    async def after_stop(wire, observations):
        original, target = observations
        try:
            while original.is_running() and wire.process.returncode is None:
                await asyncio.sleep(0.05)
        finally:
            record = {"frameCount": len(wire.frames), "target": target, "targetAlive": original.is_running(),
                      "peerOpen": wire.process.returncode is None and not wire.process.stdin.is_closing()}
            save(retirement_path, record)
        require(record["peerOpen"] and not record["targetAlive"], "stop did not retire the original target before peer EOF")

    await capture_side("candidate", "wpf", paths, workspace, output, proof, CELL, journey=journey,
                       tools=TOOLS, after_stop=after_stop, literal_prompt_grid=True)
    result = replay(load(output / f"{label}-wire.json"), [load(path) for path in sample_paths.values()],
                    load(output / f"{label}-processes.json"), load(retirement_path),
                    program, oracle, program_sha=sha256(program))
    save(output / f"{label}-replay.json", result)
    require(result["observedHit"] == "direct-provider-cell-text",
            "the literal grid did not exercise the passive text hit")
    return result


if __name__ == "__main__":
    from .native_window_read_pair import run

    run("NCD-043", TOOLS, capture_grid, profiles=("primary",), candidate_slice=CELL, scope=CELL)
