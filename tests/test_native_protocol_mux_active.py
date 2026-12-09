import json

import pytest

from . import native_protocol_mux_active as mux_active


def test_idle_receiver_rejects_an_update_delivered_after_its_barrier():
    def frame(direction, **fields):
        return {"direction": direction, "text": json.dumps({"jsonrpc": "2.0", **fields})}

    launch = frame("sent", id=6, method="tools/call", params={"name": "start_debug"})
    launched = frame("received", id=6, result={})
    stop = frame("sent", id=13, method="tools/call", params={"name": "stop_debug"})
    stopped = frame("received", id=13, result={})
    a_updates = [frame("received", method="notifications/resources/updated", params={"uri": uri})
                 for uri in ("debug://state", "debug://threads", "debug://output")]
    wires = {"a": [launch, launched, *a_updates, stop, stopped], "b": [frame("received", id=10, result={})]}
    calls = {"a": {label: {"request": json.loads(request["text"]), "response": json.loads(reply["text"])}
                   for label, request, reply in (("start", launch, launched), ("stop", stop, stopped))}}
    assert mux_active.verify_receivers(wires, calls)["b"] == []

    with pytest.raises(ValueError, match="b received"):
        mux_active.verify_receivers({**wires, "b": [*wires["b"], a_updates[-1]]}, calls)
    with pytest.raises(ValueError, match="did not receive every subscribed live resource update"):
        mux_active.verify_receivers({**wires, "a": [launch, launched, *a_updates[:-1], stop, stopped, a_updates[-1]]}, calls)


@pytest.mark.parametrize("mismatch", ["generation", "pid", "startedUnixMs", "argv"])
def test_live_output_rejects_evidence_from_another_target(tmp_path, mismatch):
    program = str(tmp_path / "one" / "NativePauseApp.dll")
    facts = {"generation": "this-launch", "pid": 123, "startedUnixMs": 1_234_500,
             "argv": [program]}
    identity = {"pid": 123, "createTime": 1234.5}

    def output(record):
        return "NATIVE_PAUSE_READY\nNCD037_FACTS " + json.dumps(record) + "\n"

    assert mux_active.tagged_output(output(facts), "this-launch", identity, program) == facts
    other = {"generation": "other-launch", "pid": 456, "startedUnixMs": 1_236_000,
             "argv": [str(tmp_path / "other" / "NativePauseApp.dll")]}
    with pytest.raises(ValueError, match="owned console"):
        mux_active.tagged_output(output({**facts, mismatch: other[mismatch]}), "this-launch", identity, program)


@pytest.mark.parametrize("program", ("/hosted/run/NativePauseApp.dll", r"D:\hosted\run\NativePauseApp.dll"))
def test_live_output_replays_either_hosted_path_flavor(program):
    facts = {"generation": "owned", "pid": 123, "startedUnixMs": 1_234_500, "argv": [program]}
    identity = {"pid": 123, "createTime": 1234.5}

    def output(path):
        return "NATIVE_PAUSE_READY\nNCD037_FACTS " + json.dumps({**facts, "argv": [path]})

    assert mux_active.tagged_output(output(program), "owned", identity, program) == facts
    with pytest.raises(ValueError, match="owned console"):
        mux_active.tagged_output(output(program.replace("hosted", "foreign")), "owned", identity, program)


@pytest.mark.parametrize("gap", [None, "substituted reply", "wrong reply id", "wrong birth", "new stop", "live residue",
                                "out of order", "duplicate order"])
def test_other_client_stop_replays_both_receivers(gap):
    from . import native_protocol_active as active

    frames = {"a": [], "b": []}
    calls = {"a": {}, "b": {}}
    stopped = {"state": "stopped", "stopReason": "breakpoint", "debuggeePid": 123,
               "currentThreadId": 4, "lastStopAt": 900, "currentFrameId": None}
    idle = {"state": "idle", "threads": []}
    ack = {"structuredContent": {"state": "idle", "data": {"success": True}}}

    def exchange(client, label, method, params, result, stamp):
        wire = frames[client]
        key = len(wire) // 2 + 1
        request = {"jsonrpc": "2.0", "id": key, "method": method, "params": params}
        reply = {"jsonrpc": "2.0", "id": key, "result": result}
        calls[client][label] = {"request": request, "response": reply}
        for offset, (direction, message) in enumerate((("sent", request), ("received", reply))):
            wire.append({"direction": direction, "text": json.dumps(message), "observationOrder": stamp + offset})

    def state(client, label, value, stamp):
        exchange(client, label, "resources/read", {"uri": active.STATE},
                 {"contents": [{"uri": active.STATE, "text": json.dumps(value)}]}, stamp)

    stop = {"name": "stop_debug", "arguments": {}}
    state("a", "before-other-stop", stopped, 10)
    state("b", "a-live-state", idle, 20)
    exchange("b", "other-stop", "tools/call", stop, ack, 30)
    state("b", "after-other-stop-state", idle, 40)
    state("a", "after-other-stop", {**stopped, "lastStopAt": 901} if gap == "new stop" else stopped, 50)
    exchange("a", "stop", "tools/call", stop, ack, 60)
    state("a", "target-gone-9", stopped, 70)
    state("a", "target-gone-10", idle, 80)
    calls = json.loads(json.dumps(calls, sort_keys=True))
    birth = {"pid": 123, "createTime": 1234.5, "error": None}
    proof = {"before": birth, "after": {**birth, "createTime": 1235.5} if gap == "wrong birth" else birth,
             "managedCleanup": [{"pid": 123, "birth": 1234.5, "terminated": gap != "live residue"}],
             "remainingDescendants": []}
    if gap == "substituted reply":
        calls["b"]["other-stop"]["response"] = {**calls["b"]["other-stop"]["response"], "result": {}}
    if gap == "wrong reply id":
        reply = calls["b"]["other-stop"]["response"]
        reply["id"] = 7
        frames["b"][3]["text"] = json.dumps(reply)

    if gap == "out of order":
        frames["b"][2]["observationOrder"] = 50
    if gap == "duplicate order":
        frames["b"][2]["observationOrder"] = 21

    if gap is None:
        assert mux_active.verify_other_stop(frames, calls, birth, proof)["lastStopAt"] == 900
        for wire in frames.values():
            for row in wire:
                row["monotonicNs"] = row.pop("observationOrder") // 30
        with pytest.raises(ValueError, match="observation order"):
            mux_active.verify_other_stop(frames, calls, birth, proof)
        assert mux_active.verify_other_stop(frames, calls, birth, proof, retained_clock=True)["lastStopAt"] == 900
        frames["b"][2]["monotonicNs"] = 100
        with pytest.raises(ValueError, match="observation order"):
            mux_active.verify_other_stop(frames, calls, birth, proof, retained_clock=True)
    else:
        reason = {"substituted reply": "exactly one wire frame", "wrong reply id": "response id",
                  "wrong birth": "PID and birth", "new stop": "selected stop",
                  "live residue": "managed descendants did not all drain",
                  "out of order": "observation order", "duplicate order": "observation order"}[gap]
        with pytest.raises(ValueError, match=reason):
            mux_active.verify_other_stop(frames, calls, birth, proof)
