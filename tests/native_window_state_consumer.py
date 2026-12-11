"""Observe the three public WindowPattern operations in a single owned session per installed backend."""

import asyncio
import math
import os
from functools import partial

from .native_window_discovery_consumer import (
    DecoyOracle, Recorder, call, decoy_observation, read_observation, require, require_fresh_pair, state, witness_log,
)
from .native_window_focus_consumer import FOCUS_FLAG, SAMPLE, FocusOracle, WINDOW_IDS, rectangle

TITLES = {'A': 'Discovery Main', 'B': 'Discovery Focus Second'}
TOOLS = ('ui_maximize_window', 'ui_minimize_window', 'ui_restore_window')
FLAGS = dict(zip(TOOLS, ('maximized', 'minimized', 'restored'), strict=True))
UNSUPPORTED = 'FlaUI bridge required for WindowPattern'


def snapshot(raw):
    header = state(raw, required=('main',))
    windows = {}
    for item in raw['focus']['windows']:
        role = item['role']
        require(role in TITLES and role not in windows and item['title'] == TITLES[role]
                and item['automationId'] == WINDOW_IDS[role] and item['visible'] is True, 'unrecognized fixture window')
        handle = item['handle']
        require(isinstance(handle, str) and handle.isdigit() and int(handle) > 0 and
                item['visualState'] in ('Normal', 'Minimized', 'Maximized') and type(item['stateChanges']) is int
                and item['stateChanges'] >= 0, 'invalid fixture window state')
        windows[role] = {'hwnd': handle, 'state': item['visualState'], 'changes': item['stateChanges'],
                         'rect': rectangle(item['rect'], role), 'dpi': item['dpi']}
    require(set(windows) == set(TITLES) and windows['A']['hwnd'] == header['windows']['main']['hwnd']
            and windows['A']['hwnd'] != windows['B']['hwnd'], 'window identities disagree')
    return {'pid': header['pid'], 'windows': windows}


async def sample_raw(oracle, next_request, action=SAMPLE):
    seq = oracle.focus(action)
    async with asyncio.timeout(15):
        while True:
            raw = read_observation(oracle.directory)
            if raw is not None and raw.get('seq') == seq:
                require(not any(r['seq'] == seq for r in raw.get('rejections', [])), 'fixture rejected the sample')
                witness_log(oracle.directory, action, raw, next_request=next_request)
                return raw
            await asyncio.sleep(0.06)


async def sample(oracle, next_request):
    return snapshot(await sample_raw(oracle, next_request))


def transition(before, after, role=None, wanted=None):
    require(before['pid'] == after['pid'], 'fixture process changed')
    for key in TITLES:
        old, new = before['windows'][key], after['windows'][key]
        require(old['hwnd'] == new['hwnd'] and old['dpi'] == new['dpi'], 'window identity changed')
        if key != role:
            require(old == new, 'an untouched window changed')
        else:
            require(old['state'] != wanted and new['state'] == wanted and new['changes'] > old['changes'],
                    'the claimed transition did not occur')
    return {key: val['state'] for key, val in after['windows'].items()}


async def before_first_window(directory):
    ready = directory / 'no-window.ready'
    async with asyncio.timeout(20):
        while not ready.is_file(): await asyncio.sleep(0.08)
    return {'pid': int(ready.read_text()), 'hasWindow': False}


def show_first_window(directory):
    (directory / 'show-window').touch(exist_ok=False)


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, profile, initial_only=False,
                  geometry_only=False, control_focus=False, foreground=False, combined=False, window_stage=None):
    require(not initial_only or profile == 'primary', 'initial binding requires the primary bridge')
    require(framework == 'wpf' and profile in ('primary', 'fallback') and oracle_dir != decoy_dir, 'wrong window-state scene')
    recorder, oracle, decoy = Recorder(framework, side), FocusOracle(oracle_dir), DecoyOracle(decoy_dir)
    if control_focus or combined:
        idle = await call(wire, 'ui_set_focus', {'automation_id': 'FocusControlA'})
        require(idle.error == 'No debug session is active. Start debugging first.', 'incorrect idle control-focus result')
        recorder.record('control-focus/idle', 'the client had no active window or debug session', idle.envelope, [idle])
    for name in (() if initial_only or geometry_only or control_focus or foreground else TOOLS):
        idle = await call(wire, name, {})
        require(idle.error == 'No debug session is active. Start debugging first.' and idle.envelope.get('state') == 'idle', 'incorrect no-session reply')
        recorder.record(name + '/idle', 'no window or session was available', idle.envelope, [idle])
    if geometry_only or combined:
        for name, args, reason in [('ui_move_window', {'x': -8, 'y': 0}, 'No debug session is active. Start debugging first.'),
                                   ('ui_resize_window', {'width': 0, 'height': 1}, 'width must be positive, got 0'),
                                   ('ui_close_window', {}, 'No debug session is active. Start debugging first.')]:
            idle = await call(wire, name, args)
            require(idle.error == reason and idle.envelope.get('state') == 'idle', f'incorrect idle refusal: {idle.envelope}')
            recorder.record(name + '/idle', 'checked validation order before the fixture was launched', idle.envelope, [idle])
    foreign = await decoy_observation(decoy_dir)
    fixture_env = {'NATIVE_DISCOVERY_ORACLE_DIR': str(oracle_dir), FOCUS_FLAG: '1'}
    delayed = combined and side == 'candidate'
    if delayed: fixture_env['NATIVE_DISCOVERY_DEFER_WINDOW'] = '1'
    denial = foreground and window_stage == 'foreground-denial'
    if denial:
        fixture_env.update({k: os.environ[k] for k in ('GITHUB_ACTIONS', 'RUNNER_ENVIRONMENT', 'GITHUB_REPOSITORY')})
        fixture_env['NATIVE_DISCOVERY_FOREGROUND_GUARD'] = 'background-target'
    started = await call(wire, 'start_debug', {'program': str(fixture_dll), 'cwd': str(fixture_dll.parent),
                         'env': fixture_env,
                         'pre_build': False, 'stop_at_entry': False, **({'stealth_mode': False} if foreground or combined or control_focus or geometry_only else {})})
    require(started.error is None and started.body.get('success') is True, 'fixture launch refused')
    if delayed:
        unavailable = await before_first_window(oracle_dir)
        try:
            witness_log(oracle_dir, 'before-first-window', unavailable, next_request=wire.next_id)
            early = await call(wire, 'ui_get_window_tree', {'max_depth': 1, 'max_children': 1})
            require(early.error and not early.body.get('windows'), 'a tree was returned before any fixture window existed')
        finally:
            show_first_window(oracle_dir)
    async with asyncio.timeout(40):
        while (raw := read_observation(oracle_dir)) is None or len((raw.get('focus') or {}).get('windows', [])) != 2:
            await asyncio.sleep(0.08)
    if delayed: require(unavailable['pid'] == raw['pid'], 'window creation changed the fixture process')
    witness_log(oracle_dir, 'initial-fixture', raw, next_request=wire.next_id)
    witness_log(decoy_dir, 'initial-decoy', foreign)
    before = await sample(oracle, wire.next_id)
    require(foreign['pid'] != before['pid'] and all(w['hwnd'] != foreign['handle'] and w['state'] == 'Normal'
            for w in before['windows'].values()), 'expected two normal owned windows distinct from the decoy')
    if foreground:
        from .native_foreground_consumer import observe
        return await observe(wire, recorder, oracle, decoy, before, profile, denial=denial)
    if control_focus:
        from .native_control_focus_consumer import observe
        return await observe(wire, recorder, oracle, decoy, before, profile)
    if geometry_only:
        from .native_window_geometry_consumer import observe
        return await observe(wire, recorder, oracle, decoy, before, profile)
    # The title on the second window is a unique case-insensitive fragment, not a request to change the default.
    first = await call(wire, 'ui_restore_window', {})
    first_sample = await sample(oracle, wire.next_id)
    states = transition(before, first_sample)
    require(first.error is not None or first.body in ({'restored': True, 'window_title': t} for t in TITLES.values()),
            'the default reply names neither owned window')
    recorder.record('default-before-selection', 'observed the untouched default and both initially normal windows',
                    {'reply': first.envelope, 'states': states}, [first])
    before = first_sample
    if initial_only or combined and profile == 'primary':
        require(first.error is None and first.body == {'restored': True, 'window_title': TITLES['A']},
                f'the first title-less request did not restore the released primary A: {first.envelope}')
        guard = await decoy.bracket()
        for key, name, args, role, wanted in (
            ('named-b', 'ui_maximize_window', {'window_title': TITLES['B']}, 'B', 'Maximized'),
            ('tool:ui_maximize_window', 'ui_maximize_window', {}, 'A', 'Maximized'),
            ('tool:ui_restore_window', 'ui_restore_window', {'window_title': None}, 'A', 'Normal'),
            ('switched-b', 'ui_restore_window', {'window_title': ''}, 'B', 'Normal'),
        ):
            if key == 'tool:ui_maximize_window':
                area = lambda r: r['rect']['width'] * r['rect']['height']
                require(area(before['windows']['B']) > area(before['windows']['A']), 'named B did not become larger than A')
                retained = await call(wire, 'ui_focus', {'action': 'assert', 'automation_id': 'FocusControlA2'})
                require(retained.error is None and (retained.body.get('expected') or {}).get('automationId') == 'FocusControlA2' and
                        retained.body.get('status') in ('PASS','FAIL'), 'implicit focus assertion did not keep the original A after B became larger')
                focus = await call(wire, 'ui_focus', {'action': 'assert', 'automation_id': 'absentDefaultWindowControl'})
                require(focus.error is None and focus.body.get('status') == 'BLOCKED' and focus.body.get('reason') == 'selector not found',
                        'implicit focus read did not report the missing control')
                recorder.record('focus-before-default', 'the ordinary implicit focus assertion identified the missing control',
                                {'status': focus.body['status'], 'reason': focus.body['reason'], 'retained': retained.body['expected']['automationId']}, [retained, focus])
            if key == 'switched-b':
                switched = await call(wire, 'ui_switch_window', {'automation_id': WINDOW_IDS['B']})
                require(switched.error is None and switched.body.get('automationId') == WINDOW_IDS['B'] and
                        switched.body.get('switched') is True, 'explicit switch failed')
            answer = await call(wire, name, args)
            after = await sample(oracle, wire.next_id)
            require(answer.error is None and answer.body == {FLAGS[name]: True, 'window_title': TITLES[role]}, f'{key}: {answer.envelope}')
            states = transition(before, after, role, wanted)
            recorder.record(('initial/' + key) if combined else key, 'both window identities, states and change counters were sampled',
                            {'states': states, 'reply': answer.envelope}, [switched, answer] if key == 'switched-b' else [answer])
            before = after
        end = await decoy.bracket()
        require_fresh_pair(guard, end, before)
        require(guard[1]['stateChanges'] == end[1]['stateChanges'] and guard[1]['visualState'] == end[1]['visualState'] == 'Normal',
                'the foreign window changed')
        witness_log(decoy_dir, 'before-default-sequence', guard[1])
        witness_log(decoy_dir, 'after-default-sequence', end[1])
        if initial_only:
            return recorder
        reset = await call(wire, 'ui_switch_window', {'automation_id': WINDOW_IDS['A']})
        require(reset.error is None and reset.body.get('switched') is True and reset.body.get('automationId') == WINDOW_IDS['A'], 'control focus requires the original A')
        recorder.record('initial/reselected-a', 'explicitly selected A before the control focus sequence', reset.envelope, [reset])
    if combined:
        from .native_control_focus_consumer import observe as observe_control
        await observe_control(wire, recorder, oracle, decoy, before, profile)
        before = await sample(oracle, wire.next_id)
    cases = [('ui_maximize_window', {'window_title': 'oVeRy MaIn'}, 'A', 'Maximized', ''),
             ('ui_restore_window', {'window_title': TITLES['A']}, 'A', 'Normal', ''),
             ('ui_minimize_window', {'window_title': 'fOcUs SeCoNd'}, 'B', 'Minimized', ''),
             ('ui_restore_window', {'window_title': TITLES['B']}, 'B', 'Normal', '/second')]
    for name, args, role, wanted, suffix in cases:
        answer = await call(wire, name, args)
        after = await sample(oracle, wire.next_id)
        if profile == 'primary':
            require(answer.error is None and answer.body == {FLAGS[name]: True, 'window_title': TITLES[role]},
                    f'{name}: {answer.envelope}')
            states = transition(before, after, role, wanted)
        else:
            require(answer.error == UNSUPPORTED, f'{name}: {answer.envelope}')
            states = transition(before, after)
        recorder.record('tool:' + name + suffix, 'compared the reply with both fixture-owned windows',
                        {'reply': answer.envelope, 'states': states}, [answer])
        before = after

    if profile == 'primary':
        switched = await call(wire, 'ui_switch_window', {'automation_id': WINDOW_IDS['B']})
        require(switched.error is None and switched.body.get('switched') is True and switched.body.get('automationId') == WINDOW_IDS['B'], 'explicit selection of B failed')
        for name, args, wanted in [('ui_maximize_window', {'window_title': None}, 'Maximized'), ('ui_restore_window', {'window_title': ''}, 'Normal')]:
            answer = await call(wire, name, args)
            after = await sample(oracle, wire.next_id)
            require(answer.error is None and answer.body == {FLAGS[name]: True, 'window_title': TITLES['B']}, f'{name} after switch: {answer.envelope}')
            states = transition(before, after, 'B', wanted)
            recorder.record(name + '/after-switch', 'selected B retained across a null or empty title',
                            {'reply': answer.envelope, 'states': states}, [switched, answer])
            before = after

    for fragment, ambiguous in [('Discovery', True), ('Discovery Decoy', False)]:
        decoy_before = await decoy.bracket()
        witness_log(decoy_dir, 'before-window-state-refusal', decoy_before[1], next_request=wire.next_id)
        answer = await call(wire, 'ui_minimize_window', {'window_title': fragment})
        after = await sample(oracle, wire.next_id)
        decoy_after = await decoy.bracket()
        witness_log(decoy_dir, 'after-window-state-refusal', decoy_after[1], next_request=wire.next_id)
        require_fresh_pair(decoy_before, decoy_after, before)
        require(decoy_before[1]['visualState'] == decoy_after[1]['visualState'] == 'Normal' and
                decoy_before[1]['stateChanges'] == decoy_after[1]['stateChanges'], 'foreign window state changed')
        states = transition(before, after)
        require(answer.error is not None, 'refusal was reported as success')
        if profile == 'fallback':
            require(answer.error == UNSUPPORTED, f'wrong bridge-less refusal: {answer.error}')
        elif ambiguous:
            require('Ambiguous window_title' in answer.error and all(t in answer.error for t in TITLES.values()),
                    'the two matching owned titles were not reported')
        else:
            require('No window with title containing' in answer.error and fragment in answer.error, 'foreign window was not refused')
        # Absolute PIDs in the released ambiguous-title diagnostic belong to this side's fixture only.
        def local_pid(value):
            return value.replace(f'(pid={before["pid"]})', '(pid=owned)') if isinstance(value, str) else value
        reply = {k: local_pid(v) for k, v in answer.envelope.items()}
        recorder.record('refused:' + fragment, 'both owned windows and the separately sampled decoy remained unchanged',
                        {'reply': reply, 'states': states}, [answer])
        before = after
    if combined:
        from .native_window_geometry_consumer import observe as observe_geometry
        await observe_geometry(wire, recorder, oracle, decoy, before, profile)
    return recorder


# This scene uses the existing WinForms/Avalonia discovery main and its own modal.
FRAMEWORK_GEOMETRY = ('ui_move_window', 'ui_resize_window')
FRAMEWORK_STATES = (
    ('ui_maximize_window', 'Maximized'), ('ui_restore_window', 'Normal'),
    ('ui_minimize_window', 'Minimized'), ('ui_restore_window', 'Normal'),
)


def framework_effect(answer, before, after, profile, *, wanted=None):
    name, args = answer.name, answer.arguments
    if profile == 'fallback':
        reason = ('FlaUI bridge required for TransformPattern' if name in FRAMEWORK_GEOMETRY else UNSUPPORTED)
        require(answer.error == reason and before == after, f'{name}: wrong fallback refusal or owned window changed')
        return {'error': reason}
    require(answer.error is None, f'{name}: {answer.envelope}')
    require(before['dpi'] == after['dpi'], f'{name}: original window DPI changed')
    body = answer.body
    title = args['window_title']
    if wanted is not None:
        require(body == {FLAGS[name]: True, 'window_title': title} and before['state'] != wanted
                and after['state'] == wanted, f'{name}: no witnessed {wanted} state or wrong window reply')
        return {**body, 'before': before['state'], 'after': wanted}
    require(before['state'] == after['state'] == 'Normal', f'{name}: changed the window state')
    left, top, right, bottom = before['bounds']
    x, y, edge_x, edge_y = after['bounds']
    if name == 'ui_move_window':
        require(body == {'moved': True, **args} and (x, y) == (args['x'], args['y']) != (left, top)
                and (edge_x - x, edge_y - y) == (right - left, bottom - top),
                f'{name}: no exact physical move of the original window')
        return body

    width, height = args['width'], args['height']
    size = (edge_x - x, edge_y - y)
    require((left, top) == (x, y) and size != (right - left, bottom - top),
            f'{name}: no physical resize of the original window at the same origin')
    require(body['resized'] is True and body['window_title'] == title and (body['width'], body['height']) == (width, height),
            f'{name}: wrong resize reply')
    requested = {'width': width, 'height': height, 'unit': 'uia_pattern_units', 'coordinate_space': 'UIA.TransformPattern.Resize'}
    geometry, comparison = body['geometry'], body['target_comparability']
    require(body['request'] == comparison['requested'] == requested, 'lost requested resize dimensions or units')
    dpi = after['dpi']
    require(geometry['status'] == 'available' and str(geometry['hwnd']) == after['hwnd'] and geometry['dpi']['value'] == dpi
            and geometry['dpi_scale']['value'] == dpi / 96 and geometry['dpi_scale']['reference_dpi'] == 96,
            'resize geometry does not identify the original window at its own DPI')
    require(geometry['window_bounds']['physical_px'] == dict(left=x, top=y, right=edge_x, bottom=edge_y),
            'reported physical bounds differ from the original window')
    mismatches = []
    for key, label, api in (('uia_bounds', 'uia', 'UIA.BoundingRectangle'), ('window_bounds', 'window', 'GetWindowRect')):
        bounds = geometry[key]
        px = bounds['physical_px']
        require(bounds['source_api'] == api and bounds['coordinate_space'] == 'screen'
                and all(math.isclose(bounds['dip'][axis], px[axis] * 96 / dpi) for axis in ('left', 'top', 'right', 'bottom')),
                'resize bounds lost their source, screen coordinates or physical-to-DIP conversion')
        measured = {'width': px['right'] - px['left'], 'height': px['bottom'] - px['top']}
        actual = comparison['actual'].get(key, {})
        require(actual.get('unit') == 'physical_px' and actual.get('source_api') == api
                and all(actual.get(axis) == value for axis, value in measured.items()),
                'reported size contradicts the resize bounds')
        mismatches.extend(label + '_' + axis for axis in measured if measured[axis] != requested[axis])
    status = 'MISMATCH' if mismatches else 'MATCHED'
    require(comparison['mismatch_fields'] == mismatches and comparison['status'] == status,
            'resize match classification is incorrect')
    return {'resized': True, **args, 'physicalSize': list(size), 'comparability': status}


def require_retained_modal(before, after):
    require(after['windows'] == before['windows'] and not after['closed']
            and after['retired'] == before['windows']['modal']['pid'],
            'refusal or selection changed an original owned window')


def framework_close(answer, before, after, profile):
    from .native_window_discovery_consumer import TITLES as DISCOVERY_TITLES

    title = DISCOVERY_TITLES['modal']
    if answer.arguments == {'window_title': title}:
        reason = (UNSUPPORTED if profile == 'fallback' else
                  f"FlaUI bridge error: Internal error: No window with title containing '{title}' found for the connected process.")
        require(answer.error == reason, f'wrong modal title refusal: {answer.envelope}')
        require_retained_modal(before, after)
        return {'error': reason, 'receiverRetired': False}
    require(profile == 'primary' and answer.arguments == {}, 'selected modal close must omit the title on primary')
    modal = before['windows']['modal']
    require(after['windows'].get('main') == before['windows']['main'], 'close changed or replaced the original main window')
    require(answer.error is None and answer.body == {'closed': True, 'window_title': title}
            and set(after['windows']) == {'main'} and after['closed'] == {'modal': modal['hwnd']}
            and type(after['retired']) is int and after['retired'] == 0, 'close did not retire the original modal HWND')
    return {'closed': True, 'window_title': title, 'receiverRetired': True}


def run_case(case):
    from .native_window_read_pair import run
    initial_only = case == 'initial-default'
    require(not initial_only or os.environ.get('PARITY_READ_PROFILE') == 'primary', 'do not replay the fallback backend for primary binding')
    geometry_only = case == 'geometry-close'
    control_focus = case == 'control-focus'
    foreground = case in ('foreground', 'foreground-denial')
    tools = (('ui_bring_to_front',) if foreground else ('ui_set_focus',) if control_focus else ('ui_move_window', 'ui_resize_window', 'ui_close_window') if geometry_only
             else ('ui_maximize_window', 'ui_restore_window') if initial_only else TOOLS)
    run('NCD-029', tools, partial(journey, profile='primary', initial_only=initial_only, geometry_only=geometry_only, control_focus=control_focus,
                           foreground=foreground, window_stage=case),
        fallback=partial(journey, profile='fallback', geometry_only=geometry_only, control_focus=control_focus,
                         foreground=foreground, window_stage=case),
        scope='owned-window-states', maintained_foreground=foreground)


if __name__ == '__main__':
    case = os.environ.get('PARITY_STATE_CASE', 'transitions')
    if case != 'remaining-optional':
        run_case(case)
    else:
        import json
        from pathlib import Path
        from .native_window_read_pair import drained
        require(os.environ.get('PARITY_READ_PROFILE') == 'fallback', 'the correction must not repeat primary focus')
        errors = {}
        for stage in ('control-focus', 'foreground'):
            os.environ['PARITY_STATE_CASE'] = stage
            try:
                run_case(stage)
            except ValueError as exc:
                errors[stage] = str(exc)
                if stage == 'control-focus':
                    output = Path(os.environ['PARITY_SCRATCH']) / 'read-diagnostic'
                    require(all(drained(json.loads((output / f'fallback-wpf-{side}-processes.json').read_text())) for side in ('reference','candidate')),
                            'no second stage after an unconfirmed process exit')
        require(not errors, f'remaining optional discrepancies: {errors}')
