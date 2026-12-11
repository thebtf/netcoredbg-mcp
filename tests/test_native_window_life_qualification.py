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


@pytest.mark.parametrize('operation,args', [
    ('ui_minimize_window', {'window_title': 'Discovery Main'}),
    ('ui_move_window', {'window_title': 'Discovery Main', 'x': 330, 'y': 155}),
])
def test_bridge_less_framework_refusal_cannot_hide_a_window_effect(operation, args):
    from .native_window_state_consumer import framework_effect

    before = {'state': 'Normal', 'bounds': [240, 240, 760, 560], 'dpi': 96}
    reason = ('FlaUI bridge required for WindowPattern' if operation == 'ui_minimize_window'
              else 'FlaUI bridge required for TransformPattern')
    answer = life.Call(operation, args, {}, {'result': {'structuredContent': {'error': reason}}})
    assert framework_effect(answer, before, before, 'fallback') == {'error': reason}
    with pytest.raises(ValueError, match='changed'):
        framework_effect(answer, before, {**before, 'state': 'Minimized'}, 'fallback')


def test_framework_move_requires_physical_receiver_effect_beyond_acknowledgment():
    from .native_window_state_consumer import framework_effect

    args = {'window_title': 'Discovery Main', 'x': 330, 'y': 155}
    answer = life.Call('ui_move_window', args, {}, {'result': {'structuredContent': {'moved': True, **args}}})
    before = {'state': 'Normal', 'bounds': [240, 240, 760, 560], 'dpi': 96}
    after = {**before, 'bounds': [330, 155, 850, 475]}
    assert framework_effect(answer, before, after, 'primary') == {'moved': True, **args}
    with pytest.raises(ValueError, match='physical'):
        framework_effect(answer, before, before, 'primary')


@pytest.mark.parametrize(('profile', 'reason'), [
    ('primary', "FlaUI bridge error: Internal error: No window with title containing 'Discovery Modal' found for the connected process."),
    ('fallback', 'FlaUI bridge required for WindowPattern'),
])
def test_modal_title_refusal_requires_both_original_windows(profile, reason):
    from .native_window_state_consumer import framework_close

    root, modal = {'hwnd': '401', 'pid': 12}, {'hwnd': '404', 'pid': 12}
    before = {'windows': {'main': root, 'modal': modal}, 'closed': {}, 'retired': None}
    after = {**before, 'retired': 12}
    args = {'window_title': 'Discovery Modal'}
    answer = life.Call('ui_close_window', args, {}, {'result': {'structuredContent': {'error': reason}}})
    assert framework_close(answer, before, after, profile)['error'] == reason
    with pytest.raises(ValueError, match='changed|refusal'):
        framework_close(answer, before, {**after, 'windows': {'main': root}}, profile)
    success = life.Call('ui_close_window', args, {}, {'result': {'structuredContent': {'closed': True, **args}}})
    with pytest.raises(ValueError, match='refusal'):
        framework_close(success, before, after, profile)


def test_selected_modal_reply_requires_original_hwnd_retirement():
    from .native_window_state_consumer import framework_close

    root, modal = {'hwnd': '401', 'pid': 12}, {'hwnd': '404', 'pid': 12}
    before = {'windows': {'main': root, 'modal': modal}, 'closed': {}, 'retired': 12}
    after = {'windows': {'main': root}, 'closed': {'modal': '404'}, 'retired': 0}
    reply = {'closed': True, 'window_title': 'Discovery Modal'}
    answer = life.Call('ui_close_window', {}, {}, {'result': {'structuredContent': reply}})
    assert framework_close(answer, before, after, 'primary')['receiverRetired'] is True
    for corrupted in (before, {**after, 'closed': {'modal': '999'}}, {**after, 'retired': 800}):
        with pytest.raises(ValueError, match='retire the original modal'):
            framework_close(answer, before, corrupted, 'primary')


@pytest.mark.asyncio
async def test_modal_replay_pairs_title_refusals_and_preserves_the_native_only_close():
    from .native_window_discovery_consumer import nested_selector

    title, selector = 'Discovery Modal', {'name': 'Discovery Modal'}
    titled_close = {'name': 'ui_close_window', 'arguments': {'window_title': title}}
    switch = {'name': 'ui_switch_window', 'arguments': selector}
    selected_close = {'name': 'ui_close_window', 'arguments': {}}

    async def replay(side, profile, *, wrong_probe=False):
        pid, handle = (12, '404') if side == 'reference' else (21, '504')
        main = {'hwnd': str(int(handle) - 3), 'pid': pid}
        live = {'main': main, 'modal': {'hwnd': handle, 'pid': pid}}
        frames, samples = [], []

        def reply(params, body):
            ident = len(frames) // 2 + 1
            request = {'id': ident, 'method': 'tools/call', 'params': params}
            response = {'id': ident, 'result': {'structuredContent': body}}
            frames.extend({'direction': direction, 'text': json.dumps(message)}
                          for direction, message in (('sent', request), ('received', response)))

        def sample(label, *, original=False, closed=False):
            samples.append({'label': label, 'nextRequest': len(frames) // 2 + 1, 'observation': {
                'windows': {'main': main} if closed else live,
                'closed': {'modal': handle} if closed else {},
                'fixture': {'windows': [{'role': 'modal', 'automationId': 'DiscoveryModalWindow'}]},
                'retiredHwnd': None if original else '999' if closed and wrong_probe else handle,
                'retired': None if original else 0 if closed else pid,
            }})

        sample('original-modal', original=True)
        reason = ('FlaUI bridge required for WindowPattern' if profile == 'fallback' else
                  f"FlaUI bridge error: Internal error: No window with title containing '{title}' found for the connected process.")
        reply(titled_close, {'error': reason})
        sample('after-modal-title-refusal')
        if profile == 'primary':
            reply(switch, {'error': nested_selector(selector)} if side == 'reference' else
                  {'switched': True, 'title': title, 'automationId': 'DiscoveryModalWindow'})
            sample('after-modal-selection')
            if side == 'candidate':
                reply(selected_close, {'closed': True, 'window_title': title})
                sample('closed-modal', closed=True)
        reply({'name': 'stop_debug', 'arguments': {}}, {'state': 'idle'})
        decoys = [{**entry, 'observation': {}} for entry in samples]
        channel = life.FrameworkReplay(wire_pairs(frames), samples, decoys)

        async def sample_owned(label, roles=('main',), *, action='snapshot-sample', retired=None):
            own, _ = await channel.sample(label, roles, action, retired, None)
            return own

        recorder = life.Recorder('winforms', side, profile)
        await life._observe_framework_close(channel, sample_owned, recorder, side, profile)
        await channel.finish()
        return recorder

    def requests(row):
        return [pair['request']['params'] for pair in row['calls']]

    for profile in ('primary', 'fallback'):
        left, right = await replay('reference', profile), await replay('candidate', profile)
        rows = life._compare_framework_controls(left, right, ('ui_close_window',), profile)
        titled, = rows['tool:ui_close_window']
        assert requests(titled['reference']) == requests(titled['actual']) == [titled_close]
        assert titled['reference']['facts']['receiverRetired'] is titled['actual']['facts']['receiverRetired'] is False
        if profile == 'primary':
            selected, = rows['tool:ui_close_window/selected-modal']
            assert requests(selected['reference']) == [switch]
            assert requests(selected['actual']) == [switch, selected_close]
            assert selected['reference']['facts']['receiverRetired'] is False
            assert selected['actual']['facts']['receiverRetired'] is True
        else:
            assert len(rows) == 1
    with pytest.raises(ValueError, match='wrong framework HWND ownership probe'):
        await replay('candidate', 'primary', wrong_probe=True)


def test_framework_resize_accepts_only_the_measured_size_correction():
    from copy import deepcopy

    from .native_window_state_consumer import framework_effect
    from .test_native_window_geometry_consumer import report

    body, observed = report()
    body['window_title'] = 'Discovery Main'
    for actual in body['target_comparability']['actual'].values():
        actual['coordinate_space'] = 'screen'
    args = {'window_title': 'Discovery Main', 'width': 180, 'height': 90}
    before = {'hwnd': observed['windows']['B']['hwnd'], 'dpi': 144, 'state': 'Normal', 'bounds': [24, 36, 654, 381]}
    after = {**before, 'bounds': [24, 36, 384, 231]}

    def recorded(reply, witness=after):
        answer = life.Call('ui_resize_window', args, {}, {'result': {'structuredContent': reply}})
        return framework_effect(answer, before, witness, 'primary')

    facts = recorded(body)
    assert facts['physicalSize'] == [360, 195] and facts['comparability'] == 'MISMATCH'
    for key in ('status', 'mismatch_fields', 'actual'):
        damaged = deepcopy(body)
        damaged['target_comparability'][key] = {'status': 'MATCHED', 'mismatch_fields': [], 'actual': {}}[key]
        with pytest.raises(ValueError):
            recorded(damaged)
    with pytest.raises(ValueError, match='physical resize'):
        recorded(body, before)


def test_frozen_focus_assertion_refusal_requires_focused_editor_without_effect():
    from .native_window_focus_consumer import UNSUPPORTED_REASON, framework_focus

    args = {'action': 'assert', 'automation_id': 'ScopedKeysEditor', 'root_id': 'ScopedRoot', 'control_type': 'Edit'}
    answer = life.Call('ui_focus', args, {}, {'result': {'structuredContent': {'status': 'UNSUPPORTED', 'reason': UNSUPPORTED_REASON}}})
    editor = {'focused': True, 'text': '', 'packets': []}
    assert framework_focus(answer, editor, editor, 'fallback')['status'] == 'UNSUPPORTED'
    with pytest.raises(ValueError, match='original editor'):
        framework_focus(answer, editor, {**editor, 'focused': False}, 'fallback')


def test_window_receipt_rejects_an_unobserved_framework_profile():
    body: dict = {'id': 'tool:ui_bring_to_front', 'observed': 'WPF only'}
    for key in ('request', 'reference', 'actual'):
        body[key] = {profile: [{'framework': 'wpf'}] for profile in life.BACKENDS}
    with pytest.raises(ValueError, match='missing replayed winforms/primary/ui_bring_to_front'):
        life.add_framework_rows(body, 'ui_bring_to_front', {'primary': {'framework-foreground/winforms': {}}})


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


@pytest.mark.parametrize(('leaked_denial', 'diagnostic'), [(False, False), (True, False), (False, True)])
def test_shared_window_pair_requires_originals_and_drained_peers(monkeypatch, tmp_path, leaked_denial, diagnostic):
    from . import native_ui_qualification_pair as pair
    from .test_native_ui_qualification_pair import CONTRACT_GAPS, qualification_inputs

    scratch, package, wheel, released_bridge, fixtures, boundary = qualification_inputs(
        monkeypatch, tmp_path, **(CONTRACT_GAPS if diagnostic else {}),
    )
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
        def capture_frameworks(_prepared, _debugger, _runtime, _root, _output, stamp, *_pairs):
            assert stamp['scope'] == boundary['purpose']
            return {}

        monkeypatch.setattr(life, 'capture_frameworks', capture_frameworks)
        monkeypatch.setattr(life, 'compare_pair', lambda *_: {})
        monkeypatch.setattr(life, 'compare_foreground', lambda *_: {})
        monkeypatch.setenv('PARITY_STATE_CASE', 'wrong-stage')
        if diagnostic:
            receipt = life.capture_prepared_window_life(prepared, debugger, output, maintained_requirements=requirements,
                                                        framework_only=True)
            assert receipt == {'frameworks': {}, 'applicability': 'framework-applicability.json'} and not seen
            return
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


@pytest.mark.asyncio
@pytest.mark.parametrize('actual_id', ['ExpectedFrameworkRoot', 'OtherFrameworkRoot'])
async def test_framework_foreground_replay_requires_the_fixture_root_id(tmp_path, actual_id):
    from .test_native_ui_qualification_composed import fixture
    from .test_native_window_fallback_consumer import _decoy

    program = tmp_path / 'fixture.dll'
    directory = tmp_path / 'fixture'
    expected_id = 'ExpectedFrameworkRoot'
    receiver = fixture()
    receiver['windows'][0]['automationId'] = expected_id
    title = receiver['windows'][0]['title']
    pid, hwnd = receiver['pid'], '333'
    window = {'pid': pid, 'hwnd': hwnd, 'state': 'Normal'}
    samples, decoys = [], []
    for seq, (label, ident) in enumerate((('initial', 2), ('before-foreground', 3), ('after-foreground', 4)), 1):
        decoy = _decoy(seq=seq)
        minimize = label == 'before-foreground'
        original = {'fixture': {**receiver, 'seq': seq}, 'retiredHwnd': None,
                    'windows': {'main': dict(window, state='Minimized') if minimize else window},
                    'foreground': [int(decoy['handle']), decoy['pid']] if minimize else [int(hwnd), pid]}
        foreign = {'fixture': decoy, 'window': {'pid': decoy['pid'], 'hwnd': decoy['handle']}}
        samples.append({'label': label, 'nextRequest': ident, 'observation': original})
        decoys.append({'label': label, 'nextRequest': ident, 'observation': foreign})
    facts = {'hwnd': int(hwnd), 'target': {'hwnd': int(hwnd), 'expected_pid': pid, 'observed_pid': pid},
             'foreground': {'hwnd': int(hwnd), 'pid': pid}, 'foreground_matches_target': True,
             'activation_requested': True, 'activation_attempted': True, 'activation_api_result': True,
             'activated': True, 'stealth_mode': False}
    launch = {'program': str(program), 'cwd': str(program.parent), 'pre_build': False, 'stop_at_entry': False,
              'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_COMPOSED_CAPTURE': '1'},
              'stealth_mode': False}
    wire = {}
    for ident, (name, args, body) in enumerate((
        ('start_debug', launch, {'success': True}), ('get_debug_state', {}, {'debuggeePid': pid}),
        ('ui_bring_to_front', {}, facts), ('ui_get_window_tree', {'max_depth': 1, 'max_children': 2},
          {'count': 1, 'primary': title, 'windows': [{'name': title, 'automationId': actual_id}]}),
        ('stop_debug', {}, {'state': 'idle'}),
    ), 1):
        wire[ident] = {'request': {'id': ident, 'params': {'name': name, 'arguments': args}},
                       'response': {'id': ident, 'result': {'structuredContent': body}}}
    replay = life.FrameworkReplay(wire, samples, decoys)
    journey = life.framework_journey(replay, program, directory, 'winforms', 'candidate', 'primary', front=True)
    if actual_id != expected_id:
        with pytest.raises(ValueError, match='lost the original framework root'):
            await journey
    else:
        recorder, _, _ = await journey
        await replay.finish()
        assert recorder.rows['tool:ui_bring_to_front']['facts']['providerRoot'] == title


@pytest.mark.parametrize('failure', ['scenario', 'both', 'cleanup'])
def test_failed_framework_cell_retains_occupied_gap_instead_of_a_comparison(tmp_path, monkeypatch, failure):
    from types import SimpleNamespace

    fixture_paths = {}
    for framework, fixture_name in life.FRAMEWORK_FIXTURES.items():
        dll = tmp_path / fixture_name
        dll.write_bytes(framework.encode())
        exe = dll.with_suffix('.exe')
        exe.write_bytes(b'host')
        fixture_paths[framework] = {'dll': str(dll), 'exe': str(exe), 'dllSha256': sha256(dll), 'exeSha256': sha256(exe)}
    entry, bridge = tmp_path / 'entry.exe', tmp_path / 'FlaUIBridge.exe'
    prepared = SimpleNamespace(scratch=tmp_path, fixtures=fixture_paths,
                               primary=SimpleNamespace(host=entry, bridge=bridge),
                               fallback=SimpleNamespace(host=entry, bridge=None))

    async def absent_original(side, framework, paths, workspace, output, proof, profile, **options):
        assert (side, framework, profile, options['window_stage']) == ('reference', 'winforms', 'primary', 'reads')
        save(output / 'winforms-reference-wire.json', exchange(False))
        clean = {'pid': 1, 'exit_code': 0, 'forced': False, 'remaining_observed_processes': 0}
        save(output / 'winforms-reference-processes.json', {'peer': clean, 'decoy': {**clean, 'pid': 2, 'forced': failure != 'scenario'}})
        if failure != 'cleanup':
            raise ValueError('missing close postcondition')

    monkeypatch.setattr(life, 'capture_side', absent_original)
    output = tmp_path / 'evidence'
    error = 'cleanup unconfirmed' if failure == 'cleanup' else 'missing close postcondition'
    with pytest.raises(ValueError, match=error):
        life.capture_frameworks(prepared, entry, entry, tmp_path / 'work', output, {}, {}, (entry, bridge), (entry, bridge))
    stage = output / 'raw/framework-controls/winforms'
    gap = load(stage / 'primary-gap.json')
    assert gap['phase'] == 'reference' and error in gap['error']
    if failure == 'both':
        assert 'cleanup unconfirmed' in gap['cleanupError']
    assert 'ui_close_window' in gap['operations'] and 'winforms-reference-wire.json' in gap['raw']
    assert not (stage / 'primary-comparison.json').exists()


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
    cells = {}
    for profile in life.BACKENDS:
        cells[profile] = {}
        for framework in life.FRAMEWORK_FIXTURES:
            for stage, tools in life.FRAMEWORK_JOURNEYS.items():
                cells[profile][f'{stage}/{framework}'] = {}
                for tool in tools:
                    key = f'tool:{tool}'
                    args = {'window_title': 'Discovery Main'} if tool == 'ui_move_window' else {}
                    base = row(stage, key, tool, args)[2]
                    paired = {side: {**base[side], 'receiver': {'wire': f'raw/{stage}/{framework}/{side}.json'}}
                              for side in ('actual', 'reference')}
                    cells[profile][f'{stage}/{framework}'][key] = [
                        {**base, **paired, 'framework': framework, 'expectation': 'replayed'},
                    ]
    groups = life._prepared_groups(tmp_path, {}, {}, framework_cells=cells)
    assert set(groups) == options.keys()
    for tool, fields in options.items():
        assert {record['id'] for record in groups[tool]} == {f'tool:{tool}', *(f'tool:{tool}/{field}' for field in fields)}
    foreground, = groups['ui_bring_to_front']
    for profile, prefix in (('primary', ''), ('fallback', 'fallback-')):
        assert [row['receiver']['wire'] for row in foreground['actual'][profile]] == [
            f'raw/foreground/{prefix}wpf-candidate-wire.json',
            f'raw/foreground-denial/{prefix}wpf-candidate-wire.json',
            'raw/framework-foreground/winforms/actual.json',
            'raw/framework-foreground/avalonia/actual.json',
        ]
        anchors = {entry['id']: entry for entry in groups['ui_move_window']}
        assert [entry['framework'] for entry in anchors['tool:ui_move_window/window_title']['actual'][profile][1:]] == ['winforms', 'avalonia']
        assert len(anchors['tool:ui_move_window/x']['actual'][profile]) == 1
