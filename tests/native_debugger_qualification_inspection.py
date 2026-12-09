"""Capture stopped inspection on the one installed NCD-007 debugger pair."""

import asyncio
import shutil
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_installed_pair as pair
from .native_debugger_qualification_pair import CARD, PLATFORMS, PreparedDebuggerPair
from .native_inspection_adapter import ControlledInspection
from .native_inspection_oracle import marker_lines
from .native_inspection_qualification import ANCHORS, Trial, args
from .native_inspection_runner import FIXTURE, data, observe, private_env
from .native_inspection_wire_replay import bind_calls
from .native_replacement_verify import frozen, load, require

SIDES = ("candidate", "reference")
TRIALS = ("stock", "controlled")


def _platform(origin: dict) -> str:
    platform = origin.get("platform")
    if (platform not in PLATFORMS or origin.get("card") != CARD
            or origin.get("scope") != "qualification"):
        raise ValueError("Expected the NCD-007 inspection origin")
    return platform


def _build_fixture(checkout: Path, work: Path, sdk: Path) -> tuple[Path, Path]:
    project = work / f"{FIXTURE}.csproj"
    source = work / "Program.cs"
    work.mkdir(parents=True)
    fixture = checkout / "tests" / "fixtures" / FIXTURE
    for path in (project, source):
        shutil.copyfile(fixture / path.name, path)
    pair.command([str(sdk), "build", str(project), "-c", "Debug", "--disable-build-servers"],
                 work, 120)
    program = work / "bin" / "Debug" / "net8.0" / f"{FIXTURE}.dll"
    require(all(path.is_file() for path in (program, program.with_suffix(".pdb"),
                                           program.with_suffix(".runtimeconfig.json"))),
            "The owned inspection fixture did not produce a runnable symbol-bearing assembly")
    return project, program


def _bind_trial(raw: Path, side: str, entry: str, adapter: str, fixture: dict, path_type) -> Trial:
    observation = load(raw / "observation.json")
    source = path_type(fixture["project"]).with_name("Program.cs")
    flags = ["--legacy-compat"] if side == "candidate" else []
    cleanup = observation["cleanup"]
    require(
        observation["side"] == side and observation["peer"] == entry
        and observation["arguments"] == [*flags, "--project", str(source.parent)]
        and observation["eof"] is True and observation["forced"] is False
        and type(observation["peerExit"]) is int and observation["peerExit"] == 0
        and observation["failure"] is None and cleanup["complete"] is True
        and cleanup["windowComplete"] is True and cleanup["remaining"] == []
        and cleanup["unidentifiedPids"] == [],
        f"{side} inspection did not drain the expected installed peer",
    )
    require(
        any(row["image"] and path_type(row["image"]) == path_type(adapter)
            for row in cleanup["observed"]),
        f"{side} inspection did not observe the designated adapter image",
    )
    calls = bind_calls(load(raw / "frames.json"), observation["calls"])
    launch, = {"entry", "controlled-start"} & calls.keys()
    require(
        calls[launch].request["params"]["name"] == "start_debug"
        and path_type(args(calls[launch])["program"]) == path_type(fixture["program"]),
        f"{side} inspection launched a different fixture",
    )
    launched = data(calls[launch].body)
    require(isinstance(launched, dict) and launched.get("success") is True
            and calls[launch].cancelled is None, f"{side} inspection did not confirm the fixture launch")
    return Trial(side, calls, observation, raw, path_type)


def _profile_records(platform: str, trials: dict) -> dict[str, list[dict]]:
    definitions = frozen("catalog")["catalog"]["tools"]
    records = {}
    for tool, labels in ANCHORS.items():
        locations = {}
        for label in labels:
            scopes = [scope for scope, sides in trials.items() if any(
                label in sides[side].calls for side in SIDES
            )]
            require(len(scopes) == 1, f"Missing or ambiguous inspection label: {label}")
            scope, = scopes
            require(all(label in trials[scope][side].calls
                        and trials[scope][side].calls[label].request["params"]["name"] == tool
                        for side in SIDES), f"Unpaired or wrong tool for inspection label: {label}")
            locations[label] = scope

        records[tool] = []
        for option in (None, *definitions[tool]["inputSchema"]["properties"]):
            key = f"tool:{tool}" + (f"/{option}" if option else "")
            samples = {side: {} for side in SIDES}
            for label, scope in locations.items():
                calls = {side: trials[scope][side].calls[label] for side in SIDES}
                if option is not None and not all(option in args(call) for call in calls.values()):
                    continue
                for side, call in calls.items():
                    samples[side].setdefault(scope, {
                        "wire": f"inspection/{scope}/{side}/frames.json", "exchanges": [],
                    })["exchanges"].append({"request": call.request, "response": call.response})
            actual, reference = (samples[side] for side in SIDES)
            require(bool(actual), f"No paired explicit inspection call: {key}")
            records[tool].append({
                "id": key,
                "observed": f"{platform}: {tool} in {', '.join(actual)}",
                "request": {scope: [exchange["request"] for exchange in record["exchanges"]]
                            for scope, record in actual.items()},
                "actual": actual,
                "reference": reference,
            })
    return records


def replay(output: Path, origin: dict, *, controlled_adapter: dict[str, str]) -> dict:
    """Rebuild the inspection rows from the original frames and fixture effects."""
    platform = _platform(origin)
    identity = load(output / "identity.json")
    require(identity["origin"] == origin, "Inspection capture used a different installed pair")
    require(identity["controlledAdapter"] == controlled_adapter,
            "Inspection capture used a different lifecycle-controlled adapter")
    fixture = identity["fixture"]
    source = output / "fixture-source.cs"
    require(pair.sha256(source) == fixture["sourceSha256"]
            and marker_lines(source) == fixture["sourceMarkers"],
            "Inspection source differs from the original fixture")
    source_lines = source.read_text(encoding="utf-8-sig").splitlines()
    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    inputs = {"host": origin["candidateEntry"], "reference": origin["referenceEntry"],
              "project": fixture["project"]}
    trials, witness = {}, {side: {} for side in SIDES}
    for scope in TRIALS:
        adapter = origin["stockAdapter"] if scope == "stock" else controlled_adapter
        trials[scope] = {}
        for side in SIDES:
            raw = output / scope / side
            entry = origin[f"{side}Entry"]
            trial = _bind_trial(raw, side, entry, adapter["path"], fixture, path_type)
            if scope == "stock":
                witness[side][scope] = trial.prove_stock(inputs, fixture, source_lines)
            else:
                witness[side][scope] = trial.prove_controlled(inputs)
            trials[scope][side] = trial
    require(witness["candidate"]["stock"]["exitCode"] == witness["reference"]["stock"]["exitCode"],
            "Installed peers reported different stock adapter exit codes")
    return {"profiles": _profile_records(platform, trials), "witness": witness}


async def _observe_inspection(prepared, work, output, sdk, source, program, markers, controlled):
    entries = {"candidate": prepared.candidate, "reference": prepared.reference.executable}
    for scope, adapter in (("stock", prepared.adapter), ("controlled", controlled)):
        (output / scope).mkdir()
        for side in SIDES:
            directory = work / scope / side
            directory.mkdir(parents=True)
            entry = entries[side]
            environment = private_env(directory, prepared.origin["platform"], sdk, entry,
                                      side == "candidate")
            fixture = None
            if scope == "controlled":
                fixture = ControlledInspection(adapter, directory)
                environment.update(fixture.environment())
            await observe(side, entry, adapter, environment, directory, output / scope / side,
                          program, source, markers, controlled=fixture)


def capture(prepared: PreparedDebuggerPair, checkout: Path, *,
            controlled_adapter: Path, controlled_adapter_digest: str) -> dict:
    """Run both inspection trials on the hosted pair without provisioning another install."""
    origin = prepared.origin
    _platform(origin)
    require(str(prepared.candidate) == origin["candidateEntry"]
            and str(prepared.reference.executable) == origin["referenceEntry"]
            and origin["stockAdapter"] == {"path": str(prepared.adapter),
                                           "sha256": pair.sha256(prepared.adapter)},
            "Inspection inputs differ from the prepared installed pair")
    sdk = pair.dotnet_host()
    if sdk is None:
        raise ValueError("The hosted runner has no .NET SDK for the inspection fixture")
    controlled = controlled_adapter.resolve(strict=True)
    adapter_identity = {"path": str(controlled), "sha256": controlled_adapter_digest}
    require(pair.sha256(controlled) == controlled_adapter_digest,
            "Inspection adapter differs from the verified lifecycle binary")
    work = prepared.scratch / "inspection"
    output = prepared.evidence / "inspection"
    output.mkdir()
    project, program = _build_fixture(checkout, work / "fixture", sdk)
    source = project.with_name("Program.cs")
    markers = marker_lines(source)
    shutil.copyfile(source, output / "fixture-source.cs")
    pair.save(output / "identity.json", {
        "origin": origin,
        "controlledAdapter": adapter_identity,
        "fixture": {
            "project": str(project),
            "program": str(program),
            "assemblySha256": pair.sha256(program),
            "pdbSha256": pair.sha256(program.with_suffix(".pdb")),
            "sourceSha256": pair.sha256(source),
            "sourceMarkers": markers,
        },
    })
    asyncio.run(
        _observe_inspection(prepared, work, output, sdk, source, program, markers, controlled)
    )
    return replay(output, origin, controlled_adapter=adapter_identity)
