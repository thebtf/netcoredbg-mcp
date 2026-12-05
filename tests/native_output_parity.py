"""Compare checkpoint boundaries and real stdout/stderr on installed console peers."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from collections import Counter
from itertools import count
from pathlib import Path
from shutil import copytree
from typing import cast
from uuid import uuid4

import psutil

from .installed_reference_consumer import CLIENT, PROTOCOL
from .native_inspection_runner import InspectionWire, data
from .native_install_journey import Family, private_env
from .native_install_preservation import run
from .native_install_runner import prepare, require, save, sha256

PLATFORMS = ("windows-x64", "linux-x64")
FIXTURE = "NativeOutputApp"
BEFORE, AFTER = "NCD042 before [β]", "NCD042 after [β]"


def require_limited_search(reply: dict, expected: list[str]) -> None:
    matches = reply.get("matches")
    require(
        reply.get("match_count") == 52 and isinstance(matches, list) and len(matches) == 50,
        "Released search counts 52 matches but returns only the first 50",
    )
    first = expected.index("NCD042 sample-01 Σ") + 1
    require(
        matches
        == [
            {"line_number": first + i, "match": row, "context": [row]}
            for i, row in enumerate(expected[first - 1 : first + 49])
        ],
        "Search limit returned the wrong category, line coordinates or matches",
    )


def require_bound_status(body: dict, status: str, forbidden: str | None = None):
    record = data(body)
    require(record.get("status") == status, f"Wrong assertion decision on retained bytes: {body}")
    if forbidden is not None:
        (match,) = record["forbidden_matches"]
        require(
            match["pattern"] == forbidden and match["text"] == forbidden,
            "The negative observation was not the actual marker after the boundary",
        )


def require_full_clear(consumed, following, stdout, stderr):
    require(
        Counter(consumed.splitlines()) == Counter([*stdout, *stderr]) and following == "",
        "Clear did not return and consume the complete buffer",
    )


def require_retired_checkpoint(body, side):
    record = data(body)
    if side == "candidate":
        require(
            record.get("status") == "FAIL"
            and record.get("reason") == "output checkpoint range trimmed",
            "The cleared native range was not explicitly retired",
        )
    else:
        require(
            record.get("status") == "PASS"
            and record.get("searched_range", {}).get("line_count") == 0,
            "The released wheel did not preserve its observed empty-range behavior",
        )


async def exercise(wire, family, workspace: Path, program: Path, side):
    ids = count(1)
    nonce = uuid4().hex
    identity = workspace / f"{nonce}.identity"

    async def call(name, label=None, /, **args):
        return await wire.tool(f"{next(ids)}:{label or name}", name, **args)

    async def read(category=None, *, label=None, **args):
        return data(await call("get_output", label, category=category, **args))["output"]

    async def wait_outputs(stdout, stderr):
        async with asyncio.timeout(12):
            while True:
                family.sample(program)
                out = (await read("stdout")).splitlines()
                err = (await read("stderr")).splitlines()
                if out and out[-1] == stdout and err and err[-1] == stderr:
                    return out, err
                await asyncio.sleep(0.035)

    family.begin()
    started = data(
        await call(
            "start_debug",
            program=str(program),
            cwd=str(program.parent),
            pre_build=False,
            stop_at_entry=False,
            env={"NCD042_OUTPUT_DIR": str(workspace), "NCD042_OUTPUT_NONCE": nonce},
        )
    )
    require(started.get("success") is True, "Could not launch the isolated output fixture")
    before_out, before_err = await wait_outputs("NCD042 before barrier", "NCD042 before stderr")
    pid_text, ticks_text = identity.read_text(encoding="utf-8").split()
    pid, ticks = int(pid_text), int(ticks_text)
    targets = family.current_targets()
    require(
        len(targets) == 1 and targets[0][0] == pid and abs(targets[0][1] - ticks / 10_000_000) < 1,
        "Output was not independently produced by the admitted target",
    )
    target = targets[0]
    require(
        before_out == [BEFORE, "NCD042 before barrier"] and before_err == ["NCD042 before stderr"],
        "Unexpected early output or category",
    )

    require_bound_status(await call("output_checkpoint", "mark-middle", name="middle"), "PASS")
    require_bound_status(
        await call(
            "output_assert_since",
            "before-forbidden",
            checkpoint="middle",
            forbidden=[BEFORE],
            regex=False,
        ),
        "PASS",
    )
    (workspace / f"{nonce}.after").touch(exist_ok=False)
    stdout, stderr = await wait_outputs("NCD042 after barrier", "NCD042 final stderr")
    require(stderr == [*before_err, AFTER, "NCD042 final stderr"], "Wrong real stderr ordering")
    expected = [
        *before_out,
        BEFORE,
        *(f"NCD042 sample-{i:02} Σ" for i in range(1, 53)),
        "NCD042 after barrier",
    ]
    require(stdout == expected, "Wrong real stdout ordering")
    for lines, selected in ((50, stdout[-50:]), (0, stdout), (-2, stdout[2:]), (-1000, [])):
        args = {} if lines == 50 else {"lines": lines}
        result = data(await call("get_output_tail", f"tail-{lines}", category="stdout", **args))
        require(
            result
            == {
                "total_lines": len(stdout),
                "returned_lines": len(selected),
                "output": "\n".join(selected),
            },
            f"Wrong stdout tail boundary: {lines}",
        )
    search = data(
        await call(
            "search_output",
            "unicode-search",
            pattern=r"sample-\d+ σ$",
            category="stdout",
            context_lines=0,
        )
    )
    require_limited_search(search, stdout)
    bad = await call("search_output", "invalid-expression", pattern="[")
    require(
        isinstance(bad.get("error"), str)
        and "regex" in bad["error"].lower()
        and not bad.get("data"),
        "Invalid regex looked like a valid empty result",
    )
    require_bound_status(
        await call(
            "output_assert_since",
            "after-required",
            checkpoint="middle",
            required=[re.escape(AFTER)],
        ),
        "PASS",
    )
    require_bound_status(
        await call(
            "output_assert_since",
            "after-forbidden",
            checkpoint="middle",
            forbidden=[BEFORE],
            regex=False,
        ),
        "FAIL",
        BEFORE,
    )
    capped = await call(
        "output_assert_since",
        "assertion-cap",
        checkpoint="middle",
        required=["NCD042 sample-"],
        regex=False,
        max_matches=1,
    )
    require_bound_status(capped, "PASS")
    require(
        [row["text"] for row in data(capped)["matches"]] == ["NCD042 sample-01 Σ"],
        "The assertion cap did not retain the first of many matches",
    )
    require(
        (await read("stderr", clear=True, label="filtered-clear")).splitlines() == stderr
        and (await read("stderr", label="filtered-readback")).splitlines() == stderr,
        "Filtered reads must not consume output",
    )
    consumed = await read(clear=True, label="whole-clear")
    require_full_clear(consumed, await read(label="empty-after-clear"), stdout, stderr)
    require_retired_checkpoint(
        await call("output_assert_since", "retired-range-empty-assertion", checkpoint="middle"),
        side,
    )
    require_bound_status(
        await call(
            "output_assert_since",
            "stale-after-clear",
            checkpoint="middle",
            required=[re.escape(AFTER)],
        ),
        "FAIL",
    )
    async with family.monitor_shutdown():
        live = family.process(pid)
        require(
            live.create_time() == target[1]
            and live.is_running()
            and live.status() != psutil.STATUS_ZOMBIE,
            "The original output fixture exited before stop_debug",
        )
        require(
            data(await call("stop_debug")).get("success") is True,
            "Original owned stop did not settle",
        )
    try:
        retained = family.process(pid)
        require(
            retained.create_time() != target[1]
            or not retained.is_running()
            or retained.status() == psutil.STATUS_ZOMBIE,
            "Original output fixture survived stop",
        )
    except psutil.NoSuchProcess:
        pass
    return {
        "pid": pid,
        "birth": target[1],
        "fixtureTicks": ticks,
        "nonce": nonce,
        "liveBeforeStop": list(target),
    }


async def observe(side, entry, adapter, environment, cwd, out, program):
    family = Family()
    out.mkdir()
    command = [str(entry)] + (["--legacy-compat"] if side == "candidate" else [])
    command += ["--project", str(program.parents[3])]
    eof, forced, failure, fixture = False, False, None, None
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
            require(init.get("protocolVersion") == PROTOCOL, "Wrong output MCP dialect")
            await wire.send(method="notifications/initialized", params={})
            family.sample()
            fixture = await exercise(wire, family, cwd, program, side)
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
                            (out / "stdout-after-eof.log").write_bytes(tail)
                        await peer.wait()
                except TimeoutError:
                    if peer.returncode is None:
                        forced = True
                        peer.kill()
                        await peer.wait()
            cleanup = await family.closed()
            save(out / "frames.json", wire.frames)
            for path in cwd.glob("*.identity"):
                (out / path.name).write_bytes(path.read_bytes())
            save(
                out / "observation.json",
                {
                    "side": side,
                    "command": command,
                    "adapter": {"path": str(adapter.resolve()), "sha256": sha256(adapter)},
                    "calls": wire.calls,
                    "fixture": fixture,
                    "exit": peer.returncode,
                    "forced": forced,
                    "eof": eof,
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
        f"{side}: output peers did not drain",
    )
    if side == "candidate":
        images = [Path(row["image"]) for row in cleanup["observed"] if row["image"]]
        require(
            any(image.resolve() == entry.resolve() for image in images)
            and not any(image.name.lower().startswith(("python", "pypy")) for image in images),
            "Output did not use only the installed native runtime",
        )


async def capture(platform):
    root, inputs = prepare(platform, FIXTURE)
    evidence = root / "evidence"
    native, wheel, project, sdk = (
        Path(inputs[k]) for k in ("host", "reference", "project", "buildSdk")
    )
    program = project.parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    setup_dir = root / "stock-setup"
    setup_dir.mkdir()
    setup = await run(
        native,
        ["--legacy-compat", "--setup"],
        cwd=setup_dir,
        env=private_env(setup_dir, platform, sdk, native, True),
    )
    save(evidence / "stock-setup.json", setup)
    require(setup["code"] == 0, "Could not provision stock debugger on isolated worker")
    config = json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]
    stock = Path(config["env"]["NETCOREDBG_PATH"]).resolve(strict=True)
    require(stock.is_relative_to(setup_dir / "home"), "Unexpected stock adapter path")
    digest = sha256(stock)
    source = project.with_name("Program.cs")
    (evidence / source.name).write_bytes(source.read_bytes())
    save(
        evidence / "identity.json",
        {
            **inputs,
            "fixtureSha256": sha256(program),
            "sourceSha256": sha256(source),
            "stockSha256": digest,
        },
    )
    failures = []
    for side, entry in (("candidate", native), ("reference", wheel)):
        cwd = root / side
        cwd.mkdir()
        env = private_env(cwd, platform, sdk, entry, side == "candidate")
        copytree(stock.parent, cwd / "stock")
        adapter = cwd / "stock" / stock.name
        require(sha256(adapter) == digest, "Installed peer would use a different debugger")
        try:
            await observe(side, entry, adapter, env, cwd, evidence / side, program)
        except (ValueError, OSError) as exc:
            failures.append(str(exc))
    save(
        evidence / "summary.json",
        {"card": "NCD-042", "diagnostic": "stock-output-boundary", "failures": failures},
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    asyncio.run(capture(parser.parse_args().platform))
