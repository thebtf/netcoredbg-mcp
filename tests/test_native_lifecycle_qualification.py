import json
from pathlib import Path

import pytest

from . import native_lifecycle_qualification as qualification


def frame(request_id, arguments):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": "debuggee_activity",
            "arguments": arguments,
        },
    }


def test_effect_evidence_uses_the_correlated_reply_without_inventing_an_eof_reply():
    first = frame(5, {"window_ms": 1})
    second = frame(6, {"window_ms": 30000})
    reply = {"jsonrpc": "2.0", "id": 6, "result": {"structuredContent": {"windowMs": 30000}}}
    result = qualification.tools_on_wire(
        [
            {"direction": "sent", "text": json.dumps(first)},
            {"direction": "sent", "text": json.dumps(second)},
            {"direction": "received", "text": json.dumps({"jsonrpc": "2.0", "id": 6, "method": "ping"})},
            {"direction": "received", "text": json.dumps(reply)},
        ]
    )["debuggee_activity"]
    assert result == [{"request": first, "response": None}, {"request": second, "response": reply}]


def test_index_round_trips_lifetimes_but_refuses_a_substituted_birth(tmp_path):
    path = tmp_path / "traces" / "lifecycle-cases.json"
    observed = {"records": [{"target": (6147, 1796511897.43)}]}
    qualification.retain_indexed_trace(path, observed, store=True)
    qualification.retain_indexed_trace(path, observed, store=False)
    changed = json.loads(path.read_bytes())
    changed["records"][0]["target"][1] += 1
    path.write_text(json.dumps(changed, separators=(",", ":")) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Trace differs from its authentic raw evidence"):
        qualification.retain_indexed_trace(path, observed, store=False)


def test_profile_cannot_borrow_an_explicit_argument_from_another_peer(tmp_path, monkeypatch):
    monkeypatch.setattr(
        qualification, "TOOL_SCOPES", {"debuggee_activity": ("full", "launch-options")}
    )
    for scope in ("full", "launch-options"):
        for label, _, _ in qualification.SIDES:
            path = tmp_path / Path("scopes", scope, "raw", label, "frames.json")
            path.parent.mkdir(parents=True)
            explicit = (scope == "full" and label == "candidate") or (
                scope == "launch-options" and label == "reference"
            )
            request = frame(5, {"window_ms": 1} if explicit else {})
            response = {
                "jsonrpc": "2.0",
                "id": 5,
                "result": {
                    "structuredContent": {
                        "windowMs": 1 if explicit else 1000,
                    }
                },
            }
            path.write_text(
                json.dumps(
                    [{"direction": "sent", **request}, {"direction": "received", **response}]
                ),
                encoding="utf-8",
            )
    with pytest.raises(
        ValueError, match="No paired explicit call: tool:debuggee_activity/window_ms"
    ):
        qualification.profile_records(tmp_path, "linux-x64")
