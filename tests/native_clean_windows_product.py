"""Verify the assembled Windows guest's extra journey from original wire and OS/receiver evidence."""

import hashlib
import json
import re
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit

from tests.native_clean_windows_boot import (
    content_envelope, observed_path, positive_int, read_observation, read_sdk_wire,
    require, require_sdk_journey, windows_ticks,
)


def require_wire(directory, paths, fixture):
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
    require(stop_index >= 8 and all(name == "runtime_smoke_evidence_bundle" for name in names[7:stop_index]) and
            names[stop_index:] == ["runtime_smoke_stop", "runtime_smoke_get_result", "runtime_smoke_tail_events",
                "runtime_smoke_run_plan", "runtime_smoke_wait_for_result", "runtime_smoke_get_result", "stop_debug", "get_debug_state"],
            "Unexpected, repeated or missing lifecycle mutation in the SDK journey")
    args = [frame["params"].get("arguments", {}) for frame in calls]
    marker_name = "WindowsGuestMarker.cs"
    require(args[:2] == [{"file": marker_name, "line": 1, "radius": 0}] * 2,
            "The held source request and recovery did not target the same relative marker")
    request_ids = [frame["id"] for frame in [initialize, catalog, *calls]]
    require(all(type(value) in (str, int) for value in request_ids) and len(set(request_ids)) == len(request_ids),
            "SDK request IDs must be unique within the client request stream")
    cancellations = [frame for frame in outgoing if frame.get("method") == "notifications/cancelled"]
    cancelled, = cancellations
    require("id" not in cancelled and cancelled["params"]["requestId"] == calls[0]["id"] and
            outgoing.index(calls[0]) < outgoing.index(cancelled) < outgoing.index(calls[1]),
            "The SDK did not cancel its original source request before recovery")

    callbacks = [frame for frame in incoming if "id" in frame and "method" in frame]
    callback_ids = [frame["id"] for frame in callbacks]
    require(len(callbacks) == 4 and all(frame["method"] == "roots/list" for frame in callbacks) and
            all(type(value) in (str, int) for value in callback_ids) and len(set(callback_ids)) == 4,
            "Expected the original held roots request and three answered roots requests")
    callback_replies = [frame for frame in outgoing if "method" not in frame]
    require(all("id" in frame and (("error" in frame) != ("result" in frame)) for frame in callback_replies) and
            len({frame["id"] for frame in callback_replies}) == len(callback_replies),
            "Malformed or repeated client callback response")
    successful = [frame for frame in callback_replies if "result" in frame]
    require([frame["id"] for frame in successful] == callback_ids[1:] and
            all(frame["id"] == callback_ids[0] for frame in callback_replies if "error" in frame) and
            all(frame.get("method") == "tools/call" or frame is cancelled or frame in callback_replies for frame in outgoing[3:]),
            "A held callback was answered or a later callback was not correctly correlated")
    parents = [calls[1], calls[6], calls[stop_index + 3]]
    for parent, answer in zip(parents, successful, strict=True):
        root, = answer["result"]["roots"]
        uri = urlsplit(root["uri"])
        require(uri.scheme == "file" and not (uri.netloc or uri.query or uri.fragment) and
                observed_path(unquote(uri.path).removeprefix("/")) == paths["workspace"] and
                outgoing.index(parent) < outgoing.index(answer), "Roots reply did not grant just the owned workspace")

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
    cancelled_reply = replies.get(calls[0]["id"])
    require(cancelled_reply is None or cancelled_reply.get("error") == {"code": 0, "message": "Request cancelled"},
            "The cancelled request produced a successful, foreign or mismatched error reply")
    kept = [initialize, initialized, catalog, calls[2], calls[3], calls[-2]]
    require_sdk_journey(directory.parent, paths, wire=(kept, [replies[frame["id"]] for frame in kept if "id" in frame]))
    catalog_names = [tool["name"] for tool in replies[catalog["id"]]["result"]["tools"]]
    require(all(catalog_names.count(name) == 1 for name in names), "The original tools/list did not admit the journey")
    results = [content_envelope(replies[call["id"]]["result"])["data"] for call in calls[1:]]
    source, _, _, threads, state, held_start = results[:6]
    source_line = (directory / marker_name).read_text(encoding="utf-8")
    require(re.fullmatch(r"class Marker_[a-f0-9]{32} \{ \}\n", source_line) and
            observed_path(source["project_root"]) == paths["workspace"] and
            [row["text"] for row in source["lines"]] == [source_line.rstrip("\n")],
            "The recovered SDK lookup did not return the independently staged source marker")
    require(isinstance(threads, list) and bool(threads) and all(positive_int(row["id"]) for row in threads) and
            state["debuggeePid"] == fixture["pid"] and state["debuggeeAlive"] is True,
            "Stock threads response and public debugger state do not bind the live receiver")
    require(results[-1]["state"] == "idle" and results[-1]["debuggeePid"] is None and results[-1]["debuggeeAlive"] is False,
            "No idle debugger readback before SDK stdin EOF")
    return args, results, stop_index, held_start, cancelled_reply is not None


def require_file_plans(directory, workspace, fixture, args, results, stop_index, held_start):
    held_id = held_start["run_id"]
    stopped, retained, tail, effect_start, waited, effect = results[stop_index - 1:stop_index + 5]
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
    selector = {"automation_id": "SmokeInvoke", "root_id": "ScopedRoot"}
    target = oracle / "smoke-effect.json"
    probe, = actual_effect["probes"]
    require(actual_effect["action"] == {"kind": "ui.invoke", "selector": selector} and
            {key: probe[key] for key in ("kind", "phase", "jsonpath", "expected")} ==
            {"kind": "file.json", "phase": "after", "jsonpath": "$.pid", "expected": fixture["pid"]} and
            observed_path(probe["path"]) == target,
            "The effect plan did not target the receiver's independent output after protected Invoke")
    require(args[stop_index + 4:stop_index + 6] == [{"run_id": effect_id, "timeout_ms": 10000}, {"run_id": effect_id}] and
            waited["run_id"] == effect_id and waited["final"] is True and waited["status"] == "PASS" and effect["run_id"] == effect_id and
            effect["final"] is True and effect["status"] == "PASS" and effect["cleanup"]["status"] == "PASS" and
            not effect["cleanup"]["failures"], "The effect run was uncorrelated, nonfinal or dirty")
    case, = effect["cases"]
    transition, = case["transitions"]
    action, = transition["actions"]
    file_result, = transition["probes"]["after"]
    require(case["id"] == transition["id"] == "effect" and case["status"] == transition["status"] == "PASS" and
            action["kind"] == "ui.invoke" and action["status"] == "PASS" and action["delivery"] == "Completed" and
            action.get("outcome_unknown") is not True and action["input_policy"] == {"no_global_input": True} and
            action["input_classification"] == "APP_DISPATCH_SAFE" and action["operator_isolated"] is True and
            action["physical_fallback_attempted"] is False, "The reported action was not an isolated completed Invoke")
    witness = read_observation(directory / "smoke-effect.json")
    require(file_result["kind"] == "file.json" and file_result["status"] == "PASS" and
            observed_path(file_result["resolved_path"]) == target and file_result["value"] == fixture["pid"] and
            witness == {"pid": fixture["pid"], "processStartTicks": fixture["startTicks"], "invokeCount": 1, "pointerCount": 0},
            "Product file probe and original receiver effect disagree")
    return held_id, effect_id


def require_installed_members(directory, registered):
    members = read_observation(directory / "guest-installed-members.json")
    require(all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for value in members.values()) and
            members["NetCoreDbg.Mcp.Stateless.exe"] == registered["hostSha256"] and
            all(members.get(key) == value for key, value in registered["packageMembers"].items()) and
            hashlib.sha256(json.dumps(members, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            == registered["payloadSha256"], "Installed guest member map does not match the entire registered candidate")
    return members


def require_module_retirement(receipts, paths, processes, evidence, members):
    directory = receipts / "client"
    audit = read_observation(receipts / "process-audit.json")
    starts = json.loads((receipts / "process-starts.json").read_text(encoding="utf-8-sig"))
    exits = json.loads((receipts / "process-exits.json").read_text(encoding="utf-8-sig"))
    snapshots = json.loads((directory / "guest-loaded-modules.json").read_text(encoding="utf-8"))
    staged = evidence["media"]["payload_files"]
    client_alias = audit["inputDevice"]["device"] + str(paths["client"])[2:]

    def image(raw):
        return paths["client"] if raw.casefold() == client_alias.casefold() else PureWindowsPath(raw)

    def locate(process):
        observed, = [event for event in starts if event["pid"] == process["pid"] and
                     image(event["image"]) == observed_path(process["imagePath"]) and
                     abs(windows_ticks(event["createdUtc"]) - int(process["startTicks"])) <= 20_000_000]
        return observed

    role_hashes = {"client": staged["client/CleanWindowsMcpProbe.exe"]["sha256"],
                   "peer": members["NetCoreDbg.Mcp.Stateless.exe"],
                   "fixture": staged["fixture/CleanWindowsReceiver.exe"]["sha256"],
                   "stock": staged["stock/netcoredbg.exe"]["sha256"], "bridge": members["bridge/FlaUIBridge.exe"]}
    runtimes = {"client": staged["client/coreclr.dll"]["sha256"], "peer": members["coreclr.dll"],
                "fixture": staged["fixture/coreclr.dll"]["sha256"]}
    role_records = {role: set() for role in role_hashes}
    for snap in snapshots:
        role, process = snap["role"], snap["process"]
        event = locate(process)
        exe = paths["host" if role == "peer" else role]
        loaded = [observed_path(value) for value in snap["modules"]]
        require(observed_path(process["imagePath"]) == exe and exe in loaded and snap["imageSha256"] == role_hashes[role] and
                process["sessionId"] == processes["client"]["sessionId"] and
                (role not in processes or process == processes[role]) and event["recordId"] not in role_records[role] and
                not any(re.fullmatch(r"(?:lib)?(?:python|pypy|micropython|graalpy|ironpython)[^\\/]*\.(dll|exe|pyd)",
                                     module.name, re.IGNORECASE) for module in loaded),
                "Module snapshot is foreign, duplicated or contains an interpreter image")
        if role in runtimes:
            require(exe.parent / "coreclr.dll" in loaded and snap["runtimeSha256"] == runtimes[role],
                    "A sampled .NET process did not load the staged self-contained CLR")
        role_records[role].add(event["recordId"])
    require(all(len(role_records[role]) == 1 for role in processes) and role_records["bridge"] and role_records["stock"],
            "Missing live module inventory from the original client, peer, receiver, bridge or stock")

    setup = read_observation(directory / "setup-process.json")
    client_start = locate(processes["client"])
    owned = {client_start["recordId"]: client_start}
    latest = {client_start["pid"]: client_start}
    for event in sorted(starts, key=lambda row: row["recordId"]):
        if event["recordId"] <= client_start["recordId"]:
            continue
        parent = latest.get(event["parentPid"])
        if (parent and event["parentPid"] != event["pid"] and parent["recordId"] in owned and
                image(event["parentImage"] or "") == image(parent["image"])):
            owned[event["recordId"]] = event
        latest[event["pid"]] = event
    require(set().union(*role_records.values()) <= owned.keys() and
            any(event["pid"] == setup["pid"] and image(event["image"]) == paths["host"] for event in owned.values()),
            "Sampled processes are not descendants of the admitted SDK client")
    expected_zero = {locate(process)["recordId"] for process in processes.values()}
    retired = []
    for record, start in sorted(owned.items()):
        next_birth = min((row["recordId"] for row in starts if row["pid"] == start["pid"] and row["recordId"] > record),
                         default=audit["endRecordId"] + 1)
        terminal, = [row for row in exits if record < row["recordId"] < next_birth and
                     row["pid"] == start["pid"] and image(row["image"]) == image(start["image"])]
        require(windows_ticks(terminal["createdUtc"]) >= windows_ticks(start["createdUtc"]) and
                re.fullmatch(r"0x[0-9a-f]{1,8}", terminal["status"], re.IGNORECASE) and
                (record not in expected_zero or int(terminal["status"], 16) == 0),
                "Original process exit is missing, unbound or nonzero for the client/peer/fixture")
        retired.append({"startRecordId": record, "exitRecordId": terminal["recordId"], "pid": start["pid"],
                        "image": start["image"], "status": terminal["status"]})
    return retired


def require_product_journey(receipts, paths, processes, evidence):
    directory = receipts / "client"
    fixture = processes["fixture"]
    args, results, stop_index, held_start, cancelled_reply = require_wire(directory, paths, fixture)
    held, effect = require_file_plans(directory, paths["workspace"], fixture, args, results, stop_index, held_start)
    members = require_installed_members(directory, evidence["candidate"])
    retired = require_module_retirement(receipts, paths, processes, evidence, members)
    evidence["windows_product_journey"] = {"heldRunId": held, "effectRunId": effect,
        "cancelReplyObserved": cancelled_reply, "retiredProcesses": retired}
