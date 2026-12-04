"""Exercise the fixed theme contract in a disposable hosted Windows account only."""

import asyncio
import ctypes
import os
import winreg
from ctypes import wintypes
from functools import partial

from .native_window_discovery_consumer import Recorder, call, read_observation, require, witness_log
from .native_window_read_pair import run

TOOL = 'ui_send_system_event'
VALUES = ('AppsUseLightTheme', 'SystemUsesLightTheme')
PERSONALIZE = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize'
NO_BRIDGE = 'FlaUI bridge required for send_system_event. The pywinauto backend cannot broadcast system events.'


def theme_settings():
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE)
    except FileNotFoundError:
        return None
    with key:
        values = {}
        for name in VALUES:
            try:
                values[name] = winreg.QueryValueEx(key, name)
            except FileNotFoundError:
                values[name] = None
        return values


def restore_settings(original):
    current = theme_settings()
    if current == original:
        return
    if current is None:
        require(original is not None, 'inconsistent theme namespace')
        key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, PERSONALIZE, access=winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE)
    else:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, PERSONALIZE, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE)
    with key:
        failures = []
        for name in VALUES:
            try:
                saved = original[name] if original is not None else None
                if saved is not None:
                    winreg.SetValueEx(key, name, 0, saved[1], saved[0])
                else:
                    try:
                        winreg.DeleteValue(key, name)
                    except FileNotFoundError:
                        pass
            except OSError as error:
                failures.append(error)
        winreg.FlushKey(key)
        if failures:
            raise ExceptionGroup('could not restore the original theme values', failures)
        if original is None:
            require(winreg.QueryInfoKey(key)[:2] == (0, 0), 'theme namespace was changed independently')
    if original is None:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, PERSONALIZE)


def broadcast_restoration():
    sender = ctypes.WinDLL('user32', use_last_error=True).SendMessageTimeoutW
    sender.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPCWSTR,
                      wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    sender.restype = ctypes.c_ssize_t
    delivered = ctypes.c_size_t()
    require(sender(0xFFFF, 0x001A, 0, 'ImmersiveColorSet', 2, 100, ctypes.byref(delivered)) != 0,
            'restored theme could not be broadcast on the isolated desktop')


async def own_sample(directory, predicate):
    async with asyncio.timeout(12):
        while True:
            raw = read_observation(directory)
            if isinstance(raw, dict) and isinstance(raw.get('theme'), dict) and predicate(raw['theme']):
                return raw
            await asyncio.sleep(0.08)


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, fallback=False):
    require(framework == 'wpf' and oracle_dir != decoy_dir, 'expected a separate owned WPF receiver')
    recorder = Recorder(framework, side, 'fallback' if fallback else 'primary')
    start = await call(wire, 'start_debug', {'program': str(fixture_dll), 'cwd': str(fixture_dll.parent),
        'pre_build': False, 'stop_at_entry': False,
        'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(oracle_dir), 'NATIVE_DISCOVERY_OBSERVE_THEME': '1'}})
    require(start.error is None and start.body.get('success') is True, 'theme receiver did not start')
    initial = await own_sample(oracle_dir, lambda _: True)
    debug = await call(wire, 'get_debug_state')
    require(debug.error is None and debug.body.get('debuggeePid') == initial['pid'], 'theme receiver is not this client’s target')
    witness_log(oracle_dir, 'theme-before', initial, next_request=wire.next_id)
    original = theme_settings()
    requests = []
    facts = {}
    if fallback:
        try:
            reply = await call(wire, TOOL, {'event': 'theme_change'})
            require(reply.error == NO_BRIDGE and theme_settings() == original, 'bridge-less theme did not refuse without writing')
        finally:
            if theme_settings() != original:
                restore_settings(original)
                broadcast_restoration()
                require(theme_settings() == original, 'could not undo an unexpected bridge-less theme change')
        recorder.record(f'tool:{TOOL}', 'no registry change in the bridge-less route', {'refusal': reply.error}, [reply])
        return recorder

    mode = initial['theme']['marker'].lower()
    opposite = 'dark' if mode == 'light' else 'light'
    current = initial
    attempted = False
    try:
        for requested, target in ((opposite, opposite), (None, mode), (mode, mode)):
            params = {'event': 'theme_change'} if requested is None else {'event': 'theme_change', 'mode': requested}
            attempted = True
            reply = await call(wire, TOOL, params)
            unexpected = reply.error or reply.body
            expected_from = current['theme']['marker'].lower()
            require(reply.error is None and reply.body == {'event': 'theme_change', 'from': expected_from, 'to': target},
                    f'wrong theme result: {unexpected}')
            value = 0 if target == 'dark' else 1
            observed = await own_sample(oracle_dir, lambda row: row['notifications'] > current['theme']['notifications'])
            state = observed['theme']
            require(observed['pid'] == initial['pid'] and observed['processStartTicks'] == initial['processStartTicks']
                    and state['appsUseLightTheme'] == state['systemUsesLightTheme'] == value
                    and state['marker'].lower() == target and state['foreground'] != state['background']
                    and theme_settings() == dict.fromkeys(VALUES, (value, winreg.REG_DWORD)),
                    'the account registry and the receiver do not agree on the committed theme')
            if expected_from != target:
                require(state['background'] != current['theme']['background'], 'receiver did not apply the new visual state')
            witness_log(oracle_dir, 'theme-applied-' + target, observed, next_request=wire.next_id)
            requests.append(reply)
            current = observed
    finally:
        if attempted:
            try:
                before_restore = read_observation(oracle_dir) or current
            finally:
                restore_settings(original)
                broadcast_restoration()
            restored = await own_sample(oracle_dir, lambda row: row['notifications'] > before_restore['theme']['notifications']
                                        and row['marker'] == initial['theme']['marker'])
            require(theme_settings() == original and restored['pid'] == initial['pid']
                    and restored['processStartTicks'] == initial['processStartTicks']
                    and restored['theme']['background'] == initial['theme']['background'], 'theme cleanup could not be proven')
            witness_log(oracle_dir, 'theme-restored', restored, next_request=wire.next_id)
            facts['originalSettingsRestored'] = True
    facts['modesObserved'] = sorted({result.body['to'] for result in requests})
    recorder.record(f'tool:{TOOL}', 'real scoped test account, both registry values and owned visual state', facts, requests)
    return recorder


if __name__ == '__main__':
    require(os.environ.get('PARITY_CARD') == 'NCD-032' and os.environ.get('PARITY_MODE') == 'theme-effects',
            'theme mutation requires the dedicated disposable hosted job')
    run('NCD-032', (TOOL,), journey, fallback=partial(journey, fallback=True), scope='theme-effects')
