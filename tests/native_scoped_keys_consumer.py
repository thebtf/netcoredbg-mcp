"""Observe signed, ordered key delivery through the installed standard MCP surface."""

import asyncio
import ctypes
import os

from .native_window_discovery_consumer import DecoyOracle, Recorder, call, read_observation, require, witness_log

TOOL = 'ui_key_sequence'
EDITOR = 'ScopedKeysEditor'
MENU = 'ScopedKeysMenu'
CHILD = 'ScopedKeysMenuAction'
SIGNATURE = 0x4E434442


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


async def journey(wire, fixture, directory, decoy_directory, framework, side):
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
        reply = await call(wire, TOOL, {**selector, 'keys': strokes, 'modifiers': list(modifiers)})
        calls.append(reply)
        return reply

    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                         'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False,
                         'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SCOPED_KEYS': '1'}})
    require(not started.error and started.body.get('success') is True, 'keyboard receiver did not start')
    before = await target('before')
    state = await call(wire, 'get_debug_state')
    require(state.body.get('debuggeePid') == birth[0], 'not the installed session’s owned receiver')
    other = await foreign('before')
    async_key = ctypes.WinDLL('user32', use_last_error=True).GetAsyncKeyState
    async_key.argtypes, async_key.restype = (ctypes.c_int,), ctypes.c_short
    require(all(async_key(vk) >= 0 for vk in (0x10, 0x11, 0x76, 0x77, 0x78)), 'a checked keyboard key was already held')

    remaining = os.environ['PARITY_MODE'] == 'scoped-keys-remaining'
    menu_baseline = before
    if not remaining:
        keypad = await keys({'automation_id': EDITOR, 'root_id': 'ScopedRoot', 'control_type': 'Edit'}, ['{numpadenter}'])
        require(not keypad.error and keypad.body.get('status') == 'PASS' and keypad.body.get('sent_keys') == ['NUMPADENTER'],
                f'keypad request did not complete: {keypad.envelope}')
        typed = await target('keypad', lambda k: len(k['packets']) >= len(before['packets']) + 2)
        require(transitions(suffix(before['packets'], typed['packets']), hwnd) == pair(0x0D, 0x1C, True) and
                typed['text'].replace('\r\n', '\n') == before['text'] + '\n' and typed['focus'] == EDITOR and
                typed['foreground'] == hwnd, 'keypad Enter did not reach and edit the original WPF control')

        missed = await keys({'name': 'no such keyboard recipient', 'control_type': 'Edit'}, ['ENTER'])
        require(not missed.error and missed.body.get('status') == 'FAIL' and missed.body.get('sent_count') == 0,
                'the selector miss did not refuse before input')
        unaffected = await target('selector-refused')
        require(unaffected == typed, 'an invalid selector affected the original receiver')
        disabled = await keys({'automation_id': 'ScopedKeysDisabled'}, ['ENTER'])
        require(not disabled.error and disabled.body.get('status') == 'FAIL' and disabled.body.get('sent_count') == 0 and
                disabled.body.get('focused', {}).get('target_focus_verified') is False, 'unfocusable control did not refuse before input')
        no_focus = await target('focus-refused')
        require(no_focus['packets'] == typed['packets'] and no_focus['text'] == typed['text'], 'a focus refusal sent input')

        changed = await keys({'xpath': "//*[@AutomationId='ScopedKeysEditor']"}, ['TAB', 'F8'])
        require(not changed.error and changed.body.get('status') == 'FAIL' and changed.body.get('sent_keys') == ['TAB'] and
                changed.body.get('release_result', {}).get('released') is True, 'focus change did not stop the next requested down')
        tabbed = await target('focus-changed', lambda k: k['focus'] == 'ScopedKeysNext')
        require(transitions(suffix(unaffected['packets'], tabbed['packets']), hwnd) == pair(9, 0x0F), 'focus drift sent more than the accepted Tab pair')
        menu_baseline = tabbed

    before_menu = await call(wire, 'ui_find_element', {'automation_id': CHILD, 'control_type': 'MenuItem'})
    calls.append(before_menu)
    require(not before_menu.error and before_menu.body.get('found') is False and not menu_baseline['submenuOpen'],
            'the closed submenu did not return a clean miss for its exact child')
    ordinary = await keys({'automation_id': MENU, 'control_type': 'MenuItem'}, ['ENTER'])
    require(not ordinary.error and ordinary.body.get('status') == 'PASS' and ordinary.body.get('sent_keys') == ['ENTER'],
            f'ordinary Enter did not complete: {ordinary.envelope}')
    opened = await target('submenu-open', lambda k: k['submenuOpen'] and len(k['packets']) >= len(menu_baseline['packets']) + 2)
    menu_packets = suffix(menu_baseline['packets'], opened['packets'])
    require(menu_packets[0]['hwnd'] == hwnd and menu_packets[0]['focus'] == MENU and
            all(p['signature'] == SIGNATURE and p['vk'] == 0x0D and p['scan'] == 0x1C and not p['extended'] for p in menu_packets) and
            [p['down'] for p in menu_packets] == [True, False], 'submenu lacked the native non-keypad Enter pair')
    child = await call(wire, 'ui_find_element', {'automation_id': CHILD, 'control_type': 'MenuItem'})
    calls.append(child)
    require(not child.error and child.body.get('found') is True and child.body.get('automationId') == CHILD and
            child.body.get('controlType') == 'MenuItem', 'the exact real submenu child was not rediscovered after Enter')
    invoke = await call(wire, 'ui_invoke', {'automation_id': CHILD, 'control_type': 'MenuItem'})
    calls.append(invoke)
    require(not invoke.error and invoke.body.get('invoked') is True and
            invoke.body.get('automationId') == CHILD and invoke.body.get('method') == 'InvokePattern',
            f'the exact submenu child did not accept its separate action: {invoke.envelope}')
    exercised = await target('submenu-invoked', lambda k: k['submenuInvocations'] == 1 and not k['submenuOpen'])
    require(exercised['packets'] == opened['packets'], 'provider invocation was substituted with keyboard input')

    strokes = ['F8', 'F9', 'F7'] * 32
    expected = (pair(0x77, 0x42) + pair(0x78, 0x43) + pair(0x76, 0x41)) * 32
    request_id = await wire.begin('tools/call', {'name': TOOL, 'arguments': {
        'automation_id': EDITOR, 'keys': strokes, 'modifiers': ['ctrl', 'shift']}})
    await target('cancel-accepted-prefix', lambda k: len(k['packets']) >= len(exercised['packets']) + 4)
    await wire.abandon(request_id, 'receiver observed an accepted key prefix')
    released = await target('cancel-released', lambda k: len(k['packets']) > len(exercised['packets']) + 4 and
                            k['packets'][-1]['vk'] == 0x11 and not k['packets'][-1]['down'])
    cancelled = suffix(exercised['packets'], released['packets'])
    require(all(packet['focus'] == EDITOR for packet in cancelled), 'cancellation input reached another control')
    accepted = cancel_prefix(cancelled, hwnd, expected)
    require(all(async_key(vk) >= 0 for vk in (0x10, 0x11, 0x76, 0x77, 0x78)), 'a key stayed physically down after cancellation')
    untouched(other, await foreign('after'))
    final = await target('settled')
    require(final['packets'] == released['packets'], 'input replayed after cancellation')
    require(final['submenuInvocations'] == 1 and not final['submenuOpen'], 'the provider action did not remain a single invocation')
    recorder.record(f'tool:{TOOL}', 'signed submenu Enter, exact child invocation, physical prefix and reverse release' if remaining else
                    'signed keypad and submenu Enter, exact focus refusal, exact child invocation, physical prefix and reverse release',
                    {'pid': birth[0], 'birth': birth[1], 'hwnd': hwnd, 'cancelId': request_id, 'cancelPrefix': accepted}, calls)
    return recorder


if __name__ == '__main__':
    from .native_window_read_pair import run

    run('NCD-032', (TOOL,), journey, profiles=('primary',), candidate_slice='scoped-keys', scope=os.environ['PARITY_MODE'])
