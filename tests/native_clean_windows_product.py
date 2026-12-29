"""Verify the assembled Windows guest's extra journey from original wire and OS/receiver evidence."""

import hashlib
import json
import re
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit

from tests.native_clean_windows_boot import (
    content_envelope, observed_path, positive_int, read_observation, read_sdk_wire,
    require, require_receiver, require_sdk_journey, windows_ticks, zero_exit,
)


ATTACH_TOOLS = ["attach_debug", "get_debug_state", "stop_debug", "get_debug_state"]
PASSIVE_STOP = "Debugger adapter stopped; CLR detach is unconfirmed."
SAMSUNG_STAGE_MEMBERS = frozenset((
    "netcoredbg.exe", "dbgshim.dll", "ManagedPart.dll", "Microsoft.CodeAnalysis.dll",
    "Microsoft.CodeAnalysis.CSharp.dll", "Microsoft.CodeAnalysis.Scripting.dll",
    "Microsoft.CodeAnalysis.CSharp.Scripting.dll",
))


def require_attach_wire(calls, replies, target):
    require([call["params"]["name"] for call in calls] == ATTACH_TOOLS,
            "The installed SDK stream has no distinct attach and passive stop")
    attach, live, stop, idle = calls
    require(attach["params"]["arguments"] == {"process_id": target["pid"]} and
            positive_int(attach["params"]["arguments"]["process_id"]) and
            all(call["params"].get("arguments") in (None, {}) for call in (live, stop, idle)),
            "The public attach sequence used an unowned PID or unexpected arguments")
    admitted, state, stopped, final = (content_envelope(replies[call["id"]]["result"]) for call in calls)
    require(all(reply.get("error") is None for reply in (admitted, state, stopped, final)) and
            admitted["data"]["success"] is True and positive_int(admitted["data"]["processId"]) and
            admitted["data"]["processId"] == target["pid"] and state["data"]["debuggeeAlive"] is True and
            positive_int(state["data"]["debuggeePid"]) and state["data"]["debuggeePid"] == target["pid"],
            "The attach reply and live public state do not bind the independent receiver")
    require(stopped["state"] == "idle" and stopped["data"]["success"] is True and stopped["message"] == PASSIVE_STOP and
            final["data"]["state"] == "idle" and final["data"]["debuggeePid"] is None and final["data"]["debuggeeAlive"] is False,
            "The public passive stop did not leave the original peer idle")


def require_source_cancellation(outgoing, held, recovery):
    expected = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "held-source"}}
    start = outgoing.index(held)
    end = outgoing.index(recovery)
    count = 0
    for position, frame in enumerate(outgoing):
        if position < 3 or "method" not in frame or frame["method"] == "tools/call":
            continue
        require(start < position < end and frame == expected,
                "Unexpected SDK action or cancellation outside the held source request")
        count += 1
    # The explicit notification can be followed by SDK cancellation of the local token.
    require(held["id"] == "held-source" and count in (1, 2),
            "Expected one or two cancellations of the original source request before recovery")


def require_wire(directory, paths, fixture, *, failed_effect=False, attach=None):
    outgoing = read_sdk_wire(directory / "stdio.client-to-server.jsonl")
    incoming = read_sdk_wire(directory / "stdio.server-to-client.jsonl")
    initialize, initialized, catalog = outgoing[:3]
    require([frame.get("method") for frame in (initialize, initialized, catalog)] ==
            ["initialize", "notifications/initialized", "tools/list"] and
            isinstance(initialize["params"]["capabilities"].get("roots"), dict), "SDK did not advertise roots")
    calls = [frame for frame in outgoing[3:] if frame.get("method") == "tools/call"]
    names = [frame["params"]["name"] for frame in calls]
    require(names[:8] == ["get_source_context", "get_source_context", "start_debug", "ui_invoke",
            "get_threads", "get_debug_state", "runtime_smoke_run_plan", "runtime_smoke_evidence_bundle"],
            "The expanded journey must inspect the original live receiver")
    stop_index = names.index("runtime_smoke_stop")
    terminal = ["runtime_smoke_stop", "runtime_smoke_get_result", "runtime_smoke_tail_events",
                "runtime_smoke_run_plan", "runtime_smoke_wait_for_result", "runtime_smoke_get_result"]
    suffix = names[stop_index:]
    launch_terminal = terminal + ["stop_debug", "get_debug_state"]
    expected = (terminal[:-1], terminal) if failed_effect else (launch_terminal + (ATTACH_TOOLS if attach else []),)
    launch_end = len(calls) if failed_effect else stop_index + len(launch_terminal)
    require(stop_index >= 8 and all(name == "runtime_smoke_evidence_bundle" for name in names[7:stop_index]) and
            suffix in expected,
            "Unexpected, repeated or missing lifecycle mutation in the SDK journey")
    args = [frame["params"].get("arguments", {}) for frame in calls]
    marker_name = "WindowsGuestMarker.cs"
    require(args[:2] == [{"file": marker_name, "line": 1, "radius": 0}] * 2,
            "The held source request and recovery did not target the same relative marker")
    request_ids = [frame["id"] for frame in [initialize, catalog, *calls]]
    require(all(type(value) in (str, int) for value in request_ids) and len(set(request_ids)) == len(request_ids),
            "SDK request IDs must be unique within the client request stream")
    require_source_cancellation(outgoing, calls[0], calls[1])

    callbacks = [frame for frame in incoming if "id" in frame and "method" in frame]
    callback_ids = [frame["id"] for frame in callbacks]
    parents = [calls[1], calls[2], calls[6], calls[stop_index + 3]]
    require(len(callbacks) == len(parents) + 1 and all(frame["method"] == "roots/list" for frame in callbacks) and
            all(type(value) in (str, int) for value in callback_ids) and len(set(callback_ids)) == len(callback_ids),
            "Expected held roots and answered roots for recovery, launch, and both file plans")
    callback_replies = [frame for frame in outgoing if "method" not in frame]
    require(all("id" in frame and (("error" in frame) != ("result" in frame)) for frame in callback_replies) and
            len({frame["id"] for frame in callback_replies}) == len(callback_replies),
            "Malformed or repeated client callback response")
    successful = [frame for frame in callback_replies if "result" in frame]
    require([frame["id"] for frame in successful] == callback_ids[1:] and
            all(frame["id"] == callback_ids[0] for frame in callback_replies if "error" in frame),
            "A held callback was answered or a later callback was not correctly correlated")
    for parent, answer in zip(parents, successful, strict=True):
        root, = answer["result"]["roots"]
        uri = urlsplit(root["uri"])
        index = calls.index(parent)
        require(uri.scheme == "file" and not (uri.netloc or uri.query or uri.fragment) and
                observed_path(unquote(uri.path).removeprefix("/")) == paths["workspace"] and
                outgoing.index(parent) < outgoing.index(answer) < outgoing.index(calls[index + 1]),
                "Roots reply did not grant just the owned workspace within the original request")

    replies = {}
    for frame in incoming:
        if frame in callbacks or ("id" not in frame and str(frame.get("method", "")).startswith("notifications/")):
            continue
        key = frame["id"]
        require("method" not in frame and key in request_ids and key not in replies and
                (("error" in frame) != ("result" in frame)), "Foreign, duplicate or incomplete reply on the original SDK stream")
        replies[key] = frame
    require([key for key in replies if key != calls[0]["id"]] == [key for key in request_ids if key != calls[0]["id"]],
            "Sequential successful SDK replies changed order or were missing")
    require(incoming.index(replies[catalog["id"]]) < incoming.index(callbacks[0]) and
            incoming.index(callbacks[0]) < incoming.index(callbacks[1]), "The original lookup did not hold the first roots request")
    for parent, callback in zip(parents, callbacks[1:], strict=True):
        preceding = calls[calls.index(parent) - 1]
        prior = replies[catalog["id"]] if preceding is calls[0] else replies[preceding["id"]]
        require(incoming.index(prior) < incoming.index(callback) < incoming.index(replies[parent["id"]]),
                "A server roots callback is outside the original request's reply window")
    cancelled_reply = replies.get(calls[0]["id"])
    require(cancelled_reply is None or cancelled_reply.get("error") == {"code": 0, "message": "Request cancelled"},
            "The cancelled request produced a successful, foreign or mismatched error reply")
    kept = [initialize, initialized, catalog, calls[2], calls[3]]
    if not failed_effect:
        kept.append(calls[launch_end - 2])
    require_sdk_journey(directory.parent, paths, wire=(kept, [replies[frame["id"]] for frame in kept if "id" in frame]),
                        completed=not failed_effect)
    catalog_names = [tool["name"] for tool in replies[catalog["id"]]["result"]["tools"]]
    require(all(catalog_names.count(name) == 1 for name in names), "The original tools/list did not admit the journey")
    if attach is not None:
        require_attach_wire(calls[launch_end:], replies, attach)
    results = [content_envelope(replies[call["id"]]["result"])["data"] for call in calls[1:launch_end]]
    source, _, _, threads, state, held_start = results[:6]
    source_line = (directory / marker_name).read_text(encoding="utf-8")
    require(re.fullmatch(r"class Marker_[a-f0-9]{32} \{ \}\n", source_line) and
            observed_path(source["project_root"]) == paths["workspace"] and
            [row["text"] for row in source["lines"]] == [source_line.rstrip("\n")],
            "The recovered SDK lookup did not return the independently staged source marker")
    require(isinstance(threads, list) and bool(threads) and all(positive_int(row["id"]) for row in threads) and
            state["debuggeePid"] == fixture["pid"] and state["debuggeeAlive"] is True,
            "Stock threads response and public debugger state do not bind the live receiver")
    if not failed_effect:
        require(results[-1]["state"] == "idle" and results[-1]["debuggeePid"] is None and results[-1]["debuggeeAlive"] is False,
                "No idle debugger readback before SDK stdin EOF")
    return args, results, stop_index, held_start, cancelled_reply is not None


def require_plan_prefix(directory, workspace, fixture, args, results, stop_index, held_start):
    held_id = held_start["run_id"]
    stopped, retained, tail, effect_start = results[stop_index - 1:stop_index + 3]
    effect_id = effect_start["run_id"]
    require(isinstance(held_id, str) and held_id and isinstance(effect_id, str) and effect_id and effect_id != held_id,
            "The recovery plan did not admit a distinct owned run")
    plans = []
    for label, admitted, actual in (("held", held_start, args[6]), ("effect", effect_start, args[stop_index + 3])):
        require(set(actual) == {"plan_path"} and observed_path(actual["plan_path"]) == workspace / (label + ".json"),
                "The SDK did not use the owned plan file")
        validation = admitted["validation"]
        source = validation["plan_source"]
        require(admitted["final"] is False and validation["can_run"] is True and source["kind"] == "file" and
                source["format"] == "json" and observed_path(source["path"]) == observed_path(actual["plan_path"]),
                "The product did not admit the actual JSON file plan")
        plan = read_observation(directory / (label + "-plan.json"))
        case, = plan["cases"]
        transition, = case["transitions"]
        require(plan["schema"] == "netcoredbg.runtime_smoke.v2" and plan["input_policy"] == {"no_global_input": True} and
                plan["name"] == case["id"] == transition["id"] == label, "Unexpected plan scope")
        plans.append(transition)
    held, actual_effect = plans
    oracle = workspace / "oracle"
    absent = oracle / "never-published.json"
    pending, = held["probes"]
    require("action" not in held and pending["kind"] == "app_diagnostics" and
            observed_path(pending["wait_json"]["path"]) == absent, "The cancelled run did not wait for an unpublished fixture file")
    live = results[6:stop_index - 1]
    require(bool(live) and all(row["run_id"] == held_id and row["final"] is False for row in live) and
            positive_int(live[-1]["event_cursor"]["sources"]["app_diagnostics"]["entry_count"]) and
            args[7:stop_index + 3] == [{"run_id": held_id}] * (stop_index - 4),
            "The owned smoke run was not observed waiting before being stopped")
    require(all(row["run_id"] == held_id and row["final"] is True and row["lifecycle_status"] == "STOPPED"
                and row["cleanup"]["status"] == "PASS" and not row["cleanup"]["failures"] for row in (stopped, retained)) and
            [row["kind"] for row in tail["events"]] == ["started", "stop_requested", "stopped"] and
            all(row["run_id"] == held_id for row in tail["events"]), "The held run did not stop and clean up exactly once")
    file_check = read_observation(directory / "held-file-check.json")
    require(file_check["existedAfterStop"] is False and observed_path(file_check["path"]) == absent and
            file_check["receiver"] == fixture and file_check["runId"] == held_id,
            "The cancelled file appeared or the original fixture was not live at stop")
    return held_id, effect_id, actual_effect


def require_file_plans(directory, workspace, fixture, args, results, stop_index, held_start):
    held_id, effect_id, transition_plan = require_plan_prefix(directory, workspace, fixture, args, results, stop_index, held_start)
    waited, effect = results[stop_index + 3:stop_index + 5]
    target = workspace / "oracle" / "smoke-effect.json"
    selector = {"automation_id": "SmokeInvoke", "root_id": "ScopedRoot"}
    armed = read_observation(directory / "receiver-effect-armed.json")["smokeControls"]
    settled = read_observation(directory / "receiver-effect-settled.json")["smokeControls"]
    exited = read_observation(directory / "receiver-exit.json")["smokeControls"]
    arm = armed["arm"]
    ready = {"path": armed["path"], "automationId": "SmokeInvoke", "arm": arm, "invokeCount": 0,
             "pointerCount": 0, "publication": "armed", "writeError": None,
             "callbackUtcTicks": None, "publicationUtcTicks": None}
    clocks = {key: settled[key] for key in ("callbackUtcTicks", "publicationUtcTicks")}
    require(re.fullmatch(r"[a-f0-9]{32}", arm) is not None and observed_path(armed["path"]) == target and
            armed == ready and settled == {**ready, **clocks, "invokeCount": 1, "publication": "published"} and
            all(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{17}", value) for value in clocks.values()) and settled == exited and
            all(type(state[key]) is int for state in (armed, settled, exited) for key in ("invokeCount", "pointerCount")),
            "Original receiver did not arm and retire with one non-pointer publication on the owned path")
    acquire, probe = transition_plan["probes"]
    require(transition_plan["action"] == {"kind": "ui.invoke", "selector": selector} and
            transition_plan["settle"] == {"idle_ms": 0} and
            (acquire["kind"], acquire["phase"], acquire["name"]) == ("app_diagnostics", "after", "receiver-publication") and
            acquire["wait_json"] == {"path": probe["path"], "timeout_ms": 4000, "poll_interval_ms": 40,
                                     "condition": {"jsonpath": "$.arm", "expected": arm}} and
            {key: probe[key] for key in ("kind", "phase", "jsonpath", "expected")} ==
            {"kind": "file.json", "phase": "after", "jsonpath": "$.pid", "expected": fixture["pid"]} and
            observed_path(probe["path"]) == target,
            "The protected effect plan did not wait for the same fresh artifact before the file probe")
    require(args[stop_index + 4:stop_index + 6] == [{"run_id": effect_id, "timeout_ms": 10000}, {"run_id": effect_id}] and
            waited["run_id"] == effect_id and waited["final"] is True and waited["status"] == "PASS" and effect["run_id"] == effect_id and
            effect["final"] is True and effect["status"] == "PASS" and effect["cleanup"]["status"] == "PASS" and
            not effect["cleanup"]["failures"], "The effect run was uncorrelated, nonfinal or dirty")
    case, = effect["cases"]
    transition, = case["transitions"]
    action, = transition["actions"]
    acquisition, file_result = transition["probes"]["after"]
    require(acquisition["kind"] == "app_diagnostics" and acquisition["name"] == "receiver-publication" and
            acquisition["status"] == "PASS", "Missing publication wait before the FILE probe")
    observed = acquisition["value"]["wait_json"]
    require(observed["observed"] is True and
            observed_path(observed["path"]) == observed_path(observed["matched_path"]) == target and
            observed["timeout_ms"] == 4000 and positive_int(observed["polls"]) and
            observed["condition"] == {"jsonpath": "$.arm", "expected": arm, "value": arm, "matched": True},
            "Product did not observe the original armed publication before the file probe")
    require(case["id"] == transition["id"] == "effect" and case["status"] == transition["status"] == "PASS" and
            action["kind"] == "ui.invoke" and action["status"] == "PASS" and action["delivery"] == "Completed" and
            action["selector"] == selector and effect["action_count"] == waited["result"]["action_count"] == 1 and
            action.get("outcome_unknown") is not True and action["input_policy"] == {"no_global_input": True} and
            action["input_classification"] == "APP_DISPATCH_SAFE" and action["operator_isolated"] is True and
            action["physical_fallback_attempted"] is False, "The reported action was not an isolated completed Invoke")
    witness = read_observation(directory / "smoke-effect.json")
    require(file_result["kind"] == "file.json" and file_result["status"] == "PASS" and
            observed_path(file_result["resolved_path"]) == target and file_result["value"] == fixture["pid"] and
            witness == {"pid": fixture["pid"], "processStartTicks": fixture["startTicks"], "arm": arm,
                        "invokeCount": 1, "pointerCount": 0} and
            all(type(witness[key]) is int for key in ("pid", "invokeCount", "pointerCount")),
            "Product file probe and original receiver effect disagree")
    return held_id, effect_id


def inspect_failed_effect(directory):
    fixture = read_observation(directory / "fixture-process.json")
    workspace = observed_path(read_observation(directory / "peer-process.json")["imagePath"]).parent.parent
    paths = {"workspace": workspace, "fixture": observed_path(fixture["imagePath"])}
    args, results, index, held, cancelled = require_wire(directory, paths, fixture, failed_effect=True)
    held_id, effect_id, plan = require_plan_prefix(directory, workspace, fixture, args, results, index, held)
    waited = results[index + 3]
    require(args[index + 4] == {"run_id": effect_id, "timeout_ms": 10000} and
            waited["run_id"] == effect_id and waited["final"] is True and waited["status"] != "PASS",
            "No correlated failed terminal effect wait")
    diagnostic = {"heldRunId": held_id, "effectRunId": effect_id, "cancelReplyObserved": cancelled,
                  "status": waited["status"], "reason": waited["reason"],
                  "actionCount": waited["result"]["action_count"], "requested": plan["probes"][-1]["path"]}
    completed, = [event for event in waited["events"] if event["kind"] == "completed"]
    require(completed["run_id"] == effect_id and positive_int(completed["timestamp"]), "Foreign terminal event")
    diagnostic["completedUtcMs"] = completed["timestamp"]
    if len(results) > index + 4:
        effect = results[index + 4]
        require(args[index + 5] == {"run_id": effect_id} and effect["run_id"] == effect_id and
                effect["final"] is True and effect["status"] == waited["status"],
                "Detailed failure did not describe the original terminal effect")
        diagnostic["details"] = effect["cases"]
    settled_path = directory / "receiver-effect-settled.json"
    if settled_path.is_file():
        armed = read_observation(directory / "receiver-effect-armed.json")
        settled = read_observation(settled_path)
        controls = settled["smokeControls"]
        require(all(row["pid"] == fixture["pid"] and row["processStartTicks"] == fixture["startTicks"] and
                    row["phase"] == "main" for row in (armed, settled)) and
                controls["arm"] == armed["smokeControls"]["arm"] and
                settled["windows"] == armed["windows"], "Failed effect samples do not bind the original live receiver")
        diagnostic["receiverAfterTerminal"] = controls
    return diagnostic


def require_installed_members(directory, registered):
    members = read_observation(directory / "guest-installed-members.json")
    require(all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in members.values()) and
            members["NetCoreDbg.Mcp.Stateless.exe"] == registered["hostSha256"] and
            all(members.get(key) == value for key, value in registered["packageMembers"].items()) and
            hashlib.sha256(json.dumps(members, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            == registered["payloadSha256"], "Installed guest member map does not match the entire registered candidate")
    return members


def receipt_ticks(value):
    require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{17}", value), "Invalid observed UTC ticks")
    return int(value)


def require_attach_receiver(directory, terminal, paths, processes, staged):
    target = read_observation(directory / "target-process.json")
    adapter = terminal["adapter"]
    stage_image = observed_path(adapter["imagePath"])
    stage = stage_image.parent
    require(target == terminal["target"] and positive_int(target["pid"]) and positive_int(adapter["pid"]) and
            target["pid"] != adapter["pid"] and receipt_ticks(target["startTicks"]) > receipt_ticks(processes["fixture"]["startTicks"]) and
            target["sessionId"] == adapter["sessionId"] == processes["client"]["sessionId"] and
            observed_path(target["imagePath"]) == paths["fixture"] and stage_image.name == paths["stock"].name and
            stage.parent == paths["workspace"].parent.parent and re.fullmatch(r"\.native-passive-stage-[0-9a-f]{32}", stage.name),
            "Original standalone target or private Samsung adapter did not bind the new guest lifetimes")
    stage_members = terminal["stageMembers"]
    require(stage_members.keys() == SAMSUNG_STAGE_MEMBERS and
            all(value == staged[f"stock/{name}"]["sha256"] for name, value in stage_members.items()) and
            terminal["stageRemoved"] is True, "The passive stage was modified, incomplete, or remained on disk")
    require(terminal["forcedCleanup"] is False and zero_exit(terminal["targetExitCode"]),
            "The independent target did not exit naturally")
    require_receiver(directory, target, terminal["receiverHwnd"], attach=True)
    before, during, after, final = (read_observation(directory / f"receiver-{phase}.json")
                                   for phase in ("ready", "attached", "detached", "exit"))
    controls = before["smokeControls"]
    require(controls["arm"] is None and controls["publication"] == "unarmed" and
            type(controls["invokeCount"]) is int and controls["invokeCount"] == 0 and
            type(controls["pointerCount"]) is int and controls["pointerCount"] == 0 and
            observed_path(controls["path"]) == paths["workspace"] / "attach-oracle/smoke-effect.json" and
            all(row["smokeControls"] == controls for row in (during, after, final)),
            "Attach changed the external receiver's untouched smoke controls or reused the launch oracle")
    require(before["debuggerAttached"] is False and during["debuggerAttached"] is True and
            after["debuggerAttached"] is False and final["debuggerAttached"] is False,
            "The same live CLR did not witness managed attach followed by passive detach")
    attach_start, attached, stop_start, stopped, idle, exit_request = (receipt_ticks(terminal[key]) for key in (
        "attachIssuedTicks", "attachReturnedTicks", "stopIssuedTicks", "stopReturnedTicks", "idleObservedTicks", "exitRequestedTicks"))
    ready, live, detached, exited = (receipt_ticks(row["observedUtcTicks"]) for row in (before, during, after, final))
    require(receipt_ticks(target["startTicks"]) <= ready <= attach_start <= receipt_ticks(adapter["startTicks"]) <= attached <=
            live <= stop_start <= stopped <= detached <= idle <= exit_request <= exited and ready < live < detached < exited,
            "Receiver publications did not bracket the original public attach, passive stop and voluntary exit")
    return target, adapter


def require_retirement(receipts, paths, processes, *, attach=None):
    audit = read_observation(receipts / "process-audit.json")
    starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8-sig"))
    exits = json.loads((receipts / "process-exits.json").read_text(encoding="utf-8-sig"))
    client_alias = audit["inputDevice"]["device"] + str(paths["client"])[2:]

    def image(raw):
        return paths["client"] if raw.casefold() == client_alias.casefold() else PureWindowsPath(raw)

    events = [*starts, *exits]
    records = {event["recordId"] for event in events}
    require(len(records) == len(events) and all(positive_int(record) and
            audit["firstRecordId"] < record <= audit["endRecordId"] for record in records),
            "Invalid or repeated record in the bounded process lifetime audit")
    setup = read_observation(receipts / "client" / "setup-process.json")
    known = {}
    for role, process in {**processes, "setup": setup}.items():
        matches = [event for event in starts if event["pid"] == process["pid"] and
                   image(event["image"]) == observed_path(process["imagePath"]) and
                   (role == "setup" or abs(windows_ticks(event["createdUtc"]) - int(process["startTicks"])) <= 20_000_000)]
        require(len(matches) == 1, f"Missing unique audited start for the original {role}")
        known[role] = matches[0]["recordId"]

    births = {event["recordId"] for event in starts}
    latest, owned, terminal, parents = {}, {}, {}, {}
    for event in sorted(events, key=lambda row: row["recordId"]):
        record, pid = event["recordId"], event["pid"]
        current = latest.get(pid)
        if record in births:
            if current is not None and current["recordId"] in owned:
                require(current["recordId"] in terminal, "An owned PID was reused before its audited exit")
            parent = latest.get(event["parentPid"])
            if record == known["client"] or (event["parentPid"] != pid and parent is not None and
                    parent["recordId"] in owned and parent["recordId"] not in terminal and
                    image(event["parentImage"] or "") == image(parent["image"])):
                owned[record] = event
                if parent is not None:
                    parents[record] = parent["recordId"]
            latest[pid] = event
        elif current is not None and current["recordId"] in owned:
            birth = current["recordId"]
            require(birth not in terminal and image(event["image"]) == image(current["image"]) and
                    windows_ticks(event["createdUtc"]) >= windows_ticks(current["createdUtc"]) and
                    re.fullmatch(r"0x[0-9a-f]{1,8}", event["status"], re.IGNORECASE),
                    "Duplicated, foreign or malformed exit for an original process")
            terminal[birth] = event

    require(set(known.values()) <= owned.keys(), "Known processes are not descendants of the admitted SDK client")
    def actor(event):
        target = event["targetSid"]
        return event["creatorSid"] if target in (None, "", "S-1-0-0") else target

    client = owned[known["client"]]
    require(all(event["recordId"] in owned and event["integritySid"] == client["integritySid"] and actor(event) == actor(client)
                for event in starts if image(event["image"]) in (paths["stock"], paths["bridge"])),
            "An admitted stock or bridge image started outside the owned process tree or principal")
    require(owned.keys() == terminal.keys(), "An original process has no audited exit")
    if attach is not None:
        target, adapter = known["attach-target"], known["attach-stock"]
        require(parents.get(target) == known["client"] and parents.get(adapter) == known["peer"] and
                terminal[known["fixture"]]["recordId"] < target < adapter < terminal[adapter]["recordId"] <
                terminal[target]["recordId"] < terminal[known["peer"]]["recordId"],
                "Audit did not witness a new external sibling and passive adapter retirement before voluntary exit and EOF")
        stage_parent = paths["attach-stock"].parent.parent
        require({event["recordId"] for event in starts if image(event["image"]) == paths["fixture"]} ==
                {known["fixture"], target} and
                {event["recordId"] for event in starts if PureWindowsPath(event["image"]).parent.parent == stage_parent and
                 re.fullmatch(r"\.native-passive-stage-[0-9a-f]{32}", PureWindowsPath(event["image"]).parent.name)} == {adapter},
                "Audit found a missing or additional external receiver or private adapter lifetime")
        require(all(owned[key]["integritySid"] == client["integritySid"] and actor(owned[key]) == actor(client)
                    for key in (target, adapter)), "External receiver or private adapter executed outside the original guest principal")
        sampled_exit = read_observation(receipts / "client/attach/receiver-exit.json")
        require(windows_ticks(terminal[adapter]["createdUtc"]) <= receipt_ticks(attach["exitRequestedTicks"]) and
                receipt_ticks(sampled_exit["observedUtcTicks"]) <= windows_ticks(terminal[target]["createdUtc"]),
                "Original audit did not establish adapter retirement before the receiver's voluntary exit")
    retired = [{"startRecordId": record, "exitRecordId": terminal[record]["recordId"], "pid": start["pid"],
                "image": start["image"], "status": terminal[record]["status"], "startedUtc": start["createdUtc"],
                "exitedUtc": terminal[record]["createdUtc"]} for record, start in owned.items()]
    return retired, known


def require_live_modules(directory, paths, processes, staged, members, retired, known):
    observation = read_observation(directory / "guest-loaded-modules.json")
    require(observation["errors"] == [], f"Live module observer failed: {observation['errors']}")
    role_hashes = {"client": staged["client/CleanWindowsMcpProbe.exe"]["sha256"],
                   "peer": members["NetCoreDbg.Mcp.Stateless.exe"],
                   "fixture": staged["fixture/CleanWindowsReceiver.exe"]["sha256"],
                   "stock": staged["stock/netcoredbg.exe"]["sha256"], "bridge": members["bridge/FlaUIBridge.exe"]}
    runtimes = {"client": staged["client/coreclr.dll"]["sha256"], "peer": members["coreclr.dll"],
                "fixture": staged["fixture/coreclr.dll"]["sha256"]}
    if "attach-target" in processes:
        role_hashes.update({"attach-target": role_hashes["fixture"], "attach-stock": role_hashes["stock"]})
        runtimes["attach-target"] = runtimes["fixture"]
    expected = {role: {known[role]} for role in processes}
    for role in ("stock", "bridge"):
        expected[role] = {row["startRecordId"] for row in retired if PureWindowsPath(row["image"]) == paths[role]}
    role_records = {role: set() for role in role_hashes}
    for snap in observation["snapshots"]:
        role, process = snap["role"], snap["process"]
        ticks = [process["startTicks"], snap["firstObservedTicks"], snap["lastObservedTicks"]]
        require(all(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{17}", value) for value in ticks),
                "Module snapshot has invalid lifetime timestamps")
        born, first, last = map(int, ticks)
        lifetimes = [row for row in retired if row["startRecordId"] in expected[role] and row["pid"] == process["pid"] and
                     abs(windows_ticks(row["startedUtc"]) - born) <= 20_000_000 and
                     windows_ticks(row["startedUtc"]) <= first <= last <= windows_ticks(row["exitedUtc"])]
        require(born <= first and len(lifetimes) == 1, "Module observation did not occur inside an audited lifetime")
        record = lifetimes[0]["startRecordId"]
        exe = paths[{"peer": "host", "attach-target": "fixture"}.get(role, role)]
        loaded = [observed_path(value) for value in snap["modules"]]
        require(observed_path(process["imagePath"]) == exe and exe in loaded and snap["imageSha256"] == role_hashes[role] and
                process["sessionId"] == processes["client"]["sessionId"] and
                (role not in processes or process == processes[role]) and record not in role_records[role] and
                not any(re.fullmatch(r"(?:lib)?(?:python|pypy|micropython|graalpy|ironpython)[^\\/]*\.(dll|exe|pyd)",
                                     module.name, re.IGNORECASE) for module in loaded),
                "Module snapshot is foreign, duplicated or contains an interpreter image")
        if role == "attach-stock":
            require(exe.parent / "dbgshim.dll" in loaded, "The passive adapter did not load the staged Samsung shim")
        if role in runtimes:
            require(exe.parent / "coreclr.dll" in loaded and snap["runtimeSha256"] == runtimes[role],
                    "A sampled .NET process did not load the staged self-contained CLR")
        role_records[role].add(record)
    for role, expected_records in expected.items():
        require(expected_records and role_records[role] == expected_records,
                f"Live module captures do not cover every audited {role} lifetime")
    return {role: sorted(records) for role, records in role_records.items()}


def require_product_journey(receipts, paths, processes, evidence, *, historical_launch_only=False):
    directory = receipts / "client"
    fixture = processes["fixture"]
    attach = target = adapter = None
    if not historical_launch_only:
        attach = read_observation(directory / "attach/terminal.json")
        target, adapter = require_attach_receiver(directory / "attach", attach, paths, processes,
                                                  evidence["media"]["payload_files"])
    args, results, stop_index, held_start, cancelled_reply = require_wire(directory, paths, fixture, attach=target)
    held, effect = require_file_plans(directory, paths["workspace"], fixture, args, results, stop_index, held_start)
    journey = {"heldRunId": held, "effectRunId": effect, "cancelReplyObserved": cancelled_reply}
    evidence["windows_product_journey"] = journey
    if attach is not None:
        processes = {**processes, "attach-target": target, "attach-stock": adapter}
        paths = {**paths, "attach-stock": observed_path(adapter["imagePath"])}
    retired, known = require_retirement(receipts, paths, processes, attach=attach)
    journey["retiredProcesses"] = retired
    require(all(int(row["status"], 16) == 0 for row in retired if row["startRecordId"] in known.values()),
            "An audited client, setup, peer, receiver or passive adapter exit was nonzero")
    members = require_installed_members(directory, evidence["candidate"])
    try:
        records = require_live_modules(directory, paths, processes, evidence["media"]["payload_files"], members, retired, known)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError) as error:
        journey["loadedModules"] = {"status": "unverified", "error": str(error)}
        raise
    journey["loadedModules"] = {"status": "observed", "startRecordIds": records}
    if attach is not None:
        journey["attach"] = {"status": "observed-detached", "target": target, "adapter": adapter,
                             "targetStartRecordId": known["attach-target"], "adapterStartRecordId": known["attach-stock"]}
