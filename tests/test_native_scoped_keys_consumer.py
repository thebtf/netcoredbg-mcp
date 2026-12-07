import pytest

from .native_scoped_keys_consumer import cancel_prefix, pair, suffix, transitions
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks


def packets(transitions_, hwnd='100'):
    return [dict(vk=vk, scan=scan, extended=extended, down=down, hwnd=hwnd, signature=0x4E434442)
            for vk, scan, extended, down in transitions_]


def test_keypad_and_ordinary_are_distinct_receiver_evidence():
    stored = packets(pair(13, 0x1C, True))
    assert transitions(stored, '100') != pair(13, 0x1C)
    with pytest.raises(ObservationError, match='wrong receiving HWND'):
        transitions(stored, '200')
    with pytest.raises(ObservationError, match='history changed'):
        suffix(stored, packets(pair(13, 0x1C)))


@pytest.mark.parametrize('failure', ['duplicated', 'no release', 'wrong release order', 'all keys'])
def test_cancel_oracle_rejects_non_prefix_or_incomplete_cleanup(failure):
    down = [(17, 0x1D, False, True), (16, 0x2A, False, True)]
    up = [(16, 0x2A, False, False), (17, 0x1D, False, False)]
    first, second = pair(0x77, 0x42), pair(0x78, 0x43)
    assert cancel_prefix(packets(down + first + up), '100', first + second) == 1
    wrong = {'duplicated': down + first + first + up, 'no release': down + first,
             'wrong release order': down + first + up[::-1], 'all keys': down + first + second + up}
    with pytest.raises(ObservationError):
        cancel_prefix(packets(wrong[failure]), '100', first + second)


def test_keyboard_scope_has_one_native_primary_wpf_cell():
    parameters = ('NCD-032', ('ui_key_sequence',), ('primary',), ('wpf',), 'scoped-keys')
    assert candidate_reference_frameworks(*parameters, None) == ()
    with pytest.raises(ValueError, match='wrong reference fixture set'):
        candidate_reference_frameworks(*parameters, ('wpf',))
    with pytest.raises(ValueError, match='native primary WPF'):
        candidate_reference_frameworks('NCD-032', ('ui_key_sequence',), ('fallback',), ('wpf',), 'scoped-keys', None)
