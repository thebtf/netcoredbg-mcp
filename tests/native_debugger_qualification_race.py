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
    if received:
        _, reply = received[0]
        require(("result" in reply) != ("error" in reply),
                f"The original {method} reply must contain exactly one outcome")
    return sent[0][0], received[0] if received else None


EVENTS = (
    "b-before",
    "launch",
    "old-generation-born",
    "old-stack-request",
    "evaluate-held",
    "b-during",
    "restart-transition",
    "evaluate-release",
    "evaluate-written",
    "restart-disconnect-held",
    "restart-release",
    "evaluate-reply",
    "restart-reply",
    "fresh-generation-born",
    "old-retired",
    "fresh-stack-request",
    "stop-request",
    "stop-disconnect-held",
    "stop-cancelled",
    "stdin-close",
    "held-through-eof",
    "stop-release",
    "receiver-eof",
    "receiver-exit",
    "stop-reply",
    "owner-retired",
    "b-after",
)
REQUIRED_EVENTS = tuple(name for name in EVENTS if name != "stop-reply")


def _canonical(events) -> str:
    data = json.dumps(events, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(data).hexdigest()


def _request(frames, ident, name):
    found = [
        index
        for index, (direction, message) in enumerate(frames)
        if direction == "sent"
        and message.get("id") == ident
        and message.get("method") == "tools/call"
        and message.get("params", {}).get("name") == name
    ]
    require(len(found) == 1, f"The original wire does not carry one {name} request {ident}")
    return found[0]


def _reply(frames, start, ident):
    found = [
        index
        for index, (direction, message) in enumerate(frames)
        if index > start
        and direction == "received"
        and message.get("id") == ident
        and "method" not in message
    ]
    require(len(found) == 1, f"The original wire does not carry one reply {ident}")
    return found[0]


def _generation_parties(journal, generation):
    """The adapter and child the journal recorded for one generation, as births."""
    segment = control.generations(journal)[generation]
    parties = []
    for row in segment:
        if row.get("kind") in ("startup", "descendant"):
            pid, ticks = row.get("processId"), row.get("processStartTimeUtcTicks")
            require(type(pid) is int and pid > 0 and type(ticks) is int and ticks > 0,
                    f"Generation {generation + 1} has no recorded PID and birth")
            parties.append((pid, (ticks - control.TICKS_AT_UNIX_EPOCH) / 10_000))
    require(len(parties) == 2, f"Generation {generation + 1} did not record two process births")
    return parties


def verify_timeline(stored, report, streams, journal):
    """Rebuild the causal chain from its own locators, not from the report's summary."""
    require(isinstance(stored, dict) and set(stored) == {"sha256", "events"},
            "Malformed controlled timeline envelope")
    events = stored["events"]
    require(isinstance(events, list) and events, "The controlled timeline has no events")
    require(_canonical(events) == stored["sha256"],
            "The controlled timeline digest does not cover its own events")
    for row in events:
        require(isinstance(row, dict) and type(row.get("order")) is int
                and isinstance(row.get("event"), str), "Malformed controlled timeline event")
    require([row["order"] for row in events] == list(range(1, len(events) + 1)),
            "The controlled timeline is not contiguous")
    by = {}
    for row in events:
        require(row["event"] in EVENTS and row["event"] not in by,
                f"Unknown or repeated controlled timeline event: {row['event']}")
        by[row["event"]] = row
    for name in REQUIRED_EVENTS:
        require(name in by, f"The controlled timeline omits {name}")
    timed_replies = {"evaluate-reply", "stop-reply"}
    fixed_order = [name for name in EVENTS if name in by and name not in timed_replies]
    require([row["event"] for row in events if row["event"] not in timed_replies] == fixed_order,
            "The controlled timeline events are not in causal order")

    def at(name, direction):
        locator = by[name].get("wire")
        require(isinstance(locator, dict) and set(locator) == {"client", "frame"}
                and type(locator["frame"]) is int and locator["client"] in streams,
                f"{name} has no usable wire locator")
        frames = streams[locator["client"]]
        index = locator["frame"]
        require(0 <= index < len(frames), f"{name} points outside its original wire")
        actual, message = frames[index]
        require(actual == direction, f"{name} is not anchored at a {direction} frame")
        return index, message

    def journaled(name, kind, command=None):
        anchor = by[name].get("journal")
        require(isinstance(anchor, dict)
                and set(anchor) == {"generation", "row", "kind", "command", "sequence"},
                f"{name} has no usable journal locator")
        generations = control.generations(journal)
        require(type(anchor["generation"]) is int
                and 0 <= anchor["generation"] < len(generations),
                f"{name} names a generation the journal does not have")
        rows = generations[anchor["generation"]]
        row = anchor["row"]
        require(type(row) is int and 0 <= row < len(rows),
                f"{name} points outside its controlled DAP generation")
        record = rows[row]
        require(record.get("kind") == kind and record.get("command") == command
                and record.get("sequence") == anchor["sequence"],
                f"{name} does not address its own journal record")
        return anchor["generation"], row

    journey = report["journey"]
    old, fresh = journey["old"], journey["fresh"]
    evaluation, restart = journey["evaluation"], journey["restart"]
    stop = journey["stop"]

    launch_index, launch = at("launch", "received")
    launch_request = _request(streams["a"], launch.get("id"), "start_debug")
    require(launch_index > launch_request, "The launch reply precedes its own request")
    old_birth = journaled("old-generation-born", "startup")
    fresh_birth = journaled("fresh-generation-born", "startup")
    require(journaled("launch", "request", "launch")[0] == 0,
            "The launch did not belong to the first generation")
    require((old_birth[0], fresh_birth[0]) == (0, 1),
            "The generations are not anchored in birth order")
    require(by["old-generation-born"]["processes"]
            == control.process_sample(old["processes"])
            and by["fresh-generation-born"]["processes"]
            == control.process_sample(fresh["processes"]),
            "A timeline birth does not match its captured process incarnations")
    old_incarnations = {
        (row["pid"], row["birth"]) for row in by["old-generation-born"]["processes"].values()
        if isinstance(row, dict)
    }
    fresh_incarnations = {
        (row["pid"], row["birth"]) for row in by["fresh-generation-born"]["processes"].values()
        if isinstance(row, dict)
    }
    require(len(old_incarnations) == len(fresh_incarnations) == 2
            and not old_incarnations & fresh_incarnations,
            "A controlled process incarnation was reused across generations")
    for generation, captured in ((0, old_incarnations), (1, fresh_incarnations)):
        known = dict(captured)
        recorded = _generation_parties(journal, generation)
        require(
            {pid for pid, _ in recorded} == set(known)
            and all(
                abs(known[pid] * 1000 - birth_ms) <= control.BIRTH_TOLERANCE_MS
                for pid, birth_ms in recorded
            ),
            f"The journal births of generation {generation + 1} "
            "do not match the captured processes",
        )

    stack_index, stack = at("old-stack-request", "sent")
    require(_request(streams["a"], stack["id"], "get_call_stack") == stack_index,
            "The old stack request is not the recorded call")
    old_stack_reply = control.require_tool_reply(streams["a"][_reply(streams["a"], stack_index, stack["id"])][1])
    frames = old_stack_reply.get("data", {}).get("frames")
    require(isinstance(frames, list) and frames and frames[0].get("id") == old["frame"],
            "The old stack exchange did not issue the reported frame")
    evaluate_index, evaluate_call = at("evaluate-held", "sent")
    require(_request(streams["a"], evaluate_call.get("id"), "evaluate_expression")
            == evaluate_index, "The held evaluate is not the recorded call")
    require(evaluate_call["params"]["arguments"] == {
        "expression": control.EXPRESSION, "frame_id": old["frame"]},
        "The held evaluate did not address the old stopped frame")

    transition_index, transition = at("restart-transition", "received")
    require(control.require_tool_reply(transition).get("state") == "unknown",
            "The restart transition was not witnessed by a state-unknown reply")
    require(_reply(streams["a"], _request(streams["a"], transition.get("id"), "get_debug_state"),
                   transition.get("id")) == transition_index,
            "The restart transition reply is not the polled state reply")

    require(by["evaluate-release"]["wire"]["frame"] == evaluation["releaseFrameCount"],
            "The evaluation release mark differs from the recorded frame count")
    journaled("evaluate-written", "evaluate-response-written")
    require(journaled("restart-disconnect-held", "request", "disconnect")[0] == 0,
            "The restart disconnect is not in the old generation")
    require(by["restart-release"]["order"] > by["restart-disconnect-held"]["order"],
            "The restart release preceded the held disconnect")

    reply_index, evaluate_reply = at("evaluate-reply", "received")
    require(by["evaluate-reply"]["wire"]["client"] == "a"
            and evaluate_reply.get("id") == evaluation["requestId"]
            and reply_index == _reply(streams["a"], evaluate_index, evaluation["requestId"]),
            "The evaluation reply does not match the original receiving frame")
    early = reply_index < evaluation["releaseFrameCount"]
    require(control.evaluation_outcome(evaluate_reply, before_release=early) == evaluation["kind"],
            "The evaluation reply did not match its reported outcome")
    order = by["evaluate-reply"]["order"]
    if early:
        require(by["b-during"]["order"] < order < by["evaluate-release"]["order"]
                and (order < by["restart-transition"]["order"]) == (reply_index < transition_index),
                "The early uncertain reply was not recorded before release at its original position")
    else:
        require(by["restart-release"]["order"] < order < by["restart-reply"]["order"],
                "The evaluation reply was not collected during restart")
    restart_index, restart_reply = at("restart-reply", "received")
    require(restart_reply.get("id") == restart["requestId"]
            and control.require_tool_reply(restart_reply).get("data", {}).get("success") is True
            and restart_index >= evaluation["releaseFrameCount"],
            "The restart reply was not a successful reply after its release")

    retired = by["old-retired"]["processes"]
    require(retired["adapterAlive"] is False and retired["childAlive"] is False
            and {(retired["adapter"]["pid"], retired["adapter"]["birth"]),
                 (retired["child"]["pid"], retired["child"]["birth"])} == old_incarnations,
            "The old generation was not sampled as retired after restart")

    fresh_stack_index, fresh_stack = at("fresh-stack-request", "sent")
    require(_request(streams["a"], fresh_stack["id"], "get_call_stack") == fresh_stack_index,
            "The fresh stack request is not the recorded call")
    fresh_reply = control.require_tool_reply(
        streams["a"][_reply(streams["a"], fresh_stack_index, fresh_stack["id"])][1]
    )
    fresh_frames = fresh_reply.get("data", {}).get("frames")
    require(isinstance(fresh_frames, list) and fresh_frames
            and fresh_frames[0].get("id") == fresh["frame"],
            "The fresh stack exchange did not issue the reported frame")

    stop_index, stop_call = at("stop-request", "sent")
    require(_request(streams["a"], stop_call.get("id"), "stop_debug") == stop_index
            and stop_call.get("id") == stop["requestId"], "The stop request is not the original")
    require(journaled("stop-disconnect-held", "request", "disconnect")[0] == 1,
            "The stop disconnect is not in the fresh generation")
    cancel_index, cancel = at("stop-cancelled", "sent")
    require(cancel.get("method") == "notifications/cancelled"
            and cancel.get("params", {}).get("requestId") == stop["requestId"]
            and cancel_index > stop_index, "The stop cancellation does not answer the stop request")
    close_frame = by["stdin-close"]["wire"]["frame"]
    release_frame = by["stop-release"]["wire"]["frame"]
    stdin_closed = cancel_index + 1 <= close_frame <= release_frame
    require(stdin_closed, "stdin did not close between stop cancellation and release")
    require(
        by["stop-cancelled"]["order"]
        < by["stdin-close"]["order"]
        < by["held-through-eof"]["order"]
        < by["stop-release"]["order"]
        < by["receiver-eof"]["order"],
        "The stop gates are not in cancellation, EOF, held barrier, release, EOF-read order",
    )
    held = by["held-through-eof"]["processes"]
    require(held["adapterAlive"] is True and held["childAlive"] is True
            and {(held["adapter"]["pid"], held["adapter"]["birth"]),
                 (held["child"]["pid"], held["child"]["birth"])} == fresh_incarnations,
            "The fresh generation was not held through stdin EOF")
    require(by["stop-release"]["wire"]["frame"] == stop["releaseFrameCount"],
            "The stop release mark differs from the recorded frame count")
    require(by["receiver-eof"]["wire"]["frame"] == len(streams["a"]),
            "The receiver EOF is not the end of the original wire")
    require(by["receiver-exit"].get("exit_code") == stop["shimExitCode"] == 0,
            "The receiver did not exit naturally with the recorded code")

    reply_event = by.get("stop-reply")
    if reply_event is None:
        require(by["receiver-eof"].get("unknown") == [stop["requestId"]]
                and not by["receiver-eof"].get("replied"),
                "EOF did not retain the original stop as outstanding")
        sample = None
    else:
        require(by["receiver-eof"].get("replied") == [stop["requestId"]]
                and not by["receiver-eof"].get("unknown"),
                "EOF did not retain exactly the original stop reply")
        reply_at, stop_reply = at("stop-reply", "received")
        require(stop_reply.get("id") == stop["requestId"], "The stop reply answers another request")
        refused = json.dumps(stop_reply)
        if "result" in stop_reply:
            is_error, body = control.tool_reply(stop_reply)
            recognized = (not is_error and body.get("data", {}).get("success") is True) or (
                body.get("error", "").casefold() == "request cancelled"
                if isinstance(body.get("error"), str)
                else False
            )
        else:
            error = stop_reply.get("error")
            body = None
            recognized = isinstance(error, dict) and (
                error.get("code") == -32800
                or (
                    isinstance(error.get("message"), str)
                    and error["message"].casefold() == "request cancelled"
                )
            )
        require(
            recognized,
            f"The stop reply is not a terminal success or cancellation: {refused}",
        )
        require(reply_event.get("kind") == stop["kind"],
                "The stop-reply event does not declare the journey's stop kind")
        processes = reply_event["processes"]
        require({(processes["adapter"]["pid"], processes["adapter"]["birth"]),
                 (processes["child"]["pid"], processes["child"]["birth"])}
                == fresh_incarnations, "The stop reply sampled a foreign generation")
        released = reply_at >= release_frame
        require(
            by["stop-cancelled"]["order"] < reply_event["order"] < by["receiver-eof"]["order"]
            and (by["stop-release"]["order"] < reply_event["order"]) == released,
            "The stop reply timeline does not match the observed release boundary",
        )
        sample = {
            "frame": reply_at,
            "releaseSent": released,
            "adapterGone": processes["adapterAlive"] is False,
            "childGone": processes["childAlive"] is False,
        }
        require(stop["replySample"] == sample,
                "The report reply sample differs from the ordered timeline")
    require(by["owner-retired"].get("exitCode") == 0
            and by["owner-retired"]["order"] < by["b-after"]["order"]
            and by["receiver-exit"]["order"] < by["owner-retired"]["order"],
            "A's owner retirement was not recorded while B remained connected")
    return sample, {
        "cancelled": cancel_index,
        "stdinClosed": stdin_closed,
        "release": release_frame,
        "receiverEof": by["receiver-eof"]["wire"]["frame"] == len(streams["a"]),
        "releasedBeforeReply": sample is not None and sample["releaseSent"],
        "freshStackRequest": fresh_stack_index,
        "bReplies": {phase: by[f"b-{phase}"]["wire"] for phase in ("before", "during", "after")},
    }


def replay_originals(report, wires, journal, origin, timeline):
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
    require(
        result.get("timeline") == timeline,
        "The stored timeline differs from the journey that produced it",
    )
    witnessed = result.get("witnessed")
    require(
        isinstance(witnessed, list) and len(witnessed) == 6
        and all(
            isinstance(row, dict)
            and row.get("role") in {
                "old-adapter", "old-child", "fresh-adapter", "fresh-child", "shim-a", "shim-b"
            }
            and type(row.get("pid")) is int
            and isinstance(row.get("birth"), int | float)
            for row in witnessed
        )
        and len({row["role"] for row in witnessed}) == 6,
        "The journey did not carry its six witnessed incarnations",
    )
    custody = {(row["pid"], row["birth"]) for row in witnessed if row["role"] != "shim-b"}
    require(
        all(
            (row["pid"], row["birth"]) in custody
            for row in report["processes"]
            if any(row["pid"] == pid for pid, _ in custody) and row.get("birth") is not None
        ),
        "The final process snapshot reused a witnessed pid with another birth",
    )
    residue = set(cleanup["alive"]) | set(cleanup["unknown"])
    require(
        not {pid for pid, _ in custody} & residue,
        "Cleanup reported a surviving witnessed incarnation as residue",
    )
    events, facts = verify_timeline(timeline, report, {"a": a, "b": b}, journal)
    sample = events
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
        < facts["freshStackRequest"]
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
    require(
        facts["cancelled"] == cancelled[0]
        and facts["release"] == stop["releaseFrameCount"]
        and facts["stdinClosed"] is True
        and facts["receiverEof"] is True,
        "The timeline gates disagree with the report's stop marks",
    )
    stop_id = stop["requestId"]
    recovered = {
        "replied": {stop_id: stop_reply[1]} if stop_reply else {},
        "unknown": [] if stop_reply else [stop_id],
    }
    require(
        (stop_reply is None) == (sample is None)
        and (stop_reply is None or sample["frame"] == stop_reply[0]),
        "The stop reply sample belongs to a different frame",
    )
    require(
        control.stop_outcome(
            recovered, stop_id, sample, cancelled=cancelled[0]
        )["kind"] == stop["kind"],
        "The stop outcome did not replay",
    )
    require(
        stop_reply is None
        or stop["kind"] != "success"
        or facts["releasedBeforeReply"] is True,
        "A claimed terminal stop success did not follow its own release",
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
        require(facts["bReplies"][phase] == {"client": "b", "frame": ping[0]},
                f"{phase} does not locate its own B ping reply")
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
    timeline = None
    try:
        result = asyncio.run(
            transport.capture(
                side, mux_executable, observer, output, with_daemon=True, record_commands=True
            )
        )
        pair.save(output / "result.json", result)
        timeline = result["journey"]["timeline"]
        pair.save(output / "timeline.json", timeline)
    finally:
        if fixture.journal.is_file():
            shutil.copyfile(fixture.journal, output / fixture.journal.name)
    require(timeline is not None, "The controlled capture produced no timeline")
    return replay_originals(
        result,
        load(output / "wires.json"),
        adapter_transcript(output / fixture.journal.name),
        origin,
        load(output / "timeline.json"),
    )
