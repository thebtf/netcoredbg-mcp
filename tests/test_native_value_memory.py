"""Reject incorrect artificial-byte witnesses without launching an adapter."""

import asyncio
import json

import pytest

from . import native_value_memory as memory
from .native_value_memory import (
    AFTER_FULL,
    AFTER_PARTIAL,
    BEFORE,
    encoded,
    exact_effects,
    require_current_after_step,
    require_explicit_evaluation,
)


def test_buffer_uses_the_supplied_adapter_for_both_installs(tmp_path, monkeypatch):
    adapter = tmp_path / "lifecycle" / "ControlledDapAdapter"
    adapter.parent.mkdir()
    adapter.write_bytes(b"prepared controlled adapter")
    work = tmp_path / "memory"
    evidence = tmp_path / "evidence"
    work.mkdir()
    evidence.mkdir()
    entries = {"candidate": tmp_path / "native", "reference": tmp_path / "released"}
    inputs = {"platform": "linux-x64", "host": str(entries["candidate"]),
              "reference": str(entries["reference"]), "buildSdk": str(tmp_path / "dotnet"),
              "project": str(tmp_path / "NativeValueApp.csproj")}
    observations = []

    async def observe(side, entry, configured_adapter, environment, _, output, *__, controlled):
        observations.append((side, entry, configured_adapter, controlled.adapter, output))

    def refuse_publish(*_):
        pytest.fail("The supplied lifecycle adapter must not be replaced")

    monkeypatch.setattr(memory, "observe", observe)
    monkeypatch.setattr(memory, "publish_adapter", refuse_publish)
    monkeypatch.setattr(memory, "private_env", lambda *_: {})
    asyncio.run(memory.capture_buffer(work, inputs, evidence, adapter=adapter))
    assert observations == [(side, entry, adapter, adapter, evidence / side)
                            for side, entry in entries.items()]


def buffer_records():
    attempts = [(True, BEFORE, AFTER_FULL), (False, AFTER_FULL, AFTER_FULL),
                (False, AFTER_FULL, AFTER_FULL), (True, AFTER_FULL, AFTER_PARTIAL)]
    inputs = [("fixture-data-0", 0, "qrs=", False), ("fixture-readonly-0", 0, "eHk=", False),
              ("fixture-data-0", 3, "eHk=", False), ("fixture-data-0", 3, "zN0=", True)]
    fields = ("memoryReference", "offset", "data", "allowPartial")
    for sequence, ((success, before, after), arguments) in enumerate(zip(attempts, inputs, strict=True), start=10):
        yield {"kind": "request", "command": "writeMemory", "sequence": sequence, "arguments": json.dumps(dict(zip(fields, arguments, strict=True)))}
        yield {"kind": "synthetic-buffer", "command": "writeMemory", "sequence": sequence,
               "success": success, "before": encoded(before), "after": encoded(after)}


def test_buffer_witness_requires_distinct_original_requests_in_order():
    records = list(buffer_records())
    assert [row["sequence"] for row in exact_effects(records)] == [10, 11, 12, 13]
    records[7]["sequence"] = 12
    with pytest.raises(ValueError, match="distinct original write requests"):
        exact_effects(records)


def test_two_matching_no_effects_cannot_hide_a_duplicate_refused_request():
    records = list(buffer_records())
    records[4]["arguments"] = records[2]["arguments"]
    with pytest.raises(ValueError, match="Artificial write request token"):
        exact_effects(records)


def test_related_retired_token_must_reach_the_adapter_after_the_stop():
    records = [{"kind": "request", "command": "next", "sequence": 12},
               {"kind": "held-next-ack", "sequence": 12}, {"kind": "event", "event": "stopped"}]
    for i, (offset, count) in enumerate([(0, 1), (-2, 8)]):
        records += [{"kind": "request", "command": "readMemory", "sequence": 13+i,
                     "arguments": json.dumps({"memoryReference": f"fixture-data-{i}", "offset": offset, "count": count})},
                    {"kind": "synthetic-buffer", "command": "readMemory", "sequence": 13+i, "success": bool(i)}]
    require_current_after_step(records)
    records[3]["arguments"] = records[5]["arguments"]
    with pytest.raises(ValueError, match="adapter reads after the stop"):
        require_current_after_step(records)


@pytest.mark.parametrize("defect", ["default-lookup", "early-evaluate", "different-frame", "wrong-stop"])
def test_explicit_evaluation_rejects_an_unrelated_stop_or_frame(defect):
    pause = {"kind": "request", "command": "pause", "sequence": 10, "arguments": '{"threadId":1}'}
    gate = {"kind": "pause-stop-releasing", "sequence": 10}
    stop = {"kind": "wire-event", "rawPayload": '{"event":"stopped","body":{"reason":"pause","threadId":1}}'}
    evaluation = {"kind": "request", "command": "evaluate", "arguments": '{"frameId":2,"expression":"6 * 7"}'}
    resume = {"kind": "request", "command": "continue", "arguments": '{"threadId":1}'}
    lookup = {"kind": "request", "command": "stackTrace"}
    records = [pause, gate, stop, evaluation, resume]
    require_explicit_evaluation(records, 2)
    require_explicit_evaluation([*records[:-1], lookup, resume], 2)
    if defect == "default-lookup":
        records.insert(3, lookup)
    elif defect == "early-evaluate":
        records[2:4] = [evaluation, stop]
    elif defect == "wrong-stop":
        stop["rawPayload"] = '{"event":"stopped","body":{"reason":"breakpoint","threadId":1}}'
    else:
        evaluation["arguments"] = '{"frameId":1,"expression":"6 * 7"}'
    with pytest.raises(ValueError):
        require_explicit_evaluation(records, 2)


@pytest.mark.parametrize("witness", [3, 7], ids=["refused", "partial"])
def test_buffer_witness_rejects_an_extra_guard_byte_change(witness):
    records = list(buffer_records())
    records[witness]["after"] = encoded(b"!" + (AFTER_FULL if witness == 3 else AFTER_PARTIAL)[1:])
    with pytest.raises(ValueError, match="outside the two admitted write ranges"):
        exact_effects(records)
