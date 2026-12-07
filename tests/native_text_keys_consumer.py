"""Observe only the three installed owned text/keys tools on isolated Windows."""

import asyncio
from functools import partial

from .native_scoped_keys_consumer import EDITOR, pair, suffix, transitions
from .native_window_discovery_consumer import DecoyOracle, Recorder, call, read_observation, require, witness_log

SCOPE = 'owned-text-keys'
TARGETED, FOCUSED, BATCH = TOOLS = ('ui_send_keys', 'ui_send_keys_focused', 'ui_send_keys_batch')
NEXT = 'ScopedKeysNext'


def received(before, after, receiver, expected):
    packets = suffix(before['packets'], after['packets'])
    actual = transitions(packets, before['hwnd'])
    require(len(actual) == len(expected) and all(p['focus'] == receiver for p in packets),
            f'wrong packet count or focused receiver: {packets}')
    require(all((vk, extended, down) == (want_vk, want_extended, want_down) and (want_scan is None or scan == want_scan)
                for (vk, scan, extended, down), (want_vk, want_scan, want_extended, want_down) in zip(actual, expected)),
            f'wrong keyboard transitions: {actual}')
    return packets


def unicode_pairs(text):
    return [(0xE7, None, False, down) for _ in range(len(text.encode('utf-16-le')) // 2) for down in (True, False)]


def unchanged_decoy(before, after):
    require((before['pid'], before['processStartTicks'], before['handle']) ==
            (after['pid'], after['processStartTicks'], after['handle']) and
            before['keyboard']['packets'] == after['keyboard']['packets'] and
            all(before['events'][key] == after['events'][key] for key in ('key', 'mouse', 'invoke')),
            'the independent decoy received input or changed identity')


async def journey(wire, fixture, directory, decoy_directory, framework, side, *, profile='primary'):
    require(framework == 'wpf' and side == 'candidate' and directory != decoy_directory, 'wrong text keys fixture cell')
    primary = profile == 'primary'
    recorder = Recorder(framework, side, profile)
    decoy = DecoyOracle(decoy_directory)
    birth = None
    hwnd = None

    async def observe(label, complete=lambda _: True):
        nonlocal birth, hwnd
        async with asyncio.timeout(8):
            while True:
                row = read_observation(directory)
                if isinstance(row, dict) and isinstance(keys := row.get('keyboard'), dict) and complete(keys):
                    identity = (row['pid'], row['processStartTicks'])
                    if birth is None:
                        birth, hwnd = identity, keys['hwnd']
                    require(identity == birth and keys['hwnd'] == hwnd, 'a different fixture lifetime answered')
                    witness_log(directory, label, row, next_request=wire.next_id)
                    return keys
                await asyncio.sleep(0.025)

    async def foreign(label):
        _, row = await decoy.bracket()
        require(row['pid'] != birth[0] and row['keyboard']['hwnd'] != hwnd, 'decoy is the keyboard receiver')
        witness_log(decoy_directory, label, row, next_request=wire.next_id)
        return row

    start = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                       'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False, 'env': {
                           'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SCOPED_KEYS': '1'}})
    require(not start.error and start.body.get('success') is True, 'the owned text fixture did not start')
    before = await observe('text-before')
    state = await call(wire, 'get_debug_state')
    require(state.body.get('debuggeePid') == birth[0], 'the session did not own the keyboard recipient')
    other = await foreign('text-before')

    selector = {'automation_id': EDITOR} if primary else {'name': 'Owned keyboard editor', 'control_type': 'Edit'}
    text = 'Café'
    typed = await call(wire, TARGETED, {**selector, 'keys': text})
    expected = {'sent': True, 'keys': text, 'method': 'bridge'} if primary else {'sent': text, 'method': 'element_search'}
    require(not typed.error and typed.body == expected, f'targeted reply changed: {typed.envelope}')
    typed_state = await observe('targeted-text', lambda k: k['text'] == text)
    target_packets = received(before, typed_state, EDITOR, unicode_pairs(text))
    require(typed_state['nextText'] == '', 'targeted input reached the next editor')

    focus = await call(wire, 'ui_set_focus', {'automation_id': NEXT})
    require(not focus.error and focus.body.get('focused') is True, f'next editor focus failed: {focus.envelope}')
    focus_state = await observe('focused-before', lambda k: k['focus'] == NEXT)
    require(focus_state['packets'] == typed_state['packets'], 'provider focus inserted input')
    focused_text = '雪𐍈'
    sent = await call(wire, FOCUSED, {'keys': focused_text})
    expected = {'sent': focused_text, 'target': 'focused'}
    if primary:
        expected['method'] = 'bridge'
    require(not sent.error and sent.body == expected, f'focused reply changed: {sent.envelope}')
    focused_state = await observe('focused-text', lambda k: k['nextText'] == focused_text)
    focused_packets = received(focus_state, focused_state, NEXT, unicode_pairs(focused_text))
    require(focused_state['text'] == text, 'focused input reached the previous editor')

    batch_keys = ['{END}a', '', '{ENTER}', '{NUMPADENTER}', 'b']
    batch = await call(wire, BATCH, {'automation_id': EDITOR, 'keys': batch_keys})
    expected = {'sent': True, 'count': 4, 'delay_ms': 50, 'method': 'bridge_batch'} if primary else {
        'sent': True, 'count': 5, 'method': 'pywinauto_sequential'}
    require(not batch.error and batch.body == expected, f'batch reply changed: {batch.envelope}')
    batch_state = await observe('ordered-batch', lambda k: k['text'].replace('\r\n', '\n') == text + 'a\n\nb')
    batch_packets = received(focused_state, batch_state, EDITOR,
                             pair(0x23, 0x4F, True) + unicode_pairs('a') + pair(13, 0x1C) +
                             pair(13, 0x1C, True) + unicode_pairs('b'))
    first_downs = [batch_packets[i]['observedMs'] for i in (2, 4, 6, 8)]
    require(all(b - a >= 45 for a, b in zip(first_downs, first_downs[1:])), 'the default batch delay was not observed')
    require(batch_state['nextText'] == focused_text, 'the batch leaked to the previous focus')

    missing = await call(wire, TARGETED, {'automation_id': 'MissingKeyboardEditor', 'keys': 'wrong'})
    disabled = await call(wire, TARGETED, {'automation_id': 'ScopedKeysDisabled', 'keys': 'wrong'})
    malformed = await call(wire, BATCH, {'automation_id': EDITOR, 'keys': ['wrong', '{NoSuchKey}']})
    require(all(reply.error for reply in (missing, disabled, malformed)), 'a no-effect refusal reported success')
    refused = await observe('before-focus-drift')
    require(refused == batch_state, 'selector or grammar rejection changed the owned fixture')

    drift = await call(wire, BATCH, {'automation_id': EDITOR, 'keys': ['{TAB}', 'wrong', '{F8}']})
    require(drift.error and 'do not automatically retry' in drift.error, f'accepted prefix was lost or replayable: {drift.envelope}')
    moved = await observe('after-focus-drift', lambda k: k['focus'] == NEXT)
    drift_packets = suffix(refused['packets'], moved['packets'])
    require(transitions(drift_packets, hwnd) == pair(9, 0x0F) and drift_packets[0]['focus'] == EDITOR and
            drift_packets[1]['focus'] in (EDITOR, NEXT), 'focus drift sent more than the one owned Tab pair')
    require(moved['text'] == refused['text'] and moved['nextText'] == refused['nextText'], 'a focus-changing prefix leaked text')
    unchanged_decoy(other, await foreign('text-after'))
    require(await observe('text-settled') == moved, 'the interrupted prefix was replayed')

    identity = {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd}
    recorder.record('tool:' + TARGETED, 'signed Unicode at the selected editor, invalid recipients refused',
                    {**identity, 'text': text, 'packets': target_packets}, [typed, missing, disabled])
    recorder.record('tool:' + FOCUSED, 'signed Unicode at the previously focused editor',
                    {**identity, 'text': focused_text, 'packets': focused_packets}, [focus, sent])
    recorder.record('tool:' + BATCH, 'ordered batch and both Enter encodings; focus drift stopped the remaining input',
                    {**identity, 'text': batch_state['text'], 'packets': batch_packets, 'prefix': drift_packets}, [batch, malformed, drift])
    return recorder


if __name__ == '__main__':
    from .native_window_read_pair import run

    run('NCD-032', TOOLS, journey, fallback=partial(journey, profile='fallback'), profiles=('primary', 'fallback'),
        candidate_slice=SCOPE, scope=SCOPE)
