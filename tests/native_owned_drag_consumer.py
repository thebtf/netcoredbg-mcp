"""Exercise the installed owned drag through MCP on the isolated WPF worker."""

import asyncio
import json
from ctypes import c_size_t, c_ubyte, c_uint32

from .installed_python_reference import REFERENCE
from .native_physical_click_consumer import SIGNATURE, DesktopWitness
from .native_pointer_witness_check import command, delta
from .native_window_discovery_consumer import DecoyOracle, Oracle, Recorder, call, require, wait_for_phase, witness_log

TOOL = 'ui_drag'
DRIFT_CASE = 'drag-modifier-drift'
EXTERNAL_SIGNATURE = 0x4E434458
LEFT_CTRL, RIGHT_CTRL = 0xA2, 0xA3
SELECTORS = {'from_automation_id': 'OwnedDragSource', 'to_automation_id': 'OwnedDragTarget'}


def require_catalog(catalog):
    frozen = json.loads((REFERENCE / 'catalog.json').read_bytes())['catalog']['tools'][TOOL]
    require(catalog[TOOL]['inputSchema'] == frozen['inputSchema'] and
            catalog[TOOL]['annotations'] == frozen['annotations'], 'ui_drag public schema changed')


def position(packet):
    return {'x': packet['screenX'], 'y': packet['screenY']}


def require_drag_response(answer, start, end):
    body = answer.body
    require(not answer.error and body.get('dragged') is True and
            [body.get(key) for key in ('x1', 'y1', 'x2', 'y2')] == [start['x'], start['y'], end['x'], end['y']] and
            body.get('final_pointer') == end and body['steps'] == len(body['path_points']) - 1 and
            body['duration_ms'] >= answer.arguments.get('speed_ms', 200), f'drag operation did not complete: {answer.response}')


def require_no_input(before, after):
    require(all(row['kind'] == 'move' and not row['left'] and row['signature'] != SIGNATURE
                for row in delta(before, after)) and before['drag'] == after['drag'],
            'a drag packet or effect reached a refused/foreign receiver')


def released_motion(held, route):
    remaining = iter(route)
    next(remaining)
    previous = None
    saw_interior = False
    for point in held:
        if point != previous and point not in remaining:
            return False
        saw_interior |= point != route[-1]
        previous = point
    return saw_interior and previous == route[-1]


def require_drag(before, after, *, control, route, local, external_ctrl=False, reference=False):
    old, new = before['drag'], after['drag']
    packets = delta(before, after)
    events = [row for row in packets if row['kind'] != 'move' or row['left']]
    require(len(events) >= 2 and [r['kind'] for r in events] == ['left-down', *['move'] * (len(events) - 2), 'left-up'],
            'expected one signed press/move/release sequence')
    require(position(events[0]) == old['start'], 'wrong physical start point')
    signed = [row for row in packets if row['signature'] == SIGNATURE]
    down, up = events[0]['seq'], events[-1]['seq']
    require(all(row in events or row['kind'] == 'move' and row['seq'] < down and position(row) == old['start']
                for row in signed) and not any(row['seq'] > up and row['signature'] == SIGNATURE for row in packets),
            'extra signed input outside the drag')
    for i, row in enumerate(events):
        client, dpi = local(position(row))
        # The frozen bridge uses SetCursorPos followed by a signed zero-motion event.
        signed_or_released_motion = row['signature'] == SIGNATURE or (
            reference and row['kind'] == 'move' and row['signature'] == 0)
        require(row['mapped'] and (row['clientX'], row['clientY']) == client and
                row['dpi'] == dpi == before['dpi'] == after['dpi'] > 0 and signed_or_released_motion and
                row['left'] == (i < len(events) - 1) and not row['right'] and row['control'] == control,
                f'wrong drag attribution, modifier state or physical coordinates: {row}')
    keys = [p for p in new['keyPackets'] if p['seq'] > old['keyCount']]
    expected_keys = [(SIGNATURE, True), (SIGNATURE, False)] if control else []
    if external_ctrl:
        expected_keys.insert(1, (EXTERNAL_SIGNATURE, True))
    require([row['seq'] for row in keys] == list(range(old['keyCount'] + 1, new['keyCount'] + 1)) and
            [(row['signature'], row['down']) for row in keys] == expected_keys and
            all(row['key'] in (0x11, RIGHT_CTRL if row['signature'] == EXTERNAL_SIGNATURE else LEFT_CTRL) for row in keys),
            'the receiver did not see exactly the owned Ctrl press and release and the expected external input')
    require(not new['captured'] and not new['threshold'], 'the receiver retained drag state after release')
    held = [position(row) for row in events[1:-1]]
    if route is None:
        require(position(events[-1]) == (held or [old['start']])[-1] != old['end'] and
                new['drops'] == old['drops'] and new['targetContent'] == old['targetContent'] and new['effect'] == old['effect'],
                'a cancelled gesture moved after release or changed the drop target')
    else:
        require(route[0] == old['start'] and route[-1] == position(events[-1]) == old['end'] and
                all(a['x'] < b['x'] and a['y'] == b['y'] for a, b in zip(route, route[1:])) and
                (released_motion(held, route) if reference else held == route[1:]),
                'the observed movement did not follow the admitted path between the real endpoints')
        require(new['drops'] == old['drops'] + 1 and new['effect'] == ('copy' if control else 'move') and
                new['targetContent'] == f"Token {new['drops']}", 'the WPF drop target did not change exactly once')
    return {'packets': events, 'keys': keys, 'receiver': new}


def require_drift_abort(before, after, *, local):
    proof = require_drag(before, after, control=True, route=None, local=local, external_ctrl=True)
    require([row['kind'] for row in proof['packets']] == ['left-down', 'left-up'],
            'the drag moved after the signed prefix and external Ctrl press')
    return proof


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, modifier_drift=False,
                  prompt_linked=False, paired=False):
    require(framework == 'wpf' and side in ('candidate', 'reference') and directory != decoy_dir, 'wrong owned drag fixture cell')
    catalog, _, _ = await wire.catalog('tools/list', 'tools', 'name')
    require_catalog(catalog)
    selectors = SELECTORS
    if prompt_linked:
        from .native_protocol_qualification_desktop import DRAG_LITERAL, locate

        render = await wire.call("prompts/get", {"name": "debug-gui"})
        locate(render, DRAG_LITERAL, "| Drag (threshold-safe) |")
        selectors = {"from_automation_id": "src", "to_automation_id": "dst"}
    recorder = Recorder(framework, side)
    decoy = DecoyOracle(decoy_dir)
    calls = []

    async def foreign(mark):
        _, row = await decoy.bracket()
        witness_log(decoy_dir, mark, row, next_request=wire.next_id)
        require((row['pid'], row['processStartTicks'], row['handle']) ==
                (row['pointer']['pid'], row['pointer']['processStartTicks'], row['pointer']['hwnd']), 'wrong drag decoy lifetime')
        return row

    def unchanged(a, b):
        require(b['sampledSeq'] == a['sampledSeq'] + 1 and
                all(a['events'][key] == b['events'][key] for key in ('key', 'mouse', 'invoke')), 'decoy saw input or a stale sample')
        require_no_input(a['pointer'], b['pointer'])

    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                         'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory),
                                 'NATIVE_DISCOVERY_OWNED_DRAG': '1',
                                 **({'NATIVE_DISCOVERY_PROMPT_DRAG': '1'} if prompt_linked else {})},
                         'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False})
    require(not started.error and started.body.get('success') is True, 'could not start the owned drag receiver')
    bound = await wait_for_phase(Oracle(directory), 'main', required=('main',), next_request=wire.next_id)
    sequence = 0

    async def sample(mark):
        nonlocal sequence
        sequence += 1
        command(directory, sequence, 'pointer-sample')
        async with asyncio.timeout(10):
            while True:
                try:
                    row = json.loads((directory / 'pointer.json').read_bytes())
                    if row.get('seq') == sequence:
                        break
                except (FileNotFoundError, PermissionError):
                    pass
                await asyncio.sleep(.02)
        require((row['pid'], row['processStartTicks'], row['hwnd']) ==
                (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'wrong owned drag receiver lifetime')
        witness_log(directory, mark, row, next_request=wire.next_id)
        return row

    with DesktopWitness() as desktop:
        def released():
            return not desktop.left_down() and all(desktop.user.GetAsyncKeyState(key) >= 0
                                                   for key in (0x02, 0x10, 0x11, 0x12, 0x5b, 0x5c))

        original = await sample('original')
        own, pid = int(original['hwnd']), original['pid']
        other = await foreign('decoy')
        cover = int(other['handle'])
        require(own != cover and pid != other['pid'] and desktop.owner(cover) == other['pid'], 'decoy is not a separate receiver')
        selected = await call(wire, 'ui_switch_window', {'automation_id': 'DiscoveryMainWindow'})
        require(not selected.error and selected.body.get('switched') is True, 'could not select original window')
        focused = await call(wire, 'ui_set_focus', {'automation_id': selectors['from_automation_id']})
        require(not focused.error and focused.body.get('focused') is True and desktop.foreground() == own and released(),
                'original drag receiver is not ready for physical input')
        calls.extend([selected, focused])
        source, target = original['drag']['start'], original['drag']['end']
        coords = {'from_x': source['x'], 'from_y': source['y'], 'to_x': target['x'], 'to_y': target['y']}
        require(desktop.hit(source) == desktop.hit(target) == (own, pid), 'endpoints did not hit the original window')

        async def refuse(args, mark):
            before, foreign_before = await sample(mark + '/before'), await foreign(mark + '/before')
            denied = await call(wire, TOOL, args)
            calls.append(denied)
            require(bool(denied.error) and 'unknown' not in (denied.error or '').lower(), f'{mark}: refusal was not known: {denied.response}')
            require_no_input(before, await sample(mark + '/after'))
            unchanged(foreign_before, await foreign(mark + '/after'))
            require(released() and desktop.foreground() == own, 'refusal altered physical input or foreground')

        def local(point):
            return desktop.local(own, point)

        async def drag(args, mark, control):
            before, foreign_before = await sample(mark + '/before'), await foreign(mark + '/before')
            answer = await call(wire, TOOL, args)
            calls.append(answer)
            after, foreign_after = await sample(mark + '/after'), await foreign(mark + '/after')
            buttons_released = released()
            require_drag_response(answer, source, target)
            proof = require_drag(before, after, control=control, route=answer.body['path_points'], local=local,
                                 reference=side == 'reference')
            unchanged(foreign_before, foreign_after)
            require(buttons_released, 'physical buttons or modifiers remained down')
            return proof

        if prompt_linked:
            tree = await call(wire, 'ui_get_window_tree', {'max_depth': 6})
            require(not tree.error, 'the original drag selector tree could not be observed')
            observed = await drag({**selectors, 'speed_ms': 200}, 'literal-drag', False)
            points = []
            for packet in observed['packets']:
                point = position(packet)
                client, dpi = local(point)
                points.append({'point': point, 'client': list(client), 'dpi': dpi})
            witness_log(directory, 'literal-drag/desktop', {'points': points, 'released': released()}, next_request=wire.next_id)
            return recorder

        if side == 'reference':
            if paired:
                await drag(coords, 'absolute-default', False)
            tree = await call(wire, 'ui_get_window_tree', {'max_depth': 6})
            require(not tree.error, 'released element cache could not be populated')
            modifiers = [' Ctrl ', 'ctrl'] if paired else ['ctrl']
            mark = 'cache-copy' if paired else 'released-cache'
            observed = await drag({**SELECTORS, 'speed_ms': 350, 'hold_modifiers': modifiers}, mark, True)
            if paired:
                await drag({'from_x': coords['from_x'], 'from_y': coords['from_y'],
                            'to_automation_id': SELECTORS['to_automation_id']}, 'absolute-to-cache', False)
            recorder.record('tool:' + TOOL, 'released drag delivered a copy with signed button and modifier transitions',
                            {'cache': observed}, calls)
            return recorder

        if modifier_drift:
            mark = DRIFT_CASE
            before, foreign_before = await sample(mark + '/before'), await foreign(mark + '/before')
            request = wire.next_id
            pending = asyncio.create_task(call(wire, TOOL, {**coords, 'speed_ms': 12_800, 'hold_modifiers': ['ctrl']}))
            key_event = desktop.user.keybd_event
            key_event.argtypes, key_event.restype = (c_ubyte, c_ubyte, c_uint32, c_size_t), None

            def physical_state():
                return {'leftButton': desktop.left_down(), 'leftCtrl': desktop.user.GetAsyncKeyState(LEFT_CTRL) < 0,
                        'rightCtrl': desktop.user.GetAsyncKeyState(RIGHT_CTRL) < 0}

            external_owed = False
            try:
                async with asyncio.timeout(7):
                    while True:
                        prefix = await sample(mark + '/watching')
                        require(not pending.done(), 'drag returned before observing a signed press')
                        if prefix['drag']['captured']:
                            break
                signed = [row for row in delta(before, prefix) if row['signature'] == SIGNATURE]
                keys = [row for row in prefix['drag']['keyPackets'] if row['seq'] > before['drag']['keyCount']]
                require(signed and signed[-1]['kind'] == 'left-down' and
                        all(position(row) == source for row in signed) and
                        [(row['signature'], row['down']) for row in keys] == [(SIGNATURE, True)] and
                        physical_state() == {'leftButton': True, 'leftCtrl': True, 'rightCtrl': False} and
                        desktop.foreground() == own, 'the signed, uncontaminated press at the source was not observed')
                key_event(RIGHT_CTRL, 0x1d, 0x01, EXTERNAL_SIGNATURE)
                external_owed = True
                answer = await pending
                calls.append(answer)
                error = answer.response.get('error', {}).get('message', '') or answer.error or ''
                require('outcome is unknown' in error.lower() and 'do not automatically retry' in error.lower(),
                        f'drag did not report physical uncertainty: {answer.response}')
                after = await sample(mark + '/after')
                state = physical_state()
                require(state == {'leftButton': False, 'leftCtrl': False, 'rightCtrl': True} and
                        desktop.foreground() == own, 'the product did not release only its own inputs')
                witness_log(directory, mark + '/desktop', state, next_request=wire.next_id)
                aborted = require_drift_abort(before, after, local=local)
                unchanged(foreign_before, await foreign(mark + '/after'))
            finally:
                if external_owed:
                    key_event(RIGHT_CTRL, 0x1d, 0x03, EXTERNAL_SIGNATURE)
                if not pending.done():
                    await wire.send(method='notifications/cancelled', params={'requestId': request})
                await asyncio.gather(pending, return_exceptions=True)
            async with asyncio.timeout(4):
                while not released():
                    await asyncio.sleep(.02)
            recovered = await drag({**coords, 'hold_modifiers': ['ctrl']}, mark + '/fresh-request', True)
            recorder.record('tool:' + TOOL, 'right Ctrl drift aborted an owned left-Ctrl drag before movement',
                            {'prefix': prefix, 'abort': aborted, 'desktopBeforeExternalUp': state, 'freshRequest': recovered}, calls)
            return recorder

        await refuse(SELECTORS, 'cache-not-observed')
        left, top = desktop.location(cover)
        mid = {'x': (source['x'] + target['x']) // 2, 'y': source['y']}
        desktop.place(cover, other['pid'], source['x'] + 25, source['y'] - 30, -1)
        try:
            require(desktop.hit(source) == desktop.hit(target) == (own, pid) and desktop.hit(mid) == (cover, other['pid']),
                    'foreign cover was not confined to the interior of the route')
            await refuse(coords, 'interior-foreign-cover')
        finally:
            desktop.place(cover, other['pid'], left, top, -2)

        coordinates = await drag(coords, 'absolute-default', False)
        tree = await call(wire, 'ui_get_window_tree', {'max_depth': 6})
        require(not tree.error and 'gestureCache' not in json.dumps(tree.envelope), 'could not populate private drag cache')
        calls.append(tree)
        cached = await drag({**SELECTORS, 'speed_ms': 350, 'hold_modifiers': [' Ctrl ', 'ctrl']}, 'cache-copy', True)
        mixed = await drag({'from_x': coords['from_x'], 'from_y': coords['from_y'],
                            'to_automation_id': SELECTORS['to_automation_id']}, 'absolute-to-cache', False)

        before, foreign_before = await sample('cancel/before'), await foreign('cancel/before')
        request = wire.next_id
        pending = asyncio.create_task(call(wire, TOOL, {**coords, 'speed_ms': 10_000, 'hold_modifiers': ['ctrl']}))
        try:
            async with asyncio.timeout(7):
                while True:
                    held = await sample('cancel/watching')
                    require(not pending.done(), 'drag returned before exercising cancellation while down')
                    if held['drag']['captured'] and desktop.left_down() and desktop.user.GetAsyncKeyState(0x11) < 0:
                        require(any(row['signature'] == SIGNATURE and row['kind'] == 'left-down' for row in delta(before, held)),
                                'capture did not come from the actual signed drag press')
                        break
            await wire.send(method='notifications/cancelled', params={'requestId': request})
            cancelled = await pending
        finally:
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        calls.append(cancelled)
        error = cancelled.response.get('error', {}).get('message', '') or cancelled.error or ''
        require('outcome is unknown' in error.lower() and 'do not automatically retry' in error.lower() and
                'did not exit cleanly' not in error.lower() and 'cleanup was not confirmed' not in error.lower(),
                f'cancellation did not preserve uncertainty: {cancelled.response}')
        async with asyncio.timeout(4):
            while not released():
                await asyncio.sleep(.02)
        aborted = require_drag(before, await sample('cancel/after'), control=True, route=None, local=local)
        witness_log(directory, 'cancel/desktop',
                    {'released': released(), 'foregroundHwnd': desktop.foreground()},
                    next_request=wire.next_id)
        unchanged(foreign_before, await foreign('cancel/after'))
        recovered = await drag(coords, 'after-cancel', False)

    recorder.record('tool:' + TOOL, 'the original WPF endpoint observed signed movement, owned release, and an independent drop effect',
                    {'coordinates': coordinates, 'cache': cached, 'mixed': mixed, 'cancel': aborted, 'afterCancel': recovered,
                     'refused': ['cache-not-observed', 'interior-foreign-cover']}, calls)
    return recorder
