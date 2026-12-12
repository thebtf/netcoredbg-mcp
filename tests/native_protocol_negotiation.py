"""Observe installed MCP negotiation in a dedicated hosted child process."""
from __future__ import annotations

import argparse
import asyncio
import json
import ntpath
import os
import subprocess
import sys
from contextlib import AsyncExitStack
from pathlib import Path

import psutil

from . import native_installed_pair as pair
from .installed_python_reference import REFERENCE, TESTS
from .installed_reference_consumer import PROTOCOL, require
from .native_debugger_platforms import ADDITIONAL, admit_assembled, assembled_label, replay_platform
from .native_expression_family import consumer_family, family_empty, wait_for_family
from .native_replacement_verify import digest, encoded
from .native_protocol_subscriptions import NotificationWire

MODERN = "2026-07-28"
ROOT_FALLBACK_CASES = (
    ("empty", "EmptyRoots.cs", "public class EmptyRootsStartupMarker {}"),
    ("silent", "SilentRoots.cs", "public class SilentRootsStartupMarker {}"),
)
LEGACY_ROOTS_INIT = {"protocolVersion": PROTOCOL,
                     "clientInfo": {"name": "installed-negotiation", "version": "1"},
                     "capabilities": {"roots": {}}}
META = {
    "io.modelcontextprotocol/protocolVersion": MODERN,
    "io.modelcontextprotocol/clientInfo": {"name": "installed-negotiation", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {"roots": {}},
}


def context_call():
    return {"_meta": META, "name": "get_source_context",
            "arguments": {"file": "Marker.cs", "line": 1, "radius": 0}}


def root_request(result):
    pending = result.get("inputRequests")
    if result.get("resultType") != "input_required" or not isinstance(pending, dict) or len(pending) != 1:
        return None
    key, request = next(iter(pending.items()))
    if not isinstance(key, str) or not key or not isinstance(request, dict) or request.get("method") != "roots/list":
        return None
    return key


def supply_root(result, root):
    key = root_request(result)
    require(key is not None, "the server did not request one root list")
    request = {**context_call(), "inputResponses": {key: {"roots": [{"uri": root.as_uri()}]}}}
    if "requestState" in result:
        request["requestState"] = result["requestState"]
    return request


def rpc_pairs(frames):
    """Rebuild sequential exchanges from raw stdio, not a stored summary or request list."""
    pairs, seen = [], set()
    pending = None
    for row in frames:
        msg = json.loads(row["text"])
        require(isinstance(msg, dict) and msg.get("jsonrpc") == "2.0", "wrong JSON-RPC version")
        if row["direction"] == "sent":
            key = msg.get("id")
            require(pending is None and type(key) is int and key not in seen and "method" in msg,
                    "unexpected client request in negotiation capture")
            seen.add(key)
            pending = msg
        else:
            require(row["direction"] == "received", "unknown frame direction")
            if "id" not in msg and "method" in msg:
                continue
            require(pending is not None and type(msg.get("id")) is int and msg["id"] == pending["id"]
                    and "method" not in msg and (("result" in msg) != ("error" in msg)),
                    "negotiation reply is not correlated")
            pairs.append((pending, msg))
            pending = None
    require(pending is None, "negotiation request was unanswered")
    return pairs


def summary(frames, markers):
    """Return true root delivery only for both owned source lines read on the wire."""
    pairs = rpc_pairs(frames)
    require(bool(pairs) and pairs[0][0].get("method") == "server/discover"
            and pairs[0][0].get("params") == {"_meta": META}, "missing first-request discovery")
    discovery = pairs[0][1]
    if "error" in discovery:
        require(len(pairs) == 1, "unexpected requests after discovery refusal")
        return {"outcome": "discovery_error", "error": discovery["error"]}
    result = discovery["result"]
    versions = result.get("supportedVersions")
    require(isinstance(versions, list) and all(isinstance(v, str) for v in versions)
            and isinstance(result.get("capabilities"), dict), "unusable discovery result")
    if MODERN not in versions:
        require(len(pairs) == 1, "unexpected requests for an unadvertised version")
        return {"outcome": "not_advertised", "versions": versions}
    require(len(markers) == 2 and markers[0][0] != markers[1][0] and markers[0][1] != markers[1][1],
            "two distinct owned roots and expected source lines required")
    idx = 1
    observed = []
    for root, line in markers:
        require(idx < len(pairs), "missing per-request root lookup")
        begin, challenge = pairs[idx]
        idx += 1
        require(begin["method"] == "tools/call" and begin["params"] == context_call(), "wrong initial context request")
        challenge_result = challenge.get("result", {})
        if root_request(challenge_result) is None:
            require(idx == len(pairs), "unexpected continuation after missing root request")
            return {"outcome": "missing_root_request", "versions": versions, "observed": observed, "reply": challenge}
        require(idx < len(pairs), "missing reply to the supplied root")
        finish, answer = pairs[idx]
        idx += 1
        require(finish["method"] == "tools/call" and finish["params"] == supply_root(challenge_result, root),
                "supplied root, request state or per-request metadata differ")
        delivery = answer.get("result", {})
        content = delivery.get("structuredContent")
        text = delivery.get("content") or []
        if isinstance(content, dict) and text and text[0].get("type") == "text":
            require(json.loads(text[0]["text"]) == content, "text and structured parts disagree")
        elif content is None and len(text) == 1 and text[0].get("type") == "text":
            content = json.loads(text[0]["text"])
        data = content.get("data") if isinstance(content, dict) else None
        lines = data.get("lines") if isinstance(data, dict) else None
        observed.append(delivery.get("resultType") == "complete" and not delivery.get("isError")
                        and isinstance(data, dict) and isinstance(data.get("project_root"), str)
                        and type(root)(data["project_root"]) == root and isinstance(lines, list) and len(lines) == 1
                        and isinstance(lines[0], dict) and lines[0].get("text") == line)
    require(idx == len(pairs), "unexpected trailing requests")
    return {"outcome": "both_roots_read" if all(observed) else "root_result_differs",
            "versions": versions, "observed": observed}


async def observe_modern(wire, markers):
    """markers is [(absolute project path, actual Marker.cs line), ...]; wire is new and recording."""
    require(wire.frames == [], "modern discovery must be the first request")
    answer = (await wire.call("server/discover", {"_meta": META}))["response"]
    if MODERN in answer.get("result", {}).get("supportedVersions", []):
        for root, _ in markers:
            first = (await wire.call("tools/call", context_call()))["response"].get("result", {})
            if root_request(first) is None:
                break
            await wire.call("tools/call", supply_root(first, root))
    return summary(wire.frames, markers)


async def legacy(wire, markers):
    """Cancel one lookup in roots/list, recover with the owned root, then close during a later callback."""
    init = await wire.request("initialize", LEGACY_ROOTS_INIT)
    require(init.get("protocolVersion") == PROTOCOL, "release-era version was not negotiated")
    await wire.send(method="notifications/initialized", params={})
    lookup = {"name": "get_source_context", "arguments": {"file": "Marker.cs", "line": 1, "radius": 0}}
    ids = []
    cancelled_id = None
    cancelled = None

    async def incoming():
        nonlocal cancelled
        while True:
            msg = await wire.receive()
            if "id" not in msg and "method" in msg:
                continue
            if "method" not in msg and type(msg.get("id")) is int and msg["id"] == cancelled_id:
                require(cancelled is None and (("result" in msg) != ("error" in msg)), "invalid cancelled reply")
                cancelled = msg
                continue
            return msg

    async def start():
        seq = await wire.begin("tools/call", lookup)
        callback = await incoming()
        require(callback.get("method") == "roots/list" and "id" in callback, "expected owned roots callback")
        key = callback["id"]
        require(key not in ids and type(key) in (int, str), "stale or invalid roots callback id")
        ids.append(key)
        return seq, key

    cancelled_id, _ = await start()
    await wire.send(method="notifications/cancelled", params={"requestId": cancelled_id, "reason": "owned roots lookup"})
    # Cancellation is fire-and-forget. Record a released-style late reply, but never wait for it.
    observations = []
    for root, line in (markers[0], (None, None)):
        seq, key = await start()
        await wire.send(id=key, result={"roots": [{"uri": root.as_uri()}] if root else []})
        reply = await incoming()
        require(type(reply.get("id")) is int and reply["id"] == seq and "method" not in reply
                and (("result" in reply) != ("error" in reply)), "uncorrelated roots recovery reply")
        if root is None:
            observations.append({"emptyRootsReply": reply})
            continue
        result = reply.get("result", {})
        body = result.get("structuredContent")
        if body is None and result.get("content"):
            body = json.loads(result["content"][0]["text"])
        data = body.get("data", {}) if isinstance(body, dict) else {}
        lines = data.get("lines", []) if isinstance(data, dict) else []
        observations.append({"recovered": not result.get("isError") and isinstance(data, dict)
                             and data.get("project_root") == str(root) and isinstance(lines, list) and len(lines) == 1
                             and isinstance(lines[0], dict) and lines[0].get("text") == line})
    seq, key = await start()
    return {"version": init["protocolVersion"], "cancelReply": cancelled,
            "matchedReleasedCancellation": (cancelled or {}).get("error") == {"code": 0, "message": "Request cancelled"},
            "reads": observations,
            "unansweredOnClose": {"clientRequest": seq, "rootsRequest": key}}


def fallback_lookup(file):
    return {"name": "get_source_context", "arguments": {"file": file, "line": 1, "radius": 0}}


def roots_fallback_summary(frames, startup_cwd):
    from .native_protocol_encoding import outcome

    exchanges = []
    for row in frames:
        direction, msg = row["direction"], json.loads(row["text"])
        require(direction in ("sent", "received") and msg.get("jsonrpc") == "2.0", "invalid root fallback frame")
        if direction == "received" and "id" not in msg and isinstance(msg.get("method"), str):
            continue
        exchanges.append((direction, msg))
    require(len(exchanges) == 10, "unexpected number of correlated root fallback frames")
    (start_dir, init), (init_reply_dir, init_reply), (ready_dir, ready), *reads = exchanges
    require(start_dir == "sent" and init.get("method") == "initialize"
            and init.get("params") == LEGACY_ROOTS_INIT and type(init.get("id")) is int
            and init_reply_dir == "received" and type(init_reply.get("id")) is int and init_reply["id"] == init["id"]
            and init_reply.get("result", {}).get("protocolVersion") == PROTOCOL
            and ready_dir == "sent" and ready.get("method") == "notifications/initialized" and "id" not in ready,
            "legacy roots capability was not negotiated on the observed connection")
    result = {}
    cursor = 0
    seen_calls = {init["id"]}
    seen_callbacks = set()
    normalize = ntpath.normcase if ntpath.splitdrive(str(startup_cwd))[0] else lambda path: path
    for case, file, line in ROOT_FALLBACK_CASES:
        call_dir, call = reads[cursor]
        cb_dir, callback = reads[cursor + 1]
        cursor += 2
        require(call_dir == "sent" and call.get("method") == "tools/call" and call.get("params") == fallback_lookup(file)
                and type(call.get("id")) is int and call["id"] not in seen_calls,
                "expected one distinct source request from the owned CWD")
        key = callback.get("id")
        require(cb_dir == "received" and callback.get("method") == "roots/list"
                and type(key) in (str, int) and key not in seen_callbacks, "missing or reused roots callback")
        seen_callbacks.add(key)
        seen_calls.add(call["id"])
        if case == "empty":
            reply_dir, reply = reads[cursor]
            cursor += 1
            require(reply_dir == "sent" and reply == {"jsonrpc": "2.0", "id": key, "result": {"roots": []}},
                    "empty roots did not answer the exact callback")
        output_dir, reply = reads[cursor]
        cursor += 1
        require(output_dir == "received" and "method" not in reply, "the source read did not return a terminal reply")
        decoded = outcome({"request": call, "response": reply})
        body = decoded.get("decoded")
        data = body.get("data") if isinstance(body, dict) else None
        root = data.get("project_root") if isinstance(data, dict) else None
        lines = data.get("lines") if isinstance(data, dict) else None
        observed = (decoded["channel"] == "tool-result" and isinstance(body, dict) and "error" not in body
                    and isinstance(root, str) and normalize(root) == normalize(str(startup_cwd))
                    and isinstance(lines, list) and len(lines) == 1 and isinstance(lines[0], dict)
                    and lines[0].get("text") == line)
        result[case] = {"request": call["id"], "callback": key, "path": root, "channel": decoded["channel"],
                        "line": lines[0].get("text") if isinstance(lines, list) and len(lines) == 1 and isinstance(lines[0], dict) else None,
                        "observedStartupCwd": observed}
    return result


async def observe_roots_fallback(wire, workspace):
    init = await wire.request("initialize", LEGACY_ROOTS_INIT)
    require(init.get("protocolVersion") == PROTOCOL, "release-era version was not negotiated")
    await wire.send(method="notifications/initialized", params={})
    for case, file, _ in ROOT_FALLBACK_CASES:
        seq = await wire.begin("tools/call", fallback_lookup(file))
        while True:
            callback = await wire.receive()
            if "id" in callback or "method" not in callback:
                break
        require(callback.get("method") == "roots/list" and type(callback.get("id")) in (str, int),
                f"{case}: expected the server to ask this client for roots")
        if case == "empty":
            await wire.send(id=callback["id"], result={"roots": []})
        await wire.response(seq)
    return roots_fallback_summary(wire.frames, workspace)


PROMPT_PAGINATION = "prompt-pagination"
PROMPT_CURSOR = "some-bogus-cursor-value"
PROMPT_INIT = {**LEGACY_ROOTS_INIT, "capabilities": {}}
PROMPT_META = {**META, "io.modelcontextprotocol/clientCapabilities": {}}


def prompt_pagination_requests(modern):
    base = {"_meta": PROMPT_META} if modern else {}
    return (("prompts/list", base), ("prompts/list", {**base, "cursor": PROMPT_CURSOR}))


def pagination_exchanges(frames, modern):
    if not modern:
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
        ready = [i for i, row in enumerate(frames)
                 if row["direction"] == "sent" and json.loads(row["text"]) == initialized]
        require(len(ready) == 1 and len(rpc_pairs(frames[:ready[0]])) == 1,
                "legacy initialization notification did not follow its reply")
        index = ready[0]
        frames = frames[:index] + frames[index + 1:]
    pairs = rpc_pairs(frames)
    require(bool(pairs), "missing pagination handshake")
    (handshake, response), *pages = pairs
    require((handshake["method"], handshake.get("params")) == (
        ("server/discover", {"_meta": PROMPT_META}) if modern else ("initialize", PROMPT_INIT)),
        "wrong prompt pagination handshake")
    result = response.get("result")
    require(isinstance(result, dict), f"prompt pagination handshake failed: {response.get('error')}")
    require((modern and isinstance(result.get("supportedVersions"), list) and MODERN in result["supportedVersions"]
             and isinstance(result.get("capabilities"), dict))
            or (not modern and result.get("protocolVersion") == PROTOCOL),
            "prompt pagination protocol version was not established")
    return MODERN if modern else PROTOCOL, pages


def connection_digest(record):
    return digest({key: value for key, value in record.items() if key != "processFamily"})


def require_owned_lifetime(record, label, platform, *, profile=None, dialect=None):
    require("observationError" not in record, record.get("observationError"))
    require_terminal_family(record, label, platform, profile=profile, dialect=dialect)


def darwin_family_empty(record):
    family = record.get("processFamily")
    if not isinstance(family, dict) or family.get("kind") != "darwin-session-and-lineage":
        return False
    peer = record.get("peerPid")
    observed = family.get("lineage", {})
    return (type(family.get("observerPid")) is int and family["observerPid"] > 0
            and family.get("group") == peer == record.get("sessionAtBirth") == record.get("groupAtBirth")
            and family.get("birth") == record.get("peerBirth")
            and family.get("groupGone") is True and observed.get("complete") is True
            and observed.get("windowComplete") is True and observed.get("remaining") == []
            and observed.get("unidentifiedPids") == []
            and any(row["pid"] == peer and row["birth"] == family["birth"]
                    for row in observed.get("observed", ())))


def require_terminal_family(record, label, platform, *, profile, dialect):
    require(not record.get("closeTimedOut"), f"{label} timed out closing its original stdio")
    family = record.get("processFamily")
    require(type(record.get("peerPid")) is int and record["peerPid"] > 0
            and type(record.get("peerBirth")) in (int, float) and record["peerBirth"] > 0
            and "ownershipError" not in record
            and (darwin_family_empty(record) if platform.startswith("macos-") else family_empty(platform, family))
            and family["observerPid"] != record["peerPid"],
            f"{label} did not prove its original owned lifetime drained: {record.get('ownershipError', family)}")
    if profile is not None:
        require(family.get("profile") == profile and family.get("dialect") == dialect
                and family.get("connectionSha256") == connection_digest(record),
                f"{label} terminal witness belongs to a different connection or profile")


def require_clean_pagination_eof(record):
    close = record.get("afterClose") or {}
    require(close.get("stdoutEof") is True and close.get("exitCode") == 0 and close.get("bytes") == 0
            and record.get("forced") is False and not record.get("closeTimedOut"),
            "prompt pagination connection lacks independent clean EOF")


def prompt_pagination_summary(record, *, modern):
    """Verify the prompt pages and connection shutdown from the original evidence."""
    require("observationError" not in record, record.get("observationError"))
    version, pages = pagination_exchanges(record["frames"], modern)
    require(len(pages) == 2, "expected handshake and two prompt-list exchanges")
    frozen = json.loads((REFERENCE / "catalog.json").read_text(encoding="utf-8"))["catalog"]
    names = frozen["order"]["prompts"]
    first = None
    for (request, response), expected in zip(pages, prompt_pagination_requests(modern), strict=True):
        require((request["method"], request.get("params")) == expected, "unexpected prompt-list request")
        result = response.get("result")
        require(isinstance(result, dict), f"prompt-list reply failed: {response.get('error')}")
        require("nextCursor" not in result, "prompt-list reply invented nextCursor")
        prompts = result.get("prompts")
        require(isinstance(prompts, list) and all(isinstance(row, dict) for row in prompts)
                and [row.get("name") for row in prompts] == names, "reply lacks the frozen prompt names")
        for row in prompts:
            name = row["name"]
            descriptor = frozen["prompts"][name]
            arguments = row.get("arguments", [])
            require(row.get("description") == descriptor["description"] and isinstance(arguments, list)
                    and all(isinstance(arg, dict) and type(arg.get("required", False)) is bool for arg in arguments)
                    and [{"name": arg.get("name"), "required": arg.get("required", False)} for arg in arguments]
                    == descriptor["arguments"], f"reply differs from the frozen prompt descriptor for {name}")
        require(first is None or prompts == first, "wire descriptors changed after supplying the cursor")
        first = prompts
    require_clean_pagination_eof(record)
    return {"protocolVersion": version, "names": names,
            "requestIds": [request["id"] for request, _ in pages], "cleanEof": True}


async def observe_prompt_pagination(wire, modern, requests=prompt_pagination_requests):
    if modern:
        await wire.call("server/discover", {"_meta": PROMPT_META})
    else:
        await wire.call("initialize", PROMPT_INIT)
        await wire.send(method="notifications/initialized", params={})
    for method, params in requests(modern):
        await wire.call(method, params)


CATALOG_GUIDANCE = "catalog-guidance"
CATALOG_LISTS = (
    ("tools/list", "tools", "name"),
    ("resources/list", "resources", "uri"),
    ("resources/templates/list", "resourceTemplates", "uriTemplate"),
)
INVESTIGATE_VARIANTS = {
    "NullReferenceException": "NullReferenceException Investigation",
    "InvalidOperationException": "InvalidOperationException Investigation",
    "TaskCanceledException": "TaskCanceledException / OperationCanceledException Investigation",
    "ObjectDisposedException": "ObjectDisposedException Investigation",
    "crash": "App Crash Investigation",
}


def catalog_guidance_requests(modern):
    base = {"_meta": PROMPT_META} if modern else {}
    for method, _, _ in CATALOG_LISTS:
        yield method, base
        yield method, {**base, "cursor": PROMPT_CURSOR}
    if not modern:
        for symptom in INVESTIGATE_VARIANTS:
            yield "prompts/get", {"name": "investigate", "arguments": {"symptom": symptom, "app_type": "console"}}


def catalog_pages(exchanges, family, identity, registered):
    pages = []
    for _, reply in exchanges:
        result = reply.get("result")
        require(isinstance(result, dict), f"{family} list refused: {reply.get('error')}")
        require("nextCursor" not in result, f"{family} list returned nextCursor")
        page = result.get(family)
        require(isinstance(page, list) and all(isinstance(row, dict) for row in page),
                f"{family} reply lacks its catalog page")
        names = [row.get(identity) for row in page]
        require(all(isinstance(name, str) and name for name in names) and len(set(names)) == len(names),
                f"{family} page has missing or duplicate identities")
        if registered is not None:
            require(set(names) == set(registered), f"{family} page does not contain its registered identities")
        if family == "tools":
            require("start_debug" in names, "tools page lacks start_debug")
        require(family != "tools" or all(isinstance(row.get("inputSchema"), dict) for row in page),
                "tools page lacks input schemas")
        require(family != "resources" or all(isinstance(row.get("name"), str) for row in page),
                "resources page lacks descriptor names")
        pages.append(result)
    require(pages[0] == pages[1], f"{family} page changed after supplying the cursor")
    return {"entries": len(pages[0][family]), "samePage": True, "nextCursorPresent": False}


def investigation_body(reply, symptom, candidate):
    from .native_protocol_content import (
        EXCEPTION_OUTPUT_NEW, INVESTIGATE_CRASH_NEW, INVESTIGATE_CRASH_OLD, INVESTIGATE_OUTPUT_OLD, strip_notice,
    )

    result = reply.get("result")
    require(isinstance(result, dict), f"{symptom} prompt refused: {reply.get('error')}")
    messages = result.get("messages")
    require(isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict)
            and messages[0].get("role") == "user", f"{symptom} reply lacks its single user message")
    block = messages[0].get("content")
    require(isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str),
            f"{symptom} reply lacks its text content")
    body = strip_notice(block["text"])["body"]
    require(f"\n## {INVESTIGATE_VARIANTS[symptom]}\n" in "\n" + body, f"{symptom} reply has the wrong playbook")
    guidance = EXCEPTION_OUTPUT_NEW if candidate else INVESTIGATE_OUTPUT_OLD[int(symptom == "crash")]
    require(body.count("\n```\nget_exception_context()\n```" + guidance) == 1,
            f"{symptom} reply lacks its expected exception context and output guidance")
    if symptom == "crash":
        sequence = INVESTIGATE_CRASH_NEW if candidate else INVESTIGATE_CRASH_OLD
        require(body.count(sequence) == 1, "crash reply lacks its expected setup sequence")
    return body


def catalog_guidance_summary(record, *, modern, candidate):
    """Reconstruct the catalog check and legacy renders from one original connection."""
    require("observationError" not in record, record.get("observationError"))
    frames = record["frames"]
    require(all(row["text"].endswith("\n") for row in frames), "truncated stdio frame")
    handshake, exchanges = pagination_exchanges(frames, modern)
    expected = tuple(catalog_guidance_requests(modern))
    require(len(exchanges) == len(expected), "wrong catalog/guidance exchange count")
    require(all((request["method"], request.get("params")) == wanted
                for (request, _), wanted in zip(exchanges, expected, strict=True)),
            "unexpected catalog/guidance request")
    require_clean_pagination_eof(record)
    close = record["afterClose"]
    require(close.get("text") == "" and close.get("truncated") is False, "catalog connection lacks clean EOF")
    frozen = json.loads((REFERENCE / "catalog.json").read_text(encoding="utf-8"))["catalog"]
    catalog, guidance, bodies = {}, {}, {}
    for index, (method, family, identity) in enumerate(CATALOG_LISTS):
        page_pairs = exchanges[2 * index:2 * index + 2]
        row: dict = {"requestIds": [request["id"] for request, _ in page_pairs]}
        catalog[method] = row
        try:
            frozen_names = None if candidate and (family == "tools" or (modern and family == "resources")) else frozen[family]
            row.update(catalog_pages(page_pairs, family, identity, frozen_names))
        except ValueError as error:
            row["error"] = str(error)
    observation = {"protocolVersion": handshake, "catalog": catalog, "cleanEof": True}
    if not modern:
        from .native_protocol_content import text_digest

        for symptom, (request, reply) in zip(INVESTIGATE_VARIANTS, exchanges[2 * len(CATALOG_LISTS):], strict=True):
            row = {"requestId": request["id"]}
            guidance[symptom] = row
            try:
                body = investigation_body(reply, symptom, candidate)
                bodies[symptom] = body
                row["bodySha256"] = text_digest(body)
                row["description"] = reply["result"].get("description")
            except ValueError as error:
                row["error"] = str(error)
        observation["guidance"] = guidance
    return observation, bodies


NEGOTIATION = "negotiation"
ENCODING = "encoding"
ROOTS_FALLBACK = "roots-fallback"
PLATFORM_REFUSAL = "platform-refusal"
TARGET_FREE = (ROOTS_FALLBACK, PROMPT_PAGINATION, CATALOG_GUIDANCE)
PROFILES = (NEGOTIATION, ENCODING, *TARGET_FREE, PLATFORM_REFUSAL)
MODULE = "tests.native_protocol_negotiation"
NCD043_IDENTITY = ("NCD043_CARD", "NCD043_SCOPE", "NCD043_PLATFORM", "NCD043_JOB_ID")
NCD007_IDENTITY = ("NCD007_CARD", "NCD007_SCOPE", "NCD007_MODE", "NCD007_INSTALL_PLATFORM",
                   "NCD007_PLATFORM", "NCD007_JOB_ID")


def hosted_work():
    env = os.environ
    require(
        env.get("GITHUB_ACTIONS") == "true" and env.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and env.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp",
        "hosted project runner required",
    )
    if env.get("GITHUB_JOB") == "candidate-debugger":
        require(not any(key in env for key in (*NCD007_IDENTITY, *NCD043_IDENTITY)),
                "conflicting assembly debugger identity")
        platform = assembled_label(env.get("RUNNER_OS"), env.get("RUNNER_ARCH"))
        work = admit_assembled(platform)
        require(work.is_dir() and work.resolve(strict=True) == work, "invalid registered debugger root")
        return platform, work
    platform = {"Windows": "windows-x64", "Linux": "linux-x64"}.get(env.get("RUNNER_OS"))
    require(platform is not None, "invalid hosted platform")
    debugger_job = env.get("GITHUB_JOB") == "debugger-qualification"
    if debugger_job or any(key in env for key in NCD007_IDENTITY):
        from .native_debugger_qualification_pair import LABEL, admit

        require(not any(key in env for key in NCD043_IDENTITY), "conflicting card identity")
        stamp = admit(platform, TESTS.parent)
        work = pair.owned_scratch(LABEL, platform, stamp["runId"], stamp["attempt"])
        require(work.is_dir() and work.resolve(strict=True) == work, "invalid NCD-007 root")
        return platform, work

    run, attempt = env["GITHUB_RUN_ID"], env["GITHUB_RUN_ATTEMPT"]
    require(run.isdecimal() and attempt.isdecimal(), "invalid hosted attempt")
    return platform, pair.owned_scratch("043-content", platform, int(run), int(attempt)) / "work"


def installed_side(platform, work, peer, arguments):
    windows = platform == "windows-x64"
    directory = "installed" if os.environ.get("GITHUB_JOB") == "candidate-debugger" else "install"
    native = work / directory / ("NetCoreDbg.Mcp.Stateless.exe" if windows else "NetCoreDbg.Mcp.Stateless")
    reference = work / "reference/env" / ("Scripts/netcoredbg-mcp.exe" if windows else "bin/netcoredbg-mcp")
    require(peer.resolve(strict=True) == peer and peer.is_file() and (
        (peer == native and list(arguments) == ["--legacy-compat"]) or (peer == reference and not arguments)),
        "only the two installed MCP registration entries may be observed")
    return "candidate" if peer == native else "reference"


async def capture(peer, arguments, workspace, env, *, observe_family, profile=NEGOTIATION, encoding_fixture=None):
    """Exercise independent first-wire clients in the dedicated hosted observer."""
    platform, work = hosted_work()
    side = installed_side(platform, work, peer, arguments)
    require(workspace.resolve().is_relative_to(work), "negotiation workspace must belong to this attempt")
    workspace.mkdir(parents=True)
    markers = []
    if profile == PLATFORM_REFUSAL:
        from .native_protocol_qualification_desktop import linux_probe

        dialects = (("legacy", linux_probe),)
    elif profile in (PROMPT_PAGINATION, CATALOG_GUIDANCE):
        requests = catalog_guidance_requests if profile == CATALOG_GUIDANCE else prompt_pagination_requests
        dialects = (("legacy", lambda wire, _: observe_prompt_pagination(wire, False, requests)),)
        if side == "candidate":
            dialects += (("modern", lambda wire, _: observe_prompt_pagination(wire, True, requests)),)
    elif profile == ROOTS_FALLBACK:
        for _, name, marker in ROOT_FALLBACK_CASES:
            (workspace / name).write_bytes((marker + "\n").encode("utf-8"))
        dialects = (("legacy", lambda wire, _: observe_roots_fallback(wire, workspace)),)
    elif profile == NEGOTIATION:
        for name in ("First", "Second"):
            root = workspace / name
            root.mkdir()
            line = f"public class {name}OwnedRoot {{}}"
            (root / "Marker.cs").write_text(line + "\n", encoding="utf-8")
            markers.append((root, line))
        dialects = (("modern", observe_modern), ("legacy", legacy))
    else:
        from . import native_protocol_encoding as encoding
        require(encoding_fixture.resolve(strict=True) == work / "fixture", "encoding requires the owned source fixture")
        arguments = [*arguments, "--project", str(encoding_fixture)]
        dialects = (("modern", lambda wire, _: encoding.observe(wire, True)),
                    ("legacy", lambda wire, _: encoding.observe(wire, False)))
    outcomes = {}
    for dialect, observe in dialects:
        stderr = workspace / (dialect + ".stderr")
        async with AsyncExitStack() as stack:
            log = stack.enter_context(stderr.open("xb"))
            family = None
            process_options = {}
            if platform.startswith("macos-"):
                from .native_install_journey import Family

                family = Family()
                await stack.enter_async_context(family.monitor_shutdown())
                process_options["start_new_session"] = True
            proc = await asyncio.create_subprocess_exec(str(peer), *arguments, cwd=workspace, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                limit=4 * 1024 * 1024, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
                **process_options)
            wire = NotificationWire(proc)
            result: dict = {
                "frames": wire.frames, "exchanges": wire.exchanges,
                "command": [str(peer), *arguments], "startupCwd": str(workspace),
                "peerPid": proc.pid,
            }
            try:
                result["peerBirth"] = psutil.Process(proc.pid).create_time()
                if family is not None:
                    result.update(groupAtBirth=os.getpgid(proc.pid), sessionAtBirth=os.getsid(proc.pid))
                    require(result["groupAtBirth"] == result["sessionAtBirth"] == proc.pid and family.sample()
                            and family.identities().get(proc.pid) == result["peerBirth"],
                            "Cannot attest the original private Darwin session")
                async with asyncio.timeout(60):
                    result["observation"] = await observe(wire, markers)
            except (ValueError, KeyError, OSError, TimeoutError, psutil.Error) as exc:
                result["observationError"] = type(exc).__name__ + ": " + str(exc)
            finally:
                stdin, stdout = proc.stdin, proc.stdout
                assert stdin is not None and stdout is not None
                stdin.close()
                forced = False
                try:
                    async with asyncio.timeout(15):
                        prefix = bytearray()
                        count = 0
                        while chunk := await stdout.read(4096):
                            count += len(chunk)
                            if len(prefix) < 65536:
                                prefix.extend(chunk[:65536 - len(prefix)])
                        code = await proc.wait()
                        result["afterClose"] = {"text": prefix.decode("utf-8", errors="replace"), "bytes": count,
                                                "truncated": len(prefix) != count, "stdoutEof": True, "exitCode": code}
                except TimeoutError:
                    result["closeTimedOut"] = True
                    if proc.returncode is None:
                        try:
                            proc.kill()
                            forced = True
                        except ProcessLookupError:
                            pass
                        try:
                            await asyncio.wait_for(proc.wait(), 10)
                        except TimeoutError:
                            result["peerWaitTimedOut"] = True
                else:
                    # The peer was reaped. A separate kernel witness can still find an EOF-time orphan.
                    try:
                        if family is not None:
                            lineage = await family.closed()
                            group_gone = False
                            if result.get("groupAtBirth") == result.get("sessionAtBirth") == proc.pid:
                                try:
                                    os.killpg(proc.pid, 0)  # Existence only. Do not send a signal to the group.
                                except ProcessLookupError:
                                    group_gone = True
                            result["processFamily"] = {"kind": "darwin-session-and-lineage", "observerPid": os.getpid(),
                                                       "group": proc.pid, "birth": result.get("peerBirth"),
                                                       "groupGone": group_gone, "lineage": lineage}
                        else:
                            initial = observe_family()
                            if not family_empty(platform, initial):
                                result["processFamilyBeforeDrain"] = initial
                            result["processFamily"] = await wait_for_family(platform, observe_family, initial)
                    except OSError as exc:
                        result["ownershipError"] = f"{type(exc).__name__}: {exc}"
                result["forced"] = forced
            outcomes[dialect] = result
            witness = result.get("processFamily")
            if witness is not None:
                witness.update(profile=profile, dialect=dialect, connectionSha256=connection_digest(result))
            if not (darwin_family_empty(result) if family is not None else family_empty(platform, witness)):
                break
    if profile == ROOTS_FALLBACK:
        require(all((workspace / file).read_bytes() == (marker + "\n").encode("utf-8")
                    for _, file, marker in ROOT_FALLBACK_CASES), "read-only CWD markers were modified")
    return outcomes


def capture_installed(profile, peer, arguments, workspace, adapter, retain, *, encoding_fixture=None):
    """Retain the worker's records before interpreting an uncertain or live family."""
    platform, work = hosted_work()
    side = installed_side(platform, work, peer, arguments)
    command = [sys.executable, "-B", "-m", MODULE, profile, str(workspace), str(peer), str(adapter)]
    if encoding_fixture is not None:
        command.extend(("--encoding-fixture", str(encoding_fixture)))
    command.extend(("--", *arguments))
    keys = ("GITHUB_ACTIONS", "GITHUB_REPOSITORY", "RUNNER_ENVIRONMENT", "RUNNER_OS", "RUNNER_TEMP",
            "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_EVENT_NAME", "GITHUB_JOB", "GITHUB_SHA",
            "GITHUB_EVENT_PATH", "GITHUB_REF", "GITHUB_WORKFLOW_SHA", "RUNNER_ARCH", "ImageOS", "ImageVersion",
            "CANDIDATE_SCOPE", "CANDIDATE_MODE", "CANDIDATE_RUN", "INSTALL_PLATFORM", *NCD043_IDENTITY, *NCD007_IDENTITY,
            "PROCESSOR_ARCHITECTURE", "PROCESSOR_ARCHITEW6432",
            "SystemRoot", "WINDIR", "PATH", "DOTNET_ROOT", "DOTNET_ROOT_X64", "LD_LIBRARY_PATH")
    env = {key: os.environ[key] for key in keys if key in os.environ}
    try:
        child = subprocess.run(command, cwd=TESTS.parent, env=env, stdout=subprocess.PIPE, check=True, timeout=185)
        require(0 < len(child.stdout) <= pair.MAX_ARTIFACT_BYTES, "invalid worker output size")
        records = json.loads(child.stdout)
        expected = ("legacy",) if (profile in (ROOTS_FALLBACK, PLATFORM_REFUSAL)
                                   or profile in TARGET_FREE and side == "reference") else (
                       ("legacy", "modern") if profile in TARGET_FREE else ("modern", "legacy"))
        require(isinstance(records, dict) and 0 < len(records) <= len(expected)
                and records.keys() == set(expected[:len(records)]), "invalid worker dialect records")
        expected_command = [str(peer), *arguments]
        if encoding_fixture is not None:
            expected_command.extend(("--project", str(encoding_fixture)))
        require(all(isinstance(record, dict) and record.get("command") == expected_command
                    and record.get("startupCwd") == str(workspace) for record in records.values()),
                "worker reported a different installed peer or workspace")
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Negotiation worker failed for {side}/{profile}: {exc}") from exc
    retain(records)
    for dialect, record in records.items():
        require_terminal_family(record, f"{side}/{profile}/{dialect}", platform, profile=profile, dialect=dialect)
    require(records.keys() == set(expected), f"incomplete {side}/{profile} negotiation")
    return records


def observe_worker(profile, workspace, peer, adapter, arguments, encoding_fixture):
    platform, work = hosted_work()
    require(workspace.resolve() == workspace and
            (platform in ADDITIONAL or sys.platform == pair.RUNNERS[platform][1]),
            "Expected the hosted worker platform and an unlinked workspace")
    side = installed_side(platform, work, peer, arguments)
    if profile == PLATFORM_REFUSAL:
        from .native_protocol_qualification_job import hosted

        require(platform == "linux-x64", "Platform refusal is only observed on Linux")
        hosted(platform)
        allowed = {work / f"linux-ui-{side}"}
    else:
        allowed = {work / "run" / f"{side}-{profile}"}
        if profile == NEGOTIATION:
            allowed.add(work / "negotiation" / side)
        else:
            allowed.add(work / "run" / side)
    require(workspace in allowed and not workspace.exists(), "Expected a fresh workspace for this attempt and profile")
    unprovisioned = profile in TARGET_FREE and adapter == work / "not-provisioned-debugger" and not adapter.exists()
    if platform in ADDITIONAL:
        origin = json.loads((work / "evidence/origin.json").read_bytes())
        require(replay_platform(origin) == platform and origin["sourceSha"] == os.environ["GITHUB_SHA"]
                and adapter.is_file() and adapter.resolve(strict=True) == adapter
                and adapter.is_relative_to(work / "stock")
                and origin["stockAdapter"] == {"path": str(adapter), "sha256": pair.sha256(adapter)},
                "Expected the assembled attempt's pinned stock debugger")
    else:
        require(unprovisioned or (adapter.is_file() and adapter.name == pair.STOCK[platform][2]
                                  and adapter.resolve(strict=True).is_relative_to(work / "stock")),
                "Expected the attempt's pinned stock debugger or the target-free placeholder")
    expected_fixture = work / "fixture" if profile == ENCODING else None
    require(encoding_fixture == expected_fixture and (encoding_fixture is None or (
        encoding_fixture.is_dir() and encoding_fixture.resolve(strict=True) == encoding_fixture)),
        "Unexpected encoding fixture for this attempt and profile")
    env = pair.environment(workspace, peer, adapter)
    if side == "candidate":
        pair.require_no_python(env)
    if platform.startswith("macos-"):
        return asyncio.run(capture(peer, arguments, workspace, env, observe_family=None,
                                   profile=profile, encoding_fixture=encoding_fixture))
    with consumer_family(windows_liveness=True) as observe:
        return asyncio.run(capture(peer, arguments, workspace, env, observe_family=observe,
                                   profile=profile, encoding_fixture=encoding_fixture))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("workspace", type=Path)
    parser.add_argument("peer", type=Path)
    parser.add_argument("adapter", type=Path)
    parser.add_argument("--encoding-fixture", type=Path)
    inputs = sys.argv[1:]
    delimiter = inputs.index("--") if "--" in inputs else len(inputs)
    args = parser.parse_args(inputs[:delimiter])
    require(delimiter < len(inputs), "Expected fixed installed registration arguments")
    result = observe_worker(args.profile, args.workspace, args.peer, args.adapter, inputs[delimiter + 1:], args.encoding_fixture)
    data = encoded(result)
    require(len(data) <= pair.MAX_ARTIFACT_BYTES, "Negotiation worker output exceeds the artifact bound")
    sys.stdout.buffer.write(data)


if __name__ == "__main__":
    main()
