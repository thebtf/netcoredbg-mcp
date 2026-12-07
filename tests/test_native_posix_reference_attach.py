import json

import pytest

from .native_posix_reference_attach import ATTACHED, INCONCLUSIVE, REFUSED, decide


def exchange(command, seq, *, arguments=None, error=None):
    request = {"type": "request", "command": command, "seq": seq, "arguments": arguments or {}}
    response = {"type": "response", "command": command, "request_seq": seq, "success": error is None}
    if error is not None:
        response["message"] = error
    return [("-> (C) ", request), ("<- (R) ", response)]


def exchange_mcp(name, request_id, arguments, *, data=None, error=None):
    envelope = {"state": "idle", "data": data} if error is None else {"state": "idle", "error": error}
    return [
        {"direction": "sent", "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
         "params": {"name": name, "arguments": arguments}},
        {"direction": "received", "jsonrpc": "2.0", "id": request_id,
         "result": {"structuredContent": envelope, "isError": False}},
    ]


def sample(sequence, attached, *, pid=42, birth=123000):
    return {"sequence": sequence, "pid": pid, "startedUnixMs": birth, "debuggerAttached": attached}


def evidence(refusal=None, diagnostics=""):
    stock = exchange("initialize", 1) + exchange("attach", 2, arguments={"processId": 42})
    stock += exchange("configurationDone", 3, error=refusal)
    disconnect = exchange("disconnect", 4, arguments={"terminateDebuggee": False})
    if refusal is None:
        disconnect.insert(1, ("<- (E) ", {"type": "event", "event": "terminated"}))
    stock += disconnect
    return {
        "mcpFrames": exchange_mcp("attach_debug", 3, {"process_id": 42}, data={"success": True, "processId": 42},
                                  error=None if refusal is None else f"Configuration failed: {refusal}")
        + exchange_mcp("stop_debug", 4, {}, data={"success": True}),
        "samples": {"before": sample(1, False), "afterAttachReply": [sample(2, refusal is None)],
                    "afterStop": [sample(3, False)]},
        "target": {"pid": 42, "birth": 123.0},
        "adapter": {"pid": 64},
        "adapterGoneBeforeFinalization": True,
        "peerExit": {"forced": False, "code": 0},
        "targetExit": {"forced": False, "code": 0},
        "stockLog": "".join(prefix + json.dumps(row) + "\n" for prefix, row in stock),
        "stockDiagnostics": diagnostics,
    }


def test_passive_detach_requires_real_clr_transition_and_matching_stock_exchange():
    assert decide(evidence())[0] == ATTACHED


@pytest.mark.parametrize("damage", ["no-during", "wrong-birth", "reused-sample", "wrong-target", "wrong-seq",
                                    "no-stock-detach", "stock-detach-failed", "terminating-stop", "late-adapter",
                                    "wrong-mcp-id", "forced-cleanup"])
def test_success_reply_alone_cannot_prove_attach_and_detach(damage):
    row = evidence()
    if damage == "no-during":
        row["samples"]["afterAttachReply"] = [sample(2, False)]
    elif damage == "wrong-birth":
        row["samples"]["afterStop"] = [sample(3, False, birth=124000)]
    elif damage == "reused-sample":
        row["samples"]["afterStop"] = [sample(2, False)]
    elif damage == "wrong-target":
        row["stockLog"] = row["stockLog"].replace('"processId": 42', '"processId": 43')
    elif damage == "wrong-seq":
        row["stockLog"] = row["stockLog"].replace('"request_seq": 3', '"request_seq": 99')
    elif damage == "no-stock-detach":
        row["stockLog"] = row["stockLog"].replace('"event": "terminated"', '"event": "thread"')
    elif damage == "stock-detach-failed":
        row["stockDiagnostics"] = "Process detach failed: 0x80004005"
    elif damage == "wrong-mcp-id":
        row["mcpFrames"][1]["id"] = 999
    elif damage == "terminating-stop":
        row["stockLog"] = row["stockLog"].replace('"terminateDebuggee": false', '"terminateDebuggee": true')
    elif damage == "late-adapter":
        row["adapterGoneBeforeFinalization"] = False
    else:
        row["peerExit"] = {"forced": True, "code": -9}
    assert decide(row)[0] == INCONCLUSIVE


@pytest.mark.parametrize(("message", "diagnostics", "expected"), [
    ("Failed command 'configurationDone' : 0x80004001", "", REFUSED),
    ("Failed command 'configurationDone' : 0x80004001", "task_for_pid: Operation not permitted", INCONCLUSIVE),
    ("Failed command 'configurationDone' : 0x80004005", "", INCONCLUSIVE),
    ("Failed command 'configurationDone' : 0x80070005", "", INCONCLUSIVE),
    ("Command execution timed out.", "", INCONCLUSIVE),
])
def test_only_correlated_non_environmental_refusal_is_conclusive(message, diagnostics, expected):
    row = evidence(message, diagnostics)
    assert decide(row)[0] == expected
    row["mcpFrames"][1]["result"]["structuredContent"]["error"] = "Wrapper refused before the debugger ran"
    assert decide(row)[0] == INCONCLUSIVE
