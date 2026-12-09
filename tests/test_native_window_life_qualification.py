import json
import os

import pytest

from . import native_window_life_qualification as life
from .native_replacement_verify import load, save, sha256
from .native_window_life_qualification import bind_pairs, guard_samples, wire_pairs


def test_denial_cannot_be_attested_by_a_replacement_or_missing_original_owner():
    witness = {'pid': 12, 'processStartTicks': '100', 'handle': '34'}
    labels = ['initial-decoy', 'before-foreground', 'after-foreground', 'released-foreground']
    rows = [{'label': label, 'observation': {**witness, 'seq': i}} for i, label in enumerate(labels)]
    assert [sample['seq'] for sample in guard_samples(rows)] == [1, 2, 3]
    with pytest.raises(ValueError, match='missing ordered'):
        guard_samples(rows[1:])
    rows[2]['observation']['processStartTicks'] = '101'
    with pytest.raises(ValueError, match='original receiver'):
        guard_samples(rows)


def exchange(value):
    request = {'id': 8, 'method': 'tools/call', 'params': {'name': 'ui_move_window', 'arguments': {'x': 99, 'y': 1}}}
    reply = {'id': 8, 'result': {'content': [{'type': 'text', 'text': json.dumps({'moved': value})}]}}
    return [{'direction': side, 'text': json.dumps(frame)} for side, frame in [('sent', request), ('received', reply)]]


def test_receipt_rejects_a_substituted_original_response():
    original = wire_pairs(exchange(False))
    with pytest.raises(ValueError, match='original MCP frames'):
        bind_pairs(list(wire_pairs(exchange(True)).values()), original)
    bind_pairs(list(original.values()), original)


def test_an_unanswered_or_twice_answered_window_call_has_no_receipt():
    frames = exchange(True)
    with pytest.raises(ValueError, match='incomplete'):
        wire_pairs(frames[:1])
    with pytest.raises(ValueError, match='duplicate'):
        wire_pairs(frames + [frames[1]])


@pytest.mark.parametrize('leaked_denial', [False, True])
def test_shared_window_pair_requires_originals_and_drained_peers(monkeypatch, tmp_path, leaked_denial):
    from . import native_ui_qualification_pair as pair
    from .test_native_ui_qualification_pair import qualification_inputs

    scratch, package, wheel, released_bridge, fixtures, _ = qualification_inputs(monkeypatch, tmp_path)
    debugger = scratch / 'netcoredbg.exe'
    debugger.write_bytes(b'debugger')
    requirements = scratch / 'lock' / 'dependencies.txt'
    requirements.parent.mkdir()
    requirements.write_bytes(b'frozen requirements')
    output = scratch / 'window-life'
    seen, staged = [], []

    with pair.prepared_pair('a' * 40, package, wheel, released_bridge, fixtures) as prepared:
        def stage_delta(root, deps, primary):
            assert deps == requirements and primary
            staged.append(root)
            entry, bridge = root / 'maintained.exe', root / 'FlaUIBridge.exe'
            entry.write_bytes(b'maintained launcher')
            bridge.write_bytes(b'maintained bridge')
            provenance = {'sourceSha': life.MAINTAINED, 'entry': str(entry), 'entrySha256': sha256(entry),
                          'wheelSha256': 'e' * 64, 'bridgeSha256': sha256(bridge)}
            return entry, bridge, provenance

        async def observe(side, framework, paths, workspace, raw, _proof, profile, *, journey, tools, window_stage):
            _, entry, bridge, _, _ = paths
            assert os.environ['PARITY_CARD'] == 'NCD-006' and os.environ['PARITY_READ_PROFILE'] == 'both'
            assert framework == 'wpf' and workspace.parent.name == window_stage
            seen.append((window_stage, profile, side))
            if side == 'reference':
                if window_stage.startswith('foreground'):
                    assert entry == staged[0] / 'maintained.exe'
                    assert bridge == (staged[0] / 'FlaUIBridge.exe' if profile == 'primary' else None)
                else:
                    assert str(entry) == prepared.wheel['entry']
                    assert bridge == (released_bridge if profile == 'primary' else None)
            else:
                active = prepared.primary if profile == 'primary' else prepared.fallback
                assert entry == active.host and bridge == active.bridge
            failed = leaked_denial and (window_stage, profile, side) == ('foreground-denial', 'primary', 'candidate')
            label = ('fallback-' if profile == 'fallback' else '') + 'wpf-' + side
            clean = {'pid': 1, 'exit_code': 0, 'forced': False, 'remaining_observed_processes': 0}
            save(raw / f'{label}-processes.json', {'peer': clean, 'decoy': {**clean, 'forced': failed}})
            return object()

        monkeypatch.setattr(life, 'DIGEST', prepared.wheel['sha256'])
        monkeypatch.setattr(life, 'maintained_install', stage_delta)
        monkeypatch.setattr(life, 'capture_side', observe)
        monkeypatch.setattr(life, 'compare_pair', lambda *_: {})
        monkeypatch.setattr(life, 'compare_foreground', lambda *_: {})
        monkeypatch.setenv('PARITY_STATE_CASE', 'wrong-stage')
        failure = (pytest.raises(ValueError, match='cleanup unconfirmed') if leaked_denial
                   else pytest.raises(FileNotFoundError, match='wpf-reference-wire.json'))
        with failure:
            life.capture_prepared_window_life(prepared, debugger, output, maintained_requirements=requirements)

        finished = life.STAGES[:-1] if leaked_denial else life.STAGES
        expected = [(stage, profile, side) for stage in life.STAGES for profile in pair.PROFILES
                    for side in ('reference', 'candidate')]
        assert seen == (expected[:-2] if leaked_denial else expected) and len(staged) == 1
        assert os.environ['PARITY_STATE_CASE'] == 'wrong-stage'
        for stage in finished:
            summary = load(output / 'raw' / stage / 'summary.json')
            assert summary['card'] == 'NCD-006' and summary['comparedProfiles'] == list(pair.PROFILES)
            assert ('activeReference' in summary) == stage.startswith('foreground')
        assert (output / 'raw' / 'foreground-denial' / 'summary.json').exists() is not leaked_denial


@pytest.mark.parametrize('denied', [False, True])
def test_foreground_replay_requires_the_original_grant_or_independent_denial(tmp_path, denied):
    from .test_native_control_focus_consumer import raw
    from .test_native_window_focus_consumer import _decoy

    start, end = (raw(None), raw(None)) if denied else (raw('A'), raw('B'))
    owner = _decoy(1)
    pid = start['pid']
    hwnds = {window['role']: int(window['handle']) for window in start['focus']['windows']}
    target = hwnds['B']
    foreign = int(owner['handle'])
    for seq, witness, role in ((7, start, 'A'), (8, end, 'B')):
        witness['seq'] = seq
        witness['focus'].update(foregroundRole=None if denied else role,
                                keyboardWindowRole=None if denied else role,
                                observedForegroundHwnd=foreign if denied else hwnds[role],
                                observedForegroundPid=owner['pid'] if denied else pid)
    samples = [{'label': 'focus-sample', 'observation': witness, 'nextRequest': ident}
               for ident, witness in ((11, start), (12, end))]
    labels = ['initial-decoy', 'before-foreground', 'after-foreground']
    if denied:
        labels.append('released-foreground')
    guards = []
    for seq, label in enumerate(labels, 1):
        sample = _decoy(seq)
        if denied:
            sample['foregroundGuard'] = {'state': 'released' if seq == 4 else 'locked',
                                         'foregroundHwnd': foreign, 'keyboardHwnd': foreign}
        guards.append({'label': label, 'observation': sample})
    journal = tmp_path / 'decoy-witnesses.jsonl'
    journal.write_text('\n'.join(map(json.dumps, guards)), encoding='utf-8')
    request = {'id': 11, 'method': 'tools/call', 'params': {'name': 'ui_bring_to_front', 'arguments': {}}}
    payload = {'hwnd': target, 'target': {'hwnd': target, 'expected_pid': pid, 'observed_pid': pid},
               'foreground': {'hwnd': foreign if denied else target, 'pid': owner['pid'] if denied else pid},
               'foreground_matches_target': not denied, 'activation_requested': True, 'activation_attempted': True,
               'activation_api_result': not denied, 'activated': not denied, 'stealth_mode': False}
    response = {'id': 11, 'result': {'structuredContent': {'data': payload}}}
    frames = [{'direction': direction, 'text': json.dumps(message)}
              for direction, message in (('sent', request), ('received', response))]

    def replay():
        return life.foreground_side(wire_pairs(frames), frames, samples, lambda name: tmp_path / name,
                                    'fallback', 'reference', denied).rows['tool:ui_bring_to_front']

    proven = replay()
    assert proven['raw'] == [{'request': request, 'response': response}]
    assert proven['facts']['receiverTransition'] is not denied
    if denied:
        journal.write_text('\n'.join(map(json.dumps, guards[:-1])), encoding='utf-8')
        with pytest.raises(ValueError, match='missing ordered foreground guard witnesses'):
            replay()
    else:
        end['focus'].update(start['focus'])
        with pytest.raises(ValueError, match='no actual foreground transition'):
            replay()


def test_replayed_window_groups_include_every_argument_and_both_foreground_outcomes(monkeypatch, tmp_path):
    window = ('window_title',)
    options = {
        'ui_focus': ('action', 'automation_id', 'control_type', 'name', 'root_id', 'xpath'),
        'ui_get_focused_element': (),
        'ui_maximize_window': window,
        'ui_minimize_window': window,
        'ui_restore_window': window,
        'ui_set_focus': ('automation_id', 'control_type', 'name', 'root_id', 'xpath'),
        'ui_move_window': (*window, 'x', 'y'),
        'ui_resize_window': (*window, 'height', 'width'),
        'ui_close_window': window,
        'ui_bring_to_front': (),
    }

    def row(stage, key, tool, args):
        paired = {'calls': [{'request': {'params': {'name': tool, 'arguments': args}}}], 'facts': {}}
        return stage, key, {'observed': stage, 'actual': paired, 'reference': paired}

    pools = {}
    for profile in ('primary', 'fallback'):
        pool = pools[profile] = []
        for index, (tool, fields) in enumerate(options.items()):
            stage = 'reads' if index < 2 else 'foreground' if tool == 'ui_bring_to_front' else 'controls'
            pool.append(row(stage, f'tool:{tool}', tool, dict.fromkeys(fields, 'supplied')))
        for key in (('optional-id-b', 'tool:ui_set_focus/xpath') if profile == 'fallback'
                    else ('missing-control-with-xpath',)):
            pool.append(row('controls', key, 'ui_set_focus', {'xpath': 'supplied'}))
        pool.append(row('foreground-denial', 'ui_bring_to_front', 'ui_bring_to_front', {}))
    monkeypatch.setattr(life, 'collect', lambda *_args, **_kwargs: pools)
    groups = life._prepared_groups(tmp_path, {}, {})
    assert set(groups) == options.keys()
    for tool, fields in options.items():
        assert {record['id'] for record in groups[tool]} == {f'tool:{tool}', *(f'tool:{tool}/{field}' for field in fields)}
    foreground, = groups['ui_bring_to_front']
    for profile, prefix in (('primary', ''), ('fallback', 'fallback-')):
        assert [row['receiver']['wire'] for row in foreground['actual'][profile]] == [
            f'raw/foreground/{prefix}wpf-candidate-wire.json',
            f'raw/foreground-denial/{prefix}wpf-candidate-wire.json',
        ]
