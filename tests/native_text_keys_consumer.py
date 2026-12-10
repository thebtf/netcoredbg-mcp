"""Observe only the three installed owned text/keys tools on isolated Windows."""

import asyncio
from functools import partial

from .native_scoped_keys_consumer import EDITOR, pair, suffix, transitions
from .native_window_discovery_consumer import DecoyOracle, Oracle, Recorder, call, read_observation, require, witness_log

SCOPE = 'owned-text-keys'
LONG_BATCH_SCOPE = 'owned-text-long-batch'
SHORTCUT_SCOPE = 'fallback-text-shortcut'
TARGETED, FOCUSED, BATCH = TOOLS = ('ui_send_keys', 'ui_send_keys_focused', 'ui_send_keys_batch')
NEXT = 'ScopedKeysNext'
EDITOR_LABEL = 'Owned keyboard editor'


class KeyboardSnapshotOracle(Oracle):
    commands = ('snapshot-sample', 'keyboard-sibling-foreground')


TARGET_TEXT = 'Café'
FOCUSED_TEXT = '雪𐍈'
BATCH_KEYS = ('{END}a', '', '{ENTER}', '{NUMPADENTER}', 'b')


def targeted_selector(primary, qualification):
    selector = {'automation_id': EDITOR} if primary else {'automation_id': EDITOR, 'control_type': 'Edit'}
    if qualification:
        selector.update(root_id='ScopedRoot', xpath=f"//*[@AutomationId='{EDITOR}']")
        if primary:
            del selector['automation_id']
            selector.update(name=EDITOR_LABEL, control_type='Edit')
    return selector


def batch_arguments(primary, qualification):
    args = {'automation_id': EDITOR, 'keys': list(BATCH_KEYS)}
    if qualification and not primary:
        args['delay_ms'] = 70
    return args


def check_fallback_editor(reply):
    require(not reply.error and (reply.body.get('automationId'), reply.body.get('name'), reply.body.get('controlType'))
            == (EDITOR, EDITOR_LABEL, 'Edit'), f'wrong fallback editor identity: {reply.envelope}')


def check_refusal(reply, before, after, *, error=None):
    require(reply.error and (error is None or reply.error == error) and before == after,
            f'{reply.name}: keyboard request did not refuse without effect')


def check_targeted(reply, before, after, primary):
    expected = {'sent': True, 'keys': TARGET_TEXT, 'method': 'bridge'} if primary else {
        'sent': TARGET_TEXT, 'method': 'element_search'}
    require(not reply.error and reply.body == expected, f'targeted reply changed: {reply.envelope}')
    packets = received(before, after, EDITOR, unicode_pairs(TARGET_TEXT))
    require(after['text'] == TARGET_TEXT and after['nextText'] == '' and after['foreground'] == before['hwnd'],
            'targeted input changed the foreground, missed the editor text or reached the next editor')
    return packets


def fallback_document_title(before):
    title = before['text']
    require(bool(title) and title != EDITOR_LABEL, 'the document title does not distinguish the selectors')
    return title


def check_fallback_end_reply(reply):
    require(not reply.error and reply.body == {'sent': '{END}', 'method': 'element_search'},
            f'document-title targeting failed: {reply.envelope}')


def check_fallback_end(before, after):
    packets = received(before, after, EDITOR, pair(0x23, 0x4F, True))
    require(after == dict(before, packets=after['packets']), 'document-title End changed the keyboard receiver state')
    return packets


def check_focus(reply, before, after):
    require(not reply.error and reply.body.get('focused') is True and after['focus'] == NEXT and
            after['packets'] == before['packets'] and all(after[key] == before[key] for key in ('text', 'nextText')),
            'provider did not set focus without input')


def check_focused(reply, before, after, primary):
    expected = {'sent': FOCUSED_TEXT, 'target': 'focused'}
    if primary:
        expected['method'] = 'bridge'
    require(not reply.error and reply.body == expected, f'focused reply changed: {reply.envelope}')
    packets = received(before, after, NEXT, unicode_pairs(FOCUSED_TEXT))
    require(after['text'] == TARGET_TEXT and after['nextText'] == FOCUSED_TEXT, 'focused input missed the intended text receiver')
    return packets


def check_batch_topology(before):
    sibling = before.get('sibling')
    topology = sibling.get('topology') if isinstance(sibling, dict) else None
    require(isinstance(topology, dict) and 'error' not in topology and
            all(topology.get(key) is True for key in ('nestedInPrimaryUia', 'separateNativeRoots', 'sameProcess')) and
            all(type(topology.get(key)) is int and topology[key] == count
                for key, count in (('duplicateEditors', 2), ('siblingEditors', 1))),
            'primary pre-batch sample did not prove same-ID editors across separate native roots')


def check_batch_reply(reply, primary):
    expected = {'sent': True, 'count': 4, 'delay_ms': 50, 'method': 'bridge_batch'} if primary else {
        'sent': True, 'count': 5, 'method': 'pywinauto_sequential'}
    require(not reply.error and reply.body == expected, f'batch reply changed: {reply.envelope}')


def batch_gaps_ms(packets, starts, *, fresh_timing=False):
    selected = [packets[index] for index in starts]
    precise = fresh_timing or any('receivedTicks' in row for row in selected)
    field = 'receivedTicks' if precise else 'observedMs'
    times = [row.get(field) for row in selected]
    require(all(type(value) is int and value >= 0 for value in times), 'missing precise keyboard time' if precise else
            'missing archived keyboard time')
    gaps = [right - left for left, right in zip(times, times[1:])]
    return [gap / 10_000 for gap in gaps] if precise else gaps


def check_batch(before, after, delay, *, fresh_timing=False):
    packets = received(before, after, EDITOR, pair(0x23, 0x4F, True) + unicode_pairs('a') + pair(13, 0x1C) +
                       pair(13, 0x1C, True) + unicode_pairs('b'))
    gaps = batch_gaps_ms(packets, (2, 4, 6, 8), fresh_timing=fresh_timing)
    require(all(gap >= delay - 5 for gap in gaps), f'batch delay was not observed: {gaps}')
    require(after['text'].replace('\r\n', '\n') == TARGET_TEXT + 'a\n\nb' and after['nextText'] == FOCUSED_TEXT,
            'the batch changed text order or leaked to the previous focus')
    return packets


def check_drift(reply, before, after):
    require(reply.error and 'do not automatically retry' in reply.error, f'accepted prefix was lost or replayable: {reply.envelope}')
    packets = suffix(before['packets'], after['packets'])
    require(transitions(packets, before['hwnd']) == pair(9, 0x0F) and packets[0]['focus'] == EDITOR and
            packets[1]['focus'] in (EDITOR, NEXT) and after['focus'] == NEXT,
            'focus drift sent more than the one owned Tab pair')
    require(after['text'] == before['text'] and after['nextText'] == before['nextText'], 'a focus-changing prefix leaked text')
    return packets


async def fallback_title_probe(wire, observe, before):
    selector = {'control_type': 'Edit', 'keys': '{END}'}
    refused = await call(wire, TARGETED, {**selector, 'name': EDITOR_LABEL})
    after_refusal = await observe('fallback-accessible-label-refusal', fresh=True)
    check_refusal(refused, before, after_refusal,
                  error='The requested control is not a verified keyboard recipient in the selected window.')
    title = fallback_document_title(before)
    sent = await call(wire, TARGETED, {**selector, 'name': title})
    if sent.error:
        await observe('fallback-document-title-refusal', fresh=True)
    check_fallback_end_reply(sent)
    after = await observe('fallback-document-title-delivered', lambda k: len(k['packets']) >= len(before['packets']) + 2)
    packets = check_fallback_end(before, after)
    return after, packets, [refused, sent]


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


LONG_BATCH_ARGS = {'automation_id': EDITOR, 'keys': ['a', '{ENTER}', 'b']}
LONG_BATCH_DELAY = 8000


def check_long_refusal(reply, before, after):
    check_refusal(reply, before, after, error='The keyboard batch delay exceeds the supported operation timer range.')


def check_long_batch(reply, before, after, primary, *, fresh_timing=False):
    delay = LONG_BATCH_DELAY
    expected = {'sent': True, 'count': 3, 'delay_ms': delay, 'method': 'bridge_batch'} if primary else {
        'sent': True, 'count': 3, 'method': 'pywinauto_sequential'
    }
    require(not reply.error and reply.body == expected, f'long batch reply changed: {reply.envelope}')
    packets = received(before, after, EDITOR, unicode_pairs('a') + pair(13, 0x1C) + unicode_pairs('b'))
    require(after['text'].replace('\r\n', '\n') == 'a\nb' and after['nextText'] == before['nextText'],
            'the long batch did not deliver all three entries to one editor')
    gaps = batch_gaps_ms(packets, (0, 2, 4), fresh_timing=fresh_timing)
    require(all(gap >= delay - 50 for gap in gaps) and sum(gaps) > 15000,
            f'long batch did not cross both former deadlines at the requested cadence: {gaps}')
    return packets, gaps


async def long_batch(wire, observe, foreign, before, other, identity, recorder, primary):
    refused = await call(wire, BATCH, {**LONG_BATCH_ARGS, 'delay_ms': 2147483647})
    check_long_refusal(refused, before, await observe('long-batch-refused', fresh=True))
    batch = await call(wire, BATCH, {**LONG_BATCH_ARGS, 'delay_ms': LONG_BATCH_DELAY})
    after = await observe('long-batch-complete', fresh=True)
    packets, gaps = check_long_batch(batch, before, after, primary, fresh_timing=True)
    unchanged_decoy(other, await foreign('long-batch-after'))
    require(await observe('long-batch-settled', fresh=True) == after, 'the completed batch was replayed')
    recorder.record('tool:' + BATCH, 'one long batch delivered three signed pairs past both former deadlines',
                    {**identity, 'text': after['text'], 'packets': packets, 'entryGapsMs': gaps}, [refused, batch])
    return recorder


def shortcut_arguments(keys):
    return {'automation_id': EDITOR, 'control_type': 'Edit', 'keys': keys}


def check_fallback_shortcut(reply, before, after):
    keys = reply.arguments['keys']
    ctrl, shift, key = pair(0x11, 0x1D), pair(0x10, 0x2A), pair(0x53, None)
    if keys == '^S':
        expected = ctrl[:1] + shift[:1] + key + shift[1:] + ctrl[1:]
        counts = ([0, 0], [0, 1])
    else:
        require(keys == '^s', f'unexpected fallback shortcut {keys}')
        expected = ctrl[:1] + key + ctrl[1:]
        counts = ([0, 1], [1, 1])
    require(not reply.error and reply.body == {'sent': keys, 'method': 'element_search'},
            f'fallback shortcut {keys} failed: {reply.envelope}')
    require((before['shortcutCommands'], after['shortcutCommands']) == counts and
            after['foreground'] == before['hwnd'] and after['focus'] == EDITOR and
            all(after[field] == before[field] for field in ('text', 'nextText')),
            f'fallback shortcut {keys} invoked the wrong command or changed the receiver')
    return received(before, after, EDITOR, expected)


async def fallback_shortcut_probe(wire, observe, before):
    calls, deliveries = [], []
    for keys in ('^S', '^s'):
        sent = await call(wire, TARGETED, shortcut_arguments(keys))
        after = await observe('shortcut-' + keys, fresh=True)
        deliveries.append(check_fallback_shortcut(sent, before, after))
        calls.append(sent)
        before = after
    return before, deliveries, calls


async def journey(wire, fixture, directory, decoy_directory, framework, side, *, profile='primary', long_only=False,
                  shortcut_only=False, qualification=None, explicit_batch_delay=False):
    require(framework == 'wpf' and side == 'candidate' and directory != decoy_directory, 'wrong text keys fixture cell')
    primary = profile == 'primary'
    require(not shortcut_only or not primary, 'shortcut proof requires the fallback route')
    recorder = Recorder(framework, side, profile)
    decoy = DecoyOracle(decoy_directory)
    snapshot = KeyboardSnapshotOracle(directory)
    birth = None
    hwnd = None

    async def observe(label, complete=lambda _: True, *, fresh=False, action='snapshot-sample'):
        nonlocal birth, hwnd
        sample = snapshot.send(action) if fresh else None
        async with asyncio.timeout(8):
            while True:
                row = read_observation(directory)
                if isinstance(row, dict) and isinstance(keys := row.get('keyboard'), dict) and complete(keys):
                    if sample is not None and row['seq'] != sample:
                        await asyncio.sleep(0.025)
                        continue
                    if sample is not None:
                        require(row['appliedActions'][-1:] == [action] and
                                all(r['seq'] != sample for r in row['rejections']), 'keyboard snapshot was not acknowledged')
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
                           'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SCOPED_KEYS': '1',
                           **({'NATIVE_DISCOVERY_SHORTCUT_COMMANDS': '1'} if shortcut_only else {}),
                           **({'NATIVE_DISCOVERY_SCOPED_KEYS_SCOPE_LOSS': '1'} if qualification and primary else {})}})
    require(not start.error and start.body.get('success') is True, 'the owned text fixture did not start')
    before = await observe('text-before', lambda row: not (qualification and primary) or
                           (row.get('sibling') or {}).get('topology') is not None)
    state = await call(wire, 'get_debug_state')
    require(state.body.get('debuggeePid') == birth[0], 'the session did not own the keyboard recipient')
    other = await foreign('text-before')
    if not primary:
        before = await observe('fallback-before-exact-id', fresh=True)
        require(before['foreground'] == hwnd, 'the fallback receiver was not already foreground')

    if shortcut_only:
        after, deliveries, calls = await fallback_shortcut_probe(wire, observe, before)
        unchanged_decoy(other, await foreign('shortcut-after'))
        require(await observe('shortcut-settled', fresh=True) == after, 'a shortcut was replayed')
        recorder.record('tool:' + TARGETED, 'uppercase and lowercase invoked distinct fallback commands on the same editor',
                        {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd, 'commands': after['shortcutCommands'],
                         'deliveries': deliveries}, calls)
        return recorder

    if long_only:
        before = await observe('long-batch-before', fresh=True)
        return await long_batch(wire, observe, foreign, before, other,
                                {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd}, recorder, primary)

    selector_calls = []
    selector = targeted_selector(primary, qualification)
    if not primary:
        found = await call(wire, 'ui_find_element', {'automation_id': EDITOR, 'control_type': 'Edit'})
        check_fallback_editor(found)
        selector_calls.append(found)
    if qualification:
        contradict = await call(wire, TARGETED, {**selector, 'xpath': "//*[@AutomationId='ScopedKeysNext']", 'keys': 'wrong'})
        check_refusal(contradict, before, await observe('contradictory-selector', fresh=True))
        selector_calls.append(contradict)
    typed = await call(wire, TARGETED, {**selector, 'keys': TARGET_TEXT})
    if not primary and typed.error:
        await observe('fallback-exact-id-refusal', fresh=True)
        unchanged_decoy(other, await foreign('fallback-exact-id-refusal'))
    typed_state = await observe('targeted-text', lambda k: k['text'] == TARGET_TEXT)
    target_packets = check_targeted(typed, before, typed_state, primary)
    selector_calls.append(typed)
    if not primary:
        typed_state, title_packets, title_calls = await fallback_title_probe(wire, observe, typed_state)
        target_packets += title_packets
        selector_calls += title_calls

    focus = await call(wire, 'ui_set_focus', {'automation_id': NEXT})
    focus_state = await observe('focused-before', lambda k: k['focus'] == NEXT)
    check_focus(focus, typed_state, focus_state)
    sent = await call(wire, FOCUSED, {'keys': FOCUSED_TEXT})
    focused_state = await observe('focused-text', lambda k: k['nextText'] == FOCUSED_TEXT)
    focused_packets = check_focused(sent, focus_state, focused_state, primary)

    if qualification and primary:
        check_batch_topology(focused_state)
    batch_args = batch_arguments(primary, qualification or explicit_batch_delay)
    batch = await call(wire, BATCH, batch_args)
    try:
        check_batch_reply(batch, primary)
    except ValueError:
        await observe('batch-unconfirmed', fresh=True)
        raise
    batch_state = await observe('ordered-batch', lambda k: k['text'].replace('\r\n', '\n') == TARGET_TEXT + 'a\n\nb')
    batch_packets = check_batch(focused_state, batch_state, batch_args.get('delay_ms', 50), fresh_timing=True)

    missing = await call(wire, TARGETED, {'automation_id': 'MissingKeyboardEditor', 'keys': 'wrong'})
    check_refusal(missing, batch_state, await observe('missing-selector-refused', fresh=True))
    disabled = await call(wire, TARGETED, {'automation_id': 'ScopedKeysDisabled', 'keys': 'wrong'})
    check_refusal(disabled, batch_state, await observe('disabled-selector-refused', fresh=True))
    malformed = await call(wire, BATCH, {'automation_id': EDITOR, 'keys': ['wrong', '{NoSuchKey}']})
    refused = await observe('before-focus-drift', fresh=True)
    check_refusal(malformed, batch_state, refused)

    drift = await call(wire, BATCH, {'automation_id': EDITOR, 'keys': ['{TAB}', 'wrong', '{F8}']})
    moved = await observe('after-focus-drift', lambda k: k['focus'] == NEXT)
    drift_packets = check_drift(drift, refused, moved)
    unchanged_decoy(other, await foreign('text-after'))
    require(await observe('text-settled') == moved, 'the interrupted prefix was replayed')

    identity = {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd}
    recorder.record('tool:' + TARGETED, 'signed Unicode at the selected editor, invalid recipients refused',
                    {**identity, 'text': TARGET_TEXT, 'packets': target_packets}, [*selector_calls, missing, disabled])
    recorder.record('tool:' + FOCUSED, 'signed Unicode at the previously focused editor',
                    {**identity, 'text': FOCUSED_TEXT, 'packets': focused_packets}, [focus, sent])
    recorder.record('tool:' + BATCH, 'ordered batch and both Enter encodings; focus drift stopped the remaining input',
                    {**identity, 'text': batch_state['text'], 'packets': batch_packets, 'prefix': drift_packets}, [batch, malformed, drift])
    if qualification:
        await qualification(recorder, observe, foreign, birth, hwnd, moved)
    return recorder


if __name__ == '__main__':
    import os

    from .native_window_read_pair import run

    scope = os.environ['PARITY_MODE']
    long_only = scope == LONG_BATCH_SCOPE
    shortcut_only = scope == SHORTCUT_SCOPE
    tools = (TARGETED,) if shortcut_only else (BATCH,) if long_only else TOOLS
    run('NCD-032', tools, partial(journey, long_only=long_only),
        fallback=partial(journey, profile='fallback', long_only=long_only, shortcut_only=shortcut_only,
                         explicit_batch_delay=scope == SCOPE),
        candidate_slice=scope, scope=scope)
