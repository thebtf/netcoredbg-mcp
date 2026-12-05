"""Reject incorrect artificial-byte witnesses without launching an adapter."""

import pytest

from .native_value_memory import AFTER_FULL, AFTER_PARTIAL, BEFORE, encoded, exact_effects


def buffer_records():
    attempts = [(True, BEFORE, AFTER_FULL), (False, AFTER_FULL, AFTER_FULL),
                (False, AFTER_FULL, AFTER_FULL), (True, AFTER_FULL, AFTER_PARTIAL)]
    for sequence, (success, before, after) in enumerate(attempts, start=10):
        yield {"kind": "request", "command": "writeMemory", "sequence": sequence}
        yield {"kind": "synthetic-buffer", "command": "writeMemory", "sequence": sequence,
               "success": success, "before": encoded(before), "after": encoded(after)}


def test_buffer_witness_requires_distinct_original_requests_in_order():
    records = list(buffer_records())
    assert [row["sequence"] for row in exact_effects(records)] == [10, 11, 12, 13]
    records[7]["sequence"] = 12
    with pytest.raises(ValueError, match="distinct original write requests"):
        exact_effects(records)


@pytest.mark.parametrize("witness", [3, 7], ids=["refused", "partial"])
def test_buffer_witness_rejects_an_extra_guard_byte_change(witness):
    records = list(buffer_records())
    records[witness]["after"] = encoded(b"!" + (AFTER_FULL if witness == 3 else AFTER_PARTIAL)[1:])
    with pytest.raises(ValueError, match="outside the two admitted write ranges"):
        exact_effects(records)
