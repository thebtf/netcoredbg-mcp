import hashlib
import json

import pytest

from . import native_debugger_qualification_race as race
from .test_native_debugger_qualification_controlled import fixture_transcript, reply


def recorded(direction, **message):
    text = json.dumps({"jsonrpc": "2.0", **message}) + "\n"
    raw = text.encode("utf-8")
    return {
        "direction": direction,
        "text": text,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def sent(ident, name, arguments):
    return recorded(
        "sent", id=ident, method="tools/call", params={"name": name, "arguments": arguments}
    )


def received(ident, **body):
    return recorded("received", **reply(ident, **body))


@pytest.fixture
def evidence():
    stale = reply(3, error="Call get_call_stack for the current stopped context first.")
    a = [
        recorded("sent", id=5, method="resources/subscribe", params={"uri": race.STATE}),
        recorded("received", id=5, result={}),
        recorded("received", method="notifications/resources/updated", params={"uri": race.STATE}),
        sent(1, "evaluate_expression", {"expression": "fixture:hold", "frame_id": 1}),
        sent(2, "restart_debug", {"rebuild": False}),
        received(1, error="Evaluation outcome is unknown. Do not retry automatically."),
        received(2, data={"success": True}),
        sent(3, "get_scopes", {"frame_id": 1}),
        recorded("received", **stale),
        sent(4, "stop_debug", {}),
        recorded("sent", method="notifications/cancelled", params={"requestId": 4}),
    ]
    b, b_checks = [], {}
    for index, phase in enumerate(("before", "during", "after")):
        read_id, ping_id = 2 * index + 1, 2 * index + 2
        b.extend(
            [
                recorded("sent", id=read_id, method="resources/read", params={"uri": race.STATE}),
                recorded(
                    "received",
                    id=read_id,
                    result={
                        "contents": [{"uri": race.STATE, "text": '{"state":"idle","threads":[]}'}]
                    },
                ),
                recorded("sent", id=ping_id, method="ping", params={}),
                recorded("received", id=ping_id, result={}),
            ]
        )
        b_checks[phase] = {"state": read_id, "ping": ping_id}
    host = "/scratch/install/NetCoreDbg.Mcp.Stateless"
    report = {
        "endpoint": "/mux/control.sock",
        "owners": {client: {"endpoint": f"/mux/{client}.sock"} for client in "ab"},
        "originalLogs": {
            "control": "/mux/control.sock",
            "daemon": "daemon started, control socket: /mux/control.sock",
            "shims": {
                client: f"step=daemon_spawn status=ok ipc=/mux/{client}.sock" for client in "ab"
            },
        },
        "cleanup": {
            "confirmed": True,
            "receiverEof": {"a": None, "b": None},
            "shims": dict.fromkeys("ab", {"exit_code": 0, "natural": True, "eof": True}),
        },
        "journey": {
            "upstreams": [
                {"pid": pid, "birth": 1000 + pid, "command": [host, "--legacy-compat"]}
                for pid in (1, 2)
            ],
            "old": {"frame": 1, "retired": True},
            "fresh": {"frame": 1, "retired": True},
            "evaluation": {"requestId": 1, "releaseFrameCount": 6, "kind": "uncertain"},
            "subscriptionId": 5,
            "restart": {"requestId": 2},
            "stale": stale,
            "stop": {
                "requestId": 4,
                "releaseFrameCount": 11,
                "stdinClosedBeforeRelease": True,
                "receiverEof": True,
                "replySample": None,
                "kind": "eof-without-reply",
            },
            "b": b_checks,
            "sequences": {"evaluate": 6, "restartDisconnect": 7, "stopDisconnect": 7},
        },
    }
    origin = {"card": "NCD-007", "platform": "linux-x64", "candidateEntry": host}
    return (
        report,
        {"endpoint": report["endpoint"], "clients": {"a": a, "b": b}},
        fixture_transcript(),
        origin,
    )


def test_original_cancellation_and_eof_without_reply_remain_unknown(evidence):
    result = race.replay_originals(*evidence)
    assert result["evaluation"]["kind"] == "uncertain"
    assert result["stop"]["kind"] == "eof-without-reply"


@pytest.mark.parametrize(
    "defect",
    [
        "wrong-cancel",
        "foreign-host",
        "repeat-evaluate",
        "forged-stop",
        "altered-wire",
        "leaked-update",
    ],
)
def test_original_controlled_evidence_rejects_missing_or_changed_effects(evidence, defect):
    report, wires, _, _ = evidence
    a = wires["clients"]["a"]
    if defect == "wrong-cancel":
        a[10] = recorded("sent", method="notifications/cancelled", params={"requestId": 3})
    elif defect == "foreign-host":
        report["journey"]["upstreams"][0]["command"][0] = "/shadow/NetCoreDbg.Mcp.Stateless"
    elif defect == "repeat-evaluate":
        a.append(a[3])
    elif defect == "forged-stop":
        report["journey"]["stop"]["kind"] = "success"
    elif defect == "leaked-update":
        wires["clients"]["b"].append(a[2])
    else:
        a[4]["text"] += " "
    with pytest.raises(ValueError):
        race.replay_originals(*evidence)
