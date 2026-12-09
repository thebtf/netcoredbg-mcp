"""Replay stock-adapter output on the existing NCD-007 installs."""

import asyncio
import shutil
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_installed_pair as pair
from . import native_output_parity as runner
from .native_debugger_qualification_pair import CARD, PreparedDebuggerPair
from .native_output_qualification import PROFILES, SIDES, arguments, replay_side
from .native_replacement_verify import frozen, load, require

JOURNEY = "stock-output-boundary"


def replay(output: Path, *, origin: dict, observer_root: Path) -> dict:
    require(origin["card"] == CARD, "Expected the NCD-007 output origin")
    identity = load(output / "identity.json")
    expected = {
        "origin": origin,
        "platform": origin["platform"],
        "host": origin["candidateEntry"],
        "reference": origin["referenceEntry"],
        "stockSha256": origin["stockAdapter"]["sha256"],
    }
    require(
        all(identity.get(key) == value for key, value in expected.items()),
        "Output capture has a different install",
    )
    source = output / "Program.cs"
    require(
        source.is_file() and pair.sha256(source) == identity["sourceSha256"],
        "Output fixture source changed",
    )
    peers = {
        side: replay_side(output / side, identity, side, observer_root=observer_root)
        for side in SIDES
    }
    path_type = PureWindowsPath if expected["platform"] == "windows-x64" else PurePosixPath
    program = path_type(observer_root) / "project/bin/Debug/net8.0" / f"{runner.FIXTURE}.dll"
    for calls, _ in peers.values():
        launch = arguments(calls["start_debug"])
        require(path_type(launch["program"]) == program, "Output launch used a different fixture")
    definitions = frozen("catalog")["catalog"]["tools"]
    groups = {}
    for tool, labels in PROFILES.items():
        require(
            all(
                calls[label].request["params"]["name"] == tool
                for calls, _ in peers.values()
                for label in labels
            ),
            f"Wrong output request for {tool}",
        )
        rows = []
        for field in (None, *definitions[tool]["inputSchema"]["properties"]):
            selected = tuple(
                label
                for label in labels
                if field is None
                or all(field in arguments(calls[label]) for calls, _ in peers.values())
            )
            anchor = f"tool:{tool}" if field is None else f"tool:{tool}/{field}"
            require(bool(selected), f"Missing installed input {anchor}")
            sources = {
                side: {
                    label: {"request": calls[label].request, "response": calls[label].response}
                    for label in selected
                }
                for side, (calls, _) in peers.items()
            }
            rows.append(
                {
                    "id": anchor,
                    "status": "PRODUCT_WORKS",
                    "observed": ", ".join(selected),
                    "request": {
                        label: item["request"] for label, item in sources["candidate"].items()
                    },
                    "reference": sources["reference"],
                    "actual": sources["candidate"],
                }
            )
        groups[tool] = rows
    return {"profiles": groups, "witness": {side: witness for side, (_, witness) in peers.items()}}


def capture(prepared: PreparedDebuggerPair, checkout: Path) -> dict:
    work = prepared.scratch / "output"
    project = work / "project"
    shutil.copytree(
        checkout / "tests" / "fixtures" / runner.FIXTURE,
        project,
        ignore=shutil.ignore_patterns("bin", "obj"),
    )
    sdk = pair.dotnet_host()
    require(sdk is not None, "Output inspection needs the hosted .NET SDK")
    csproj = project / f"{runner.FIXTURE}.csproj"
    pair.command(
        [str(sdk), "build", str(csproj), "-c", "Debug", "--disable-build-servers"], project, 120
    )
    program = project / "bin/Debug/net8.0" / f"{runner.FIXTURE}.dll"
    output = prepared.evidence / "output"
    output.mkdir()
    source = output / "Program.cs"
    shutil.copyfile(project / source.name, source)
    stock = prepared.origin["stockAdapter"]
    require(
        stock == {"path": str(prepared.adapter), "sha256": pair.sha256(prepared.adapter)},
        "Output inspection must use the prepared stock adapter",
    )
    identity = {
        "origin": prepared.origin,
        "platform": prepared.origin["platform"],
        "host": str(prepared.candidate),
        "reference": str(prepared.reference.executable),
        "buildSdk": str(sdk),
        "stockSha256": stock["sha256"],
        "sourceSha256": pair.sha256(source),
        "fixtureSha256": pair.sha256(program),
    }
    pair.save(output / "identity.json", identity)
    failures = asyncio.run(
        runner.observe_cells(
            work, output, identity, (program, prepared.adapter, stock["sha256"]), JOURNEY
        )
    )
    require(not failures, f"Output inspection failed: {failures}")
    return replay(output, origin=prepared.origin, observer_root=work)
