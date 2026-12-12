"""Controls for crediting only correlated, explicit POSIX backend refusals."""

import pytest

from .native_posix_behavior import applicability, correlate


def response(error, *, transport_error=False):
    return {"response": {"result": {"isError": transport_error, "structuredContent": {"error": error}}}}


IDLE = {"reference": response("No debug session is active. Start debugging first."),
        "candidate": response("An owned local launch is required.")}
ACTIVE = {"reference": response("Cannot connect to process 812: No module named 'pywinauto'"),
          "candidate": response("The local discovery helper is unavailable.")}
PIDS = {"reference": 812, "candidate": 813}


def test_platform_reason_requires_owned_active_target_and_distinct_idle_controls():
    assert applicability(IDLE, ACTIVE, IDLE, PIDS)["status"] == "PAIRED_BACKEND_REFUSAL_OBSERVED_ENVIRONMENT"
    stale = dict(PIDS, reference=1812)
    assert applicability(IDLE, ACTIVE, IDLE, stale)["status"] == "UNRESOLVED_REFERENCE_FAILURE"
    assert applicability(ACTIVE, ACTIVE, IDLE, PIDS)["status"] == "UNRESOLVED_REFERENCE_CONTROL"
    swapped = dict(IDLE, candidate=ACTIVE["candidate"])
    assert applicability(swapped, ACTIVE, IDLE, PIDS)["status"] == "CANDIDATE_PLATFORM_REFUSAL_MISMATCH"


@pytest.mark.parametrize("reply", [
    response("No debug session is active. Start debugging first."),
    response("Cannot connect to process 812: dotnet CLI not found"),
    response("Cannot connect to process 812: No module named 'pywinauto'", transport_error=True),
    {"response": {"error": {"code": -32601, "message": "Method not found"}}},
])
def test_other_reference_failures_never_imply_platform_refusal(reply):
    assert applicability(IDLE, dict(ACTIVE, reference=reply), IDLE, PIDS)["status"] == "UNRESOLVED_REFERENCE_FAILURE"


def test_data_from_windowless_fixture_does_not_prove_a_supported_gui_effect():
    output = {"response": {"result": {"structuredContent": {"data": {"windows": [], "count": 0}}}}}
    assert applicability(IDLE, {"reference": output, "candidate": output}, IDLE, PIDS)["status"] == (
        "REFERENCE_RETURNED_DATA_UNVERIFIED_EFFECT"
    )


def test_replay_rejects_a_call_substituted_from_a_different_profile():
    original = {"request": {"id": 4, "params": {"name": "ui_get_window_tree", "arguments": {"max_depth": 1}}},
                **response("The local discovery helper is unavailable.")}
    with pytest.raises(ValueError, match="foreign or incomplete"):
        correlate({4: original}, 4, "ui_get_window_tree", {})
    with pytest.raises(ValueError, match="foreign or incomplete"):
        correlate({4: dict(original, response=None)}, 4, "ui_get_window_tree", {"max_depth": 1})
