import pytest

from .native_smoke_actions_pair import (
    CLEANUP_PROFILE_CASE,
    CUE_NAMES,
    CUE_SOURCE,
    CUE_TARGET,
    PROFILE_TEARDOWN,
    check_cleanup_contamination,
    check_cue_effect,
    check_profile_refusal,
    check_wait_refusal,
)


@pytest.mark.parametrize("fault", ["caret_index", "selection", "focus_within", "text"])
def test_editor_state_requires_the_receivers_actual_caret_selection_and_focus(fault):
    from . import native_smoke_actions_pair as actions

    case = next(cell for cell in actions.keyboard_cells() if cell.name == "text-read-state")
    assert isinstance(case.expected, dict)
    value = case.expected["state"]
    end = len(value.encode("utf-16-le")) // 2
    sample = {"keyboard": {"text": value, "focus": actions.EDITOR, "caretIndex": end,
                           "selectionStart": end, "selectionLength": 0}}
    row = {"name": "state", "kind": "ui.text", "value": value, "caret_index": end,
           "selection": {"start": end, "end": end}, "focus_within": True}
    transition = {"probes": {"after": [row]}}
    actions.check_probe_values(case, transition, sample, sample)
    if fault == "text":
        sample["keyboard"]["text"] = "other"
    else:
        row[fault] = {"caret_index": 0, "selection": {"start": 0, "end": end}, "focus_within": False}[fault]
    with pytest.raises(ValueError, match="editor|caret"):
        actions.check_probe_values(case, transition, sample, sample)


def held_observations():
    order = list(CUE_NAMES)
    order.remove(CUE_SOURCE)
    order.insert(order.index(CUE_TARGET) + 1, CUE_SOURCE)
    order = ">".join(order)
    file = f"drag-reorder={CUE_SOURCE}->{CUE_TARGET};selected={CUE_SOURCE};order={order}"
    receipt = (
        f"WpfWorkflow DragReorder sourceIdentity={CUE_SOURCE} targetIdentity={CUE_TARGET} "
        f"edgeScrollDirection=down dropOriginTarget={CUE_TARGET} dropBoundsTarget={CUE_TARGET} "
        f"orderFingerprint={order}"
    )
    action = {
        "result": {
            "dispatch_outcome": "dropped",
            "route_evidence": {"target_identity": CUE_TARGET, "resolved_direction": "down"},
            "drop_ensure_visible_result": {"already_visible": False, "attempts": [{"step": 0}]},
            "selected_payload": {"before": [CUE_SOURCE], "after": [CUE_SOURCE], "preserved": True},
            "cleanup": {"pointer_cleanup": {"left_button_released": True}},
        }
    }
    probes = {
        "before": [{"value": {"visible_rows": [{"identity": CUE_SOURCE}]}}],
        "after": [{}, {"value": receipt}],
    }
    return action, probes, file


def test_held_drag_rejects_success_when_the_real_receiver_did_not_reorder():
    action, probes, file = held_observations()
    with pytest.raises(ValueError, match="fixture did not publish its own drop"):
        check_cue_effect("drag-held-grid-reveal", action, probes, file, "unmodified", [1])


def test_held_drag_can_confirm_exact_original_receiver_and_row_order():
    action, probes, file = held_observations()
    check_cue_effect("drag-held-grid-reveal", action, probes, "unmodified", file, [1])


def test_held_drag_rejects_wrong_drop_origin_even_with_the_right_file_order():
    action, probes, file = held_observations()
    receipt = probes["after"][1]
    receipt["value"] = receipt["value"].replace(
        f"dropOriginTarget={CUE_TARGET}", "dropOriginTarget=neighbor"
    )
    with pytest.raises(ValueError, match="receiver status and persisted file"):
        check_cue_effect("drag-held-grid-reveal", action, probes, "unmodified", file, [1])


def test_profile_cleanup_must_attempt_explicit_and_default_on_the_same_run():
    reason = f"adapter unavailable: {PROFILE_TEARDOWN}"
    failure = {
        "kind": PROFILE_TEARDOWN,
        "reason": reason,
        "result": {
            "status": "BLOCKED",
            "reason": reason,
            "requested": {"adapter": PROFILE_TEARDOWN},
        },
    }
    transition = {
        "id": CLEANUP_PROFILE_CASE,
        "status": "PASS",
        "actions": [{"status": "PASS", "kind": "ui.noop"}],
    }
    result = {
        "run_id": "cleanup-run",
        "status": "FAIL",
        "cases": [
            {"id": CLEANUP_PROFILE_CASE, "status": "PASS", "transitions": [transition]},
        ],
        "cleanup": {
            "status": "FAIL",
            "isolated_profiles_torn_down": 0,
            "attempted": [f"{PROFILE_TEARDOWN}:isolated", f"{PROFILE_TEARDOWN}:auto"],
            "failures": [failure, failure],
        },
    }
    check_profile_refusal(result, "cleanup-run")
    result["cleanup"]["attempted"].reverse()
    with pytest.raises(ValueError, match="reverse order"):
        check_profile_refusal(result, "cleanup-run")


def test_oversized_wait_must_expire_without_completing_an_action():
    result = {
        "run_id": "same",
        "status": "IMPASSE",
        "reason": "elapsed time budget exhausted",
        "action_count": 0,
        "cleanup": {"status": "PASS"},
        "cases": [],
    }
    check_wait_refusal("wait-refuses-ceiling", result, "same", deadline=True)
    result["action_count"] = 1
    with pytest.raises(ValueError, match="expire before completing"):
        check_wait_refusal("wait-refuses-ceiling", result, "same", deadline=True)


def test_cleanup_hold_does_not_count_an_old_run_as_a_new_refusal():
    result = {
        "status": "BLOCKED",
        "contaminated": True,
        "run_created": False,
        "run_id": "old",
        "reason": "runtime smoke cleanup is unconfirmed",
    }
    with pytest.raises(ValueError, match="before allocating a run"):
        check_cleanup_contamination(result, None, {}, "cleanup-profile-teardown-following-noop")
