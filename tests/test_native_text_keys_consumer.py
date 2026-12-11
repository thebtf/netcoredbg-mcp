import asyncio

import pytest

from .native_scoped_keys_consumer import EDITOR, pair
from .native_text_keys_consumer import (
    EDITOR_LABEL, SCOPE, SHORTCUT_SCOPE, TARGETED, TOOLS, fallback_shortcut_probe, fallback_title_probe, received,
    unchanged_decoy, unicode_pairs,
)
from .native_window_discovery_consumer import ObservationError
from .native_window_read_pair import candidate_reference_frameworks
from .test_native_scoped_keys_consumer import packets
from .test_native_window_fallback_consumer import FakeWire


@pytest.mark.parametrize('actual_ms,precise,expected', [(70, True, True), (62, True, False), (70, False, False)])
def test_current_batch_cadence_uses_fine_receiver_time(actual_ms, precise, expected):
    from .native_text_keys_consumer import check_batch, FOCUSED_TEXT, TARGET_TEXT

    before = dict(hwnd='100', foreground='100', focus=EDITOR, text=TARGET_TEXT, nextText=FOCUSED_TEXT, packets=[])
    events = pair(0x23, 0x4F, True) + unicode_pairs('a') + pair(13, 0x1C) + pair(13, 0x1C, True) + unicode_pairs('b')
    rows = observed(events, focus=EDITOR)
    for index, row in enumerate(rows):
        entry = max(index // 2 - 1, 0)
        row.update(observedMs=1000 + entry * 62, foreground='100')
        if precise:
            row['receivedTicks'] = (1000 + entry * actual_ms) * 10_000
    after = dict(before, text=TARGET_TEXT + 'a\n\nb', packets=rows)
    if expected:
        assert check_batch(before, after, 70) == rows
    else:
        with pytest.raises(ObservationError, match='batch delay|precise keyboard time'):
            check_batch(before, after, 70)


@pytest.mark.asyncio
@pytest.mark.parametrize('reply_ok', [False, True])
async def test_long_batch_preserves_the_original_sample_without_resending(reply_ok):
    from . import native_text_keys_consumer as text

    class BatchWire(FakeWire):
        async def _result(self, method, params):
            delay = params['arguments']['delay_ms']
            if delay != text.LONG_BATCH_DELAY:
                body = {'error': 'The keyboard batch delay exceeds the supported operation timer range.'}
            elif not reply_ok:
                body = {'error': 'delivery uncertain'}
            else:
                body = {'sent': True, 'count': 3, 'delay_ms': delay, 'method': 'bridge_batch'}
            return {'structuredContent': body}

    wire = BatchWire()
    before = dict(hwnd='100', foreground='100', focus=EDITOR, text='', nextText='', packets=[])
    events = unicode_pairs('a') + pair(13, 0x1C) + unicode_pairs('b')
    rows = observed(events, focus=EDITOR)
    for index, row in enumerate(rows):
        row.update(receivedTicks=index // 2 * 80_000_000, foreground='100')
    after = dict(before, text='a\nb', packets=rows)
    journal = {}
    decoy = {'pid': 42, 'processStartTicks': '123', 'handle': '101', 'keyboard': {'packets': []},
             'events': {'key': 0, 'mouse': 0, 'invoke': 0}}

    async def observe(label, *, fresh):
        assert fresh and label not in journal
        journal[label] = before if label == 'long-batch-refused' else after
        return journal[label]

    async def foreign(_):
        return decoy

    recorder = text.Recorder('wpf', 'candidate', 'primary')
    capture = text.long_batch(wire, observe, foreign, before, decoy, {}, recorder, True)
    if reply_ok:
        await capture
        assert journal['long-batch-complete'] == after
    else:
        with pytest.raises(ObservationError, match='delivery uncertain'):
            await capture
        assert journal == {'long-batch-refused': before, 'long-batch-unconfirmed': after}
        assert not recorder.rows
    assert [request['params']['arguments']['delay_ms'] for request in wire.requests] == [2147483647, 8000]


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


@pytest.mark.parametrize('profiles, framework, tools', [
    (('primary',), 'wpf', (TARGETED,)),
    (('primary', 'fallback'), 'wpf', (TARGETED,)),
    (('fallback',), 'avalonia', (TARGETED,)),
    (('fallback',), 'wpf', TOOLS),
])
def test_shortcut_scope_refuses_other_profiles_frameworks_or_tools(profiles, framework, tools):
    assert candidate_reference_frameworks('NCD-032', (TARGETED,), ('fallback',), ('wpf',), SHORTCUT_SCOPE, None) == ()
    with pytest.raises(ValueError, match='only the installed WPF fallback targeted tool'):
        candidate_reference_frameworks('NCD-032', tools, profiles, (framework,), SHORTCUT_SCOPE, None)


@pytest.mark.parametrize('result', ['delivered', 'folded-case', 'replayed'])
def test_shortcut_witness_rejects_the_old_command_or_a_replay(result):
    before = dict(hwnd='100', foreground='100', focus=EDITOR, text='', nextText='', shortcutCommands=[0, 0], packets=[])
    shifted = [(0x11, 0x1D, False, True), (0x10, 0x2A, False, True),
               *pair(0x53, 0x1F), (0x10, 0x2A, False, False), (0x11, 0x1D, False, False)]
    plain = [(0x11, 0x1D, False, True), *pair(0x53, 0x1F), (0x11, 0x1D, False, False)]

    class ShortcutWire(FakeWire):
        async def _result(self, method, params):
            assert (method, params['name']) == ('tools/call', TARGETED)
            return self._ok({'sent': params['arguments']['keys'], 'method': 'element_search'})

    shifted_state = dict(before, shortcutCommands=[0, 1], packets=observed(shifted, focus=EDITOR))
    both = dict(shifted_state, shortcutCommands=[1, 1], packets=observed(shifted + plain, focus=EDITOR))
    if result == 'replayed':
        both['packets'] = observed(shifted + plain + plain, focus=EDITOR)
    elif result == 'folded-case':
        shifted_state = dict(before, shortcutCommands=[1, 0], packets=observed(plain, focus=EDITOR))

    async def observe(label, *, fresh):
        assert fresh
        return shifted_state if label == 'shortcut-^S' else both

    wire = ShortcutWire()
    probe = fallback_shortcut_probe(wire, observe, before)
    if result == 'delivered':
        assert asyncio.run(probe)[0] == both
    else:
        with pytest.raises(ObservationError, match='wrong command|wrong packet count'):
            asyncio.run(probe)
    assert [request['params']['arguments']['keys'] for request in wire.requests] == (
        ['^S'] if result == 'folded-case' else ['^S', '^s']
    )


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
