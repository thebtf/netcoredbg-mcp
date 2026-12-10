"""Prove one installed hover moves over the owned WPF target without a click or focus change."""

import asyncio
import json

from .installed_python_reference import REFERENCE
from .native_physical_click_consumer import DesktopWitness, SIGNATURE
from .native_pointer_witness_check import command, delta
from .native_window_discovery_consumer import (
    DecoyOracle, ObservationError, Oracle, Recorder, call, require, wait_for_phase, witness_log,
)

TOOL = 'ui_hover'
CASE = 'owned-hover'
TARGET = 'PointerTarget'
FOCUS = 'PointerHoverFocus'
ROOT = 'DiscoveryMainWindow'
QUALIFICATION_TIMEOUT_MS = 4000
DEADLINE_CASE = 'deadline-before-move'
# The bridge reserves 50 ms for settling before it will move the pointer.
DEADLINE_ARGUMENTS = {'automation_id': TARGET, 'root_id': ROOT, 'timeout_ms': 25}


def require_no_input(before, after):
    require(before['buttonClicks'] == after['buttonClicks'] and before['focus'] == after['focus'] and
            before['focusChanges'] == after['focusChanges'] and
            all(row['kind'] == 'move' and not row['left'] and not row['right'] and row['signature'] != SIGNATURE
                for row in delta(before, after)), 'a refused or foreign receiver saw input or a focus change')


def require_deadline_refusal(reply, before, after):
    result = reply.body
    timeout = DEADLINE_ARGUMENTS['timeout_ms']
    elapsed, required = result.get('elapsedMs'), result.get('requiredRemainingMs')
    phase = result.get('phase')
    require(
        reply.name == TOOL and reply.arguments == DEADLINE_ARGUMENTS and not reply.error and
        result.get('status') == 'BLOCKED' and
        result.get('pointerMutationState') == 'not_started' and
        result.get('timeoutMs') == timeout and result.get('requested') == {'timeoutMs': timeout} and
        type(required) is int and (
            phase in ('resolve_root', 'resolve_target', 'validate_target') and required == 0 or
            phase == 'move_pointer' and required > 0
        ) and type(elapsed) is int and elapsed >= 0 and elapsed + required >= timeout and
        result.get('remainingMs') == max(0, timeout - elapsed),
        'hover did not report a pre-mutation deadline refusal',
    )
    cursor = before['cursor']
    require(
        cursor is not None and cursor == after['cursor'] != before['buttonPoint'] and
        before['mouseOverTarget'] is after['mouseOverTarget'] is False and
        before['foregroundHwnd'] == after['foregroundHwnd'] == before['hwnd'] and
        all((row['screenX'], row['screenY']) == (cursor['x'], cursor['y'])
            for row in delta(before, after)),
        'hover deadline changed the actual pointer or foreground',
    )
    require_no_input(before, after)


async def wait_for_hover_origin(read, *, origin, hwnd, unsettled):
    async with asyncio.timeout(3):
        while True:
            row = await read()
            require(row['cursor'] == origin and row['foregroundHwnd'] == hwnd and row['focus'] == FOCUS,
                    'the parked cursor or original hover focus changed')
            if row['mouseOverTarget'] is False:
                return row
            require(row['mouseOverTarget'] is True, 'the receiver did not report its WPF hover state')
            unsettled(row)


def require_hover_state(before, after, point):
    require(before['cursor'] is not None and before['cursor'] != point == after['cursor'] and
            before['mouseOverTarget'] is False and after['mouseOverTarget'] is True,
            'the real pointer did not move onto the WPF target')
    require(before['foregroundHwnd'] == after['foregroundHwnd'] == before['hwnd'] and
            bool(before['focus']) and before['focus'] == after['focus'] and before['buttonClicks'] == after['buttonClicks'] and
            before['focusChanges'] == after['focusChanges'],
            'the receiver saw a click or focus/foreground change')


def hover_packets(before, after):
    packets = delta(before, after)
    require(all(row['kind'] == 'move' and not row['left'] and not row['right'] for row in packets),
            'hover delivered button or wheel input')
    return packets


def require_hover_endpoint(row, point, *, client, dpi, before, after):
    require(row['mapped'] and (row['screenX'], row['screenY']) == (point['x'], point['y']) and
            (row['clientX'], row['clientY']) == client and row['dpi'] == dpi == before['dpi'] == after['dpi'] > 0,
            'the observed move had the wrong screen point, client mapping or DPI')


def require_hover(before, after, point, *, client, dpi):
    require_hover_state(before, after, point)
    moves = [row for row in hover_packets(before, after) if row['signature'] == SIGNATURE]
    require(len(moves) == 1, 'the original receiver did not observe exactly one signed move')
    require_hover_endpoint(moves[0], point, client=client, dpi=dpi, before=before, after=after)
    return moves[0]


def require_released_hover(before, after, point, *, client, dpi):
    """The frozen bridge sets the cursor, then sends a zero-delta marker.

    When that marker never reaches the receiver the real motion is still there, so an
    exact endpoint move from the original outside point may stand in for it. The native
    path never accepts that substitution.
    """
    require_hover_state(before, after, point)
    origin = (before['cursor']['x'], before['cursor']['y'])
    endpoint = (point['x'], point['y'])
    reached = signed = None
    for row in hover_packets(before, after):
        signature = row['signature']
        position = (row['screenX'], row['screenY'])
        require(signature in (0, SIGNATURE), 'the receiver observed a foreign signed move')
        if signature == 0 and position == origin and reached is None:
            continue
        require(position == endpoint, 'a move drifted away from the observed endpoint')
        require_hover_endpoint(row, point, client=client, dpi=dpi, before=before, after=after)
        if signature == SIGNATURE:
            require(signed is None, 'the original receiver observed repeated signed moves')
            signed = row
        reached = row
    if reached is None:
        raise ObservationError('the released receiver never observed the endpoint')
    return signed if signed is not None else reached


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, qualify=False):
    require(framework == 'wpf' and directory != decoy_dir and
            (side == 'candidate' or side == 'reference' and qualify), 'wrong hover fixture cell')
    catalog, _, _ = await wire.catalog('tools/list', 'tools', 'name')
    reference = json.loads((REFERENCE / 'catalog.json').read_bytes())['catalog']['tools'][TOOL]
    require(all(catalog[TOOL][key] == reference[key] for key in ('inputSchema', 'annotations')), 'hover public descriptor changed')
    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                         'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory),
                                 'NATIVE_DISCOVERY_OWNED_HOVER': '1'},
                         'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False})
    require(not started.error and started.body.get('success') is True, 'could not start the owned hover receiver')
    bound = await wait_for_phase(Oracle(directory), 'main', required=('main',), next_request=wire.next_id)
    decoy = DecoyOracle(decoy_dir)
    recorder = Recorder(framework, side, 'primary')
    sequence = 0
    calls = []

    async def read_sample():
        nonlocal sequence
        sequence += 1
        command(directory, sequence, 'pointer-sample')
        async with asyncio.timeout(10):
            while True:
                try:
                    row = json.loads((directory / 'pointer.json').read_bytes())
                    if row['seq'] == sequence:
                        break
                except (FileNotFoundError, PermissionError):
                    pass
                await asyncio.sleep(.05)
        require((row['pid'], row['processStartTicks'], row['hwnd']) ==
                (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'wrong owned hover lifetime or root')
        return row

    def record_sample(mark, row):
        witness_log(directory, mark, row, next_request=wire.next_id)

    async def sample(mark):
        row = await read_sample()
        record_sample(mark, row)
        return row

    async def foreign(mark):
        _, row = await decoy.bracket()
        witness_log(decoy_dir, mark, row, next_request=wire.next_id)
        require((row['pid'], row['processStartTicks'], row['handle']) ==
                (row['pointer']['pid'], row['pointer']['processStartTicks'], row['pointer']['hwnd']), 'wrong foreign hover receiver')
        return row

    def unchanged_decoy(before, after):
        require(after['sampledSeq'] == before['sampledSeq'] + 1 and
                all(before['events'][k] == after['events'][k] for k in ('key', 'mouse', 'invoke')),
                'the foreign receiver changed or did not supply a fresh sample')
        require_no_input(before['pointer'], after['pointer'])

    with DesktopWitness() as desktop:
        state = await sample('initial')
        own, pid = int(state['hwnd']), state['pid']
        require(desktop.owner(own) == pid, 'the foreground target is not owned')
        if desktop.foreground() != own:
            foreground = await call(wire, 'ui_bring_to_front', {})
            require(not foreground.error and foreground.body['activated'] is True, 'could not establish fixture foreground')
        async with asyncio.timeout(3):
            while state['focus'] != FOCUS or int(state['foregroundHwnd']) != own:
                state = await sample('await-initial-focus')
        point = state['buttonPoint']
        require(point and desktop.hit(point) == (own, pid), 'the initial WPF button is covered')
        origin = {'x': point['x'] + round(90 * state['dpi'] / 96), 'y': point['y']}
        require(desktop.hit(origin) == (own, pid), 'cursor setup would enter a foreign window')
        require(desktop.user.SetPhysicalCursorPos(origin['x'], origin['y']), 'could not place the initial cursor beside the hover target')
        decoy_identity = await foreign('hover/decoy')
        cover, cover_pid = int(decoy_identity['handle']), decoy_identity['pid']
        require(cover != own and cover_pid != pid and desktop.owner(cover) == cover_pid, 'decoy is not independent')

        async def parked(mark):
            row = await wait_for_hover_origin(read_sample, origin=origin, hwnd=str(own),
                                              unsettled=lambda state: record_sample(mark + '/parking', state))
            record_sample(mark + '/before', row)
            return row

        async def hover(mark, selector, resolved):
            before = await parked(mark)
            other = await foreign(mark + '/before')
            timeout = QUALIFICATION_TIMEOUT_MS if qualify else 5000
            reply = await call(wire, TOOL, {**selector, 'root_id': ROOT, 'timeout_ms': timeout})
            calls.append(reply)
            result = reply.body
            require(not reply.error and result.get('status') == 'PASS' and result.get('pointerMutationState') == 'moved' and
                    result.get('resolvedSelector') == resolved and result.get('matchCount') == 1 and
                    result.get('targetRootHwnd') == own and result.get('targetProcessId') == pid and
                    result.get('foregroundHwndBefore') == result.get('foregroundHwndAfter') == own and
                    result.get('foregroundVerified') is True and result.get('focusUnchanged') is True and
                    result['focusBefore']['automationId'] == result['focusAfter']['automationId'] == FOCUS and
                    result['target']['automationId'] == TARGET and result.get('hitRelation') in ('self', 'descendant') and
                    result.get('underPointer') is True and result.get('hovered') is True and result.get('click') is False and
                    result.get('button') == 'none' and result.get('timeoutMs') == timeout,
                    f'hover returned incomplete receiver evidence: {reply.response}')
            actual = result['actualPointer']
            require(actual == result['requestedPoint'] and desktop.hit(actual) == (own, pid) and
                    all(abs(actual[axis] - point[axis]) <= 1 for axis in ('x', 'y')), 'hover reported a different physical control point')
            after = await sample(mark + '/after')
            async with asyncio.timeout(3):
                while not after['mouseOverTarget'] or after['lastSequence'] == before['lastSequence']:
                    after = await sample(mark + '/after')
            client, dpi = desktop.local(own, actual)
            # Bracketing the decoy first keeps both receiver journals when the target comparison fails.
            after_foreign = await foreign(mark + '/after')
            packet = (require_released_hover if side == 'reference' else require_hover)(
                before, after, actual, client=client, dpi=dpi)
            unchanged_decoy(other, after_foreign)

            require(desktop.user.SetPhysicalCursorPos(origin['x'], origin['y']), 'could not restore the original test point')
            return {'hwnd': own, 'pid': pid, 'birth': before['processStartTicks'], 'position': actual,
                    'dpi': dpi, 'packet': packet, 'focus': FOCUS}

        xpath = "//Button[@AutomationId='PointerTarget']"
        moves = {'hover': await hover('hover', {'xpath': xpath}, {'criterion': 'xpath', 'xpath': xpath})}
        if qualify:
            moves['automation-id'] = await hover('automation-id', {'automation_id': TARGET},
                                                 {'criterion': 'automationId', 'automationId': TARGET})
            moves['name-and-type'] = await hover('name-and-type', {'name': 'Pointer target', 'control_type': 'Button'},
                                                 {'criterion': 'name+controlType', 'name': 'Pointer target',
                                                  'controlType': 'Button'})

        if side == 'reference':
            recorder.record('tool:' + TOOL, 'the released bridge moved over the original WPF receiver',
                            {'moves': moves}, calls)
            return recorder

        async def refuse(mark, selector, reason):
            start, foreign_before = await parked(mark), await foreign(mark + '/before')
            refused = await call(wire, TOOL, selector)
            calls.append(refused)
            end = await sample(mark + '/after')
            foreign_after = await foreign(mark + '/after')
            require(not refused.error and refused.body.get('status') == 'BLOCKED' and
                    refused.body.get('pointerMutationState') == 'not_started' and reason in refused.body.get('reason', '').lower(),
                    f'{mark}: not a pre-dispatch refusal: {refused.response}')
            require(start['cursor'] == end['cursor'] == origin and start['foregroundHwnd'] == end['foregroundHwnd'] == str(own),
                    'a blocked hover moved the real pointer or changed foreground')
            require_no_input(start, end)
            if mark == DEADLINE_CASE:
                require_deadline_refusal(refused, start, end)
            unchanged_decoy(foreign_before, foreign_after)

        if qualify:
            require(desktop.hit(point) == (own, pid) and desktop.foreground() == own,
                    'the deadline probe did not have an uncovered foreground target')
            await refuse(DEADLINE_CASE, DEADLINE_ARGUMENTS, 'hover deadline')
        await refuse('ambiguous', {'automation_id': 'PointerAmbiguous', 'name': 'Ambiguous pointer target 1'}, 'ambiguous')
        left, top = desktop.location(cover)
        desktop.place(cover, cover_pid, point['x'] - 70, point['y'] - 70, -1)
        try:
            require(desktop.hit(point) == (cover, cover_pid) and desktop.foreground() == own, 'the nonactivating decoy did not cover the target')
            await refuse('covered', {'automation_id': TARGET}, 'covered')
        finally:
            desktop.place(cover, cover_pid, left, top, -2)
    evidence = {**moves['hover'], 'refusals': ['ambiguous', 'covered']}
    if qualify:
        evidence['moves'] = moves
        evidence['refusals'].append(DEADLINE_CASE)
    recorder.record('tool:' + TOOL, 'the owned WPF receiver saw signed moves without keyboard focus or click effects',
                    evidence, calls)
    return recorder
