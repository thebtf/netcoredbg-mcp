"""Three public calls over the same installed session. All geometry facts come from the fixture's own HWND."""

import math

from .native_window_discovery_consumer import call, require, require_fresh_pair, state, witness_log
from .native_window_focus_consumer import FOCUS_A
from .native_window_state_consumer import TITLES, sample_raw, snapshot, transition


def same_windows(before, after):
    require(before['pid'] == after['pid'] and before['windows']['A'] == after['windows']['A'], 'unselected parent changed')
    old, new = before['windows']['B'], after['windows']['B']
    require(all(old[k] == new[k] for k in ('hwnd', 'state', 'changes', 'dpi')), 'wrong or replaced secondary window')
    return old['rect'], new['rect']


def resize_report(body, after, width, height):
    b = after['windows']['B']
    require(body['resized'] is True and body['window_title'] == TITLES['B'] and (body['width'], body['height']) == (width, height), 'wrong resize reply')
    expected_request = {'width': width, 'height': height, 'unit': 'uia_pattern_units', 'coordinate_space': 'UIA.TransformPattern.Resize'}
    geom, compare = body['geometry'], body['target_comparability']
    require(body['request'] == expected_request == compare['requested'], 'lost requested dimensions or units')
    require(geom['status'] == 'available' and str(geom['hwnd']) == b['hwnd'] and geom['dpi']['value'] == b['dpi'] and
            geom['dpi_scale']['value'] == b['dpi'] / 96 and geom['dpi_scale']['reference_dpi'] == 96, 'geometry source does not identify B at its own DPI')
    rect = b['rect']
    expected = {'left': rect['x'], 'top': rect['y'], 'right': rect['x'] + rect['width'], 'bottom': rect['y'] + rect['height']}
    require(geom['window_bounds']['physical_px'] == expected, 'returned physical bounds differ from the fixture')
    mismatches = []
    for key, label, api in [('uia_bounds', 'uia', 'UIA.BoundingRectangle'), ('window_bounds', 'window', 'GetWindowRect')]:
        v = geom[key]
        require(v['source_api'] == api and v['coordinate_space'] == 'screen', 'lost geometry source or coordinate space')
        px = v['physical_px']
        require(all(math.isclose(v['dip'][k], px[k] * 96 / b['dpi']) for k in expected), 'DIP coordinates are not physical pixels scaled by DPI')
        size = {'width': px['right'] - px['left'], 'height': px['bottom'] - px['top']}
        actual = compare['actual'][key]
        require(actual['unit'] == 'physical_px' and actual['source_api'] == api and all(actual[k] == n for k, n in size.items()), 'actual size contradicts its bounds')
        mismatches.extend(label + '_' + k for k in size if size[k] != expected_request[k])
    require(compare['mismatch_fields'] == mismatches and compare['status'] == ('MISMATCH' if mismatches else 'MATCHED'), 'resize match classification is incorrect')
    return compare['status']


def require_clamp(old, rect, minimum_width, minimum_height, dpi, status):
    require(status == 'MISMATCH' and (old['width'], old['height']) != (rect['width'], rect['height']) and
            abs(rect['width'] - minimum_width * dpi / 96) <= 1 and abs(rect['height'] - minimum_height * dpi / 96) <= 1,
            'the receiver did not reach its minimum size on both constrained axes')


def closed_secondary(before, raw):
    header = state(raw, required=('main',))
    require(header['pid'] == before['pid'] and header['windows']['main']['hwnd'] == before['windows']['A']['hwnd'], 'original parent disappeared')
    items = {w['role']: w for w in raw['focus']['windows']}
    require(len(raw['focus']['windows']) == 2 and set(items) == {'A','B'}, 'primary/secondary closure witnesses missing')
    a, b = items['A'], items['B']
    require(a['visible'] is True and a['closedEvents'] == 0 and a['rect'] == before['windows']['A']['rect'] and a['handle'] == before['windows']['A']['hwnd'], 'parent window changed during close')
    require(b['closedEvents'] == 1 and b['visible'] is False and b['handle'] == before['windows']['B']['hwnd'] and b['rect'] is None,
            'the original secondary window did not report its Closed event')


def fixed_decoy(before, after, fixture):
    require_fresh_pair(before, after, fixture)
    first, last = before[1], after[1]
    rect = first.get('rect')
    require(isinstance(rect, dict) and set(rect) == {'x', 'y', 'width', 'height'} and
            all(type(n) is int for n in rect.values()) and rect['width'] > 0 and rect['height'] > 0 and
            type(first.get('dpi')) is int and first['dpi'] > 0 and rect == last.get('rect') and first['dpi'] == last.get('dpi'),
            'foreign physical rectangle or DPI changed or was not measured')
    return {'physicalRect': rect, 'dpi': first['dpi']}


async def observe(wire, recorder, oracle, decoy, before, profile):
    title = TITLES['B']
    for label, name, args in (
        ('invalid-width', 'ui_resize_window', {'width': 0, 'height': 20}),
        ('invalid-height', 'ui_resize_window', {'width': 1, 'height': -2}),
        ('tool:ui_move_window', 'ui_move_window', {'x': 330, 'y': 155}),
        ('tool:ui_resize_window', 'ui_resize_window', {'width': 420, 'height': 230}),
        ('constrained', 'ui_resize_window', {'width': 180, 'height': 90}),
    ):
        reordered = profile == 'primary' and label in ('tool:ui_move_window', 'tool:ui_resize_window')
        if reordered:
            await oracle.moved(FOCUS_A, next_request=wire.next_id)
            seed = await sample_raw(oracle, wire.next_id)
            require(seed['focus']['rankedWindowRole'] == seed['focus']['foregroundRole'] == 'A' and snapshot(seed) == before,
                    'the transform must start with A ranked first and both original windows unchanged')
        answer = await call(wire, name, {**args, 'window_title': title})
        raw = await sample_raw(oracle, wire.next_id)
        after = snapshot(raw)
        old, rect = same_windows(before, after)
        if reordered:
            require(raw['focus']['rankedWindowRole'] == 'B', f'{name} did not exercise a reorder to B: {answer.envelope}')
        if label.startswith('invalid-'):
            field = label[8:]
            require(answer.error == f'{field} must be positive, got {args[field]}' and old == rect, 'invalid dimensions were not refused without a move')
        elif profile == 'fallback':
            require(answer.error == 'FlaUI bridge required for TransformPattern' and old == rect, 'unsupported transform changed the window')
        elif label == 'constrained' and answer.error is not None:
            require(old == rect and answer.error.startswith('FlaUI bridge error: Internal error: ') and
                    answer.error.removeprefix('FlaUI bridge error: Internal error: ').strip(),
                    'a constrained resize was neither confirmed nor explicitly rejected by the provider')
        elif name == 'ui_move_window':
            require(answer.error is None and answer.body == {'moved': True, 'window_title': title, **args} and rect == {**old, **args} and rect != old,
                    f'no witnessed move to the requested position: {answer.envelope}, {old}, {rect}')
        else:
            require(answer.error is None and (old['x'], old['y']) == (rect['x'], rect['y']), 'resize failed or moved the window origin')
            status = resize_report(answer.body, after, **args)
            if label == 'constrained':
                b = next(w for w in raw['focus']['windows'] if w['role'] == 'B')
                require_clamp(old, rect, b['minWidthDip'], b['minHeightDip'], b['dpi'], status)
            else:
                require(rect != old and status == 'MATCHED', 'normal resize did not reach the requested bounds')
        recorder.record(label, 'fresh physical B rectangle and unchanged A, compared with the entire decoded tool envelope',
                        {'reply': answer.envelope, 'before': old, 'after': rect}, [answer])
        before = after

    guard = await decoy.bracket()
    witness_log(decoy.directory, 'before-foreign-move', guard[1], next_request=wire.next_id)
    rect = guard[1]['rect']
    move_args = {'x': rect['x'] + 40, 'y': rect['y'] + 15, 'window_title': guard[1]['title']}
    foreign = await call(wire, 'ui_move_window', move_args)
    original = snapshot(await sample_raw(oracle, wire.next_id))
    end = await decoy.bracket()
    witness_log(decoy.directory, 'after-foreign-move', end[1], next_request=wire.next_id)
    unchanged = fixed_decoy(guard, end, before)
    require(original == before and foreign.error and
            ('No window with title containing' in foreign.error and move_args['window_title'] in foreign.error if profile == 'primary'
             else foreign.error == 'FlaUI bridge required for TransformPattern'), 'foreign move not refused without changing either owned window')
    recorder.record('refused-foreign-geometry', 'a move naming the live decoy left its physical bounds and DPI unchanged',
                    {'reply': foreign.envelope, **unchanged}, [foreign])
    guard = await decoy.bracket()
    answer = await call(wire, 'ui_close_window', {'window_title': title})
    raw = await sample_raw(oracle, wire.next_id)
    if profile == 'primary':
        require(answer.error is None and answer.body == {'closed': True, 'window_title': title}, f'close refused: {answer.envelope}')
        closed_secondary(before, raw)
    else:
        require(answer.error == 'FlaUI bridge required for WindowPattern', 'unexpected fallback close result')
        transition(before, snapshot(raw))
    recorder.record('tool:ui_close_window', 'the receiver distinguished destruction of B from a provider acknowledgement',
                    {'reply': answer.envelope, 'secondaryClosed': profile == 'primary'}, [answer])
    if profile == 'primary':
        stale = await call(wire, 'ui_move_window', {'x': 300, 'y': 180, 'window_title': title})
        require(stale.error and 'No window with title containing' in stale.error, 'the vanished title was not refused')
        closed_secondary(before, await sample_raw(oracle, wire.next_id))
        recorder.record('stale-secondary', 'an action naming the closed window neither resolved nor moved A', stale.envelope, [stale])
    end = await decoy.bracket()
    fixed_decoy(guard, end, before)
    require(guard[1]['visualState'] == end[1]['visualState'] == 'Normal' and guard[1]['stateChanges'] == end[1]['stateChanges'], 'the foreign window changed')
    witness_log(decoy.directory, 'before-close', guard[1]); witness_log(decoy.directory, 'after-close', end[1])
    return recorder
