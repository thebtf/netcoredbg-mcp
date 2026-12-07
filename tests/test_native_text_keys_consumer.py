import asyncio

import pytest

from .native_scoped_keys_consumer import EDITOR, pair
from .native_text_keys_consumer import EDITOR_LABEL, SCOPE, TOOLS, fallback_title_probe, received, unchanged_decoy, unicode_pairs
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks
from .test_native_scoped_keys_consumer import packets
from .test_native_window_fallback_consumer import FakeWire


def observed(events, *, focus='editor', hwnd='100'):
    return [dict(packet, focus=focus) for packet in packets(events, hwnd)]


@pytest.mark.parametrize('profiles', [('primary', 'fallback'), ('fallback',)])
def test_text_keys_hosted_selector_runs_only_the_three_names_in_selected_profiles(profiles):
    arguments = ('NCD-032', TOOLS, profiles, ('wpf',), SCOPE)
    assert candidate_reference_frameworks(*arguments, None) == ()
    with pytest.raises(ValueError, match='all three native sends'):
        candidate_reference_frameworks('NCD-032', ('ui_key_sequence',), ('primary', 'fallback'), ('wpf',), SCOPE, None)
    with pytest.raises(ValueError, match='all three native sends'):
        candidate_reference_frameworks('NCD-032', TOOLS, ('primary',), ('wpf',), SCOPE, None)


@pytest.mark.parametrize('result', ['delivered', 'refused', 'focus-changed'])
def test_fallback_title_probe_preserves_the_refusal_and_never_retries(result):
    before = dict(hwnd='100', foreground='100', focus=EDITOR, text='Café', packets=[])
    expected_packets = observed(pair(0x23, 0x4F, True), focus=EDITOR)
    refusal = 'The requested control is not a verified keyboard recipient in the selected window.'
    snapshots = []

    class TitleWire(FakeWire):
        async def _result(self, method, params):
            assert (method, params['name']) == ('tools/call', 'ui_send_keys')
            if params['arguments']['name'] == EDITOR_LABEL or result == 'refused':
                return self._error(refusal)
            return self._ok({'sent': '{END}', 'method': 'element_search'})

    async def observe(label, complete=lambda _: True, *, fresh=False):
        assert fresh == label.endswith('-refusal')
        snapshots.append(label)
        state = before
        if label == 'fallback-accessible-label-refusal' and result == 'focus-changed':
            state = dict(before, foreground='200')
        elif label == 'fallback-document-title-delivered':
            state = dict(before, packets=expected_packets)
        assert complete(state)
        return state

    wire = TitleWire()
    probe = fallback_title_probe(wire, observe, before)
    if result == 'delivered':
        _, actual_packets, _ = asyncio.run(probe)
        assert actual_packets == expected_packets
        assert snapshots == ['fallback-accessible-label-refusal', 'fallback-document-title-delivered']
    elif result == 'refused':
        with pytest.raises(ObservationError, match='document-title targeting failed'):
            asyncio.run(probe)
        assert snapshots == ['fallback-accessible-label-refusal', 'fallback-document-title-refusal']
    else:
        with pytest.raises(ObservationError, match='did not refuse without effect'):
            asyncio.run(probe)
        assert snapshots == ['fallback-accessible-label-refusal']
    expected_titles = [EDITOR_LABEL] if result == 'focus-changed' else [EDITOR_LABEL, 'Café']
    assert [request['params']['arguments'] for request in wire.requests] == [
        {'control_type': 'Edit', 'keys': '{END}', 'name': title} for title in expected_titles
    ]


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
