"""Exercise the fixed theme contract in a disposable hosted Windows account only."""

import asyncio
import ctypes
import os
from contextlib import contextmanager
from ctypes import wintypes
from functools import partial

from .native_replacement_verify import load
from .native_window_discovery_consumer import Recorder, call, read_observation, require, witness_log
from .native_window_read_pair import drained

TOOL = 'ui_send_system_event'
VALUES = ('AppsUseLightTheme', 'SystemUsesLightTheme')
PERSONALIZE = r'SOFTWARE\Microsoft\Windows\CurrentVersion\Themes\Personalize'
REG_DWORD_KIND = 4
NO_BRIDGE = 'FlaUI bridge required for send_system_event. The pywinauto backend cannot broadcast system events.'


def registry_values(values):
    return None if values is None else {
        name: None if item is None else {'kind': item[1], 'data': item[0].hex() if isinstance(item[0], bytes) else item[0]}
        for name, item in values.items()
    }


def receiver_id(observation):
    return observation['pid'], observation['processStartTicks']


def check_theme_refusal(reply, original_registry, registry):
    require(reply.error == NO_BRIDGE and registry == original_registry, 'bridge-less theme did not refuse without writing')


def check_theme_unchanged(initial, after, original_registry, registry):
    require(after['appliedActions'][-1:] == ['snapshot-sample'] and not after['rejections'] and
            receiver_id(after) == receiver_id(initial) and after['theme'] == initial['theme'] and registry == original_registry,
            'fallback changed the original registry or theme')


def theme_modes(initial):
    mode = initial['theme']['marker'].lower()
    require(mode in ('light', 'dark'), 'unexpected original theme marker')
    opposite = 'dark' if mode == 'light' else 'light'
    return ((opposite, opposite), (None, mode), (mode, mode))


def theme_arguments(requested):
    return {'event': 'theme_change'} if requested is None else {'event': 'theme_change', 'mode': requested}


def check_theme_reply(reply, before, target):
    require(not reply.error and reply.body == {'event': 'theme_change', 'from': before['theme']['marker'].lower(), 'to': target},
            f'wrong theme result: {reply.envelope}')


def check_theme_application(before, after, registry, target):
    value = 0 if target == 'dark' else 1
    previous, state = before['theme'], after['theme']
    colors = ('#FF000000', '#FFFFFFFF') if value else ('#FFFFFFFF', '#FF000000')
    require(receiver_id(after) == receiver_id(before) and state['notifications'] > previous['notifications'] and
            state['appsUseLightTheme'] == state['systemUsesLightTheme'] == value and
            state['marker'].lower() == target and (state['foreground'], state['background']) == colors and
            registry == dict.fromkeys(VALUES, {'kind': REG_DWORD_KIND, 'data': value}),
            'the account registry and the receiver do not agree on the committed theme')
    if previous['marker'].lower() != target:
        require(state['background'] != previous['background'], 'receiver did not apply the new visual state')


def check_theme_restoration(initial, before, restored, original_registry, registry):
    require(registry == original_registry and receiver_id(initial) == receiver_id(before) == receiver_id(restored) and
            restored['theme']['notifications'] > before['theme']['notifications'] and
            restored['theme']['marker'] == initial['theme']['marker'] and
            restored['theme']['background'] == initial['theme']['background'] and
            all(restored['theme'][field] == initial['theme'][field] for field in ('foreground', 'appsUseLightTheme', 'systemUsesLightTheme')),
            'theme cleanup could not be proven')


def theme_settings():
    import winreg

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
    import winreg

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


class ThemeMutation:
    def __init__(self):
        self.original = None
        self.pending_request = None

    async def dispatch(self, wire, params):
        self.pending_request = wire.next_id
        try:
            async with asyncio.timeout(12):
                reply = await call(wire, TOOL, params)
        except (Exception, asyncio.CancelledError) as failure:
            failure.add_note(f'theme request {self.pending_request} has no confirmed reply; never resend it')
            try:
                async with asyncio.timeout(2):
                    await wire.abandon(self.pending_request, 'theme reply not confirmed')
            except (Exception, asyncio.CancelledError) as cancel_failure:
                failure.add_note(f'could not notify the original peer of cancellation: {cancel_failure}')
            raise
        self.pending_request = None
        return reply


@contextmanager
def theme_capture(journey, cleanup):
    mutation = ThemeMutation()
    try:
        yield partial(journey, mutation=mutation)
    finally:
        if mutation.pending_request is not None:
            # A late reply or cancellation cannot authorize registry restoration. Only the original peer's exit can.
            require(cleanup.is_file() and drained(load(cleanup)),
                    f'{cleanup.name}: theme request {mutation.pending_request} may still write; no further fixture may start')
            if theme_settings() != mutation.original:
                restore_settings(mutation.original)
                broadcast_restoration()
            require(theme_settings() == mutation.original, 'could not restore the original settings after theme drain')


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, mutation, fallback=False, qualification=False):
    require(framework == 'wpf' and oracle_dir != decoy_dir, 'expected a separate owned WPF receiver')
    recorder = Recorder(framework, side, 'fallback' if fallback else 'primary')
    start = await call(wire, 'start_debug', {'program': str(fixture_dll), 'cwd': str(fixture_dll.parent),
        'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False,
        'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(oracle_dir), 'NATIVE_DISCOVERY_OBSERVE_THEME': '1'}})
    require(start.error is None and start.body.get('success') is True, 'theme receiver did not start')
    initial = await own_sample(oracle_dir, lambda _: True)
    debug = await call(wire, 'get_debug_state')
    require(debug.error is None and debug.body.get('debuggeePid') == initial['pid'], 'theme receiver is not this client’s target')
    witness_log(oracle_dir, 'theme-before', initial, next_request=wire.next_id)
    original = mutation.original = theme_settings()
    if qualification:
        from .native_text_keys_consumer import KeyboardSnapshotOracle, unchanged_decoy
        from .native_window_discovery_consumer import DecoyOracle

        decoy = DecoyOracle(decoy_dir)
        _, other = await decoy.bracket()
        require(other['pid'] != initial['pid'], 'theme receiver and passive decoy must be distinct')
        witness_log(decoy_dir, 'theme-decoy-before', other, next_request=wire.next_id)

        def registry(label, values):
            witness_log(oracle_dir, label, {'values': values}, next_request=wire.next_id)

        async def decoy_after():
            _, after = await decoy.bracket()
            unchanged_decoy(other, after)
            witness_log(decoy_dir, 'theme-decoy-after', after, next_request=wire.next_id)

        registry('registry-before', registry_values(original))
    requests = []
    facts = {}
    if fallback:
        try:
            reply = await mutation.dispatch(wire, theme_arguments(None))
            refused_registry = theme_settings()
            check_theme_refusal(reply, original, refused_registry)
            if qualification:
                registry('registry-refusal-reply', registry_values(refused_registry))
        finally:
            if mutation.pending_request is None and theme_settings() != original:
                restore_settings(original)
                broadcast_restoration()
                require(theme_settings() == original, 'could not undo an unexpected bridge-less theme change')
        if qualification:
            expected_seq = KeyboardSnapshotOracle(oracle_dir).send('snapshot-sample')
            async with asyncio.timeout(12):
                while (after := read_observation(oracle_dir)) is None or after.get('seq') != expected_seq:
                    await asyncio.sleep(.025)
            settled_registry = registry_values(theme_settings())
            check_theme_unchanged(initial, after, registry_values(original), settled_registry)
            witness_log(oracle_dir, 'theme-refused-settled', after, next_request=wire.next_id)
            registry('registry-after-refusal', settled_registry)
            await decoy_after()
        recorder.record(f'tool:{TOOL}', 'no registry change in the bridge-less route', {'refusal': reply.error}, [reply])
        return recorder

    current = initial
    attempted = False
    try:
        for requested, target in theme_modes(initial):
            attempted = True
            reply = await mutation.dispatch(wire, theme_arguments(requested))
            check_theme_reply(reply, current, target)
            observed = await own_sample(oracle_dir, lambda row: row['notifications'] > current['theme']['notifications'])
            applied_registry = registry_values(theme_settings())
            check_theme_application(current, observed, applied_registry, target)
            witness_log(oracle_dir, 'theme-applied-' + target, observed, next_request=wire.next_id)
            if qualification:
                registry(f'registry-applied-{reply.request["id"]}', applied_registry)
            requests.append(reply)
            current = observed
    finally:
        if attempted and mutation.pending_request is None:
            try:
                before_restore = read_observation(oracle_dir) or current
            finally:
                restore_settings(original)
                broadcast_restoration()
            restored = await own_sample(oracle_dir, lambda row: row['notifications'] > before_restore['theme']['notifications']
                                        and row['marker'] == initial['theme']['marker'])
            restored_registry = registry_values(theme_settings())
            check_theme_restoration(initial, before_restore, restored, registry_values(original), restored_registry)
            if qualification:
                witness_log(oracle_dir, 'theme-before-restore', before_restore, next_request=wire.next_id)
                registry('registry-restored', restored_registry)
            witness_log(oracle_dir, 'theme-restored', restored, next_request=wire.next_id)
            facts['originalSettingsRestored'] = True
    if qualification:
        await decoy_after()
    facts['modesObserved'] = sorted({result.body['to'] for result in requests})
    recorder.record(f'tool:{TOOL}', 'real scoped test account, both registry values and owned visual state', facts, requests)
    return recorder


if __name__ == '__main__':
    from .native_window_read_pair import run

    require(os.environ.get('PARITY_CARD') == 'NCD-032' and os.environ.get('PARITY_MODE') == 'theme-effects',
            'theme mutation requires the dedicated disposable hosted job')
    run('NCD-032', (TOOL,), journey, fallback=partial(journey, fallback=True), scope='theme-effects')
