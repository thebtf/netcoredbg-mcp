"""Compare only the two installed bridge-less pointer routes on an owned WPF fixture."""

import asyncio
import hashlib
import json
import os
import zipfile
from functools import partial

from .native_physical_click_consumer import DesktopWitness, SIGNATURE
from .native_pointer_scroll_consumer import require_stationary_pointer
from .native_pointer_witness_check import command, delta
from .native_provider_evidence import original_tool_pairs, require_single_lifetime
from .native_window_discovery_consumer import (
    Call, DecoyOracle, ObservationError, Oracle, Recorder, call, require, require_fresh_pair, state, wait_for_phase, witness_log,
)

CASE = 'fallback-pointer-comparison'
BUTTON = {'automation_id': 'PointerTarget'}
EDIT = {'automation_id': 'PointerNonInvoke'}
BUTTON_SCOPE = {**BUTTON, 'name': 'Pointer target', 'control_type': 'Button', 'root_id': 'PointerClickScope'}
CASES = (
    ('scoped-button', 'ui_click', BUTTON_SCOPE, 'buttonPoint'),
    ('no-invoke-edit', 'ui_click', EDIT, 'nonInvokePoint'),
    ('double-button', 'ui_double_click', BUTTON, 'buttonPoint'),
    ('absolute-edit', 'ui_click_at', None, 'nonInvokePoint'),
    ('hover-default', 'ui_hover', BUTTON, 'buttonPoint'),
    ('hover-explicit', 'ui_hover', {**BUTTON, 'timeout_ms': 1250}, 'buttonPoint'),
    ('right-button', 'ui_right_click', BUTTON, 'buttonPoint'),
)
SCOPED_CLICK = 'fallback-scoped-click'
SCOPED_CASES = (
    CASES[0],
    ('wrong-root', 'ui_click', {**BUTTON_SCOPE, 'root_id': 'PointerChildParent'}, 'buttonPoint'),
    ('wrong-name', 'ui_click', {**BUTTON_SCOPE, 'name': 'Other pointer target'}, 'buttonPoint'),
)
REFERENCE = {
    'archiveId': 16102280653,
    'archiveSha256': '7405551b4f845e01da51abe062ac0bee646b027688107064f8537f73e336c602',
    'runId': 47912221664,
    'attempt': 1,
    'sourceSha': '9278c0d4168c78a9096dd792cc5505b42bcf5e31',
}
TOOLS = tuple(dict.fromkeys(tool for _, tool, _, _ in CASES))
COUNTERS = ('buttonClicks', 'nonInvokeClicks', 'independentChildClicks', 'doubleClicks', 'menuOpens')


def unchanged_effects(before, after, *, changes=None):
    changes = changes or {}
    for key in COUNTERS:
        require(after[key] == before[key] + changes.get(key, 0), f'wrong receiver effect: {key}')
    for key in ('scrollOffset', 'horizontalOffset'):
        require(after[key] == before[key], f'pointer action moved the viewport: {key}')


def physical_packets(before, after, desktop, packets, *, point_key, gesture):
    kinds = [row['kind'] for row in packets]
    expected = (['right-down', 'right-up'] if gesture == 'right' else ['left-down', 'left-up'])
    if gesture == 'double':
        require(kinds in (expected * 2, ['left-down', 'left-up', 'left-double', 'left-up']), f'wrong double packet order: {kinds}')
    else:
        require(kinds == expected, f'wrong button packet order: {kinds}')
    point = {axis: packets[0]['screen' + axis.upper()] for axis in ('x', 'y')}
    anchor = before[point_key]
    if point_key == 'buttonPoint' and gesture is None:
        bounds = before['buttonBounds']
        require(bounds == after['buttonBounds'] and bounds['left'] < point['x'] < bounds['right'] and
                bounds['top'] < point['y'] < bounds['bottom'], 'packet point missed the original button interior')
    else:
        require(point == anchor, 'packet point missed the observed Edit center')
    client = [desktop['client'][i] + point[axis] - anchor[axis] for i, axis in enumerate(('x', 'y'))]
    for i, row in enumerate(packets):
        held = i % 2 == 0
        require(row['mapped'] is True and [row['screenX'], row['screenY']] == [point['x'], point['y']] and
                [row['clientX'], row['clientY']] == client and row['dpi'] == desktop['dpi'] == before['dpi'] == after['dpi'] > 0 and
                row['signature'] == SIGNATURE and row['left'] is (held and gesture != 'right') and
                row['right'] is (held and gesture == 'right'), 'wrong packet point, mapping, attribution, DPI or button state')
    return point


def observe(case, reply, first, last, foreign):
    label, tool, args, point_key = case
    before, after = first['receiver'], last['receiver']
    desktop, settled = first['desktop'], last['desktop']
    pid, hwnd = before['pid'], int(before['hwnd'])
    require(type(reply.request['id']) is int and reply.response['id'] == reply.request['id'] and
            reply.request['params'] == {'name': tool, 'arguments': before[point_key] if args is None else args},
            'wrong original pointer request or response')
    require(after['seq'] == before['seq'] + 1 and before[point_key] == after[point_key] and
            desktop['window'] == settled['window'] == desktop['hit'] == [hwnd, pid] and desktop['client'] == settled['client'] and
            desktop['dpi'] == settled['dpi'] == before['dpi'] == after['dpi'] > 0 and
            desktop['foreground'] == settled['foreground'] == int(before['foregroundHwnd']) == int(after['foregroundHwnd']) == hwnd and
            desktop['released'] is settled['released'] is True, 'wrong receiver geometry, foreground or held button')
    require(all(sample['pid'] != pid and int(sample['handle']) != hwnd and sample['visible'] is True and
                (sample['pid'], sample['processStartTicks'], sample['handle'], sample['sampledSeq']) ==
                tuple(sample['pointer'][key] for key in ('pid', 'processStartTicks', 'hwnd', 'seq')) for sample in foreign) and
            foreign[0]['rect'] == foreign[1]['rect'], 'wrong independent decoy or geometry')
    d0, d1 = (sample['pointer'] for sample in foreign)
    unchanged_effects(d0, d1)
    require(all(row['kind'] == 'move' and row['signature'] == 0 and not row['left'] and not row['right'] for row in delta(d0, d1)) and
            d0['menuOpen'] == d1['menuOpen'], 'input reached the independent decoy')
    rows = delta(before, after)
    packets = [row for row in rows if row['kind'] != 'move']
    error = reply.error
    body = reply.body
    facts = {'requestId': reply.request['id'], 'tool': tool, 'arguments': reply.arguments, 'reply': reply.envelope,
             'foreground': 'owned', 'error': error, 'dpi': desktop['dpi'], 'packets': packets,
             'cursorBefore': before['cursor'], 'cursorAfter': after['cursor'],
             'effectDeltas': {key: after[key] - before[key] for key in COUNTERS}}
    if error or tool == 'ui_hover':
        if error:
            require(not any(word in error.lower() for word in ('unknown', 'retry', 'timed out', 'timeout')),
                    f'{label}: unknown outcome; do not replay: {error}')
            require(tool != 'ui_hover', f'{label}: expected explicit capability BLOCKED, got {error}')
            outcome = 'error-with-no-observed-effect'
        else:
            selector = {key: value for key, value in args.items() if key != 'timeout_ms'}
            capability = 'selector-scoped pointer hover'
            require(body.get('status') == 'BLOCKED' and body.get('backend') == 'pywinauto' and
                    body.get('reason') == capability + ' requires the FlaUI bridge backend' and
                    body.get('capability') == capability and body.get('requested') == {
                        'selector': selector, 'timeout_ms': args.get('timeout_ms', 5000)} and
                    body.get('accepted') == {'backend': 'FlaUI', 'capability': capability}, 'wrong fallback hover block or timeout')
            require(before['cursor'] != before[point_key] and before['focus'] == after['focus'],
                    'hover did not start away from the receiver or changed focus')
            outcome = 'unsupported-hover'
        require_stationary_pointer(before, after)
        require_stationary_pointer(d0, d1)
        unchanged_effects(before, after)
        require(before['menuOpen'] == after['menuOpen'], 'refusal opened a menu')
        return {**facts, 'outcome': outcome}

    if tool == 'ui_click':
        require(body.get('clicked') is True, 'wrong public selector-click reply')
        counter = 'nonInvokeClicks' if point_key == 'nonInvokePoint' else 'buttonClicks'
        unchanged_effects(before, after, changes={counter: 1})
        if not packets:
            require(counter == 'buttonClicks', 'a no-Invoke click needs physical receiver evidence')
            require_stationary_pointer(before, after)
            require_stationary_pointer(d0, d1)
            return {**facts, 'outcome': 'provider-activation'}
    elif tool == 'ui_click_at':
        require(body == {'clicked': True, 'position': before[point_key]}, 'wrong absolute click reply')
        unchanged_effects(before, after, changes={'nonInvokeClicks': 1})
    elif tool == 'ui_double_click':
        route = {'method': 'element_search'} if args and args.keys() - BUTTON.keys() else {
            'method': 'cache', 'position': before[point_key]}
        require(body == {'double_clicked': True, **route},
                'wrong public cached double-click reply')
        clicks = after['buttonClicks'] - before['buttonClicks']
        require(0 <= clicks <= 2, 'double-click generated additional activations')
        unchanged_effects(before, after, changes={'doubleClicks': 1, 'buttonClicks': clicks})
    else:
        route = {'method': 'element_search'} if args and args.keys() - BUTTON.keys() else {
            'method': 'cache', 'position': before[point_key]}
        require(tool == 'ui_right_click' and body == {'right_clicked': True, **route} and
                before['menuOpen'] is False and after['menuOpen'] is after['menuOwnsButton'] is True,
                'the original button did not open its own context menu at the cached point')
        unchanged_effects(before, after, changes={'menuOpens': 1})
    gesture = {'ui_double_click': 'double', 'ui_right_click': 'right'}.get(tool)
    point = physical_packets(before, after, desktop, packets, point_key=point_key, gesture=gesture)
    cursor = before['cursor']
    destination = (point['x'], point['y'])
    for row in rows:
        position = (row['screenX'], row['screenY'])
        if position == destination:
            cursor = point
        if row['kind'] == 'move':
            require(row['mapped'] is True and row['signature'] == 0 and
                    row['left'] is False and row['right'] is False and
                    position == (cursor['x'], cursor['y']),
                    'unexpected motion or held input during physical action')
    return {**facts, 'outcome': 'physical-delivery', 'point': point}


def checked_observation(case, reply, before, after, decoy):
    try:
        return observe(case, reply, before, after, decoy)
    except ObservationError as error:
        raise ObservationError(f'{case[0]} request {reply.request["id"]}: {error}') from error


def replay(frames, fixture_journal, decoy_journal, cases=CASES):
    pairs = original_tool_pairs(frames)
    tools = {tool for _, tool, _, _ in cases}
    allowed = {*tools, 'start_debug', 'stop_debug', 'ui_bring_to_front', 'ui_get_window_tree'}
    require(all(pair['request']['params']['name'] in allowed for pair in pairs.values()), 'unexpected public tool in fallback capture')
    remaining = [pair for pair in pairs.values() if pair['request']['params']['name'] in tools]
    require(len(remaining) == len(cases), 'missing or replayed fallback pointer request')

    def entry(journal, label):
        rows = [row for row in journal if row['label'] == label]
        require(len(rows) == 1, f'missing or duplicate {label} original sample')
        return rows[0]['nextRequest'], rows[0]['observation']

    _, original = entry(fixture_journal, 'main')
    bound = state(original, required=('main',))
    restored, origins = {}, {}
    for case, pair in zip(cases, remaining, strict=True):
        label, tool, _, _ = case
        req, res = pair['request'], pair['response']
        request_id = req['id']
        action_args = req['params']['arguments']
        before_id, before = entry(fixture_journal, label + '/before')
        after_id, after = entry(fixture_journal, label + '/after')
        foreign_before, d0 = entry(decoy_journal, label + '/before')
        foreign_after, d1 = entry(decoy_journal, label + '/after')
        require(before_id == foreign_before == request_id and after_id == foreign_after == request_id + 1,
                f'{label}: original observations did not bracket the request')
        receiver = before['receiver']
        require((receiver['pid'], receiver['processStartTicks'], receiver['hwnd']) ==
                (bound['pid'], bound['started'], bound['windows']['main']['hwnd']), 'original receiver lifetime changed')
        require_fresh_pair((d0['sampledSeq'], d0), (d1['sampledSeq'], d1), bound)
        reply = Call(tool, action_args, req, res)
        restored[label] = {'case': label, **checked_observation(case, reply, before, after, (d0, d1))}
        origins[label] = {'firstRequest': request_id, 'nextStageRequest': after_id}
    require_single_lifetime(pairs, origins)
    return restored


def compare_observations(reference, candidate, tools):
    require(tuple(tools) == TOOLS and reference.cell == candidate.cell == 'fallback' and
            reference.side == 'reference' and candidate.side == 'candidate', 'not the installed fallback pair')
    observations = {}
    for key, tool, _, _ in CASES:
        left, right = (peer.rows['tool:' + tool] for peer in (reference, candidate))
        observations[key] = {peer.side: next(row for row in entry['facts']['cases'] if row['case'] == key)
                             for peer, entry in ((reference, left), (candidate, right))}
        reference_case, native_case = (observations[key][side] for side in ('reference', 'candidate'))
        difference = None
        if reference_case['outcome'] in ('physical-delivery', 'provider-activation') and native_case['error']:
            difference = 'native-lost-working-route'
        elif any(reference_case[field] != native_case[field] for field in ('outcome', 'error', 'effectDeltas')):
            difference = 'distinct-observed-outcome'
        observations[key]['difference'] = difference
    return {'productStatus': 'NOT_QUALIFIED', 'cases': observations}


def retained_scoped_reference(path):
    with path.open('rb') as archive:
        require(hashlib.file_digest(archive, 'sha256').hexdigest() == REFERENCE['archiveSha256'],
                'wrong archived fallback comparison ZIP')
        with zipfile.ZipFile(archive) as retained:
            identity = json.loads(retained.read('identity.json'))
            require(all(identity[key] == REFERENCE[key] for key in ('runId', 'attempt', 'sourceSha')) and
                    identity['requestedProfiles'] == ['fallback'], 'wrong archived fallback comparison identity')
            prefix = 'fallback-wpf-reference-'
            return replay(json.loads(retained.read(prefix + 'wire.json')), *(
                list(map(json.loads, retained.read(prefix + kind + '-witnesses.jsonl').splitlines()))
                for kind in ('fixture', 'decoy')))['scoped-button']


def require_scoped_click(candidate, reference):
    exact = candidate['scoped-button']
    require(reference['outcome'] == exact['outcome'] == 'provider-activation' and
            reference['reply']['data'] == exact['reply']['data'] == {'clicked': True, 'method': 'element_search'},
            'scoped click must restore one provider activation and its public result')
    for label in ('wrong-root', 'wrong-name'):
        require(candidate[label]['outcome'] == 'error-with-no-observed-effect',
                f'{label} must refuse without delivery')


async def journey(wire, fixture, directory, decoy_dir, framework, side, *, cases=CASES):
    require(framework == 'wpf' and directory != decoy_dir, 'wrong fallback pointer fixture pair')
    recorder = Recorder(framework, side, 'fallback')
    decoy = DecoyOracle(decoy_dir)
    started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent), 'env': {
        'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_POINTER': '1',
        'NATIVE_DISCOVERY_SELECTOR_CLICK': '1', 'NATIVE_DISCOVERY_ELEMENT_GESTURES': '1',
    }, 'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False})
    require(not started.error and started.body.get('success') is True, 'could not start the owned fallback pointer fixture')
    bound = await wait_for_phase(Oracle(directory), 'main', required=('main',), next_request=wire.next_id)
    hwnd, pid = int(bound['windows']['main']['hwnd']), bound['pid']
    sequence = 0
    results = {tool: ([], []) for _, tool, _, _ in cases}
    with DesktopWitness() as desktop:
        if desktop.foreground() != hwnd:
            brought = await call(wire, 'ui_bring_to_front', {})
            require(not brought.error and desktop.foreground() == hwnd, 'fallback receiver could not acquire foreground')

        async def sample(label, point_key):
            nonlocal sequence
            sequence += 1
            command(directory, sequence, 'pointer-sample')
            async with asyncio.timeout(5):
                while True:
                    try:
                        receiver = json.loads((directory / 'pointer.json').read_bytes())
                        if receiver['seq'] == sequence:
                            break
                    except (FileNotFoundError, PermissionError):
                        pass
                    await asyncio.sleep(.05)
            require((receiver['pid'], receiver['processStartTicks'], int(receiver['hwnd'])) == (pid, bound['started'], hwnd),
                    'pointer sample did not belong to the original fixture lifetime')
            point = receiver[point_key]
            client, dpi = desktop.local(hwnd, point)
            row = {'receiver': receiver, 'desktop': {'window': [hwnd, desktop.owner(hwnd)], 'hit': list(desktop.hit(point)),
                'client': list(client), 'dpi': dpi, 'foreground': desktop.foreground(),
                'released': not desktop.left_down() and desktop.user.GetAsyncKeyState(2) >= 0}}
            witness_log(directory, label, row, next_request=wire.next_id)
            return row

        async def foreign(label):
            seq, row = await decoy.bracket()
            require(desktop.owner(int(row['handle'])) == row['pid'] != pid, 'wrong live decoy owner')
            witness_log(decoy_dir, label, row, next_request=wire.next_id)
            return seq, row

        for case in cases:
            label, tool, args, point_key = case
            if tool == 'ui_double_click':
                tree = await call(wire, 'ui_get_window_tree', {'max_depth': 6})
                require(not tree.error, 'could not refresh the original Button cache')
            first_decoy = await foreign(label + '/before')
            first = await sample(label + '/before', point_key)
            expected = first['receiver'][point_key]
            require(first['desktop']['hit'] == [hwnd, pid] and first['desktop']['foreground'] == hwnd and first['desktop']['released'],
                    f'{label}: unsafe starting recipient, foreground or buttons')
            reply = await call(wire, tool, expected if args is None else args)
            last_decoy = await foreign(label + '/after')
            last = await sample(label + '/after', point_key)
            other_after = require_fresh_pair(first_decoy, last_decoy, bound)
            facts = checked_observation(case, reply, first, last, (first_decoy[1], other_after))
            results[tool][0].append({'case': label, **facts})
            results[tool][1].append(reply)
    for tool, (facts, calls) in results.items():
        recorder.record('tool:' + tool, 'Original fallback reply and independently sampled WPF receiver effects', {'cases': facts}, calls)
    return recorder


if __name__ == '__main__':
    from .native_window_read_pair import run

    selection = os.environ.get('PARITY_POINTER_CASE')
    require(selection in (CASE, SCOPED_CLICK) and os.environ.get('PARITY_READ_PROFILE') == 'fallback',
            'the fallback pointer diagnostic must never replay the primary profile')
    decoy = {'NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS': '1'}
    if selection == SCOPED_CLICK:
        run('NCD-031', ('ui_click',), partial(journey, cases=SCOPED_CASES), profiles=('fallback',),
            candidate_slice=SCOPED_CLICK, decoy_environment=decoy)
    else:
        run('NCD-031', TOOLS, journey, profiles=('fallback',), compare_observations=compare_observations,
            decoy_environment=decoy)
