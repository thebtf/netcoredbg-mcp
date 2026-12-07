"""Exercise the installed owned drag through MCP on the isolated WPF worker."""

import asyncio
import json

from .installed_python_reference import REFERENCE
from .native_physical_click_consumer import SIGNATURE, DesktopWitness
from .native_pointer_witness_check import command, delta
from .native_window_discovery_consumer import DecoyOracle, Oracle, Recorder, call, require, wait_for_phase, witness_log

TOOL = 'ui_drag'
SELECTORS = {'from_automation_id': 'OwnedDragSource', 'to_automation_id': 'OwnedDragTarget'}


def require_catalog(catalog):
    frozen = json.loads((REFERENCE / 'catalog.json').read_bytes())['catalog']['tools'][TOOL]
    require(catalog[TOOL]['inputSchema'] == frozen['inputSchema'] and
            catalog[TOOL]['annotations'] == frozen['annotations'], 'ui_drag public schema changed')


def position(packet):
    return {'x': packet['screenX'], 'y': packet['screenY']}


def require_no_input(before, after):
    require(all(row['kind'] == 'move' and not row['left'] and row['signature'] != SIGNATURE
                for row in delta(before, after)) and before['drag'] == after['drag'],
            'a drag packet or effect reached a refused/foreign receiver')


def require_drag(before, after, *, control, route, local):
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
        require(row['mapped'] and (row['clientX'], row['clientY']) == client and
                row['dpi'] == dpi == before['dpi'] == after['dpi'] > 0 and row['signature'] == SIGNATURE and
                row['left'] == (i < len(events) - 1) and not row['right'] and row['control'] == control,
                f'wrong drag attribution, modifier state or physical coordinates: {row}')
    keys = [p for p in new['keyPackets'] if p['seq'] > old['keyCount']]
    require(new['keyCount'] - old['keyCount'] == (2 if control else 0) and
            [row['seq'] for row in keys] == list(range(old['keyCount'] + 1, new['keyCount'] + 1)) and
            [row['down'] for row in keys] == ([True, False] if control else []) and
            all(row['key'] in (0x11, 0xa2) and row['signature'] == SIGNATURE for row in keys),
            'the receiver did not see exactly the accepted Ctrl press and release')
    require(not new['captured'] and not new['threshold'], 'the receiver retained drag state after release')
    held = [position(row) for row in events[1:-1]]
    if route is None:
        require(position(events[-1]) == (held or [old['start']])[-1] != old['end'] and
                new['drops'] == old['drops'] and new['targetContent'] == old['targetContent'] and new['effect'] == old['effect'],
                'a cancelled gesture moved after release or changed the drop target')
    else:
        require(route[0] == old['start'] and route[-1] == position(events[-1]) == old['end'] and held == route[1:] and
                all(a['x'] < b['x'] and a['y'] == b['y'] for a, b in zip(route, route[1:])),
                'the signed movement did not follow the admitted path between the real endpoints')
        require(new['drops'] == old['drops'] + 1 and new['effect'] == ('copy' if control else 'move') and
                new['targetContent'] == f"Token {new['drops']}", 'the WPF drop target did not change exactly once')
    return {'packets': events, 'keys': keys, 'receiver': new}


async def journey(wire, fixture, directory, decoy_dir, framework, side):
    require(framework == 'wpf' and side == 'candidate' and directory != decoy_dir, 'wrong owned drag fixture cell')
    catalog, _, _ = await wire.catalog('tools/list', 'tools', 'name')
    require_catalog(catalog)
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
                                 'NATIVE_DISCOVERY_OWNED_DRAG': '1'},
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
            return not desktop.left_down() and all(desktop.user.GetAsyncKeyState(key) >= 0 for key in (0x10, 0x11, 0x12, 0x5b, 0x5c))

        original = await sample('original')
        own, pid = int(original['hwnd']), original['pid']
        other = await foreign('decoy')
        cover = int(other['handle'])
        require(own != cover and pid != other['pid'] and desktop.owner(cover) == other['pid'], 'decoy is not a separate receiver')
        selected = await call(wire, 'ui_switch_window', {'automation_id': 'DiscoveryMainWindow'})
        require(not selected.error and selected.body.get('switched') is True, 'could not select original window')
        focused = await call(wire, 'ui_set_focus', {'automation_id': SELECTORS['from_automation_id']})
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

        def local(point):
            return desktop.local(own, point)

        async def drag(args, mark, control):
            before, foreign_before = await sample(mark + '/before'), await foreign(mark + '/before')
            answer = await call(wire, TOOL, args)
            calls.append(answer)
            body = answer.body
            require(not answer.error and body.get('dragged') is True and
                    [body['x1'], body['y1'], body['x2'], body['y2']] == list(coords.values()) and
                    body['final_pointer'] == target and body['steps'] == len(body['path_points']) - 1 and
                    body['duration_ms'] >= args.get('speed_ms', 200), f'drag operation did not complete: {answer.response}')
            proof = require_drag(before, await sample(mark + '/after'), control=control, route=body['path_points'], local=local)
            unchanged(foreign_before, await foreign(mark + '/after'))
            require(released(), 'physical buttons or modifiers remained down')
            return proof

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
        unchanged(foreign_before, await foreign('cancel/after'))
        recovered = await drag(coords, 'after-cancel', False)

    recorder.record('tool:' + TOOL, 'the original WPF endpoint observed signed movement, owned release, and an independent drop effect',
                    {'coordinates': coordinates, 'cache': cached, 'mixed': mixed, 'cancel': aborted, 'afterCancel': recovered,
                     'refused': ['cache-not-observed', 'interior-foreign-cover']}, calls)
    return recorder
