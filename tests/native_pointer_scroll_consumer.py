"""Compare one installed provider action with the owned WPF receiver."""

import asyncio
import json
import os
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


def require_click_effect(before, after, applied):
    require(after['buttonClicks'] == before['buttonClicks'] + int(applied), 'unexpected button activation count')
    require(not delta(before, after), 'provider click generated a pointer message')
    require(match_offsets(after, {k: before[k] for k in ('scrollOffset', 'horizontalOffset')}), 'click changed the viewport')


async def click_cases(wire, sample, previous, side):
    cases = [({'automation_id': 'PointerTarget'}, True)]
    if side == 'candidate':
        cases += [({'automation_id': 'MissingPointerButton'}, False),
                  ({'automation_id': 'PointerScroll'}, False),
                  ({'automation_id': 'PointerAmbiguous'}, False),
                  ({'automation_id': 'PointerTarget', 'name': 'Different control'}, False)]
    calls = []
    initial_count = previous['buttonClicks']
    for args, applied in cases:
        reply = await call(wire, 'ui_click', args)
        calls.append(reply)
        if applied:
            require(not reply.error and reply.body == {'clicked': True, 'automationId': 'PointerTarget', 'method': 'InvokePattern'},
                    f'provider click did not return the released result: {reply.body}')
        else:
            require(reply.error, f'invalid click accepted: {args}')
        after = await sample()
        if applied:
            async with asyncio.timeout(3):
                while after['buttonClicks'] == previous['buttonClicks']:
                    after = await sample()
        else:
            require_click_effect(previous, after, False)
            after = await sample()
        require_click_effect(previous, after, applied)
        previous = after
    return {'result': calls[0].body, 'buttonActivations': previous['buttonClicks'] - initial_count}, calls


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, profile, action='scroll'):
    require(framework == 'wpf' and directory != decoy_dir, 'wrong owned fixture or foreign witness')
    recorder = Recorder(framework, side, profile)
    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                         'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory)},
                         'pre_build': False, 'stop_at_entry': False})
    require(not started.error and started.body.get('success') is True, 'could not start the owned scroll fixture')
    bound = await wait_for_phase(Oracle(directory), 'main', required=('main',), next_request=wire.next_id)
    decoy = DecoyOracle(decoy_dir)
    witness = await decoy.bracket()
    witness_log(decoy_dir, 'before-' + action, witness[1], next_request=wire.next_id)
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
        witness_log(directory, action + '-sample', reading, next_request=wire.next_id)
        return reading

    previous = await sample()
    if action == 'click':
        require(profile == 'primary', 'provider click evidence requires the packaged path')
        data, calls = await click_cases(wire, sample, previous, side)
        after = require_fresh_pair(witness, await decoy.bracket(), bound)
        witness_log(decoy_dir, 'after-click', after, next_request=wire.next_id)
        recorder.record('tool:ui_click', 'the WPF receiver observed one activation without input', data, calls)
        return recorder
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
    action = os.environ.get('PARITY_POINTER_CASE', 'scroll')
    from .native_owned_drag_consumer import DRIFT_CASE
    from .native_owned_hover_consumer import CASE as HOVER_CASE

    require(action in ('scroll', 'click', 'physical-click', 'element-gestures', 'owned-drag', DRIFT_CASE, HOVER_CASE),
            'unknown pointer provider case')
    if action == 'physical-click':
        from .native_physical_click_consumer import journey as physical_click

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'the physical click proof requires the installed primary profile')
        run('NCD-031', ('ui_click_at',), physical_click, candidate_slice='physical-click')
    elif action in ('owned-drag', DRIFT_CASE):
        from .native_owned_drag_consumer import TOOL as drag_tool, journey as owned_drag

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'owned drag requires the installed primary profile')
        run('NCD-031', (drag_tool,), partial(owned_drag, modifier_drift=action == DRIFT_CASE), candidate_slice=action)
    elif action == HOVER_CASE:
        from .native_owned_hover_consumer import TOOL as hover_tool, journey as owned_hover

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'owned hover requires the installed primary profile')
        run('NCD-031', (hover_tool,), owned_hover, candidate_slice=HOVER_CASE)
    elif action == 'element-gestures':
        from .native_element_gesture_consumer import TOOLS, journey as element_gestures

        require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'element gestures require the installed primary profile')
        run('NCD-031', TOOLS, element_gestures, candidate_slice='element-gestures')
    else:
        if action == 'click':
            require(os.environ.get('PARITY_READ_PROFILE') == 'primary', 'the click comparison must select the packaged path')
        run('NCD-031', ('ui_click' if action == 'click' else TOOL,), partial(journey, profile='primary', action=action),
            fallback=partial(journey, profile='fallback', action=action))
