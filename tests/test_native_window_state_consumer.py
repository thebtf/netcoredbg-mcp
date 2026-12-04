from copy import deepcopy

import pytest

from .native_window_discovery_consumer import ObservationError
from .native_window_state_consumer import TITLES, snapshot, transition
from .test_native_window_focus_consumer import observation


def witness():
    raw = observation()
    for window in raw['focus']['windows']:
        window.update(title=TITLES[window['role']], visualState='Normal', stateChanges=0)
    return snapshot(raw)


@pytest.mark.parametrize(('role', 'wanted'), [('A', 'Maximized'), ('B', 'Minimized'), ('B', 'Normal')])
def test_real_window_must_transition_not_just_return_success(role, wanted):
    before = witness()
    if wanted == 'Normal':
        before['windows'][role]['state'] = 'Minimized'
    after = deepcopy(before)
    after['windows'][role].update(state=wanted, changes=1)
    assert transition(before, after, role, wanted)[role] == wanted
    with pytest.raises(ObservationError, match='did not occur'):
        transition(before, before, role, wanted)


@pytest.mark.parametrize(('field', 'value'), [('changes', 2), ('state', 'Maximized'), ('hwnd', '832'), ('dpi', 144)])
def test_refusal_must_not_change_either_window_or_replace_its_identity(field, value):
    before = witness()
    after = deepcopy(before)
    after['windows']['B'][field] = value
    with pytest.raises(ObservationError):
        transition(before, after)


def test_success_on_both_windows_does_not_count_as_one_owned_transition():
    before = witness()
    after = deepcopy(before)
    for window in after['windows'].values():
        window.update(state='Maximized', changes=1)
    with pytest.raises(ObservationError, match='untouched window'):
        transition(before, after, 'A', 'Maximized')
