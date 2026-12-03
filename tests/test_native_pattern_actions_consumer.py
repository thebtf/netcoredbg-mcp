import pytest

from .native_pattern_actions_consumer import FALLBACK_SELECTION_ERROR, require_effect, require_receiver, selection_refusal
from .native_window_discovery_consumer import ObservationError

BASE = {
    "checked": False,
    "expanded": False,
    "checkedCount": 0,
    "uncheckedCount": 0,
    "expandedCount": 0,
    "collapsedCount": 0, "value": 0, "valueChangedCount": 0, "selected": [], "selectionChangedCount": 0,
}


def test_range_requires_real_effect_and_unchanged_siblings():
    result = {**BASE, "value": 3.5, "valueChangedCount": 1}
    require_receiver(BASE, result, "value", "valueChangedCount", 3.5)
    with pytest.raises(ObservationError):
        require_receiver(BASE, {**result, "selected": [1]}, "value", "valueChangedCount", 3.5)
    with pytest.raises(ObservationError):
        require_receiver(BASE, {**BASE, "value": 3.5}, "value", "valueChangedCount", 3.5)


def test_only_the_recorded_bridge_less_refusal_can_be_observed_without_a_selection():
    assert selection_refusal(True, FALLBACK_SELECTION_ERROR, BASE, BASE) == FALLBACK_SELECTION_ERROR
    assert selection_refusal(False, None, BASE, BASE) is None
    for fallback, error, state in ((False, FALLBACK_SELECTION_ERROR, BASE), (True, "unrelated", BASE),
                                   (True, FALLBACK_SELECTION_ERROR, {**BASE, "selectionChangedCount": 1})):
        with pytest.raises(ObservationError):
            selection_refusal(fallback, error, BASE, state)


def test_select_add_requires_full_membership_not_just_the_requested_index():
    before = {**BASE, "selected": [0], "selectionChangedCount": 1}
    after = {**before, "selected": [0, 2], "selectionChangedCount": 2}
    require_receiver(before, after, "selected", "selectionChangedCount", [0, 2])
    with pytest.raises(ObservationError):
        require_receiver(before, {**after, "selected": [2]}, "selected", "selectionChangedCount", [0, 2])


def test_toggle_must_change_both_the_value_and_the_matching_counter():
    on = {**BASE, "checked": True, "checkedCount": 1}
    require_effect(BASE, on, "ui_toggle")
    require_effect(on, {**on, "checked": False, "uncheckedCount": 1}, "ui_toggle")
    with pytest.raises(ObservationError):
        require_effect(BASE, {**BASE, "checked": True}, "ui_toggle")


def test_no_second_expand_or_collapse_event_for_an_already_matching_state():
    expanded = {**BASE, "expanded": True, "expandedCount": 1}
    collapsed = {**expanded, "expanded": False, "collapsedCount": 1}
    require_effect(BASE, expanded, "ui_expand")
    require_effect(expanded, expanded, "ui_expand")
    require_effect(expanded, collapsed, "ui_collapse")
    require_effect(collapsed, collapsed, "ui_collapse")
    with pytest.raises(ObservationError):
        require_effect(expanded, {**expanded, "expandedCount": 2}, "ui_expand")


def test_a_refused_action_cannot_credit_an_effect_that_was_then_reversed():
    require_effect(BASE, BASE, "ui_expand", refused=True)
    with pytest.raises(ObservationError):
        require_effect(
            BASE, {**BASE, "expandedCount": 1, "collapsedCount": 1}, "ui_expand", refused=True
        )
