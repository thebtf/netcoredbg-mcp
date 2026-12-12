"""Controls for crediting only correlated, explicit POSIX backend refusals."""

import json
import sys
from pathlib import Path

import pytest

from . import native_posix_behavior as behavior
from .native_posix_behavior import (
    FILES,
    OUTPUT,
    correlate,
    original_outcomes,
    runtime_lookup,
    smoke_pairs,
    wire_outcome,
)


def response(error, *, transport_error=False):
    return {"response": {"result": {"isError": transport_error, "structuredContent": {"error": error}}}}


SIDES = ("reference", "candidate")


def test_replay_rejects_a_call_substituted_from_a_different_profile():
    original = {"request": {"id": 4, "params": {"name": "ui_get_window_tree", "arguments": {"max_depth": 1}}},
                **response("The local discovery helper is unavailable.")}
    with pytest.raises(ValueError, match="foreign or incomplete"):
        correlate({4: original}, 4, "ui_get_window_tree", {})
    with pytest.raises(ValueError, match="foreign or incomplete"):
        correlate({4: dict(original, response=None)}, 4, "ui_get_window_tree", {"max_depth": 1})

@pytest.mark.parametrize(("reply", "kind"), [
    (None, "NO_REPLY"),
    ({"error": {"code": -32601, "message": "Method not found"}}, "JSON_RPC_ERROR"),
    (response("The local discovery helper is unavailable.", transport_error=True)["response"], "MCP_TOOL_ERROR"),
    (response("The local discovery helper is unavailable.")["response"], "APPLICATION"),
])
def test_original_reply_channels_are_distinct(reply, kind):
    assert wire_outcome({"response": reply})["kind"] == kind


def test_unpaired_smoke_rows_keep_reference_pass_and_candidate_blocked_and_invalid_setup():
    def smoke(status, reason):
        return wire_outcome({"response": {"result": {
            "isError": False, "structuredContent": {"data": {"status": status, "reason": reason}},
        }}})

    outcomes = {
        f"{FILES}/reference": {"calls": {3: smoke("PASS", "runtime smoke v2 scenario passed")}},
        f"{FILES}/candidate": {"calls": {
            3: smoke("BLOCKED", "native file observation requires Windows or 64-bit Linux"),
            4: smoke("INVALID_SETUP", "invalid plan file"),
        }},
        f"{OUTPUT}/reference": {"calls": {3: smoke("PASS", "output observed")}},
        f"{OUTPUT}/candidate": {"calls": {3: smoke("PASS", "output observed")}},
    }
    pairs = smoke_pairs({FILES: {"reference": {}}, OUTPUT: {side: {} for side in SIDES}}, outcomes)
    assert pairs[FILES] == {
        "status": "UNPAIRED",
        "originals": {side: outcomes[f"{FILES}/{side}"] for side in SIDES},
    }
    assert pairs[OUTPUT]["status"] == "BOTH_REPLAYED"


def test_reference_keeps_runtime_visible_to_adapter_and_uses_matching_sdk(monkeypatch):
    sdk = Path(sys.executable)
    env = {"PATH": str(sdk.parent), "DOTNET_ROOT": str(sdk.parent)}
    monkeypatch.setattr(behavior.shutil, "which", lambda name, *, path: str(sdk) if name == "dotnet" else None)
    assert runtime_lookup(env, sdk) == str(sdk.resolve())
    monkeypatch.setattr(behavior.shutil, "which", lambda name, *, path: None)
    with pytest.raises(ValueError, match="selected SDK"):
        runtime_lookup(env, sdk)


def test_reference_rejects_an_ambient_bridge(monkeypatch):
    sdk = Path(sys.executable)
    monkeypatch.setattr(behavior.shutil, "which", lambda name, *, path: str(sdk))
    with pytest.raises(ValueError, match="outside the wheel"):
        runtime_lookup({"PATH": str(sdk.parent)}, sdk)


def test_original_launch_application_error_survives_a_sibling_protocol_error():
    messages = [
        ("sent", {"id": 1, "method": "initialize", "params": {}}),
        ("received", {"id": 1, "result": {}}),
        ("sent", {"method": "notifications/initialized", "params": {}}),
        ("sent", {"id": 2, "method": "tools/call", "params": {"name": "start_debug", "arguments": {}}}),
        ("received", {"id": 2, **response("Configuration failed: configurationDone: 0x80070002")["response"]}),
        ("sent", {"id": 3, "method": "tools/call", "params": {"name": "get_debug_state", "arguments": {}}}),
        ("received", {"id": 3, "error": {"code": -32603, "message": "Internal error"}}),
    ]
    frames = [{"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}
              for direction, message in messages]
    assert original_outcomes(frames) == {
        2: {"tool": "start_debug", "kind": "APPLICATION",
            "error": "Configuration failed: configurationDone: 0x80070002"},
        3: {"tool": "get_debug_state", "kind": "JSON_RPC_ERROR",
            "error": {"code": -32603, "message": "Internal error"}},
    }


def test_entry_witness_cannot_be_omitted_or_substituted(tmp_path):
    token = "ab" * 16
    name = f"ncd-entry-{token}.json"
    target = {"receipt": name, "pid": 812, "create_time": 1,
              "program": "/owned/NativePauseApp.dll", "stateRequestId": 3,
              "outputRequestId": 4, "lastStateRequestId": 5}
    record = {"target": target, "project": "/owned", "targetPath": "/bin",
              "launchRequestId": 2, "stopRequestId": 6, "after": {"requestId": 7}, "launchEpochMs": 1000,
              "cleanup": {"observed": [{"role": "debuggee", "pid": 812, "create_time": 1}]}}
    calls = [("start_debug", behavior.fixture_launch(target["program"], "/owned", token, "/bin"),
              {"data": {"success": True}}),
             (behavior.STATE, {}, {"data": {"state": "running", "debuggeePid": 812, "debuggeeAlive": True}}),
             ("get_output_tail", {"lines": 30}, {"data": {"output": "NATIVE_PAUSE_READY"}}),
             (behavior.STATE, {}, {"data": {"state": "running", "debuggeePid": 812, "debuggeeAlive": True}}),
             ("stop_debug", {}, {"data": {"success": True}}), (behavior.STATE, {}, {"state": "idle"})]
    messages = [("sent", {"id": 1, "method": "initialize", "params": {}}), ("received", {"id": 1, "result": {}}),
                ("sent", {"method": "notifications/initialized", "params": {}})]
    for ident, (tool, args, reply) in enumerate(calls, start=2):
        messages.extend([("sent", {"id": ident, "method": "tools/call", "params": {"name": tool, "arguments": args}}),
                         ("received", {"id": ident, "result": {"structuredContent": reply}})])
    frames = [{"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})}
              for direction, message in messages]
    (tmp_path / "frames.json").write_text(json.dumps(frames), encoding="utf-8")
    witness = {"token": token, "pid": 812, "writerStartUnixTicks": 10_000_000, "utcUnixMs": 1001}

    with pytest.raises(ValueError, match="entry witness is missing"):
        behavior.replay_fixture(tmp_path, record)
    foreign = "ncd-entry-abcdef1234567890abcdef1234567890.json"
    (tmp_path / foreign).write_text(json.dumps(witness), encoding="utf-8")
    with pytest.raises(ValueError, match="entry witness name differs"):
        behavior.replay_fixture(tmp_path, dict(record, target=dict(target, receipt=foreign)))
    (tmp_path / name).write_text(json.dumps(dict(witness, token="wrong")), encoding="utf-8")
    with pytest.raises(ValueError, match="entry witness token differs"):
        behavior.replay_fixture(tmp_path, record)
    (tmp_path / name).write_text(json.dumps(dict(witness, pid=813)), encoding="utf-8")
    with pytest.raises(ValueError, match="original fixture lifetime witness differs"):
        behavior.replay_fixture(tmp_path, record)
    (tmp_path / name).write_text(json.dumps(witness), encoding="utf-8")
    _, output, receipt = behavior.replay_fixture(tmp_path, record)
    assert output["output"] == "NATIVE_PAUSE_READY"
    assert receipt == witness


def test_blocked_and_idle_rows_never_count_as_paired_active_requests():
    catalog = behavior.load(behavior.REFERENCE / "catalog.json")["catalog"]["tools"]
    profile_set = behavior.ui_profiles.build_profiles(Path(behavior.UI_FILE))
    summaries = {
        side: {"wire": {"member": side}, "calls": {"phases": {"active": {
            behavior.ui_profiles.identity(profile): {"status": "UNMET_PREREQUISITES"}
            for profile in profile_set
        }, "idle": {"ui_get_window_tree/default": {"status": "NO_ACTIVE_TARGET_OBSERVED", "requestId": 9,
                                                    "arguments": {}}}},
            "prerequisites": {}, "stoppedAfterRequestId": None}}
        for side in SIDES
    }
    result = behavior.ui_workbook(catalog, summaries)
    assert result["uiProfileAccounting"]["pairedActiveRequests"] == 0
    assert result["uiProfileAccounting"]["pairedActiveGuardObservations"] == 0
    assert result["uiProfileAccounting"]["verifiedUiEffects"] == 0
    assert result["uiProfileAccounting"]["activeMembership"] == {
        "NO_PAIRED_ACTIVE_REQUEST": sorted(behavior.ui_profiles.identity(profile) for profile in profile_set),
    }
    assert result["uiCases"]["ui_get_window_tree/default"]["originals"]["candidate"]["phases"]["idle"]["requestId"] == 9


@pytest.mark.parametrize(("candidate", "expected"), [
    ({"status": "APPLICATION_FAILURE_UNCLASSIFIED", "platformRefusal": "windows-grid"},
     "PAIRED_PLATFORM_REFUSALS_OBSERVED"),
    ({"status": "APPLICATION_FAILURE_UNCLASSIFIED"}, "PAIRED_REQUESTS_EFFECT_UNVERIFIED"),
    ({"status": "CANDIDATE_FILE_DIALOG_PATH_VALIDATION_REFUSAL"}, "PAIRED_DIFFERENT_PRE_DISPATCH_REFUSALS_OBSERVED"),
    ({"status": "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"}, "PAIRED_REQUESTS_UI_DELTA_OBSERVED"),
    ({"status": "PROTOCOL_OR_TOOL_ERROR"}, "PAIRED_REQUESTS_PROTOCOL_OR_TOOL_FAILURE"),
])
def test_original_refusal_and_unproven_effects_get_different_pair_results(candidate, expected):
    catalog = behavior.load(behavior.REFERENCE / "catalog.json")["catalog"]["tools"]
    text_delta = candidate["status"] == "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT"
    if candidate["status"] == "CANDIDATE_FILE_DIALOG_PATH_VALIDATION_REFUSAL":
        selected = "ui_file_dialog/default-accept"
    else:
        selected = "ui_text/set" if text_delta else "ui_grid/viewport"
    planned = behavior.ui_profiles.build_profiles(Path(behavior.UI_FILE))
    profile, = (p for p in planned if behavior.ui_profiles.identity(p) == selected)
    captures = {}
    for side in SIDES:
        rows = {behavior.ui_profiles.identity(p): {"status": "UNMET_PREREQUISITES"} for p in planned}
        rows[selected] = {"requestId": 11, "arguments": profile.arguments, **(
            {"status": "REFERENCE_WINDOWS_BACKEND_MISSING", "platformRefusal": "windows-backend"}
            if side == "reference" else candidate)}
        captures[side] = {"wire": {"member": side}, "calls": {"platform": "linux-x64", "captureVersion": 2,
                          "phases": {"active": rows}, "prerequisites": {}, "stoppedAfterRequestId": None}}
    result = behavior.ui_workbook(catalog, captures)
    assert result["uiCases"][selected]["status"] == expected
    assert (selected not in result["unresolvedUiProfiles"]) is (expected == "PAIRED_PLATFORM_REFUSALS_OBSERVED")
    assert result["uiProfileAccounting"]["verifiedUiEffects"] == 0


@pytest.mark.parametrize(("key", "requirements"), [
    ("ui_diff/captured", {"two-snapshots"}),
    ("ui_monitor_wait/retained-options", {"started-monitor"}),
    ("ui_click_at/owned-point", {"owned-coordinates", "owned-pointer-target"}),
    ("ui_take_screenshot/strict-target", {"owned-physical-window"}),
    ("ui_send_keys_focused/keys", {"active-input-receiver"}),
    ("ui_file_dialog/default-accept", {"owned-file-dialog"}),
    ("ui_get_held_modifiers/default", set()),
])
def test_omissions_identify_the_exact_unverified_windows_resource(key, requirements):
    catalog = behavior.load(behavior.REFERENCE / "catalog.json")["catalog"]["tools"]
    result = behavior.ui_workbook(catalog, {})
    assert result["uiCases"][key]["windowsPrerequisites"] == {
        name: {side: {"status": "UNVERIFIED"} for side in SIDES} for name in requirements
    }


def console_packet(arguments, ident, status, *, route=None):
    row = {"arguments": arguments, "requestId": ident, "status": status,
           "wireOutcome": {"kind": "APPLICATION", "state": "running"}}
    if route is not None:
        row["platformRefusal"] = route
    return row


def test_failed_console_producers_do_not_turn_unsent_profiles_into_coverage():
    catalog = behavior.load(behavior.REFERENCE / "catalog.json")["catalog"]["tools"]
    planned = behavior.ui_profiles.build_profiles(Path(behavior.UI_FILE))
    active = {side: {behavior.ui_profiles.identity(p): {"status": "NOT_ADVERTISED"} for p in planned}
              for side in SIDES}
    for side in SIDES:
        route = "windows-backend" if side == "reference" else "windows-desktop-unavailable"
        active[side].update({
            "ui_diff/missing": console_packet({}, 11, "EMPTY_SNAPSHOT_STORE_OBSERVED"),
            "ui_snapshot/id": console_packet({}, 19, "backend diagnostic", route=route),
            "ui_snapshot/limited": console_packet({}, 20, "backend diagnostic", route=route),
            "ui_diff/captured": {"status": "UNMET_PREREQUISITES", "missing": ["two-snapshots"],
                                 "consoleControl": console_packet({}, 21, "EMPTY_SNAPSHOT_STORE_OBSERVED")},
            "ui_clipboard_read/default": {"status": "UNMET_PREREQUISITES",
                                          "missing": ["isolated-display-and-owned-input-receiver"]},
        })
    captures = {side: {"wire": {}, "calls": {"phases": {"active": active[side]}, "prerequisites": {},
                                             "stoppedAfterRequestId": None}} for side in SIDES}
    result = behavior.ui_workbook(catalog, captures)
    rows = result["uiCases"]
    diff = rows["ui_diff/captured"]
    assert diff["status"] == "NO_PAIRED_ACTIVE_REQUEST"
    assert diff["consoleDisposition"]["sides"]["candidate"] == {
        "status": "WINDOWS_PRODUCER_REFUSAL_OBSERVED",
        "producerRefusalRequestIds": {"ui_snapshot/id": 19, "ui_snapshot/limited": 20},
        "emptyGuardRequestId": 11, "failedProducerLookupRequestId": 21,
    }
    assert rows["ui_clipboard_read/default"]["consoleDisposition"]["status"] == (
        "UNTESTED_WITHOUT_ISOLATED_INPUT_OR_DESKTOP"
    )
    assert {"ui_diff/captured", "ui_clipboard_read/default"} <= set(result["unresolvedUiProfiles"])
    active["candidate"]["ui_snapshot/limited"].pop("platformRefusal")
    diff = behavior.ui_workbook(catalog, captures)["uiCases"]["ui_diff/captured"]
    assert diff["consoleDisposition"]["sides"]["candidate"]["status"] == "PREREQUISITE_EVIDENCE_INCOMPLETE"


@pytest.mark.parametrize(("mutation", "expected"), [
    (None, True), ("unsent", False), ("generic", False), ("wrong-mode", False), ("foreign-source", False),
])
def test_text_delta_needs_both_original_candidate_guards(mutation, expected):
    args = {"action": "set_text", "automation_id": "Ncd047Control", "text": "NCD-047 Ω"}
    candidate = console_packet(args, 20, "CANDIDATE_REQUIRES_NEW_WRITE_ARGUMENT")
    explicit = console_packet(args | {"replacement_mode": "provider_value"}, 21,
                              "CANDIDATE_WINDOWS_BACKEND_UNAVAILABLE", route="windows-desktop-unavailable")
    candidate.update(backendAdmissionRequestId=12, consoleControl=explicit)
    explicit["sources"] = [12, 20]
    if mutation == "unsent":
        candidate.pop("consoleControl")
    elif mutation == "generic":
        explicit["status"] = "APPLICATION_FAILURE_UNCLASSIFIED"
    elif mutation == "wrong-mode":
        explicit["arguments"]["replacement_mode"] = "keyboard"
    elif mutation == "foreign-source":
        explicit["sources"] = [12, 19]
    reference = console_packet(args, 99, "REFERENCE_WINDOWS_BACKEND_MISSING", route="windows-backend")
    assert behavior.console_text_delta({"reference": reference, "candidate": candidate}) is expected


@pytest.mark.parametrize("mutation", [None, "missing", "wrong-request", "wrong-source", "extra-v2"])
def test_console_replay_correlates_failed_snapshot_lookup(tmp_path, monkeypatch, mutation):
    profiles = {behavior.ui_profiles.identity(p): p for p in behavior.ui_profiles.build_profiles(tmp_path)}
    before, after, diff = (profiles[key] for key in ("ui_snapshot/id", "ui_snapshot/limited", "ui_diff/captured"))
    monkeypatch.setattr(behavior.ui_profiles, "build_profiles", lambda _: (before, after, diff))
    monkeypatch.setattr(behavior, "advertised_ui", lambda _: {before.tool, diff.tool})
    folder = tmp_path / "ui-discovery" / "candidate"
    folder.mkdir(parents=True)
    (folder / behavior.UI_FILE).write_bytes(behavior.UI_FILE_CONTENT)
    (folder / "frames.json").write_text("[]", encoding="utf-8")
    (tmp_path / "inputs.json").write_text(json.dumps({"platform": "linux-x64", "packageMembers": {}}),
                                         encoding="utf-8")
    refused = {"code": "UI_DESKTOP_BACKEND_UNAVAILABLE", "error": behavior.ui_profiles.DESKTOP_UNAVAILABLE_ERROR,
               "state": "running"}
    names = {"before": before.arguments["snapshot"], "after": after.arguments["snapshot"]}
    arguments = diff.arguments | names
    active = {behavior.ui_profiles.identity(profile): {"arguments": profile.arguments, "sources": [], "requestId": rid}
              for profile, rid in ((before, 12), (after, 13))}
    missing = {"status": "UNMET_PREREQUISITES", "missing": ["two-snapshots"]}
    control = {"arguments": arguments, "sources": [12, 13], "requestId": 14}
    if mutation == "wrong-source":
        control["sources"] = [13, 12]
    active["ui_diff/captured"] = missing if mutation == "missing" else missing | {"consoleControl": control}
    record = {"side": "candidate", "target": {"pid": 812, "outputRequestId": 11, "lastStateRequestId": 20},
              "project": "/owned", "launchRequestId": 10, "beforeUi": {"requestId": 2}, "after": {"requestId": 30},
              "uiCalls": {"idle": {}, "active": active, "afterStop": {}}, "uiPrerequisites": {},
              "uiCaptureVersion": 2 if mutation == "extra-v2" else 3,
              "advertisedUiTools": sorted({before.tool, diff.tool})}

    def exchange(ident, tool, args, data):
        return {"request": {"id": ident, "method": "tools/call", "params": {"name": tool, "arguments": args}},
                "response": {"id": ident, "result": {"structuredContent": data}}}

    wire_args = arguments | {"after": "foreign"} if mutation == "wrong-request" else arguments
    calls = {2: exchange(2, behavior.STATE, {}, {"state": "idle"}),
             12: exchange(12, before.tool, before.arguments, refused),
             13: exchange(13, after.tool, after.arguments, refused),
             14: exchange(14, diff.tool, wire_args, {"state": "running", "data": names | {
                 "status": "FAIL", "reason": "snapshot not found", "available_snapshots": [],
             }})}
    facts = {"pid": 812, "generation": "original-token"}
    output = {"output": behavior.FACTS_PREFIX + json.dumps(facts)}
    monkeypatch.setattr(behavior, "replay_fixture", lambda *_: (calls, output, {"token": "original-token"}))
    if mutation is None:
        row = behavior.ui_exchanges(folder, record)["phases"]["active"]["ui_diff/captured"]
        assert row["status"] == "UNMET_PREREQUISITES"
        assert "requestId" not in row
        assert row["consoleControl"]["status"] == "EMPTY_SNAPSHOT_STORE_OBSERVED"
    else:
        mismatch = "console control admission differs|its provenance differs|foreign or incomplete"
        with pytest.raises(ValueError, match=mismatch):
            behavior.ui_exchanges(folder, record)

