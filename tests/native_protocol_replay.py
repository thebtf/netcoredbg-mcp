"""Rebuild staged NCD-043 observations from original wires and owned lifetimes."""

import hashlib
import json
from pathlib import PurePosixPath

from . import native_protocol_active as active
from . import native_protocol_execution as execution
from . import native_protocol_mux_active as mux
from . import native_protocol_mux_transport as mux_transport
from . import native_protocol_negotiation as negotiation
from . import native_protocol_prompt_console as console
from . import native_protocol_subscriptions as subscriptions
from .native_inspection_oracle import read_journal
from .native_replacement_verify import encoded, require, target_path


def messages(frames):
    result = []
    for frame in frames:
        msg = json.loads(frame["text"])
        require(frame["direction"] in ("sent", "received") and frame["text"].endswith("\n")
                and msg.get("jsonrpc") == "2.0", "Invalid original JSON-RPC frame")
        result.append((frame["direction"], msg))
    return result


def paired(observe, reference, candidate):
    left, right = observe(reference, "reference"), observe(candidate, "candidate")
    return {"reference": left[0], "candidate": right[0]}, left[1], right[1]


def matches(request, method, params):
    require(request.get("method") == method and request.get("params") == params,
            f"Wrong original {method} request")


def reply_to(reply, request):
    require(type(reply.get("id")) is type(request.get("id")) and reply["id"] == request["id"]
            and "method" not in reply and (("result" in reply) != ("error" in reply)),
            "Uncorrelated original protocol reply")


def legacy_roots(record, side):
    frames = messages(record["frames"])
    root = target_path(record["startupCwd"]) / "First"
    require(root.is_absolute() and "observationError" not in record, "Missing owned roots connection")
    sent, received = [], []
    cursor = iter(frames)
    cancelled, cancel_reply = None, None

    def take(direction):
        nonlocal cancel_reply
        for actual, msg in cursor:
            if actual == "received" and "id" not in msg and "method" in msg:
                received.append(msg)
                continue
            if cancelled is not None and actual == "received" and "method" not in msg and msg.get("id") == cancelled["id"]:
                require(cancel_reply is None, "Repeated terminal roots cancellation")
                reply_to(msg, cancelled)
                execution.require_cancellation({"protocolError": msg.get("error")})
                cancel_reply = msg
                received.append(msg)
                continue
            require(actual == direction, "Roots wire frames out of order")
            (sent if direction == "sent" else received).append(msg)
            return msg
        raise ValueError("Roots wire ended before the pending callback")

    init = take("sent")
    matches(init, "initialize", negotiation.LEGACY_ROOTS_INIT)
    ids = {init["id"]}
    hello = take("received")
    reply_to(hello, init)
    require(hello.get("result", {}).get("protocolVersion") == negotiation.PROTOCOL, "Legacy negotiation failed")
    require(take("sent") == {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
            "Legacy initialized notification missing")
    callbacks = set()
    lookup = negotiation.fallback_lookup("Marker.cs")

    def begin():
        call = take("sent")
        matches(call, "tools/call", lookup)
        require(type(call.get("id")) is int and call["id"] not in ids, "Reused roots call ID")
        ids.add(call["id"])
        callback = take("received")
        key = callback.get("id")
        require(callback.get("method") == "roots/list" and type(key) in (str, int) and key not in callbacks,
                "Missing or reused roots callback")
        callbacks.add(key)
        return call, callback

    cancelled, _ = begin()
    require(take("sent") == {"jsonrpc": "2.0", "method": "notifications/cancelled",
                              "params": {"requestId": cancelled["id"], "reason": "owned roots lookup"}},
            "Roots cancellation did not name its pending request")
    for expected in (root, None):
        call, callback = begin()
        require(take("sent") == {"jsonrpc": "2.0", "id": callback["id"],
                                 "result": {"roots": [{"uri": expected.as_uri()}] if expected else []}},
                "Roots response did not answer its own callback")
        reply = take("received")
        reply_to(reply, call)
        body = active.payload(reply)
        if expected:
            active.refusal(body, "Recovered roots lookup", reply)
            data = body.get("data") or {}
            require(target_path(data.get("project_root", "")) == expected
                    and [line["text"] for line in data.get("lines", [])] == ["public class FirstOwnedRoot {}"],
                    "Recovered roots lookup missed its owned source")
        else:
            require(body.get("error") == "Source file basename is ambiguous: Marker.cs",
                    "Empty roots did not expose the ambiguous source outcome")
    pending, callback = begin()
    require(next(cursor, None) is None, "EOF did not immediately follow a pending roots callback")
    require(side != "reference" or cancel_reply is not None, "The wheel did not return its original roots cancellation")
    close = record["afterClose"]
    # The wheel exits 1 when input closes with a pending callback. No byte or identity is inferred from that code.
    require(close.get("stdoutEof") is True and close.get("exitCode") == (1 if side == "reference" else 0)
            and close.get("bytes") == 0 and close.get("text") == "" and close.get("truncated") is False
            and record.get("forced") is False and not record.get("closeTimedOut"),
            "Pending roots connection did not exit naturally with its observed dialect outcome")
    return sent, received, pending, callback, close


def roots_eof(reference, candidate):
    def observe(records, side):
        sent, received, pending, callback, close = legacy_roots(records["legacy"], side)
        return {"calls": sent, "pending": pending}, {"received": received, "pendingCallback": callback, "close": close}

    return paired(observe, reference, candidate)


def negotiated(reference, candidate):
    def observe(records, side):
        require(records.keys() == {"legacy", "modern"}, "Missing ordinary negotiation dialect")
        legacy, modern = records["legacy"], records["modern"]
        sent, received, _, _, close = legacy_roots(legacy, side)
        negotiation.require_clean_pagination_eof(modern)
        messages(modern["frames"])
        require("observationError" not in modern, "Ordinary modern discovery did not finish")
        cwd = target_path(modern["startupCwd"])
        markers = [(cwd / name, f"public class {name}OwnedRoot {{}}") for name in ("First", "Second")]
        result = negotiation.summary(modern["frames"], markers)
        require((side == "candidate" and result["outcome"] == "both_roots_read")
                or (side == "reference" and result["outcome"] == "discovery_error"
                    and result["error"].get("code") == -32602), "Wrong ordinary modern discovery or roots outcome")
        pairs = negotiation.rpc_pairs(modern["frames"])
        return {"legacy": sent[:2], "modern": [request for request, _ in pairs]}, {
            "legacy": received[0], "legacyClose": close, "modern": [reply for _, reply in pairs],
            "modernClose": modern["afterClose"],
        }

    return paired(observe, reference, candidate)


def bound_calls(frames, calls):
    messages(frames)
    wire = console.exchanges(frames)
    require(bool(wire), "No correlated exchanges on the original wire")
    seen = set()
    for row in calls.values():
        request, response = row["request"], row["response"]
        key = request["id"]
        require(key not in seen and key in wire and wire[key]["request"] == request
                and wire[key]["response"] == response, "Exchange not bound to its original wire")
        seen.add(key)
    return wire


def command(row, method, params):
    matches(row["request"], method, params)
    require(isinstance(row["response"].get("result"), dict), f"{method} was refused")
    return row


def tool(row, name, args):
    console.requested(row, name, args)
    reply = row["response"]
    active.refusal(active.payload(reply), name, reply)
    return row


def evidence(rows, frames, close, **observations):
    return {"calls": [row["request"] for row in rows]}, {
        "replies": [row["response"] for row in rows], "notifications": [json.loads(frame["text"]) for frame in frames],
        "close": close, **observations,
    }


def content_close(record):
    close = record["eof"]
    require(close["natural"] is True and close["forced"] is False and close["exit_code"] == 0
            and close["remaining_observed_processes"] == 0 and close["stdout_residue"] == ""
            and record["children"]["unnamedPids"] == [], "Content peer did not drain its owned process tree")
    return close


def live_stage(record):
    content_close(record)
    original = record["active"]
    require(all(original.get(key) is None for key in ("error", "bindingError", "deliveryError", "cleanupStop")),
            "The original active stage stopped before clean retirement")
    frames, calls = record["frames"], original["calls"]
    bound_calls(frames, calls)
    identity, cleanup, fixture = (original[key] for key in ("identity", "cleanup", "prepared"))
    require(type(identity.get("pid")) is int and identity["pid"] > 0
            and type(identity.get("createTime")) in (int, float) and identity["createTime"] > 0
            and identity.get("error") is None and cleanup.get("terminated") is True
            and cleanup.get("pid") == identity["pid"], "No observation of same-target retirement")
    start = tool(calls["start"], "start_debug", {
        "program": fixture["program"], "cwd": str(target_path(fixture["buildProject"]).parent),
        "pre_build": True, "build_project": fixture["buildProject"], "build_configuration": "Debug",
    })
    stop = tool(calls["stop"], "stop_debug", {})
    first = calls[original["settled"]["state-running"]]
    last = calls[original["settled"]["state-idle-after"]]
    state = read(first, active.STATE)
    final = read(last, active.STATE)
    require(state["state"] == "running" and active.candidate_pid(state) == identity["pid"]
            and final["state"] in ("idle", "terminated") and active.candidate_pid(final) is None,
            "State did not name the original active target and then release it")
    order(frames, [start, first, stop, last, command(calls["barrier"], "ping", {})])
    return frames, calls, original


def order(frames, rows):
    windows = [active.window(frames, row) for row in rows]
    require(all(left[1] < right[0] for left, right in zip(windows, windows[1:])),
            "Original requests and replies did not bracket the observed effect")


def read(row, uri):
    command(row, "resources/read", {"uri": uri})
    text = mux.resource(row, uri)
    return text if uri == active.OUTPUT else json.loads(text)


def update_frames(frames, uri):
    return [frame for frame in frames if frame["direction"] == "received"
            and (message := json.loads(frame["text"])).get("method") == subscriptions.UPDATED
            and message.get("params", {}).get("uri") == uri and "id" not in message]


def active_resource(reference, candidate, *, uri):
    def observe(record):
        frames, calls, original = live_stage(record)
        slug = uri.rsplit("/", 1)[1]
        subscribe, repeat, unsubscribe = [command(calls[label], method, {"uri": uri}) for label, method in (
            (f"subscribe-{slug}", "resources/subscribe"), (f"subscribe-{slug}-again", "resources/subscribe"),
            (f"unsubscribe-{slug}", "resources/unsubscribe"),
        )]
        quiet, retired = calls[f"{slug}-idle"], calls[original["settled"]["state-idle-after"] if uri == active.STATE
                                                        else f"{slug}-idle-after"]
        drain = command(calls["drain"], "ping", {})
        moving = tool(calls["continue"], "continue_execution", {})
        fixture = original["prepared"]
        breakpoint = tool(calls["breakpoint"], "add_breakpoint", {"file": fixture["source"], "line": fixture["breakpointLine"]})
        order(frames, [calls["start"], breakpoint, calls[original["settled"]["state-breakpoint"]], moving])
        if uri == active.STATE:
            before, after = (read(row, uri) for row in (quiet, retired))
            require(mux.idle_state(before) and active.candidate_pid(after) is None, "Quiet state carried a target")
            live = [calls[original["settled"][label]] for label in ("state-running", "state-breakpoint")]
            stopped = read(live[-1], uri)
            threads = calls["threads-live"]
            require(stopped["state"] == "stopped" and stopped.get("stopReason") == "breakpoint"
                    and active.candidate_pid(stopped) == original["identity"]["pid"]
                    and stopped.get("currentThreadId") in {row["id"] for row in read(threads, active.THREADS)},
                    "Missing live breakpoint state and matching selected thread")
            order(frames, [live[-1], threads, moving])
            live.append(threads)
        elif uri == active.THREADS:
            for row in (quiet, retired):
                matches(row["request"], "resources/read", {"uri": uri})
                require(row["response"].get("error") == mux.IDLE_THREADS_ERROR, "Quiet threads did not report no target")
            live = [calls["threads-live"], calls["threads-heartbeat"]]
            require(all(all(active.project_threads(json.dumps(read(row, uri))).values()) for row in live),
                    "No live thread list reached the reader")
        else:
            require(read(quiet, uri) == "", "Output was not quiet before launch")
            read(retired, uri)
            live = [calls[original["settled"]["output-ready"]], calls["output-live"],
                    calls[original["settled"]["output-heartbeat"]]]
            ready, before, after = (active.project_output(read(row, uri)) for row in live)
            require(ready["ready"] and (after["latest"] or 0) > (before["latest"] or 0),
                    "Live output did not advance past the stopped sample")
        order(frames, [quiet, subscribe, repeat, calls["start"], live[0], unsubscribe, drain, calls["stop"], retired])
        if uri != active.STATE:
            order(frames, [live[-2], moving, live[-1], unsubscribe])
        low = active.window(frames, calls["start"])[0]
        high = active.window(frames, unsubscribe)[0]
        updates = update_frames(frames, uri)
        require(bool(update_frames(frames[low:high], uri)) and not update_frames(frames[:low], uri)
                and not update_frames(frames[active.window(frames, drain)[1] + 1:], uri),
                f"{uri} did not deliver a live update and remain quiet after the drain")
        observed = [quiet, subscribe, repeat, calls["start"], breakpoint, *live, moving, unsubscribe, drain, calls["stop"], retired]
        observed.sort(key=lambda row: active.window(frames, row)[0])
        request, actual = evidence(observed, updates, record["eof"],
                                   target=original["identity"], retirement=original["cleanup"])
        acknowledgments = tuple(encoded(row["response"]["result"])
                                for row in (subscribe, repeat, unsubscribe))
        update_params = {encoded(update["params"]) for update in actual["notifications"]}
        return request, actual, acknowledgments, update_params

    left_request, left, left_acks, left_params = observe(reference)
    right_request, right, right_acks, right_params = observe(candidate)
    require(left_acks == right_acks, f"{uri} subscriber acknowledgments diverged from the wheel")
    require(left_params == right_params, f"{uri} update parameters diverged from the wheel")
    return {"reference": left_request, "candidate": right_request}, left, right


def breakpoints(reference, candidate, live_reference, live_candidate):
    def observe(quiet, record):
        uri = subscriptions.URI
        qframes = quiet["frames"]
        q = quiet["quietCalls"]
        qcalls = q["calls"]
        bound_calls(qframes, qcalls)
        allowed = {"conhost.exe"}
        if target_path(quiet["command"][0]).name.lower() == "netcoredbg-mcp.exe":
            allowed.add("python.exe")
        require(set(quiet["idleChildren"]["names"]) <= allowed, "A debugger or target was present in the quiet exercise")
        file = q["file"]
        quiet_expected = {
            "unknownSubscribe": ("resources/subscribe", {"uri": subscriptions.UNKNOWN}),
            "unknownUnsubscribe": ("resources/unsubscribe", {"uri": subscriptions.UNKNOWN}),
            "initial": ("resources/read", {"uri": uri}), "subscribe": ("resources/subscribe", {"uri": uri}),
            "repeat": ("resources/subscribe", {"uri": uri}), "add": ("tools/call", {"name": "add_breakpoint", "arguments": {"file": file, "line": 1}}),
            "added": ("resources/read", {"uri": uri}), "unsubscribe": ("resources/unsubscribe", {"uri": uri}),
            "clear": ("tools/call", {"name": "clear_breakpoints", "arguments": {"file": file}}),
            "cleared": ("resources/read", {"uri": uri}), "barrier": ("ping", {}),
        }
        require(qcalls.keys() == quiet_expected.keys(), "Quiet breakpoint exchanges incomplete")
        for label, (method, params) in quiet_expected.items():
            if method == "tools/call":
                tool(qcalls[label], params["name"], params["arguments"])
            elif label == "barrier":
                command(qcalls[label], method, params)
            else:
                matches(qcalls[label]["request"], method, params)
        order(qframes, [qcalls[label] for label in quiet_expected])
        barrier = active.window(qframes, qcalls["barrier"])[1]
        quiet_result = subscriptions.summarize(q, qframes[:barrier + 1], target_path(file))
        require(not update_frames(qframes[barrier + 1:], uri), "Quiet subscription delivered after its barrier")
        require(quiet_result["observedTransition"] and quiet_result["unknownSubscribe"] is not None
                and "result" in quiet_result["unknownUnsubscribe"], "Quiet breakpoint update or refusal was not observed")

        frames, calls, original = live_stage(record)
        fixture = original["prepared"]
        target = {"file": fixture["source"], "line": fixture["breakpointLine"]}
        labels = {"breakpoints-initial": "resources/read", "subscribe-breakpoints": "resources/subscribe",
                  "breakpoints-added": "resources/read", "breakpoints-cleared": "resources/read",
                  "unsubscribe-breakpoints": "resources/unsubscribe", "breakpoints-after-unsubscribe": "resources/read"}
        for label, method in labels.items():
            command(calls[label], method, {"uri": uri})
        for label in ("breakpoint-added", "breakpoint-silent"):
            tool(calls[label], "add_breakpoint", target)
        tool(calls["breakpoint-cleared"], "clear_breakpoints", {"file": target["file"]})
        rows = [calls[key] for key in ("start", "breakpoints-initial", "subscribe-breakpoints", "breakpoint-added",
                                      "breakpoints-added", "breakpoint-add-barrier", "breakpoint-cleared", "breakpoints-cleared",
                                      "unsubscribe-breakpoints", "drain", "breakpoint-silent", "breakpoints-after-unsubscribe", "stop")]
        order(frames, rows)
        command(calls["breakpoint-add-barrier"], "ping", {})
        command(calls["drain"], "ping", {})
        effect = active.live_breakpoint_evidence(frames, calls, fixture)
        require(all(effect[key] for key in ("initiallyEmpty", "observedAdded", "observedCleared", "observedAfterUnsubscribe",
                                           "addDeliveries", "clearDeliveries")) and not effect["deliveriesAfterDrain"],
                "Active breakpoint mutation or post-unsubscribe silence not observed")
        quiet_request, quiet_actual = evidence([qcalls[key] for key in quiet_expected], update_frames(qframes, uri), content_close(quiet))
        live_request, live_actual = evidence(rows, update_frames(frames, uri), record["eof"],
                                             target=original["identity"], retirement=original["cleanup"])
        return {"quiet": quiet_request, "live": live_request}, {"quiet": quiet_actual, "live": live_actual}, quiet_result, effect

    left, right = observe(reference, live_reference), observe(candidate, live_candidate)
    for field in ("unknownSubscribe", "unknownUnsubscribe"):
        require(left[2][field] == right[2][field], f"Breakpoint {field} diverged from the wheel")
    for field in ("addDeliveries", "clearDeliveries"):
        require(left[3][field] == right[3][field], f"Breakpoint {field} diverged from the wheel")
    return {"reference": left[0], "candidate": right[0]}, left[1], right[1]


def execution_records(record):
    frames, observation = record["frames"], record["observation"]
    require(observation["failure"] is None, observation["failure"])
    messages(frames)
    require(record["journal"] is not None, "Missing original held fixture journal")
    target = tuple(observation["target"])
    journal = read_journal(record["journal"].encode("utf-8"), nonce=observation["nonce"], target=target, closed=True)
    lines = [line for line, text in enumerate(record["source"].splitlines(), 1) if text.rstrip().endswith("// A_CALL")]
    require(len(lines) == 1, "Missing exact fixture call site")
    measured = execution.verify_wire(frames, observation, observation["scenario"]["source"], lines[0], journal)
    wire = console.exchanges(frames)
    entry = wire[observation["calls"]["entry"]]
    args = console.requested(entry, "start_debug")
    require(args["env"]["NCD038_ORACLE_NONCE"] == observation["nonce"] and args["stop_at_entry"] is True
            and target_path(args["cwd"]) == target_path(observation["scenario"]["source"]).parent,
            "The held fixture journal did not belong to the original launch")
    return frames, observation, measured, wire


def execution_close(observation):
    return {key: observation[key] for key in ("eof", "peerExit", "forced", "cleanup")}


def cancellation(reference, candidate):
    def observe(record, _):
        frames, original, measurement, wire = execution_records(record)
        rows = [wire[measurement["cancelRequestId"]], *(wire[original["calls"][label]] for label in ("post-cancel", "stop-owner"))]
        (cancel,) = [msg for direction, msg in messages(frames) if direction == "sent" and msg.get("method") == execution.CANCEL]
        request, actual = evidence(rows, [], execution_close(original), target=measurement["target"],
                                   progress=measurement["progress"]["cancel"], journalAfterRelease=original["scenario"]["postCancelJournal"])
        return {**request, "notification": cancel}, actual

    return paired(observe, reference, candidate)


def progress(reference, candidate, execution_reference, execution_candidate):
    def observe(record, execution_record):
        frames, calls, original = live_stage(record)
        start = calls["start"]
        feedback = active.launch_feedback(frames, start)
        build = active.build_feedback(frames, start)
        digest = original.get("builtProgramSha256", "")
        if (not feedback or not build or not build["observed"] or not isinstance(digest, str)
                or len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest)):
            raise ValueError("No real SDK assembly build and progress notification on the request wire")
        _, motion, measured, wire = execution_records(execution_record)
        motion_request, motion_actual = evidence([wire[measured["stopRequestId"]], wire[motion["calls"]["post-stop"]]],
                                                 [], execution_close(motion), progress=measured["progress"]["stop"],
                                                 target=measured["target"])
        launch_request, launch_actual = evidence([start], [frames[index] for index in build["assemblyLines"]], record["eof"],
                                                progress=feedback["received"], assemblySha256=digest,
                                                target=original["identity"], retirement=original["cleanup"])
        return {"launch": launch_request, "continue": motion_request}, {"launch": launch_actual, "continue": motion_actual}, {
            "calls": {"start": start}, "launchProgress": feedback,
        }

    left, right = observe(reference, execution_reference), observe(candidate, execution_candidate)
    require(active.compare_launch_feedback(left[2], right[2])["matchesReference"], "Launch progress differs from the wheel")
    return {"reference": left[0], "candidate": right[0]}, left[1], right[1]


def mux_capture(record):
    report, original = record["report"], record["wires"]
    frames, calls = original["clients"], report["journey"]["calls"]
    require(original["endpoint"] == report["endpoint"] and set(frames) == set(calls) == set(mux.CLIENTS),
            "Mux receivers do not share the original owned daemon")
    processes, cleanup = report["processes"], report["cleanup"]
    require(cleanup["forced"] == cleanup["alive"] == cleanup["unknown"] == []
            and cleanup["daemon"] == {"exit_code": 0, "natural": True}
            and cleanup["receiverEof"] == dict.fromkeys(mux.CLIENTS)
            and cleanup["shims"] == dict.fromkeys(mux.CLIENTS, {"exit_code": 0, "natural": True, "eof": True}),
            "Mux did not drain both original receivers and their daemon naturally")
    logs = report["originalLogs"]
    require(mux_transport.announced(logs["daemon"], logs["control"])
            and target_path(logs["control"]).parent == target_path(logs["temp"]),
            "Mux daemon did not announce its own control endpoint")
    for client in mux.CLIENTS:
        owner = mux_transport.spawn_line(logs["shims"][client])
        require(owner and owner["status"] == "ok" and owner.get("ipc")
                and target_path(owner["ipc"]).parent == target_path(logs["temp"])
                and target_path(owner["ipc"]) != target_path(logs["control"])
                and owner["ipc"] == report["owners"][client]["endpoint"],
                f"Mux {client} did not establish its own owner endpoint")
    require(target_path(report["owners"]["a"]["endpoint"]) != target_path(report["owners"]["b"]["endpoint"]),
            "Mux receivers shared one owner endpoint")
    entry = target_path(record["command"][0])
    required_argv = record["command"][1:]
    clients = record["clients"]
    require(len(clients) == 2 and all(target_path(argv[1]) == entry and argv[2:2 + len(required_argv)] == required_argv
                                     and argv[-2] == "--project" for argv in clients), "Mux client used a foreign launch")
    # Linux wheel entry points run under the venv interpreter. Windows wheel children
    # repeat the launcher argv under Python, so count only its two direct launcher processes.
    script = isinstance(entry, PurePosixPath) and not required_argv
    client_arguments = {tuple(client[2:]) for client in clients}
    upstreams = set()
    for row in processes:
        argv = [arg.strip('"') for arg in row.get("command", [])]
        if row["role"] != "upstream" or row["birth"] is None or not argv:
            continue
        if script:
            if target_path(argv[0]) != entry.with_name("python"):
                continue
            argv = argv[1:]
        if argv and target_path(argv[0]) == entry and tuple(argv[1:]) in client_arguments:
            upstreams.add((row["pid"], row["birth"]))
    require(len(upstreams) == 2, "Mux did not observe two original installed upstream lifetimes")
    for client in mux.CLIENTS:
        wire = frames[client]
        for frame in wire:
            payload = frame["text"].encode("utf-8")
            require(frame["bytes"] == len(payload) and frame["sha256"] == hashlib.sha256(payload).hexdigest(),
                    "Original mux frame bytes changed")
        exchanges = bound_calls(wire, calls[client])
        require(len(exchanges) == len(calls[client]), "An unclassified original mux request was omitted")
        handshake = calls[client]["initialize"]
        matches(handshake["request"], "initialize", {"protocolVersion": negotiation.PROTOCOL,
                "clientInfo": {"name": f"mux-active-{client}", "version": "1"}, "capabilities": {}})
        require(handshake["response"].get("result", {}).get("protocolVersion") == negotiation.PROTOCOL,
                "Original mux client did not negotiate the released dialect")
        order(wire, [handshake, command(calls[client]["final-ping"], "ping", {})])
    return frames, calls, report


def last_poll(calls, prefix):
    return calls[max((key for key in calls if key.startswith(prefix)), key=lambda key: int(key.rsplit("-", 1)[1]))]


def mux_target(frames, calls, journey, stopped_label):
    identity, fixture = journey["identity"], journey["fixture"]
    tag = calls["start"]["request"]["params"]["arguments"]["env"]
    tool(calls["start"], "start_debug", {"program": fixture["program"], "cwd": str(target_path(fixture["source"]).parent),
         "pre_build": True, "build_project": fixture["buildProject"], "build_configuration": "Debug", "env": tag})
    tool(calls["breakpoint"], "add_breakpoint", {"file": fixture["source"], "line": fixture["breakpointLine"]})
    require(set(tag) == {mux.GENERATION_VARIABLE}, "Mux launch did not carry one owned fixture tag")
    output = last_poll(calls, "tagged-output-")
    thread = read(calls["live-threads"], active.THREADS)
    selected = mux.selected_stop(read(calls[stopped_label], active.STATE), identity["pid"])
    require(selected["currentThreadId"] in {row["id"] for row in thread}, "Mux owner did not read back its selected thread")
    facts = mux.tagged_output(read(output, active.OUTPUT), tag[mux.GENERATION_VARIABLE], identity, fixture["program"])
    stop, gone = calls["stop"], last_poll(calls, "target-gone-")
    mux.stop_ack(stop["response"], owner=True)
    matches(stop["request"], "tools/call", mux.STOP_REQUEST)
    final = read(gone, active.STATE)
    require(final["state"] in ("idle", "terminated") and active.candidate_pid(final) is None,
            "Mux owner did not release its original target after stopping")
    order(frames, [calls["start"], output, calls["breakpoint"], calls["live-threads"], calls[stopped_label], stop, gone])
    born = {(row["pid"], row["birth"]) for row in journey["managedDescendants"]}
    retired = {(row["pid"], row["birth"]) for row in journey["managedCleanup"] if row["terminated"] is True}
    require((identity["pid"], identity["createTime"]) in born and retired == born,
            "Mux original target or managed descendants survived retirement")
    return facts


def mux_receivers(reference, candidate):
    def observe(record, _):
        frames, calls, report = mux_capture(record)
        identity = report["journey"]["identity"]
        facts = mux_target(frames["a"], calls["a"], report["journey"], "still-stopped")
        b = calls["b"]
        for client, rows in calls.items():
            for uri in active.STAGE_URIS:
                subscribe = command(rows[f"subscribe-{uri}"], "resources/subscribe", {"uri": uri})
                order(frames[client], [subscribe, rows["before-state"]])
        for stage in ("before", "a-live", "a-stopped"):
            require(mux.idle_state(read(b[f"{stage}-state"], active.STATE)) and read(b[f"{stage}-output"], active.OUTPUT) == "",
                    "Mux non-owner observed the other receiver's target or output")
            threads = b[f"{stage}-threads"]
            matches(threads["request"], "resources/read", {"uri": active.THREADS})
            require(threads["response"].get("error") == mux.IDLE_THREADS_ERROR, "Mux non-owner did not stay idle")
        mux.verify_receivers(frames, calls)
        return {client: [row["request"] for row in rows.values()] for client, rows in calls.items()}, {
            "replies": {client: [row["response"] for row in rows.values()] for client, rows in calls.items()},
            "notifications": {client: [msg for direction, msg in messages(frames[client])
                                      if direction == "received" and msg.get("method") == subscriptions.UPDATED]
                              for client in mux.CLIENTS},
            "owners": report["owners"], "target": identity, "fixtureOutput": facts, "cleanup": report["cleanup"],
        }

    return paired(observe, reference, candidate)


def mux_non_owner_stop(reference, candidate):
    def observe(record, _):
        frames, calls, report = mux_capture(record)
        identity = report["journey"]["identity"]
        stop = mux.verify_other_stop(frames, calls, identity, record["otherStop"])
        facts = mux_target(frames["a"], calls["a"], report["journey"], "before-other-stop")
        rows = {"a": [calls["a"][key] for key in ("before-other-stop", "after-other-stop", "stop")]
                     + [last_poll(calls["a"], "target-gone-")],
                "b": [calls["b"][key] for key in ("a-live-state", "other-stop", "after-other-stop-state")]}
        return {client: [row["request"] for row in group] for client, group in rows.items()}, {
            "replies": {client: [row["response"] for row in group] for client, group in rows.items()},
            "owners": report["owners"], "target": identity, "selectedStop": stop,
            "fixtureOutput": facts, "ownedTargetChecks": record["otherStop"], "cleanup": report["cleanup"],
        }

    return paired(observe, reference, candidate)
