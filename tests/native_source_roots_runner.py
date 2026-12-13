"""Compare installed source navigation over ordinary MCP roots, without a debug target."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import contextmanager
from pathlib import Path
from stat import S_IMODE
from typing import cast

from .installed_reference_consumer import CLIENT, PROTOCOL, Wire
from .native_inspection_runner import InspectionWire
from .native_inspection_runner import data as inspection_data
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
            (
                "find_code_symbol",
                {"name": SYMBOL, "kind": "class"},
                [dict(r, name=SYMBOL, kind="class") for r in rows],
            ),
            ("find_code_symbol", {"name": SYMBOL, "kind": "method"}, []),
            ("find_code_references", {"name": SYMBOL}, rows),
            ("find_code_references", {"name": SYMBOL, "max_results": 1}, rows[:1]),
            ("search_source", {"pattern": rf"{SYMBOL}\s*\{{", "file_glob": "*.cs"}, rows),
            (
                "search_source",
                {"pattern": rf"{SYMBOL}\s*\{{", "max_results": 1, "timeout_seconds": 4.0},
                rows[:1],
            ),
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


def verify_diagnostics(result, source, expected, *, filtered):
    require(
        result.get("success") is False
        and result.get("state") == "failed"
        and result.get("command") == "build"
        and result.get("configuration") == "Debug"
        and type(result.get("exitCode")) is int
        and result["exitCode"] != 0,
        "Diagnostics did not observe a completed compiler rejection",
    )
    project = source.with_suffix(".csproj")
    path_type = type(source)
    require(
        source.is_absolute()
        and path_type(result.get("projectPath", "")) == project
        and path_type(result.get("workingDirectory", "")) == project.parent
        and isinstance(result.get("commandLine"), list)
        and str(project) in result["commandLine"],
        "Diagnostics selected the wrong project or omitted its actual command",
    )
    rows = result.get("diagnostics", [])
    expected_rows = {row for row in expected if not filtered or row[0] == "error"}
    actual_rows = set()
    for row in rows:
        require(
            path_type(row.get("file", "")) == source
            and path_type(row.get("project", "")) == project
            and type(row.get("column")) is int
            and row["column"] > 0,
            "A diagnostic did not identify its actual source coordinate",
        )
        actual_rows.add((row.get("severity"), row.get("code"), row.get("line"), row.get("message")))
    require(actual_rows == expected_rows, "Diagnostic content, severity or source line differed")
    for kind in ("error", "warning"):
        count = result.get(f"{kind}Count")
        require(
            type(count) is int
            and count > 0
            and (
                filtered and kind == "warning" or count == sum(r["severity"] == kind for r in rows)
            ),
            f"Wrong reported {kind} count for the recorded compiler rows",
        )


def verify_build_failure(started, full, filtered, source):
    require(
        started.get("error") == f"Build failed: {filtered['errorCount']} errors"
        and started.get("state") == "idle"
        and started.get("data") == filtered,
        "Launch did not return the filtered diagnostics of this failed build",
    )
    output = full["stdout"] + "\n" + full["stderr"]
    expected = set()
    for severity, code, line, column in (("warning", "CS1030", 1, 10), ("error", "CS1029", 3, 8)):
        prefix = f"Probe.cs({line},{column}): {severity} {code}: "
        messages = {row.partition(prefix)[2].rsplit(" [", 1)[0] for row in output.splitlines() if prefix in row}
        allowed = {f"#{severity}: {quote}native-diagnostics-{severity}'" for quote in ("'", '"')}
        require(len(messages) == 1 and messages <= allowed, f"Missing or inconsistent compiler message for {code}")
        expected.add((severity, code, line, messages.pop()))
    verify_diagnostics(full, source, expected, filtered=False)
    verify_diagnostics(filtered, source, expected, filtered=True)


async def exercise_diagnostics(wire, project, output):
    source = project / "Probe.cs"
    source.write_text(
        "#warning native-diagnostics-warning\n\n"
        "#error native-diagnostics-error\nSystem.Console.WriteLine(17);\n",
        encoding="utf-8",
    )
    (project / "Probe.csproj").write_text(
        '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net8.0</TargetFramework>'
        "<OutputType>Exe</OutputType></PropertyGroup></Project>",
        encoding="utf-8",
    )
    (project / "NuGet.Config").write_text(
        "<configuration><packageSources><clear /></packageSources></configuration>",
        encoding="utf-8",
    )
    save(
        output / "fixture.json", {p.name: p.read_text(encoding="utf-8") for p in project.iterdir()}
    )
    initial = inspection_data(await wire.tool("before-build", "get_build_diagnostics"))
    require(
        initial.get("message") == "No build has been performed yet.",
        "A fresh peer reused older build data",
    )
    program = project / "bin/Debug/net8.0/Probe.dll"
    started = await wire.tool(
        "failed-build",
        "start_debug",
        program=str(program),
        cwd=str(project),
        pre_build=True,
        build_project=str(source.with_suffix(".csproj")),
        build_configuration="Debug",
        stop_at_entry=False,
    )
    require(
        isinstance(started.get("error"), str) and not program.exists(),
        "Expected compile failure before launch",
    )
    full = inspection_data(await wire.tool("all-diagnostics", "get_build_diagnostics"))
    filtered = inspection_data(
        await wire.tool("errors-only", "get_build_diagnostics", include_warnings=False)
    )
    verify_build_failure(started, full, filtered, source)
    require(
        all(
            full.get(k) == filtered.get(k)
            for k in ("errorCount", "warningCount", "stdout", "stderr", "exitCode")
        )
        and filtered.get("warningHint")
        and "native-diagnostics-error" in full["stdout"] + full["stderr"]
        and "native-diagnostics-warning" in full["stdout"] + full["stderr"],
        "Hiding warning rows changed metadata or the actual failed build output",
    )


@contextmanager
def hold_fixture_read(path: Path):
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        open_file = kernel.CreateFileW
        open_file.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        open_file.restype = wintypes.HANDLE
        close = kernel.CloseHandle
        close.argtypes = [wintypes.HANDLE]
        close.restype = wintypes.BOOL
        handle = open_file(str(path), 0x80000000, 0, None, 3, 0x80, None)
        if handle == ctypes.c_void_p(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            if not close(handle):
                raise ctypes.WinError(ctypes.get_last_error())
    else:
        previous = S_IMODE(path.stat().st_mode)
        path.chmod(0)
        try:
            yield
        finally:
            path.chmod(previous)


def require_source_refusal(reply, marker, reason):
    require(
        isinstance(reply.get("error"), str)
        and reply["error"].strip()
        and not reply.get("data")
        and marker not in json.dumps(reply, ensure_ascii=False),
        f"{reason}: expected refusal with no source content",
    )


async def exercise_boundary(wire, fixtures):
    (root, files), (peer, sibling) = fixtures
    permitted, foreign = root / "Alpha.cs", peer / "Alpha.cs"
    request = {"line": 3, "radius": 0}

    async def read_accessible(workspace, path, text):
        body = await source_call(wire, workspace, "get_source_context", file=str(path), **request)
        record = body.get("data", {})
        verify_root(body, record, workspace)
        require(
            record.get("lines") == [{"line": 3, "text": text}], "Accessible source was not returned"
        )

    await read_accessible(root, permitted, files["Alpha.cs"][2])
    refusal = await source_call(wire, root, "get_source_context", file=str(foreign), **request)
    require_source_refusal(refusal, sibling["Alpha.cs"][2], "Outside the declared project")
    require(
        "outside project root" in refusal["error"].lower(), "Wrong ordinary project-scope refusal"
    )
    await read_accessible(peer, foreign, sibling["Alpha.cs"][2])
    with hold_fixture_read(permitted):
        try:
            permitted.read_bytes()
        except OSError as exc:
            if not (getattr(exc, "winerror", None) == 32 or isinstance(exc, PermissionError)):
                raise
        else:
            raise ValueError(
                "The isolated runner could still read the supposedly unavailable fixture"
            )
        refusal = await source_call(
            wire, root, "get_source_context", file=str(permitted), **request
        )
        require_source_refusal(refusal, files["Alpha.cs"][2], "File denied to a regular read")
    await read_accessible(root, permitted, files["Alpha.cs"][2])


async def observe(side, entry, env, directory, output, fixtures, *, profile):
    diagnostics = profile == "diagnostics"
    output.mkdir()
    family = Family()
    command = [str(entry)] + (["--legacy-compat"] if side == "candidate" else [])
    if diagnostics:
        project = directory / "build-project"
        project.mkdir()
        command.extend(("--project", str(project)))
    else:
        project = None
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
        wire = InspectionWire(peer) if diagnostics else Wire(peer, frames=[])
        try:
            init = await wire.request(
                "initialize",
                {
                    "protocolVersion": PROTOCOL,
                    "clientInfo": CLIENT,
                    "capabilities": {} if diagnostics else {"roots": {}},
                },
            )
            require(init.get("protocolVersion") == PROTOCOL, "Wrong negotiated installed dialect")
            await wire.send(method="notifications/initialized", params={})
            async with family.monitor_shutdown():
                if isinstance(wire, InspectionWire) and project is not None:
                    await exercise_diagnostics(wire, project, output)
                elif profile == "boundary":
                    await exercise_boundary(wire, fixtures)
                else:
                    await exercise(wire, fixtures)
                    if profile == "qualification":
                        await exercise_boundary(wire, fixtures)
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
    images = [Path(row["image"]) for row in cleanup["observed"] if row["image"]]
    require(
        not any(path.stem.lower() == "netcoredbg" for path in images),
        "Project operations unexpectedly launched the debugger",
    )
    if side == "candidate":
        require(
            any(path.resolve() == entry.resolve() for path in images)
            and not any(path.name.lower().startswith(("python", "pypy")) for path in images),
            "Project operations did not stay on the installed native route",
        )


async def capture(platform, *, profile):
    root, inputs = prepare(platform, fixture=None)
    await observe_project_profile(platform, root, inputs, root / "evidence", profile=profile)


async def observe_project_profile(platform, root, inputs, output, *, profile):
    sdk = Path(inputs["buildSdk"])
    fixtures = []
    if profile != "diagnostics":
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
            await observe(side, entry, env, directory, output / side, fixtures, profile=profile)
        except (ValueError, OSError) as exc:
            failures.append(str(exc))
    save(
        output / "summary.json",
        {
            "card": "NCD-041",
            "diagnostic": profile,
            "failures": failures,
        },
    )
    require(not failures, "; ".join(failures))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=PLATFORMS)
    parser.add_argument("--profile", choices=("roots", "diagnostics", "boundary"), default="roots")
    options = parser.parse_args()
    asyncio.run(capture(options.platform, profile=options.profile))
