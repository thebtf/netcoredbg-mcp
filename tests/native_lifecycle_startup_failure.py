"""Observe one installed startup refusal from the held DAP request through peer EOF."""

from __future__ import annotations

import asyncio
import json
import ntpath
import posixpath
import re
import secrets
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .native_debugger_platforms import ASSEMBLED

if TYPE_CHECKING:
    from tests.native_lifecycle_launch import Inputs, Owned, Peer


STAGE = "startupFailure"
TRANSCRIPT = "startup-failure-dap.jsonl"
RELEASE = "startup-failure.release"
RELEASE_STAGING = RELEASE + ".tmp"


def prepare(inputs: Inputs, env: dict[str, str]) -> None:
    """Arm the existing refusal script in the fresh peer environment before spawn."""
    from tests.native_lifecycle_launch import require

    transcript, release = inputs.output / TRANSCRIPT, inputs.root / RELEASE
    require(not any(path.exists() for path in (transcript, release, release.with_name(RELEASE_STAGING))),
            "Startup refusal controls must be fresh")
    env.update(
        CONTROLLED_DAP_OPTIONS="--supports-configuration-done;--suppress-lifecycle-events",
        CONTROLLED_DAP_TRANSCRIPT=str(transcript),
        CONTROLLED_DAP_CONFIGURATION_REFUSAL_RELEASE=str(release),
        CONTROLLED_DAP_OUTPUT_SCRIPT=json.dumps({
            "configurationDoneRefused": True,
            "configurationRefusalReleaseCode": True,
            "acknowledgeLaunchBeforeConfiguration": True,
        }),
    )


def _wire(row: dict, kind: str, sequence: int) -> dict:
    from tests.native_lifecycle_launch import require

    raw = json.loads(row["rawPayload"])
    field = "seq" if kind == "request" else "request_seq"
    require(isinstance(raw, dict) and raw.get("type") == kind and raw.get("command") == row["command"] and
            type(raw.get(field)) is int and raw[field] == sequence,
            "DAP transcript record disagrees with its wire message")
    return raw


def _refusal_message(release_code: str) -> str:
    if not isinstance(release_code, str) or re.fullmatch(r"[0-9a-f]{8}", release_code) is None:
        raise ValueError("Invalid configuration-refusal release code")
    return f"Failed command 'configurationDone' : 0x{release_code}"


def require_refused_wire(
    held: list[dict], final: list[dict], program: str | Path, cwd: str | Path, marker: str,
    *, platform: str, release_code: str | None = None,
) -> int:
    from tests.native_lifecycle_launch import only_entry, require

    require(platform in ASSEMBLED, f"Unknown startup capture platform: {platform}")
    windows = platform == "windows-x64"
    path = ntpath if windows else posixpath
    dotnet_names = {"dotnet", "dotnet.exe"} if windows else {"dotnet"}

    def normalize(value: str | Path) -> str:
        return path.normcase(path.normpath(str(value)))

    def same_program(value: str) -> bool:
        target, expected = normalize(value), normalize(program)
        stem, ext = path.splitext(target)
        expected_stem, expected_ext = path.splitext(expected)
        return target == expected or (stem == expected_stem and {ext.lower(), expected_ext.lower()} == {".dll", ".exe"})

    require(final[:len(held)] == held, "The adapter transcript changed after releasing the gate")
    startup = only_entry(final, "startup")
    gate = only_entry(held, "configuration-refusal-held")
    require(only_entry(final, "configuration-refusal-held") == gate, "The adapter did not hold one refusal")
    previous = final.index(startup)
    sequences = set()
    for command in ("initialize", "launch", "configurationDone"):
        request = only_entry(final, "request", command)
        sequence = request.get("sequence")
        if type(sequence) is not int or sequence <= 0 or sequence in sequences:
            raise ValueError(f"DAP request sequence is invalid or reused for {command}")
        sequences.add(sequence)
        raw_request = _wire(request, "request", sequence)
        candidates = final if command == "configurationDone" else [row for row in final if row.get("sequence") == sequence]
        response = only_entry(candidates, "response", command)
        require(type(response.get("sequence")) is int and response["sequence"] == sequence,
                f"The DAP response sequence does not match {command}")
        raw_response = _wire(response, "response", sequence)
        request_index, response_index = final.index(request), final.index(response)
        require(previous < request_index < response_index, f"DAP startup ordering is invalid for {command}")
        previous = response_index
        if command == "initialize":
            require(raw_response.get("success") is True and
                    (raw_response.get("body") or {}).get("supportsConfigurationDoneRequest") is True,
                    "The initialize response did not advertise configurationDone")
        elif command == "launch":
            args = raw_request.get("arguments") or {}
            target, actual_args = args.get("program"), args.get("args")
            binds_input = isinstance(target, str) and isinstance(actual_args, list) and (
                (same_program(target) and actual_args == [marker]) or
                (path.basename(normalize(target)) in dotnet_names and len(actual_args) == 2 and
                 isinstance(actual_args[0], str) and same_program(actual_args[0]) and actual_args[1] == marker))
            require(raw_response.get("success") is True and binds_input and
                    isinstance(args.get("cwd"), str) and normalize(args["cwd"]) == normalize(cwd),
                    "DAP launch did not acknowledge the staged console input and cwd")
        else:
            require(type(gate.get("sequence")) is int and gate["sequence"] == sequence and
                    request_index < final.index(gate) < len(held) <= response_index and
                    raw_response.get("success") is False,
                    "The held configurationDone request did not emit its explicit refusal after release")
            expected_message = _refusal_message(release_code) if release_code is not None else None
            require(raw_response.get("message") == expected_message, "The DAP refusal does not match the release code")
    for row in final:
        kind = row.get("kind")
        event = row.get("event") if kind == "event" else None
        if kind == "wire-event":
            raw_event = json.loads(row["rawPayload"])
            require(isinstance(raw_event, dict) and raw_event.get("type") == "event" and
                    isinstance(raw_event.get("event"), str), "Malformed DAP wire-event record")
            event = raw_event["event"]
        require(kind not in {"descendant", "launch-released"} and event not in {"process", "continued", "stopped"},
                "The failure transcript contains an actual debuggee or a completed launch")
    return gate["sequence"]


def require_no_session(body: dict, *, cold: bool = False) -> str:
    from tests.native_lifecycle_launch import data_of, require, state_event

    data = data_of(body)
    state = state_event(body)
    allowed = {"idle"} if cold else {"idle", "initializing", "configured", "terminated"}
    require(isinstance(state, str) and state in allowed and data.get("state") == state and
            data.get("debuggeeAlive") is False and data.get("debuggeePid") is None and
            data.get("processId") is None, f"The public debug state indicates a live or unknown session: {body}")
    return str(state)


def require_mcp_refusal(reply: dict, request_id: int, *, release_code: str | None = None) -> str:
    from tests.native_lifecycle_launch import data_of, payload, require, state_event

    require(reply.get("jsonrpc") == "2.0" and type(reply.get("id")) is int and reply["id"] == request_id and
            isinstance(reply.get("result"), dict) and "error" not in reply and "method" not in reply,
            "No original MCP start_debug tool result was returned")
    _, body = payload(reply["result"])
    result = data_of(body)
    error = body.get("error")
    expected = (
        {f"Configuration failed: {_refusal_message(release_code)}"} if release_code is not None else
        {"Configuration failed: None",
         "Configuration failed: the debugger refused the configurationDone request during startup."}
    )
    require(isinstance(error, str) and error in expected and
            body.get("success") is not True and result.get("success") is not True and
            state_event(body) in {"idle", "initializing", "configured", "terminated"},
            f"The MCP result does not report the actual configuration refusal: {body}")
    return error


async def observe(inputs: Inputs, peer: Peer, owned: Owned, program: Path, cwd: Path, stages: dict) -> None:
    """Run against a fresh, initialized MCP peer. The caller owns EOF and gap persistence."""
    from tests.native_lifecycle_launch import (
        adapter_transcript, controlled_identity, live, need, only_entry, require, state_body,
    )

    report: dict[str, Any] = {}
    stages[STAGE] = report
    report["stateBefore"] = await state_body(peer)
    require_no_session(report["stateBefore"], cold=True)
    owned.sample()
    baseline = set(owned.known)
    marker = f"startup-refusal-{secrets.token_hex(6)}"
    transcript, release = inputs.output / TRANSCRIPT, inputs.root / RELEASE
    request = {"program": str(program), "cwd": str(cwd), "pre_build": False, "args": [marker]}
    request_id = report["startRequestId"] = await peer.begin_tool("start_debug", request)
    reply_task = asyncio.create_task(peer.await_response(request_id))

    async def wait_held():
        while True:
            held = adapter_transcript(transcript)
            if any(row.get("kind") == "configuration-refusal-held" for row in held):
                return held
            if reply_task.done():
                report["startReply"] = reply_task.result()
                raise ValueError("MCP start_debug returned before the controlled configuration gate")
            await asyncio.sleep(.025)

    try:
        held = await asyncio.wait_for(wait_held(), 20)
        gate = report["heldRequest"] = only_entry(held, "configuration-refusal-held")
        require(not reply_task.done() and not any(row.get("kind") == "response" and
                    row.get("command") == "configurationDone" for row in held),
                "Startup completed before the observer released the refusal")
        owned.sample()
        adapter = controlled_identity(only_entry(held, "startup"), owned)
        require(adapter not in baseline and live(*adapter) is not None,
                "The controlled adapter is not a new live owned lifetime")
        chain = [owned.known[adapter]]
        parent = tuple(chain[0]["parent"])
        while parent not in baseline:
            ancestor = need(owned.known.get(parent), "An owned adapter ancestor was not recorded")
            require(live(*parent) is not None, "The adapter's owned process ancestry changed before release")
            chain.append(ancestor)
            parent = tuple(ancestor["parent"])
        report.update(adapter=chain[0], root=chain[-1], chain=chain, peer=owned.known[owned.anchor])
        # The adapter learns the code from the released file, never from the launch request.
        release_code = report["releaseCode"] = secrets.token_hex(4)
        staging = release.with_name(RELEASE_STAGING)
        with staging.open("x", encoding="ascii") as stream:
            stream.write(release_code)
        staging.replace(release)
        report["startReply"] = await reply_task
    finally:
        if not reply_task.done():
            reply_task.cancel()
        await asyncio.gather(reply_task, return_exceptions=True)

    report["stateAfter"] = await state_body(peer)
    owned.sample()
    report["newLifetimes"] = [row for identity, row in owned.known.items() if identity not in baseline]
    report["remainingBeforeEof"] = [row for row in owned.remaining() if (row["pid"], row["birth"]) not in baseline]
    report["dapRefusalSequence"] = require_refused_wire(
        held, adapter_transcript(transcript), program, cwd, marker,
        platform=inputs.platform, release_code=release_code,
    )
    require(report["dapRefusalSequence"] == gate["sequence"], "The refusal did not answer the released request")
    report["startupError"] = require_mcp_refusal(report["startReply"], request_id, release_code=release_code)
    report["publicStateAfter"] = require_no_session(report["stateAfter"])
    require(not any(row["role"] == "fixture" for row in report["newLifetimes"]),
            "The staged console actually ran despite the startup refusal")


def require_teardown(report: dict, eof: dict, remaining: list[dict]) -> None:
    """Finish the observation only after the common driver obtains a clean, natural EOF."""
    from tests.native_lifecycle_launch import live, require

    require(eof.get("escalated") is False and type(eof.get("exit_code")) is int and
            eof["exit_code"] == 0 and eof.get("stdout_eof") is True and eof.get("residual_stdout") == "",
            f"Startup-failure peer did not shut down cleanly: {eof}")
    require(not remaining, f"Processes survived failed-startup EOF: {remaining}")
    scoped = [report["peer"], report["adapter"], report["root"], *report["newLifetimes"]]
    survivors = {(row["pid"], row["birth"]) for row in scoped if live(row["pid"], row["birth"]) is not None}
    require(not survivors, f"Exact failed-startup lifetimes survived EOF: {survivors}")
