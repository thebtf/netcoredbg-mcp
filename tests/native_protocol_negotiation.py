"""Read-only modern stdio diagnostic on a new caller-owned connection; no process launch."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path

from .installed_reference_consumer import PROTOCOL, require
from .native_protocol_subscriptions import NotificationWire

MODERN = "2026-07-28"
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
        require(msg.get("jsonrpc") == "2.0", "wrong JSON-RPC version")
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
                        and Path(data["project_root"]) == root and isinstance(lines, list) and len(lines) == 1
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
    init = await wire.request("initialize", {"protocolVersion": PROTOCOL,
                              "clientInfo": {"name": "installed-negotiation", "version": "1"},
                              "capabilities": {"roots": {}}})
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


async def capture(peer, arguments, workspace, env, *, encoding_fixture=None):
    """Exercise independent first-wire clients only on the disposable project runner."""
    require(os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
            and os.environ.get("GITHUB_REPOSITORY") == "thebtf/netcoredbg-mcp", "hosted project runner required")
    run, attempt = os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_RUN_ATTEMPT"]
    require(run.isdecimal() and attempt.isdecimal(), "invalid hosted attempt")
    platform = {"Windows": "windows-x64", "Linux": "linux-x64"}[os.environ["RUNNER_OS"]]
    work = Path(os.environ["RUNNER_TEMP"]).resolve(strict=True) / f"ncd-043-content-{platform}-{run}-{attempt}" / "work"
    require(workspace.resolve().is_relative_to(work) and peer.resolve(strict=True).is_relative_to(work),
            "negotiation workspace and installed peer must belong to this attempt")
    windows = platform == "windows-x64"
    native = work / "install" / ("NetCoreDbg.Mcp.Stateless.exe" if windows else "NetCoreDbg.Mcp.Stateless")
    reference = work / "reference/env" / ("Scripts/netcoredbg-mcp.exe" if windows else "bin/netcoredbg-mcp")
    require((peer == native and list(arguments) == ["--legacy-compat"]) or (peer == reference and not arguments),
            "only the two installed MCP registration entries may be observed")
    workspace.mkdir(parents=True)
    markers = []
    if encoding_fixture is None:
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
        with stderr.open("xb") as log:
            proc = await asyncio.create_subprocess_exec(str(peer), *arguments, cwd=workspace, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                limit=4 * 1024 * 1024, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            wire = NotificationWire(proc)
            result: dict = {"frames": wire.frames}
            try:
                async with asyncio.timeout(60):
                    result["observation"] = await observe(wire, markers)
            except (ValueError, KeyError, OSError, TimeoutError) as exc:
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
                    if proc.returncode is None:
                        proc.kill()
                        forced = True
                    await asyncio.wait_for(proc.wait(), 10)
                    result["closeTimedOut"] = True
                result["forced"] = forced
            outcomes[dialect] = result
    return outcomes
