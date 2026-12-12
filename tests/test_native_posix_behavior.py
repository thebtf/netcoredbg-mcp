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
    assert result["uiCases"]["ui_get_window_tree/default"]["originals"]["candidate"]["phases"]["idle"]["requestId"] == 9
