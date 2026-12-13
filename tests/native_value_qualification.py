"""Rebuild value qualification from exact installed wire and fixture evidence."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_installed_pair as pair
from .installed_python_reference import DIGEST
from .native_debugger_qualification_pair import CARD as PAIR_CARD
from .native_debugger_qualification_pair import PreparedDebuggerPair
from .native_inspection_wire_replay import bind_calls
from .native_install_journey import private_env
from .native_install_runner import admit, archive_member, sha256
from .native_replacement_verify import frozen, load, require, save
from .native_value_memory import (
    AFTER_PARTIAL,
    BEFORE,
    capture_buffer,
    encoded,
    exact_effects,
    require_current_after_step,
    require_explicit_evaluation,
)
from .native_debugger_platforms import replay_platform
from .native_value_runner import (
    FIXTURE,
    fixture_rows,
    observe,
    only,
    require_collection,
    require_object_depth,
    require_snapshot_effect,
    running_evaluation_outcome,
)

CARD = "NCD-040"
SIDES = ("candidate", "reference")
ANCHORS = {
    "get_scopes": ("default-frame-scopes", "caller-scopes"),
    "get_variables": ("selected-values", "caller-values", "paging-default", "paging-named", "paging-indexed", "paging-start", "paging-count", "paging-explicit-null"),
    "set_variable": ("set-selected",),
    "evaluate_expression": ("evaluate-selected", "evaluate-caller"),
    "quick_evaluate": ("explicit-frame-evaluation",),
    "summarize_object": ("object-default", "object-shallow", "object-limited"),
    "analyze_collection": ("collection-default", "collection-selected"),
    "create_snapshot": ("snapshot-before", "snapshot-after"),
    "list_snapshots": ("snapshot-list",),
    "diff_snapshots": ("snapshot-diff",),
    "read_memory": ("read-default-zero", "read-before", "read-positive-offset", "read-other-token", "read-after", "read-retired-buffer", "read-current-buffer"),
    "write_memory": ("write-default-offset", "write-readonly", "write-overrun", "write-partial"),
    "disassemble": ("disassemble-default", "disassemble-window"),
}


def args(call):
    return call.request["params"]["arguments"]


def data(call, state="stopped"):
    body = call.body
    require(body.get("state") == state and "data" in body and "protocolError" not in body and "error" not in body,
            f"Missing successful {state} reply for {call.request['params']['name']}")
    return body["data"]


def refused(call):
    require(call.body.get("state") == "stopped" and isinstance(call.body.get("error"), str)
            and "data" not in call.body and "protocolError" not in call.body, "Missing stopped adapter refusal")


def load_trial(root, inputs, side, adapter, *, expected_adapter=None):
    observation = load(root / "observation.json")
    cleanup = observation["cleanup"]
    peer = inputs["host" if side == "candidate" else "reference"]
    path = PureWindowsPath if inputs["platform"] == "windows-x64" else PurePosixPath
    flags = ["--legacy-compat"] if side == "candidate" else []
    require(
        observation["side"] == side and observation["peer"] == peer
        and observation["arguments"] == [*flags, "--project", str(path(inputs["project"]).parent)]
        and observation["failure"] is None and observation["eof"] is True
        and observation["forced"] is False and type(observation["peerExit"]) is int
        and observation["peerExit"] == 0 and cleanup["complete"] is True
        and cleanup["windowComplete"] is True and cleanup["remaining"] == []
        and cleanup["unidentifiedPids"] == [], "Original installed peer did not exit naturally",
    )
    rows = cleanup["observed"]
    images = [(row, path(row["image"])) for row in rows if row["image"]]
    python = any(image.name.lower().startswith(("python", "pypy")) for _, image in images)
    # Windows observes the launcher executable; Linux records the script's interpreter image.
    if side == "candidate" or inputs["platform"] == "windows-x64":
        require(any(image == path(peer) for _, image in images), "Original physical installed executable was not observed")
    require(python is (side == "reference"), "Wrong original installed peer or delegated interpreter")
    workers = [(row, image) for row, image in images if image.stem.lower() == adapter]
    require(len(workers) == 1, "Missing or ambiguous original adapter birth")
    worker, image = workers[0]
    if expected_adapter is not None:
        require(image == path(expected_adapter), "Original peer did not use the designated adapter image")
    targets = [[r["pid"], r["birth"]] for r in rows if r["target"]]
    calls = bind_calls(load(root / "frames.json"), observation["calls"])
    return observation, calls, worker, targets


def _require_launch(call, inputs):
    path_type = PureWindowsPath if inputs["platform"] == "windows-x64" else PurePosixPath
    program = path_type(inputs["project"]).parent / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    require(call.request["params"]["name"] == "start_debug"
            and path_type(args(call)["program"]) == program and args(call)["pre_build"] is False,
            "The original request launched a different value fixture")


def stock_witness(root, inputs, side, identity, *, expected_adapter=None):
    observation, calls, adapter, targets = load_trial(
        root, inputs, side, "netcoredbg", expected_adapter=expected_adapter,
    )
    _require_launch(calls["launch"], inputs)
    require(len(targets) == 1 and targets[0] == observation["target"], "MCP stock target did not match the observed birth")
    journal = fixture_rows((root / "fixture.jsonl").read_bytes(), observation["nonce"], targets[0], closed=True)
    phases = [(row["phase"], row["value"]) for row in journal]
    require(phases[:3] == [("entry", 909), ("before", 41), ("after", 73)]
            and phases[-2:] == [("final", 86), ("caller-after", 909)]
            and len(phases) >= 11 and phases[3:-2] == [("running", i) for i in range(1, len(phases) - 4)],
            "Fixture did not independently observe the intended mutation and natural return")
    path_type = PureWindowsPath if inputs["platform"] == "windows-x64" else PurePosixPath
    selected, caller = data(calls["frames"])["frames"][:2]
    source = selected["source"]
    if isinstance(source, dict):
        source = source["path"]
    require(path_type(source) == path_type(inputs["project"]).with_name("Program.cs")
            and selected["line"] == identity["sourceMarker"] and "Inspect" in selected["name"] and "Main" in caller["name"],
            "The stop was not the selected frame at the compiled marker")
    caller_scope = only(data(calls["caller-scopes"]), "name", "Locals")["variablesReference"]
    selected_scope = only(data(calls["default-frame-scopes"]), "name", "Locals")["variablesReference"]
    selected_values = data(calls["selected-values"])
    require(args(calls["default-frame-scopes"]) == {} and args(calls["caller-scopes"]) == {"frame_id": caller["id"]}
            and args(calls["caller-values"]).get("variables_reference") == caller_scope and selected_scope != caller_scope
            and args(calls["selected-values"]).get("variables_reference") == selected_scope
            and only(data(calls["caller-values"]), "name", "callerSentinel")["value"] == "909"
            and only(selected_values, "name", "selectedValue")["value"] == "41", "Scope replies did not select distinct fixture frames")
    for label, inputs_sent, expected in (("evaluate-selected", {"expression": "selectedValue + 1"}, "42"),
                                          ("evaluate-caller", {"expression": "callerSentinel", "frame_id": caller["id"]}, "909")):
        require(args(calls[label]) == inputs_sent and data(calls[label])["result"] == expected, "Wrong stopped evaluation frame or value")
    numbers = only(selected_values, "name", "numbers")["variablesReference"]
    model = only(selected_values, "name", "model")["variablesReference"]
    for label, options, size in (("collection-default", {}, 5), ("collection-selected", {"sample_size": 2}, 2)):
        require(args(calls[label]) == {"variables_reference": numbers, **options}, "Wrong independently selected collection or sample")
        require_collection(data(calls[label]), size)
    labels = ("object-default", "object-shallow", "object-limited")
    for label, options in zip(labels, ({}, {"max_depth": 1}, {"max_properties": 1}), strict=True):
        require(args(calls[label]) == {"variables_reference": model, **options}, "Wrong object reference or active limit")
    require_object_depth(*(data(calls[label]) for label in labels))
    changed = calls["set-selected"]
    renewed_scope = only(data(calls["before-write-scope"]), "name", "Locals")["variablesReference"]
    require(args(changed) == {"variables_reference": renewed_scope, "name": "selectedValue", "value": "73"}
            and data(changed)["value"] == "73", "Mutation did not address the renewed scope")
    left, right = calls["snapshot-before"], calls["snapshot-after"]
    diff = data(calls["snapshot-diff"])
    require(left.received < changed.sent < changed.received < right.sent and args(left) == {"name": "before"}
            and args(right) == {"name": "after"} and args(calls["snapshot-diff"]) == {"name1": "before", "name2": "after"}
            and data(left)["name"] == "before" and data(right)["name"] == "after"
            and diff["added"] == diff["removed"] == [] and diff["unchanged_count"] == 5
            and [row["name"] for row in diff["changed"]] == ["selectedValue"], "Unexpected effect across retained snapshots")
    require_snapshot_effect(diff, data(calls["snapshot-list"])["snapshots"])
    require("NCD040_VALUE=73" in data(calls["changed-output"], "running")["output"].splitlines(), "Captured stdout did not include the mutation")
    evaluation = calls["running-evaluation"]
    outcome = running_evaluation_outcome(evaluation.body, side)
    require(args(evaluation) == {"expression": "6 * 7"} and calls["continue-to-running"].sent < evaluation.sent
            and outcome == observation["runningEvaluation"] and data(calls["close-session"], "idle")["success"] is True,
            "Archived evaluation or cleanup differs from the original wire")
    return calls, {"originalTarget": targets[0], "originalAdapter": [adapter["pid"], adapter["birth"]],
                   "actualPhases": [[phase, value] for phase, value in phases], "runningEvaluation": outcome}


def buffer_witness(root, inputs, side, *, expected_adapter=None):
    observation, calls, adapter, targets = load_trial(
        root, inputs, side, "controlleddapadapter", expected_adapter=expected_adapter,
    )
    _require_launch(calls["controlled-start"], inputs)
    rows = [json.loads(row) for row in (root / "controlled.jsonl").read_bytes().splitlines()]
    birth, = (row for row in rows if row.get("kind") == "startup")
    require(observation["target"] is None and targets == [] and not any(row.get("kind") == "descendant" for row in rows)
            and birth["processId"] == adapter["pid"]
            and abs(birth["processStartTimeUtcTicks"] / 10_000_000 - 62_135_596_800 - adapter["birth"]) < 1,
            "Artificial buffer did not belong to the original adapter without a debuggee")
    pages = (("paging-default", {}, ["Title", "Count", "[0]", "[1]", "[2]", "[3]"]),
             ("paging-named", {"filter": "named"}, ["Title", "Count"]),
             ("paging-indexed", {"filter": "indexed"}, ["[0]", "[1]", "[2]", "[3]"]),
             ("paging-start", {"filter": "indexed", "start": 1}, ["[1]", "[2]", "[3]"]),
             ("paging-count", {"filter": "indexed", "start": 1, "count": 2}, ["[1]", "[2]"]),
             ("paging-explicit-null", {"filter": None, "start": None, "count": None}, ["Title", "Count", "[0]", "[1]", "[2]", "[3]"]))
    reference = only(data(calls["paging-scopes"]), "name", "Locals")["variablesReference"]
    for label, requested, paths in pages:
        require(args(calls[label]) == {"variables_reference": reference, **requested}
                and [row["name"] for row in data(calls[label])] == paths, f"Wrong subset or paging limit: {label}")
    writes = exact_effects(rows)
    require_current_after_step(rows)
    for label in ("read-other-token", "write-readonly", "write-overrun", "read-retired-buffer"):
        refused(calls[label])
    require(data(calls["read-default-zero"]) == {"address": "", "unreadable_bytes": 0, "data": ""}
            and data(calls["read-before"]) == {"address": "0x1000", "unreadable_bytes": 0, "data": encoded(BEFORE)}
            and data(calls["read-positive-offset"]) == {"address": "0x1006", "unreadable_bytes": 2, "data": encoded(BEFORE[-2:])}
            and data(calls["read-after"])["data"] == data(calls["read-current-buffer"])["data"] == encoded(AFTER_PARTIAL)
            and data(calls["write-default-offset"]) == {"offset": 0, "bytes_written": 2}
            and data(calls["write-partial"]) == {"offset": 3, "bytes_written": 1}, "Wrong artificial contents or range")
    default = data(calls["disassemble-default"])["instructions"]
    require([(r["address"], r["symbol"]) for r in default] == [(f"0x{4096+i:04x}", f"label-{i}") for i in range(64)]
            and [(r["address"], r["instruction"], r.get("symbol")) for r in data(calls["disassemble-window"])["instructions"]]
            == [("0x1001", "fixture second", None), ("0x1002", "fixture third", None)], "Wrong bounded artificial decoder output")
    acknowledgements = [i for i, row in enumerate(rows) if row.get("kind") == "output-continue-acknowledged"]
    require(len(acknowledgements) == 2, "Expected one initial continue and one explicit evaluation resume")
    started, _ = acknowledgements
    top, chosen = data(calls["explicit-frame-stack"])["frames"][:2]
    selected = chosen["id"]
    explicit = calls["explicit-frame-evaluation"]
    retired = calls["run-explicit-frame"]
    require(retired.cancelled is not None and retired.cancelled < retired.received < explicit.sent
            and retired.body.get("protocolError", {}).get("code") == 0, "The prior continue wait overlapped explicit evaluation")
    require(selected != top["id"], "Explicit evaluation selected the default frame")
    require_explicit_evaluation(rows[started + 1:], selected)
    require(args(explicit) == {"frame_id": selected, "expression": "6 * 7"} and data(explicit, "running")["result"] == "42"
            and data(calls["controlled-stop"], "idle")["success"] is True, "Explicit frame did not evaluate, resume and close")
    return calls, {"originalAdapter": [adapter["pid"], adapter["birth"]], "artificialWrites": writes,
                   "referenceOrigin": "fixture-defined opaque names, not public process-reference discovery"}


def _source_marker(source):
    marker, = (i for i, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1)
               if line.endswith("// NCD040_VALUE_STOP"))
    return marker


def _paired_witness(output, inputs, *, stock_adapter=None, controlled_adapter=None):
    stock_identity = load(output / "stock" / "identity.json")
    buffer_identity = load(output / "buffer" / "identity.json")
    require(all(all(trial.get(k) == v for k, v in inputs.items())
                for trial in (stock_identity, buffer_identity)), "Trials used different installed bytes")
    source = output / "stock" / "fixture-source.cs"
    require(sha256(source) == stock_identity["sourceSha256"]
            and _source_marker(source) == stock_identity["sourceMarker"],
            "Wrong fixture source marker or digest")
    if stock_adapter is not None:
        require(stock_identity["stockSha256"] == stock_adapter["sha256"],
                "Stock value trial used different adapter bytes")
    if controlled_adapter is not None:
        require(buffer_identity["controlledAdapterSha256"] == controlled_adapter["sha256"],
                "Buffer value trial used different adapter bytes")
    peers, witnesses = {}, {}
    for side in SIDES:
        stock, first = stock_witness(
            output / "stock" / side, inputs, side, stock_identity,
            expected_adapter=stock_adapter["path"] if stock_adapter is not None else None,
        )
        buffer, second = buffer_witness(
            output / "buffer" / side, inputs, side,
            expected_adapter=controlled_adapter["path"] if controlled_adapter is not None else None,
        )
        require(not stock.keys() & buffer.keys(), "Ambiguous cross-trial tool labels")
        peers[side] = {**stock, **buffer}
        witnesses[side] = {"stock": first, "buffer": second}
    return peers, witnesses


def _profile_anchors(peers):
    tools = frozen("catalog")["catalog"]["tools"]
    for name, labels in ANCHORS.items():
        require(all(peers[side][label].request["params"]["name"] == name
                    for label in labels for side in SIDES), "Wrong tool for profile anchor")
        yield name, f"tool:{name}", labels
        for field in tools[name]["inputSchema"]["properties"]:
            matching = tuple(label for label in labels
                             if all(field in args(peers[side][label]) for side in SIDES))
            require(bool(matching), f"Missing explicit input {name}/{field}")
            yield name, f"tool:{name}/{field}", matching


def _exchange(call):
    return {"request": call.request, "response": call.response}


def _record(key, details, peers, labels):
    candidate, reference = ({label: _exchange(peers[side][label]) for label in labels}
                            for side in SIDES)
    return {"id": key, "observed": details,
            "request": {label: row["request"] for label, row in candidate.items()},
            "actual": candidate, "reference": reference}


def _pair_platform(origin):
    require(origin.get("card") == PAIR_CARD and origin.get("scope") == "qualification",
            "Expected the NCD-007 value origin")
    return replay_platform(origin)


def replay(output: Path, *, origin: dict, controlled_adapter: dict) -> dict:
    """Return verified profile rows and original witnesses without issuing a receipt."""
    platform = _pair_platform(origin)
    inputs = load(output / "inputs.json")
    require(inputs.get("origin") == origin and inputs["platform"] == platform
            and inputs["host"] == origin["candidateEntry"]
            and inputs["reference"] == origin["referenceEntry"]
            and inputs["controlledAdapter"] == controlled_adapter
            and origin["wheelSha256"] == DIGEST, "Value capture used a different installed pair")
    peers, witnesses = _paired_witness(
        output, inputs, stock_adapter=origin["stockAdapter"], controlled_adapter=controlled_adapter,
    )
    profiles = {}
    for name, key, labels in _profile_anchors(peers):
        row = _record(key, f"{platform}: " + ", ".join(labels), peers, labels)
        profiles.setdefault(name, []).append(row)
    for side in SIDES:
        witnesses[side]["stock"]["runningEvaluationWire"] = _exchange(
            peers[side]["running-evaluation"],
        )
    return {"profiles": profiles, "witness": witnesses}


async def _observe_pair(prepared, work, output, inputs, program, controlled):
    stock = output / "stock"
    stock.mkdir()
    source = Path(inputs["project"]).with_name("Program.cs")
    shutil.copyfile(source, stock / "fixture-source.cs")
    marker = _source_marker(source)
    save(stock / "identity.json", {**inputs, "stockSha256": inputs["origin"]["stockAdapter"]["sha256"],
         "fixtureSha256": sha256(program), "pdbSha256": sha256(program.with_suffix(".pdb")),
         "sourceSha256": sha256(source), "sourceMarker": marker})
    entries = (prepared.candidate, prepared.reference.executable)
    for side, entry in zip(SIDES, entries, strict=True):
        directory = work / "stock" / side
        directory.mkdir(parents=True)
        environment = private_env(directory, inputs["platform"], Path(inputs["buildSdk"]), entry,
                                  side == "candidate")
        await observe(side, entry, prepared.adapter, environment, directory, stock / side,
                      program, source, marker)
    buffer = output / "buffer"
    buffer.mkdir()
    (work / "buffer").mkdir()
    await capture_buffer(work / "buffer", inputs, buffer, adapter=controlled)


def capture(prepared: PreparedDebuggerPair, checkout: Path, *, controlled_adapter: Path) -> dict:
    """Observe the hosted value fixture on the prepared installs and their designated adapters."""
    origin = prepared.origin
    platform = _pair_platform(origin)
    require(str(prepared.candidate) == origin["candidateEntry"]
            and sha256(prepared.candidate) == origin["hostSha256"]
            and str(prepared.reference.executable) == origin["referenceEntry"]
            and prepared.reference.entry_digest() == origin["referenceEntrySha256"]
            and origin["wheelSha256"] == DIGEST
            and origin["stockAdapter"] == {"path": str(prepared.adapter),
                                           "sha256": sha256(prepared.adapter)},
            "Value inputs differ from the prepared installed pair")
    controlled = controlled_adapter.resolve(strict=True)
    require(controlled.is_relative_to(prepared.scratch), "Expected the owned lifecycle adapter")
    controlled_identity = {"path": str(controlled), "sha256": sha256(controlled)}
    sdk = pair.dotnet_host()
    require(sdk is not None, "Value capture needs the hosted .NET SDK")

    work = prepared.scratch / "values"
    fixture = work / "fixture"
    fixture.mkdir(parents=True)
    project = fixture / f"{FIXTURE}.csproj"
    for path in (project, project.with_name("Program.cs")):
        shutil.copyfile(checkout / "tests" / "fixtures" / FIXTURE / path.name, path)
    pair.command([str(sdk), "build", str(project), "-c", "Debug", "--disable-build-servers"],
                 fixture, 120)
    program = fixture / "bin/Debug/net8.0" / f"{FIXTURE}.dll"
    require(all(path.is_file() for path in (program, program.with_suffix(".pdb"),
                                           program.with_suffix(".runtimeconfig.json"))),
            "The owned value fixture did not produce a runnable symbol-bearing assembly")
    output = prepared.evidence / "values"
    output.mkdir()
    inputs = {"origin": origin, "platform": platform, "host": str(prepared.candidate),
              "reference": str(prepared.reference.executable), "buildSdk": str(sdk),
              "project": str(project), "controlledAdapter": controlled_identity}
    save(output / "inputs.json", inputs)
    asyncio.run(_observe_pair(prepared, work, output, inputs, program, controlled))
    return replay(output, origin=origin, controlled_adapter=controlled_identity)


def assemble(output, *, store, run, attempt, job):
    inputs = load(output / "inputs.json")
    header = {"card": CARD, **{k: inputs[k] for k in ("sourceSha", "platform", "packageSha256")}}
    require(inputs["wheelSha256"] == DIGEST and all(re.fullmatch(r"[0-9a-f]{64}", inputs[k])
            for k in ("packageSha256", "hostSha256", "serverSha256")), "Unexpected installed input identity")
    peers, witnesses = _paired_witness(output, inputs)

    def retain(path, value):
        dest = output / path
        if store:
            save(dest, value)
        else:
            require(load(dest) == value, f"Archived row differs from original evidence: {path}")

    if store:
        (output / "traces").mkdir()

    def emit(key, labels, *, case=False):
        details = f"{inputs['platform']}: " + ", ".join(labels)
        if key == "AC-040-1":
            details += "; stock wheel outcome is retained separately from the successful explicit fixture evaluation"
        if key == "AC-040-2":
            details += "; artificial fixture tokens only, no real process memory or reference discovery"
        source = "traces/" + key.replace(":", "-").replace("/", "-") + ".json"
        record = _record(key, details, peers, labels)
        if case:
            record["actual"]["ownedWitness"] = witnesses["candidate"]
            record["reference"]["ownedWitness"] = witnesses["reference"]
        retain(source, {**header, "records": [record]})
        return {"id": key, "observed": details, "source": source, "status": "PRODUCT_WORKS"}

    profiles = [emit(key, labels) for _, key, labels in _profile_anchors(peers)]
    retain("profiles.json", {**header, "rows": profiles})
    names = ("read_memory", "write_memory", "disassemble")
    cases = [emit("AC-040-1", (*(label for key, group in ANCHORS.items() if key not in names for label in group),
                               "frames", "continue-to-running", "changed-output", "running-evaluation", "explicit-frame-stack",
                               "run-explicit-frame", "close-session"), case=True),
             emit("AC-040-2", (*(label for key in names for label in ANCHORS[key]), "move-to-new-buffer-epoch", "controlled-stop"), case=True)]
    receipt = {**header, "coverage": {"tools": list(ANCHORS), "prompts": [], "resources": []}, "ownedCleanup": True,
               "runId": run, "attempt": attempt, "jobId": job, "hostSha256": inputs["hostSha256"],
               "artifact": f"{CARD}-{inputs['platform']}-{run}-{attempt}", "cases": cases}
    retain("qualification.json", receipt)
    return receipt


def main():
    mode, platform, raw_job = sys.argv[1:]
    require(mode in ("capture", "receipt"), "Unknown receipt operation")
    output = admit(platform) / "evidence"
    inputs = load(output / "inputs.json")
    job = int(raw_job)
    require(job > 0 and inputs["sourceSha"] == os.environ["GITHUB_SHA"] and inputs["platform"] == platform
            and all(sha256(Path(inputs[key])) == inputs[key + "Sha256"] for key in ("host", "package", "server"))
            and archive_member(Path(inputs["package"]), "NetCoreDbg.Mcp.Stateless.dll") == inputs["serverSha256"], "Installed bytes do not match hosted evidence")
    result = assemble(output, store=mode == "capture", run=int(os.environ["GITHUB_RUN_ID"]), attempt=int(os.environ["GITHUB_RUN_ATTEMPT"]), job=job)
    if mode == "receipt":
        digest = os.environ.get("VALUE_ARCHIVE_DIGEST", "").removeprefix("sha256:")
        require(re.fullmatch(r"[0-9a-f]{64}", digest) is not None, "Missing uploaded archive digest")
        print("NATIVE_REPLACEMENT_EVIDENCE " + json.dumps({**result, "archiveSha256": digest}, separators=(",", ":")))


if __name__ == "__main__":
    main()
