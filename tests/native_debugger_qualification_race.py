"""Bind the native restart-to-EOF journey to its installed server and original wires."""

import asyncio
import hashlib
import json
import os
import shutil
from functools import partial
from pathlib import Path, PurePosixPath, PureWindowsPath

from . import native_debugger_qualification_controlled as control
from . import native_installed_pair as pair
from . import native_protocol_mux as mux
from . import native_protocol_mux_transport as transport
from .native_debugger_qualification_lifecycle import InstalledLifecycle
from .native_debugger_qualification_pair import CARD, PreparedDebuggerPair
from .native_lifecycle_launch import adapter_transcript
from .native_protocol_active import STATE
from .native_protocol_content_runner import allocate_mux_root
from .native_protocol_mux_active import idle_state, resource
from .native_replacement_verify import load, require


def _frames(rows):
    result = []
    for row in rows:
        text = row["text"]
        raw = text.encode("utf-8")
        require(
            len(raw) == row["bytes"] and hashlib.sha256(raw).hexdigest() == row["sha256"],
            "Controlled mux frame differs from its original bytes",
        )
        direction, message = row["direction"], json.loads(text)
        require(
            direction in ("sent", "received")
            and isinstance(message, dict)
            and message.get("jsonrpc") == "2.0",
            "Invalid controlled mux frame",
        )
        result.append((direction, message))
    return result


def _exchange(frames, key, method, params, *, allow_unknown=False):
    sent = [
        (idx, row)
        for idx, (direction, row) in enumerate(frames)
        if direction == "sent"
        and type(row.get("id")) is int
        and row["id"] == key
        and "method" in row
    ]
    received = [
        (idx, row)
        for idx, (direction, row) in enumerate(frames)
        if direction == "received"
        and type(row.get("id")) is int
        and row["id"] == key
        and "method" not in row
    ]
    require(
        len(sent) == 1
        and sent[0][1] == {"jsonrpc": "2.0", "id": key, "method": method, "params": params},
        f"Missing original {method} request {key}",
    )
    require(
        (allow_unknown and not received) or (len(received) == 1 and sent[0][0] < received[0][0]),
        f"Missing or repeated {method} reply {key}",
    )
    return sent[0][0], received[0] if received else None


def replay_originals(report, wires, journal, origin):
    require(
        origin["card"] == CARD and wires["endpoint"] == report["endpoint"],
        "Controlled evidence belongs to a different run",
    )
    result = report["journey"]
    cleanup = report["cleanup"]
    require(
        cleanup["confirmed"] is True
        and cleanup["receiverEof"] == {"a": None, "b": None}
        and cleanup["shims"]
        == dict.fromkeys(mux.CLIENTS, {"exit_code": 0, "natural": True, "eof": True}),
        "The original controlled mux receivers did not drain naturally",
    )
    logs = report["originalLogs"]
    require(
        transport.announced(logs["daemon"], logs["control"]),
        "Missing original controlled daemon endpoint",
    )
    endpoints = []
    for client in mux.CLIENTS:
        owner = transport.spawn_line(logs["shims"][client])
        require(
            owner
            and owner.get("status") == "ok"
            and owner.get("ipc")
            and owner["ipc"] == report["owners"][client]["endpoint"],
            "Missing controlled owner binding",
        )
        endpoints.append(owner["ipc"])
    require(len(set(endpoints)) == 2, "The two controlled clients shared an owner")
    path_type = PureWindowsPath if origin["platform"] == "windows-x64" else PurePosixPath
    servers = result["upstreams"]
    require(
        len({(row["pid"], row["birth"]) for row in servers}) == len(servers) == 2
        and all(
            path_type(row["command"][0].strip('"')) == path_type(origin["candidateEntry"])
            and row["command"][1] == "--legacy-compat"
            for row in servers
        ),
        "The observed upstreams did not use the registered native apphost",
    )

    a, b = (_frames(wires["clients"][client]) for client in mux.CLIENTS)
    old, fresh = (result[key] for key in ("old", "fresh"))
    evaluation = result["evaluation"]
    restart = result["restart"]
    stop = result["stop"]
    stale = result["stale"]
    subscribed, subscription_reply = _exchange(
        a, result["subscriptionId"], "resources/subscribe", {"uri": STATE}
    )
    require(subscription_reply[1].get("result") == {}, "A state subscription was not acknowledged")
    eval_sent, eval_reply = _exchange(
        a,
        evaluation["requestId"],
        "tools/call",
        {
            "name": "evaluate_expression",
            "arguments": {"expression": control.EXPRESSION, "frame_id": old["frame"]},
        },
    )
    restart_sent, restart_reply = _exchange(
        a,
        restart["requestId"],
        "tools/call",
        {
            "name": "restart_debug",
            "arguments": {"rebuild": False},
        },
    )
    stale_sent, stale_reply = _exchange(
        a,
        stale["id"],
        "tools/call",
        {
            "name": "get_scopes",
            "arguments": {"frame_id": old["frame"]},
        },
    )
    stop_sent, stop_reply = _exchange(
        a,
        stop["requestId"],
        "tools/call",
        {
            "name": "stop_debug",
            "arguments": {},
        },
        allow_unknown=True,
    )
    require(
        subscribed
        < subscription_reply[0]
        < eval_sent
        < restart_sent
        < evaluation["releaseFrameCount"]
        <= restart_reply[0]
        < stale_sent
        < stale_reply[0]
        < stop_sent,
        "Controlled MCP operations are out of order",
    )
    require(
        control.evaluation_outcome(
            eval_reply[1], before_release=eval_reply[0] < evaluation["releaseFrameCount"]
        )
        == evaluation["kind"]
        and control.require_tool_reply(restart_reply[1])["data"]["success"] is True,
        "The held evaluation or successful restart did not replay",
    )
    _, body = control.tool_reply(stale_reply[1])
    require(
        stale_reply[1] == stale
        and body.get("error") == "Call get_call_stack for the current stopped context first."
        and body.get("data") is None,
        "Stale frame refusal did not replay",
    )
    cancelled = [
        idx
        for idx, (direction, row) in enumerate(a)
        if direction == "sent"
        and row.get("method") == "notifications/cancelled"
        and row.get("params", {}).get("requestId") == stop["requestId"]
    ]
    require(
        len(cancelled) == 1
        and stop_sent < cancelled[0] < stop["releaseFrameCount"]
        and stop["stdinClosedBeforeRelease"] is True
        and stop["receiverEof"] is True,
        "Missing original cancellation and stdin EOF before stop release",
    )
    stop_id = stop["requestId"]
    recovered = {
        "replied": {stop_id: stop_reply[1]} if stop_reply else {},
        "unknown": [] if stop_reply else [stop_id],
    }
    sample = stop["replySample"]
    require(
        stop_reply is None or sample is not None and sample["frame"] == stop_reply[0],
        "The stop reply sample belongs to a different frame",
    )
    require(
        control.stop_outcome(recovered, stop_id, sample)["kind"] == stop["kind"],
        "The stop outcome did not replay",
    )
    updates = {
        client: [
            idx
            for idx, (direction, frame) in enumerate(rows)
            if direction == "received" and frame.get("method") == "notifications/resources/updated"
        ]
        for client, rows in (("a", a), ("b", b))
    }
    require(
        any(
            subscription_reply[0] < idx < stop["releaseFrameCount"]
            and a[idx][1].get("params") == {"uri": STATE}
            for idx in updates["a"]
        )
        and not updates["b"],
        "A state notifications were not observed on their own receiver",
    )
    prior_reply = -1
    for phase in ("before", "during", "after"):
        marker = result["b"][phase]
        state_sent, state = _exchange(b, marker["state"], "resources/read", {"uri": STATE})
        ping_sent, ping = _exchange(b, marker["ping"], "ping", {})
        require(
            prior_reply < state_sent < state[0] < ping_sent < ping[0],
            "B reused an earlier receiving exchange",
        )
        prior_reply = ping[0]
        require(
            idle_state(json.loads(resource({"response": state[1]}, STATE)))
            and ping[1].get("result") == {},
            "B lost the ability to read and respond independently",
        )
    require(
        old["retired"] is True
        and fresh["retired"] is True
        and control.verify_transcript(journal, old["frame"], fresh["frame"]) == result["sequences"],
        "The DAP journal did not replay on both retired generations",
    )
    return result


def capture(
    prepared: PreparedDebuggerPair, lifecycle: InstalledLifecycle, mux_executable: Path
) -> dict:
    origin = prepared.origin
    platform = origin["platform"]
    asset, digest, size = mux.download(platform)
    require(
        mux_executable.name == asset and mux_executable.is_relative_to(prepared.scratch),
        "Expected the staged mux asset for this run",
    )
    mux.check(mux_executable, digest, size)
    for path in (lifecycle.controlled_adapter, lifecycle.program):
        require(
            path.resolve(strict=True).is_relative_to(prepared.scratch), "Unowned controlled fixture"
        )
    fixture = control.Control(prepared.scratch / "restart-control", lifecycle.controlled_adapter)
    output = prepared.evidence / "controlled-restart"
    output.mkdir()
    launch = {
        "server": [str(prepared.candidate), "--legacy-compat"],
        "env": {
            **pair.environment(fixture.directory, prepared.candidate, fixture.adapter),
            **fixture.env,
        },
    }
    root = allocate_mux_root(platform, os.environ)
    side = mux.derive_side(
        platform,
        mux_executable,
        root,
        "candidate",
        launch,
        ambient=Path(mux.ambient_temp(platform)),
    )
    pair.require_no_python(side["env"])
    for client in side["clients"]:
        with Path(client["marker"]).open("x", encoding="utf-8") as marker:
            marker.write(f"// Owned root for client {client['client']}\n")
    observer = partial(
        control.journey, control=fixture, program=lifecycle.program, native=prepared.candidate
    )
    pair.save(
        output / "identity.json",
        {
            "origin": origin,
            "namespace": str(root),
            "muxSha256": digest,
            "adapterSha256": pair.sha256(lifecycle.controlled_adapter),
        },
    )
    try:
        result = asyncio.run(
            transport.capture(
                side, mux_executable, observer, output, with_daemon=True, record_commands=True
            )
        )
        pair.save(output / "result.json", result)
    finally:
        if fixture.journal.is_file():
            shutil.copyfile(fixture.journal, output / fixture.journal.name)
    return replay_originals(
        result,
        load(output / "wires.json"),
        adapter_transcript(output / fixture.journal.name),
        origin,
    )
