from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import asdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from zipfile import ZipFile


import pytest

from tests import native_smoke_qualification_receipt as receipt
from tests.test_native_smoke_frozen_comparison import CASES as FROZEN_CASES, original as frozen_original
from tests.test_native_smoke_named_input_monitor import CANARY, PLAN, result as monitor_result
from tests.test_native_smoke_probe_profiles import guidance


def wire_pair(ident, tool, args, data):
    return [
        {"direction": "sent", "jsonrpc": "2.0", "id": ident, "method": "tools/call",
         "params": {"name": tool, "arguments": args}},
        {"direction": "received", "jsonrpc": "2.0", "id": ident,
         "result": {"content": [{"type": "text", "text": json.dumps({"data": data})}]}},
    ]


@pytest.mark.parametrize("when", ["during", "after"])
def test_peer_callback_id_does_not_replace_the_clients_call(when):
    request, response = wire_pair(3, "start_debug", {"program": "WpfSmokeApp.dll"}, {"success": True})
    callback = {"direction": "received", "jsonrpc": "2.0", "id": 3, "method": "roots/list"}
    answer = {"direction": "sent", "jsonrpc": "2.0", "id": 3, "result": {"roots": []}}
    frames = [request, response, callback, answer] if when == "after" else [request, callback, answer, response]
    connection = receipt.Connection(frames)
    args, data, _, location = connection.take(3, "start_debug")
    assert args == {"program": "WpfSmokeApp.dll"} and data == {"success": True}
    assert location == {"id": 3, "sent": 0, "received": frames.index(response)}
    assert list(connection.tool_requests()) == [(0, connection.frames[0][1])]


@pytest.mark.parametrize("defect", ["duplicate", "duplicate-reply", "foreign", "reordered", "no-call"])
def test_client_exchange_still_requires_one_ordered_original(defect):
    request, response = wire_pair(3, "start_debug", {}, {"success": True})
    frames = {
        "duplicate": [request, request, response], "duplicate-reply": [request, response, response],
        "foreign": [request, {**request, "method": "initialize", "id": 1}, response],
        "reordered": [response, request], "no-call": [{**response, "direction": "sent"}, response],
    }[defect]
    with pytest.raises(ValueError):
        receipt.Connection(frames).take(3, "start_debug")


@pytest.mark.parametrize("subroot, expected", [("", "work"), ("profile-capture/work", "profile-capture/work")])
def test_installed_peer_cwd_stays_in_its_bound_scenario_root(subroot, expected):
    root = PureWindowsPath("C:/hosted-reservation")
    entry = root / "install" / "NetCoreDbg.Mcp.Stateless.exe"
    cwd = root / expected / "plan-files" / "candidate"
    identity = {"platform": "windows-x64", "host": str(entry), "package": str(root / "package.zip"),
                "runtimeLibrary": "coreclr.dll"}
    if subroot:
        identity["scenarioWorkRoot"] = str(root / subroot)
    names = ("coreclr.dll", "NetCoreDbg.Mcp.Stateless.dll", "YamlDotNet.dll")
    install = {"pid": 2, "birth": 1234, "parentPid": 1, "image": str(entry), "cwd": str(cwd),
               "mapped": [str(entry.parent / name) for name in names]}
    observed = {"installedProcess": install, "cwd": str(cwd), "command": [str(entry)],
                "cleanup": {"observed": [{"pid": 2, "create_time": 1234, "parent": [1],
                                           "role": "server", "executable": str(entry)}]},
                "pythonPathProbe": {"directories": ["private"], "lookups": dict.fromkeys(receipt.pair.PYTHON_NAMES)}}
    receipt.installed_process(identity, observed, lambda a, b: a == b)
    assert receipt.profile_work_root(identity) / "probe-guard" / "reference" == root / expected / "probe-guard" / "reference"
    observed["cwd"] = install["cwd"] = str(root / "another-work" / "plan-files" / "candidate")
    with pytest.raises(ValueError, match="bypassed the installed"):
        receipt.installed_process(identity, observed, lambda a, b: a == b)
    identity["scenarioWorkRoot"] = str(root / ".." / "another-work")
    with pytest.raises(ValueError, match="outside the installed reservation"):
        receipt.profile_work_root(identity)


def test_probe_profile_reads_the_same_run_and_original_file(tmp_path):
    fixture = tmp_path / "probe-profiles"
    marker = fixture / "marker.json"
    receipt.pair.save(marker, {"run_id": "independent-file-value"})
    arguments = {"probe": {"kind": "file.json", "name": "sentinel", "path": str(marker),
                          "jsonpath": receipt.capture.plans.EXPRESSION}}
    observed = {"status": "PASS", "kind": "file.json", "name": "sentinel", "resolved_path": str(marker),
                "jsonpath": receipt.capture.plans.EXPRESSION, "value": "independent-file-value"}
    action = {"route": "noop", "status": "PASS"}
    terminal = {"run_id": "actual-run", "status": "PASS", "final": True, "action_count": 1,
                "cleanup": {"status": "PASS"}, "cases": [{"id": "run_probe", "status": "PASS", "actions": [action],
                "transitions": [{"id": "probe", "status": "PASS", "actions": [action],
                                  "probes": {"before": [], "after": [observed]}}]}]}
    start = {"run_id": "actual-run", "status": "RUNNING", "final": False, "run_created": True,
             "probe": {"kind": "file.json", "name": "sentinel"},
             "generated_plan": {"schema": receipt.probe.SCHEMA, "plan_name": "run-probe-sentinel", "case_count": 1,
                                "transition_count": 1, "action_kind": "ui.noop", "probe_kind": "file.json",
                                "probe_name": "sentinel", "probe_phase": "after"},
             "validation": {"status": "PASS", "can_run": True, "validation_errors": [], "case_count": 1}}
    rows = {"rows": {"probe-profiles": {"calls": {"default-run": 7, "default-run-result": 9},
            "runIds": {"default-run": "actual-run"}, "markers": {"default-validate": {"artifact": marker.name,
            "path": str(marker), "value": "independent-file-value"}}}}}

    def replay(result_run):
        (tmp_path / "frames.json").write_text(json.dumps([*wire_pair(7, receipt.probe.RUN_PROBE, arguments, start),
                *wire_pair(9, receipt.capture.plans.RESULT, {"run_id": result_run}, terminal)]), encoding="utf-8")
        return receipt.probe_profile(tmp_path, rows, "default-run", receipt.probe.RUN_PROBE, "linux-x64")

    assert replay("actual-run")["effect"]["sha256"] == receipt.pair.sha256(marker)
    with pytest.raises(ValueError, match="original arguments"):
        replay("substituted-run")
    marker.write_text(json.dumps({"run_id": "copied-file-value"}), encoding="utf-8")
    with pytest.raises(ValueError, match="original file value"):
        replay("actual-run")


@pytest.mark.parametrize("change", [None, "terminal-bundle", "missing", "wrong-tool", "wrong-run", "unbounded",
                                     "refused", "wrong-event", "forged-cursor", "early-delta", "reconnected",
                                     "missing-completion", "duplicated-admission"])
def test_replay_advertised_evidence_binds_both_raw_requests_to_one_admitted_run(change):
    probe = receipt.probe
    run_id = "admitted"
    args = {"run_id": run_id, "agent_mode": True, "event_limit": 20}
    lifecycle = [dict(run_id=run_id, cursor=1, kind="started", status="RUNNING"),
                 dict(run_id=run_id, cursor=2, kind="completed", status="PASS")]

    def cursor(position):
        return dict(run_id=run_id, after_cursor=position, next_cursor=position,
                    oldest_cursor=1, dropped_count=0, stale_cursor=False)

    def window(position, end):
        return {**cursor(position), "next_cursor": end, "limit": 20}

    def delta_advice(position):
        token = cursor(position)
        return {**guidance(probe.EVENT_DELTA, {"cursor": token, "agent_mode": True, "event_limit": 20}),
                "cursor": token}

    admission = {"agent_mode": guidance(probe.EVIDENCE_BUNDLE, args)}
    final = change == "terminal-bundle"
    boundary = 2 if final else 1
    status = "PASS" if final else "RUNNING"
    result = {"status": "PASS", "action_count": 1, "cleanup": {"status": "PASS"}} if final else None
    bundle = dict(run_id=run_id, final=final, status=status, lifecycle_status=status, result=result,
                  event_cursor=window(0, boundary), events=lifecycle[:boundary], agent_mode=delta_advice(boundary))
    delta_request = bundle["agent_mode"]["next_request"]
    delta = dict(run_id=run_id, final=True, status="PASS", events=lifecycle[boundary:],
                 cursor=cursor(2), event_cursor=window(boundary, 2), agent_mode=delta_advice(2))
    tool = probe.WAIT if change == "wrong-tool" else probe.EVIDENCE_BUNDLE
    sent = {**args, "run_id": "another-run"} if change == "wrong-run" else args
    if change == "unbounded":
        bundle["event_cursor"]["limit"] = 50
    if change == "refused":
        delta["status"] = "BLOCKED"
    if change == "wrong-event":
        lifecycle[0]["run_id"] = "another-run"
    if change == "forged-cursor":
        delta_request["arguments"]["cursor"]["after_cursor"] = 2
    if change == "missing-completion":
        delta["events"] = []
    start = wire_pair(5, probe.RUN_PROBE, {}, admission)
    evidence = [] if change == "missing" else wire_pair(6, tool, sent, bundle)
    followup = wire_pair(8, probe.EVENT_DELTA, delta_request["arguments"], delta)
    wait = wire_pair(7, probe.WAIT, {"run_id": run_id, "timeout_ms": 8000}, {"run_id": run_id, "final": True})
    terminal = wire_pair(9, receipt.capture.plans.RESULT, {"run_id": run_id}, {})
    if change == "reconnected":
        evidence.insert(0, {"direction": "sent", "method": "initialize", "id": 2})
    if change == "duplicated-admission":
        evidence = start + evidence
    middle = followup + wait if change == "early-delta" else wait + followup
    wire = receipt.Connection([*start, *evidence, *middle, *terminal])
    calls = {"probe-run-evidence": 6, "probe-run-wait": 7, "probe-run-delta": 8}

    def replay():
        _, admitted, _, start_call = wire.take(5, probe.RUN_PROBE)
        _, _, _, result_call = wire.take(9, receipt.capture.plans.RESULT)
        return receipt.replay_evidence_followup(wire, calls, "probe-run", run_id, admitted, start_call, result_call)

    if change in (None, "terminal-bundle"):
        assert {label: locator["id"] for label, locator in replay().items()} == {"evidence": 6, "delta": 8}
    else:
        with pytest.raises(ValueError):
            replay()


@pytest.mark.parametrize("change", [None, "terminal-source", "invalid-source", "extra-source", "extra-field",
                                     "extra-bundle-cursor", "substituted-advice", "substituted-request", "typed-request",
                                     "source-in-delta-window", "lost-delta-source", "extra-delta-source",
                                     "stale-delta-source", "typed-delta-cursor", "foreign-event", "duplicate-completion",
                                     "wrong-window"])
def test_replay_frozen_guard_forwards_live_source_without_replacing_lifecycle(change):
    probe = receipt.probe
    run_id = "b0308b5d28be4e12a3088557f04a1663"
    bundle_args = {"run_id": run_id, "agent_mode": True, "event_limit": 20}
    sources = {"app_diagnostics": {"after_index": 0, "entry_count": 0}}
    lifecycle_window = {"oldest_cursor": 1, "dropped_count": 0, "stale_cursor": False, "limit": 20}

    def continuation(position):
        return {"run_id": run_id, "after_cursor": position, "next_cursor": position,
                "oldest_cursor": 1, "dropped_count": 0, "stale_cursor": False,
                "sources": {"app_diagnostics": dict(sources["app_diagnostics"])}}

    def delta_args(position):
        return {"cursor": continuation(position), "event_limit": 20, "agent_mode": True}

    def event(position, kind, status):
        return {"run_id": run_id, "cursor": position, "kind": kind, "status": status}

    admission = {"agent_mode": guidance(probe.EVIDENCE_BUNDLE, bundle_args)}
    bundle = {"run_id": run_id, "status": "RUNNING", "lifecycle_status": "RUNNING", "final": False, "result": None,
              "event_cursor": {**lifecycle_window, "after_cursor": 0, "next_cursor": 1, "sources": sources},
              "events": [event(1, "started", "RUNNING")],
              "agent_mode": {**guidance(probe.EVENT_DELTA, delta_args(1)), "cursor": continuation(1)}}
    outgoing = delta_args(1)
    delta = {"run_id": run_id, "status": "PASS", "final": True, "events": [event(2, "completed", "PASS")],
             "event_cursor": {**lifecycle_window, "after_cursor": 1, "next_cursor": 2}, "cursor": continuation(2),
             "source_deltas": {"app_diagnostics": {"entries": [], "available": 0, "limit": 20,
                                                  "limited": False, "stale_cursor": False, "dropped_count": 0}},
             "agent_mode": {**guidance(probe.EVENT_DELTA, delta_args(2)), "cursor": continuation(2)}}
    if change == "terminal-source":
        bundle.update(status="PASS", lifecycle_status="PASS", final=True,
                      result={"status": "PASS", "action_count": 1, "cleanup": {"status": "PASS"}})
        bundle["events"].append(event(2, "completed", "PASS"))
        bundle["event_cursor"]["next_cursor"] = 2
        bundle["agent_mode"] = {**guidance(probe.EVENT_DELTA, delta_args(2)), "cursor": continuation(2)}
        outgoing = delta_args(2)
        delta["events"] = []
        delta["event_cursor"]["after_cursor"] = 2
    elif change == "invalid-source":
        sources["app_diagnostics"]["entry_count"] = False
    elif change == "extra-source":
        sources["trace_source"] = {}
    elif change == "extra-field":
        sources["app_diagnostics"]["unexpected"] = 0
    elif change == "extra-bundle-cursor":
        bundle["cursor"] = {"run_id": "other-run"}
    elif change == "substituted-advice":
        bundle["agent_mode"]["next_request"]["arguments"]["cursor"].pop("sources")
    elif change == "substituted-request":
        outgoing["cursor"].pop("sources")
    elif change == "typed-request":
        outgoing["cursor"]["sources"]["app_diagnostics"]["entry_count"] = False
    elif change == "source-in-delta-window":
        delta["event_cursor"]["sources"] = sources
    elif change == "lost-delta-source":
        delta["cursor"].pop("sources")
        delta["agent_mode"]["cursor"].pop("sources")
        delta["agent_mode"]["next_request"]["arguments"]["cursor"].pop("sources")
    elif change == "extra-delta-source":
        delta["source_deltas"]["trace_source"] = {}
    elif change == "stale-delta-source":
        delta["source_deltas"]["app_diagnostics"]["stale_cursor"] = True
    elif change == "typed-delta-cursor":
        delta["cursor"]["sources"]["app_diagnostics"]["after_index"] = False
    elif change == "foreign-event":
        delta["events"][0]["run_id"] = "other-run"
    elif change == "duplicate-completion":
        delta["events"].append(event(3, "completed", "PASS"))
        delta["event_cursor"]["next_cursor"] = 3
    elif change == "wrong-window":
        delta["event_cursor"]["next_cursor"] = 3

    wire = receipt.Connection([
        *wire_pair(12, probe.RUN_PROBE, {}, admission),
        *wire_pair(13, probe.EVIDENCE_BUNDLE, bundle_args, bundle),
        *wire_pair(14, probe.WAIT, {"run_id": run_id, "timeout_ms": 8000}, {"run_id": run_id, "final": True}),
        *wire_pair(15, probe.EVENT_DELTA, outgoing, delta),
        *wire_pair(16, receipt.capture.plans.RESULT, {"run_id": run_id}, {}),
    ])
    calls = {"guard-run-evidence": 13, "guard-run-wait": 14, "guard-run-delta": 15}

    def replay():
        _, admitted, _, start = wire.take(12, probe.RUN_PROBE)
        _, _, _, terminal = wire.take(16, receipt.capture.plans.RESULT)
        return receipt.replay_evidence_followup(wire, calls, "guard-run", run_id, admitted, start, terminal)

    if change is None:
        assert {label: locator["id"] for label, locator in replay().items()} == {"evidence": 13, "delta": 15}
    else:
        with pytest.raises(ValueError):
            replay()


@pytest.mark.parametrize("platform,artifact,digest", [
    ("windows-x64", 16032152434, "bf87e3f0429e187a6e8a4be28b7a1c9c43d1d54a3fab89d0d167f55fe3442868"),
    ("linux-x64", 16032425689, "991f060c32755d8655dbd089edecb8f4bb15adac4c688b269e52a169a7444efa"),
])
@pytest.mark.parametrize("side", receipt.capture.SIDES)
def test_cancellation_replays_original_watch_and_wire(tmp_path, platform, artifact, digest, side):
    archives = os.environ.get("NCD044_CANCEL_ARCHIVES")
    if not archives:
        pytest.skip("set NCD044_CANCEL_ARCHIVES to the original assembled diagnostic archives")
    original = Path(archives) / f"{artifact}.zip"
    assert original.stat().st_size <= 4 * 1024**2 and receipt.pair.sha256(original) == digest
    members = ["observations.json", "frames.json", "cancel/cancel.json", "cancel/recovery.json"]
    if platform == "windows-x64":
        members.append("cancel/after.json")
    prefix = f"scenarios/cancel/{side}/"
    with ZipFile(original) as archive:
        for member in members:
            path = tmp_path / member
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(archive.read(prefix + member))
    observation = receipt.capture.load(tmp_path / "observations.json")
    receipt.replay_cancel(tmp_path, observation, platform, side)
    row = observation["rows"]["cancel"]
    for key, value in (("afterBreakNs", 1),) if platform == "windows-x64" else (("reads", []),):
        receiver = row["fileReceiver"]
        with pytest.raises(ValueError):
            receipt.replay_cancel(tmp_path, {"project": observation["project"], "rows": {"cancel": {
                **row, "fileReceiver": {**receiver, key: value}}}}, platform, side)
    frames = receipt.capture.load(tmp_path / "frames.json")
    for frame in frames:
        message = json.loads(frame["text"])
        if frame["direction"] == "sent" and message.get("params", {}).get("name") == receipt.capture.state.STOP:
            message["params"]["arguments"]["run_id"] = "substituted-run"
            frame["text"] = json.dumps(message)
            break
    (tmp_path / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
    with pytest.raises(ValueError, match="wrong cancellation arguments"):
        receipt.replay_cancel(tmp_path, observation, platform, side)


@pytest.mark.parametrize("platform", ["windows-x64", "linux-x64"])
def test_frozen_receipt_binds_only_pending_cells_to_original_artifacts(tmp_path, monkeypatch, platform):
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    monkeypatch.setenv("NCD044_FROZEN_REFERENCE_DIR", str(downloads))
    evidence = tmp_path / "evidence"
    references = {}
    for case in (case for case in FROZEN_CASES if case[1] == platform):
        inputs = frozen_original(case)
        scenario = inputs.pop("scenario")
        identity = inputs.pop("identity")
        assert identity["platform"] == platform
        fixture_key = {"debug-preflight": "output", "smoke-evaluation/running": "value",
                       receipt.capture.memory.ATTACH_CASE_MEMORY: "attach"}[scenario]
        fixture = evidence / f"{fixture_key}-fixture" / "source"
        sources = inputs.pop("fixture_dir")
        shutil.copytree(sources, fixture, ignore=shutil.ignore_patterns("bin", "obj"))
        archived = inputs.pop("archive")
        shutil.copyfile(archived, downloads / archived.name)
        pin = receipt.capture.historical_reference(platform, scenario)
        assert all(pin[key] == value for key, value in inputs.pop("pin").items())
        _, _, folder, worker = receipt.capture._cell_locations(tmp_path, scenario, "reference")
        pending = {"evidence": folder.relative_to(evidence).as_posix(), "historicalReference": pin,
                   "status": receipt.capture.PENDING_HISTORICAL_COMPARISON}
        receipt.pair.save(folder / "historical-reference.json", pin)
        scenarios = {scenario: {"sides": {"reference": pending}}}
        candidate = {"comparatorInputs": inputs}
        with pytest.raises(ValueError, match="missing fresh native"):
            receipt.prepare_frozen_reference(evidence, identity, scenarios, scenario, {})
        pending["status"] = "REFERENCE_DIVERGENCE"
        with pytest.raises(ValueError, match="exact pending historical reference cell"):
            receipt.prepare_frozen_reference(evidence, identity, scenarios, scenario, candidate)
        pending["status"] = receipt.capture.PENDING_HISTORICAL_COMPARISON
        worker.with_suffix(".json").write_bytes(b"{}")
        with pytest.raises(ValueError, match="exact pending historical reference cell"):
            receipt.prepare_frozen_reference(evidence, identity, scenarios, scenario, candidate)
        worker.with_suffix(".json").unlink()
        comparison = receipt.prepare_frozen_reference(evidence, identity, scenarios, scenario, candidate)
        retained = receipt.frozen_archive_name(comparison.artifactId)
        assert (evidence / retained).read_bytes() == archived.read_bytes()
        references[scenario] = {**asdict(comparison), "retainedArchive": receipt.member(evidence, retained)}

    rows = [{"id": "AC-044-1", "reference": references}]
    receipt.verify_frozen_trace_members(evidence, platform, "criteria", rows)
    memory = references.pop(receipt.capture.memory.ATTACH_CASE_MEMORY)
    with pytest.raises(ValueError, match="criterion lacks the pinned frozen reference"):
        receipt.verify_frozen_trace_members(evidence, platform, "criteria", rows)
    references[receipt.capture.memory.ATTACH_CASE_MEMORY] = memory
    running = references["smoke-evaluation/running"]
    references["smoke-evaluation/running"] = {**running, "member": "candidate/frames.json"}
    with pytest.raises(ValueError, match="pinned historical cell"):
        receipt.verify_frozen_trace_members(evidence, platform, "criteria", rows)

    if platform == "windows-x64":
        profiles = []
        for tool, label, request_id in ((receipt.probe.VALIDATE_PROBE, "v2-preflight-validate", 21),
                                         (receipt.probe.RUN_PROBE, "v2-preflight-run", 23)):
            profiles.append({"id": f"tool:{tool}/debug_preflight", "request": {"tool": tool, "profile": "debug_preflight",
                             "case": "debug-preflight", "call": label}, "reference": {
                                 **references["debug-preflight"], "call": {"id": request_id}}})
        receipt.verify_frozen_trace_members(evidence, platform, "profiles", profiles)
        reference = profiles[0]["reference"]
        profiles[0]["reference"] = {**reference, "call": {"id": 23}}
        with pytest.raises(ValueError, match="original request"):
            receipt.verify_frozen_trace_members(evidence, platform, "profiles", profiles)
        profiles[0]["reference"] = {**reference, "memberSha256": "0" * 64}
        with pytest.raises(ValueError, match="wire member differs"):
            receipt.verify_frozen_trace_members(evidence, platform, "profiles", profiles)

    (evidence / memory["retainedArchive"]["member"]).write_bytes(b"substituted upload bytes")
    references["smoke-evaluation/running"] = running
    with pytest.raises(ValueError, match="archive locator differs"):
        receipt.verify_frozen_trace_members(evidence, platform, "criteria", rows)


@pytest.mark.parametrize("platform,job,artifact,digest", [
    ("windows-x64", 146866756780, 16089624991, "685a36afe5d5b3e6281b0c8c7bb3f9accdf937216e6b9119e6c75f7adf1e01f1"),
    ("linux-x64", 146866756951, 16091710327, "7e69cac6258cc85317e0f6e88b2c2443f160de95d31b5d837b09975e1ecbc873"),
])
def test_replay_original_formal_attempt(tmp_path, monkeypatch, platform, job, artifact, digest):
    archives = os.environ.get("NCD044_FORMAL_ARCHIVES")
    if not archives:
        pytest.skip("set NCD044_FORMAL_ARCHIVES to the original 47887024660/1 evidence archives")
    path = Path(archives) / f"{artifact}.zip"
    assert path.stat().st_size <= 4 * 1024**2 and receipt.pair.sha256(path) == digest
    evidence = tmp_path / "evidence"
    reserved = {"CON", "PRN", "AUX", "NUL", *(f"{prefix}{n}" for prefix in ("COM", "LPT") for n in range(10))}
    with ZipFile(path) as archive:
        entries = archive.infolist()
        assert len(entries) < 2000 and sum(entry.file_size for entry in entries) <= 64 * 1024**2
        assert len(entries) == len({entry.filename.casefold() for entry in entries})
        for entry in entries:
            name = entry.filename
            relative = PurePosixPath(name)
            assert re.fullmatch(r"[A-Za-z0-9._/-]+", name) and str(relative) == name
            assert not relative.is_absolute() and ".." not in relative.parts
            assert all(not part.endswith(".") and part.split(".", 1)[0].upper() not in reserved for part in relative.parts)
            assert stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG)
        for entry in entries:
            output = evidence / entry.filename
            output.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, output.open("xb") as target:
                shutil.copyfileobj(source, target)

    identity = receipt.capture.load(evidence / "identity.json")
    manifest = receipt.capture.load(evidence / "manifest.json")
    assert (identity["sourceSha"], identity["platform"], identity["runId"], identity["attempt"], identity["jobId"]) == (
        "f2bc6a8263ebae5fd4208eebd949af14f81fa0b1", platform, 47887024660, 1, job,
    )
    assert manifest["failures"] == [] and manifest["productStatus"] == "NOT_QUALIFIED"
    assert "wrapper omitted an explicit, malformed or default observation" in manifest["qualificationError"]
    if platform == "linux-x64":
        assert "too many values to unpack (expected 1)" in manifest["qualificationError"]
    frozen = tmp_path / "frozen"
    shutil.copytree(evidence / "frozen-reference", frozen)
    monkeypatch.setenv("NCD044_FROZEN_REFERENCE_DIR", str(frozen))

    path_type = PureWindowsPath if platform == "windows-x64" else PurePosixPath
    recorded_images = {path_type(identity[key]) for key in ("host", "stockAdapter")}

    def original_image(image, expected):
        return path_type(image) == path_type(expected) and path_type(expected) in recorded_images

    with pytest.raises(ValueError, match="runtime_smoke_evidence_bundle: missing original numeric call ID"):
        receipt.replay(evidence, manifest, identity, image_check=original_image)
    profiles, criteria, defaults, comparisons, gaps = receipt.replay_original_formal_attempt(
        evidence, manifest, identity, image_check=original_image)
    reason = ("after witness did not follow the exact owned hit" if platform == "windows-x64"
              else "invalid file receiver event or lost watch")
    assert gaps == {"AC-044-1/settle-contract/candidate": "ValueError: " + reason}
    assert "settle-contract" not in criteria[0]["actual"]
    assert "settle-contract" in criteria[0]["reference"]
    for name, rows in (("profiles", profiles), ("criteria", criteria)):
        receipt.verify_trace_members(evidence, rows)
        receipt.verify_frozen_trace_members(evidence, platform, name, rows)
    assert len(profiles) == 25 and len(criteria) == 2
    for side in receipt.capture.SIDES:
        assert {name: row["call"]["id"] for name, row in defaults[side].items()} == {
            "default-validate": 6, "default-run": 13, "plan-run-omitted": 19,
        }
    for index, (case, request) in enumerate(zip(criteria, receipt.CRITERIA.values(), strict=True)):
        assert {*case["actual"], *case["reference"]} == {*request, *receipt.PLATFORM_CELLS[platform][index]}
    covered = set().union(*(set(row["actual"]) | set(row["reference"]) for row in criteria))
    assert len(manifest["scenarios"]) == 50
    assert covered == {name for name, scenario in manifest["scenarios"].items() if scenario["sides"]}
    preflight = {row["request"]["tool"]: row for row in profiles if row["request"]["profile"] == "debug_preflight"}
    assert {tool: row["actual"]["call"]["id"] for tool, row in preflight.items()} == {
        receipt.probe.VALIDATE_PROBE: 17, receipt.probe.RUN_PROBE: 19,
    }
    if platform == "windows-x64":
        assert manifest["missingResponses"] == {row["id"]: ["reference"] for row in preflight.values()}
        assert {tool: row["reference"]["call"]["id"] for tool, row in preflight.items()} == {
            receipt.probe.VALIDATE_PROBE: 21, receipt.probe.RUN_PROBE: 23,
        }
        assert comparisons["debug-preflight"].disposition == receipt.Disposition.WINDOWS_PREFLIGHT_RESTOP
    else:
        assert manifest["missingResponses"] == {} and "debug-preflight" not in comparisons
    assert not (evidence / "qualification.json").exists()

    wrapper = evidence / "scenarios" / "probe-profiles" / "candidate"
    original = receipt.capture.load(wrapper / "observations.json")
    seed = wrapper / "probe-profiles" / "wrapper-plan-agent-marker.json"
    seed.write_text(json.dumps({"run_id": "replacement-value"}), encoding="utf-8")
    with pytest.raises(ValueError, match="terminal evidence did not observe the original file"):
        receipt._replay_wrapper(wrapper, original, "probe-profiles", platform, side="reference", historical=True)


def test_original_exchange_rejects_a_fresh_connection_or_duplicate_request():
    request, reply = wire_pair(5, receipt.probe.VALIDATE_PROBE, {"probe": {}}, {"can_run": True})
    for raw in ([request, request, reply], [request, {"direction": "sent", "method": "initialize"}, reply],
                [reply, request]):
        with pytest.raises(ValueError, match="ambiguous|connection"):
            receipt.Connection(raw).take(5, receipt.probe.VALIDATE_PROBE)


def test_receipt_rejects_missing_and_duplicate_profiles_and_criteria():
    for inventory in (receipt.profile_inputs(), receipt.CRITERIA):
        rows = [{"id": ident, "observed": "observed", "request": {"id": ident},
                 "reference": {"case": ident}, "actual": {"case": ident}} for ident in inventory]
        receipt.row_sets(rows, inventory)
        for substituted in (rows[1:], [*rows[:-1], rows[0]]):
            with pytest.raises(ValueError, match="missing or duplicate"):
                receipt.row_sets(substituted, inventory)


def test_criterion_rejects_a_removed_native_cell_and_an_extra_reference_cell():
    platform, ident = "linux-x64", "AC-044-1"
    scenarios = receipt.criterion_scenarios(platform, ident)
    rows = [{"id": ident, "request": {"requiredCells": list(scenarios)}, **{
        field: {scenario: {"original": scenario} for scenario in scenarios if side in receipt.criterion_sides(scenario)}
        for field, side in (("actual", "candidate"), ("reference", "reference"))
    }}]
    receipt.require_criterion_cells(rows, platform)
    original = rows[0]["actual"].pop("relative-probe")
    with pytest.raises(ValueError, match="missing or unexpected candidate cell"):
        receipt.require_criterion_cells(rows, platform)
    rows[0]["actual"]["relative-probe"] = original
    rows[0]["reference"][receipt.capture.LINUX_MEMORY] = {"original": receipt.capture.LINUX_MEMORY}
    with pytest.raises(ValueError, match="missing or unexpected reference cell"):
        receipt.require_criterion_cells(rows, platform)


def test_file_output_plan_cannot_be_credited_for_inline_operands():
    plan = {"schema": "netcoredbg.runtime_smoke.v2"}
    source = {"kind": "file", "format": "json", "path": "D:/owned/baseline-plan.json"}
    receipt.output_plan_source({"plan_path": source["path"]}, plan, {"plan_source": source}, file_input=True)
    receipt.output_plan_source({"plan": plan}, plan, {}, file_input=False)
    with pytest.raises(ValueError, match="different captured path"):
        receipt.output_plan_source({"plan_path": source["path"]}, plan, {"plan_source": source},
                                   file_input=True, expected_path="D:/owned/captured.json")
    with pytest.raises(ValueError, match="original JSON file path"):
        receipt.output_plan_source({"plan": plan}, plan, {}, file_input=True)
    with pytest.raises(ValueError, match="different file source"):
        receipt.output_plan_source({"plan_path": source["path"]}, plan,
                                   {"plan_source": {**source, "path": "D:/owned/other.json"}}, file_input=True)


def test_compose_restore_does_not_drop_later_evidence_when_a_row_is_absent():
    runner = receipt.capture
    case = runner._ASSEMBLED_CASES["fixture-restore"]
    assert runner.assembled_row_status(case, "missing-restore-row", {"candidate": {}}) == "UNPROVEN"


def test_explicit_default_control_cannot_stand_in_for_the_active_or_private_arm(tmp_path):
    monitor = receipt.capture.state.named_monitor
    entry = tmp_path / "host.exe"
    entry.write_bytes(b"installed host identity")
    identity = {"host": str(entry)}
    active = {"station": "WinSta0", "input": {"name": "Default", "receivesInput": True},
              "observer": {"name": "Default", "receivesInput": True}}
    seed = {"path": str(CANARY.path), "bytesHex": CANARY.original.encode().hex(), "notified": False,
            "fileId": [1, 2], "lastWriteNs": 1}

    def arm(folder, target, pid, *, blocked=False):
        peer = {"pid": pid, "executable": str(entry), "create_time": float(pid), "role": "server"}
        launch = {"desktop": rf"WinSta0\{target}", "pid": pid, "image": str(entry), "creationFileTime": pid,
                  "inheritedHandles": ["stdin", "stdout", "stderr"]}
        live = {"pid": pid, "image": str(entry), "creationFileTime": pid, "live": True}
        terminal = seed if blocked else {**seed, "bytesHex": CANARY.restored.encode().hex(), "notified": True}
        row = {"issues": [], "launch": launch, "peer": peer, "systemDirectory": "C:\\Windows\\System32",
               "desktop": {"before": active, "terminal": active, "eof": active, "preValidationPeer": live,
                           "preRunPeer": live, "peer": live},
               "canary": {"seed": seed, "validated": seed, "terminal": terminal, "eof": terminal,
                          "watchControl": {**seed, "notified": True}},
               "cleanup": {"exitCode": 0, "stdoutTail": "", "remaining": 0, "remaining_identities": [],
                           "forced_terminations": 0, "unowned_suspects": 0, "roles": ["server"],
                           "lookalike_scan": {"performed": True, "error": None, "suspects": []},
                           "observed": [peer], "observed_total": 1}}
        arguments = {"plan": PLAN}
        frames = [*wire_pair(3, monitor.smoke.VALIDATE, arguments, {"status": "PASS", "can_run": True,
                  "case_count": 0, "validation_errors": []}),
                  *wire_pair(5, monitor.DIRECT, arguments, monitor_result(blocked=blocked))]
        receipt.pair.save(folder / "frames.json", frames)
        receipt.pair.save(folder / "plans.json", {"named": PLAN, "opMutation": None, "reacquire": None})
        return row

    private_folder = tmp_path / "private"
    control_folder = private_folder / "default-launcher-control"
    control = arm(control_folder, "Default", 10)
    receipt.pair.save(control_folder / "observations.json", control)
    receipt.named_monitor(control_folder, control, "candidate", False, identity, default_control=True)
    with pytest.raises(ValueError, match="standalone active monitor needs"):
        receipt.named_monitor(control_folder, control, "candidate", False, identity)

    sample = {"name": "ncd044-private", "receivesInput": False}
    private = arm(private_folder, sample["name"], 20, blocked=True)
    private.update(privateDesktop={"created": sample, "before": sample, "terminal": sample, "closed": True},
                   defaultLauncherControl=control)
    receipt.named_monitor(private_folder, private, "candidate", True, identity)
    for change in ({"desktop": r"WinSta0\Default"}, {"inheritedHandles": ["stdin", "stdout", "stderr", "stderr"]}):
        with pytest.raises(ValueError, match="intended desktop, installed peer, and stdio only"):
            receipt.named_monitor(private_folder, {**private, "launch": {**private["launch"], **change}},
                                  "candidate", True, identity)
    swapped = {**control, "launch": {**control["launch"], "desktop": r"WinSta0\ncd044-private"}}
    with pytest.raises(ValueError, match="intended desktop, installed peer, and stdio only"):
        receipt.named_monitor(control_folder, swapped, "candidate", False, identity, default_control=True)


def test_worker_reports_cannot_be_carried_to_another_job_or_bypass_natural_cleanup(tmp_path):
    identity = {"card": "NCD-044", "sourceSha": "a" * 40, "platform": "linux-x64", "jobId": 19, "runId": 4,
                "attempt": 2, "packageSha256": "a" * 64, "hostSha256": "b" * 64}
    evidence = tmp_path / "evidence"
    _, _, folder, worker = receipt.capture._cell_locations(tmp_path, "probe", "candidate")
    worker = worker.with_suffix(".json")
    entry = tmp_path / "host"
    entry.write_bytes(b"installed apphost")
    identity["host"] = str(entry)
    process = {"pid": 34, "create_time": 5.2, "parent": [33, 4.0], "role": "server", "executable": str(entry)}
    observation = {"issues": [], "cleanup": {"observed": [process], "exitCode": 0, "stdoutTail": "",
                                                "remaining": 0, "forced_terminations": 0}}
    helper = {**process, "pid": 35, "create_time": 6.0, "parent": [34, 5.2]}
    observation["cleanup"]["observed"].insert(0, helper)
    receipt.pair.save(folder / "observations.json", observation)
    hello = {"id": 1, "jsonrpc": "2.0"}
    frames = [{**hello, "direction": "sent", "method": "initialize"},
              {**hello, "direction": "received", "result": {"protocolVersion": receipt.capture.plans.PROTOCOL}},
              {"direction": "sent", "jsonrpc": "2.0", "method": "notifications/initialized"},
              *wire_pair(5, receipt.probe.VALIDATE_PROBE, {}, {"can_run": True})]
    receipt.pair.save(folder / "frames.json", frames)
    report = {**identity, "scenario": "probe", "side": "candidate", "error": None, "members": receipt.members(folder),
              "processFamily": {"observerPid": 33, "kind": "child-subreaper", "waitStatus": "ECHILD"}}
    scenarios = {"probe": {"sides": {"candidate": {"workerExit": 0, "issues": [], "rowErrors": {},
                 "evidence": folder.relative_to(evidence).as_posix(), "worker": worker.relative_to(evidence).as_posix()}}}}
    receipt.pair.save(worker, report)
    _, _, artifacts = receipt.peer_cell(evidence, identity, scenarios, "probe", "candidate")
    assert artifacts["connections"]["frames.json"]["pid"] == 34
    profile = {"artifacts": artifacts, "call": {"id": 5, "sent": 3, "received": 4}, "arguments": {}}
    rows = [{"request": {"tool": receipt.probe.VALIDATE_PROBE}, "actual": profile, "reference": profile}]
    receipt.verify_trace_members(evidence, rows)
    with pytest.raises(ValueError, match="frame locator"):
        receipt.verify_trace_members(evidence, [{**rows[0], "actual": {**profile,
                                     "call": {**profile["call"], "received": 3}}}])
    stream = folder / "frames.json"
    stream.write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="frame or effect member digest"):
        receipt.verify_trace_members(evidence, rows)
    stream.write_text(json.dumps(frames), encoding="utf-8")
    report["members"] = receipt.members(folder)
    worker.write_text(json.dumps(report), encoding="utf-8")
    for key, value in {"card": "NCD-045", "sourceSha": "b" * 40, "platform": "windows-x64", "jobId": 22,
                       "attempt": 3, "runId": 5, "packageSha256": "c" * 64, "hostSha256": "d" * 64}.items():
        with pytest.raises(ValueError, match="identity"):
            receipt.peer_cell(evidence, {**identity, key: value}, scenarios, "probe", "candidate")
    worker.write_text(json.dumps({**report, "processFamily": {
        **report["processFamily"], "waitStatus": "child-live"}}), encoding="utf-8")
    with pytest.raises(ValueError, match="cleanup"):
        receipt.peer_cell(evidence, identity, scenarios, "probe", "candidate")
    worker.write_text(json.dumps(report), encoding="utf-8")
    observations = folder / "observations.json"
    observations.write_text(json.dumps({"issues": [], "substitute": "copied from another process"}), encoding="utf-8")
    with pytest.raises(ValueError, match="original members"):
        receipt.peer_cell(evidence, identity, scenarios, "probe", "candidate")
    for change in ({"parent": [99, 4.0]}, {"executable": str(worker)}, {"create_time": 0}):
        observations.write_text(json.dumps({**observation, "cleanup": {**observation["cleanup"],
                                "observed": [helper, {**process, **change}]}}), encoding="utf-8")
        worker.write_text(json.dumps({**report, "members": receipt.members(folder)}), encoding="utf-8")
        with pytest.raises(ValueError, match="observer parent"):
            receipt.peer_cell(evidence, identity, scenarios, "probe", "candidate")
    observations.write_text(json.dumps(observation), encoding="utf-8")
    receipt.pair.save(folder / "copied" / "frames.json", [])
    worker.write_text(json.dumps({**report, "members": receipt.members(folder)}), encoding="utf-8")
    with pytest.raises(ValueError, match="own installed peer birth"):
        receipt.peer_cell(evidence, identity, scenarios, "probe", "candidate")


@pytest.mark.parametrize("platform,artifact,digest", [
    ("windows-x64", 16099266554, "ec5a4bbb95661a5ce65cde9a7bb80c0f642eaab7dab04292618780a2bab67df9"),
    ("linux-x64", 16097783097, "8a62c84c2e5ea4732ff9ccb14d07a970f6ecc6a7092a0f8836897e423f040666"),
])
@pytest.mark.parametrize("side", receipt.capture.SIDES)
def test_historical_compact_guard_remains_replayable_but_cannot_qualify(tmp_path, platform, artifact, digest, side):
    archives = os.environ.get("NCD044_HISTORICAL_GUARD_ARCHIVES")
    if not archives:
        pytest.skip("set NCD044_HISTORICAL_GUARD_ARCHIVES to the original compact evidence archives")
    path = Path(archives) / f"{artifact}.zip"
    assert receipt.pair.sha256(path) == digest
    prefix = f"scenarios/probe-guard/{side}/"
    with ZipFile(path) as archive:
        for entry in archive.infolist():
            if entry.filename.startswith(prefix) and not entry.is_dir():
                relative = PurePosixPath(entry.filename.removeprefix(prefix))
                assert not relative.is_absolute() and ".." not in relative.parts
                destination = tmp_path.joinpath(*relative.parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_bytes(archive.read(entry))
    observation = receipt.capture.load(tmp_path / "observations.json")
    receipt.replay_wrapper(tmp_path, observation, "probe-guard", platform, side=side)
    with pytest.raises(ValueError, match="missing current original stock guard witness"):
        receipt.replay_guard(tmp_path, observation, {"platform": platform}, side=side, observer_pid=0)


@pytest.mark.parametrize("side", receipt.capture.SIDES)
def test_retained_windows_stock_guard_replays_both_peers(tmp_path, side):
    archives = os.environ.get("NCD044_GUARD_REPLAY_ARCHIVES")
    if not archives:
        pytest.skip("set NCD044_GUARD_REPLAY_ARCHIVES to the retained stock guard originals")
    path = Path(archives) / "16105533269.zip"
    assert receipt.pair.sha256(path) == "c5f7b1789928545a5fc59009d526a17ce02916808d3e264c81c3a36d991270a0"
    evidence = tmp_path / "evidence"
    with ZipFile(path) as archive:
        assert archive.testzip() is None
        archive.extractall(evidence)
    identity = receipt.capture.load(evidence / "identity.json")
    scenarios = receipt.capture.load(evidence / "manifest.json")["scenarios"]
    folder, observation, _ = receipt.peer_cell(evidence, identity, scenarios, "probe-guard", side,
                                               image_check=lambda image, entry: PureWindowsPath(image) == PureWindowsPath(entry))
    cell = scenarios["probe-guard"]["sides"][side]
    worker = receipt.capture.load(evidence / cell["worker"])
    observer_pid = worker["processFamily"]["observerPid"]
    replayed = receipt.replay_guard(folder, observation, identity, side=side, observer_pid=observer_pid)
    stock = replayed["guard-run"]["stock"]
    assert stock["updates"]["baseline"] < stock["updates"]["arm"] < stock["updates"]["removal"]

    proof = receipt.capture.load(folder / receipt.stock_guard.PROOF)
    messages = receipt.stock_guard.stock_messages((folder / receipt.stock_guard.LOG).read_bytes())
    cuts = [proof["boundaries"][name]["entries"] for name in receipt.stock_guard.BOUNDARIES]
    row = observation["rows"]["probe-guard"]
    source = PureWindowsPath(row["source"])
    first = receipt.stock_guard.breakpoint_requests(messages)[0][1]["arguments"]["source"]
    for impostor in (source.parent / "other" / source.name, PureWindowsPath("Z:/") / source.relative_to(source.anchor)):
        first["path"] = str(impostor)
        with pytest.raises(ValueError, match="changed their exact source key"):
            receipt.guard_stock_updates(messages, cuts, source, row["lines"], PureWindowsPath)


def test_windows_qualification_receipt_rechecks_stock_chain(tmp_path):
    original = os.environ.get("NCD044_WINDOWS_QUALIFICATION_ARCHIVE")
    if not original:
        pytest.skip("requires the retained Windows qualification archive")
    path = Path(original)
    assert receipt.pair.sha256(path) == "1a24eaf3f23219d1f5abad1cb75d2f7a3f42df3201136ab8c870427da68a7171"
    with ZipFile(path) as archive:
        archive.extractall(tmp_path)
    identity = receipt.capture.load(tmp_path / "identity.json")
    rows = receipt.capture.load(tmp_path / "traces/criteria.json")["records"]
    receipt.verify_wrapper_replays(tmp_path, identity, rows)

    guard = next(row["actual"]["probe-guard"] for row in rows if "probe-guard" in row["actual"])
    del guard["replay"]["guard-run"]["stock"]
    with pytest.raises(ValueError, match="probe-guard/candidate: wrapper trace lacks the original evidence chain"):
        receipt.verify_wrapper_replays(tmp_path, identity, rows)


@pytest.mark.parametrize("route", ["candidate-guardian", "reference-guardian", "reference-direct"])
@pytest.mark.parametrize("change", [None, "wrong-end", "foreign-owner", "reused-guardian", "guardian-retains-stdout"])
def test_linux_guard_replay_binds_both_pipe_ends_to_the_original_peer(route, change):
    side, mode = route.split("-")
    if mode == "direct" and change in ("reused-guardian", "guardian-retains-stdout"):
        pytest.skip("direct wheel launches have no guardian")
    work = PurePosixPath("/run/guard")
    launcher = str(work / "stock-phase-launch")
    adapter = "/stock/netcoredbg"
    log = str(work / "stock-engine.log")
    host = "/install/NetCoreDbg.Mcp.Stateless" if side == "candidate" else "/runtime/bin/python3.12"
    entry = host if side == "candidate" else "/oracle/env/bin/netcoredbg-mcp"
    digest = "a" * 64
    peer = {"pid": 11, "create_time": 1, "parent": [10, 0.5], "role": "server", "executable": host}
    guardian = {"pid": 12, "create_time": 2, "parent": [11, 1], "role": "descendant", "executable": host}
    parent = [12, 2] if mode == "guardian" else [11, 1]
    stock = {"pid": 13, "create_time": 3, "parent": parent, "role": "debugger", "executable": adapter}
    target = {"pid": 14, "create_time": 4, "parent": [13, 3], "role": "debuggee", "executable": "/runtime/dotnet"}
    pipes = ["pipe:[35]", "pipe:[36]", "pipe:[37]"]
    process = {"pid": 13, "create_time": 3, "parent": parent, "image": adapter, "imageSha256": digest,
               "argv": [adapter, f"--engineLogging={log}", "--interpreter=vscode"], "pipes": pipes}
    observed = [peer, stock, target]
    witness = {"adapter": {"pid": 13, "create_time": 3, "parent": parent, "image": adapter,
                            "fds": {"0": [pipes[0], 0], "1": [pipes[1], 1], "2": [pipes[2], 1]}},
               "owner": {"pid": 11, "create_time": 1, "parent": [10, 0.5], "image": host,
                         "fds": {"41": [pipes[0], 1], "42": [pipes[1], 0]}}, "guardian": None}
    if mode == "guardian":
        observed.append(guardian)
        argv = ([host, "--unix-process-group-proxy", launcher, "151", "3"] if side == "candidate" else
                [host, "-I", "/oracle/env/lib/python3.12/site-packages/netcoredbg_mcp/posix_process_owner.py",
                 "--guardian", "8"])
        witness["guardian"] = {"pid": 12, "create_time": 2, "parent": [11, 1], "image": host,
                               "argv": argv, "fds": {"0": [pipes[0], 0]} if side == "candidate" else {}}
    if change == "wrong-end":
        witness["owner"]["fds"]["42"][1] = 1
    elif change == "foreign-owner":
        observed.append({**peer, "pid": 15, "parent": [11, 1], "role": "descendant"})
        witness["owner"].update(pid=15, parent=[11, 1])
    elif change == "reused-guardian":
        witness["guardian"]["create_time"] += 1
    elif change == "guardian-retains-stdout":
        witness["guardian"]["fds"]["19"] = [pipes[1], 1]
    proof = {"process": process, "log": log, "launcher": launcher,
             "linuxCustody": {name: witness for name in receipt.stock_guard.BOUNDARIES}}
    observation = {"cwd": str(work), "command": [entry], "cleanup": {"exitCode": 0, "stdoutTail": "", "remaining": 0,
                   "forced_terminations": 0, "unowned_suspects": 0, "observed": observed}}
    identity = {"stockAdapter": adapter, "stockAdapterSha256": digest, "stockArchiveMemberSha256": digest,
                "stockRelease": receipt.pair.STOCK_RELEASE}
    args = (proof, observation, identity, [14, 4], PurePosixPath, 10)
    if change is None:
        assert receipt.guard_stock_birth(*args, side=side) == (13, 3)
    else:
        with pytest.raises(ValueError):
            receipt.guard_stock_birth(*args, side=side)


@pytest.mark.parametrize("flags,mode", [("02004000", 0), ("02004001", 1), ("010000000", None)])
def test_linux_guard_reads_proc_access_mode_not_unrelated_descriptor_flags(tmp_path, monkeypatch, flags, mode):
    proc = tmp_path / "proc"
    (proc / "fdinfo").mkdir(parents=True)
    (proc / "fdinfo" / "41").write_text(f"pos:\t0\nflags:\t{flags}\nmnt_id:\t17\n", encoding="utf-8")
    monkeypatch.setattr(type(tmp_path), "readlink", lambda _fd: "pipe:[35]")
    assert receipt.stock_guard.pipe_descriptor(proc, "41") == ["pipe:[35]", mode]


def test_linux_guard_retains_the_custody_attempt_before_any_boundary(tmp_path, monkeypatch):
    from types import SimpleNamespace

    stock = receipt.stock_guard
    adapter = tmp_path / "netcoredbg"
    adapter.write_bytes(b"private stock test image")
    observer = stock.Observer(tmp_path, adapter, receipt.pair.sha256(adapter), adapter, side="reference")
    peer_id, adapter_id = (11, 1), (13, 3)
    executable = "/runtime/bin/python3.12"
    rows = {peer_id: {"pid": 11, "create_time": 1, "parent": (10, 0.5), "role": "server", "executable": executable},
            adapter_id: {"pid": 13, "create_time": 3, "parent": peer_id, "role": "debugger", "executable": str(adapter)}}
    processes = {peer_id: SimpleNamespace(exe=lambda: executable, ppid=lambda: 10),
                 adapter_id: SimpleNamespace(exe=lambda: str(adapter), ppid=lambda: 11)}
    owned = SimpleNamespace(rows=rows, client=(10, 0.5), executable="/oracle/env/bin/netcoredbg-mcp", live=processes.get)
    descriptors = {"0": ["pipe:[35]", 0], "1": ["pipe:[36]", 1], "2": ["pipe:[37]", 1]}
    monkeypatch.setattr(stock, "pipe_descriptor", lambda proc, fd: descriptors[fd])
    wrong_ends = {"41": ["pipe:[35]", 1], "42": ["pipe:[36]", 1]}
    monkeypatch.setattr(stock, "related_pipes", lambda proc, links, evidence: evidence.update(wrong_ends))
    attempt = observer.linux_custody.setdefault("before-validation", {})
    with pytest.raises(ValueError, match="opposite directions"):
        observer.linux_pipes(owned, adapter_id, rows[adapter_id], attempt)
    evidence = tmp_path / "retained"
    evidence.mkdir()
    observer.retain(evidence)
    retained = receipt.capture.load(evidence / stock.PROOF)
    assert retained["process"] is None and retained["boundaries"] == {}
    failed = retained["linuxCustody"]["before-validation"]
    assert failed["owner"]["pid"] == 11 and failed["owner"]["fds"] == wrong_ends
    assert failed["adapter"]["pid"] == 13 and failed["adapter"]["fds"] == descriptors


def test_linux_guard_rejects_different_case_source():
    messages = [{"type": "request", "command": "setBreakpoints", "seq": 1,
                 "arguments": {"source": {"path": "/fixture/program.cs"}, "breakpoints": [{"line": 2}]}}]
    with pytest.raises(ValueError, match="changed their exact source key"):
        receipt.guard_stock_updates(messages, (1, 1, 1, 1), PurePosixPath("/fixture/Program.cs"),
                                    {"checkpoint": 2, "caller": 3, "case": 4}, PurePosixPath)


@pytest.mark.parametrize("change,error", [
    (None, None), ("path", "wrong original arguments"), ("line", "wrong original arguments"),
    ("expression", "wrong original arguments"), ("phase", "wrong original arguments"),
    ("missing-stack", "ambiguous wire exchange"), ("different-stack", "guard stack did not witness"),
    ("arm-missing", "one arm and one removal"), ("reply-missing", "lacks a unique original response"),
    ("reversed", "in order"), ("caller-removed", "did not preserve"), ("case-left", "did not preserve"),
    ("case-rearmed", "outside the guard run"), ("different-cell", "different image, log or process birth"),
    ("different-birth", "mixed stock log boundary"), ("appended-after-eof", "changed after MCP EOF"),
])
@pytest.mark.parametrize("side", receipt.capture.SIDES)
def test_current_guard_original(tmp_path, side, change, error):
    import hashlib

    original = os.environ.get("NCD044_GUARD_EVIDENCE")
    if not original:
        pytest.skip("requires a newly captured stock probe-guard on this platform")
    evidence = Path(original)
    identity = receipt.capture.load(evidence / "identity.json")
    manifest = receipt.capture.load(evidence / "manifest.json")
    assert identity["captureMode"] == "guard-diagnostic" and list(manifest["scenarios"]) == ["probe-guard"]
    scenarios = manifest["scenarios"]
    cell = scenarios["probe-guard"]["sides"][side]
    stock = receipt.stock_guard
    folder, observation, _ = receipt.peer_cell(evidence, identity, scenarios, "probe-guard", side)
    worker = receipt.capture.load(evidence / cell["worker"])
    observer_pid = worker["processFamily"]["observerPid"]
    positive = receipt.replay_guard(folder, observation, identity, side=side, observer_pid=observer_pid)
    if change is None:
        assert positive == cell["replayedRequests"]
        return

    copied = tmp_path / "evidence"
    target = copied / cell["evidence"]
    shutil.copytree(folder, target)
    wire = target / "frames.json"
    frames = receipt.capture.load(wire)
    calls = observation["rows"]["probe-guard"]["calls"]
    if change in ("path", "line", "expression", "phase"):
        frame, = [frame for frame in frames if frame["direction"] == "sent"
                  and json.loads(frame["text"]).get("id") == calls["guard-run"]]
        message = json.loads(frame["text"])
        args = message["params"]["arguments"]
        if change == "phase":
            args["phase"] = "after"
        else:
            key = {"path": "file", "line": "line", "expression": "expression"}[change]
            value = args["probe"][key]
            args["probe"][key] = value + 1 if change == "line" else value + "-substituted"
        frame["text"] = json.dumps(message)
        wire.write_text(json.dumps(frames), encoding="utf-8")
    elif change in ("missing-stack", "different-stack"):
        frame, = [frame for frame in frames if frame["direction"] == "received"
                  and json.loads(frame["text"]).get("id") == calls["before-checkpoint-stack-2"]]
        if change == "missing-stack":
            frames.remove(frame)
        else:
            message = json.loads(frame["text"])
            content = message["result"]["content"]
            data = json.loads(content[0]["text"])
            data["data"]["frames"][0]["source"] += "-substituted"
            content[0]["text"] = json.dumps(data)
            frame["text"] = json.dumps(message)
        wire.write_text(json.dumps(frames), encoding="utf-8")
    else:
        proof_path = target / stock.PROOF
        proof = receipt.capture.load(proof_path)
        log = target / stock.LOG
        if change == "different-cell":
            other = "candidate" if side == "reference" else "reference"
            donor = evidence / scenarios["probe-guard"]["sides"][other]["evidence"]
            shutil.copyfile(donor / stock.LOG, log)
            shutil.copyfile(donor / stock.PROOF, proof_path)
        elif change == "different-birth":
            proof["boundaries"]["before-run"]["create_time"] += 1
            proof_path.write_text(json.dumps(proof), encoding="utf-8")
        elif change == "appended-after-eof":
            raw = log.read_bytes()
            log.write_bytes(raw + raw.splitlines(keepends=True)[-1])
        else:
            raw = log.read_bytes()
            physical = [line + b"\n" for line in raw.split(b"\n")[:-1]]
            messages = stock.stock_messages(raw)
            updates = positive["guard-run"]["stock"]["updates"]
            arm_reply = updates["arm"]
            retire_reply = updates["removal"]
            arm, = [index for index, request in stock.breakpoint_requests(messages)
                    if request["seq"] == messages[arm_reply]["request_seq"]]
            retire, = [index for index, request in stock.breakpoint_requests(messages)
                       if request["seq"] == messages[retire_reply]["request_seq"]]
            removed = set()
            if change in ("arm-missing", "reply-missing"):
                removed.add(arm_reply)
                if change == "arm-missing":
                    removed.add(arm)
            elif change == "reversed":
                physical[arm_reply], physical[retire_reply] = physical[retire_reply], physical[arm_reply]
            elif change == "case-rearmed":
                insert = proof["boundaries"]["before-second-release"]["entries"]
                # A later arm with a distinct DAP sequence must still be refused.
                messages[arm]["seq"] = 100000
                physical.insert(insert, b"-> (C) " + json.dumps(messages[arm]).encode() + b"\n")
                for cut in proof["boundaries"].values():
                    cut["entries"] += int(cut["entries"] > insert)
            else:
                points = messages[retire]["arguments"]["breakpoints"]
                lines = observation["rows"]["probe-guard"]["lines"]
                if change == "caller-removed":
                    points[:] = [point for point in points if point["line"] != lines["caller"]]
                else:
                    points.append({"line": lines["case"]})
                physical[retire] = b"-> (C) " + json.dumps(messages[retire]).encode() + b"\n"
            physical = [line for i, line in enumerate(physical) if i not in removed]
            raw = b"".join(physical)
            for cut in proof["boundaries"].values():
                cut["entries"] -= sum(i < cut["entries"] for i in removed)
                prefix = b"".join(physical[:cut["entries"]])
                cut.update(bytes=len(prefix), sha256=hashlib.sha256(prefix).hexdigest())
            proof["completeSha256"] = hashlib.sha256(raw).hexdigest()
            proof_path.write_text(json.dumps(proof), encoding="utf-8")
            log.write_bytes(raw)

    receipt.pair.save(copied / cell["worker"], {**worker, "members": receipt.members(target)})
    checked, changed_observation, _ = receipt.peer_cell(copied, identity, scenarios, "probe-guard", side)
    with pytest.raises(ValueError, match=error):
        receipt.replay_guard(checked, changed_observation, identity, side=side, observer_pid=observer_pid)


def test_missing_comparison_or_original_subrow_cannot_qualify_cancel():
    original = {"rows": {"cancel": {"errors": []}}}
    receipt.require_subrows("cancel", "candidate", original, {"cancel": "MATCH"})
    with pytest.raises(ValueError, match="comparison subrows"):
        receipt.require_subrows("cancel", "candidate", original, {})
    with pytest.raises(ValueError, match="incomplete original subrows"):
        receipt.require_subrows("cancel", "candidate", {"rows": {}}, {"cancel": "MATCH"})
