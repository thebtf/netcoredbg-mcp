"""Observe the released stock-adapter EnC boundary on both installed Linux peers."""

import asyncio
import re
from itertools import count
from pathlib import Path, PurePosixPath
from shutil import copyfile, copytree

from .native_inspection_runner import data, top_fixture_frame
from .native_inspection_wire_replay import bind_calls
from .native_install_journey import private_env
from .native_install_preservation import run
from .native_install_runner import REPO, sha256
from .native_instrumentation_runner import observe, terminal_continue_reply
from .native_live_edit_runner import FIXTURE, require_progress
from .native_replacement_verify import load, require, save
from .native_source_qualification import SIDES, require_cleanup, step


def positions(original):
    lines = original.decode("utf-8-sig").splitlines()
    (breakpoint,) = [i for i, line in enumerate(lines, 1) if line.endswith("// NCD041_CALL_SITE")]
    (edit_line,) = [i for i, line in enumerate(lines, 1) if line.endswith("// NCD041_EDIT_SITE")]
    original_line = lines[edit_line - 1]
    require("return 17;" in original_line, "Unexpected Linux live-edit baseline")
    return breakpoint, [
        {
            "start_line": edit_line,
            "end_line": edit_line,
            "new_text": original_line.replace("return 17;", "return 31;"),
        }
    ]


async def exercise(journey):
    wire, family, source = journey.wire, journey.family, journey.source
    breakpoint, edits = positions(source.read_bytes())

    async def stopped(label):
        async with asyncio.timeout(12):
            for ordinal in count(1):
                family.sample(journey.program)
                state = data(await wire.tool(f"{label}-state-{ordinal}", "get_debug_state"))
                targets = family.current_targets()
                if state.get("state") == "stopped" and len(targets) == 1:
                    target = targets[0]
                    require(
                        state.get("debuggeePid") == target[0]
                        and state.get("stopReason") == "breakpoint"
                        and journey.live(target),
                        "Linux live edit did not reach the owned fixture breakpoint",
                    )
                    top_fixture_frame(
                        await wire.tool(f"{label}-stack", "get_call_stack", levels=1),
                        lambda line: line == breakpoint,
                        source,
                        lambda name: "Main" in name,
                    )
                    return target
                await asyncio.sleep(0.035)

    data(await wire.tool("add-breakpoint", "add_breakpoint", file=str(source), line=breakpoint))
    family.begin()
    launched = data(
        await wire.tool(
            "start",
            "start_debug",
            program=str(journey.program),
            cwd=str(source.parent),
            pre_build=False,
            stop_at_entry=False,
            env={"NCD041_EDIT_DIR": str(journey.directory), "NCD041_EDIT_NONCE": journey.nonce},
        )
    )
    require(launched.get("success") is True, "Cannot launch the Linux live-edit fixture")
    target = await stopped("before-edit")
    journal = journey.directory / f"{journey.nonce}.jsonl"
    (journey.directory / f"{journey.nonce}.before-edit.jsonl").write_bytes(journal.read_bytes())
    await wire.tool("edit", "apply_code_change", file=str(source), edits=edits)
    source_after_edit = sha256(source)
    require(await stopped("after-edit") == target, "Linux live edit replaced the original target")
    (journey.directory / f"{journey.nonce}.after-edit.jsonl").write_bytes(journal.read_bytes())
    removed = data(
        await wire.tool("remove-breakpoint", "remove_breakpoint", file=str(source), line=breakpoint)
    )
    require(removed.get("removed") is True, "Could not remove the Linux fixture breakpoint")
    (journey.directory / f"{journey.nonce}.exit").touch(exist_ok=False)
    async with family.monitor_shutdown():
        await wire.tool("finish", "continue_execution")
        async with asyncio.timeout(8):
            while journey.live(target):
                await asyncio.sleep(0.035)
    return {"target": target, "sourceAfterEditSha256": source_after_edit}


async def capture(root: Path, output: Path, inputs: dict, adapter: Path):
    sdk = Path(inputs["buildSdk"])
    stock = inputs["stockAdapter"]
    require(
        str(adapter) == stock["path"]
        and sha256(adapter) == stock["sha256"]
        and not adapter.with_name("ncdbhook.dll").is_file(),
        "Wrong admitted stock adapter for Linux live edit",
    )
    sample = REPO / "tests" / "fixtures" / FIXTURE
    original = output / "Original.cs"
    copyfile(sample / "Program.cs", original)
    save(output / "linux-mcp-inputs.json", {**inputs, "fixtureSourceSha256": sha256(original)})
    failures = []
    for side, key in zip(SIDES, ("host", "reference"), strict=True):
        directory, evidence = root / side, output / side
        project = directory / "project"
        copytree(sample, project)
        source = project / "Program.cs"
        entry = Path(inputs[key])
        env = private_env(directory, inputs["platform"], sdk, entry, side == "candidate")
        built = await run(
            sdk,
            ["build", str(project / f"{FIXTURE}.csproj"), "-c", "Debug", "--disable-build-servers"],
            cwd=project,
            env=env,
            timeout=300,
        )
        save(output / f"{side}-build.json", built)
        try:
            require(built["code"] == 0, "Linux live-edit fixture did not build")
            program = project / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
            await observe(
                side,
                entry,
                adapter,
                env,
                directory,
                evidence,
                program,
                source,
                "linux-enc-stock",
                exercise=exercise,
            )
        except (ValueError, OSError) as exc:
            failures.append(f"{side}: {exc}")
        finally:
            if evidence.is_dir():
                copyfile(source, evidence / "Final.cs")
                for journal in directory.glob("*.jsonl"):
                    copyfile(journal, evidence / journal.name)
    require(not failures, "; ".join(failures))


def replay(output: Path, inputs: dict) -> dict:
    enc = output / "enc"
    require(
        all(
            (enc / side / name).is_file()
            for side in SIDES
            for name in ("observation.json", "frames.json")
        ),
        "Missing paired Linux MCP live-edit capture",
    )
    original = enc / "Original.cs"
    digest = sha256(original)
    require(
        load(enc / "linux-mcp-inputs.json") == {**inputs, "fixtureSourceSha256": digest},
        "Linux live edit used a different install or fixture",
    )
    breakpoint, edits = positions(original.read_bytes())
    peers = {}
    for side, key in zip(SIDES, ("host", "reference"), strict=True):
        path = enc / side
        record = load(path / "observation.json")
        prefix = ["--legacy-compat", "--project"] if side == "candidate" else ["--project"]
        project = PurePosixPath(record["arguments"][-1])
        require(
            record["side"] == side
            and record["entry"] == inputs[key]
            and record["arguments"] == [*prefix, str(project)]
            and project.is_absolute()
            and project.parts[-2:] == (side, "project")
            and record["adapter"] == inputs["stockAdapter"],
            f"Wrong installed Linux live-edit peer: {side}",
        )
        scenario, nonce = record["scenario"], record["nonce"]
        target = scenario["target"]
        cleanup = require_cleanup(
            {**record, "failure": record["error"], "exit": record["peerExit"]}, target=target
        )
        require(
            any(row.get("image") == inputs["stockAdapter"]["path"] for row in cleanup["observed"])
            and re.fullmatch(r"[0-9a-f]{32}", nonce),
            f"Missing stock adapter or owned Linux fixture identity: {side}",
        )
        calls = bind_calls(load(path / "frames.json"), record["calls"])
        edit_calls = [
            call for call in calls.values() if call.request["params"]["name"] == "apply_code_change"
        ]
        require(
            len(edit_calls) == 1, f"Expected one original Linux MCP apply_code_change call: {side}"
        )
        edit = edit_calls[0]
        source = project / "Program.cs"
        start = calls["start"]
        require(
            start.request["params"]
            == {
                "name": "start_debug",
                "arguments": {
                    "program": str(project / "bin/Debug/net8.0" / f"{FIXTURE}.dll"),
                    "cwd": str(project),
                    "pre_build": False,
                    "stop_at_entry": False,
                    "env": {"NCD041_EDIT_DIR": str(project.parent), "NCD041_EDIT_NONCE": nonce},
                },
            }
            and data(start.body).get("success") is True
            and start.received < calls["before-edit-stack"].sent,
            f"Linux live-edit journal was not bound to the owned fixture launch: {side}",
        )
        require(
            edit.request["params"]["arguments"] == {"file": str(source), "edits": edits},
            f"Linux MCP live edit omitted an input or edited another fixture: {side}",
        )
        for label in ("before-edit", "after-edit"):
            stack = calls[f"{label}-stack"]
            state = next(
                (call for call in reversed(list(calls.values())) if call.received < stack.sent),
                None,
            )
            require(
                state is not None
                and state.request["params"]["name"] == "get_debug_state"
                and data(state.body).get("debuggeePid") == target[0]
                and data(state.body).get("state") == "stopped"
                and data(state.body).get("stopReason") == "breakpoint",
                f"Missing original stopped target around Linux live edit: {side}/{label}",
            )
            require(
                stack.request["params"]["name"] == "get_call_stack",
                "Missing original fixture stack request",
            )
            top_fixture_frame(
                stack.body, lambda line: line == breakpoint, source, lambda name: "Main" in name
            )
        finish = calls["finish"]
        exit_code = finish.body.get("exit_code")
        require(
            calls["before-edit-stack"].received
            < edit.sent
            < edit.received
            < calls["after-edit-stack"].sent
            and calls["after-edit-stack"].received < finish.sent
            and finish.request["params"]["name"] == "continue_execution"
            and terminal_continue_reply(finish.body, released=side == "reference")
            and (exit_code is None or (type(exit_code) is int and exit_code == 0)),
            f"Linux live edit had no ordered stop, refusal and normal exit: {side}",
        )
        error = edit.body.get("error")
        prefix = (
            "Edit-and-Continue is unavailable;"
            if side == "candidate"
            else "ncdbhook.dll not found next to netcoredbg in "
        )
        require(
            edit.cancelled is None
            and edit.body.get("state") == "stopped"
            and isinstance(error, str)
            and error.startswith(prefix)
            and "ncdbhook.dll" in error
            and "restart debugging" in error
            and (side != "reference" or "setup --enc" in error),
            "Linux MCP live-edit result did not preserve the stock-adapter refusal: "
            f"{side}: {edit.body}",
        )
        journal = path / f"{nonce}.jsonl"
        before, after = (path / f"{nonce}.{label}.jsonl" for label in ("before-edit", "after-edit"))
        require(before.is_file() and after.is_file(), "Missing original Linux edit progress samples")
        before_bytes, after_bytes = before.read_bytes(), after.read_bytes()
        final_bytes = journal.read_bytes()
        require(before_bytes == after_bytes and final_bytes.startswith(before_bytes),
                f"Linux MCP advanced the fixture while refusing live edit: {side}")
        require_progress(final_bytes.decode("utf-8"), nonce, tuple(target), (17, 17, 17))
        require(
            scenario["sourceAfterEditSha256"] == sha256(path / "Final.cs") == digest,
            f"Refused Linux MCP live edit still changed the fixture: {side}",
        )
        location = f"source-edit/enc/{side}"
        peers[side] = {
            "calls": {
                "edit": step(
                    edit.request, edit.response, sentFrame=edit.sent, receivedFrame=edit.received
                )
            },
            "frames": f"{location}/frames.json",
            "observation": f"{location}/observation.json",
            "journal": f"{location}/{journal.name}",
            "source": f"{location}/Final.cs",
            "cleanup": cleanup,
        }
    return peers
