"""An uncaught exception may terminate with different reported codes across host platforms."""

import pytest

from .native_inspection_qualification import exit_code

SUCCESSFUL_OWNER_STOP = {"state": "idle", "data": {"success": True}}


@pytest.mark.parametrize(("side", "state", "code"), [
    ("candidate", "terminated", 0), ("candidate", "terminated", 1),
    ("reference", "running", 0), ("reference", "running", 1),
])
def test_exit_outcome_keeps_the_stock_adapter_code(side, state, code):
    assert exit_code({"state": state, "timed_out": False, "exit_code": code}, SUCCESSFUL_OWNER_STOP, side) == code


@pytest.mark.parametrize(("changes", "stopped"), [
    ({"state": "running"}, SUCCESSFUL_OWNER_STOP),
    ({"timed_out": True}, SUCCESSFUL_OWNER_STOP),
    ({"exit_code": None}, SUCCESSFUL_OWNER_STOP),
    ({"exit_code": False}, SUCCESSFUL_OWNER_STOP),
    ({}, {"state": "idle", "data": {"success": False}}),
])
def test_an_unconfirmed_terminal_outcome_cannot_certify_the_stock_pair(changes, stopped):
    with pytest.raises(ValueError, match="Terminal result differs"):
        exit_code({"state": "terminated", "timed_out": False, "exit_code": 0, **changes}, stopped, "candidate")
