"""Check real signed ui_click_at packets at two owned WPF lifetimes and a foreign cover."""

import asyncio
import ctypes
import json
from contextlib import contextmanager
from ctypes import wintypes
from typing import NamedTuple

from .native_pointer_witness_check import command, delta
from .native_window_discovery_consumer import DecoyOracle, Oracle, Recorder, call, require, wait_for_phase, witness_log

TOOL = 'ui_click_at'
SIGNATURE = 0x4E434442


@contextmanager
def foreground_observer():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                  wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)
    changes = []

    @callback
    def observed(_hook, _event, hwnd, _obj, _child, _thread, stamp):
        changes.append((hwnd, stamp))

    hook = user32.SetWinEventHook
    hook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, callback,
                     wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
    hook.restype = wintypes.HANDLE
    hook_handle = hook(3, 3, None, observed, 0, 0, 0)  # EVENT_SYSTEM_FOREGROUND, out of context
    if not hook_handle:
        raise ValueError("could not observe foreground transitions")
    user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT,
                                  wintypes.UINT, wintypes.UINT]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
    try:
        yield changes
    finally:
        try:
            message = wintypes.MSG()
            while user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
                user32.DispatchMessageW(ctypes.byref(message))
        finally:
            if not user32.UnhookWinEvent(hook_handle):
                raise ValueError("could not remove foreground observer")


def button_packets(before, after):
    return [row for row in delta(before, after) if row['kind'] != 'move']


def require_delivery(before, after, point, *, client, dpi):
    packets = button_packets(before, after)
    require([row['kind'] for row in packets] == ['left-down', 'left-up'], f'wrong button sequence: {packets}')
    require(after['buttonClicks'] == before['buttonClicks'] + 1, 'the original button did not activate exactly once')
    for row, down in zip(packets, (True, False), strict=True):
        require(row['mapped'] and (row['screenX'], row['screenY']) == (point['x'], point['y']) and
                (row['clientX'], row['clientY']) == client and row['dpi'] == dpi == before['dpi'] == after['dpi'] > 0 and
                row['signature'] == SIGNATURE and row['left'] is down and not row['right'],
                f'wrong physical point, attribution, DPI, or button state: {row}')
    return packets


def require_no_delivery(before, after):
    require(not button_packets(before, after) and after['buttonClicks'] == before['buttonClicks'],
            'unexpected button input reached a receiver')


class Display(NamedTuple):
    monitor: int
    dpi: int
    bounds: tuple[int, int, int, int]

    @classmethod
    def from_witness(cls, row):
        return cls(row['Monitor'], row['Dpi'], (row['Left'], row['Top'], row['Right'], row['Bottom']))

    def contains(self, window):
        left, top, right, bottom = self.bounds
        wl, wt, wr, wb = window
        return left <= wl < wr <= right and top <= wt < wb <= bottom


def require_extended_pair(primary, secondary):
    left, top, right, bottom = primary.bounds
    sl, st, sr, sb = secondary.bounds
    require(primary.monitor > 0 and secondary.monitor > 0 and primary.monitor != secondary.monitor and
            primary.dpi > 0 and secondary.dpi > 0 and primary.dpi != secondary.dpi and
            left < right and top < bottom and sl < sr and st < sb and
            (sr <= left or right <= sl or sb <= top or bottom <= st),
            'the installed click needs a separately observed, non-overlapping mixed-DPI display')


def require_display(window, display):
    require(window.monitor == display.monitor and window.dpi == display.dpi and display.contains(window.bounds),
            f'expected a live window entirely within {display}, observed {window}')


class DesktopWitness:
    def __init__(self):
        self.user = ctypes.WinDLL('user32', use_last_error=True)
        signatures = {
            'SetThreadDpiAwarenessContext': ((wintypes.HANDLE,), wintypes.HANDLE),
            'GetForegroundWindow': ((), wintypes.HWND),
            'GetAsyncKeyState': ((ctypes.c_int,), ctypes.c_short),
            'GetWindowThreadProcessId': ((wintypes.HWND, ctypes.POINTER(wintypes.DWORD)), wintypes.DWORD),
            'WindowFromPoint': ((wintypes.POINT,), wintypes.HWND),
            'MonitorFromPoint': ((wintypes.POINT, wintypes.DWORD), wintypes.HANDLE),
            'MonitorFromWindow': ((wintypes.HWND, wintypes.DWORD), wintypes.HANDLE),
            'GetAncestor': ((wintypes.HWND, wintypes.UINT), wintypes.HWND),
            'GetWindowRect': ((wintypes.HWND, ctypes.POINTER(wintypes.RECT)), wintypes.BOOL),
            'ScreenToClient': ((wintypes.HWND, ctypes.POINTER(wintypes.POINT)), wintypes.BOOL),
            'GetDpiForWindow': ((wintypes.HWND,), wintypes.UINT),
            'SetWindowPos': ((wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                              ctypes.c_int, wintypes.UINT), wintypes.BOOL),
        }
        for name, (args, result) in signatures.items():
            function = getattr(self.user, name)
            function.argtypes, function.restype = args, result

    def __enter__(self):
        self.prior = self.user.SetThreadDpiAwarenessContext(-4)
        require(self.prior, 'could not establish physical coordinate context')
        return self

    def __exit__(self, *_):
        require(self.user.SetThreadDpiAwarenessContext(self.prior), 'could not restore coordinate context')

    def foreground(self):
        return self.user.GetForegroundWindow() or 0

    def left_down(self):
        return self.user.GetAsyncKeyState(1) < 0

    def owner(self, hwnd):
        pid = wintypes.DWORD()
        return pid.value if self.user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) else 0

    def hit(self, point):
        hit = self.user.WindowFromPoint(wintypes.POINT(point['x'], point['y']))
        return (self.user.GetAncestor(hit, 2) or 0, self.owner(hit)) if hit else (0, 0)

    def location(self, hwnd):
        bounds = wintypes.RECT()
        require(self.user.GetWindowRect(hwnd, ctypes.byref(bounds)), 'fixture has no live window rectangle')
        return bounds.left, bounds.top

    def display_sample(self, hwnd):
        bounds = wintypes.RECT()
        require(self.user.GetWindowRect(hwnd, ctypes.byref(bounds)), 'fixture has no live physical rectangle')
        return Display(self.user.MonitorFromWindow(hwnd, 0), self.user.GetDpiForWindow(hwnd),
                       (bounds.left, bounds.top, bounds.right, bounds.bottom))

    def local(self, hwnd, point):
        client = wintypes.POINT(point['x'], point['y'])
        require(self.user.ScreenToClient(hwnd, ctypes.byref(client)), 'could not map the known receiver point')
        return (client.x, client.y), self.user.GetDpiForWindow(hwnd)

    def place(self, hwnd, pid, x, y, insert_after):
        require(self.owner(hwnd) == pid, 'fixture placement would affect a different owner')
        require(self.user.SetWindowPos(hwnd, insert_after, x, y, 0, 0, 0x0011 | (4 if not insert_after else 0)),
                'could not place the fixture without activation')


def decoy_identity(row):
    return row['pid'], row['processStartTicks'], int(row['handle'])


async def ready_flash_decoy(decoy, desktop):
    async with asyncio.timeout(8):
        while True:
            _, row = await decoy.bracket()
            if row.get('handle') and isinstance(row.get('pointer'), dict):
                pid, birth, hwnd = decoy_identity(row)
                pointer = row['pointer']
                if (pid, birth, hwnd) == (pointer['pid'], pointer['processStartTicks'], int(pointer['hwnd'])) and (
                    row['activationAllowed'] is True and int(pointer['foregroundHwnd']) == hwnd and
                    desktop.owner(hwnd) == pid and desktop.foreground() == hwnd
                ):
                    return row
            await asyncio.sleep(.05)


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, topology=None):
    require(framework == 'wpf' and directory != decoy_dir and
            (side == 'candidate' or side == 'reference' and topology is not None), 'wrong physical click fixture cell')
    recorder = Recorder(framework, side, 'primary')
    decoy = DecoyOracle(decoy_dir)
    calls = []
    positives = []

    async def foreign(label):
        _, row = await decoy.bracket()
        witness_log(decoy_dir, label, row, next_request=wire.next_id)
        require((row['pid'], row['processStartTicks'], row['handle']) ==
                (row['pointer']['pid'], row['pointer']['processStartTicks'], row['pointer']['hwnd']),
                'foreign pointer receiver does not identify the same process and root')
        return row

    def foreign_unchanged(before, after):
        require(after['sampledSeq'] == before['sampledSeq'] + 1, 'stale foreign packet witness')
        require_no_delivery(before['pointer'], after['pointer'])
        require(all(before['events'][k] == after['events'][k] for k in ('key', 'mouse', 'invoke')),
                'the foreign fixture received an input action')

    if topology is not None:
        primary, secondary = topology
        require_extended_pair(primary, secondary)

    with DesktopWitness() as desktop:
        for stealth in ((False,) if topology is not None else (True, False)):
            label = 'flash' if stealth else 'ordinary'
            root = directory / 'flash' if stealth else directory
            root.mkdir(exist_ok=True)
            baseline = await ready_flash_decoy(decoy, desktop) if stealth else None
            if baseline is not None:
                witness_log(decoy_dir, 'flash/before-launch', baseline, next_request=wire.next_id)
            started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                                 'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(root),
                                         'NATIVE_DISCOVERY_PHYSICAL_CLICK_BACKGROUND': '1',
                                         **({'NATIVE_DISCOVERY_MIXED_DPI': '1'} if topology is not None else {})},
                                 'pre_build': False, 'stop_at_entry': False, 'stealth_mode': stealth})
            require(not started.error and started.body.get('success') is True, 'could not start the original pointer receiver')
            bound = await wait_for_phase(Oracle(root), 'main', required=('main',), next_request=wire.next_id)
            sequence = 0

            async def sample(mark):
                nonlocal sequence
                sequence += 1
                command(root, sequence, 'pointer-sample')
                async with asyncio.timeout(10):
                    while True:
                        try:
                            reading = json.loads((root / 'pointer.json').read_bytes())
                            if reading.get('seq') == sequence:
                                break
                        except (FileNotFoundError, PermissionError):
                            pass
                        await asyncio.sleep(.05)
                require((reading['pid'], reading['processStartTicks'], reading['hwnd']) ==
                        (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'wrong receiver lifetime or window')
                witness_log(directory, f'{label}/{mark}', reading, next_request=wire.next_id)
                return reading

            before = await sample('before')
            own, pid = int(before['hwnd']), before['pid']
            if topology is not None:
                left, top, _, _ = secondary.bounds
                desktop.place(own, pid, left + 160, top + 160, 0)
                async with asyncio.timeout(8):
                    while desktop.display_sample(own).dpi != secondary.dpi:
                        await asyncio.sleep(.05)
                before = await sample('after-placement')
                target_display = desktop.display_sample(own)
                require_display(target_display, secondary)
                require(before['dpi'] == secondary.dpi, 'the receiver has not observed its new DPI')
            require(not positives or before['processStartTicks'] != positives[0]['birth'], 'same target lifetime reused')
            require(not desktop.left_down(), 'left button was already held before the installed request')
            point = before['buttonPoint']
            require(before['buttonClicks'] == 0 and desktop.hit(point) == (own, pid), 'fixture button is not the initial receiver')
            other = await foreign(label + '/before')
            cover = int(other['handle'])
            require(cover != own and other['pid'] != pid and desktop.owner(cover) == other['pid'], 'wrong foreign owner')
            current = desktop.foreground()
            if topology is not None:
                require(current in (own, cover), 'foreground left the two owned fixture windows')
            elif baseline is not None:
                require(current == cover and other['activationAllowed'] is True and
                        decoy_identity(other) == decoy_identity(baseline),
                        'the original pre-launch foreground did not grant flash setup')
            else:
                require(current != own, 'ordinary gesture did not need to activate the target')
            client, dpi = desktop.local(own, point)
            if topology is not None:
                decoy_display = desktop.display_sample(cover)
                require_display(decoy_display, primary)
                require(dpi == secondary.dpi and desktop.user.MonitorFromPoint(wintypes.POINT(point['x'], point['y']), 0)
                        == secondary.monitor and desktop.display_sample(own) == target_display,
                        'the original target or click point no longer belongs to the admitted secondary')
            reply = await call(wire, TOOL, point)
            calls.append(reply)
            require(not reply.error and reply.body == {'clicked': True, 'position': point}, f'physical click refused or altered the public reply: {reply.envelope}')
            after = await sample('after')
            async with asyncio.timeout(3):
                while after['buttonClicks'] == before['buttonClicks']:
                    after = await sample('after')
            packets = require_delivery(before, after, point, client=client, dpi=dpi)
            require(not desktop.left_down(), 'installed click left the physical button held')
            expected = cover if stealth else own
            require(desktop.foreground() == expected and int(after['foregroundHwnd']) == expected, 'wrong foreground after physical click')
            foreign_unchanged(other, await foreign(label + '/after'))
            positives.append({'mode': label, 'pid': pid, 'birth': before['processStartTicks'], 'hwnd': own,
                              'foregroundBefore': current, 'foregroundAfter': expected, 'point': point, 'dpi': dpi, 'packets': packets})
            if topology is not None:
                target_after, decoy_after = desktop.display_sample(own), desktop.display_sample(cover)
                placements = {
                    'target': {'window': [pid, before['processStartTicks'], own],
                               'before': target_display._asdict(), 'after': target_after._asdict()},
                    'decoy': {'window': list(decoy_identity(other)),
                              'before': decoy_display._asdict(), 'after': decoy_after._asdict()},
                }
                witness_log(directory, 'ordinary/offset-windows', placements, next_request=wire.next_id)
                require(target_after == target_display and decoy_after == decoy_display,
                        'target or decoy left the independently observed display after delivery')
                positives[-1]['displays'] = {'target': target_display._asdict(), 'decoy': decoy_display._asdict()}
                recorder.record('tool:' + TOOL, 'one signed physical click reached the original secondary-display receiver',
                                {'dispatches': positives}, calls)
                return recorder
            if stealth:
                stopped = await call(wire, 'stop_debug', {})
                require(not stopped.error, 'the first target could not stop')
                async with asyncio.timeout(3):
                    while desktop.owner(own) == pid:
                        await asyncio.sleep(.05)
                d0 = await foreign('retired/before')
                witness_log(directory, 'retired/before', {'receiver': after, 'ownerNow': desktop.owner(own),
                                                         'leftDown': desktop.left_down()}, next_request=wire.next_id)
                idle = await call(wire, TOOL, point)
                require(idle.error and desktop.owner(own) != pid and not desktop.left_down(),
                        'a retired session accepted its last physical point or held input')
                calls.append(idle)
                witness_log(directory, 'retired/after', {'ownerNow': desktop.owner(own), 'leftDown': desktop.left_down()},
                            next_request=wire.next_id)
                foreign_unchanged(d0, await foreign('retired/after'))
                continue

            async def refused(mark, at, expected_hit):
                initial = await sample(mark + '-before')
                other_before = await foreign(mark + '/before')
                require(desktop.hit(at) == expected_hit, f'{mark}: wrong pre-click hit window')
                witness_log(directory, mark + '/hit', {'point': at, 'hit': expected_hit, 'targetHwnd': own,
                                                     'targetPid': pid, 'decoyHwnd': cover,
                                                     'decoyPid': other['pid']}, next_request=wire.next_id)
                denied = await call(wire, TOOL, at)
                calls.append(denied)
                require(denied.error and 'unknown' not in denied.error.lower(), f'{mark}: not a pre-dispatch refusal')
                require_no_delivery(initial, await sample(mark + '-after'))
                require(not desktop.left_down(), f'{mark}: the safety refusal left the physical button held')
                require(desktop.hit(at) == expected_hit and desktop.foreground() == own, f'{mark}: target or foreground changed')
                foreign_unchanged(other_before, await foreign(mark + '/after'))

            left, top = desktop.location(cover)
            desktop.place(cover, other['pid'], point['x'] - 70, point['y'] - 70, -1)
            try:
                await refused('covered', point, (cover, other['pid']))
            finally:
                desktop.place(cover, other['pid'], left, top, -2)
            outside = {'x': -(2**31), 'y': -(2**31)}
            require(not desktop.user.MonitorFromPoint(wintypes.POINT(outside['x'], outside['y']), 0), 'outside point unexpectedly maps to a monitor')
            await refused('outside-virtual-desktop', outside, desktop.hit(outside))
            left, top = desktop.location(own)
            desktop.place(own, pid, left, max(point['y'] + 40, top + 160), 0)
            moved_hit = desktop.hit(point)
            require(moved_hit[0] != own, 'old point is still in the moved window')
            await refused('stale-point', point, moved_hit)

    recorder.record('tool:' + TOOL, 'two installed physical clicks and receiver-verified pre-dispatch refusals',
                    {'dispatches': positives, 'refusals': ['retired', 'covered', 'outside-virtual-desktop', 'stale-point']}, calls)
    return recorder
