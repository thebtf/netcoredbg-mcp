"""Observe two live edits, actual compile refusal and recovery on the pinned EnC route."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from itertools import count
from pathlib import Path
from shutil import copytree, which
from typing import cast
from uuid import uuid4
from zipfile import ZipFile

import psutil

from .installed_reference_consumer import CLIENT, PROTOCOL
from .native_inspection_runner import InspectionWire, data, top_fixture_frame
from .native_install_journey import Family, private_env
from .native_install_preservation import client_files, run
from .native_install_runner import REPO, prepare, require, save, sha256

FIXTURE = "NativeLiveEditApp"
PLATFORMS = ("windows-x64", "linux-x64")


def require_progress(raw: str, nonce: str, target: tuple[int, float], expected: tuple[int, ...]):
    seen_birth = None
    rows = raw.splitlines()
    require(len(rows) == len(expected), "Missing or repeated affected fixture execution")
    for index, (line, value) in enumerate(zip(rows, expected, strict=True)):
        witness, pid, birth, phase, actual = line.split()
        require(
            witness == nonce
            and int(pid) == target[0]
            and abs(int(birth) / 10_000_000 - target[1]) < 1
            and seen_birth in (None, birth),
            "A different fixture produced the edited behavior",
        )
        require(
            int(phase) == index and int(actual) == value,
            "Live fixture did not execute the expected delta",
        )
        seen_birth = birth


async def exercise(wire, family, source, program, cwd, side):
    ids = count(1)
    initial_source = source.read_bytes()
    lines = initial_source.decode("utf-8-sig").splitlines()
    (breakpoint,) = [i for i, line in enumerate(lines, 1) if line.endswith("// NCD041_CALL_SITE")]
    (edit_line,) = [i for i, line in enumerate(lines, 1) if line.endswith("// NCD041_EDIT_SITE")]
    nonce = uuid4().hex
    journal = cwd / f"{nonce}.jsonl"

    async def call(tool, label=None, /, **args):
        return await wire.tool(f"{next(ids)}:{label or tool}", tool, **args)

    async def stop_here():
        async with asyncio.timeout(12):
            while True:
                family.sample(program)
                state = data(await call("get_debug_state"))
                known = family.current_targets()
                if state.get("state") == "stopped" and len(known) == 1:
                    require(
                        state.get("debuggeePid") == known[0][0]
                        and state.get("stopReason") == "breakpoint",
                        "Stopped fixture lacks independent identity",
                    )
                    frame = await call("get_call_stack", levels=1)
                    top_fixture_frame(
                        frame, lambda line: line == breakpoint, source, lambda n: "Main" in n
                    )
                    return known[0]
                await asyncio.sleep(0.035)

    data(await call("add_breakpoint", file=str(source), line=breakpoint))
    family.begin()
    started = data(
        await call(
            "start_debug",
            program=str(program),
            cwd=str(source.parent),
            pre_build=False,
            stop_at_entry=False,
            env={"NCD041_EDIT_DIR": str(cwd), "NCD041_EDIT_NONCE": nonce},
        )
    )
    require(started.get("success") is True, "Live-edit fixture launch was refused")
    original_target = await stop_here()
    await call("continue_execution", "execute-baseline")
    require(await stop_here() == original_target, "Baseline stop changed fixture birth")
    require_progress(journal.read_text(encoding="utf-8"), nonce, original_target, (17,))

    async def edit(new_line):
        return await call(
            "apply_code_change",
            file=str(source),
            edits=[
                {
                    "start_line": edit_line,
                    "end_line": edit_line,
                    "new_text": new_line,
                }
            ],
        )

    async def require_compile_refusal(text, values):
        before = sha256(source)
        invalid = text.replace("return ", "return definitely_missing_fixture_name + ", 1)
        refused = await edit(invalid)
        failure = refused.get("error")
        require(
            isinstance(failure, str)
            and ("CS0103" in failure or "definitely_missing_fixture_name" in failure)
            and sha256(source) == before
            and await stop_here() == original_target,
            f"Compiler refusal did not preserve the source and stopped process: {refused}",
        )
        require_progress(journal.read_text(encoding="utf-8"), nonce, original_target, values)
        return before

    original_text = lines[edit_line - 1]
    if side == "reference":
        refusal = await edit(original_text.replace("return 17;", "return 31;"))
        require(
            refusal.get("state") == "stopped"
            and str(refusal.get("error", "")).startswith("EnC compiler returned invalid JSON:")
            and source.read_bytes() == initial_source
            and await stop_here() == original_target,
            "The released wheel did not preserve its observed compiler failure before mutation",
        )
        raw = journal.read_text(encoding="utf-8")
        require_progress(raw, nonce, original_target, (17,))
        await call("continue_execution", "execute-unchanged-after-legacy-failure")
        require(
            await stop_here() == original_target,
            "Legacy compiler failure retired the original fixture",
        )
        require_progress(journal.read_text(encoding="utf-8"), nonce, original_target, (17, 17))
        before = None
    else:
        first_text = original_text.replace("return 17;", "return 31;")
        require(
            data(await edit(first_text)).get("success") is True,
            "The first live delta was not applied",
        )
        require(
            source.read_text(encoding="utf-8-sig").splitlines()[edit_line - 1] == first_text,
            "Applied first delta did not retain the intended source edit",
        )
        await call("continue_execution", "execute-first-edit")
        require(await stop_here() == original_target, "First edit changed fixture birth")
        require_progress(journal.read_text(encoding="utf-8"), nonce, original_target, (17, 31))
        second_text = first_text.replace("return 31;", "return 47;")
        before = await require_compile_refusal(first_text, (17, 31))
        require(
            data(await edit(second_text)).get("success") is True,
            "Live update did not recover after refusal",
        )
        require(
            source.read_text(encoding="utf-8-sig").splitlines()[edit_line - 1] == second_text,
            "Applied second delta did not retain the intended source edit",
        )
    (cwd / f"{nonce}.exit").touch(exist_ok=False)
    async with family.monitor_shutdown():
        terminal = await call("continue_execution", "execute-second-edit-and-exit")
        require(
            "error" not in terminal
            and "protocolError" not in terminal
            and not terminal.get("timed_out")
            and (
                terminal.get("state") == "terminated"
                or (
                    side == "reference"
                    and terminal.get("state") == "running"
                    and terminal.get("exit_code") == 0
                )
            ),
            f"Live edited fixture did not report ordinary termination: {terminal}",
        )
        async with asyncio.timeout(8):
            while True:
                try:
                    live = family.process(original_target[0])
                    if (
                        live.create_time() != original_target[1]
                        or live.status() == psutil.STATUS_ZOMBIE
                    ):
                        break
                except psutil.NoSuchProcess:
                    break
                await asyncio.sleep(0.035)
    raw = journal.read_text(encoding="utf-8")
    require_progress(
        raw, nonce, original_target, (17, 31, 47) if side == "candidate" else (17, 17, 17)
    )
    return {
        "pid": original_target[0],
        "birth": original_target[1],
        "nonce": nonce,
        "rows": raw.splitlines(),
        "failedEditSourceDigest": before,
        "finalSourceDigest": sha256(source),
    }


async def observe(side, entry, adapter, environment, cwd, out, source, program):
    family = Family()
    out.mkdir()
    command = [str(entry)] + (["--legacy-compat"] if side == "candidate" else [])
    command += ["--project", str(source.parent)]
    failure, eof, forced, observed = None, False, False, None
    with (out / "stderr.log").open("xb") as err:
        peer = await asyncio.create_subprocess_exec(
            *command,
            cwd=cwd,
            env={**environment, "NETCOREDBG_PATH": str(adapter)},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=err,
            limit=1024 * 1024,
        )
        wire = InspectionWire(peer)
        try:
            init = await wire.request(
                "initialize",
                {"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {}},
            )
            require(init.get("protocolVersion") == PROTOCOL, "Wrong installed MCP dialect")
            await wire.send(method="notifications/initialized", params={})
            family.sample()
            observed = await exercise(wire, family, source, program, cwd, side)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError, psutil.Error) as exc:
            failure = f"{type(exc).__name__}: {exc}"
        finally:
            async with family.monitor_shutdown():
                cast(asyncio.StreamWriter, peer.stdin).close()
                try:
                    async with asyncio.timeout(10):
                        tail = await cast(asyncio.StreamReader, peer.stdout).read(65536)
                        eof = not tail
                        if tail:
                            (out / "stdout-after-close.log").write_bytes(tail)
                        await peer.wait()
                except TimeoutError:
                    if peer.returncode is None:
                        forced = True
                        peer.kill()
                        await peer.wait()
            cleanup = await family.closed()
            for path in cwd.glob("*.jsonl"):
                (out / path.name).write_bytes(path.read_bytes())
            (out / "Final.cs").write_bytes(source.read_bytes())
            save(out / "frames.json", wire.frames)
            save(
                out / "observation.json",
                {
                    "side": side,
                    "command": command,
                    "calls": wire.calls,
                    "witness": observed,
                    "eof": eof,
                    "forced": forced,
                    "exit": peer.returncode,
                    "cleanup": cleanup,
                    "failure": failure,
                },
            )
    require(failure is None, f"{side}: {failure}")
    require(
        eof
        and not forced
        and peer.returncode == 0
        and cleanup["complete"]
        and not cleanup["remaining"]
        and family.current_adapters(str(adapter)),
        f"{side}: did not drain the actual owned adapter family",
    )
    if side == "candidate":
        require(
            not any(
                Path(row["image"] or "").name.lower().startswith(("python", "pypy"))
                for row in cleanup["observed"]
            ),
            "The native live edit delegated to a Python process",
        )


async def installed_reference_compiler(wheel, source_archive, sdk, environment, cwd, evidence):
    member_root = "netcoredbg_mcp/tools/enc_compiler/"
    source = wheel.parent.parent / "Lib/site-packages" / member_root / "EncCompiler.csproj"
    with ZipFile(source_archive) as bundle:
        members = {
            member
            for member in bundle.namelist()
            if member.startswith(member_root) and member.endswith((".cs", ".csproj"))
        }
        require(
            member_root + "EncCompiler.csproj" in members, "Released wheel has no compiler project"
        )
        for member in members:
            installed = source.parent / Path(member).name
            require(
                installed.read_bytes() == bundle.read(member),
                "Installed compiler source differs from the wheel",
            )
    output = cwd / "wheel-compiler"
    built = await run(
        sdk,
        ["build", str(source), "-c", "Debug", "--disable-build-servers", "-o", str(output)],
        cwd=cwd,
        env=environment,
        timeout=300,
    )
    save(evidence / "wheel-compiler-build.json", built)
    save(evidence / "wheel-compiler.json", {"sourceFiles": sorted(members), "project": str(source)})
    require(
        member_root + "BaselineArtifacts.cs" not in members
        and built["code"] != 0
        and "CS0246" in built["stdout"]
        and "BaselineArtifacts" in built["stdout"],
        "Could not independently attribute the frozen wheel failure to its missing compiler source",
    )


async def capture(platform, *, prepared=None, reference_only=False):
    if prepared is None:
        root, inputs = prepare(platform, fixture=None)
        evidence = root / "evidence"
    else:
        root, inputs, evidence = prepared
    native, wheel, sdk = (Path(inputs[k]) for k in ("host", "reference", "buildSdk"))
    store = root / "enc-setup"
    store.mkdir()
    managed = client_files(store)["managed"] if platform == "windows-x64" else None
    setup_env = private_env(store, platform, sdk, native, True)
    if platform == "windows-x64":
        shell = which("pwsh")
        if shell is None:
            raise ValueError("The isolated Windows worker lacks PowerShell 7")
        setup_env["PATH"] += os.pathsep + str(Path(shell).resolve().parent)
        require(
            not any(
                which(name, path=setup_env["PATH"]) for name in ("python", "python3", "py", "uv")
            ),
            "The EnC setup PATH unexpectedly contains Python",
        )
    setup = await run(
        native, ["--legacy-compat", "setup", "--enc"], cwd=store, env=setup_env, timeout=600
    )
    save(evidence / "enc-setup.json", setup)
    if platform != "windows-x64":
        require(
            setup["code"] == 1 and "requires Windows x64" in setup["stderr"],
            "Wrong unsupported EnC setup result",
        )
        save(
            evidence / "summary.json",
            {"card": inputs.get("card", "NCD-041"), "diagnostic": "linux-enc-setup-refusal", "noLiveTarget": True},
        )
        return
    require(
        setup["code"] == 0 and "EnC-capable netcoredbg installed:" in setup["stdout"],
        "Could not install the pinned prebuilt EnC adapter in its private store",
    )
    assert managed is not None
    config = json.loads((managed / "config.json").read_text(encoding="utf-8-sig"))["netcoredbg"]
    adapter = Path(config["path"]).resolve(strict=True)
    hook = adapter.with_name("ncdbhook.dll")
    require(
        adapter.is_relative_to(managed)
        and config["version"] == "3.1.3-1062-enc.2"
        and hook.is_file(),
        "Wrong published EnC adapter/hook route",
    )
    sample = REPO / "tests" / "fixtures" / FIXTURE
    save(
        evidence / "identity.json",
        {
            **inputs,
            "fixtureSourceSha256": sha256(sample / "Program.cs"),
            "adapterSha256": sha256(adapter),
            "hookSha256": sha256(hook),
            "adapterVersion": config["version"],
        },
    )
    (evidence / "Original.cs").write_bytes((sample / "Program.cs").read_bytes())
    failures = []
    peers = (
        (("reference", wheel),) if reference_only else (("candidate", native), ("reference", wheel))
    )
    for side, entry in peers:
        cwd = root / side
        cwd.mkdir()
        env = private_env(cwd, platform, sdk, entry, side == "candidate")
        project = cwd / "project"
        copytree(sample, project)
        source = project / "Program.cs"
        built = await run(
            sdk,
            ["build", str(project / f"{FIXTURE}.csproj"), "-c", "Debug", "--disable-build-servers"],
            cwd=project,
            env=env,
            timeout=300,
        )
        save(evidence / f"{side}-build.json", built)
        try:
            require(built["code"] == 0, "Live-edit fixture compilation failed before any debugging")
            if side == "reference":
                await installed_reference_compiler(
                    entry, Path(inputs["wheel"]), sdk, env, cwd, evidence
                )
            program = project / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
            await observe(side, entry, adapter, env, cwd, evidence / side, source, program)
        except (ValueError, OSError) as exc:
            failures.append(str(exc))
    save(
        evidence / "summary.json",
        {"card": inputs.get("card", "NCD-041"), "diagnostic": "same-process-enc-recovery", "failures": failures},
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument(
        "--reference-only", action="store_true", help="run only the installed historical wheel"
    )
    options = parser.parse_args()
    asyncio.run(capture(options.platform, reference_only=options.reference_only))
