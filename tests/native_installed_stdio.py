"""Observe one caller-provided installed MCP command without provisioning it."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

import psutil

from . import native_protocol_content as content
from .installed_reference_compare import differences
from .installed_reference_consumer import PROTOCOL
from .native_assembled_profiles import CATALOG, CATALOG_SHA, frozen_catalog
from .native_replacement_probe import RecordingWire

SESSION_TIMEOUT = 90
EOF_TIMEOUT = 20
STREAM_LIMIT = 4 * 1024 * 1024


class _Wire(RecordingWire):
    async def response(self, request_id):
        while True:
            message = await self.receive()
            if "method" in message and "id" not in message:
                continue
            content.require(
                type(message.get("id")) is int
                and message["id"] == request_id
                and "method" not in message
                and (("result" in message) != ("error" in message)),
                f"invalid MCP response to request {request_id}",
            )
            return message


def _save(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=True, indent=2)
        stream.write("\n")


def _catalog(record):
    catalog = {}
    for method, family, identity in content.FAMILIES:
        listed = record["lists"][family]
        entries = {}
        params = {}
        cursor = None
        for item in listed["exchanges"]:
            request, response = item["request"], item["response"]
            content.require(
                request["method"] == method and request["params"] == params,
                f"invalid {family} list exchange",
            )
            result = response["result"]
            for entry in result[family]:
                key = entry[identity]
                content.require(key not in entries, f"duplicate {family} entry: {key}")
                entries[key] = entry
            cursor = result.get("nextCursor")
            params = {"cursor": cursor}
        content.require(
            cursor is None
            and not differences(entries, listed["entries"])
            and list(entries) == listed["order"],
            f"unbound {family} catalog",
        )
        catalog[family] = entries
    return catalog


def _bind(trace):
    frames = set()
    for frame in trace["frames"]:
        direction, text = frame["direction"], frame["text"]
        content.require(
            direction in ("sent", "received") and text.endswith("\n"), "invalid original MCP frame"
        )
        frames.add((direction, content.encoded(json.loads(text))))
    exchanges = trace["exchanges"]
    init = exchanges[0]
    content.require(
        init["request"]["method"] == "initialize"
        and init["response"]["result"]["protocolVersion"] == PROTOCOL,
        "incompatible recorded protocol",
    )
    for item in exchanges:
        content.require(
            ("sent", content.encoded(item["request"])) in frames
            and ("received", content.encoded(item["response"])) in frames,
            "exchange is not in the original MCP frames",
        )
    record = trace["capture"]
    content.verify_capture(record, exchanges)
    return record


def compare_installed(released: dict, installed: dict) -> dict:
    """Compare trace records with a trusted retained 0.23.17 release original.

    Pass the peer record inside a hosted raw/reference.json envelope, or an
    equivalent retained trace. The checked-in catalog alone is not a render oracle.
    """
    reference, candidate = _bind(released), _bind(installed)
    frozen, _ = frozen_catalog(CATALOG)
    content.require(
        not differences(_families(frozen), _catalog(reference)),
        "reference did not advertise the frozen release catalog",
    )
    return content.compare(reference, candidate)


def _families(catalog):
    return {family: catalog[family] for _, family, _ in content.FAMILIES}


def _safe_read(exchange):
    response = exchange["response"]
    observed = {"requestId": response["id"], "state": None, "observedIdle": False}
    if "error" in response:
        return {**observed, "error": response["error"]}
    try:
        result = response["result"]
        if result.get("isError", False) is not False:
            return {**observed, "error": result}
        (item,) = result["content"]
        content.require(item["type"] == "text", "idle reply is not text")
        body = json.loads(item["text"])
        body = body.get("result", body)
        if body.get("error") is not None:
            return {**observed, "error": body["error"]}
        state = body.get("state")
        return {**observed, "state": state, "observedIdle": state == "idle"}
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        return {**observed, "error": f"Invalid get_debug_state reply: {error}"}


def _summary(trace, catalog, frozen, read):
    view = content.rendered(trace["capture"])
    return {
        "protocol": PROTOCOL,
        "catalog": {
            "frozenSha256": CATALOG_SHA,
            "counts": {family: len(entries) for family, entries in catalog.items()},
            "toolOperands": sum(
                len(tool.get("inputSchema", {}).get("properties", {}))
                for tool in catalog["tools"].values()
            ),
            "differences": differences(frozen, catalog),
        },
        "renderedPrompts": sorted(
            {
                row["name"]
                for row in view["prompts"]
                if not row["error"]
                and row["messages"]
                and all(message["body"].strip() for message in row["messages"])
            }
        ),
        "promptRefusals": {
            row["label"]: row["error"] for row in view["prompts"] if row["error"] is not None
        },
        "resourceReads": {
            row["uri"]: {"contents": len(row["contents"]), "error": row["error"]}
            for row in view["resources"]
        },
        "contentComparison": "not_compared_without_released_original",
        "safeRead": _safe_read(read),
        "eof": trace["eof"],
    }


def _descendants(owner):
    try:
        return owner.children(recursive=True)
    except psutil.NoSuchProcess:
        return []


async def _cleanup(process, owner, seen):
    errors, signalled = [], []
    try:
        if owner is not None:
            seen.update(_descendants(owner))
    except psutil.Error as error:
        errors.append(str(error))
    for child in seen:
        try:
            child.kill()
            signalled.append(child.pid)
        except psutil.NoSuchProcess:
            pass
        except (psutil.Error, OSError) as error:
            errors.append(str(error))
    if process.returncode is None:
        try:
            process.kill()
            signalled.append(process.pid)
        except ProcessLookupError:
            pass
        except OSError as error:
            errors.append(str(error))
    try:
        await asyncio.wait_for(process.communicate(), EOF_TIMEOUT)
    except (TimeoutError, OSError) as error:
        errors.append(f"{type(error).__name__}: {error}")
    _, alive = await asyncio.to_thread(psutil.wait_procs, seen, timeout=5)
    return {
        "natural": False,
        "signalled": signalled,
        "exitCode": process.returncode,
        "remainingObservedPids": sorted(child.pid for child in alive),
        "errors": errors,
    }


async def capture_installed(
    command: list[str], cwd: Path, env: dict[str, str], output: Path
) -> dict:
    """Drive one installed CLI (including its legacy/project flags) over stdio.

    The caller owns the isolated fixture, restricted environment and private output
    parent. The command and environment are passed unchanged. No install, debuggee
    launch, remote setup or GUI action is performed by this controller.
    Discovery differences and tool refusals stay in the summary. Transport errors
    raise and leave the trace and stderr in the newly created output directory.
    """
    output.mkdir(mode=0o700)
    trace = {"command": command, "frames": [], "exchanges": [], "eof": None}
    process = owner = None
    seen = set()
    try:
        frozen, _ = frozen_catalog(CATALOG)
        with (output / "stderr.log").open("xb") as stderr:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                limit=STREAM_LIMIT,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            wire = _Wire(process)
            trace.update(frames=wire.frames, exchanges=wire.exchanges)
            try:
                owner = psutil.Process(process.pid)
            except psutil.NoSuchProcess:
                pass  # Fast startup failures still have a wire/stderr to read.
            if owner is not None:
                seen.update(_descendants(owner))
            async with asyncio.timeout(SESSION_TIMEOUT):
                init = await wire.request(
                    "initialize",
                    {
                        "protocolVersion": PROTOCOL,
                        "clientInfo": {"name": "installed-stdio", "version": "1"},
                        "capabilities": {},
                    },
                )
                content.require(
                    init.get("protocolVersion") == PROTOCOL, "incompatible negotiated protocol"
                )
                await wire.send(method="notifications/initialized", params={})
                listed = {}
                for method, field, key in content.FAMILIES:
                    listed[field], _, _ = await wire.catalog(method, field, key)
                trace["capture"] = await content.capture(wire, listed)
                trace["protocol"] = init["protocolVersion"]
                read = await wire.call("tools/call", {"name": "get_debug_state", "arguments": {}})
                record = _bind(trace)
                catalog = _catalog(record)
                content.require(not differences(listed, catalog), "peer changed its catalog")
                if owner is not None:
                    seen.update(_descendants(owner))
                process.stdin.close()
                await asyncio.wait_for(process.stdin.wait_closed(), EOF_TIMEOUT)
                residue = await asyncio.wait_for(process.stdout.read(4096), EOF_TIMEOUT)
                if residue:
                    (output / "stdout-tail.bin").write_bytes(residue)
                    raise ValueError("unexpected stdout after the last MCP reply")
                code = await asyncio.wait_for(process.wait(), EOF_TIMEOUT)
                _, alive = await asyncio.to_thread(psutil.wait_procs, seen, timeout=5)
                content.require(
                    code == 0 and not alive,
                    f"unclean stdio EOF: exit={code}, live descendants={len(alive)}",
                )
                trace["eof"] = {
                    "natural": True,
                    "signalled": [],
                    "exitCode": code,
                    "remainingObservedPids": [],
                    "errors": [],
                }
        summary = _summary(trace, catalog, _families(frozen), read)
        _save(output / "summary.json", summary)
        return summary
    except BaseException as error:
        trace["error"] = {"type": type(error).__name__, "message": str(error)}
        if process is not None and trace["eof"] is None:
            try:
                trace["eof"] = await _cleanup(process, owner, seen)
            except Exception as cleanup_error:
                trace["cleanupError"] = str(cleanup_error)
        _save(
            output / "summary.json",
            {
                "error": trace["error"],
                "eof": trace["eof"],
                **({"cleanupError": trace["cleanupError"]} if "cleanupError" in trace else {}),
            },
        )
        raise
    finally:
        _save(output / "trace.json", trace)
