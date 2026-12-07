import pytest

from .native_scoped_keys_consumer import pair
from .native_text_keys_consumer import SCOPE, TOOLS, received, unchanged_decoy, unicode_pairs
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks
from .test_native_scoped_keys_consumer import packets


def observed(events, *, focus='editor', hwnd='100'):
    return [dict(packet, focus=focus) for packet in packets(events, hwnd)]


def test_text_keys_hosted_selector_runs_only_the_three_names_in_both_profiles():
    arguments = ('NCD-032', TOOLS, ('primary', 'fallback'), ('wpf',), SCOPE)
    assert candidate_reference_frameworks(*arguments, None) == ()
    with pytest.raises(ValueError, match='all three native sends'):
        candidate_reference_frameworks('NCD-032', ('ui_key_sequence',), ('primary', 'fallback'), ('wpf',), SCOPE, None)
    with pytest.raises(ValueError, match='all three native sends'):
        candidate_reference_frameworks('NCD-032', TOOLS, ('primary',), ('wpf',), SCOPE, None)


@pytest.mark.parametrize('mutation', ['wrong-focused-control', 'unicode-as-physical', 'swapped-enter', 'duplicate'])
def test_oracle_rejects_wrong_recipient_encoding_or_order(mutation):
    expected = unicode_pairs('雪𐍈') + pair(13, 0x1C) + pair(13, 0x1C, True)
    baseline = dict(hwnd='100', packets=observed(pair(0x77, 0x42)))
    new = observed(expected)
    assert received(baseline, dict(packets=baseline['packets'] + new), 'editor', expected) == new
    if mutation == 'wrong-focused-control':
        new[2]['focus'] = 'next'
    elif mutation == 'unicode-as-physical':
        new[0]['vk'] = 0x41
    elif mutation == 'swapped-enter':
        new[-4:] = new[-2:] + new[-4:-2]
    else:
        new += new[-2:]
    with pytest.raises(ObservationError):
        received(baseline, dict(packets=baseline['packets'] + new), 'editor', expected)


def test_oracle_rejects_input_on_the_independent_decoy_even_without_counter_change():
    original = dict(pid=21, processStartTicks=500, handle='200', keyboard={'packets': []},
                    events={'key': 0, 'mouse': 0, 'invoke': 0})
    unchanged_decoy(original, dict(original))
    foreign = dict(original, keyboard={'packets': observed(pair(13, 0x1C), hwnd='200')})
    with pytest.raises(ObservationError, match='independent decoy'):
        unchanged_decoy(original, foreign)
