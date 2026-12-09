"""Calibrate raw kernel file-create times against independent, owned opens."""

import argparse
import asyncio
import ctypes
import json
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import cast

NS_PER_SECOND = 1_000_000_000


def creation_filetime(pid):
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    open_process = kernel.OpenProcess
    open_process.argtypes, open_process.restype = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32), ctypes.c_void_p
    close_handle = kernel.CloseHandle
    close_handle.argtypes, close_handle.restype = (ctypes.c_void_p,), ctypes.c_int
    read = kernel.GetProcessTimes
    read.argtypes = (ctypes.c_void_p, *(ctypes.POINTER(ctypes.c_uint64),) * 4)
    read.restype = ctypes.c_int
    handle = open_process(0x1000, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        times = [ctypes.c_uint64() for _ in range(4)]
        if not read(handle, *(ctypes.byref(value) for value in times)):
            raise ctypes.WinError(ctypes.get_last_error())
        return times[0].value
    finally:
        if not close_handle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def calibrate_record(row, pid, birth, intervals):
    if (row['kind'], row['pid'], row['birth'], row['stopped']) != ('completed', pid, birth, True):
        raise ValueError('The observer did not stop the exact peer and trace custody.')
    if any(row[name] != 0 for name in ('EventsLost', 'LogBuffersLost', 'RealTimeBuffersLost', 'sourceEventsLost')):
        raise ValueError('The real-time trace lost events.')
    frequency = row['frequency']
    result = {}
    for phase, (start, end) in intervals.items():
        packet = row[phase]
        if packet['Pid'] != pid or packet['Tid'] <= 0 or packet['Qpc'] <= 0:
            raise ValueError(f'The {phase} event does not identify the original process and thread.')
        observed = packet['Qpc'] * NS_PER_SECOND // frequency
        if not start <= observed <= end:
            raise ValueError(f'The {phase} event is not inside its independent open interval.')
        result[phase] = observed
    if result['before'] >= result['after']:
        raise ValueError('The two actual create events are not ordered.')
    return result


@asynccontextmanager
async def watch_created_files(executable, pid, birth, paths, output):
    with output.open('xb') as stderr:
        peer = await asyncio.create_subprocess_exec(executable, str(pid), str(birth), *map(str, paths.values()),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr,
            env={**os.environ, 'NCD044_FILE_OPEN_CLOCK': '1'})
        request = cast(asyncio.StreamWriter, peer.stdin)
        evidence = cast(asyncio.StreamReader, peer.stdout)
        stopped = False

        async def send_stop():
            nonlocal stopped
            stopped = True
            request.write(b'stop\n')
            await request.drain()
            request.close()

        async def finish():
            async with asyncio.timeout(12):
                await send_stop()
                result = json.loads(await evidence.readline())
                if await evidence.read() or await peer.wait():
                    raise ValueError('The original observer did not exit cleanly.')
                return result

        try:
            async with asyncio.timeout(10):
                ready = json.loads(await evidence.readline())
                if (ready['kind'], ready['pid'], ready['birth'], ready['paths']) != (
                        'ready', pid, birth, list(map(str, paths.values()))):
                    raise ValueError('The observer is not ready for the original peer and paths.')
            yield ready, finish
        finally:
            if not stopped and peer.returncode is None:
                try:
                    await send_stop()
                except (BrokenPipeError, ConnectionResetError):
                    request.close()
            if peer.returncode is None:
                async with asyncio.timeout(95):
                    await peer.wait()


async def calibrate(executable, root):
    pid = os.getpid()
    birth = creation_filetime(pid)
    paths = {phase: root / f'{phase}.json' for phase in ('before', 'after')}
    for phase, path in paths.items():
        path.write_text(json.dumps({'owned': phase}), encoding='utf-8')
    with (root / 'observer.stderr').open('xb') as stderr:
        peer = await asyncio.create_subprocess_exec(executable, str(pid), str(birth), *map(str, paths.values()),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=stderr)
        request = cast(asyncio.StreamWriter, peer.stdin)
        evidence = cast(asyncio.StreamReader, peer.stdout)
        stop_sent = False
        brackets = {}
        retained = {}
        try:
            async with asyncio.timeout(20):
                ready = retained['ready'] = json.loads(await evidence.readline())
                if (ready['kind'], ready['pid'], ready['birth']) != ('ready', pid, birth):
                    raise ValueError('The observer is not ready for the original peer.')
                outsider = await asyncio.create_subprocess_exec(sys.executable, '-c',
                    'from pathlib import Path; import sys; Path(sys.argv[1]).read_bytes()', str(paths['after']))
                try:
                    async with asyncio.timeout(5):
                        if await outsider.wait():
                            raise ValueError('The separate-PID control could not read the test input.')
                finally:
                    if outsider.returncode is None:
                        outsider.kill()
                        await outsider.wait()
                for phase, path in paths.items():
                    started = time.perf_counter_ns()
                    with path.open('rb') as source:
                        payload = source.read()
                    brackets[phase] = (started, time.perf_counter_ns())
                    if json.loads(payload) != {'owned': phase}:
                        raise ValueError('The independent reader did not read the original bytes.')
                stop_sent = True
                request.write(b'stop\n')
                await request.drain()
                request.close()
                result = retained['result'] = json.loads(await evidence.readline())
                if await evidence.read() or await peer.wait():
                    raise ValueError('The original observer did not exit cleanly.')
                retained['eventNs'] = calibrate_record(result, pid, birth, brackets)
                if result['frequency'] != ready['frequency']:
                    raise ValueError('The recorded clock frequency drifted.')
        finally:
            if not stop_sent and peer.returncode is None:
                try:
                    request.write(b'stop\n')
                    await request.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                request.close()
            retained['independentOpenIntervals'] = brackets
            (root / 'calibration.json').write_text(json.dumps(retained, indent=2), encoding='utf-8')
            if peer.returncode is None:
                async with asyncio.timeout(95):
                    await peer.wait()
    print('Real FileIo Create events match both original owned opens on the absolute QPC clock; no session or data loss.')


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('observer', type=Path)
    args = p.parse_args()
    env = os.environ
    if (os.name, env.get('GITHUB_EVENT_NAME'), env.get('GITHUB_REPOSITORY'), env.get('RUNNER_ENVIRONMENT'),
        env.get('GITHUB_JOB'), env.get('NCD044_FILE_OPEN_CLOCK')) != (
        'nt', 'workflow_dispatch', 'thebtf/netcoredbg-mcp', 'github-hosted', 'smoke-file-open-clock', '1'):
        raise ValueError('Calibration requires the dedicated isolated Windows runner.')
    root = Path(env['RUNNER_TEMP']) / f"ncd044-open-clock-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"
    root.mkdir()
    exe = args.observer.resolve(strict=True)
    if not exe.is_relative_to(Path(env['RUNNER_TEMP']).resolve(strict=True)):
        raise ValueError('Expected a freshly built witness under the hosted runner scratch.')
    asyncio.run(calibrate(exe, root))


if __name__ == '__main__':
    main()
