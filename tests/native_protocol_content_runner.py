"""Run the installed prompt/resource content diagnostic once on one hosted runner.

This is the only entry point that drives :mod:`tests.native_protocol_content`
against two installed peers. It builds the candidate self-contained from this
checkout (the repository ``NativeBundle.proj`` on Windows, ``dotnet publish`` for
``linux-x64`` on Linux), installs the pinned released wheel into a fresh
environment with :func:`tests.installed_python_reference.install_reference`, hashes
and extracts the candidate package into a fresh install outside the checkout, then
launches each peer alone under private homes, with a verified stock adapter available and
no Python on the candidate's PATH. Only the installed peer processes this module starts
are observed and stopped.

The package, adapter, install and environment steps come from
:mod:`tests.native_installed_pair`, the setup the hosted native diagnostics share; this
module keeps its own card, archive layout and claim. The scratch label
``043-content`` and the archive label ``043`` are what the negotiation stage and the
workflow name, so they are pinned here rather than derived.

The archive is a diagnostic, not a receipt: a read-only content slice can report
its own gaps and still leave the product ``NOT_QUALIFIED``. This module never
prints or writes an ``NCD-043`` ``PRODUCT_WORKS`` receipt or label.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import tempfile
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import TypedDict

import psutil

from . import native_installed_pair as pair
from . import native_protocol_active as active_stage
from . import native_protocol_content as content
from . import native_protocol_encoding as encoding
from . import native_protocol_execution as execution
from . import native_protocol_mux as mux
from . import native_protocol_mux_active as mux_active
from . import native_protocol_mux_journey as mux_journey
from . import native_protocol_negotiation as negotiation
from . import native_protocol_prompt_console as prompt_console
from . import native_protocol_prompt_examples as prompt_examples
from . import native_protocol_prompt_exception as prompt_exception
from . import native_protocol_subscriptions as subscriptions
from .installed_python_reference import (
    DIGEST,
    RELEASE,
    WHEEL,
    fetch_wheel,
    install_reference,
    release_counts,
    release_dependencies,
)
from .installed_reference_consumer import PROTOCOL, require
from .native_expression_family import consumer_family

CARD = "NCD-043"
SCRATCH_LABEL = "043-content"
EVIDENCE_LABEL = "043"
SLICE = "read-only prompt and resource content (AC-043-2 component)"
FAMILIES = ("tools", "prompts", "resources", "resourceTemplates")
FIXTURE = b"public class ContentMarker {}\n"
SESSION_TIMEOUT = 300
EOF_TIMEOUT = 20
STREAM_LIMIT = 4 * 1024 * 1024
TAIL_BYTES = 4096
SIDES = ("reference", "candidate")
CONSOLE_QUALIFICATION = "console-qualification"
LIVE_MUX_SUMMARIES = {mux_active.JOURNEY: "muxActive", mux_active.STOP_JOURNEY: "muxOtherClientStop"}
# Full mode starts a separate peer for each of the content and live breakpoint
# captures, plus one peer per negotiation dialect and the mux process group.
CAPTURE_PROCESSES = 1
NEGOTIATION_DIALECTS = 2
PEER_PROCESSES_PER_SIDE = 2 * CAPTURE_PROCESSES + NEGOTIATION_DIALECTS
OWNED_CHILDREN = len(SIDES) * (PEER_PROCESSES_PER_SIDE + sum(mux.OWNED_PER_SIDE.values()))


# ── admission and owned scratch ──────────────────────────────────────────


def scratch_root(platform_key: str, run_id: int, attempt: int) -> Path:
    """The one scratch directory this run may create and remove."""
    return pair.owned_scratch(SCRATCH_LABEL, platform_key, run_id, attempt)


def evidence_root(platform_key: str, run_id: int, attempt: int) -> Path:
    """The archive this run writes; it outlives the scratch so it can be uploaded."""
    return pair.owned_evidence(EVIDENCE_LABEL, platform_key, run_id, attempt)


# ── one installed peer ───────────────────────────────────────────────────


async def capture(
    executable: Path,
    arguments: list[str],
    fixture: Path,
    workspace: Path,
    env: dict,
    stderr: Path,
    evidence: Path,
    active: dict | None = None,
    *,
    breakpoints_only: bool = False,
    prompt_examples_only: bool = False,
    prompt_exception_only: bool = False,
    prompt_snapshot_only: bool = False,
    prompt_function_only: bool = False,
    released_prompt: bool = False,
    prompt_stale_example: bool = False,
) -> dict:
    """Record a whole content capture from one installed peer over its own frames.

    ``evidence`` is where a failed capture leaves the wire it already recorded, so
    a refusal or a crash stays diagnosable instead of becoming one error string.

    ``active`` is the prepared owned console fixture. When it is supplied, the
    active stage runs *after* the read-only content capture on the same
    connection, so idle evidence is already recorded and its own claim about a
    debugger never covers this stage's launch.
    """
    prompt_only = prompt_examples_only or prompt_exception_only or prompt_snapshot_only or prompt_function_only
    prompt_key = (prompt_examples.FUNCTION_KEY if prompt_function_only else prompt_examples.SNAPSHOT_KEY if prompt_snapshot_only else
                  "promptException" if prompt_exception_only else "promptExamples")
    workspace.mkdir(parents=True)
    command_line = [str(executable), *arguments, "--project", str(fixture)]
    with stderr.open("wb") as diagnostics:
        process = await asyncio.create_subprocess_exec(
            *command_line,
            cwd=workspace,
            env=env,
            stdin=-1,
            stdout=-1,
            stderr=diagnostics,
            limit=STREAM_LIMIT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        owner = None
        observed = {}
        prompt_record = None
        wire = subscriptions.NotificationWire(process)

        def sample_children():
            assert owner is not None
            current = owner.children(recursive=True)
            for child in current:
                if child in observed:
                    continue
                # Retain the pinned lifetime for EOF even if its name becomes unavailable.
                observed[child] = None
                try:
                    observed[child] = child.name()
                except psutil.NoSuchProcess:
                    if child.is_running():
                        raise
            return current

        try:
            owner = psutil.Process(process.pid)
            async with asyncio.timeout(SESSION_TIMEOUT):
                init = await wire.request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL,
                        "clientInfo": {"name": "content-diagnostic", "version": "1"},
                        "capabilities": {},
                    },
                )
                require(
                    init.get("protocolVersion") == PROTOCOL,
                    f"protocol negotiation returned {init.get('protocolVersion')!r}",
                )
                await wire.send(method="notifications/initialized", params={})
                catalog, idle, live, record, binding = {}, None, None, None, None
                if not (breakpoints_only or prompt_only):
                    live = await subscriptions.capture(wire, fixture / "Marker.cs")
                    idle = subscriptions.summarize(live, wire.frames, fixture / "Marker.cs")
                    pair.save(evidence.with_name(executable.name + "-subscriptions.json"), {
                        "capture": live, "frames": wire.frames, "observed": idle,
                    })
                    catalog = {"initialize": init, "order": {}, "pages": {}}
                    for method, field, key in content.FAMILIES:
                        (
                            catalog[field],
                            catalog["order"][field],
                            catalog["pages"][field],
                        ) = await wire.catalog(method, field, key)
                    supplied = {
                        "prompts": catalog["prompts"],
                        "resources": catalog["resources"],
                        "resourceTemplates": {uri: {"uriTemplate": uri} for uri in catalog["order"]["resourceTemplates"]},
                        "tools": catalog["tools"],
                    }
                    record = await content.capture(wire, supplied)
                    binding = content.verify_capture(record, wire.exchanges)
                idle_names = [observed[child] for child in sample_children()]
                require(all(name is not None for name in idle_names), "could not identify all idle descendants")
                idle_children = sorted(name for name in idle_names if name is not None)
                stage = None
                if prompt_only:
                    assert active is not None
                    require(not any(name.startswith("netcoredbg") for name in idle_children),
                            "the installed peer started a debugger before the prompt console journey")
                    if prompt_exception_only:
                        prompt_record = await prompt_exception.observe(wire, active, owner, sample_children, workspace,
                                                                       released=released_prompt, stale_example=prompt_stale_example)
                    elif prompt_snapshot_only or prompt_function_only:
                        prompt_record = await prompt_examples.observe(wire, active, owner, sample_children,
                                                                     snapshot_only=prompt_snapshot_only, function_only=prompt_function_only)
                    else:
                        prompt_record = await prompt_examples.observe(wire, active, owner, sample_children)
                    pair.save(evidence.with_name(evidence.name.replace("-failure", "-observed")), prompt_record)
                elif active is not None:
                    stage = await active_stage.observe(wire, active, breakpoints_only=breakpoints_only)
                    pair.save(evidence.with_name(executable.name + "-active.json"), {
                        "capture": stage,
                        "deliveries": stage.get("deliveries"),
                        "unbound": stage.get("unbound"),
                        "afterUnsubscribe": stage.get("afterUnsubscribe"),
                        "binding": stage.get("binding"),
                        "cleanup": stage.get("cleanup"),
                    })
                sample_children()
                children = sorted(name for name in observed.values() if name is not None)
                unnamed_children = sorted(child.pid for child, name in observed.items() if name is None)
                stdin, stdout = process.stdin, process.stdout
                if stdin is None or stdout is None:
                    raise ValueError("missing stdio pipes")
                stdin.close()
                await stdin.wait_closed()
                residue = await asyncio.wait_for(stdout.read(TAIL_BYTES), EOF_TIMEOUT)
                require(
                    stdout.at_eof(),
                    "the peer wrote more stdout after the content capture; the residue bound was hit",
                )
                code = await asyncio.wait_for(process.wait(), EOF_TIMEOUT)
                _, alive = await asyncio.to_thread(psutil.wait_procs, observed, timeout=5)
                require(
                    not residue and code == 0 and not alive,
                    f"unclean EOF: residue={residue[:200]!r} code={code} alive={len(alive)}",
                )
        except BaseException as error:
            failure = failure_record(executable.name, error, wire, stderr, observed, process.pid)
            if prompt_record is not None:
                failure[prompt_key] = prompt_record
            try:
                await cleanup_failure(process, owner, observed, failure["eof"])
            except Exception as cleanup_error:
                failure["eof"].update(remaining=None, cleanupErrors=[f"{type(cleanup_error).__name__}: {cleanup_error}"])
            finally:
                pair.save(evidence, failure)
            raise
    if not prompt_only:
        require((fixture / "Marker.cs").read_bytes() == FIXTURE, "the owned fixture changed during the run")
    return {
        "command": command_line,
        **({prompt_key: prompt_record} if prompt_only else {}),
        "arguments": arguments,
        "protocol": init["protocolVersion"],
        "catalog": catalog,
        "subscriptions": idle,
        "quietCalls": live,
        "capture": record,
        "binding": binding,
        "active": stage,
        "exchanges": wire.exchanges,
        "frames": wire.frames,
        "eof": {
            "exit_code": code,
            "remaining_observed_processes": len(alive),
            "stdout_residue": residue.decode("utf-8", errors="replace"),
            "forced": False,
            "natural": True,
        },
        "idleChildren": {
            "names": idle_children,
            "debuggerStarted": any(name.startswith("netcoredbg") for name in idle_children),
        },
        "children": {
            "count": len(observed),
            "names": children,
            "unnamedPids": unnamed_children,
            "debuggerStarted": True if any(name.startswith("netcoredbg") for name in children)
                               else None if unnamed_children else False,
        },
    }


def failure_record(label, error, wire, stderr, observed, peer_pid) -> dict:
    """Keep the wire a failed side already recorded, so a gap stays diagnosable."""
    return {
        "label": label,
        "error": f"{type(error).__name__}: {error}",
        "exchanges": list(getattr(wire, "exchanges", [])),
        "frames": list(getattr(wire, "frames", []) or []),
        "observedProcesses": sorted({peer_pid, *(child.pid for child in observed)}),
        "streams": {"stderr": pair.tail_text(stderr)},
        "eof": {"natural": False, "forced": None},
    }


async def cleanup_failure(process, owner, observed, eof):
    signalled, errors = [], []
    children = set(observed)

    def remember(error):
        errors.append(f"{type(error).__name__}: {error}")

    if owner is not None:
        try:
            if owner.is_running():
                children.update(owner.children(recursive=True))
        except psutil.Error as error:
            remember(error)
    for child in children:
        try:
            if child.is_running():
                child.kill()
                signalled.append(child.pid)
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, OSError) as error:
            remember(error)
    try:
        if process.returncode is None:
            process.kill()
            signalled.append(process.pid)
    except ProcessLookupError:
        pass
    except OSError as error:
        remember(error)
    try:
        await asyncio.wait_for(process.wait(), EOF_TIMEOUT)
    except (TimeoutError, OSError) as error:
        remember(error)
    remaining = None
    try:
        _, alive = await asyncio.to_thread(psutil.wait_procs, children, timeout=5)
        if owner is not None and not errors:
            remaining = sorted(child.pid for child in alive)
    except (psutil.Error, OSError) as error:
        remember(error)
    eof.update(forced=bool(signalled), signalled=signalled, remaining=remaining,
               exit_code=process.returncode, cleanupErrors=errors)


def verify_frames(side: dict, label: str) -> dict:
    """Rebuild every stored exchange from the peer's own recorded frame text.

    This does not trust the stored exchanges. It re-parses the stdio lines and
    requires each stored request and reply to be byte-equal to the frame the peer
    actually saw, so a record edited behind the wire cannot survive it, and a frame
    the peer never recorded cannot be cited.
    """
    sent, received = {}, {}
    client_notifications: list[str] = []
    server_requests: list[str] = []
    server_messages = 0
    for frame in side["frames"]:
        direction, text = frame["direction"], frame["text"]
        require(direction in ("sent", "received"), f"{label} frame has an unknown direction")
        require(
            text.endswith("\n") and len(text.encode("utf-8")) <= STREAM_LIMIT,
            f"{label} frame is not a bounded line",
        )
        message = json.loads(text)
        require(message.get("jsonrpc") == "2.0", f"{label} frame is not JSON-RPC")
        key = message.get("id")
        if key is None:
            require("method" in message, f"{label} frame has neither id nor method")
            if direction == "sent":
                client_notifications.append(message["method"])
            else:
                server_messages += 1
            continue
        require(type(key) is int, f"{label} frame has no integer request id")
        if direction == "received" and "method" in message:
            server_requests.append(message["method"])
            continue
        table = sent if direction == "sent" else received
        require(key not in table, f"{label} frames repeat request id {key}")
        if direction == "sent":
            require("method" in message, f"{label} request frame has no method")
        else:
            require(
                ("result" in message) != ("error" in message),
                f"{label} reply has no single outcome",
            )
        table[key] = message
    require(bool(sent) and sent.keys() == received.keys(), f"{label} frames pair no request")
    require(
        client_notifications.count("notifications/initialized") == 1,
        f"{label} did not send exactly one initialized notification",
    )
    for exchange in side["exchanges"]:
        key = exchange["request"].get("id")
        require(key in sent and key in received, f"{label} stored exchange {key} has no frame")
        require(
            content.encoded(sent[key]) == content.encoded(exchange["request"]),
            f"{label} request {key} is not the frame text the peer saw",
        )
        require(
            content.encoded(received[key]) == content.encoded(exchange["response"]),
            f"{label} reply {key} is not the frame text the peer saw",
        )
    return {
        "requests": len(sent),
        "replies": len(received),
        "clientNotifications": client_notifications,
        "serverRequests": server_requests,
        "serverMessages": server_messages,
    }


# ── comparison ───────────────────────────────────────────────────────────


def differences(report: dict) -> dict:
    """The meaningful differences this slice reports, all read from the report.

    A resource refused by *both* installed peers is a shared idle characteristic,
    not a candidate regression, so it is named apart from a one-sided refusal. It
    remains an observed refusal, not an observation of live thread data.
    """
    references = report["references"]
    refused = [row for row in report["resources"] if row["error"] is not None]
    return {
        "findings": list(report["findings"]),
        "blockingReferences": list(references["blocking"]),
        "releasedUnresolved": sorted(references["released_unresolved"]),
        "candidateRegressions": sorted(references["candidate_regressions"]),
        "candidateNewReferences": sorted(references["candidate_new_references"]),
        "candidateOnlyReferences": sorted(references["candidate_only"]),
        "noticeAlteredPrefixLengths": list(report["notice"]["altered_prefix_lengths"]),
        "promptsNeverAnswered": [row["key"] for row in report["prompts"] if not row["present"]],
        "promptsBodyDiffering": [
            row["key"] for row in report["prompts"] if row["present"] and not row["body_match"]
        ],
        "resourcesNeverAnswered": [
            row["uri"] for row in report["resources"] if not row["present"]
        ],
        "resourcesRefusedBothSides": {
            row["uri"]: row["error"]
            for row in refused
            if row["error"]["reference"] is not None and row["error"]["candidate"] is not None
        },
        "resourcesRefusedOneSide": {
            row["uri"]: row["error"]
            for row in refused
            if (row["error"]["reference"] is None) != (row["error"]["candidate"] is None)
        },
        "resourcesValueDiffering": [
            row["uri"]
            for row in report["resources"]
            if row["present"] and row["error"] is None and not row["value_match"]
        ],
    }


def gap_summary(stamp: dict, hashes: dict, error: Exception) -> dict:
    """A run that stopped before comparison still records what it reached and why.

    A refused or crashed side is a real gap in this slice, so it is archived as a
    diagnostic with no product claim rather than presented as an incomplete pass.
    """
    return {
        "card": CARD,
        "slice": SLICE,
        "platform": stamp["platform"],
        "sourceSha": stamp["sourceSha"],
        "runnerImage": stamp["runnerImage"],
        "runId": stamp["runId"],
        "attempt": stamp["attempt"],
        "declaredOwnedChildren": stamp.get("ownedChildren"),
        "peerProcesses": {},
        "ownedChildren": None,
        "contentComplete": False,
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "receiptNote": (
            "The diagnostic stopped before comparison; this archive records the gap and "
            "issues no receipt or label for NCD-043."
        ),
        "gap": {"error": f"{type(error).__name__}: {error}"},
        "hashes": hashes,
        "protocol": PROTOCOL,
        "limits": list(content.LIMITATIONS),
    }


def summarize(
    stamp: dict,
    hashes: dict,
    counts: dict,
    report: dict,
    frames: dict,
    peer_processes: dict[str, int] | None = None,
) -> dict:
    """The archive's own account of this run.

    ``peer_processes`` is what the run actually started per side, so the reported
    child count is an observation. ``ownedChildren`` stays the declared bound that
    admission admitted this run for; the two are compared by the caller, never
    conflated.
    """
    return {
        "card": CARD,
        "slice": SLICE,
        "platform": stamp["platform"],
        "sourceSha": stamp["sourceSha"],
        "runnerImage": stamp["runnerImage"],
        "runId": stamp["runId"],
        "attempt": stamp["attempt"],
        "declaredOwnedChildren": stamp.get("ownedChildren"),
        "peerProcesses": dict(peer_processes or {}),
        "ownedChildren": sum(peer_processes.values()) if peer_processes else None,
        "contentComplete": report["complete"],
        "productStatus": "NOT_QUALIFIED",
        "receipt": None,
        "receiptNote": (
            "This read-only content slice archives its own gaps as a diagnostic; it issues no "
            "product-works receipt or label for NCD-043, and it does not qualify the product."
        ),
        "counts": counts,
        "report": content.report_summary(report),
        "differences": differences(report),
        "hashes": hashes,
        "frames": frames,
        "protocol": PROTOCOL,
        "limits": list(content.LIMITATIONS),
    }


# ── run ──────────────────────────────────────────────────────────────────


def run(args: argparse.Namespace, checkout: Path) -> dict:
    scratch = scratch_root(args.platform, args.run_id, args.attempt)
    output = (pair.owned_evidence(f"043-{args.journey}", args.platform, args.run_id, args.attempt)
              if args.journey in (prompt_examples.JOURNEY, prompt_examples.SNAPSHOT_JOURNEY, prompt_examples.FUNCTION_JOURNEY,
                                  prompt_exception.JOURNEY, prompt_console.JOURNEY, *LIVE_MUX_SUMMARIES,
                                  negotiation.PROMPT_PAGINATION, negotiation.CATALOG_GUIDANCE, execution.JOURNEY, CONSOLE_QUALIFICATION)
              else evidence_root(args.platform, args.run_id, args.attempt))
    require(not scratch.exists(), f"this run's scratch already exists: {scratch}")
    require(not output.exists(), f"this run's evidence already exists: {output}")
    scratch.mkdir()
    # The disposable runner reclaims its scratch on failure; active or unconfirmed
    # owners must not have their files removed underneath them.
    result = run_owned(args, checkout, scratch, output)
    if args.journey == prompt_console.JOURNEY:
        prompt_console.require_remaining(result["console"], args.console_case)
    if args.journey == execution.JOURNEY:
        execution.require_pair(result["executionProgress"])
    shutil.rmtree(scratch)
    return result


def capture_negotiation(sides, adapter, output, label, *, observe_family, separate_workspace=False, retain=None, **probe):
    records = {}
    for side, (peer, argv, workspace) in sides.items():
        if separate_workspace:
            workspace = workspace.with_name(f"{side}-{label}")
        env = pair.environment(workspace, peer, adapter)
        if side == "candidate":
            pair.require_no_python(env)
        records[side] = asyncio.run(negotiation.capture(peer, argv, workspace, env, observe_family=observe_family, **probe))
        name = f"raw/{side}-{label}.json"
        if retain is None:
            pair.save(output / name, records[side])
        else:
            retain(name, records[side])
    return records


def capture_console_observers(platform, sides, adapter, checkout, work, output, retain, observe_family):
    """Capture the staged assembler's own peers. No build/install of either product here."""
    fixture = work / "fixture"
    fixture.mkdir()
    (fixture / "Marker.cs").write_bytes(FIXTURE)
    for label, probe in (
        ("negotiation", {}),
        ("catalog-guidance", {"catalog_guidance": True}),
        ("prompt-pagination", {"prompt_pagination": True}),
        ("encoding", {"encoding_fixture": fixture}),
        ("roots-fallback", {"roots_only": True}),
    ):
        capture_negotiation(sides, adapter, output, label, observe_family=observe_family,
                            separate_workspace=True, retain=retain, **probe)

    logs = work / "qualification-logs"
    logs.mkdir()
    breakpoints = work / "breakpoints"
    breakpoints.mkdir()
    (breakpoints / "Marker.cs").write_bytes(FIXTURE)
    scopes = {"content": fixture, "breakpoints": breakpoints}
    projects = {(label, side): active_stage.prepare(checkout, directory / side)
                for label, directory in scopes.items() for side in SIDES}
    for side, (peer, arguments, workspace) in sides.items():
        for label, directory in scopes.items():
            home = workspace.with_name(f"{side}-{label}")
            prepared = projects[label, side]
            env = pair.environment(home, peer, adapter)
            env.update(owned_build_environment(home))
            if side == "candidate":
                pair.require_no_python(env)
            name = side if label == "content" else f"{side}-{label}"
            result = asyncio.run(capture(
                peer, arguments, directory, home, env, logs / f"{name}.stderr",
                output / "raw" / name / "failure.json", prepared, breakpoints_only=label == "breakpoints",
            ))
            retain(f"raw/{name}.json", result)

    peers = {side: peer for side, (peer, _, _) in sides.items()}
    outcomes = asyncio.run(execution.capture(checkout, work, output / "raw", adapter, peers))
    execution.require_pair(outcomes)
    witness = output / "raw" / execution.JOURNEY
    source = (witness / "Program.cs").read_text(encoding="utf-8-sig")
    for side in SIDES:
        base = witness / side
        observation = json.loads((base / "observation.json").read_bytes())
        journal = base / "fixture.jsonl"
        retain(f"raw/{side}-execution.json", {
            "command": [observation["peer"], *observation["arguments"]],
            "frames": json.loads((base / "frames.json").read_bytes()), "observation": observation,
            "source": source, "journal": journal.read_bytes().decode("utf-8") if journal.is_file() else None,
        })

    for other_stop, journey in ((False, mux_active.JOURNEY), (True, mux_active.STOP_JOURNEY)):
        stage = work / journey
        stage.mkdir()
        evidence = output / journey
        (evidence / "raw").mkdir(parents=True)
        mux_sides = {side: (peer, argv, stage / side) for side, (peer, argv, _) in sides.items()}
        capture_mux(platform, mux_sides, adapter, stage, evidence, active_checkout=checkout,
                    other_client_stop=other_stop, retain=retain)


def run_owned(args, checkout, scratch, output):
    work = scratch / "work"
    work.mkdir()
    output.mkdir()
    (output / "raw").mkdir()
    if args.journey == mux_active.STOP_JOURNEY:
        pair.save(output / "run.json", {**args.stamp, "slice": args.journey})

    package = pair.build(args.platform, checkout, work)
    host = pair.HOSTS[args.platform]
    executable = pair.unpack(package, work / "install", host)
    require(
        pair.sha256(executable) == pair.packaged_host_sha(package, host),
        "the extracted host differs from the packaged bytes",
    )
    wheel = fetch_wheel(work)
    requirements = release_dependencies(work)
    python, reference = install_reference(work / "reference", wheel, requirements)
    require(python.is_file(), "the reference environment has no interpreter")
    require(reference.is_file(), "the reference install produced no released server")

    roots_only = args.journey == "roots-fallback"
    pagination_only = args.journey == negotiation.PROMPT_PAGINATION
    catalog_only = args.journey == negotiation.CATALOG_GUIDANCE
    no_adapter = roots_only or pagination_only or catalog_only
    adapter = work / "not-provisioned-debugger" if no_adapter else pair.stock_adapter(args.platform, work)
    fixture = work / "fixture"
    prompt_examples_only = args.journey == prompt_examples.JOURNEY
    prompt_exception_only = args.journey == prompt_exception.JOURNEY
    prompt_snapshot_only = args.journey == prompt_examples.SNAPSHOT_JOURNEY
    prompt_function_only = args.journey == prompt_examples.FUNCTION_JOURNEY
    prompt_only = prompt_examples_only or prompt_exception_only or prompt_snapshot_only or prompt_function_only
    if not no_adapter and args.journey not in (prompt_console.JOURNEY, execution.JOURNEY):
        fixture.mkdir()
        if not prompt_only:
            (fixture / "Marker.cs").write_bytes(FIXTURE)
        (work / "logs").mkdir()
    full = args.journey == "full"
    qualification = args.journey == CONSOLE_QUALIFICATION
    breakpoints_only = qualification or args.journey == "breakpoints"
    active = {}
    if prompt_exception_only:
        active = {side: prompt_exception.prepare(checkout, fixture / side) for side in SIDES}
    elif prompt_function_only:
        active = {side: prompt_examples.prepare_function_fixture(checkout, fixture / side) for side in SIDES}
    elif full or breakpoints_only or prompt_examples_only or prompt_snapshot_only:
        active = {side: active_stage.prepare(checkout, fixture / side) for side in SIDES}

    breakpoint_active = {}
    breakpoint_fixture = work / "breakpoints"
    if full:
        breakpoint_fixture.mkdir()
        (breakpoint_fixture / "Marker.cs").write_bytes(FIXTURE)
        breakpoint_active = {side: active_stage.prepare(checkout, breakpoint_fixture / side) for side in SIDES}

    hashes = {
        "sourceSha": args.source_sha,
        "packageSha256": pair.sha256(package),
        "hostSha256": pair.sha256(executable),
        "wheelSha256": pair.sha256(wheel),
        "wheelName": WHEEL,
        "referenceCommit": RELEASE,
        "hostName": host,
        "rid": pair.RIDS[args.platform],
        "referenceInterpreter": subprocess.check_output([str(python), "-I", "-c", "import platform; print(platform.python_version())"], text=True, timeout=20).strip(),
        "stockAdapterSha256": None if no_adapter else pair.sha256(adapter),
        "activeFixtures": {side: row["sources"] for side, row in active.items()},
        "activeBreakpointLine": active.get("reference", {}).get("breakpointLine"),
        **({"liveBreakpointFixtures": {side: row["sources"] for side, row in breakpoint_active.items()}}
           if full else {}),
        **({"exceptionThrowLine": active["reference"]["throwLine"]} if prompt_exception_only else {}),
    }
    require(hashes["wheelSha256"] == DIGEST, "the installed wheel is not the pinned release")

    sides = {
        "reference": (reference, [], work / "run" / "reference"),
        "candidate": (executable, ["--legacy-compat"], work / "run" / "candidate"),
    }
    live_breakpoints = None
    evidence = {}
    scope = ExitStack()
    try:
        observe_family = (scope.enter_context(consumer_family())
                          if full or qualification or no_adapter or args.journey == "encoding" else None)
        if args.journey == prompt_console.JOURNEY:
            result = asyncio.run(prompt_console.capture_remaining(
                checkout, work, output / "raw", adapter,
                {side: peer for side, (peer, _, _) in sides.items()}, owned_build_environment, args.console_case,
            ))
            summary = {**args.stamp, "slice": args.journey, "hashes": hashes, "console": result,
                       "caseSelection": list(args.console_case),
                       "productStatus": "NOT_QUALIFIED", "receipt": None}
            pair.save(output / "summary.json", summary)
            return summary
        if args.journey == execution.JOURNEY:
            observed = asyncio.run(execution.capture(
                checkout, work, output / "raw", adapter, {side: peer for side, (peer, _, _) in sides.items()},
            ))
            summary = {**args.stamp, "slice": args.journey, "hashes": hashes, "executionProgress": observed,
                       "productStatus": "NOT_QUALIFIED", "receipt": None}
            pair.save(output / "summary.json", summary)
            return summary
        if qualification or no_adapter or args.journey == "encoding":
            if qualification:
                catalog = capture_negotiation(sides, adapter, output, "catalog-guidance",
                                              observe_family=observe_family, separate_workspace=True, catalog_guidance=True)
                evidence["catalogGuidance"] = prompt_pagination_observation(catalog, catalog_guidance=True)
            records = capture_negotiation(
                sides, adapter, output, "encoding" if qualification else args.journey, separate_workspace=qualification,
                observe_family=observe_family, encoding_fixture=None if no_adapter else fixture, roots_only=roots_only,
                prompt_pagination=pagination_only, catalog_guidance=catalog_only,
            )
            if pagination_only or catalog_only:
                require(not adapter.exists(), "headless catalog capture provisioned an unexpected debugger")
                key = "catalogGuidance" if catalog_only else "promptPagination"
                measured = {key: prompt_pagination_observation(records, catalog_guidance=catalog_only)}
            elif roots_only:
                require(not adapter.exists(), "headless roots observation provisioned an unexpected debugger")
                measured = {"rootsFallback": {side: fallback_observation(record["legacy"])
                                             for side, record in records.items()}}
            else:
                measured = {"encoding": encoding.compare(records)}
                require(measured["encoding"].get("promptArgumentContainerErrors", {}).keys() == set(SIDES),
                        "fresh encoding capture lacks paired malformed prompt container replies")
                require((fixture / "Marker.cs").read_bytes() == FIXTURE, "read-only source marker changed")
            evidence.update(measured)
            if not qualification:
                result = {**args.stamp, "slice": args.journey, "hashes": hashes, **evidence,
                          "productStatus": "NOT_QUALIFIED", "receipt": None}
                pair.save(output / "summary.json", result)
                return result
        if full or breakpoints_only or prompt_only:
            recorded, frames = capture_sides(sides, fixture, adapter, work, output, checkout, active,
                                             observe_family=observe_family, breakpoints_only=breakpoints_only,
                                             prompt_examples_only=prompt_examples_only,
                                             prompt_exception_only=prompt_exception_only,
                                             prompt_snapshot_only=prompt_snapshot_only, prompt_function_only=prompt_function_only)
        if prompt_only:
            prompt_key = (prompt_examples.FUNCTION_KEY if prompt_function_only else prompt_examples.SNAPSHOT_KEY if prompt_snapshot_only else
                          "promptException" if prompt_exception_only else "promptExamples")
            summary = {**args.stamp, "slice": args.journey, "hashes": hashes,
                       prompt_key: frames, "peerProcesses": {side: row.get("peerProcesses")
                                                                   for side, row in recorded.items()},
                       "productStatus": "NOT_QUALIFIED", "receipt": None}
            pair.save(output / "summary.json", summary)
            return summary
        if breakpoints_only:
            observations = {side: breakpoint_observation(row) for side, row in recorded.items()}
            owned_children = len(recorded)
            if qualification:
                owned_children += sum(len(side) for side in catalog.values()) + sum(len(side) for side in records.values())
                require(owned_children == args.stamp["ownedChildren"], "console proof did not capture the declared peers")
            summary = {**args.stamp, "slice": args.journey if qualification else "live-breakpoint-resource", "hashes": hashes,
                       "breakpoints": observations, "frames": frames, "ownedChildren": owned_children, **evidence,
                       "productStatus": "NOT_QUALIFIED", "receipt": None}
            pair.save(output / "summary.json", summary)
            return summary
        if full:
            breakpoint_sides = {side: (peer, argv, workspace.with_name(f"{side}-breakpoints"))
                                for side, (peer, argv, workspace) in sides.items()}
            breakpoint_records, breakpoint_frames = capture_sides(
                breakpoint_sides, breakpoint_fixture, adapter, work, output, checkout, breakpoint_active,
                observe_family=observe_family, breakpoints_only=True, evidence_group="breakpoints",
            )
            observations = {side: breakpoint_observation(row) for side, row in breakpoint_records.items()}
            mismatch = None
            try:
                require_matching_breakpoint_updates(observations)
            except ValueError as error:
                mismatch = str(error)
            live_breakpoints = {"complete": mismatch is None, "error": mismatch, "observations": observations,
                                "frames": breakpoint_frames,
                                "peerProcesses": {side: row["peerProcesses"] for side, row in breakpoint_records.items()}}
        if args.journey in LIVE_MUX_SUMMARIES:
            mux_results = capture_mux(args.platform, sides, adapter, work, output, active_checkout=checkout,
                                      other_client_stop=args.journey == mux_active.STOP_JOURNEY)
        else:
            mux_results = capture_mux(args.platform, sides, adapter, work, output)
        hashes["mux"] = mux_results["staged"]
        if full:
            assert live_breakpoints is not None
            return compare_sides(args.stamp, hashes, recorded, frames, output, mux_results["sides"], live_breakpoints)
    except Exception as error:
        try:
            gap = gap_summary(args.stamp, hashes, error)
            if full:
                gap["liveBreakpoints"] = live_breakpoints
                gap["combinedResources"] = {"complete": False, "gaps": [gap["gap"]["error"]]}
            else:
                gap.update(slice=args.journey, contentComplete=None)
            pair.save(output / "summary.json", gap)
        except ValueError:
            pass
        raise
    finally:
        scope.close()
    live_mux_key = LIVE_MUX_SUMMARIES.get(args.journey)
    summary = {**args.stamp, "slice": args.journey if live_mux_key else "mux-only", "hashes": hashes,
               live_mux_key or "muxClients": mux_results["sides"],
               "ownedChildren": sum(side["processCount"] for side in mux_results["sides"].values()),
               "productStatus": "NOT_QUALIFIED", "receipt": None}
    pair.save(output / "summary.json", summary)
    return summary


def mux_result(report):
    owners = report["owners"]
    responses = report["journey"]["observedIsolation"]
    bound = set(owners) == {"a", "b"} and all(
        row.get("status") == "ok" and row.get("attested") is True and row.get("endpoint")
        for row in owners.values()
    )
    distinct = bool(bound and owners["a"]["endpoint"] != owners["b"]["endpoint"])
    observed = report["processes"]
    upstreams = {(p["pid"], p["birth"]) for p in observed if p["role"] == "upstream" and p["birth"] is not None}
    return {
        "receivedOwnChanges": responses, "distinctReportedOwners": distinct,
        "observedIsolation": responses is True and distinct and len(upstreams) >= 2
                            and report["cleanup"]["confirmed"] is True,
        "processCount": len(observed), "upstreamIdentities": len(upstreams), "cleanup": report["cleanup"],
    }


def mux_scratch_parent(platform, environ):
    require(environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
            "private client setup requires this disposable hosted runner")
    name = "LOCALAPPDATA" if platform == "windows-x64" else "HOME"
    value = environ.get(name)
    require(value and Path(value).is_absolute(), f"the hosted account has no absolute {name}")
    return Path(value)


def allocate_mux_root(platform, environ):
    parent = mux_scratch_parent(platform, environ)
    if platform != "windows-x64":
        return Path(tempfile.mkdtemp(prefix="n43-", dir=parent))
    # Windows mkdtemp's OWNER RIGHTS alias is deliberately not a trusted principal in
    # mux v0.33.3. Create a fresh owner-only directory atomically; never adopt or re-ACL one.
    from uuid import uuid4

    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security

    token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        user, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        sid = win32security.ConvertSidToStringSid(user)
    finally:
        token.Close()
    attributes = pywintypes.SECURITY_ATTRIBUTES()
    attributes.bInheritHandle = False
    attributes.SECURITY_DESCRIPTOR = win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{sid}D:P(A;OICI;FA;;;{sid})", win32security.SDDL_REVISION_1
    )
    root = parent / f"n43-{uuid4().hex}"
    win32file.CreateDirectory(str(root), attributes)
    return root


def capture_mux(platform, sides, adapter, work, output, *, active_checkout=None, other_client_stop=False, retain=None):
    from .native_protocol_mux_transport import capture as capture_transport

    launch = {
        side: {"server": [str(peer), *arguments], "env": pair.environment(workspace, peer, adapter)}
        for side, (peer, arguments, workspace) in sides.items()
    }
    if active_checkout is not None:
        for label in SIDES:
            workspace = sides[label][2]
            workspace.mkdir(parents=True)
            launch[label]["env"].update(owned_build_environment(workspace))
    # The job workspace can exceed sun_path or have shared Windows ancestors. Use
    # an exclusive directory under this disposable account; never change its parent ACLs.
    root = allocate_mux_root(platform, os.environ)
    pair.save(output / "raw" / "mux-namespace.json", {"ownedRoot": str(root)})
    plan = mux.plan(platform, work / "mux-bin", root, launch)
    results = {}
    for side in SIDES:
        settings = plan["sides"][side]
        if side == "candidate":
            pair.require_no_python(settings["env"])
        for client in settings["clients"]:
            marker = Path(client["marker"])
            with marker.open("xb") as stream:
                stream.write(f"public class {marker.stem} {{}}\n".encode("ascii"))
        raw = output / "raw" / f"mux-{side}"
        raw.mkdir()
        observation = {} if other_client_stop else None
        if active_checkout is None:
            report = asyncio.run(capture_transport(settings, Path(plan["executable"]), mux_journey.journey, raw))
        else:
            project = Path(settings["clients"][0]["project"])
            prepared = active_stage.prepare(active_checkout, project / "active")
            pair.save(raw / "fixture.json", prepared)
            try:
                report = asyncio.run(capture_transport(
                    settings, Path(plan["executable"]),
                    partial(mux_active.journey, prepared=prepared, other_stop=observation), raw, with_daemon=True,
                    record_commands=retain is not None,
                ))
            except Exception:
                failure_record_path = raw / "failure.json"
                if not other_client_stop or not failure_record_path.is_file():
                    raise
                failure = json.loads(failure_record_path.read_text(encoding="utf-8"))
                if failure["cleanup"]["confirmed"] is not True:
                    raise
                results[side] = {"observedIsolation": False, "receiverError": failure["error"],
                                 "cleanup": failure["cleanup"], "processCount": len(failure["processes"])}
                continue
            finally:
                if observation is not None:
                    pair.save(raw / "other-stop-observations.json", observation)
        if active_checkout is not None:
            received = json.loads((raw / "wires.json").read_text(encoding="utf-8"))["clients"]
            outcome = report["journey"]
            try:
                if observation is None:
                    outcome["updates"] = mux_active.verify_receivers(received, outcome["calls"])
                else:
                    outcome["unchangedStop"] = mux_active.verify_other_stop(
                        received, outcome["calls"], outcome["identity"], observation,
                    )
                outcome["observedIsolation"] = True
            except ValueError as error:
                outcome.update(observedIsolation=False, receiverError=str(error))
        pair.save(raw / "result.json", report)
        if retain is not None:
            retain(f"raw/{side}-{mux_active.STOP_JOURNEY if other_client_stop else mux_active.JOURNEY}.json", {
                "command": launch[side]["server"], "clients": [row["argv"] for row in settings["clients"]],
                "report": report, "wires": json.loads((raw / "wires.json").read_bytes()),
                "otherStop": observation,
            })
        require(report["cleanup"]["confirmed"] is True, f"{side} mux cleanup unconfirmed")
        results[side] = mux_result(report)
        if active_checkout is not None:
            clean_shims = set(report["cleanup"]["shims"]) == set(mux.CLIENTS) and all(
                row["exit_code"] == 0 and row["eof"] is True and row["natural"] is True
                for row in report["cleanup"]["shims"].values()
            )
            clean_receivers = report["cleanup"]["receiverEof"] == dict.fromkeys(mux.CLIENTS)
            results[side]["observedIsolation"] &= clean_shims and clean_receivers
            results[side]["targetIdentity"] = report["journey"]["identity"]
            field = "unchangedStop" if other_client_stop else "updates"
            results[side][field] = report["journey"].get(field)
            results[side]["receiverError"] = report["journey"].get("receiverError")
    shutil.rmtree(root)  # Both private lifetimes have confirmed cleanup.
    return {"staged": plan["staged"], "sides": results}


class RootsFallbackObservation(TypedDict):
    reads: dict
    error: str | None
    cleanEof: bool
    usedStartupCwd: bool


def fallback_observation(record: dict) -> RootsFallbackObservation:
    reads = record.get("observation") or {}
    close = record.get("afterClose") or {}
    return {"reads": reads, "error": record.get("observationError"),
            "cleanEof": close.get("stdoutEof") is True and close.get("exitCode") == 0
                        and close.get("bytes") == 0 and record.get("forced") is False,
            "usedStartupCwd": set(reads) == {case for case, _, _ in negotiation.ROOT_FALLBACK_CASES}
                              and all(row.get("observedStartupCwd") is True for row in reads.values())}


def require_matching_roots_fallback(observations: dict[str, RootsFallbackObservation]) -> None:
    require(observations.keys() == set(SIDES) and all(
        side["error"] is None and side["usedStartupCwd"] and side["cleanEof"] for side in observations.values()),
        "the installed peers did not read both startup-CWD markers and close naturally")


PROMPT_PAGINATION_CONNECTIONS = {"reference": ("legacy",), "candidate": ("legacy", "modern")}


def prompt_pagination_observation(records, *, catalog_guidance=False):
    observations, rendered = {}, {}
    for side, dialects in PROMPT_PAGINATION_CONNECTIONS.items():
        captured = records.get(side, {})
        observations[side] = {dialect: {"error": "unexpected dialect capture"}
                              for dialect in captured.keys() - set(dialects)}
        for dialect in dialects:
            record = captured.get(dialect)
            if record is None:
                observations[side][dialect] = {"error": "missing dialect capture"}
                continue
            try:
                if catalog_guidance:
                    observed, bodies = negotiation.catalog_guidance_summary(
                        record, modern=dialect == "modern", candidate=side == "candidate")
                    if dialect == "legacy":
                        rendered[side] = bodies
                else:
                    observed = negotiation.prompt_pagination_summary(record, modern=dialect == "modern")
                observations[side][dialect] = {**observed, "peerPid": record["peerPid"]}
            except (KeyError, ValueError) as error:
                observations[side][dialect] = {"error": str(error)}
    if catalog_guidance:
        reference = rendered.get("reference", {})
        for symptom, candidate_body in rendered.get("candidate", {}).items():
            row = observations["candidate"]["legacy"]["guidance"][symptom]
            if symptom not in reference:
                row["error"] = "no corresponding reference reply verified"
                continue
            changes = content.explained_body_changes(
                reference[symptom], candidate_body, prompt_name="investigate", message_index=0)
            required = {"investigate-output-tail"}
            if symptom == "crash":
                required.add("investigate-crash-launch-first")
            allowed = required | {"get-variables-argument", "set-variable-argument"}
            if symptom == "NullReferenceException":
                allowed.add("investigate-null-source-repair")
            if changes is not None and required <= set(changes) <= allowed:
                row["documentedChanges"] = changes
            else:
                row["error"] = "native body differs beyond the documented guidance changes"
    return observations


def breakpoint_observation(side: dict) -> dict:
    record = side["active"]
    row = record.get("breakpoints") or {}
    cleanup = record["cleanup"]
    error = record.get("error") or record.get("bindingError")
    complete = (
        error is None and bool(record["binding"]) and cleanup.get("terminated") is True
        and "state-idle-after" in record["settled"] and side["eof"]["natural"] is True
        and all(row.get(key) is True for key in (
            "initiallyEmpty", "observedAdded", "observedCleared", "observedAfterUnsubscribe"))
        and row["addDeliveries"] > 0 and row["clearDeliveries"] > 0 and row["deliveriesAfterDrain"] == 0
    )
    return {"complete": complete, "error": error, "resource": row, "cleanup": cleanup, "eof": side["eof"]}


def require_matching_breakpoint_updates(observations: dict) -> None:
    require(observations.keys() == set(SIDES) and all(side["complete"] for side in observations.values()),
            "the installed breakpoint subscriptions or owned cleanup did not agree")
    reference, candidate = (observations[side]["resource"] for side in SIDES)
    for key in ("addDeliveries", "clearDeliveries"):
        require(reference[key] == candidate[key],
                f"{key}: wheel delivered {reference[key]}, native delivered {candidate[key]}")


def owned_build_environment(workspace):
    env = dict(DOTNET_CLI_HOME=str(workspace), DOTNET_CLI_TELEMETRY_OPTOUT="1",
               DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER="1", MSBUILDDISABLENODEREUSE="1",
               UseSharedCompilation="false")
    if os.name == "nt":
        env.update({k: os.environ[k] for k in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432",
                    "ProgramData", "SystemDrive", "COMSPEC", "PATHEXT") if k in os.environ})
    return env


def capture_sides(sides, fixture, adapter, work, output, checkout, active=None, *,
                  observe_family, breakpoints_only=False, prompt_examples_only=False, prompt_exception_only=False,
                  prompt_snapshot_only=False, prompt_function_only=False, evidence_group=None):
    """Drive both installed peers, retaining raw evidence for each side."""
    prompt_only = prompt_examples_only or prompt_exception_only or prompt_snapshot_only or prompt_function_only
    raw, logs = output / "raw", work / "logs"
    if evidence_group is not None:
        raw, logs = raw / evidence_group, logs / evidence_group
        raw.mkdir()
        logs.mkdir()
    recorded, frames = {}, {}
    for label, (peer, arguments, workspace) in sides.items():
        require(
            not workspace.is_relative_to(checkout),
            f"the {label} peer must run outside the checkout",
        )
        env = pair.environment(workspace, peer, adapter)
        env.update(owned_build_environment(workspace))
        if label == "candidate":
            path = pair.require_no_python(env)
        else:
            path = env["PATH"].split(os.pathsep)
        stderr = logs / f"{label}.stderr"
        neg = []
        if not (breakpoints_only or prompt_only):
            probe = work / "negotiation" / label
            neg = asyncio.run(
                negotiation.capture(
                    peer, arguments, probe, pair.environment(probe, peer, adapter), observe_family=observe_family
                )
            )
            pair.save(raw / f"{label}-negotiation.json", neg)
            require(
                len(neg) == NEGOTIATION_DIALECTS,
                f"the negotiation stage ran {len(neg)} processes on {label}; "
                f"this run declares {NEGOTIATION_DIALECTS} and must be updated to match",
            )
        prepared = active[label] if active else None
        project_root = Path(prepared["source"]).parent if prompt_only and prepared else fixture
        try:
            recorded[label] = asyncio.run(capture(
                peer, arguments, project_root, workspace, env, stderr,
                raw / f"{label}-failure.json", prepared,
                breakpoints_only=breakpoints_only, prompt_examples_only=prompt_examples_only,
                prompt_exception_only=prompt_exception_only, prompt_snapshot_only=prompt_snapshot_only,
                prompt_function_only=prompt_function_only,
                released_prompt=label == "reference",
            ))
        except Exception as error:
            if not prompt_only:
                raise
            recorded[label] = {}
            frames[label] = {"error": f"{type(error).__name__}: {error}"}
            continue
        recorded[label]["peerProcesses"] = CAPTURE_PROCESSES + len(neg)
        recorded[label]["environment"] = {
            "home": str(workspace),
            "path": path,
            "installed": str(peer.parent),
            "debugger": {
                "configured": adapter.name,
                "sha256": pair.sha256(adapter),
                "launched": recorded[label]["children"]["debuggerStarted"],
            },
            "streams": {"stderr": pair.tail_text(stderr)},
        }
        pair.save(raw / f"{label}.json", recorded[label])
        if prompt_only:
            try:
                binding = verify_frames(recorded[label], label)
                assert prepared is not None
                for name, digest in prepared["sources"].items():
                    require(active_stage.sha256(Path(prepared["source"]).with_name(name)) == digest,
                            f"the {label} console fixture changed: {name}")
                verified = (prompt_exception.verify(recorded[label], prepared, workspace, released=label == "reference")
                            if prompt_exception_only
                            else prompt_examples.verify(recorded[label], prepared, snapshot_only=prompt_snapshot_only,
                                                        function_only=prompt_function_only))
                frames[label] = {**asyncio.run(verified), "rawFrameBinding": binding}
            except Exception as error:
                frames[label] = {"error": f"{type(error).__name__}: {error}"}
        else:
            frames[label] = verify_frames(recorded[label], label)
            require(not recorded[label]["idleChildren"]["debuggerStarted"],
                    f"the {label} peer started a debugger; idle content data must not need one")
    return recorded, frames


def compare_sides(stamp, hashes, recorded, frames, output, mux_results, live_breakpoints):
    counts = {
        label: {family: len(side["catalog"][family]) for family in FAMILIES}
        for label, side in recorded.items()
    }
    released = release_counts(recorded["reference"]["catalog"])
    require(
        counts["reference"] == released,
        f"the installed reference is not the pinned release catalog: {counts['reference']}",
    )
    report = content.compare(recorded["reference"]["capture"], recorded["candidate"]["capture"])
    pair.save(output / "comparison.json", report)
    started = {side: row["peerProcesses"] + live_breakpoints["peerProcesses"][side]
               + mux_results[side]["processCount"] for side, row in recorded.items()}
    require(
        started.keys() == set(SIDES),
        f"both installed peers must be observed, not {sorted(started)}",
    )
    summary = summarize(stamp, hashes, counts, report, frames, started)
    summary["subscriptions"] = {side: row["subscriptions"] for side, row in recorded.items()}
    active = active_stage.compare(
        recorded["reference"]["active"] or {}, recorded["candidate"]["active"] or {}
    )
    pair.save(output / "active.json", active)
    summary["active"] = active
    summary["muxClients"] = mux_results
    summary["liveBreakpoints"] = live_breakpoints
    gaps = []
    if not active["complete"]:
        gaps.append("state, threads or output lifecycle incomplete; see active.json")
    for side in SIDES:
        deliveries = active["deliveries"][side]
        for uri in active_stage.STAGE_URIS:
            if not any(uri in deliveries.get(change, ()) for change in ("start", "breakpoint", "continue")):
                gaps.append(f"{side}: no subscribed {uri} lifecycle update")
            if (active["state"][side]["afterUnsubscribe"] or {}).get(uri):
                gaps.append(f"{side}: {uri} update after unsubscribe drain")
    if not live_breakpoints["complete"]:
        gaps.append("live breakpoint subscription incomplete or different; see liveBreakpoints")
    if not all(mux_results[side]["observedIsolation"] for side in SIDES):
        gaps.append("two-client breakpoint mux isolation incomplete; see muxClients")
    summary["combinedResources"] = {"complete": not gaps, "gaps": gaps}
    pair.save(output / "summary.json", summary)
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--platform", choices=sorted(pair.HOSTS), required=True)
    parser.add_argument("--journey", choices=("full", "mux", *LIVE_MUX_SUMMARIES, "encoding", "breakpoints", "roots-fallback", CONSOLE_QUALIFICATION,
                                              negotiation.PROMPT_PAGINATION, negotiation.CATALOG_GUIDANCE, execution.JOURNEY,
                                              prompt_examples.JOURNEY, prompt_examples.SNAPSHOT_JOURNEY, prompt_examples.FUNCTION_JOURNEY,
                                              prompt_exception.JOURNEY, prompt_console.JOURNEY), default="full")
    parser.add_argument("--console-case", action="append", choices=(*prompt_console.CONSOLE_CASES, prompt_console.COUNT_CASE),
                        help="Only run the specified console case; repeat for a scoped diagnostic")
    parser.add_argument("--source-sha")
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--attempt", type=int, required=True)
    args = parser.parse_args()
    if args.console_case and args.journey != prompt_console.JOURNEY:
        parser.error("--console-case requires --journey prompt-remaining-console")
    args.console_case = tuple(args.console_case or prompt_console.CONSOLE_CASES)
    if prompt_console.COUNT_CASE in args.console_case and len(args.console_case) != 1:
        parser.error("--console-case literal-count must run alone")
    if len(set(args.console_case)) != len(args.console_case):
        parser.error("console cases must not repeat")

    require(bool(args.source_sha), "--source-sha is required to run the diagnostic")
    # The shared admission checks the checkout against this SHA; these two keep the
    # check that the job itself, not only the tree, is this repository's run.
    require(
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("GITHUB_SHA") == args.source_sha,
        "the diagnostic must belong to this repository and hosted attempt",
    )
    checkout = Path(__file__).resolve().parent.parent
    stamp = pair.admission(
        CARD,
        args.platform,
        checkout,
        args.source_sha,
        run_id=args.run_id,
        attempt=args.attempt,
        owned_children={"full": OWNED_CHILDREN, "mux": len(SIDES) * sum(mux.OWNED_PER_SIDE.values()),
                        **dict.fromkeys(LIVE_MUX_SUMMARIES, len(SIDES) * (sum(mux.OWNED_PER_SIDE.values()) + 2)),
                        "encoding": len(SIDES) * NEGOTIATION_DIALECTS,
                        "breakpoints": len(SIDES) * CAPTURE_PROCESSES,
                        CONSOLE_QUALIFICATION: (len(SIDES) * (NEGOTIATION_DIALECTS + CAPTURE_PROCESSES)
                                                + sum(map(len, PROMPT_PAGINATION_CONNECTIONS.values()))),
                        "roots-fallback": len(SIDES) * CAPTURE_PROCESSES,
                        negotiation.PROMPT_PAGINATION: sum(map(len, PROMPT_PAGINATION_CONNECTIONS.values())),
                        negotiation.CATALOG_GUIDANCE: sum(map(len, PROMPT_PAGINATION_CONNECTIONS.values())),
                        execution.JOURNEY: len(SIDES) * CAPTURE_PROCESSES,
                        prompt_examples.JOURNEY: len(SIDES) * CAPTURE_PROCESSES,
                        prompt_examples.SNAPSHOT_JOURNEY: len(SIDES) * CAPTURE_PROCESSES,
                        prompt_examples.FUNCTION_JOURNEY: len(SIDES) * CAPTURE_PROCESSES,
                        prompt_exception.JOURNEY: len(SIDES) * CAPTURE_PROCESSES,
                        prompt_console.JOURNEY: (len(SIDES) * len(args.console_case)
                                                 - len(prompt_console.NATIVE_ONLY_CASES.intersection(args.console_case)))}[args.journey],
    )
    args.stamp = stamp
    summary = run(args, checkout)
    if args.journey == execution.JOURNEY:
        print("NCD-043 INSTALLED EXECUTION PROGRESS " + json.dumps(summary["executionProgress"], separators=(",", ":")))
        return
    if args.journey == prompt_console.JOURNEY:
        print("NCD-043 CONSOLE DIAGNOSTIC " + json.dumps({case: {
            side: {"recordedExamples": row.get("recordedExamples", 0), "gaps": row.get("gaps", [])}
            for side, row in peers.items()} for case, peers in summary["console"].items()}, separators=(",", ":")))
        return
    if args.journey == prompt_examples.JOURNEY:
        print("NCD-043 PROMPT EXAMPLES CONSOLE " + json.dumps(summary["promptExamples"], separators=(",", ":")))
        prompt_examples.require_pair(summary["promptExamples"])
        return
    if args.journey == prompt_examples.SNAPSHOT_JOURNEY:
        print("NCD-043 PROMPT SNAPSHOT CONSOLE " + json.dumps(summary[prompt_examples.SNAPSHOT_KEY], separators=(",", ":")))
        prompt_examples.require_pair(summary[prompt_examples.SNAPSHOT_KEY])
        return
    if args.journey == prompt_examples.FUNCTION_JOURNEY:
        print("NCD-043 PROMPT FUNCTION CONSOLE " + json.dumps(summary[prompt_examples.FUNCTION_KEY], separators=(",", ":")))
        prompt_examples.require_pair(summary[prompt_examples.FUNCTION_KEY])
        return
    if args.journey == prompt_exception.JOURNEY:
        print("NCD-043 PROMPT EXCEPTION CONSOLE " + json.dumps(summary["promptException"], separators=(",", ":")))
        prompt_exception.require_pair(summary["promptException"])
        return
    if args.journey == negotiation.PROMPT_PAGINATION:
        observations = summary["promptPagination"]
        print("NCD-043 PROMPT PAGINATION " + json.dumps(observations, separators=(",", ":")))
        require(all(row.get("cleanEof") is True for side in observations.values() for row in side.values()),
                "installed prompt pagination differs; see the retained original frames")
        return
    if args.journey in (negotiation.CATALOG_GUIDANCE, CONSOLE_QUALIFICATION):
        observations = summary["catalogGuidance"]
        print("NCD-043 CATALOG GUIDANCE " + json.dumps(observations, separators=(",", ":")))
        require(all(row.get("cleanEof") is True for side in observations.values() for row in side.values()),
                "a target-free profile failed; see the retained original frames")
        require(all("error" not in row for side in observations.values()
                    for section in ("catalog", "guidance") for row in side["legacy"][section].values()),
                "legacy catalog or guidance differs; see the retained original frames")
        if args.journey == negotiation.CATALOG_GUIDANCE:
            return
    if args.journey == "roots-fallback":
        print("NCD-043 ROOTS FALLBACK " + json.dumps(summary["rootsFallback"], separators=(",", ":")))
        require_matching_roots_fallback(summary["rootsFallback"])
        return
    if args.journey in ("breakpoints", CONSOLE_QUALIFICATION):
        print("NCD-043 LIVE BREAKPOINTS " + json.dumps(summary["breakpoints"], separators=(",", ":")))
        require_matching_breakpoint_updates(summary["breakpoints"])
        if args.journey == "breakpoints":
            return
    if args.journey in ("encoding", CONSOLE_QUALIFICATION):
        print("NCD-043 ENCODING DIAGNOSTIC " + json.dumps(summary["encoding"], separators=(",", ":")))
        require(not summary["encoding"]["stateChangeDifferences"],
                "the installed descriptors misstate the reach, repeatability or destructive effects of state changes")
        require(not summary["encoding"]["retainedReadDifferences"],
                "the installed retained-state reads do not carry the released client hints")
        require(not summary["encoding"]["schemaDifferences"] and not summary["encoding"]["encodingDifferences"],
                "the installed released wire shapes differ; see the retained original frames")
        return
    if args.journey in LIVE_MUX_SUMMARIES:
        peers = summary[LIVE_MUX_SUMMARIES[args.journey]]
        label = "ACTIVE MUX DIAGNOSTIC" if args.journey == mux_active.JOURNEY else "OTHER CLIENT STOP DIAGNOSTIC"
        print(f"NCD-043 {label} " + json.dumps(peers, separators=(",", ":")))
        require(peers.keys() == set(SIDES) and all(side["observedIsolation"] for side in peers.values()),
                "the active mux receiving wires, bound target and owned teardown did not agree")
        return
    if args.journey == "mux":
        print("NCD-043 MUX DIAGNOSTIC " + json.dumps(summary["muxClients"], separators=(",", ":")))
        require(all(side["observedIsolation"] for side in summary["muxClients"].values()),
                "the isolated owners, receiving clients or cleanup did not agree")
        return

    print(
        "NCD-043 CONTENT DIAGNOSTIC "
        + json.dumps(
            {
                "platform": summary["platform"],
                "sourceSha": summary["sourceSha"],
                "runnerImage": summary["runnerImage"],
                "packageSha256": summary["hashes"]["packageSha256"],
                "hostSha256": summary["hashes"]["hostSha256"],
                "wheelSha256": summary["hashes"]["wheelSha256"],
                "contentComplete": summary["contentComplete"],
                "launchFeedback": summary["active"]["launchFeedback"],
                "buildLogObserved": summary["active"]["buildLogObserved"],
                "muxClients": summary["muxClients"],
                "liveBreakpoints": summary["liveBreakpoints"],
                "combinedResources": summary["combinedResources"],
                "productStatus": summary["productStatus"],
                "receipt": summary["receipt"],
                "counts": summary["counts"],
                "findings": summary["differences"]["findings"],
            },
            separators=(",", ":"),
        )
    )
    print(f"Archive: {evidence_root(args.platform, args.run_id, args.attempt)}")


if __name__ == "__main__":
    main()
