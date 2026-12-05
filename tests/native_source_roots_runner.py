"""Compare installed source navigation over ordinary MCP roots, without a debug target."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import cast

from .installed_reference_consumer import CLIENT, PROTOCOL, Wire
from .native_install_journey import Family, private_env
from .native_install_preservation import run
from .native_install_runner import prepare, require, save, sha256

PLATFORMS = ("windows-x64", "linux-x64")
SYMBOL = "RootComparisonMarker"


def stage(root: Path, tag: str) -> dict[str, list[str]]:
    files = {
        "Zeta.cs": ["namespace Sample;", f"public class {SYMBOL} {{ }} // {tag}-z"],
        "Alpha.cs": ["namespace Sample;", "", f"public class {SYMBOL} {{ }} // {tag}-a"],
    }
    root.mkdir()
    for path, lines in files.items():
        (root / path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return files


def expect_rows(result: dict, rows: list[dict]) -> None:
    require(
        type(result.get("count")) is int
        and result["count"] == len(rows)
        and result.get("results") == rows,
        "Missing, changed or reordered source locations",
    )


def locations(files: dict[str, list[str]]) -> list[dict]:
    return [
        {"file": file, "line": line, "context": text}
        for file in sorted(files)
        for line, text in enumerate(files[file], 1)
        if SYMBOL in text
    ]


async def source_call(wire: Wire, root: Path, name: str, /, **args) -> dict:
    call_id = await wire.begin("tools/call", {"name": name, "arguments": args})
    request = await wire.roots_request()
    await wire.send(id=request["id"], result={"roots": [{"uri": root.as_uri(), "name": root.name}]})
    reply = await wire.response(call_id)
    envelope = reply["result"]
    (content,) = envelope["content"]
    require(content["type"] == "text", "Expected legacy source result text")
    body = json.loads(content["text"])
    require(isinstance(body, dict), "Source result is not an object")
    return body.get("result", body)


async def exercise(wire, fixtures):
    for root, files in (*fixtures, fixtures[0]):
        rows = locations(files)
        for tool, arguments, expected in (
            (
                "find_code_symbol",
                {"name": SYMBOL},
                [dict(r, name=SYMBOL, kind="class") for r in rows],
            ),
            ("find_code_references", {"name": SYMBOL}, rows),
            ("find_code_references", {"name": SYMBOL, "max_results": 1}, rows[:1]),
            ("search_source", {"pattern": rf"{SYMBOL}\s*\{{", "file_glob": "*.cs"}, rows),
            ("search_source", {"pattern": rf"{SYMBOL}\s*\{{", "max_results": 1}, rows[:1]),
            ("search_source", {"pattern": rf"^{SYMBOL}\s*$"}, []),
        ):
            body = await source_call(wire, root, tool, **arguments)
            data = body.get("data", {})
            verify_root(body, data, root)
            expect_rows(data, expected)
        body = await source_call(
            wire, root, "get_source_context", file="Alpha.cs", line=3, radius=1
        )
        data = body.get("data", {})
        verify_root(body, data, root)
        require(
            {k: v for k, v in data.items() if k != "project_root"}
            == {
                "file": "Alpha.cs",
                "start_line": 2,
                "end_line": 3,
                "lines": [{"line": 2, "text": ""}, {"line": 3, "text": files["Alpha.cs"][2]}],
            },
            "Wrong bounded line map for the granted root",
        )
        invalid = await source_call(
            wire, root, "get_source_context", file="Alpha.cs", line=4, radius=0
        )
        require(
            isinstance(invalid.get("error"), str)
            and "outside file range" in invalid["error"]
            and not invalid.get("data"),
            "Out-of-range line returned source content",
        )


def verify_root(body, data, root):
    require(
        "error" not in body
        and body.get("state") == "idle"
        and isinstance(data.get("project_root"), str)
        and Path(data["project_root"]).resolve() == root,
        "The call did not honor its own MCP root",
    )


async def observe(side, entry, env, directory, output, fixtures):
    output.mkdir()
    family = Family()
    command = [str(entry)] + (["--legacy-compat"] if side == "candidate" else [])
    failure, eof, forced = None, False, False
    with (output / "stderr.log").open("xb") as err:
        peer = await asyncio.create_subprocess_exec(
            *command,
            env=env,
            cwd=directory,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=err,
            limit=1024 * 1024,
        )
        wire = Wire(peer, frames=[])
        try:
            init = await wire.request(
                "initialize",
                {"protocolVersion": PROTOCOL, "clientInfo": CLIENT, "capabilities": {"roots": {}}},
            )
            require(init.get("protocolVersion") == PROTOCOL, "Wrong negotiated installed dialect")
            await wire.send(method="notifications/initialized", params={})
            async with family.monitor_shutdown():
                await exercise(wire, fixtures)
        except (ValueError, KeyError, TypeError, TimeoutError, OSError) as exc:
            failure = f"{type(exc).__name__}: {exc}"
        finally:
            async with family.monitor_shutdown():
                cast(asyncio.StreamWriter, peer.stdin).close()
                try:
                    async with asyncio.timeout(10):
                        tail = await cast(asyncio.StreamReader, peer.stdout).read(65536)
                        eof = not tail
                        if tail:
                            (output / "stdout-after-eof.log").write_bytes(tail)
                        await peer.wait()
                except TimeoutError:
                    if peer.returncode is None:
                        forced = True
                        peer.kill()
                        await peer.wait()
            cleanup = await family.closed()
            save(output / "frames.json", wire.frames)
            save(
                output / "processes.json",
                {
                    "side": side,
                    "command": command,
                    "failure": failure,
                    "naturalEof": eof,
                    "forced": forced,
                    "exit": peer.returncode,
                    "cleanup": cleanup,
                },
            )
    require(failure is None, f"{side}: {failure}")
    require(
        eof
        and not forced
        and peer.returncode == 0
        and cleanup["complete"]
        and not cleanup["remaining"],
        f"{side}: ordinary client did not reach natural EOF and complete cleanup",
    )
    if side == "candidate":
        images = [Path(row["image"]) for row in cleanup["observed"] if row["image"]]
        require(
            any(path.resolve() == entry.resolve() for path in images)
            and not any(
                path.stem.lower() == "netcoredbg"
                or path.name.lower().startswith(("python", "pypy"))
                for path in images
            ),
            "Native navigation did not stay on the installed standalone route",
        )


async def capture(platform):
    root, inputs = prepare(platform, fixture=None)
    output = root / "evidence"
    sdk = Path(inputs["buildSdk"])
    fixtures = [
        (root / f"root-{tag}", stage(root / f"root-{tag}", tag)) for tag in ("alpha", "beta")
    ]
    save(output / "fixtures.json", {str(path): files for path, files in fixtures})
    native = Path(inputs["host"])
    setup_dir = root / "stock-setup"
    setup_dir.mkdir()
    setup = await run(
        native,
        ["--legacy-compat", "--setup"],
        cwd=setup_dir,
        env=private_env(setup_dir, platform, sdk, native, True),
    )
    save(output / "stock-setup.json", setup)
    require(setup["code"] == 0, "Could not provision verified stock debugger for reference startup")
    config = json.loads(setup["stdout"])["mcpServers"]["netcoredbg"]
    stock = Path(config["env"]["NETCOREDBG_PATH"]).resolve(strict=True)
    require(
        stock.is_relative_to(setup_dir / "home"),
        "Unexpected adapter path outside the private setup",
    )
    save(output / "reference-startup.json", {"stockPath": str(stock), "stockSha256": sha256(stock)})
    failures = []
    for side, key in (("candidate", "host"), ("reference", "reference")):
        entry = Path(inputs[key])
        directory = root / side
        directory.mkdir()
        env = private_env(directory, platform, sdk, entry, side == "candidate")
        if side == "reference":
            env["NETCOREDBG_PATH"] = str(stock)
        try:
            await observe(side, entry, env, directory, output / side, fixtures)
        except (ValueError, OSError) as exc:
            failures.append(str(exc))
    save(
        output / "summary.json",
        {"card": "NCD-041", "diagnostic": "two-source-roots-no-target", "failures": failures},
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    asyncio.run(capture(parser.parse_args().platform))
