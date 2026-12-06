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
