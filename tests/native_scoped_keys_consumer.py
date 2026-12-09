"""Observe signed, ordered key delivery through the installed standard MCP surface."""

import asyncio
import ctypes
import os

from .native_window_discovery_consumer import (
    TITLES, DecoyOracle, Recorder, call, read_observation, require, switch_facts, witness_log,
)

TOOL = 'ui_key_sequence'
EDITOR = 'ScopedKeysEditor'
MENU = 'ScopedKeysMenu'
CHILD = 'ScopedKeysMenuAction'
SIGNATURE = 0x4E434442
BOUNDARY_SCOPE = 'scoped-keys-boundary'


def suffix(before, after):
    require(after[:len(before)] == before, 'receiver packet history changed')
    return after[len(before):]


def transitions(packets, hwnd):
    require(all(p['signature'] == SIGNATURE and p['hwnd'] == hwnd for p in packets),
            f'unsigned packet or wrong receiving HWND: {packets}')
    return [(p['vk'], p['scan'], p['extended'], p['down']) for p in packets]


def pair(vk, scan, extended=False):
    return [(vk, scan, extended, True), (vk, scan, extended, False)]


def cancel_prefix(packets, hwnd, keys):
    observed = transitions(packets, hwnd)
    require(observed[:2] == [(0x11, 0x1D, False, True), (0x10, 0x2A, False, True)] and
            observed[-2:] == [(0x10, 0x2A, False, False), (0x11, 0x1D, False, False)],
            f'modifiers were not accepted and released in reverse order: {observed}')
    prefix = observed[2:-2]
    require(0 < len(prefix) < len(keys) and prefix == keys[:len(prefix)] and len(prefix) % 2 == 0,
            f'cancelled request did not produce exactly one proper prefix: {observed}')
    return len(prefix) // 2


FOCUS_CHANGED = 'The original window or exact keyboard focus changed before the next key down.'
SCOPED_EDITOR_XPATH = "//*[@AutomationId='ScopedKeysEditor']"
CHILD_SELECTOR = {'automation_id': CHILD, 'control_type': 'MenuItem'}
MENU_SELECTOR = {'automation_id': MENU, 'control_type': 'MenuItem'}
KEYPAD_SELECTOR = {'name': 'Owned keyboard editor', 'root_id': 'ScopedRoot', 'control_type': 'Edit'}
MISSED_SELECTOR = {'name': 'no such keyboard recipient', 'control_type': 'Edit'}
DISABLED_SELECTOR = {'automation_id': 'ScopedKeysDisabled'}
CANCEL_STROKES = ('F8', 'F9', 'F7') * 32
CANCEL_EDGES = (pair(0x77, 0x42) + pair(0x78, 0x43) + pair(0x76, 0x41)) * 32


def arguments(selector, strokes, modifiers=()):
    return {**selector, 'keys': list(strokes), 'modifiers': list(modifiers)}


def check_scoped_reply(reply, status, sent):
    require(not reply.error and reply.body.get('status') == status and
            (reply.body.get('sent_keys') == sent if sent else reply.body.get('sent_count') == 0) and
            reply.body.get('sent_count') == len(sent), f'wrong scoped key reply: {reply.envelope}')


def check_keypad(reply, before, after):
    check_scoped_reply(reply, 'PASS', ['NUMPADENTER'])
    hwnd = before['hwnd']
    packets = suffix(before['packets'], after['packets'])
    require(transitions(packets, hwnd) == pair(0x0D, 0x1C, True) and all(packet['focus'] == EDITOR for packet in packets) and
            after['text'].replace('\r\n', '\n') == before['text'].replace('\r\n', '\n') + '\n' and
            after['nextText'] == before['nextText'] and after['focus'] == EDITOR and after['foreground'] == hwnd,
            'keypad Enter did not reach and edit the original WPF control')


def check_scoped_refusal(reply, before, after, *, disabled=False):
    check_scoped_reply(reply, 'FAIL', [])
    if disabled:
        require(reply.body.get('focused', {}).get('target_focus_verified') is False and
                all(after[key] == before[key] for key in ('packets', 'text', 'nextText')),
                'an unfocusable control did not refuse before input')
    else:
        require(after == before, 'an invalid selector affected the original receiver')


def focus_prefix_edges(stroke):
    if stroke == 'F2':
        return ([(0x11, 0x1D, False, True), (0x10, 0x2A, False, True)] + pair(0x71, 0x3C) +
                [(0x10, 0x2A, False, False), (0x11, 0x1D, False, False)])
    return pair(9, 0x0F)


def check_focus_prefix(reply, before, after, stroke):
    check_scoped_reply(reply, 'FAIL', [stroke])
    require(reply.body.get('release_result') == {'released': True, 'modifiers': [], 'failures': []} and
            reply.body.get('final_held_modifiers') == reply.body.get('unreleased_keys') == [] and
            reply.body.get('reason') == FOCUS_CHANGED, 'focus change did not stop the next requested down')
    expected = focus_prefix_edges(stroke)
    packets = suffix(before['packets'], after['packets'])
    next_editor = 'ScopedKeysNext'
    focuses = [packet['focus'] for packet in packets]
    require(transitions(packets, before['hwnd']) == expected and
            (focuses == [EDITOR] * 4 + [next_editor] * 2 if stroke == 'F2' else
             len(focuses) == 2 and focuses[0] == EDITOR and focuses[1] in (EDITOR, next_editor)) and
            all(packet['foreground'] == before['hwnd'] for packet in packets) and
            after['focus'] == next_editor and after['foreground'] == before['hwnd'] and
            all(after[key] == before[key] for key in ('text', 'nextText')),
            'same-window focus failure did not stop the suffix and release only its modifiers')


def check_physical_clear(physical, keyboard):
    require(physical['pressed'] == [] and physical['foreground'] == int(keyboard['hwnd']) and
            physical['keyboard'] == keyboard, 'original failure or cancellation did not release keys in the original foreground')


def check_menu_closed(reply, before):
    require(not reply.error and reply.body.get('found') is False and not before['submenuOpen'],
            'the closed submenu did not return a clean miss for its exact child')


def check_menu_enter(reply, before, after):
    check_scoped_reply(reply, 'PASS', ['ENTER'])
    packets = suffix(before['packets'], after['packets'])
    require(len(packets) == 2 and packets[0]['hwnd'] == before['hwnd'] and packets[0]['focus'] == MENU and
            all(p['signature'] == SIGNATURE and p['vk'] == 0x0D and p['scan'] == 0x1C and not p['extended'] for p in packets) and
            [p['down'] for p in packets] == [True, False] and not before['submenuOpen'] and after['submenuOpen'] and
            after['submenuInvocations'] == before['submenuInvocations'] == 0,
            'submenu lacked the native non-keypad Enter pair or did not open independently')


def check_menu_child(reply):
    require(not reply.error and reply.body.get('found') is True and reply.body.get('automationId') == CHILD and
            reply.body.get('controlType') == 'MenuItem', 'the exact real submenu child was not rediscovered after Enter')


def check_menu_invoke(reply, before, after):
    require(not reply.error and reply.body.get('invoked') is True and
            reply.body.get('automationId') == CHILD and reply.body.get('method') == 'InvokePattern',
            f'the exact submenu child did not accept its separate action: {reply.envelope}')
    require(before['submenuOpen'] and not after['submenuOpen'] and after['submenuInvocations'] == 1 and
            after['packets'] == before['packets'], 'provider invocation was substituted or did not close the submenu once')


def check_cancel(before, commit, released, settled):
    packets = suffix(before['packets'], released['packets'])
    prefix = suffix(before['packets'], commit['packets'])
    require(4 <= len(prefix) <= len(packets) - 2 and prefix == packets[:len(prefix)] and
            all(packet['focus'] == EDITOR for packet in packets), 'cancellation did not bracket the original accepted prefix')
    require(settled == released and settled['submenuInvocations'] == 1 and not settled['submenuOpen'],
            'input replayed after cancellation or the provider action did not remain a single invocation')
    return cancel_prefix(packets, before['hwnd'], CANCEL_EDGES)


async def journey(wire, fixture, directory, decoy_directory, framework, side, *, editor=None):
    require(framework == 'wpf' and side == 'candidate' and directory != decoy_directory, 'wrong keyboard fixture cell')
    recorder = Recorder(framework, side, 'primary')
    decoy = DecoyOracle(decoy_directory)
    calls = []
    birth = None
    hwnd = None

    async def target(label, complete=lambda _: True):
        nonlocal birth, hwnd
        async with asyncio.timeout(8):
            while True:
                row = read_observation(directory)
                if isinstance(row, dict) and isinstance(keyboard := row.get('keyboard'), dict) and complete(keyboard):
                    observed = (row['pid'], row['processStartTicks'])
                    if birth is None:
                        birth, hwnd = observed, keyboard['hwnd']
                    require(observed == birth and keyboard['hwnd'] == hwnd, 'a different target lifetime answered')
                    witness_log(directory, label, row, next_request=wire.next_id)
                    return keyboard
                await asyncio.sleep(0.025)

    async def foreign(label):
        _, row = await decoy.bracket()
        require(row['pid'] != birth[0] and row['keyboard']['hwnd'] != hwnd, 'decoy is not an independent receiver')
        witness_log(decoy_directory, label, row, next_request=wire.next_id)
        return row

    def untouched(first, last):
        require((first['pid'], first['processStartTicks'], first['handle']) ==
                (last['pid'], last['processStartTicks'], last['handle']) and
                not suffix(first['keyboard']['packets'], last['keyboard']['packets']) and
                all(first['events'][key] == last['events'][key] for key in ('key', 'mouse', 'invoke')),
                'the independent receiver saw an unexpected action')

    async def keys(selector, strokes, modifiers=()):
        reply = await call(wire, TOOL, arguments(selector, strokes, modifiers))
        calls.append(reply)
        return reply

    boundary = os.environ['PARITY_MODE'] == BOUNDARY_SCOPE
    if editor is None:
        fixture_env = {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SCOPED_KEYS': '1'}
        if boundary:
            fixture_env['NATIVE_DISCOVERY_SCOPED_KEYS_BOUNDARY'] = '1'
        started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                             'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False,
                             'env': fixture_env})
        require(not started.error and started.body.get('success') is True, 'keyboard receiver did not start')
        before = await target('before', lambda k: not boundary or (k.get('sibling') or {}).get('topology') is not None)
        state = await call(wire, 'get_debug_state')
        require(state.body.get('debuggeePid') == birth[0], 'not the installed session’s owned receiver')
    else:
        recorder, target, foreign, birth, hwnd, before, physical_sample = editor
    other = await foreign('before')
    async_key = ctypes.WinDLL('user32', use_last_error=True).GetAsyncKeyState
    async_key.argtypes, async_key.restype = (ctypes.c_int,), ctypes.c_short
    require(all(async_key(vk) >= 0 for vk in (0x10, 0x11, 0x76, 0x77, 0x78)), 'a checked keyboard key was already held')

    if boundary:
        sibling = before['sibling']
        topology = sibling['topology']
        boundary_facts = {key: value for key, value in topology.items() if key != 'ownedByPrimary'}
        require(sibling['hwnd'] != hwnd and boundary_facts == {
            'separateNativeRoots': True, 'sameProcess': True,
            'nestedInPrimaryUia': True, 'duplicateEditors': 2, 'siblingEditors': 1,
        }, f'fixture did not expose a separate nested same-process keyboard recipient: {topology}')
        selected = await call(wire, 'ui_switch_window', {'name': TITLES['main']})
        calls.append(selected)
        require(switch_facts(selected).get('title') == TITLES['main'], 'the original window was not explicitly selected')
        abstained = await target('primary-selected')
        missed = await keys({'xpath': "//*[@AutomationId='ScopedKeysSiblingOnly']"}, ['F8'])
        require(not missed.error and missed.body.get('status') == 'FAIL' and missed.body.get('sent_count') == 0 and
                'focused' not in missed.body and
                missed.body.get('reason') == 'The scoped key XPath did not identify the requested control.',
                f'the sibling-only selector did not refuse before focus: {missed.envelope}')
        refused = await target('sibling-refused')
        require(refused == abstained, 'a sibling-only selector changed focus or delivered input')

        delivered = await keys({'automation_id': EDITOR, 'control_type': 'Edit'}, ['F8'])
        require(not delivered.error and delivered.body.get('status') == 'PASS' and delivered.body.get('sent_keys') == ['F8'],
                f'the duplicate editor ID did not resolve within the primary HWND: {delivered.envelope}')
        final = await target('primary-keys', lambda k: len(k['packets']) >= len(refused['packets']) + 2)
        received = suffix(refused['packets'], final['packets'])
        require(transitions(received, hwnd) == pair(0x77, 0x42) and all(p['focus'] == EDITOR for p in received) and
                final['foreground'] == hwnd and final['sibling'] == sibling,
                'exact signed F8 down/up did not reach only the original HWND and editor')
        untouched(other, await foreign('after-boundary'))
        recorder.record(f'tool:{TOOL}', 'same-process sibling refused; signed F8 reached only the original HWND',
                        {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd, 'siblingHwnd': sibling['hwnd'], 'topology': topology}, calls)
        return recorder

    remaining = os.environ['PARITY_MODE'] == 'scoped-keys-remaining'
    menu_baseline = before
    if not remaining:
        selector = KEYPAD_SELECTOR if editor else {**KEYPAD_SELECTOR, 'automation_id': EDITOR}
        if not editor:
            del selector['name']
        keypad = await keys(selector, ['{numpadenter}'])
        typed = await target('keypad', lambda k: len(k['packets']) >= len(before['packets']) + 2)
        check_keypad(keypad, before, typed)

        missed = await keys(MISSED_SELECTOR, ['ENTER'])
        unaffected = await target('selector-refused')
        check_scoped_refusal(missed, typed, unaffected)
        disabled = await keys(DISABLED_SELECTOR, ['ENTER'])
        no_focus = await target('focus-refused')
        check_scoped_refusal(disabled, unaffected, no_focus, disabled=True)

        stroke = 'F2' if editor else 'TAB'
        modifiers = ('ctrl', 'shift') if editor else ()
        changed = await keys({'xpath': SCOPED_EDITOR_XPATH}, [stroke, 'F8'], modifiers)
        expected_packets = len(no_focus['packets']) + len(focus_prefix_edges(stroke))

        def received_prefix(keyboard):
            return keyboard['focus'] == 'ScopedKeysNext' and len(keyboard['packets']) >= expected_packets

        if editor:
            tabbed = await target('focus-changed', received_prefix, fresh=True)
        else:
            tabbed = await target('focus-changed', received_prefix)
        check_focus_prefix(changed, no_focus, tabbed, stroke)
        require(all(async_key(vk) >= 0 for vk in (0x10, 0x11, 0x71)), 'a key stayed physically down after focus failure')
        if editor:
            check_physical_clear(await physical_sample('same-window-failure-physical'), tabbed)
        menu_baseline = tabbed

    before_menu = await call(wire, 'ui_find_element', CHILD_SELECTOR)
    calls.append(before_menu)
    check_menu_closed(before_menu, menu_baseline)
    if editor:
        original_menu = await target('submenu-before-enter', fresh=True)
        require(original_menu == menu_baseline, 'submenu lookup affected the original receiver')
    ordinary = await keys(MENU_SELECTOR, ['ENTER'])
    opened = await target('submenu-open', lambda k: k['submenuOpen'] and len(k['packets']) >= len(menu_baseline['packets']) + 2)
    check_menu_enter(ordinary, menu_baseline, opened)
    child = await call(wire, 'ui_find_element', CHILD_SELECTOR)
    calls.append(child)
    check_menu_child(child)
    if editor:
        original_open = await target('submenu-before-invoke', fresh=True)
        require(original_open == opened, 'submenu child lookup affected the original receiver')
    invoke = await call(wire, 'ui_invoke', CHILD_SELECTOR)
    calls.append(invoke)
    exercised = await target('submenu-invoked', lambda k: k['submenuInvocations'] == 1 and not k['submenuOpen'])
    check_menu_invoke(invoke, opened, exercised)

    request_id = await wire.begin('tools/call', {'name': TOOL, 'arguments':
                                 arguments({'automation_id': EDITOR}, CANCEL_STROKES, ('ctrl', 'shift'))})
    commit = await target('cancel-accepted-prefix', lambda k: len(k['packets']) >= len(exercised['packets']) + 4)
    await wire.abandon(request_id, 'receiver observed an accepted key prefix')
    released = await target('cancel-released', lambda k: len(k['packets']) > len(exercised['packets']) + 4 and
                            k['packets'][-1]['vk'] == 0x11 and not k['packets'][-1]['down'])
    require(all(async_key(vk) >= 0 for vk in (0x10, 0x11, 0x76, 0x77, 0x78)), 'a key stayed physically down after cancellation')
    untouched(other, await foreign('after'))
    final = await target('settled')
    accepted = check_cancel(exercised, commit, released, final)
    if editor:
        check_physical_clear(await physical_sample('cancel-physical-clear'), final)
    recorder.record(f'tool:{TOOL}', 'signed submenu Enter, exact child invocation, physical prefix and reverse release' if remaining else
                    'signed keypad and submenu Enter, exact focus refusal, exact child invocation, physical prefix and reverse release',
                    {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd, 'cancelId': request_id, 'cancelPrefix': accepted}, calls)
    return recorder


if __name__ == '__main__':
    from .native_window_read_pair import run

    run('NCD-032', (TOOL,), journey, profiles=('primary',), candidate_slice='scoped-keys', scope=os.environ['PARITY_MODE'])
