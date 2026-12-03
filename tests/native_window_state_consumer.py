"""Observe the three public WindowPattern operations in a single owned session per installed backend."""

import asyncio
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


async def sample(oracle, next_request):
    seq = oracle.focus(SAMPLE)
    async with asyncio.timeout(15):
        while True:
            raw = read_observation(oracle.directory)
            if raw is not None and raw.get('seq') == seq:
                require(not any(r['seq'] == seq for r in raw.get('rejections', [])), 'fixture rejected the sample')
                observed = snapshot(raw)
                witness_log(oracle.directory, SAMPLE, raw, next_request=next_request)
                return observed
            await asyncio.sleep(0.06)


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


async def journey(wire, fixture_dll, oracle_dir, decoy_dir, framework, side, *, profile):
    require(framework == 'wpf' and profile in ('primary', 'fallback') and oracle_dir != decoy_dir, 'wrong window-state scene')
    recorder, oracle, decoy = Recorder(framework, side), FocusOracle(oracle_dir), DecoyOracle(decoy_dir)
    for name in TOOLS:
        idle = await call(wire, name, {})
        require(idle.error == 'No debug session is active. Start debugging first.' and idle.envelope.get('state') == 'idle', 'incorrect no-session reply')
        recorder.record(name + '/idle', 'no window or session was available', idle.envelope, [idle])
    foreign = await decoy_observation(decoy_dir)
    started = await call(wire, 'start_debug', {'program': str(fixture_dll), 'cwd': str(fixture_dll.parent),
                         'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(oracle_dir), FOCUS_FLAG: '1'},
                         'pre_build': False, 'stop_at_entry': False})
    require(started.error is None and started.body.get('success') is True, 'fixture launch refused')
    async with asyncio.timeout(40):
        while (raw := read_observation(oracle_dir)) is None or len((raw.get('focus') or {}).get('windows', [])) != 2:
            await asyncio.sleep(0.08)
    before = await sample(oracle, wire.next_id)
    require(foreign['pid'] != before['pid'] and all(w['hwnd'] != foreign['handle'] and w['state'] == 'Normal'
            for w in before['windows'].values()), 'expected two normal owned windows distinct from the decoy')
    # The title on the second window is a unique case-insensitive fragment, not a request to change the default.
    first = await call(wire, 'ui_restore_window', {})
    first_sample = await sample(oracle, wire.next_id)
    states = transition(before, first_sample)
    require(first.error is not None or first.body in ({'restored': True, 'window_title': t} for t in TITLES.values()),
            'the default reply names neither owned window')
    recorder.record('default-before-selection', 'observed the untouched default and both initially normal windows',
                    {'reply': first.envelope, 'states': states}, [first])
    before = first_sample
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
    return recorder


if __name__ == '__main__':
    from .native_window_read_pair import run
    run('NCD-029', TOOLS, partial(journey, profile='primary'), fallback=partial(journey, profile='fallback'),
        scope='owned-window-states')
