"""Data-only controls for the installed keyboard evidence boundary."""

import json
from copy import deepcopy
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from . import native_keyboard_qualification as qualification
from . import native_keyboard_qualification_editor as editor
from .native_scoped_keys_consumer import SIGNATURE


@pytest.mark.parametrize('changed', [None, 'exitRequested', 'visible', 'sampledSeq', 'seq', 'pid', 'handle',
                                     'processStartTicks', 'events', 'childEvents', 'packets',
                                     'activation', 'focus-loss', 'bad-counter', 'unknown-counter'])
def test_terminal_decoy_needs_the_original_clean_input_history(changed):
    last = dict(role='decoy', exitRequested=False, visible=True, sampledSeq=12, seq=12, pid=79,
                processStartTicks='1234', handle='123', keyboard={'packets': []},
                events=dict(key=0, mouse=0, invoke=0, activated=1, focus=1), childEvents=dict(mouse=0, focus=1))
    final = {key: value for key, value in last.items() if key != 'keyboard'}
    final.update(exitRequested=True, visible=False, seq=2147483648,
                 events={**last['events'], 'activated': 2, 'focus': 2})
    if changed in (None, 'activation'):
        if changed == 'activation':
            final['childEvents'] = dict(mouse=0, focus=2)
        qualification.check_decoy_exit(last, final)
        return
    if changed in ('focus-loss', 'bad-counter', 'unknown-counter'):
        final['childEvents'] = dict(mouse=0, focus={'focus-loss': 0, 'bad-counter': True, 'unknown-counter': 2}[changed])
        if changed == 'unknown-counter':
            final['childEvents']['other'] = 0
    elif changed == 'packets':
        last['keyboard']['packets'].append({'key': 'r'})
    else:
        final[changed] = dict(exitRequested=False, visible=True, sampledSeq=11, seq=12, pid=78, handle='456',
                              processStartTicks='1245', events=dict(key=1, mouse=0, invoke=0),
                              childEvents=dict(mouse=1, focus=1))[changed]
    with pytest.raises(ValueError, match='decoy at exit'):
        qualification.check_decoy_exit(last, final)


def test_prepared_keyboard_reaches_package_input_validation_without_digest_in_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(qualification, 'require_runner', lambda _: None)
    admitted = SimpleNamespace(
        boundary=dict(card='NCD-006', sourceSha='a' * 40, platform='windows-x64',
                      runnerImage='win25:fixture', runId=12, attempt=1, jobId=14),
        identity={'packageSha256': 'b' * 64, 'members': {}}, scratch=tmp_path,
        wheel={'path': str(tmp_path / 'absent.whl')},
    )
    with pytest.raises(ValueError, match='missing frozen keyboard wheel'):
        qualification.capture_prepared_keyboard(admitted, tmp_path / 'netcoredbg.exe', tmp_path / 'evidence')


def test_keyboard_field_with_only_a_tool_level_wheel_call_cannot_pass(tmp_path, monkeypatch):
    tool = 'ui_send_keys'
    descriptor = qualification.frozen_profiles()[1][tool]
    baseline = {'files': {}, 'sha256': {}, 'receiverSamples': [], 'decoySamples': [],
                'descriptors': {tool: descriptor}, 'calls': {'tool:' + tool: [3]}}
    stages = {
        'editor-primary': baseline | {
            'descriptors': {tool: descriptor | {'description': qualification.DESCRIPTIONS[tool]}},
            'requests': {3: frame_pair(3, tool, {'name': 'editor', 'keys': '{F7}'}, {})['request']},
        },
        'editor-wheel-primary': baseline | {'requests': {3: frame_pair(3, tool, {'automation_id': 'editor', 'keys': '{F7}'}, {})['request']}},
    }
    stamp = {'releasedEntry': 'wheel-entry', 'releasedEntrySha256': 'entry-sha',
             'releasedBridge': 'wheel-bridge', 'releasedBridgeSha256': 'bridge-sha'}
    reference = tmp_path / 'reference'
    reference.mkdir()
    (reference / 'installed-wheel.json').write_text(json.dumps({
        'wheelSha256': qualification.DIGEST, 'commit': qualification.RELEASE,
        'entry': 'wheel-entry', 'entrySha256': 'entry-sha', 'bridge': 'wheel-bridge', 'bridgeSha256': 'bridge-sha',
    }), encoding='utf-8')
    monkeypatch.setattr(qualification, 'PAIRED_STAGES', tuple(stages))
    monkeypatch.setattr(qualification, 'frozen_profiles', lambda: ({tool: {'name': {}}}, {tool: descriptor}))
    monkeypatch.setattr(qualification, 'stage_origin', lambda *args, **kwargs: stages[args[2]])

    with pytest.raises(ValueError, match='no current released request exercised ui_send_keys/name'):
        qualification.paired_groups(tmp_path, stamp, relative_to=tmp_path)


@pytest.mark.parametrize(('side', 'recipient'), [('candidate', 'ScopedKeysEditor'), ('reference', 'ScopedKeysNext')])
@pytest.mark.parametrize('changed', [None, 'field', 'recipient', 'decoy', 'missing-packets', 'repeated-decoy', 'skipped-decoy'])
def test_targeted_name_replay_requires_real_arguments_and_the_side_specific_recipient(monkeypatch, side, recipient, changed):
    case = next(case for case in editor.SELECTOR_CASES if case.label == 'targeted-name')
    monkeypatch.setattr(editor, 'SELECTOR_CASES', (case,))
    owned, decoy = neutral_receivers()
    initial = owned['keyboard'] | {'foreground': '510', 'focus': 'ScopedKeysEditor'}
    before = initial | {'focus': 'ScopedKeysNext'}
    actual_recipient = recipient
    if changed == 'recipient':
        actual_recipient = 'ScopedKeysNext' if recipient == 'ScopedKeysEditor' else 'ScopedKeysEditor'
    packets = [dict(hwnd='510', foreground='510', focus=actual_recipient, vk=118, scan=65, extended=False,
                    down=down, signature=SIGNATURE) for down in (True, False)]
    after = before | {'focus': actual_recipient, 'packets': [] if changed == 'missing-packets' else packets}
    arguments = {'name': 'Owned keyboard editor', 'keys': '{F7}'} if changed != 'field' else {'keys': '{F7}'}
    calls = [frame_pair(11, 'ui_set_focus', {'automation_id': 'ScopedKeysNext'}, {'focused': True}),
             frame_pair(12, 'ui_send_keys', arguments, {'sent': True, 'keys': '{F7}', 'method': 'bridge'}),
             frame_pair(13, 'stop_debug', {}, {'success': True})]
    journal = [bracket(label, ident, owned | {'seq': ident, 'appliedActions': ['snapshot-sample'], 'rejections': [], 'keyboard': keyboard})
               for label, ident, keyboard in [('targeted-name-before', 12, before), ('targeted-name-after', 13, after)]]
    final_decoy = deepcopy(decoy)
    if changed == 'decoy':
        final_decoy['events']['key'] += 1
    final_decoy['sampledSeq'] = {'repeated-decoy': 1, 'skipped-decoy': 3}.get(changed, 2)
    decoys = [bracket('targeted-name-before', 12, decoy), bracket('targeted-name-after', 13, final_decoy)]
    proof = replay_proof(calls, journal, decoys)

    if changed is None:
        assert qualification.replay_selectors(proof, initial, side, 'primary') == after
        assert proof.groups == {'selector:targeted-name': [12]}
    else:
        with pytest.raises(ValueError, match='wrong original ui_send_keys dispatch|wrong packet count|independent decoy received input|decoy sample sequence'):
            qualification.replay_selectors(proof, initial, side, 'primary')


@pytest.mark.parametrize(('changed', 'reason'), [
    (None, None),
    ('missing-effect', 'wrong packet count'),
    ('wrong-focus', 'failed to establish contrasting focus'),
    ('wrong-foreground', 'failed to establish contrasting focus'),
    ('stale-sample', 'did not acknowledge a fresh snapshot'),
    ('wrong-bracket', 'missing or repeated original receiver bracket'),
    ('extra-focus', 'wrong original ui_key_sequence dispatch'),
])
def test_scoped_root_replay_requires_fresh_already_focused_receiver_and_f7(monkeypatch, changed, reason):
    case = next(case for case in editor.SELECTOR_CASES if case.label == 'scoped-root')
    monkeypatch.setattr(editor, 'SELECTOR_CASES', (case,))
    owned, decoy = neutral_receivers()
    hwnd = '1245538'
    prior, recipient = 'ScopedKeysEditor', 'ScopedKeysNext'
    packets = [dict(hwnd=hwnd, foreground=hwnd, focus=focus, vk=118, scan=65, extended=False,
                    down=down, signature=SIGNATURE) for focus in (prior, recipient) for down in (True, False)]
    initial = owned['keyboard'] | {'hwnd': hwnd, 'foreground': hwnd, 'focus': prior, 'packets': packets[:2]}
    before = initial.copy()
    if changed == 'wrong-focus':
        before['focus'] = recipient
    elif changed == 'wrong-foreground':
        before['foreground'] = '511'
    after = initial | {'focus': recipient, 'packets': initial['packets'] if changed == 'missing-effect' else packets}
    body = {'status': 'PASS', 'sent_keys': ['F7'], 'sent_count': 1, 'final_held_modifiers': [],
            'focused': {'automationId': recipient, 'foreground_verified': True, 'target_focus_verified': True},
            'release_result': {'released': True}}
    calls = [frame_pair(37, 'ui_key_sequence', {'root_id': recipient, 'keys': ['F7'], 'modifiers': []}, body),
             frame_pair(38, 'stop_debug', {}, {'success': True})]
    if changed == 'extra-focus':
        calls[0] = frame_pair(37, 'ui_set_focus', {'automation_id': prior}, {'focused': True})
    journal = [bracket(label, ident, owned | {'seq': seq, 'appliedActions': ['snapshot-sample'], 'rejections': [], 'keyboard': keyboard})
               for label, ident, seq, keyboard in [
                   ('scoped-name-after', 37, 27, initial),
                   ('scoped-root-before', 38 if changed == 'wrong-bracket' else 37, 27 if changed == 'stale-sample' else 28, before),
                   ('scoped-root-after', 38, 29, after),
               ]]
    decoys = [bracket('scoped-root-before', 37, decoy), bracket('scoped-root-after', 38, dict(decoy, sampledSeq=2))]
    proof = replay_proof(calls, journal, decoys)
    current = proof.keyboard('scoped-name-after', fresh=True)

    if reason is None:
        assert qualification.replay_selectors(proof, current, 'candidate', 'primary') == after
        assert proof.groups == {'selector:scoped-root': [37]}
        assert proof.take('stop_debug', {}).request['id'] == 38
    else:
        with pytest.raises(ValueError, match=reason):
            qualification.replay_selectors(proof, current, 'candidate', 'primary')


@pytest.mark.parametrize('changed', [None, 'empty-sent-keys', 'contradictory-sent-keys', 'untyped-error', 'packet', 'escaped-bracket'])
def test_scoped_xpath_refusal_requires_typed_zero_delivery_and_brackets(changed):
    case = next(case for case in editor.SELECTOR_CASES if case.label == 'scoped-xpath')
    owned, _ = neutral_receivers()
    before = owned['keyboard'] | {'foreground': '510', 'focus': 'ScopedKeysNext'}
    after = deepcopy(before)
    if changed == 'packet':
        after['packets'].append({'vk': 118, 'down': True})
    if changed == 'escaped-bracket':
        after['hwnd'] = '511'
    reason = 'The scoped key XPath did not identify the requested control.'
    body = {'error': reason} if changed == 'untyped-error' else {
        'status': 'FAIL', 'reason': reason, 'sent_count': 0, 'final_held_modifiers': [],
    }
    if changed in ('empty-sent-keys', 'contradictory-sent-keys'):
        body['sent_keys'] = ['F7'] if changed == 'contradictory-sent-keys' else []
    args = {'automation_id': 'ScopedKeysEditor', 'xpath': "//*[@AutomationId='ScopedKeysNext']", 'keys': ['F7'], 'modifiers': []}
    frames = frame_pair(12, 'ui_key_sequence', args, body)
    reply = qualification.Call('ui_key_sequence', args, frames['request'], frames['response'])
    if changed in (None, 'empty-sent-keys'):
        editor.check_selector_effect(case, 'candidate', reply, before, after)
    else:
        with pytest.raises(ValueError, match='wrong scoped key reply|selector did not refuse before dispatch'):
            editor.check_selector_effect(case, 'candidate', reply, before, after)


@pytest.mark.parametrize('side', ['candidate', 'reference'])
@pytest.mark.parametrize('changed', [None, 'missing-before', 'missing-after', 'stale-caret', 'selection',
                                     'repeat', 'other-window', 'other-editor'])
def test_linked_root_requires_one_append_and_collapsed_selection_on_the_original_editor(side, changed):
    case = next(case for case in editor.SELECTOR_CASES if case.label == 'fallback-linked-root')
    owned, _ = neutral_receivers()
    before = owned['keyboard'] | {'foreground': '510', 'focus': 'ScopedKeysNext', 'text': '😀\r\nb',
                                  'caretIndex': 5, 'selectionStart': 5, 'selectionLength': 0}
    packets = [dict(hwnd='510', foreground='511' if changed == 'other-window' else '510',
                    focus='ScopedKeysEditor', vk=0xE7, scan=0, extended=False, down=down,
                    signature=SIGNATURE if side == 'candidate' else 0) for down in (True, False)]
    after = before | {'focus': 'ScopedKeysEditor', 'text': before['text'] + 'r', 'caretIndex': 6, 'selectionStart': 6,
                      'packets': packets * 2 if changed == 'repeat' else packets}
    if changed == 'missing-before':
        del before['selectionStart']
    elif changed == 'missing-after':
        del after['caretIndex']
    elif changed == 'stale-caret':
        after['caretIndex'] = 5
    elif changed == 'selection':
        after['selectionLength'] = 1
    elif changed == 'other-editor':
        after['nextText'] = 'r'
    args = {'automation_id': 'ScopedKeysEditor', 'root_id': 'ScopedRoot', 'keys': 'r'}
    frames = frame_pair(22, 'ui_send_keys', args, {'sent': 'r', 'method': 'element_search'})
    reply = qualification.Call('ui_send_keys', args, frames['request'], frames['response'])

    if changed is None:
        editor.check_selector_effect(case, side, reply, before, after)
    else:
        with pytest.raises(ValueError):
            editor.check_selector_effect(case, side, reply, before, after)


@pytest.mark.parametrize('changed', [None, 'wrong-title', 'wrong-key', 'wrong-window'])
def test_wheel_fallback_name_replays_current_document_title_and_real_end(monkeypatch, changed):
    case = next(case for case in editor.SELECTOR_CASES if case.label == 'fallback-document-name')
    monkeypatch.setattr(editor, 'SELECTOR_CASES', (case,))
    owned, decoy = neutral_receivers()
    initial = owned['keyboard'] | {'foreground': '510', 'focus': 'ScopedKeysEditor', 'text': 'written r'}
    before = initial | {'focus': 'ScopedKeysNext'}
    name = 'Owned keyboard editor' if changed == 'wrong-title' else 'written r'
    calls = [frame_pair(11, 'ui_set_focus', {'automation_id': 'ScopedKeysNext'}, {'focused': True}),
             frame_pair(12, 'ui_send_keys', {'name': name, 'control_type': 'Edit', 'keys': '{END}'},
                        {'sent': '{END}', 'method': 'element_search'}),
             frame_pair(13, 'stop_debug', {}, {'success': True})]
    packets = [dict(hwnd='511' if changed == 'wrong-window' else '510', foreground='510', focus='ScopedKeysEditor',
                    vk=118 if changed == 'wrong-key' else 35, down=down, signature=0) for down in (True, False)]
    after = initial | {'packets': packets}
    journal = [bracket(label, ident, owned | {'seq': ident, 'appliedActions': ['snapshot-sample'], 'rejections': [], 'keyboard': keyboard})
               for label, ident, keyboard in [('fallback-document-name-before', 12, before), ('fallback-document-name-after', 13, after)]]
    decoys = [bracket('fallback-document-name-before', 12, decoy), bracket('fallback-document-name-after', 13, dict(decoy, sampledSeq=2))]
    proof = replay_proof(calls, journal, decoys)

    if changed is None:
        assert qualification.replay_selectors(proof, initial, 'reference', 'fallback') == after
    else:
        with pytest.raises(ValueError, match='wrong original ui_send_keys dispatch|released typing missed its original recipient'):
            qualification.replay_selectors(proof, initial, 'reference', 'fallback')


def scope_observations():
    hwnd, sibling, pid, birth = '510', '511', 42, '638000000000000000'
    packets = [dict(zip(('vk', 'scan', 'extended', 'down'), edge, strict=True), signature=SIGNATURE,
                    hwnd=hwnd, foreground=hwnd, focus='ScopedKeysNext', observedMs=10 + ordinal)
               for ordinal, edge in enumerate(editor.DOWNS + editor.F8 + editor.UPS)]
    transition = {'ordinal': 4, 'packetTick': 13, 'transitionTick': 13, 'before': hwnd, 'after': sibling,
                  'originalRoot': hwnd, 'siblingRoot': sibling, 'originalPid': pid, 'siblingPid': pid,
                  'focus': 'ScopedKeysSiblingOnly'}

    def observation(foreground, count, pressed):
        return {'pid': pid, 'birth': birth, 'foreground': int(foreground), 'owners': [pid, pid],
                'roots': [int(hwnd), int(sibling)], 'pressed': pressed,
                'keyboard': {'hwnd': hwnd, 'foreground': foreground, 'scopeLoss': transition if count else None,
                             'packets': packets[:count], 'text': 'first', 'nextText': 'second',
                             'sibling': {'hwnd': sibling, 'packets': []}}}

    return (observation(hwnd, 0, []), observation(sibling, 4, editor.OWED),
            observation(sibling, 4, editor.OWED), observation(hwnd, 6, []))


@pytest.mark.parametrize('changed', [None, 'confirmed', 'wrong-owner', 'not-attempted', 'os-refusal', 'foreign', 'signed-input', 'owed-release'])
def test_no_debt_requires_independent_restoration_not_activation_ack(changed):
    original = scope_observations()[0]
    before = deepcopy(original['keyboard'])
    hwnd, pid = original['foreground'], original['pid']
    reply = {'activated': changed == 'confirmed', 'hwnd': hwnd,
             'target': {'hwnd': hwnd, 'expected_pid': pid, 'observed_pid': pid},
             'foreground': {'hwnd': hwnd, 'pid': pid}, 'foreground_matches_target': True,
             'activation_requested': True, 'activation_attempted': True, 'activation_api_result': True,
             'stealth_mode': False}
    if changed == 'wrong-owner':
        reply['target']['observed_pid'] = pid + 1
    elif changed == 'not-attempted':
        reply.update(activation_attempted=False, activation_api_result=None)
    elif changed == 'os-refusal':
        reply['activation_api_result'] = False
    elif changed == 'foreign':
        original['foreground'] = int(before['sibling']['hwnd'])
    elif changed == 'signed-input':
        original['keyboard']['packets'].append({'signature': SIGNATURE})
    elif changed == 'owed-release':
        reply['scoped_key_release'] = {'released': False, 'unreleased_keys': ['ctrl']}
    response = SimpleNamespace(error=None, body=reply)
    if changed is None or changed == 'confirmed':
        editor.check_focus_restored(response, before, original)
    else:
        with pytest.raises(ValueError, match='foreground restoration without debt'):
            editor.check_focus_restored(response, before, original)


@pytest.mark.parametrize('changed', ['early-up', 'forbidden-suffix', 'decoy-root', 'proxy-foreground', 'late-trigger', 'modified-text', 'foreign-packet', 'stuck'])
def test_scope_loss_rejects_wrong_receiver_order_and_physical_cleanup(changed):
    baseline = deepcopy(scope_observations())
    editor.scope_loss(*baseline)
    before, failed, pending, recovered = baseline
    if changed == 'early-up':
        failed['keyboard']['packets'] += recovered['keyboard']['packets'][4:5]
    elif changed == 'forbidden-suffix':
        failed['keyboard']['packets'].append({**failed['keyboard']['packets'][2], 'vk': 0x78})
    elif changed == 'decoy-root':
        pending['roots'][1] = 900
    elif changed == 'proxy-foreground':
        pending['foreground'] = before['foreground']
    elif changed == 'late-trigger':
        failed['keyboard']['scopeLoss']['transitionTick'] = 90
    elif changed == 'modified-text':
        recovered['keyboard']['nextText'] = 'replayed'
    elif changed == 'foreign-packet':
        recovered['keyboard']['sibling']['packets'].append({'vk': 0x11, 'down': False})
    elif changed == 'stuck':
        recovered['pressed'] = [0x11, 0xA2]
    with pytest.raises(ValueError):
        editor.scope_loss(before, failed, pending, recovered)


def test_optional_cancel_reply_is_retained_without_accepting_a_second_dispatch():
    request = {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call', 'params': {'name': 'ui_key_sequence', 'arguments': {}}}
    cancel = {'jsonrpc': '2.0', 'method': 'notifications/cancelled', 'params': {'requestId': 5}}
    reply = {'jsonrpc': '2.0', 'id': 5, 'result': {}}
    sent = [{'direction': 'sent', 'text': json.dumps(row)} for row in (request, cancel)]
    received = {'direction': 'received', 'text': json.dumps(reply)}
    assert qualification.exchanges(sent) == ({5: request}, {}, {5: cancel})
    assert qualification.exchanges([*sent, received]) == ({5: request}, {5: reply}, {5: cancel})
    with pytest.raises(ValueError, match='reused original'):
        qualification.exchanges([*sent, sent[0]])
    with pytest.raises(ValueError, match='unaccounted'):
        qualification.exchanges(sent[:1])


def test_frozen_slot_inventory_and_exact_unmodified_descriptor_fields():
    fields, frozen = qualification.frozen_profiles()
    assert set(fields) == set(qualification.TOOLS)
    assert fields['ui_send_keys_batch']['delay_ms']['default'] == 50
    assert fields['ui_send_system_event']['mode']['default'] == 'toggle'
    native = {tool: {**item, 'description': qualification.DESCRIPTIONS.get(tool, item['description'])}
              for tool, item in frozen.items()}
    qualification.compare_catalog(native, frozen, candidate=True)
    native = deepcopy(native)
    native['ui_send_keys_batch']['inputSchema']['properties']['delay_ms']['default'] = 0
    with pytest.raises(ValueError, match='ui_send_keys_batch'):
        qualification.compare_catalog(native, frozen, candidate=True)


def test_bridge_less_extract_must_keep_verified_parked_bridge_and_exact_host(tmp_path):
    package = tmp_path / 'candidate.zip'
    with ZipFile(package, 'w') as archive:
        for member in qualification.MEMBERS:
            archive.writestr(member, member.encode())
    host = qualification.unpack(package, tmp_path / 'fallback')
    bridge = host.parent / qualification.MEMBERS[-1]
    parked = tmp_path / 'parked-verified-bridge.exe'
    members = qualification.file_members(package)
    expected = {'hostSha256': members.pop(qualification.MEMBERS[0]), 'packageMembers': members}
    qualification.verify_install(host, bridge, parked, expected)
    bridge.rename(parked)
    qualification.verify_install(host, None, parked, expected)
    bridge.write_bytes(parked.read_bytes())
    with pytest.raises(ValueError, match='exact candidate'):
        qualification.verify_install(host, None, parked, expected)
    bridge.unlink()
    parked.write_bytes(b'different bridge')
    with pytest.raises(ValueError, match='exact candidate'):
        qualification.verify_install(host, None, parked, expected)


def frame_pair(ident, tool, args, body):
    request = {'jsonrpc': '2.0', 'id': ident, 'method': 'tools/call', 'params': {'name': tool, 'arguments': dict(args)}}
    reply = {'jsonrpc': '2.0', 'id': ident, 'result': {'structuredContent': body}}
    return {'request': request, 'response': reply}


def bracket(label, ident, observation):
    return {'label': label, 'nextRequest': ident, 'observation': observation}


def recorded_stage(root, stage, pairs, groups, samples, decoys, final, foreign):
    folder = root / 'raw' / stage
    folder.mkdir(parents=True)
    debugger, entry = r'D:\stock\netcoredbg.exe', r'D:\released\netcoredbg-mcp.exe'
    host = r'D:\work\fallback\host.exe' if stage.endswith('fallback') else r'D:\work\primary\host.exe'
    bridge = r'D:\work\primary\FlaUIBridge.exe'
    stamp = {'stockDebugger': debugger, 'releasedEntry': entry, 'hostSha256': 'host', 'packageMembers': {},
             'installations': {'primary': {'host': host, 'bridge': bridge}, 'fallback': {'host': host}}}
    released, fallback = stage.endswith('released') or '-wheel-' in stage, stage.endswith(('fallback', 'released'))
    prefix = ('fallback-' if fallback else '') + 'wpf-' + ('reference' if released else 'candidate')

    def write(name, value):
        (folder / name).write_text(json.dumps(value), encoding='utf-8')

    write('identity.json', stamp)
    (root / 'reference').mkdir()
    (root / 'reference/installed-wheel.json').write_text('{}', encoding='utf-8')
    write('observations.json', {name: {'status': 'PRODUCT_WORKS', 'facts': {}, 'calls': calls} for name, calls in groups.items()})
    catalog = {'request': {'jsonrpc': '2.0', 'id': 0, 'method': 'tools/list'},
               'response': {'jsonrpc': '2.0', 'id': 0, 'result': {'tools': [{'name': name} for name in qualification.TOOLS]}}}
    write(prefix + '-wire.json', [
        {'direction': direction, 'text': json.dumps(pair[key])}
        for pair in [catalog, *pairs] for key, direction in (('request', 'sent'), ('response', 'received'))])
    natural = {'exit_code': 0, 'forced': False, 'remaining_observed_processes': 0}
    write(prefix + '-processes.json', {'peer': natural | {'pid': 40, 'images': [debugger, entry if released else host] +
                                                                      ([] if fallback else [bridge])},
                                      'decoy': natural | {'pid': foreign['pid']}})
    write(prefix + '-observation.json', final)
    write(prefix + '-decoy.json', foreign)
    for name, rows in (('fixture', samples), ('decoy', decoys)):
        (folder / f'{prefix}-{name}-witnesses.jsonl').write_text('\n'.join(map(json.dumps, rows)), encoding='utf-8')
    if not released:
        write(prefix + '-setup.json', {'mcpServers': {'netcoredbg': {
            'command': host, 'args': ['--legacy-compat', '--project-from-cwd'],
            'env': {'NETCOREDBG_PATH': debugger} | ({} if fallback else {'FLAUI_BRIDGE_PATH': bridge})}}})
        write('install.json', {'host': host, 'hostSha256': 'host', 'packageMembers': {}, 'bridgePresent': not fallback,
                               'bridgeBytes': r'D:\work\parked-verified-bridge.exe' if fallback else bridge})
    return stamp


def neutral_receivers():
    owned = {'pid': 42, 'processStartTicks': '1234', 'keyboard': {
        'hwnd': '510', 'packets': [], 'text': '', 'nextText': '', 'sibling': None,
        'submenuOpen': False, 'submenuInvocations': 0, 'shortcutCommands': [0, 0],
    }}
    foreign = {'pid': 43, 'processStartTicks': '1235', 'handle': '511', 'sampledSeq': 1, 'keyboard': {'hwnd': '511', 'packets': []},
               'events': {'key': 0, 'mouse': 0, 'invoke': 0}}
    return owned, foreign


@pytest.mark.parametrize('changed', [None, 'bracket', 'packets', 'sibling', 'text', 'nextText', 'submenuOpen',
                                    'submenuInvocations', 'shortcutCommands', 'birth', 'missing-owner', 'missing', 'missing-file'])
def test_released_fallback_receipt_rejects_effect_even_with_matching_index(tmp_path, changed):
    owned, foreign = neutral_receivers()
    pairs = [frame_pair(1, 'start_debug', {}, {'success': True}), frame_pair(2, 'get_debug_state', {}, {'debuggeePid': 42})]
    owned |= {'seq': 1, 'appliedActions': ['snapshot-sample'], 'rejections': []}
    samples = [bracket('reference-before', 2, owned)]
    groups = {}
    for i, (tool, args) in enumerate(editor.FALLBACK_CALLS, 3):
        if tool == 'ui_get_held_modifiers':
            body = {'modifiers': []}
        elif tool == 'ui_key_sequence':
            body = {'status': 'BLOCKED', 'unsupported': True, 'backend': 'pywinauto', 'reason': editor.FALLBACK_REASON}
        else:
            body = {'error': f'FlaUI bridge required for {tool[3:]}. The pywinauto backend does not track persistent modifier state.'}
        pairs.append(frame_pair(i, tool, args, body))
        groups['tool:' + tool] = [pairs[-1]]
        receiver = deepcopy(owned) | {'seq': i - 1}
        if i == 3 and changed == 'bracket':
            receiver['keyboard']['text'] = 'unexpected input'
        samples.append(bracket('reference-' + tool, i + 1, receiver))
    pairs.append(frame_pair(7, 'stop_debug', {}, {'success': True}))
    final = deepcopy(samples[-1]['observation'])
    if changed == 'missing-owner':
        del samples[1]['observation']['pid']
    final['keyboard'].update(foreground='0', focus='')
    packet = {'hwnd': '510', 'vk': 17, 'scan': 29, 'extended': False, 'down': True, 'signature': SIGNATURE}
    changes = {'packets': [packet], 'sibling': {'hwnd': '512', 'packets': [packet | {'hwnd': '512'}]},
               'text': 'unexpected input', 'nextText': 'unexpected input', 'submenuOpen': True,
               'submenuInvocations': 1, 'shortcutCommands': [1, 0]}
    if changed in changes:
        final['keyboard'][changed] = changes[changed]
    elif changed == 'birth':
        final['processStartTicks'] = '4321'
    elif changed == 'missing':
        del final['keyboard']['submenuInvocations']
    stamp = recorded_stage(tmp_path, 'editor-released', pairs, groups, samples,
                           [bracket('reference-before', 3, foreign), bracket('reference-after', 7, foreign)], final, foreign)
    if changed == 'missing-file':
        (tmp_path / 'raw/editor-released/fallback-wpf-reference-observation.json').unlink()
    if changed is None:
        assert qualification.stage_origin(tmp_path, stamp, 'editor-released')['calls']['tool:ui_key_sequence'] == [3]
    else:
        with pytest.raises(ValueError, match='fallback changed the receiver|substituted original receiver|final'):
            qualification.stage_origin(tmp_path, stamp, 'editor-released')


@pytest.mark.parametrize('changed', [None, 'wrong-error', 'batch-input', 'focused-input', 'foreign', 'forced', 'wrong-entry', 'stop'])
def test_paired_fallback_wheel_proves_legacy_input_failure_and_refusals(tmp_path, changed):
    from .native_scoped_keys_consumer import pair

    root = tmp_path / 'keyboard'
    stage = 'editor-wheel-fallback'
    owned, foreign = neutral_receivers()
    first, second = 'ScopedKeysEditor', 'ScopedKeysNext'
    keyboard = owned['keyboard'] | {'foreground': '510', 'focus': first}
    fixture = r'D:\scratch\ProviderAttachFixture.dll'
    pairs = [frame_pair(1, 'start_debug', {'program': fixture, 'cwd': r'D:\scratch',
                         'stealth_mode': False, 'pre_build': False, 'stop_at_entry': False}, {'success': True}),
             frame_pair(2, 'get_debug_state', {}, {'debuggeePid': 42})]
    samples, groups = [], {}

    def observe(label, *, ident=None):
        samples.append(bracket(label, ident or len(pairs) + 1, owned | {'seq': len(samples) + 1,
            'appliedActions': ['snapshot-sample'], 'rejections': [], 'keyboard': deepcopy(keyboard)}))

    def operation(label, tool, args, body, *, group=None):
        pairs.append(frame_pair(len(pairs) + 1, tool, args, body))
        groups.setdefault('tool:' + (group or tool), []).append(pairs[-1])
        observe(label)

    def packets(edges, focus, tick):
        keyboard['packets'] += [dict(hwnd='510', foreground='510', vk=vk, scan=scan, extended=extended, down=down,
                                     focus=focus, signature=SIGNATURE, observedMs=tick) for vk, scan, extended, down in edges]

    keyboard['focus'] = 'DiscoveryMainWindow'
    observe('reference-before', ident=2)
    keyboard['focus'] = first
    error = 'SendInput failed for NUMPADENTER down: Win32 error 0'
    operation('wheel-targeted', 'ui_send_keys', {'automation_id': first, 'control_type': 'Edit', 'keys': '{NUMPADENTER}'},
              {'error': 'generic failure' if changed == 'wrong-error' else f'Cannot send keys to element: {error}'})
    if changed == 'batch-input':
        packets(pair(13, 28), first, 100)
    operation('wheel-batch', 'ui_send_keys_batch', {'automation_id': first, 'keys': ['{ENTER}', '', '{NUMPADENTER}'], 'delay_ms': 70},
              {'error': f'Cannot send keys to focused element: {error}'})
    keyboard['focus'] = second
    operation('wheel-focus', 'ui_set_focus', {'automation_id': second}, {'focused': True}, group='ui_send_keys_focused')
    if changed == 'focused-input':
        packets(pair(118, 65), second, 300)
    operation('wheel-focused', 'ui_send_keys_focused', {'keys': '{F7}'}, {'sent': '{F7}', 'target': 'focused'})
    for tool, args in editor.FALLBACK_CALLS:
        body = {'modifiers': []} if tool == 'ui_get_held_modifiers' else {
            'status': 'BLOCKED', 'unsupported': True, 'backend': 'pywinauto', 'reason': editor.FALLBACK_REASON,
        } if tool == 'ui_key_sequence' else {
            'error': f'FlaUI bridge required for {tool[3:]}. The pywinauto backend does not track persistent modifier state.',
        }
        operation('reference-' + tool, tool, args, body)
    observe('wheel-editor-settled')
    stop = len(pairs) + 1
    pairs.append(frame_pair(stop, 'stop_debug', {}, {'success': changed != 'stop'}))
    final_foreign = deepcopy(foreign)
    if changed == 'foreign':
        final_foreign['events']['key'] += 1
    decoys = [bracket('reference-before', 3, foreign), bracket('reference-after', stop, final_foreign)]
    stamp = recorded_stage(root, stage, pairs, groups, samples, decoys, owned | {'keyboard': keyboard}, final_foreign)
    stamp['fixture'] = fixture
    folder = root / 'raw' / stage
    (folder / 'identity.json').write_text(json.dumps(stamp), encoding='utf-8')
    process_path = folder / 'fallback-wpf-reference-processes.json'
    processes = qualification.load(process_path)
    if changed == 'forced':
        processes['peer']['forced'] = True
    if changed == 'wrong-entry':
        processes['peer']['images'][-1] = r'D:\other\netcoredbg-mcp.exe'
    process_path.write_text(json.dumps(processes), encoding='utf-8')
    if changed is None:
        item = qualification.stage_origin(root, stamp, stage, relative_to=tmp_path)
        assert item['calls']['tool:ui_send_keys_batch'] == [4]
        assert item['calls']['tool:ui_key_sequence'] == [7]
        assert item['files']['wire'] == 'keyboard/raw/editor-wheel-fallback/fallback-wpf-reference-wire.json'
        assert (tmp_path / item['files']['wire']).is_file()
    else:
        reason = 'legacy keypad failure|released focused F7|decoy received input|cleanup not proven|different executable|receiver did not stop'
        with pytest.raises(ValueError, match=reason):
            qualification.stage_origin(root, stamp, stage, relative_to=tmp_path)


@pytest.mark.parametrize('changed', [None, 'refusal', 'transient-registry', 'registry', 'visual', 'final-notification'])
def test_theme_fallback_receipt_requires_the_actual_refusal_and_no_effect(tmp_path, changed):
    owned, foreign = neutral_receivers()
    owned['theme'] = {'marker': 'Light', 'notifications': 1, 'background': 'white'}
    body = {'error': 'FlaUI bridge required for send_system_event. The pywinauto backend cannot broadcast system events.'}
    if changed == 'refusal':
        body = {'error': 'other failure'}
    pairs = [frame_pair(1, 'start_debug', {}, {'success': True}), frame_pair(2, 'get_debug_state', {}, {'debuggeePid': 42}),
             frame_pair(3, 'ui_send_system_event', {'event': 'theme_change'}, body), frame_pair(4, 'stop_debug', {}, {'success': True})]
    settled = deepcopy(owned) | {'appliedActions': ['snapshot-sample'], 'rejections': []}
    if changed == 'visual':
        settled['theme']['background'] = 'black'
    registry = {'values': None}
    samples = [bracket('theme-before', 3, owned), bracket('registry-before', 3, registry),
               bracket('registry-refusal-reply', 4, {'values': {}} if changed == 'transient-registry' else registry),
               bracket('theme-refused-settled', 4, settled),
               bracket('registry-after-refusal', 4, {'values': {}} if changed == 'registry' else registry)]
    final = deepcopy(owned)
    if changed == 'final-notification':
        final['theme']['notifications'] += 1
    stamp = recorded_stage(tmp_path, 'theme-fallback', pairs, {'tool:ui_send_system_event': [pairs[2]]}, samples,
                           [bracket('theme-decoy-before', 3, foreign), bracket('theme-decoy-after', 4, foreign)], final, foreign)
    if changed is None:
        assert qualification.stage_origin(tmp_path, stamp, 'theme-fallback')['calls'] == {'tool:ui_send_system_event': [3]}
    else:
        with pytest.raises(ValueError, match='refuse without writing|fallback changed the original registry or theme|final'):
            qualification.stage_origin(tmp_path, stamp, 'theme-fallback')


@pytest.mark.parametrize('changed', [None, 'registry', 'visual', 'final-registry'])
def test_primary_theme_receipt_rejects_disagreeing_effect_at_original_id(tmp_path, changed):
    owned, foreign = neutral_receivers()
    white, black = '#FFFFFFFF', '#FF000000'
    owned['theme'] = {'marker': 'Light', 'background': white, 'foreground': black, 'notifications': 1,
                      'appsUseLightTheme': 1, 'systemUsesLightTheme': 1}
    original = {'values': None}
    pairs = [frame_pair(1, 'start_debug', {}, {'success': True}), frame_pair(2, 'get_debug_state', {}, {'debuggeePid': 42})]
    samples = [bracket('theme-before', 3, owned), bracket('registry-before', 3, original)]
    prior = 'light'
    for ident, requested, target in ((3, 'dark', 'dark'), (4, None, 'light'), (5, 'light', 'light')):
        args = {'event': 'theme_change'} | ({} if requested is None else {'mode': requested})
        pairs.append(frame_pair(ident, 'ui_send_system_event', args, {'event': 'theme_change', 'from': prior, 'to': target}))
        value = int(target == 'light')
        background, foreground = (white, black) if value else (black, white)
        if ident == 3 and changed == 'visual':
            background, foreground = white, black
        current = owned | {'theme': {'marker': target.title(), 'background': background, 'foreground': foreground,
                                     'notifications': ident, 'appsUseLightTheme': value, 'systemUsesLightTheme': value}}
        registry = dict.fromkeys(('AppsUseLightTheme', 'SystemUsesLightTheme'), {'kind': 4, 'data': value})
        if ident == 3 and changed == 'registry':
            registry['AppsUseLightTheme'] = {'kind': 4, 'data': 1}
        samples.extend((bracket('theme-applied-' + target, ident + 1, current),
                        bracket(f'registry-applied-{ident}', ident + 1, {'values': registry})))
        prior = target
    restored = owned | {'theme': owned['theme'] | {'notifications': 6}}
    samples.extend((bracket('theme-before-restore', 6, current), bracket('theme-restored', 6, restored),
                    bracket('registry-restored', 6, original)))
    pairs.append(frame_pair(6, 'stop_debug', {}, {'success': True}))
    final = deepcopy(restored)
    if changed == 'final-registry':
        final['theme']['systemUsesLightTheme'] = 0
    stamp = recorded_stage(tmp_path, 'theme-primary', pairs, {'tool:ui_send_system_event': pairs[2:-1]}, samples,
                           [bracket('theme-decoy-before', 3, foreign), bracket('theme-decoy-after', 6, foreign)], final, foreign)
    if changed is None:
        assert qualification.stage_origin(tmp_path, stamp, 'theme-primary')['calls'] == {'tool:ui_send_system_event': [3, 4, 5]}
    else:
        with pytest.raises(ValueError, match='registry and the receiver|did not apply the new visual|final'):
            qualification.stage_origin(tmp_path, stamp, 'theme-primary')



def replay_proof(pairs, samples, decoys):
    requests = {pair['request']['id']: pair['request'] for pair in pairs}
    replies = {pair['response']['id']: pair['response'] for pair in pairs}
    return qualification.StageProof(requests, replies, {}, samples, decoys)


@pytest.mark.parametrize('route', ['wheel', 'long'])
@pytest.mark.parametrize('precise', [True, False])
def test_current_batch_replay_does_not_credit_coarse_timing(monkeypatch, route, precise):
    consumer = qualification.text
    owned, foreign = neutral_receivers()
    before = owned['keyboard'] | {'foreground': '510', 'focus': consumer.EDITOR}
    calls, rows = [], []

    def record(tool, args, body):
        calls.append(frame_pair(len(calls) + 1, tool, args, body))

    def observe(label, keyboard):
        rows.append(bracket(label, len(calls) + 1, {**owned, 'keyboard': keyboard,
            'seq': len(rows) + 1, 'appliedActions': ['snapshot-sample'], 'rejections': []}))

    if route == 'wheel':
        step = next(step for step in editor.wheel_steps(True) if step[0] == 'wheel-batch')
        label, _, args = step
        monkeypatch.setattr(editor, 'wheel_steps', lambda _: [step])
        delay, count, text = 50, 2, '\n\n'
        edges = qualification.scoped.pair(13, 28) + qualification.scoped.pair(13, 28, True)
        foreign_labels = 'reference-before', 'reference-after'
        settled = 'wheel-editor-settled'
    else:
        label, delay, count, text = 'long-batch-complete', consumer.LONG_BATCH_DELAY, 3, 'a\nb'
        args = {**consumer.LONG_BATCH_ARGS, 'delay_ms': delay}
        edges = consumer.unicode_pairs('a') + qualification.scoped.pair(13, 28) + consumer.unicode_pairs('b')
        observe('long-batch-before', before)
        record(consumer.BATCH, {**args, 'delay_ms': 2147483647},
               {'error': 'The keyboard batch delay exceeds the supported operation timer range.'})
        observe('long-batch-refused', before)
        foreign_labels = 'text-before', 'long-batch-after'
        settled = 'long-batch-settled'
    record(consumer.BATCH, args, {'sent': True, 'count': count, 'delay_ms': delay, 'method': 'bridge_batch'})
    packets = [dict(hwnd='510', foreground='510', focus=consumer.EDITOR, vk=vk, scan=scan, extended=extended,
                    down=down, signature=SIGNATURE, observedMs=(index // 2) * delay,
                    **({'receivedTicks': (index // 2) * delay * 10_000} if precise else {}))
               for index, (vk, scan, extended, down) in enumerate(edges)]
    after = before | {'text': text, 'packets': packets}
    observe(label, after)
    observe(settled, after)
    final = len(calls) + 1
    record('stop_debug', {}, {'success': True})
    proof = replay_proof(calls, rows, [bracket(foreign_labels[0], 1, foreign), bracket(foreign_labels[1], final, foreign)])

    def replay():
        if route == 'wheel':
            qualification.replay_wheel_editor(proof, before, primary=True)
        else:
            qualification.replay_editor_variant(proof, primary=True, shortcut=False)

    if precise:
        replay()
        assert proof.groups['tool:' + consumer.BATCH][-1] == final - 1
    else:
        with pytest.raises(ValueError, match='missing precise keyboard time'):
            replay()


@pytest.mark.parametrize('changed', [None, 'debt', 'recovery-reply', 'recovery-args'])
def test_scope_loss_replay_requires_the_original_debt_and_empty_argument_recovery(changed):
    before, failed, pending, recovered = scope_observations()
    valid = {'status': 'FAIL', 'sent_keys': ['F8'], 'sent_count': 1, 'reason': qualification.scoped.FOCUS_CHANGED,
             'unreleased_keys': ['ctrl', 'shift'], 'final_held_modifiers': ['ctrl', 'shift'],
             'held_modifiers_during_sequence': ['ctrl', 'shift'], 'release_result': {
                 'released': False, 'modifiers': ['ctrl', 'shift'], 'failures': [
                     'shift: Only the original foreground window can receive the owed key up.',
                     'ctrl: Only the original foreground window can receive the owed key up.']}}
    reply = valid | {'unreleased_keys': []} if changed == 'debt' else valid
    restore = {'activated': True, 'scoped_key_release': {'released': changed != 'recovery-reply', 'unreleased_keys': []}}
    pairs = [frame_pair(10, 'ui_key_sequence', editor.LOSS_ARGS, reply),
             frame_pair(11, 'ui_bring_to_front', {'window_name': 'proxy'} if changed == 'recovery-args' else {}, restore),
             frame_pair(12, 'stop_debug', {}, {'success': True})]
    journal = []
    for seq, (label, ident, observation) in enumerate(zip(
            ('before', 'reply', 'before-recovery', 'recovered', 'settled'), (10, 11, 11, 12, 12),
            (before, failed, pending, recovered, recovered), strict=True), 1):
        name = 'scope-loss-' + label
        journal.extend((bracket(name + '-receiver', ident, {'pid': observation['pid'], 'processStartTicks': observation['birth'],
                            'seq': seq, 'appliedActions': ['snapshot-sample'], 'rejections': [], 'keyboard': observation['keyboard']}),
                        bracket(name, ident, observation)))
    _, foreign = neutral_receivers()
    proof = replay_proof(pairs, journal, [bracket('scope-loss-before', 10, foreign), bracket('scope-loss-after', 12, foreign)])
    if changed is None:
        assert qualification.replay_scope_loss(proof) == (before['keyboard'], recovered['keyboard'])
        assert proof.groups['scope-loss'] == [10, 11]
    else:
        with pytest.raises(ValueError, match='owed-release reply|acknowledge exact recovery|wrong original ui_bring_to_front'):
            qualification.replay_scope_loss(proof)


@pytest.mark.parametrize('changed', [None, 'click', 'release'])
def test_formal_held_list_replay_requires_real_ctrl_click_and_release(changed):
    from .test_native_held_modifier_consumer import BIRTH, HWND, PID, POINTS, sample, tool_frames

    req, res, _ = qualification.exchanges(tool_frames([]))
    pairs = [{'request': req[ident], 'response': res[ident]} for ident in range(4, 12)]
    points = (POINTS[0], POINTS[2])
    journal = [
        sample('hold', 5, 2, keys=(True,)), sample('get-before-clicks', 6, 3, keys=(True,)),
        sample('click-first', 7, 4, (0,), (True,), () if changed == 'click' else points[:1]),
        sample('click-last', 8, 5, (0, 2), (True,), points), sample('get-after-clicks', 9, 6, (0, 2), (True,), points),
        sample('release-all', 10, 7, (0, 2), (True, False), points), sample('get-clear', 11, 8, (0, 2), (True, False), points),
        sample('settled', 11, 9, (0, 2), (True, False), points),
    ]
    if changed == 'release':
        journal[5]['observation']['fixture']['keyboard']['packets'].pop()
    proof = replay_proof(pairs, journal, [])
    before = sample('before', 4, 1)['observation']
    if changed is None:
        calls, settled = qualification.replay_held_clicks(proof, before, (PID, BIRTH, HWND))
        assert [reply.request['id'] for reply in calls] == list(range(4, 11))
        assert settled['fixture']['heldSelection']['selected'] == [0, 2]
    else:
        with pytest.raises(ValueError, match='one physical click|wrong signed Ctrl transition'):
            qualification.replay_held_clicks(proof, before, (PID, BIRTH, HWND))


@pytest.mark.parametrize('changed', [None, 'key', 'click', 'selection', 'missing'])
def test_held_receipt_rejects_effect_after_the_last_bracket(tmp_path, changed):
    from .native_owned_drag_consumer import EXTERNAL_SIGNATURE, RIGHT_CTRL
    from .test_native_held_modifier_consumer import HWND, POINTS, decoy, sample, tool_frames

    held = qualification.held
    req, res, _ = qualification.exchanges(tool_frames([]))
    pairs = [{'request': req[ident], 'response': res[ident]} for ident in range(1, 11)]
    points = (POINTS[0], POINTS[2])
    journal = [bracket('main', 2, sample('main', 2, 0)['observation']['fixture']), sample('before', 4, 1)]
    for seq, (stage, keys) in enumerate(zip(held.STAGES, [(True,)] * 5 + [(True, False)] * 2, strict=True), 2):
        journal.append(sample(stage.label, seq + 3, seq, stage.selected, keys, points[:len(stage.selected)]))
    journal.append(sample('settled', 11, 9, (0, 2), (True, False), points))
    packets = journal[-1]['observation']['fixture']['keyboard']['packets'].copy()

    def snapshot(label, vk_edges, physical, signature):
        packets.extend(dict(hwnd=HWND, vk=vk, scan=scan, extended=extended, down=down, signature=signature)
                       for vk, scan, extended, down in vk_edges)
        item = sample(label, len(pairs) + 1, len(journal), (0, 2), (), points)
        item['observation']['fixture']['keyboard']['packets'] = packets.copy()
        item['observation']['desktop']['pressed'] = list(physical)
        journal.append(item)

    for step in (*held.OWNERSHIP_STEPS, *held.external_steps(RIGHT_CTRL), held.GET_AFTER_EXTERNAL):
        if step.label == 'refuse-foreign-ctrl' or step is held.GET_AFTER_EXTERNAL:
            down = step.label == 'refuse-foreign-ctrl'
            snapshot('foreign-ctrl-down' if down else 'external-released-own-key', [(RIGHT_CTRL, 29, True, down)],
                     (17, RIGHT_CTRL) if down else (), EXTERNAL_SIGNATURE)
        pairs.append(frame_pair(len(pairs) + 1, step.tool, step.args, {'error': step.error} if step.error else step.body))
        snapshot(step.label, step.edges, step.pressed, SIGNATURE)
    stop = len(pairs) + 1
    groups = {'held-modifier-sequence': pairs[3:]}
    for tool in (held.HOLD, held.GET, held.RELEASE):
        groups['tool:' + tool] = [pair for pair in pairs[3:] if pair['request']['params']['name'] == tool]
    pairs.append(frame_pair(stop, 'stop_debug', {}, {'success': True}))
    decoys = [decoy(label, ident, seq) for seq, (label, ident) in enumerate(
        [('before', 4), ('after', 11), ('ownership-after', stop)], 1)]
    for row in decoys:
        row['observation']['events'].update(key=0, mouse=0, invoke=0)
        row['observation']['processStartTicks'] = row['observation']['pointer']['processStartTicks'] = '638355968000000001'
    final = deepcopy(journal[-1]['observation']['fixture'])
    final['keyboard']['foreground'] = final['pointer']['foregroundHwnd'] = '0'
    final['heldSelection']['focusWithin'] = False
    pointer = final['pointer']
    pointer['lastSequence'] += 1
    pointer['packets'].append({'seq': pointer['lastSequence'], 'kind': 'left-down' if changed == 'click' else 'move', 'signature': 0})
    if changed == 'key':
        final['keyboard']['packets'].append(packets[0])
    elif changed == 'selection':
        final['heldSelection']['selected'] = [2]
    elif changed == 'missing':
        del final['heldSelection']
    stamp = recorded_stage(tmp_path, 'held-primary', pairs, groups, journal, decoys, final, decoys[-1]['observation'])
    if changed is None:
        assert qualification.stage_origin(tmp_path, stamp, 'held-primary')['calls']['held-modifier-sequence'] == list(range(4, stop))
    else:
        with pytest.raises(ValueError, match='final'):
            qualification.stage_origin(tmp_path, stamp, 'held-primary')


@pytest.mark.parametrize(('primary', 'changed'), [
    *((primary, effect) for primary in (True, False) for effect in (None, 'receiver', 'order', 'cadence', 'coarse-only')),
    *[(True, topology) for topology in ('missing-topology', 'topology-error', 'nestedInPrimaryUia',
                                       'separateNativeRoots', 'sameProcess', 'duplicateEditors', 'siblingEditors')],
])
def test_text_replay_requires_cross_window_duplicates_and_exact_signed_effects(primary, changed):
    consumer = qualification.text
    owned, foreign = neutral_receivers()
    first, second = 'ScopedKeysEditor', 'ScopedKeysNext'
    before = owned['keyboard'] | {'foreground': '510', 'nextText': '', 'focus': first}
    if primary:
        before['sibling'] = {'hwnd': '511', 'packets': [], 'topology': {
            'nestedInPrimaryUia': True, 'separateNativeRoots': True, 'sameProcess': True,
            'duplicateEditors': 2, 'siblingEditors': 1, 'ownedByPrimary': False,
        }}
    state = before
    calls, rows = [], []

    def witness(label, keyboard=None):
        rows.append(bracket(label, len(calls) + 3, owned | {'seq': len(rows) + 1, 'appliedActions': ['snapshot-sample'],
                                                          'rejections': [], 'keyboard': state if keyboard is None else keyboard}))

    def call(tool, args, body):
        calls.append(frame_pair(len(calls) + 3, tool, args, body))

    def signed(sequence, focus):
        return [dict(hwnd='510', foreground='510', vk=vk, scan=scan, extended=extended, down=down, focus=focus,
                     signature=SIGNATURE, observedMs=tick,
                     **({} if changed == 'coarse-only' else {'receivedTicks': tick * 10_000}))
                for vk, scan, extended, down, tick in sequence]

    refusal = {'error': 'The requested control is not a verified keyboard recipient in the selected window.'}
    selector = {'name': 'Owned keyboard editor', 'control_type': 'Edit'} if primary else {'automation_id': first, 'control_type': 'Edit'}
    if not primary:
        witness('fallback-before-exact-id')
        call('ui_find_element', selector, {'automationId': first, 'name': 'Owned keyboard editor', 'controlType': 'Edit'})
    selector |= {'root_id': 'ScopedRoot', 'xpath': "//*[@AutomationId='ScopedKeysEditor']"}
    call(consumer.TARGETED, selector | {'xpath': "//*[@AutomationId='ScopedKeysNext']", 'keys': 'wrong'}, refusal)
    witness('contradictory-selector')
    call(consumer.TARGETED, selector | {'keys': 'Café'}, {'sent': True, 'keys': 'Café', 'method': 'bridge'} if primary else
         {'sent': 'Café', 'method': 'element_search'})
    state = state | {'text': 'Café', 'packets': signed([(231, 0, False, down, 10) for down in [True, False] * 4], first)}
    witness('targeted-text')
    if not primary:
        call(consumer.TARGETED, {'control_type': 'Edit', 'keys': '{END}', 'name': 'Owned keyboard editor'}, refusal)
        witness('fallback-accessible-label-refusal')
        call(consumer.TARGETED, {'control_type': 'Edit', 'keys': '{END}', 'name': 'Café'}, {'sent': '{END}', 'method': 'element_search'})
        state = state | {'packets': state['packets'] + signed([(35, 79, True, down, 20) for down in (True, False)], first)}
        witness('fallback-document-title-delivered')
    call('ui_set_focus', {'automation_id': second}, {'focused': True})
    state = state | {'focus': second}
    witness('focused-before')
    call(consumer.FOCUSED, {'keys': '雪𐍈'}, {'sent': '雪𐍈', 'target': 'focused'} | ({'method': 'bridge'} if primary else {}))
    state = state | {'nextText': '雪𐍈', 'packets': state['packets'] + signed([(231, 0, False, down, 30) for down in [True, False] * 3],
                                                                        first if changed == 'receiver' else second)}
    pre_batch = state
    if primary:
        sibling = deepcopy(state['sibling'])
        if changed == 'missing-topology':
            del sibling['topology']
        elif changed == 'topology-error':
            sibling['topology']['error'] = 'UIA provider could not answer'
        elif changed in sibling['topology']:
            sibling['topology'][changed] = {'duplicateEditors': 1, 'siblingEditors': True}.get(changed, False)
        pre_batch = state | {'sibling': sibling}
    witness('focused-text', pre_batch)
    batch_args = {'automation_id': first, 'keys': ['{END}a', '', '{ENTER}', '{NUMPADENTER}', 'b']}
    batch_args |= {} if primary else {'delay_ms': 70}
    call(consumer.BATCH, batch_args, {'sent': True, 'count': 4, 'delay_ms': 50, 'method': 'bridge_batch'} if primary else
         {'sent': True, 'count': 5, 'method': 'pywinauto_sequential'})
    gap = 50 if primary else 70
    enter_flags = (True, False) if changed == 'order' else (False, True)
    strokes = [(35, 79, True, 40), (231, 0, False, 41), (13, 28, enter_flags[0], 41 + gap),
               (13, 28, enter_flags[1], 41 + 2 * gap), (231, 0, False, 42 if changed == 'cadence' else 41 + 3 * gap)]
    state = state | {'focus': first, 'text': 'Caféa\n\nb', 'packets': state['packets'] +
                    signed([(vk, scan, extended, down, tick) for vk, scan, extended, tick in strokes for down in (True, False)], first)}
    witness('ordered-batch')
    for recipient, label in (('MissingKeyboardEditor', 'missing-selector-refused'), ('ScopedKeysDisabled', 'disabled-selector-refused')):
        call(consumer.TARGETED, {'automation_id': recipient, 'keys': 'wrong'}, refusal)
        witness(label)
    call(consumer.BATCH, {'automation_id': first, 'keys': ['wrong', '{NoSuchKey}']}, refusal)
    witness('before-focus-drift')
    call(consumer.BATCH, {'automation_id': first, 'keys': ['{TAB}', 'wrong', '{F8}']}, {'error': 'do not automatically retry'})
    state = state | {'focus': second, 'packets': state['packets'] + signed([(9, 15, False, down, 500) for down in (True, False)], first)}
    witness('after-focus-drift')
    witness('text-settled')
    end = len(calls) + 3
    call('stop_debug', {}, {'success': True})
    proof = replay_proof(calls, rows, [bracket('text-before', 3, foreign), bracket('text-after', end, foreign)])
    if changed is None:
        assert qualification.replay_text(proof, before, primary=primary) == state
    else:
        reason = ('wrong packet count|wrong keyboard transitions|batch delay|precise keyboard time'
                  if changed in ('receiver', 'order', 'cadence', 'coarse-only') else 'same-ID editors across separate native roots')
        with pytest.raises(ValueError, match=reason):
            qualification.replay_text(proof, before, primary=primary)
