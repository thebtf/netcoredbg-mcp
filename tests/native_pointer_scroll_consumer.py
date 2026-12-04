"""Compare one installed MCP scroll route with the WPF receiver, never the desktop pointer."""

import asyncio
import json
from functools import partial
from math import isclose, isfinite

from .native_pointer_witness_check import command, delta
from .native_window_discovery_consumer import (
    DecoyOracle, Oracle, Recorder, call, require, require_fresh_pair, wait_for_phase, witness_log,
)
from .native_window_read_pair import run

TOOL = 'ui_scroll'
CONTROL = 'PointerScroll'
AXES = {
    'up': ('scrollOffset', 'scrollExtent', 'scrollViewport', -1),
    'down': ('scrollOffset', 'scrollExtent', 'scrollViewport', 1),
    'left': ('horizontalOffset', 'horizontalExtent', 'horizontalViewport', -1),
    'right': ('horizontalOffset', 'horizontalExtent', 'horizontalViewport', 1),
}


def expected_scroll(before, direction, amount):
    key, extent, page, sign = AXES[direction]
    return {name: max(0, min(before[extent], before[key] + sign * before[page] * amount))
            if name == key else before[name] for name in ('scrollOffset', 'horizontalOffset')}


def match_offsets(sample, expected):
    return all(isclose(sample[key], value, rel_tol=0, abs_tol=.5) for key, value in expected.items())


def require_effect(before, after, direction=None, amount=0):
    expected = expected_scroll(before, direction, amount) if direction else {
        k: before[k] for k in ('scrollOffset', 'horizontalOffset')
    }
    require(match_offsets(after, expected), f'wrong page displacement: {expected}')
    require(not any(row['kind'] != 'move' for row in delta(before, after)) and
            after['buttonClicks'] == before['buttonClicks'], 'unexpected input or click reached the fixture')
    require(all(before[key] == after[key] for key in ('scrollExtent', 'scrollViewport', 'horizontalExtent', 'horizontalViewport')),
            'the scroll provider changed dimensions while the receiver was being observed')


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, profile):
    require(framework == 'wpf' and directory != decoy_dir, 'wrong owned fixture or foreign witness')
    recorder = Recorder(framework, side, profile)
    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                         'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory)},
                         'pre_build': False, 'stop_at_entry': False})
    require(not started.error and started.body.get('success') is True, 'could not start the owned scroll fixture')
    bound = await wait_for_phase(Oracle(directory), 'main', required=('main',), next_request=wire.next_id)
    decoy = DecoyOracle(decoy_dir)
    witness = await decoy.bracket()
    witness_log(decoy_dir, 'before-scroll', witness[1], next_request=wire.next_id)
    sequence = 0

    async def sample():
        nonlocal sequence
        sequence += 1
        command(directory, sequence, 'pointer-sample')
        async with asyncio.timeout(10):
            while True:
                try:
                    reading = json.loads((directory / 'pointer.json').read_bytes())
                    if reading.get('seq') == sequence:
                        break
                except (FileNotFoundError, PermissionError):
                    pass
                await asyncio.sleep(.05)
        require((reading['pid'], reading['processStartTicks'], reading['hwnd']) ==
                (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'wrong fixture lifetime or root')
        for key in {part for axis in AXES.values() for part in axis[:3]}:
            require(type(reading[key]) in (int, float) and isfinite(reading[key]) and reading[key] >= 0,
                    f'missing or invalid scroll observation {key}')
        witness_log(directory, 'scroll-sample', reading, next_request=wire.next_id)
        return reading

    previous = await sample()
    require(previous['scrollOffset'] == previous['horizontalOffset'] == 0 and
            previous['scrollExtent'] > 3 * previous['scrollViewport'] > 0 and
            previous['horizontalExtent'] > previous['horizontalViewport'] > 0, 'not a fresh, scrollable two-axis fixture')
    calls = []
    cases = [({'automation_id': CONTROL}, 'down', 3)]
    if side == 'candidate':
        cases += [({'automation_id': CONTROL, 'direction': d, 'amount': n}, d, n)
                  for d, n in (('up', 3), ('up', 1), ('right', 1), ('left', 1))]
        cases += [({'automation_id': name, **extra}, None, 0) for name, extra in
                  (('MissingPointerScroll', {}), ('PointerTarget', {}), (CONTROL, {'direction': 'diagonal'}))]
    default = None
    for args, direction, amount in cases:
        reply = await call(wire, TOOL, args)
        calls.append(reply)
        if reply.error:
            require(side == 'reference' or direction is None, f'native scroll refused {args}: {reply.error}')
            direction = None
        else:
            require(direction is not None, f'invalid scroll accepted: {args}')
            require(reply.body == {'scrolled': True, 'direction': direction, 'amount': amount},
                    f'unexpected scroll reply: {reply.body}')
        after = await sample()
        if direction is not None:
            expected = expected_scroll(previous, direction, amount)
            async with asyncio.timeout(3):
                while not match_offsets(after, expected):
                    after = await sample()
        else:
            require_effect(previous, after)
            after = await sample()
        require_effect(previous, after, direction, amount)
        if default is None:
            default = {'error': reply.error, 'result': reply.body if not reply.error else None,
                       'movedDown': after['scrollOffset'] > previous['scrollOffset']}
        previous = after
    after = require_fresh_pair(witness, await decoy.bracket(), bound)
    witness_log(decoy_dir, 'after-scroll', after, next_request=wire.next_id)
    recorder.record('tool:' + TOOL, 'the WPF receiver observed the actual scroll offset after each call', default, calls)
    return recorder


if __name__ == '__main__':
    run('NCD-031', (TOOL,), partial(journey, profile='primary'), fallback=partial(journey, profile='fallback'))
