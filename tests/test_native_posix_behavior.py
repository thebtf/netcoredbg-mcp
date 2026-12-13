"""Controls for crediting only correlated, explicit POSIX backend refusals."""

import asyncio
import json
import sys
from pathlib import Path

import pytest

from . import native_posix_behavior as behavior
from .native_expression_consumer import CLIENT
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


def initialize_result(side, **overrides):
    return {
        "protocolVersion": behavior.plans.PROTOCOL,
        "serverInfo": {"name": behavior.SERVER_IDENTITIES[side], "version": "1.0.0"},
        "capabilities": {"tools": {"listChanged": False}},
        **overrides,
    }


@pytest.mark.parametrize(("side", "overrides", "message"), [
    ("candidate", {}, None),
    ("reference", {}, None),
    ("candidate", {"protocolVersion": "2024-11-05"}, "protocol negotiation failed"),
    ("candidate", {"serverInfo": None}, "does not identify the installed candidate server"),
    ("candidate", {"serverInfo": {"name": "netcoredbg-mcp", "version": "1.25.0"}},
     "does not identify the installed candidate server"),
    ("reference", {"serverInfo": {"name": "netcoredbg-mcp-stateless", "version": "1.0.0"}},
     "does not identify the installed reference server"),
    ("candidate", {"serverInfo": {"name": "netcoredbg-mcp-stateless"}},
     "does not identify the installed candidate server"),
    ("candidate", {"serverInfo": {"name": "netcoredbg-mcp-stateless", "version": "  "}},
     "does not identify the installed candidate server"),
    ("candidate", {"capabilities": {}}, "advertises no usable capabilities"),
    ("candidate", {"capabilities": None}, "advertises no usable capabilities"),
    ("candidate", {"capabilities": {"tools": None}}, "does not advertise the tool catalog"),
    ("candidate", {"capabilities": {"tools": {}}}, None),
])
def test_initialize_reply_must_identify_the_installed_server(side, overrides, message):
    result = initialize_result(side, **overrides)
    if message is None:
        assert behavior.validate_initialize(result, side) is result
    else:
        with pytest.raises(ValueError, match=message):
            behavior.validate_initialize(result, side)


def test_each_side_has_its_own_installed_identity():
    for side in SIDES:
        other = "reference" if side == "candidate" else "candidate"
        with pytest.raises(ValueError, match=f"does not identify the installed {side} server"):
            behavior.validate_initialize(initialize_result(other), side)


class NegotiationPeer:
    """The initialize request and the initialized notification, in the order they are sent."""

    def __init__(self, result):
        self.result = result
        self.calls = []

    async def request(self, method, params):
        self.calls.append(("request", method, params))
        return self.result

    async def send(self, **fields):
        self.calls.append(("send", fields.get("method"), fields))


@pytest.mark.parametrize("overrides", [{}, {"serverInfo": {"name": "another-server", "version": "1"}}])
def test_live_initialize_is_checked_before_the_session_is_initialized(overrides):
    result = initialize_result("candidate", **overrides)
    peer = NegotiationPeer(result)
    if not overrides:
        assert asyncio.run(behavior.negotiate(peer, "candidate")) == result
        assert [(kind, method) for kind, method, _ in peer.calls] == [
            ("request", "initialize"), ("send", "notifications/initialized"),
        ]
        return
    with pytest.raises(ValueError, match="does not identify the installed candidate server"):
        asyncio.run(behavior.negotiate(peer, "candidate"))
    assert [(kind, method) for kind, method, _ in peer.calls] == [("request", "initialize")]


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
              "launchRequestId": 2, "stopRequestId": 6, "after": {"requestId": 7, "state": "idle"}, "launchEpochMs": 1000,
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
    ({"status": "APPLICATION_FAILURE_UNCLASSIFIED", "platformRefusal": "windows-discovery"},
     "PAIRED_REQUESTS_EFFECT_UNVERIFIED"),
    ({"status": "APPLICATION_FAILURE_UNCLASSIFIED", "platformRefusal": "windows-backend"},
     "PAIRED_REQUESTS_EFFECT_UNVERIFIED"),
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


@pytest.mark.parametrize(("side", "route", "expected"), [
    ("candidate", "windows-desktop-unavailable", True),
    ("candidate", "windows-grid", True),
    ("candidate", "windows-discovery", False),
    ("candidate", "windows-backend", False),
    ("candidate", "win32-capture", False),
    ("candidate", None, False),
    ("reference", "windows-backend", True),
    ("reference", "win32-capture", True),
    ("reference", "windows-discovery", False),
    ("reference", "windows-desktop-unavailable", False),
    ("reference", "windows-grid", False),
    ("unknown", "windows-desktop-unavailable", False),
])
def test_only_a_proved_refusal_route_credits_its_own_side(side, route, expected):
    row = {} if route is None else {"platformRefusal": route}
    assert behavior.ui_profiles.credited_platform_refusal(side, row) is expected


def test_an_unproven_discovery_refusal_stays_a_diagnostic_without_crediting_the_pair():
    catalog = behavior.load(behavior.REFERENCE / "catalog.json")["catalog"]["tools"]
    planned = behavior.ui_profiles.build_profiles(Path(behavior.UI_FILE))
    selected = "ui_get_focused_element/default"
    profile, = (p for p in planned if behavior.ui_profiles.identity(p) == selected)
    captures = {}
    for side in SIDES:
        rows = {behavior.ui_profiles.identity(p): {"status": "UNMET_PREREQUISITES"} for p in planned}
        diagnostic = {"requestId": 11, "arguments": profile.arguments,
                      "status": "CANDIDATE_HELPER_UNAVAILABLE_CAUSE_UNPROVEN",
                      "platformRefusal": "windows-discovery"}
        rows[selected] = (
            diagnostic if side == "candidate"
            else {"requestId": 11, "arguments": profile.arguments,
                  "status": "REFERENCE_WINDOWS_BACKEND_MISSING", "platformRefusal": "windows-backend"}
        )
        captures[side] = {"wire": {"member": side}, "calls": {"platform": "linux-x64", "captureVersion": 2,
                          "phases": {"active": rows}, "prerequisites": {}, "stoppedAfterRequestId": None}}
    result = behavior.ui_workbook(catalog, captures)
    row = result["uiCases"][selected]
    assert row["status"] == "PAIRED_REQUESTS_EFFECT_UNVERIFIED"
    assert selected in result["unresolvedUiProfiles"]
    assert result["uiProfileAccounting"]["pairedPlatformRefusals"] == 0
    # The observation itself is preserved, only its credit is withheld.
    assert row["originals"]["candidate"]["phases"]["active"]["platformRefusal"] == "windows-discovery"
    assert (behavior.ui_profiles.credited_platform_refusal("candidate", {"platformRefusal": "windows-discovery"})
            is False)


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


@pytest.mark.parametrize("mutation", [None, "missing", "wrong-request", "wrong-source", "extra-v2",
                                     "late-baseline", "wrong-baseline-state"])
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
              "project": "/owned", "launchRequestId": 10, "beforeUi": {"requestId": 2, "state": "idle"},
              "after": {"requestId": 30, "state": "idle"},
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
    monkeypatch.setattr(behavior, "replay_fixture", lambda *_, **__: (calls, output, {"token": "original-token"}))
    if mutation == "late-baseline":
        record["beforeUi"] = record["after"]
        calls[30] = exchange(30, behavior.STATE, {}, {"state": "idle"})
    elif mutation == "wrong-baseline-state":
        record["beforeUi"]["state"] = "running"
    if mutation is None:
        row = behavior.ui_exchanges(folder, record)["phases"]["active"]["ui_diff/captured"]
        assert row["status"] == "UNMET_PREREQUISITES"
        assert "requestId" not in row
        assert row["consoleControl"]["status"] == "EMPTY_SNAPSHOT_STORE_OBSERVED"
    else:
        mismatch = "console control admission differs|its provenance differs|foreign or incomplete|did not start idle"
        with pytest.raises(ValueError, match=mismatch):
            behavior.ui_exchanges(folder, record)



RECEIVER_TOOLS = {
    "ui_clipboard_read", "ui_clipboard_write", "ui_hold_modifiers", "ui_release_modifiers",
    "ui_send_keys", "ui_send_keys_focused", "ui_send_keys_batch", "ui_send_system_event",
}


def append_frame(frames, direction, **message):
    frames.append({"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **message})})


class ReceiverPeer:
    response_timeout = 30

    def __init__(self, tools, side, failure):
        self.side = side
        self.failure = failure
        self.running = False
        self.late_replies = []
        self.frames = []
        self.requests = []
        append_frame(self.frames, "sent", id=1, method="initialize", params={
            "protocolVersion": behavior.plans.PROTOCOL, "clientInfo": CLIENT, "capabilities": {"roots": {}},
        })
        append_frame(self.frames, "received", id=1, result={
            "protocolVersion": behavior.plans.PROTOCOL,
            "serverInfo": {"name": behavior.SERVER_IDENTITIES[side], "version": "1.0.0"},
            "capabilities": {"tools": {"listChanged": False}, "resources": {"subscribe": True}},
        })
        append_frame(self.frames, "sent", method="notifications/initialized", params={})
        append_frame(self.frames, "sent", id=2, method="tools/list", params={})
        catalog = set(tools) | {behavior.STATE, "start_debug", "stop_debug", "get_output_tail"}
        append_frame(self.frames, "received", id=2, result={"tools": [{"name": name} for name in sorted(catalog)]})

    async def begin(self, method, params):
        self.requests.append(params)
        ident = len(self.requests) + 2
        append_frame(self.frames, "sent", id=ident, method=method, params=params)
        return ident

    async def response(self, ident):
        request = self.requests[ident - 3]
        tool = request["name"]
        if tool == "stop_debug" and self.failure in {"reused-pid-stop-failed", "stop-failed"}:
            body = {"data": {"success": False}}
        elif tool in ("start_debug", "stop_debug"):
            self.running = tool == "start_debug"
            if self.running:
                self.token = request["arguments"]["env"][behavior.ENTRY_RECEIPT]
            body = {"data": {"success": True}}
        elif tool == behavior.STATE:
            body = {"state": "running" if self.running else "idle"}
            if self.running:
                body["data"] = {"state": "running", "debuggeePid": 812, "debuggeeAlive": True}
        elif tool == "get_output_tail":
            body = {"data": {"output": "NATIVE_PAUSE_READY\n" + behavior.FACTS_PREFIX + json.dumps({
                "pid": 812, "generation": self.token,
            })}}
        elif not self.running:
            body = {"error": behavior.ui_profiles.IDLE_ERROR, "state": "idle"}
        elif self.failure == "interrupted-wire" and tool == "ui_get_window_tree":
            raise TimeoutError("receiver reply interrupted")
        elif self.failure == "wrong-pid" and tool == "ui_get_window_tree":
            body = {"error": "Cannot connect to process 813: No module named 'pywinauto'", "state": "running"}
        elif self.failure == "point-effect" and tool == "ui_click_at":
            body = {"data": {"clicked": True}, "state": "running"}
        elif self.failure == "effect" and tool == "ui_clipboard_write":
            body = {"data": {"success": True, "length": 9}, "state": "running"}
        else:
            body = {"state": "running"}
            if self.side == "reference":
                body["error"] = "Cannot connect to process 812: No module named 'pywinauto'"
            else:
                body.update(code=behavior.ui_profiles.DESKTOP_UNAVAILABLE_CODE,
                            error=behavior.ui_profiles.DESKTOP_UNAVAILABLE_ERROR)
        content = [{"type": "text", "text": json.dumps(body)}]
        if self.failure == "ambiguous" and self.running and tool == "ui_clipboard_write":
            content.append({"type": "text", "text": '{"success":true}'})
        result = {"content": content, "isError": False}
        append_frame(self.frames, "received", id=ident, result=result)
        return {"id": ident, "result": result}

    async def call_raw(self, name, args):
        params = {"name": name, "arguments": args}
        ident = await self.begin("tools/call", params)
        return {"request": {"id": ident, "method": "tools/call", "params": params},
                "response": await self.response(ident)}


@pytest.mark.parametrize(("side", "failure"), [
    ("reference", None), ("candidate", None), ("reference", "wrong-pid"),
    ("candidate", "effect"), ("candidate", "ambiguous"),
    ("candidate", "cross-job"), ("candidate", "stale-source"), ("candidate", "post-halt-call"),
    ("candidate", "late-reply"), ("reference", "point-effect"), ("candidate", "changed-point"),
    ("candidate", "swapped-job-scope"), ("candidate", "wrong-final-state"),
    ("candidate", "foreign-operation"), ("candidate", "reused-pid"), ("candidate", "qualification"),
    ("candidate", "foreign-method"), ("candidate", "catalog-after-ui"), ("candidate", "initialize-payload"),
    ("candidate", "initialize-identity"), ("candidate", "initialize-capabilities"),
    ("candidate", "wrong-poll-arguments"), ("candidate", "wrong-poll-order"), ("candidate", "bad-poll-reply"),
    ("candidate", "reused-pid-stop-failed"), ("candidate", "stop-failed"), ("candidate", "interrupted-wire"),
])
def test_headless_receiver_sends_and_replays_only_same_target_negatives(tmp_path, monkeypatch, side, failure):
    project = tmp_path / "project"
    project.mkdir()
    folder = tmp_path / behavior.UI / side
    folder.mkdir(parents=True)
    ui = behavior.ui_profiles
    shapes = ui.build_profiles(project / behavior.UI_FILE)
    profiles = tuple(p for p in shapes if (
        ui.identity(p) in ("ui_get_window_tree/bounded", "ui_click_at/owned-point", "ui_drag/owned-points",
                           "ui_drag/paced-points", "ui_get_window_tree/default")
        or p.tool in RECEIVER_TOOLS and ui.requires_input_receiver(p) and not ui.headless_receiver_probe(p)))
    monkeypatch.setattr(ui, "build_profiles", lambda _: profiles)
    live_process = object()
    monkeypatch.setattr(behavior.Owned, "live", lambda identity: live_process if identity == (812, 20) else None)
    inputs = {"platform": "linux-x64", "packageMembers": {}, "wheelSha256": behavior.DIGEST,
              "jobId": 301, "observer": {"platform": "linux-x64", "card": "NCD-047", "runId": 601}}
    observer = {"role": "server", "pid": 810, "create_time": 10}
    target = {"role": "debuggee", "pid": 812, "create_time": 20}
    record = {"uiCaptureVersion": behavior.HEADLESS_VERSION, "side": side, "cwd": str(tmp_path),
              "project": str(project), "installedProcess": {**observer, "parentPid": 809, "cwd": str(tmp_path)},
              "observerPid": 809, "targetPath": "/usr/bin", "cleanup": {"observed": [observer, target]},
              "advertisedUiTools": sorted({p.tool for p in profiles})}
    job_scope = ("candidate-install", "candidate-ui-refusals")
    if failure == "qualification":
        job_scope, failure = ("candidate-behavior", "candidate-assembled"), None
    record["headlessReceiver"] = behavior.receiver_binding(inputs, record, *job_scope)
    behavior.install.save(tmp_path / "inputs.json", inputs)
    peer = ReceiverPeer(record["advertisedUiTools"], side, "effect" if failure == "post-halt-call" else failure)

    async def active_fixture(peer, owned, program, project, evidence, token, record):
        await behavior.application_call(peer, behavior.STATE, {})
        await behavior.application_call(peer, "get_output_tail", {"lines": 30})
        state_id, _, _ = await behavior.application_call(peer, behavior.STATE, {})
        output_id, _, _ = await behavior.application_call(peer, "get_output_tail", {"lines": 30})
        receipt = f"ncd-entry-{token}.json"
        behavior.install.save(evidence / receipt, {"token": token, "pid": 812, "writerStartUnixTicks": 200_000_000,
                                                    "utcUnixMs": record["launchEpochMs"]})
        record["target"] = {**target, "program": str(program), "receipt": receipt,
                            "stateRequestId": state_id, "outputRequestId": output_id}
        if failure == "foreign-operation":
            await peer.call_raw("attach_debug", {"pid": 813})
        if failure in {"reused-pid", "reused-pid-stop-failed"}:
            record["target"]["create_time"] += 1

    monkeypatch.setattr(behavior, "active_fixture", active_fixture)
    observation = behavior.observe_fixture(peer, None, project, folder, record, tmp_path / "fixture.dll", "/usr/bin", behavior.UI)
    if failure in {"reused-pid", "reused-pid-stop-failed", "stop-failed"}:
        primary = "fixture stop refused" if failure == "stop-failed" else "disappeared before action"
        with pytest.raises(ValueError, match=primary) as caught:
            asyncio.run(observation)
        if failure != "stop-failed":
            assert peer.requests[-2:] == [{"name": "get_output_tail", "arguments": {"lines": 30}},
                                          {"name": "stop_debug", "arguments": {}}]
        if failure == "reused-pid-stop-failed":
            assert any("fixture stop refused" in note for note in caught.value.__notes__)
        return
    if failure == "interrupted-wire":
        with pytest.raises(TimeoutError, match="receiver reply interrupted"):
            asyncio.run(observation)
        assert peer.requests[-1]["name"] == "ui_get_window_tree"
        return
    asyncio.run(observation)
    if failure == "swapped-job-scope":
        record["headlessReceiver"].update(job="candidate-behavior", scope="candidate-assembled")
    elif failure == "wrong-final-state":
        record["after"]["state"] = "running"
    elif failure == "cross-job":
        record["headlessReceiver"]["observer"] = inputs["observer"] | {"runId": 599}
    elif failure == "changed-point":
        record["uiCalls"]["active"]["ui_drag/paced-points"]["arguments"]["to_x"] = 12
    elif failure == "stale-source":
        row = record["uiCalls"]["active"]["ui_clipboard_read/default"]
        row["sources"] = [record["uiCalls"]["idle"]["ui_get_window_tree/bounded"]["requestId"]]
    elif failure == "post-halt-call":
        asyncio.run(peer.call_raw("stop_debug", {}))
    if failure == "late-reply":
        source = record["uiCalls"]["active"]["ui_get_window_tree/bounded"]["requestId"]
        duplicate, = (frame for frame in peer.frames if frame["direction"] == "received"
                      and json.loads(frame["text"]).get("id") == source)
        peer.frames.insert(peer.frames.index(duplicate) + 1, duplicate)
    if failure in {"foreign-method", "catalog-after-ui"}:
        method = "resources/list" if failure == "foreign-method" else "tools/list"
        ident = len(peer.requests) + 3
        trailing = []
        if failure == "foreign-method":
            trailing = peer.frames[-2:]
            del peer.frames[-2:]
            ident -= 1
            for frame in trailing:
                frame["text"] = json.dumps(json.loads(frame["text"]) | {"id": ident + 1})
            last, = (row for row in record["uiCalls"]["afterStop"].values() if row.get("requestId") == ident)
            last["requestId"] += 1
        append_frame(peer.frames, "sent", id=ident, method=method, params={})
        result = {"tools": []} if method == "tools/list" else {"resources": []}
        append_frame(peer.frames, "received", id=ident, result=result)
        peer.frames.extend(trailing)
    elif failure == "initialize-payload":
        peer.frames[0]["text"] = peer.frames[0]["text"].replace(behavior.plans.PROTOCOL, "2024-11-05")
    elif failure in {"initialize-identity", "initialize-capabilities"}:
        message = json.loads(peer.frames[1]["text"])
        if failure == "initialize-identity":
            message["result"]["serverInfo"] = {"name": "another-server", "version": "1"}
        else:
            message["result"]["capabilities"] = {}
        peer.frames[1]["text"] = json.dumps(message)
    elif failure in {"wrong-poll-arguments", "wrong-poll-order", "bad-poll-reply"}:
        ident = record["launchRequestId"] + 2
        direction = "received" if failure == "bad-poll-reply" else "sent"
        frame, = (frame for frame in peer.frames if frame["direction"] == direction
                  and json.loads(frame["text"]).get("id") == ident)
        message = json.loads(frame["text"])
        if failure == "bad-poll-reply":
            del message["result"]
            message["error"] = {"code": -32603, "message": "output unavailable"}
        elif failure == "wrong-poll-order":
            message["params"] = {"name": behavior.STATE, "arguments": {}}
        else:
            message["params"]["arguments"]["lines"] = 1
        frame["text"] = json.dumps(message)
    behavior.install.save(folder / "frames.json", peer.frames)
    if failure in {"cross-job", "stale-source", "post-halt-call", "late-reply", "changed-point",
                   "swapped-job-scope", "wrong-final-state", "foreign-operation", "foreign-method", "catalog-after-ui",
                   "initialize-payload", "initialize-identity", "initialize-capabilities",
                   "wrong-poll-arguments", "wrong-poll-order", "bad-poll-reply"}:
        with pytest.raises(ValueError, match="proof does not identify|provenance differs|followed the recorded receiver halt|"
                                             "late receiver reply|fixture stop not idle|foreign receiver operation|"
                                             "foreign or incomplete|did not return application data|"
                                             "protocol negotiation failed|initialize reply"):
            behavior.ui_exchanges(folder, record, receiver_job_scope=job_scope)
        return
    replayed = behavior.ui_exchanges(folder, record, receiver_job_scope=job_scope)
    rows = replayed["phases"]["active"]
    if failure:
        last, = (r for r in rows.values() if r["status"] == "UNEXPECTED_HEADLESS_RECEIVER_REPLY")
        assert replayed["stoppedAfterRequestId"] == last["requestId"]
        assert "stopRequestId" not in record and "afterStop" not in replayed["phases"]
        expected = {"wrong-pid": "ui_get_window_tree", "point-effect": "ui_click_at"}
        assert peer.requests[-1]["name"] == expected.get(failure, "ui_clipboard_write")
        assert "platformRefusal" not in last
        assert rows["ui_send_system_event/theme-default"]["status"] == "NOT_SENT_AFTER_UNCERTAIN_ACTION"
    else:
        probes = {key: row for key, row in rows.items() if key.split("/")[0] in RECEIVER_TOOLS}
        assert len(probes) == 11
        tree_id = rows["ui_get_window_tree/bounded"]["requestId"]
        for row in probes.values():
            assert row["sources"] == [tree_id] and row["requestId"] > tree_id
            assert row["platformRefusal"] == ("windows-backend" if side == "reference" else "windows-desktop-unavailable")
        edge = -(2 ** 31)
        endpoints = {"from_x": edge, "from_y": edge, "to_x": edge + 1, "to_y": edge + 1}
        for key, args in {
            "ui_click_at/owned-point": {"x": edge, "y": edge},
            "ui_drag/owned-points": endpoints,
            "ui_drag/paced-points": {**endpoints, "speed_ms": 240, "hold_modifiers": ["shift"]},
        }.items():
            point = rows[key]
            assert point["arguments"] == args and point["sources"] == [tree_id]
            assert point["requestId"] > tree_id and "prerequisiteEvidence" not in point
            assert point["platformRefusal"] == (
                "windows-backend" if side == "reference" else "windows-desktop-unavailable"
            )


def test_headless_receiver_never_substitutes_a_hotkey_for_the_literal_payload():
    from dataclasses import replace

    ui = behavior.ui_profiles
    profiles = ui.build_profiles(Path("/owned/open.txt"))
    focused, = (p for p in profiles if p.tool == "ui_send_keys_focused")
    history = ui.ActiveHistory("candidate", 812, headless=True, receiver_refusals=True)
    history.headless_tree_refusal = 33
    assert "arguments" not in history.decision(replace(focused, arguments={"keys": "^%{TAB}"}), {focused.tool})
    assert "arguments" in history.decision(focused, {focused.tool})



@pytest.mark.parametrize("ambient", ["DISPLAY", "WAYLAND_DISPLAY", "FLAUI_BRIDGE_PATH"])
def test_headless_receiver_refuses_even_an_empty_inherited_endpoint(tmp_path, monkeypatch, ambient):
    monkeypatch.setattr(behavior.install, "admit", lambda platform: tmp_path)
    env = {"GITHUB_JOB": "candidate-install", "CANDIDATE_SCOPE": "candidate-ui-refusals",
           "GITHUB_EVENT_NAME": "workflow_dispatch", "CANDIDATE_MODE": "diagnostic", ambient: ""}
    with pytest.raises(ValueError, match="without an inherited desktop or bridge"):
        behavior.receiver_reservation(tmp_path, {"platform": "linux-x64"}, env)

