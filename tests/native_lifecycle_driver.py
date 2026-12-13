"""Drive the NCD-037 launch/stop observer as a two-platform hosted diagnostic.

This is the only entry point that runs :mod:`tests.native_lifecycle_launch` against
both installed peers on one hosted runner. It admits the run, builds the candidate
self-contained and packages it, extracts that package into a private install, fetches
the hash-pinned stock adapter, installs the frozen reference wheel through
:mod:`tests.installed_python_reference`, and builds the repository ``NativePauseApp``
fixture exactly once. Then it gives each peer its own fresh project root and evidence
directory and calls the observer module CLI: the native stateless host after
``-- --legacy-compat``, the released Python CLI without native host flags. No modern
protocol slice is observed here.

What this module is for: a deliberate diagnostic that records what each installed peer
does from cold idle through one owned launch, both restart modes and terminal stop,
with negative startup controls, on Windows x64 and Linux x64. It is not card acceptance. A side that never produces an observation
leaves its own gap archive, and the run as a whole stays ``NOT_QUALIFIED`` with no
receipt: this module never prints or writes a ``PRODUCT_WORKS`` label. The compound
journey collects each installed scope from the same package and wheel, one fresh
observer per scope and peer, with the controlled stdin EOF scope last.

    python -m tests.native_lifecycle_driver --platform linux-x64 \\
        --source-sha <checkout sha> --run-id <id> --attempt <n>
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import zipfile
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from . import native_installed_pair as pair
from . import native_lifecycle_observations as observations_module
from . import native_lifecycle_shim_alternate as alternate_shim
from .installed_python_reference import (
    DIGEST,
    RELEASE,
    WHEEL,
    fetch_wheel,
    install_reference,
    release_dependencies,
)
from .installed_reference_consumer import require
from .native_debugger_platforms import ADDITIONAL, linux_attach_retry, replay_platform
from .native_lifecycle_launch import (
    ATTACH_CASE_MEMORY,
    ATTACH_METRIC,
    ATTACH_RETRY_WITNESS,
    JOURNEYS,
    LAUNCH_OPTIONS,
    MUX_OTHER,
    MUX_OWNER,
    SHIM_ALTERNATE,
    data_of,
    mux_mutations,
    mux_reply,
    refusal_of,
    require_mux_refusal,
    state_event,
)

CARD = "NCD-037"
LABEL = "037-lifecycle"
ATTACH_METRIC_CARD = "NCD-044"
ATTACH_METRIC_LABEL = "044-metric"
SLICE = (
    "cold idle and profile refusals, then one owned console launched with entry stop, "
    "resumed and observed for freshness and activity, restarted without and with rebuild, "
    "and stopped before the failed-prebuild control and natural EOF, through each installed peer"
)
OBSERVER = "tests.native_lifecycle_launch"
COMPOUND = "compound"
STEALTH = "stealth"
WPF_FIXTURE = "tests/fixtures/ProviderAttachFixture/ProviderAttachFixture.csproj"
COMPOUND_SCOPES = (
    ("full", "stock"),
    (LAUNCH_OPTIONS, "stock"),
    ("attach", "stock"),
    ("mux", "stock"),
    ("owner-tools", "stock"),
    ("cleanup", "stock"),
    ("startup-failure", "controlled"),
    (SHIM_ALTERNATE, "stock"),
    ("stop-overlap", "controlled"),
)
WITNESS_DIRS = {"attach": "attach-oracle", ATTACH_METRIC: "attach-oracle", ATTACH_CASE_MEMORY: "attach-oracle",
                "stop-overlap": "overlap-decoy", "owner-tools": "hygiene-oracle"}
CONTROLLED_ADAPTER = "host/NetCoreDbg.Mcp.Stateless.Tests/Fixtures/ControlledDapAdapter/ControlledDapAdapter.csproj"
PLATFORMS = ("windows-x64", "linux-x64")
FIXTURE = "tests/fixtures/NativePauseApp"
FIXTURE_SOURCES = ("Program.cs", "NativePauseApp.csproj")
ASSEMBLY = "NativePauseApp.dll"
DOTNET_TARGET = "Debug/net8.0"

# label -> (observer peer name, peer arguments after the double dash)
SIDES = (
    ("candidate", "native", ["--legacy-compat"]),
    ("reference", "python", []),
)
# The observer's own journey budget is below this, so a hung side is the observer's
# timeout and not this runner's.
OBSERVER_TIMEOUT = 2700
BUILD_TIMEOUT = 1800

LIMITS = (
    "The full scope reuses one owned launch configuration for both restarts. The profile "
    "refusals and the deliberately failing prebuild do not establish DAP startup rollback. "
    "This is a diagnostic and issues no qualification receipt.",
    "A side that fails keeps its own raw frames, streams and identity and does not borrow "
    "the other side's outcome. A run with one missing consumer reports the gap and ends "
    "NOT_QUALIFIED instead of a passing outcome.",
    "Both peers are driven over the implicit snake_case route the observer is written "
    "against. The native host is additionally started with --legacy-compat; no modern "
    "protocol slice is exercised here.",
    "The debuggee is the repository NativePauseApp fixture, built once in this run's "
    "scratch. It proves launch and restart observation against one owned ordinary console "
    "program, not against a GUI, an attached target or a foreign process.",
    "The stock adapter is the pinned 3.2.0-1092 release, verified by archive digest before "
    "extraction. Each peer receives it through NETCOREDBG_PATH in a private environment it "
    "does not share with the other side.",
    "Restart coverage is bounded to the two restart routes: the process identity, cwd, argv "
    "and saved environment are proven per side, and a rebuild is proven by a public build "
    "result from that restart plus changed assembly bytes. A peer that reports neither is "
    "recorded as a gap for that side, never filled in from the other side.",
    "The restart provenance is the side's own observation.json: its starts travel with it "
    "even when a later stage fails, so a partial run keeps the launches it proved instead "
    "of only the error text.",
    "The launch-compatibility verdict is read on an idle session before that side starts "
    "anything, so it describes the assembly the launch will run and reports no mutation. "
    "Freshness and the bounded activity window run on the first launch the run already "
    "made, not on an extra start, and the same two tools run again after the terminal stop. "
    "The only deliberate mismatch compares a harmless label with that same "
    "owned target; no other process is addressed.",
    "Activity is judged by new fixture output in the window, not by a nonzero counter: the "
    "output buffer is read before and after, and at least one new heartbeat line must have "
    "arrived. The window's start state and debuggee PID must both be this run's own.",
    "The staged rebuild runs the peer's own build inside the pinned project with a private "
    "environment: an owned home, APPDATA/LOCALAPPDATA inside it, and a private NuGet "
    "package store and cache. ProgramW6432 is the one machine location an ordinary Windows "
    "SDK restore needs besides that redirected APPDATA; both were measured by removing them "
    "from a working environment until restore failed. No operator profile or store is read.",
)


# ── the two installed peers ──────────────────────────────────────────────


def compound_scopes(platform: str) -> tuple[tuple[str, str], ...]:
    return tuple((scope, role) for scope, role in COMPOUND_SCOPES
                 if scope != SHIM_ALTERNATE or platform == alternate_shim.PLATFORM)


def plans(entries: dict[str, Path], work: Path, journey: str = "full", *,
          shim_inputs: tuple[Path, Path] | None = None) -> dict[str, dict]:
    """One plan per installed peer, each with its own fresh root and output directory."""
    require(
        set(entries) == {label for label, _, _ in SIDES},
        f"both installed peers are required, not {sorted(entries)}",
    )
    return {
        label: {
            "peer": peer,
            "arguments": list(arguments),
            "journey": journey,
            "entry": entries[label],
            "root": work / "run" / label / "root",
            "output": work / "run" / label / "output",
            **({"shimInputs": shim_inputs} if shim_inputs is not None else {}),
        }
        for label, peer, arguments in SIDES
    }


def observer_command(
    plan: dict, platform_key: str, adapter: Path, program: Path, source_sha: str
) -> list[str]:
    argv = [
        sys.executable,
        "-m",
        OBSERVER,
        "--peer",
        plan["peer"],
        "--platform",
        platform_key,
        "--entry",
        str(plan["entry"]),
        "--debugger",
        str(adapter),
        "--program",
        str(program),
        "--sha",
        source_sha,
        "--root",
        str(plan["root"]),
        "--output",
        str(plan["output"]),
        "--journey",
        plan["journey"],
    ]
    if plan["journey"] == SHIM_ALTERNATE:
        argv += ["--shim-inputs", *(str(path) for path in plan["shimInputs"])]
    if plan["arguments"]:
        argv += ["--", *plan["arguments"]]
    return argv


def preserve(source: Path, target: Path) -> dict[str, str]:
    """Copy whatever a side left behind into the archive and hash it there."""
    target.mkdir(parents=True, exist_ok=True)
    kept = {}
    for path in sorted(source.rglob("*")):
        if not path.is_file():
            continue
        name = path.relative_to(source).as_posix()
        copied = target / name
        copied.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, copied)
        kept[name] = pair.sha256(copied)
    return kept


def failure_record(label: str, plan: dict, error: BaseException, identity: dict) -> dict:
    """A side that never started keeps the identity that would have been judged."""
    return {
        "label": label,
        "peer": plan["peer"],
        "entry": str(plan["entry"]),
        "arguments": list(plan["arguments"]),
        "identity": identity,
        "outcome": {
            "passed": False,
            "exitCode": None,
            "timedOut": False,
            "error": f"{type(error).__name__}: {error}",
        },
        "restarts": {"launches": 0, "restarts": [], "complete": False},
        "evidence": {},
        "observations": {
            "inspection": None,
            "entry": None,
            "resume": None,
            "running": None,
            "stopped": None,
        },
        "streams": {},
    }


def restart_evidence(observation: dict) -> dict:
    """The restarts a side actually proved, read from its own observation only."""
    stages = observation.get("stages")
    if not isinstance(stages, dict):
        stages = {}
    refusals = observation.get("refusals")
    if not isinstance(refusals, list):
        refusals = stages.get("refusals")
    restarts = observation.get("restarts")
    if not isinstance(restarts, list):
        restarts = stages.get("restarts")
    launches = observation.get("launches")
    if not isinstance(launches, list):
        launches = stages.get("launches")
    kept: list[dict] = []
    for restart in restarts if isinstance(restarts, list) else []:
        if not isinstance(restart, dict):
            continue
        build = restart.get("build")
        after = build.get("after") if isinstance(build, dict) else None
        artifact = restart.get("artifact")
        artifact = artifact if isinstance(artifact, dict) else {}
        before_bytes = artifact.get("before")
        after_bytes = artifact.get("after")
        kept.append(
            {
                "label": restart.get("label"),
                "rebuild": restart.get("rebuild"),
                "replacedPid": restart.get("replacedPid"),
                "replacedBirth": restart.get("replacedBirth"),
                "pid": restart.get("pid"),
                "birth": restart.get("birth"),
                "startedUnixMs": restart.get("startedUnixMs"),
                "buildReported": after.get("available") if isinstance(after, dict) else None,
                "buildProject": after.get("projectPath") if isinstance(after, dict) else None,
                "assemblyChanged": (
                    before_bytes["sha256"] != after_bytes["sha256"]
                    if all(isinstance(item, dict) and item.get("sha256") for item in (before_bytes, after_bytes))
                    else None
                ),
                "metadata": restart.get("metadata"),
            }
        )
    refused: list[dict] = []
    for refusal in refusals if isinstance(refusals, list) else []:
        if not isinstance(refusal, dict) or refusal.get("tool") != "restart_debug":
            continue
        refused.append(
            {
                "case": refusal.get("case"),
                "rebuild": refusal.get("rebuild"),
                "refusal": refusal.get("refusal"),
                "build": refusal.get("build"),
            }
        )
    return {
        "launches": len(launches) if isinstance(launches, list) else 0,
        "restarts": kept,
        "refusedRestarts": refused,
        "complete": bool(observation.get("complete", True)),
    }


def restart_coverage(evidence: dict | None) -> dict:
    """Which restart route one side proved, from that side's own recorded restart list."""
    restarts = (evidence or {}).get("restarts") or []
    routes = {"rebuild=false": False, "rebuild=true": False}
    for restart in restarts:
        if not isinstance(restart, dict):
            continue
        rebuild = restart.get("rebuild")
        current = (restart.get("pid"), restart.get("birth"))
        replaced = (restart.get("replacedPid"), restart.get("replacedBirth"))
        if type(rebuild) is not bool or None in current or None in replaced or current == replaced:
            continue
        if rebuild:
            proven = (
                restart.get("buildReported") is True
                and restart.get("assemblyChanged") is True
            )
        else:
            proven = restart.get("buildReported") is False and restart.get("assemblyChanged") is False
        routes[f"rebuild={'true' if rebuild else 'false'}"] = bool(proven)
    return routes


def observation_evidence(observation: dict) -> dict:
    """The three read-only observations a side made on its own already-launched fixture."""
    stages = observation.get("stages")
    if not isinstance(stages, dict):
        stages = {}

    def stage(name: str) -> Any:
        value = observation.get(name)
        if value is None:
            value = stages.get(name)
        return value

    inspection = stage("inspection")
    entry = stage("entry")
    resume = stage("resume")
    running = stage("observations")
    stopped = stage("stopped")
    return {
        "inspection": (
            {
                "verdict": inspection.get("verdict"),
                "program": inspection.get("program"),
                "compatible": inspection.get("compatible"),
                "mutationPerformed": inspection.get("mutationPerformed"),
                "targetRuntime": inspection.get("targetRuntime"),
                "activeDbgshim": inspection.get("activeDbgshim"),
                "cachedCandidate": inspection.get("cachedCandidate"),
                "warning": inspection.get("warning"),
            }
            if isinstance(inspection, dict)
            else None
        ),
        "entry": entry if isinstance(entry, dict) else None,
        "resume": resume if isinstance(resume, dict) else None,
        "running": (
            {
                "pid": running.get("pid"),
                "freshness": running.get("freshness"),
                "mismatchedFreshness": running.get("mismatchedFreshness"),
                "heartbeat": running.get("heartbeat"),
                "activity": (
                    {
                        key: (running.get("activity") or {}).get(key)
                        for key in (
                            "windowMs",
                            "elapsedMs",
                            "observedActivity",
                            "activitySignals",
                            "deltas",
                        )
                    }
                    if isinstance(running.get("activity"), dict)
                    else None
                ),
            }
            if isinstance(running, dict)
            else None
        ),
        "stopped": stopped if isinstance(stopped, dict) else None,
    }


def observation_coverage(evidence: dict | None) -> dict:
    """Which of the three observations one side actually proved, from its own record."""
    evidence = evidence or {}
    inspection = evidence.get("inspection") or {}
    entry = evidence.get("entry") or {}
    resume = evidence.get("resume") or {}
    entry_state = entry.get("state") or {}
    resume_state = resume.get("state") or {}
    resume_call = resume.get("call") or {}
    running = evidence.get("running") or {}
    stopped = evidence.get("stopped") or {}
    activity = running.get("activity") or {}
    freshness = running.get("freshness") or {}
    mismatch = running.get("mismatchedFreshness") or {}
    heartbeat = running.get("heartbeat") or {}
    stopped_freshness = stopped.get("freshness") or {}
    stopped_activity = stopped.get("activity") or {}
    stopped_state = stopped.get("state") or {}
    return {
        "inspection": bool(
            inspection.get("verdict")
            and inspection.get("mutationPerformed") is False
            and inspection.get("program")
        ),
        "entry": bool(
            entry_state.get("state") == "stopped"
            and entry_state.get("stopReason") == "entry"
            and entry_state.get("execState") == "stopped-at-breakpoint"
            and entry.get("pid")
            and entry_state.get("debuggeePid") == entry.get("pid")
            # Run 47140543404-1: the old native projection answered null here. A session
            # holding a live PID must report it alive; null is only for an unknown outcome.
            and entry_state.get("debuggeeAlive") is True
        ),
        "resumed": bool(
            resume_state.get("state") == "running"
            and resume_state.get("debuggeePid") == resume.get("pid")
            and resume_state.get("debuggeeAlive") is True
            and resume.get("pid") == entry.get("pid")
            # The resume's own reply must name the running program and carry no stale
            # thread from the stop it left; an unknown or stale answer is not coverage.
            and resume_call.get("state") == "running"
            and resume_call.get("timedOut") is True
        ),
        "freshness": bool(
            freshness.get("status") in {"PASS", "WARN"}
            and freshness.get("processId")
            and freshness.get("moduleNamed") is True
            and freshness.get("artifactPresent") is True
        ),
        "mismatch": bool(
            mismatch.get("status") == "FAIL"
            and mismatch.get("mismatches") == ["process_name_mismatch"]
        ),
        "activity": bool(
            activity.get("observedActivity") is True
            and activity.get("windowMs")
            and "outputEvents" in (activity.get("activitySignals") or [])
            and (heartbeat.get("new") or 0) > 0
        ),
        "stopped": bool(
            stopped_state.get("debuggeePid") is None
            and stopped_state.get("debuggeeAlive") is False
            and stopped_freshness.get("processId") is None
            and stopped_freshness.get("warnings") == ["process_id_unavailable"]
            and "RUNNING" in str(stopped_activity.get("refusal") or "").upper()
            and stopped_activity.get("state") == "idle"
        ),
    }


def validate_mux_archive(observation: dict, frames: list[dict], cleanup: dict) -> None:
    require(observation.get("journey") == "mux" and
            observation.get("eof") == {"exit_code": 0, "remaining": 0}, "missing mux completion")
    mux, eof = observation["mux"], cleanup["eof"]
    require(eof["exit_code"] == 0 and eof["escalated"] is False and eof["stdout_eof"] is True and
            eof["residual_stdout"] == "" and cleanup["remaining"] == [] and
            cleanup["stages"]["mux"] == mux, "missing clean mux EOF with the same proof")
    launch = mux["launch"]
    target = {key: launch["lifetime"][key] for key in ("pid", "birth")}
    mutations = mux_mutations(target["pid"])
    require([attempt["tool"] for attempt in mux["attempts"]] == [tool for tool, _ in mutations],
            "missing ordered mux mutations")
    stop = mux["ownerStop"]
    calls = [(launch, MUX_OWNER, "start_debug", launch["arguments"])]
    calls.extend((attempt, MUX_OTHER, tool, arguments)
                 for attempt, (tool, arguments) in zip(mux["attempts"], mutations, strict=True))
    calls.extend(((mux["ownerState"], MUX_OWNER, "get_debug_state", {}),
                  (stop, MUX_OWNER, "stop_debug", {})))
    ids = [record["requestId"] for record, *_ in calls]
    require(all(type(item) is int for item in ids) and ids == sorted(set(ids)),
            "mux proof does not name distinct ordered requests")
    bound = [(frame.get("direction"), frame.get("id")) for frame in frames
             if type(frame.get("id")) is int and frame["id"] in ids and
             (frame.get("direction") == "sent") == ("method" in frame)]
    require(bound == [(direction, request_id) for request_id in ids
                      for direction in ("sent", "received")], "mux exchanges are out of wire order")
    mutation_names = {"start_debug", "restart_debug", "attach_debug", "terminate_debug",
                      "cleanup_processes", "stop_debug"}
    effect_ids = [frame.get("id") for frame in frames if frame.get("direction") == "sent" and
                  frame.get("method") == "tools/call" and frame["params"]["name"] in mutation_names]
    require(effect_ids == [request_id for request_id in ids if request_id != ids[-2]],
            "unexpected lifecycle operation in mux capture")
    for record, session, tool, arguments in calls:
        result = mux_reply(frames, record["requestId"], tool, arguments, session)
        require(result == (record["isError"], record["body"]), f"{tool} proof differs from its MCP reply")
        if session == MUX_OTHER:
            require(record["refusal"] == require_mux_refusal(tool, result[1], MUX_OWNER) and
                    record["before"] == record["after"] == target,
                    f"{tool} did not preserve the owned lifetime")
        else:
            require(refusal_of(*result) is None, f"{tool} refused the mux owner")
    state = mux["ownerState"]["body"]
    require(state_event(state) == "running" and data_of(state).get("debuggeePid") == target["pid"],
            "mux owner did not see the original PID running")
    require(data_of(stop["body"]).get("success") is True and stop["before"] == target and
            stop["targetExitedBeforeEof"] is True and stop["exitedIdentity"] == target,
            "mux stop did not retire the original lifetime before EOF")


def observe_side(
    label: str,
    plan: dict,
    *,
    platform_key: str,
    adapter: Path,
    program: Path,
    source_sha: str,
    identity: dict,
    checkout: Path,
    logs: Path,
    archive: Path,
) -> dict:
    """Run the observer CLI once for one installed peer and keep what it left."""
    root, output = plan["root"], plan["output"]
    for directory in (root, output):
        require(not directory.exists(), f"the {label} directory already exists: {directory}")
        directory.mkdir(parents=True)
        require(not any(directory.iterdir()), f"the {label} directory is not fresh: {directory}")

    argv = observer_command(plan, platform_key, adapter, program, source_sha)
    stdout = logs / f"{label}.stdout"
    stderr = logs / f"{label}.stderr"
    timed_out = False
    failure = None
    code: int | None = None
    with ExitStack() as stack, stdout.open("wb") as out, stderr.open("wb") as diagnostics:
        if platform_key in ADDITIONAL and plan["journey"] == "attach":
            directory = stack.enter_context(TemporaryDirectory(prefix="n47-", dir="/tmp"))
            argv[3:3] = ["--attach-temp", str(Path(directory).resolve(strict=True))]
        try:
            completed = subprocess.run(
                argv,
                cwd=checkout,
                stdout=out,
                stderr=diagnostics,
                timeout=OBSERVER_TIMEOUT,
                check=False,
            )
            code = completed.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
        except OSError as error:
            failure = f"{type(error).__name__}: {error}"

    evidence = preserve(output, archive / "raw" / label)
    observation = output / "observation.json"
    if timed_out:
        failure = f"the observer did not finish within {OBSERVER_TIMEOUT}s"
    elif code != 0 and failure is None:
        failure = f"the observer exited with {code}"
    elif not observation.is_file() and failure is None:
        failure = "the observer exited without an observation"
    proven = {"launches": 0, "restarts": [], "complete": False}
    observations = {
        "inspection": None,
        "running": None,
        "stopped": None,
    }
    attached = None
    overlap = None
    cleanup = None
    owned_lifecycle = None
    mux = None
    parsed = None
    if observation.is_file():
        try:
            parsed = json.loads(observation.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            # A side whose observation is unreadable keeps its gap, never a borrowed pass.
            parsed = None
        if isinstance(parsed, dict):
            proven = restart_evidence(parsed)
            observations = observation_evidence(parsed)
            stages = parsed.get("stages") or {}
            attached = parsed.get("attach", stages.get("attach"))
            overlap = parsed.get("stopOverlap", stages.get("stopOverlap"))
            cleanup = parsed.get("cleanup", stages.get("cleanup"))
            mux = parsed.get("mux", stages.get("mux"))
            if plan.get("journey") == "full":
                owned_lifecycle = {key: parsed.get(key, stages.get(key)) for key in
                                   ("cold", "refusals", "restartEntries", "terminalStop", "failedStartup")}
    if plan.get("journey") == "mux":
        try:
            raw = archive / "raw" / label
            captured = json.loads((raw / "cleanup.json").read_text(encoding="utf-8"))
            if mux is None:
                mux = captured["stages"].get("mux")
            if failure is None:
                frames = json.loads((raw / "frames.json").read_text(encoding="utf-8"))
                require(isinstance(parsed, dict), "missing mux observation")
                validate_mux_archive(parsed, frames, captured)
        except (ValueError, OSError, KeyError, TypeError, AttributeError) as exc:
            if failure is None:
                failure = f"the observer did not leave a complete mux capture: {exc}"
    return {
        "label": label,
        "peer": plan["peer"],
        "entry": str(plan["entry"]),
        "entrySha256": pair.sha256(plan["entry"]) if plan["entry"].is_file() else None,
        "install": str(plan["entry"].parent),
        "arguments": list(plan["arguments"]),
        "command": argv,
        "identity": identity,
        "outcome": {
            "passed": failure is None,
            "exitCode": code,
            "timedOut": timed_out,
            "error": failure,
        },
        "restarts": proven,
        "observations": observations,
        "attach": attached,
        "stopOverlap": overlap,
        "cleanup": cleanup,
        "ownedLifecycle": owned_lifecycle,
        "mux": mux,
        "evidence": evidence,
        "streams": {
            "stdout": pair.tail_text(stdout),
            "stderr": pair.tail_text(stderr),
        },
    }


def run_sides(plans_by_label: dict[str, dict], **kwargs) -> dict[str, dict]:
    """Observe every installed peer; one side failing never skips the other."""
    records = {}
    for label, plan in plans_by_label.items():
        try:
            records[label] = observe_side(label, plan, **kwargs)
        except BaseException as error:  # noqa: BLE001 - kept in this side's own record
            records[label] = failure_record(label, plan, error, kwargs["identity"])
    return records


def clean_eof(eof: Any) -> bool:
    return (isinstance(eof, dict) and type(eof.get("exit_code")) is int and eof["exit_code"] == 0 and
            eof.get("escalated") is False and eof.get("stdout_eof") is True and
            isinstance(eof.get("residual_stdout"), str) and not eof["residual_stdout"].strip())


def retain_compound_capture(scope: str, plan: dict, archive: Path, record: dict) -> None:
    record["journey"] = scope
    raw = archive / "raw" / record["label"]
    capture: dict = {"peerIdentity": None, "eof": None}
    record["capture"] = capture
    try:
        for stream in ("stdout", "stderr"):
            path = archive / "logs" / f"{record['label']}.{stream}"
            if path.is_file():
                capture[f"{stream}Sha256"] = pair.sha256(path)
        witness = WITNESS_DIRS.get(scope)
        if witness is not None:
            for name, digest in preserve(plan["root"] / witness, raw / "witnesses" / witness).items():
                record["evidence"][f"witnesses/{witness}/{name}"] = digest

        cleanup = json.loads((raw / "cleanup.json").read_text(encoding="utf-8"))
        capture["eof"] = cleanup.get("eof")
        anchor = cleanup["peerIdentity"]
        require(anchor["role"] == "peer" and anchor in cleanup["observedProcesses"],
                "the EOF capture does not contain the observer's original peer")
        require(type(anchor["pid"]) is int and anchor["pid"] > 0 and
                type(anchor["birth"]) in (int, float) and anchor["birth"] > 0,
                "the EOF capture lacks the peer PID and birth")
        capture["peerIdentity"] = {key: anchor[key] for key in ("pid", "birth")}
        capture["observerIdentity"] = anchor["parent"]
        if not record["outcome"]["passed"]:
            return
        hash_key = "hostSha256" if record["label"] == "candidate" else "referenceEntrySha256"
        require(Path(anchor["image"]) == plan["entry"].resolve(strict=True) and
                record["entrySha256"] == record["identity"][hash_key],
                "the exiting peer did not use the shared installed entry")
        observed = json.loads((raw / "observation.json").read_text(encoding="utf-8"))
        frames = json.loads((raw / "frames.json").read_text(encoding="utf-8"))
        require(isinstance(frames, list) and bool(frames), "no MCP frames were captured")
        require(all(f"{stream}Sha256" in capture for stream in ("stdout", "stderr")),
                "the observer streams were not captured")
        require(observed.get("journey") == scope and observed.get("peer") == plan["peer"] and
                observed.get("platform") == record["identity"]["platform"] and
                observed.get("eof") == {"exit_code": 0, "remaining": 0},
                "no completed observation for the attempted scope and peer")
        require(cleanup["failure"] is None and cleanup["remaining"] == [] and clean_eof(capture["eof"]),
                "no clean peer EOF without escalation or surviving owned processes")
        if scope == LAUNCH_OPTIONS:
            options = observed["launchOptions"]
            require(options == cleanup["stages"]["launchOptions"] and bool(options["stop"]),
                    "The owned Release-profile observation is incomplete")
        elif scope == SHIM_ALTERNATE:
            selection = observed["shimSelection"]
            identity = record["identity"]
            require(selection == cleanup["stages"]["shimSelection"] and
                    selection["adapter"]["sha256"] == identity["stockAdapterSha256"] and
                    selection["module"]["sha256"] == identity["alternateShim"]["memberSha256"] and
                    selection["stock"]["archiveSha256"] == identity["alternateShim"]["stockArchiveSha256"] and
                    selection["stockAfterStop"] == selection["stockAfterEof"] and
                    selection["teardown"] == {"exitCode": 0, "remainingOwned": [], "retainedStagePaths": []},
                    "the alternate loader, untouched stock, stop or EOF provenance is incomplete")
        elif scope == "full":
            require(all(record["ownedLifecycle"].values()) and
                    all(restart_coverage(record["restarts"]).values()) and
                    all(observation_coverage(record["observations"]).values()),
                    "owned launch, observations, both restarts and stop were not all captured")
        elif scope in ("attach", ATTACH_METRIC, ATTACH_CASE_MEMORY):
            require(observed["attach"]["route"] == "attached" and
                    observed["attach"]["targetExit"] == {"code": 0, "forcedByObserver": False} and
                    all(f"witnesses/{witness}/sample-{number}.json" in record["evidence"]
                        for number in (1, 2, 3)), "the passive attach witnesses are incomplete")
            if scope == ATTACH_CASE_MEMORY:
                require(f"witnesses/{witness}/allocated-memory.json" in record["evidence"] and
                        observed["attach"]["caseMemory"] == cleanup["stages"]["attach"]["caseMemory"],
                        "The original allocation and threshold evidence were not retained")
            if scope == "attach" and record["label"] == "candidate" and linux_attach_retry(record["identity"]["platform"]):
                require(all(f"witnesses/{witness}/{name}" in record["evidence"]
                            for name in ("sample-4.json", ATTACH_RETRY_WITNESS)),
                        "the retained attach retry witnesses are incomplete")
        elif scope == "owner-tools":
            owner_tools = observed["ownerTools"]
            require(owner_tools["targetExitedBeforeEof"] is True and
                    (owner_tools["terminationDisposition"] == "terminal-reply" or
                     (record["label"] == "reference" and owner_tools["terminationDisposition"] == "released-stale-error-after-exit")),
                    "owner termination outcome was not independently captured before EOF")
        elif scope == "cleanup":
            attempts = observed["cleanup"]["attempts"]
            require(len(attempts) == 2 and all(state_event(attempt["state"]) == "idle" and
                    attempt["remainingCleanupScope"] == [] for attempt in attempts),
                    "the owned cleanup and its idle repeat were not both captured")
        elif scope == "startup-failure":
            startup = observed["startupFailure"]
            require(startup["peer"] == anchor and type(startup["dapRefusalSequence"]) is int and
                    bool(startup["startupError"]) and "startup-failure-dap.jsonl" in record["evidence"],
                    "the retained post-adapter startup refusal or its owned peer is missing")
        elif scope == "stop-overlap":
            overlap = observed["stopOverlap"]
            require(overlap["writerClosedBeforeRelease"] is True and overlap["ownedTerminated"] is True and
                    overlap["decoyExit"] == {"exitCode": 0, "forced": False} and
                    "controlled-dap.jsonl" in record["evidence"] and
                    all(f"witnesses/{witness}/sample-{number}.json" in record["evidence"] for number in (1, 2)),
                    "the controlled stop, EOF and decoy witnesses are incomplete")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        if record["outcome"]["passed"]:
            record["outcome"].update(passed=False, error=f"incomplete {scope} capture: {error}")


def summarize_compound(identity: dict, scopes: dict[str, dict[str, dict]],
                       stealth: dict | None = None, *, console_only: bool = False) -> dict:
    labels = {label for label, _, _ in SIDES}
    expected = dict(compound_scopes(identity["platform"]))
    entries = {"candidate": identity["hostSha256"], "reference": identity["referenceEntrySha256"]}
    seen_peers = set()
    result = {}
    complete = identity["journey"] == COMPOUND and set(scopes) == set(expected)
    if identity["platform"] == "windows-x64" and not console_only:
        complete = complete and stealth is not None and stealth["complete"] is True
    for scope, role in expected.items():
        records = scopes.get(scope, {})
        complete = complete and set(records) == labels
        sides = {}
        for label, record in records.items():
            capture = record.get("capture", {})
            peer = capture.get("peerIdentity")
            lifetime = (peer["pid"], peer["birth"]) if peer else None
            outcome = dict(record["outcome"])
            if outcome["passed"]:
                if label not in entries or record["identity"] != identity or record.get("entrySha256") != entries[label]:
                    outcome.update(passed=False, error="the scope does not match the common install identity")
                elif not clean_eof(capture.get("eof")):
                    outcome.update(passed=False, error="the scope has no clean peer EOF")
                elif lifetime is None or lifetime in seen_peers:
                    outcome.update(passed=False, error="the scope has no distinct peer lifetime for EOF")
            if lifetime is not None:
                seen_peers.add(lifetime)
            complete = complete and outcome["passed"]
            sides[label] = {**outcome, "capture": capture, "record": f"scopes/{scope}/sides/{label}.json"}
        result[scope] = {"adapter": role, "sides": sides}
    return {
        "card": identity["card"],
        "journey": COMPOUND,
        "diagnostic": True,
        "complete": complete,
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "scopeOrder": list(expected),
        "identity": identity,
        "scopes": result,
        **({"stealth": stealth} if stealth is not None else {}),
    }


# ── owned fixture, built once ────────────────────────────────────────────


def build_fixture(checkout: Path, work: Path) -> tuple[Path, dict[str, str]]:
    """Copy the repository fixture into this run's scratch and build it once."""
    fixture = checkout / FIXTURE
    work.mkdir(parents=True)
    sources = {}
    for name in FIXTURE_SOURCES:
        data = (fixture / name).read_bytes()
        (work / name).write_bytes(data)
        sources[name] = hashlib.sha256(data).hexdigest()
    pair.command(
        [
            "dotnet",
            "build",
            str(work / "NativePauseApp.csproj"),
            "-c",
            "Debug",
            "--disable-build-servers",
            "-nologo",
        ],
        work,
        BUILD_TIMEOUT,
    )
    program = work / "bin" / "Debug" / "net8.0" / ASSEMBLY
    require(program.is_file(), f"the owned fixture produced no {ASSEMBLY}")
    require(
        program.with_suffix(".runtimeconfig.json").is_file(),
        f"the owned fixture produced no {ASSEMBLY} runtime configuration",
    )
    return program, sources


def build_controlled_adapter(checkout: Path, work: Path, platform: str) -> Path:
    output = work / "controlled-adapter"
    pair.command(["dotnet", "publish", str(checkout / CONTROLLED_ADAPTER), "-c", "Release",
                  "--self-contained", "false", "--output", str(output),
                  "--artifacts-path", str(work / "controlled-build"), "--disable-build-servers", "-nologo"],
                 work, BUILD_TIMEOUT)
    executable = output / ("ControlledDapAdapter.exe" if platform == "windows-x64" else "ControlledDapAdapter")
    require(executable.is_file(), f"The controlled adapter produced no apphost: {executable}")
    return executable


# ── summaries: a diagnostic with no receipt ──────────────────────────────


def slice_description(hashes: dict) -> str:
    if hashes.get("journey") == LAUNCH_OPTIONS:
        return "one built and launched Release console, nullable defaults and bounded activity"
    if hashes.get("journey") == SHIM_ALTERNATE:
        return "one owned .NET 8 launch per peer with its alternate DbgShim loaded, then stop and EOF"
    if hashes.get("journey") == "mux":
        return "one mux-owned stock console per peer, three foreign mutations, and owner stop"
    if hashes.get("journey") == "cleanup":
        return "one owned console, force cleanup and an explicit idle cleanup"
    if hashes.get("journey") == "stop-overlap":
        return "controlled owned stop, explicit cancellation and writer EOF before disconnect release"
    if hashes.get("journey") == "owner-tools":
        return "idle scoped debugger hygiene, process observations and owned termination"
    if hashes.get("journey") == "attach":
        return "separately owned running console, public attach and passive stop"
    if hashes.get("journey") == ATTACH_METRIC:
        return "original Linux attach lifetime, before/after RSS, and refusal outside owned attach"
    if hashes.get("journey") == ATTACH_CASE_MEMORY:
        return "one case threshold on the independently observed RSS change of the original attached process"
    if hashes.get("journey") == "observations":
        return "one owned lifetime: compatibility, freshness, activity and stop"
    if hashes.get("journey") == "restart":
        return "one owned launch, two saved-project restart modes, and final stop"
    return SLICE


def summarize(stamp: dict, hashes: dict, records: dict[str, dict]) -> dict:
    complete = len(records) == len(SIDES) and all(
        record["outcome"]["passed"] for record in records.values()
    )
    return {
        "card": stamp["card"],
        "slice": slice_description(hashes),
        "diagnostic": True,
        "platform": stamp["platform"],
        "sourceSha": stamp["sourceSha"],
        "runnerImage": stamp["runnerImage"],
        "runId": stamp["runId"],
        "attempt": stamp["attempt"],
        "ownedChildren": stamp["ownedChildren"],
        "complete": complete,
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "receiptNote": (
            "This two-sided diagnostic archives what each installed peer did and "
            "issues no card acceptance receipt. A missing consumer or a "
            "failed side is a gap, never a pass."
        ),
        "sides": {
            label: {
                "peer": record["peer"],
                "passed": record["outcome"]["passed"],
                "exitCode": record["outcome"]["exitCode"],
                "timedOut": record["outcome"]["timedOut"],
                "error": record["outcome"]["error"],
                "launches": (record.get("restarts") or {}).get("launches", 0),
                "restartCovered": restart_coverage(record.get("restarts")),
                "restarts": (record.get("restarts") or {}).get("restarts", []),
                "refusedRestarts": (record.get("restarts") or {}).get("refusedRestarts", []),
                "observations": observation_coverage(record.get("observations")),
                "attach": record.get("attach"),
                **({"ownedLifecycle": record.get("ownedLifecycle")} if hashes.get("journey") == "full" else {}),
                **({"stopOverlap": record.get("stopOverlap")} if hashes.get("journey") == "stop-overlap" else {}),
                **({"cleanup": record.get("cleanup")} if hashes.get("journey") == "cleanup" else {}),
                **({"mux": record.get("mux")} if hashes.get("journey") == "mux" else {}),
            }
            for label, record in records.items()
        },
        "observations": {
            "tools": [
                observations_module.INSPECT,
                observations_module.STATE,
                observations_module.CONTINUE,
                observations_module.FRESHNESS,
                observations_module.ACTIVITY,
            ],
            "covered": {
                label: observation_coverage(record.get("observations"))
                for label, record in records.items()
            },
            "evidence": {
                label: record.get("observations") for label, record in records.items()
            },
            "note": (
                "The inspection verdict is read before that side starts anything. The one "
                "launch then stops at entry, which is the first real public stop this "
                "fixture can produce: the fixture prints nothing before its entry point, so "
                "the stopped PID is bound to this run's own process by an OS read of the "
                "descendants it spawned. That same lifetime is resumed through the ordinary "
                "continue tool and proves its facts nonce/argv/env and heartbeat. Freshness and "
                "the bounded activity window run on this first lifetime; in full, both saved "
                "restarts replace it before the terminal stop. The idle reads follow that stop. "
                "The only deliberate mismatch "
                "compares a harmless label with that same owned target. A side that did not "
                "reach a stage reports it as a gap for that side."
            ),
        },
        "restart": {
            "routes": ["rebuild=false", "rebuild=true"],
            "covered": {
                label: restart_coverage(record.get("restarts"))
                for label, record in records.items()
            },
            "refused": {
                label: (record.get("restarts") or {}).get("refusedRestarts", [])
                for label, record in records.items()
            },
            "note": (
                "A restart route counts as covered only where that side proved the replaced "
                "identity gone, a new identity, the saved launch and either the public build "
                "result or its absence for that restart. A refused restart is reported with "
                "the peer's own refusal text and the public build diagnostics read from that "
                "same attempt, never merged with the other side's."
            ),
        },
        "hashes": hashes,
        "protocol": "implicit route (2025-11-25); native host started with --legacy-compat",
        "limits": (["Two mux identities on each installed peer's ordinary MCP stream. "
                    "B only addresses A's stock fixture. An active-session attach reply is distinct "
                    "from an ownership refusal. No product receipt."]
                   if hashes.get("journey") == "mux" else
                   ["Attach and passive stop observations only. Require three managed samples from the original target, a terminal public reply and actual adapter exit before the target exits. Also check Linux endpoint-scratch cleanup. No product receipt."]
                   if hashes.get("journey") == "attach" else
                   ["Only scoped idle hygiene, read-only process status and termination of one owned console; no product receipt."]
                   if hashes.get("journey") == "owner-tools" else
                   ["Only successful cleanup and repetition on an idle peer are installed observations. The Windows controlled refusal/retry check is separate. No product receipt."]
                   if hashes.get("journey") == "cleanup" else
                   ["Uses the controlled adapter and its real descendant, not Samsung. Stop reply and observed custody are graded separately. No product receipt."]
                   if hashes.get("journey") == "stop-overlap" else
                   ["Only the saved owned console session is started, restarted without and with rebuilding, and stopped. No attach, broader launch, or product receipt."]
                   if hashes.get("journey") == "restart" else list(LIMITS)),
    }


def gap_summary(stamp: dict, hashes: dict, error: Exception) -> dict:
    """A run that stopped before observing still records what it reached and why."""
    return {
        "card": stamp["card"],
        "slice": slice_description(hashes),
        "diagnostic": True,
        "platform": stamp["platform"],
        "sourceSha": stamp["sourceSha"],
        "runnerImage": stamp["runnerImage"],
        "runId": stamp["runId"],
        "attempt": stamp["attempt"],
        **({"jobId": stamp["jobId"], "journey": COMPOUND} if hashes.get("journey") == COMPOUND else {}),
        "complete": False,
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "receiptNote": (
            "The diagnostic stopped before either peer was observed; this archive records "
            "the gap and issues no card acceptance receipt."
        ),
        "gap": {"error": f"{type(error).__name__}: {error}"},
        "hashes": hashes,
        "limits": list(LIMITS),
    }


# ── run ──────────────────────────────────────────────────────────────────


def load_adapter(role: str, checkout: Path, work: Path, platform: str, hashes: dict) -> Path:
    if role == "controlled":
        adapter = build_controlled_adapter(checkout, work, platform)
        hashes.update(controlledAdapter=adapter.name, controlledAdapterSha256=pair.sha256(adapter),
                      controlledAdapterAssemblySha256=pair.sha256(adapter.with_suffix(".dll")))
    else:
        adapter = pair.stock_adapter(platform, work)
        hashes.update(stockRelease=pair.STOCK_RELEASE, stockAdapter=adapter.name,
                      stockAdapterSha256=pair.sha256(adapter))
    return adapter


def alternate_inputs(work: Path, hashes: dict, *, stock_archive: Path | None = None) -> tuple[Path, Path]:
    archive, digest, _ = pair.STOCK[alternate_shim.PLATFORM]
    stock = stock_archive if stock_archive is not None else work / archive
    package = alternate_shim.fetch_alternate_package(work / "microsoft-dbgshim.nupkg")
    hashes["alternateShim"] = {
        "stockArchiveSha256": digest,
        "packageSha256": pair.sha256(package),
        "memberSha256": alternate_shim.verified_member_sha256(package),
    }
    return stock, package


def run_stealth(entries: dict[str, Path], debugger: Path, checkout: Path, work: Path,
                archive: Path, stamp: dict) -> dict:
    from .native_stealth_launch_runner import capture_pair, hosted_scratch
    from .native_window_discovery_runner import fixture_runtime

    raw = work.parent / "stealth-evidence"
    fixture = work / "wpf"
    released = work / "reference-bridge"
    released_source = work / "reference-bridge-source.zip"
    try:
        scratch = hosted_scratch(stamp["sourceSha"], work.parent)
        dotnet = shutil.which("dotnet")
        require(dotnet is not None, "The hosted witness requires the .NET 8 desktop runtime")
        pair.command(["git", "archive", "--format=zip", f"--output={released_source}", RELEASE, "bridge"],
                     checkout, BUILD_TIMEOUT)
        source = work / "reference-bridge-source"
        with zipfile.ZipFile(released_source) as export:
            export.extractall(source)
        for project, target, config in (
            (checkout / WPF_FIXTURE, fixture, "Debug"),
            (source / "bridge/FlaUIBridge.csproj", released, "Release"),
        ):
            pair.command([dotnet, "publish", str(project), "-c", config, "-o", str(target),
                          "--disable-build-servers", "-nologo"], checkout, BUILD_TIMEOUT)
        runtime = fixture_runtime(Path(dotnet).resolve(strict=True), work / "stealth-runtime")
        captures = asyncio.run(capture_pair(
            sha=stamp["sourceSha"], job_id=stamp["jobId"], scratch=scratch, output=raw,
            candidate=entries["candidate"], reference=entries["reference"],
            fixture=fixture / "ProviderAttachFixture.dll", debugger=debugger,
            reference_bridge=released / "FlaUIBridge.exe", runtime=runtime,
        ))
        return {"complete": True, "cases": list(captures), "source": "stealth"}
    except (OSError, ValueError, RuntimeError) as error:
        return {"complete": False, "error": f"{type(error).__name__}: {error}", "source": "stealth"}
    finally:
        if raw.is_dir():
            raw.rename(archive / "stealth")


def run_compound(
    entries: dict[str, Path], program: Path, checkout: Path, work: Path, archive: Path,
    stamp: dict, hashes: dict, *, staged_stock: tuple[Path, Path] | None = None, console_only: bool = False,
) -> dict:
    adapters = {}
    setup_errors = {}
    enabled = compound_scopes(stamp["platform"])
    for role in dict.fromkeys(role for _, role in enabled):
        try:
            if role == "stock" and staged_stock is not None:
                adapter, archive_path = staged_stock
                platform = stamp["platform"]
                if platform in ADDITIONAL:
                    from .native_install_runner import archive_member
                    from .native_posix_provision_choice import HOSTS, recorded_release

                    replay_platform(stamp)
                    _, release, asset, _ = HOSTS[platform]
                    recorded, = (item for item in recorded_release(release)["assets"] if item["name"] == asset)
                    digest = recorded["digest"].removeprefix("sha256:")
                    asset = f"{release}-{asset}"
                else:
                    asset, digest, _ = pair.STOCK[platform]
                    release = pair.STOCK_RELEASE
                require(archive_path.name == asset and pair.sha256(archive_path) == digest,
                        "The staged stock archive changed")
                adapter_digest = pair.sha256(adapter)
                require(stamp["stockAdapter"] == {"path": str(adapter), "sha256": adapter_digest},
                        "The staged stock adapter changed")
                if platform in ADDITIONAL:
                    member = adapter.relative_to(archive_path.parent / "stock").as_posix()
                    require(stamp["stockAsset"]["member"] == member
                            and stamp["stockAsset"]["memberSha256"] == adapter_digest == archive_member(archive_path, member),
                            "The staged adapter is not the pinned archive member")
                hashes.update(stockRelease=release, stockAdapter=adapter.name,
                              stockAdapterSha256=adapter_digest)
                adapters[role] = adapter
            else:
                adapters[role] = load_adapter(role, checkout, work, stamp["platform"], hashes)
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            setup_errors[role] = error
    shim_inputs = None
    if stamp["platform"] == alternate_shim.PLATFORM and "stock" in adapters:
        try:
            shim_inputs = alternate_inputs(work, hashes, stock_archive=staged_stock[1] if staged_stock else None)
        except (OSError, ValueError) as error:
            setup_errors[SHIM_ALTERNATE] = error
    identity = {**stamp, **hashes}
    pair.save(archive / "identity.json", identity)
    scopes = {}
    stealth = None
    for index, (scope, role) in enumerate(enabled):
        # Desktop cells use the already installed entries, before the final controlled EOF scope.
        if scope == "stop-overlap" and stamp["platform"] == "windows-x64" and not console_only:
            stealth = (run_stealth(entries, adapters["stock"], checkout, work, archive, stamp)
                       if "stock" in adapters else {"complete": False, "error": str(setup_errors["stock"])})
        scope_archive = archive / "scopes" / scope
        logs = scope_archive / "logs"
        logs.mkdir(parents=True)
        # Keep the private TMPDIR short for the Linux CLR diagnostic socket.
        planned = plans(entries, work.parent / str(index), scope,
                        shim_inputs=shim_inputs if scope == SHIM_ALTERNATE else None)
        error = setup_errors.get(scope) or setup_errors.get(role)
        if error is not None:
            records = {label: failure_record(label, plan, error, identity)
                       for label, plan in planned.items()}
        else:
            records = run_sides(
                planned, platform_key=stamp["platform"], adapter=adapters[role], program=program,
                source_sha=stamp["sourceSha"], identity=identity, checkout=checkout, logs=logs,
                archive=scope_archive,
            )
        for label, record in records.items():
            retain_compound_capture(scope, planned[label], scope_archive, record)
            try:
                pair.save(scope_archive / "sides" / f"{label}.json", record)
            except (OSError, ValueError) as error:
                record["capture"]["recordWriteError"] = str(error)
                if record["outcome"]["passed"]:
                    record["outcome"].update(passed=False, error=f"could not archive {scope}/{label}: {error}")
        scopes[scope] = records
    return summarize_compound(identity, scopes, stealth, console_only=console_only)


def run(args: argparse.Namespace, checkout: Path) -> dict:
    attach_metric = args.journey == ATTACH_METRIC
    case_memory = args.journey == ATTACH_CASE_MEMORY
    stamp = pair.admission(
        ATTACH_METRIC_CARD if attach_metric or case_memory else CARD,
        args.platform,
        checkout,
        args.source_sha,
        run_id=args.run_id,
        attempt=args.attempt,
        owned_children=len(SIDES),
    )
    if args.journey in (SHIM_ALTERNATE, STEALTH):
        require(args.platform == "windows-x64", f"{args.journey} is Windows x64 only")
    if attach_metric:
        require(args.platform == "linux-x64", "The attached memory witness runs only on Linux x64")
    if args.journey in (COMPOUND, STEALTH):
        require(os.environ.get("GITHUB_JOB") == "lifecycle" and os.environ.get("GITHUB_SHA") == args.source_sha,
                "the capture must run in the exact hosted lifecycle job")
        stamp["jobId"] = args.job_id
    if args.journey == COMPOUND:
        stamp["ownedChildren"] = len(compound_scopes(args.platform)) * len(SIDES)
    label = "044-case-memory" if case_memory else ATTACH_METRIC_LABEL if attach_metric else LABEL
    scratch = pair.owned_scratch(label, args.platform, args.run_id, args.attempt)
    archive = pair.owned_evidence(label, args.platform, args.run_id, args.attempt)
    require(not scratch.exists(), f"this run's scratch already exists: {scratch}")
    require(not archive.exists(), f"this run's archive already exists: {archive}")
    scratch.mkdir()
    try:
        return run_owned(args, checkout, stamp, scratch, archive)
    finally:
        shutil.rmtree(scratch)


def run_owned(
    args: argparse.Namespace, checkout: Path, stamp: dict, scratch: Path, archive: Path
) -> dict:
    work = scratch / "work"
    work.mkdir()
    archive.mkdir()
    logs = archive / "logs"
    logs.mkdir()
    hashes: dict = {"sourceSha": args.source_sha, "journey": args.journey}
    try:
        package = pair.build(args.platform, checkout, work)
        hashes["package"] = package.name
        hashes["packageSha256"] = pair.sha256(package)
        copied = archive / "packages" / package.name
        copied.parent.mkdir()
        shutil.copy(package, copied)
        host = pair.HOSTS[args.platform]
        require(pair.sha256(copied) == hashes["packageSha256"], "the archived package differs from the build")
        executable = pair.unpack(copied, work / "install", host)
        require(
            pair.sha256(executable) == pair.packaged_host_sha(copied, host),
            "the extracted host differs from the packaged bytes",
        )
        hashes.update(
            hostName=host,
            hostSha256=pair.sha256(executable),
            rid=pair.RIDS[args.platform],
        )
        wheel = fetch_wheel(work)
        requirements = release_dependencies(work)
        python, reference = install_reference(work / "reference", wheel, requirements)
        require(python.is_file(), "the reference environment has no interpreter")
        require(reference.is_file(), "the reference install produced no released server")
        hashes.update(
            wheelName=WHEEL,
            wheelSha256=pair.sha256(wheel),
            releaseCommit=RELEASE,
            referenceInterpreter=subprocess.check_output(
                [str(python), "-I", "-c", "import platform; print(platform.python_version())"],
                text=True,
                timeout=20,
            ).strip(),
        )
        require(hashes["wheelSha256"] == DIGEST, "the installed wheel is not the pinned release")
        entries = {"candidate": executable, "reference": reference}
        if args.journey in (COMPOUND, SHIM_ALTERNATE, STEALTH, "attach", ATTACH_METRIC, ATTACH_CASE_MEMORY):
            hashes["referenceEntrySha256"] = pair.sha256(reference)
        if args.journey == STEALTH:
            adapter = load_adapter("stock", checkout, work, args.platform, hashes)
            identity = {**stamp, **hashes}
            pair.save(archive / "identity.json", identity)
            summary = {**identity, **run_stealth(entries, adapter, checkout, work, archive, stamp),
                       "diagnostic": True, "productStatus": "NOT_QUALIFIED", "receipt": None}
            pair.save(archive / "summary.json", summary)
            return summary
        program, sources = build_fixture(checkout, work / "fixture")
        hashes.update(
            fixtureSources=sources,
            fixtureAssembly=ASSEMBLY,
            fixtureAssemblySha256=pair.sha256(program),
            fixtureTarget=DOTNET_TARGET,
        )
        if args.journey == COMPOUND:
            summary = run_compound(entries, program, checkout, work, archive, stamp, hashes)
            pair.save(archive / "summary.json", summary)
            return summary
        role = dict(COMPOUND_SCOPES).get(args.journey, "stock")
        adapter = load_adapter(role, checkout, work, args.platform, hashes)
        shim_inputs = alternate_inputs(work, hashes) if args.journey == SHIM_ALTERNATE else None
        identity = {**stamp, **hashes}
        pair.save(archive / "identity.json", identity)
        planned = plans(entries, work, args.journey, shim_inputs=shim_inputs)
        retain_capture = args.journey in (SHIM_ALTERNATE, "attach", ATTACH_METRIC, ATTACH_CASE_MEMORY)
        records = run_sides(
            planned,
            platform_key=args.platform,
            adapter=adapter,
            program=program,
            source_sha=args.source_sha,
            identity=identity if retain_capture else hashes,
            checkout=checkout,
            logs=logs,
            archive=archive,
        )
        for label, record in records.items():
            if retain_capture:
                retain_compound_capture(args.journey, planned[label], archive, record)
            pair.save(archive / "sides" / f"{label}.json", record)
        summary = summarize(stamp, hashes, records)
        pair.save(archive / "summary.json", summary)
        return summary
    except Exception as error:
        try:
            pair.save(archive / "summary.json", gap_summary(stamp, hashes, error))
        except (FileExistsError, ValueError):
            pass
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journey", choices=(*JOURNEYS, COMPOUND, STEALTH), default="full")
    parser.add_argument("--platform", choices=sorted(PLATFORMS), required=True)
    parser.add_argument("--source-sha", required=True)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    parser.add_argument("--job-id", type=int, help="numeric hosted lifecycle job ID")
    args = parser.parse_args()
    with_job = args.journey in (COMPOUND, STEALTH)
    if with_job and (args.job_id is None or args.job_id <= 0):
        parser.error(f"{args.journey} requires a positive --job-id")
    if not with_job and args.job_id is not None:
        parser.error("--job-id applies only to compound and stealth")
    checkout = Path(__file__).resolve().parent.parent
    summary = run(args, checkout)
    if args.journey == STEALTH:
        require(summary["complete"], summary.get("error", "incomplete WPF stealth evidence"))
        print("NCD-037 hosted stealth observation complete; NOT_QUALIFIED")
        return 0
    if args.journey == COMPOUND:
        archive = pair.owned_evidence(LABEL, args.platform, args.run_id, args.attempt)
        print(f"Archive: {archive}")
        missing = [f"{scope}/{label}" for scope, row in summary["scopes"].items()
                   for label, _, _ in SIDES if not row["sides"].get(label, {}).get("passed")]
        if args.platform == "windows-x64" and not summary["stealth"]["complete"]:
            missing.append("stealth")
        require(summary["complete"], f"incomplete compound lifecycle captures: {', '.join(missing)}")
        print("NCD-037 compound collection complete; NOT_QUALIFIED")
        return 0
    print(
        f"{summary['card']} INSTALLED DIAGNOSTIC "
        + json.dumps(
            {
                "platform": summary["platform"],
                "sourceSha": summary["sourceSha"],
                "runnerImage": summary["runnerImage"],
                "packageSha256": summary["hashes"]["packageSha256"],
                "hostSha256": summary["hashes"]["hostSha256"],
                "wheelSha256": summary["hashes"]["wheelSha256"],
                **{key: summary["hashes"][key] for key in ("stockAdapterSha256", "controlledAdapterSha256",
                                                             "controlledAdapterAssemblySha256") if key in summary["hashes"]},
                "complete": summary["complete"],
                "productStatus": summary["productStatus"],
                "receipt": summary["receipt"],
                "sides": summary["sides"],
            },
            separators=(",", ":"),
        )
    )
    label = ATTACH_METRIC_LABEL if args.journey == ATTACH_METRIC else LABEL
    print(f"Archive: {pair.owned_evidence(label, args.platform, args.run_id, args.attempt)}")
    missing = sorted(label for label, side in summary["sides"].items() if not side["passed"])
    require(
        summary["complete"] and not missing,
        f"this diagnostic has no complete two-sided outcome; failed sides: {missing}",
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
