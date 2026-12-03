import pytest

from .native_pattern_actions_consumer import require_effect
from .native_window_discovery_consumer import ObservationError

BASE = {
    "checked": False,
    "expanded": False,
    "checkedCount": 0,
    "uncheckedCount": 0,
    "expandedCount": 0,
    "collapsedCount": 0,
}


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
