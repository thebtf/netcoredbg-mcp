"""Exercise the pointer *witness* on its own hosted window; this is not a physical-input or MCP verdict."""
import ctypes
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def wait_record(process, path, match):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        require(process.poll() is None, 'fixture exited before observation')
        try:
            record = json.loads(path.read_bytes())
            if match(record):
                return record
        except (FileNotFoundError, PermissionError):
            pass
        time.sleep(.05)
    raise TimeoutError(f'no matching {path.name}')


def command(root, sequence, action):
    tmp = root / 'command.tmp'
    tmp.write_text(json.dumps({'seq': sequence, 'action': action}), encoding='utf-8')
    tmp.replace(root / 'command.json')


def delta(before, after):
    require(all(after[key] == before[key] for key in ('pid', 'processStartTicks', 'hwnd')) and
            int(after['hwnd']) > 0 and after['seq'] > before['seq'], 'wrong receiver or stale snapshot')
    start, end = before['lastSequence'], after['lastSequence']
    rows = after['packets']
    dropped = after['dropped']
    require(0 <= dropped <= start <= end and len(rows) == end - dropped <= 256 and
            all(r['seq'] == i for i, r in enumerate(rows, dropped + 1)), 'gap in receiver history')
    return [row for row in rows if row['seq'] > start]


def check(executable):
    require(os.name == 'nt' and os.getenv('GITHUB_ACTIONS') == 'true' and
            os.getenv('GITHUB_REPOSITORY') == 'thebtf/netcoredbg-mcp' and
            os.getenv('RUNNER_ENVIRONMENT') == 'github-hosted' and os.getenv('RUNNER_ARCH') == 'X64',
            'only the project GitHub-hosted Windows x64 worker may start the fixture')
    from ctypes import wintypes as wt
    temp = Path(os.environ['RUNNER_TEMP']).resolve(strict=True)
    fixture = Path(executable).resolve(strict=True)
    require(fixture == temp / 'pointer-fixture/ProviderAttachFixture.exe', 'unexpected fixture image')
    u = ctypes.WinDLL('user32', use_last_error=True)
    owner = u.GetWindowThreadProcessId
    owner.argtypes, owner.restype = (wt.HWND, ctypes.POINTER(wt.DWORD)), wt.DWORD
    convert = u.ClientToScreen
    convert.argtypes, convert.restype = (wt.HWND, ctypes.POINTER(wt.POINT)), wt.BOOL
    dpi_for_window = u.GetDpiForWindow
    dpi_for_window.argtypes, dpi_for_window.restype = (wt.HWND,), wt.UINT
    awareness = u.SetThreadDpiAwarenessContext
    awareness.argtypes, awareness.restype = (wt.HANDLE,), wt.HANDLE
    send = u.SendMessageTimeoutW
    send.argtypes = (wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM, wt.UINT, wt.UINT, ctypes.POINTER(ctypes.c_size_t))
    send.restype = wt.LPARAM
    with tempfile.TemporaryDirectory(dir=temp, prefix='pointer-witness-') as work:
        root = Path(work)
        env = {**os.environ, 'NATIVE_DISCOVERY_ORACLE_DIR': work, 'NATIVE_DISCOVERY_POINTER': '1'}
        process = subprocess.Popen([str(fixture)], cwd=work, env=env)
        try:
            initial = wait_record(process, root / 'observation.json', lambda r: r['pid'] == process.pid and r.get('phase') == 'main')
            hwnd = int(next(w['handle'] for w in initial['windows'] if w['role'] == 'main' and w['visible']))
            def sample(seq):
                command(root, seq, 'pointer-sample')
                return wait_record(process, root / 'pointer.json', lambda r: r['seq'] == seq and r['pid'] == process.pid and
                                   r['processStartTicks'] == initial['processStartTicks'] and int(r['hwnd']) == hwnd)
            before = sample(1)
            def deliver(message, wparam, x, y):
                pid = wt.DWORD()
                require(process.poll() is None and owner(hwnd, ctypes.byref(pid)) and pid.value == process.pid, 'window is not the live fixture')
                value = ctypes.c_size_t()
                packed = (x & 0xffff) | ((y & 0xffff) << 16)
                require(send(hwnd, message, wparam, packed, 0x0002, 1000, ctypes.byref(value)), 'window did not answer the controlled message')
            previous = awareness(-4)  # same physical pixels even on a scaled monitor
            require(previous, 'cannot establish the caller DPI context')
            try:
                move = wt.POINT(-3, 17)
                wheel = wt.POINT(23, 31)
                require(convert(hwnd, ctypes.byref(move)) and convert(hwnd, ctypes.byref(wheel)), 'unreadable client origin')
                dpi = dpi_for_window(hwnd)
                require(dpi > 0, 'unreadable window DPI')
                deliver(0x0200, 0, -3, 17)
                deliver(0x020A, (-120 & 0xffff) << 16, wheel.x, wheel.y)
                after = sample(2)
            finally:
                awareness(previous)
            packets = delta(before, after)
            def at(kind, client, screen, amount):
                hits = [p['seq'] for p in packets if p['kind'] == kind and (p['clientX'], p['clientY']) == client
                        and (p['screenX'], p['screenY']) == screen and p['delta'] == amount and p['mapped']
                        and p['dpi'] == dpi and not p['left'] and not p['right']]
                require(len(hits) == 1, f'missing or ambiguous {kind} message at this receiver: {packets}')
                return hits[0]
            require(at('move', (-3, 17), (move.x, move.y), 0) < at('wheel', (23, 31), (wheel.x, wheel.y), -120),
                    'wrong message order')
            require(before['buttonClicks'] == after['buttonClicks'] == 0 and after['scrollExtent'] > 0,
                    'missing scrollable target or unexpected click')
            command(root, 3, 'exit')
            require(process.wait(timeout=10) == 0, 'fixture did not exit normally')
            print(f'Pointer witness: client/screen signed pixels, DPI={dpi}, negative wheel delta, ordered own-window messages, no button action, normal exit')
        finally:
            if process.poll() is None:
                command(root, 4, 'exit')
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    process.wait(timeout=5)


if __name__ == '__main__':
    check(sys.argv[1])
