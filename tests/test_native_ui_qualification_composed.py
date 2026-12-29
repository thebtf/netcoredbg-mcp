"""Data-only replay and negative controls for the composed Windows qualification."""

import asyncio
import base64
import hashlib
import io
import json
from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace

import pytest
from PIL import Image

from . import native_ui_qualification_composed as composed
from .native_window_discovery_consumer import Call, MARKERS, TITLES


def fixture():
    return {
        'schemaVersion': 1, 'pid': 55, 'seq': 1, 'phase': 'main', 'processStartTicks': '638983064568770000',
        'rootAutomationId': 'ScopedRoot', 'markerAutomationId': 'ScopedMarker', 'markerNames': MARKERS,
        'windows': [{'role': 'main', 'title': TITLES['main'], 'visible': True, 'identityKind': 'hwnd', 'handle': '333',
                     'automationId': 'DiscoveryMainWindow', 'root': {'automationId': 'ScopedRoot'},
                     'marker': {'automationId': 'ScopedMarker', 'name': MARKERS['main'], 'controlType': 'Text'}}],
        'markers': [{'windowRole': 'main', 'automationId': 'ScopedMarker', 'name': MARKERS['main'], 'controlType': 'Text'}],
        'composedCapture': {'hwnd': '333', 'marker': [200, 250], 'focused': True, 'text': '', 'packets': []},
        'exitRequested': False, 'rejections': [], 'appliedActions': [composed.held.SAMPLE],
    }


def sample():
    return {'fixture': fixture(), 'desktop': {'owner': 55, 'foreground': 333, 'pressed': [], 'affinity': 0,
               'geometry': [dict(left=100, top=200, right=360, bottom=370), dict(left=0, top=0, right=240, bottom=140), 120]},
            'files': {}, 'foregroundEvents': []}


@pytest.mark.parametrize(('change', 'accepted'), [
    ({'ownedByPrimary': False}, True),
    ({'separateNativeRoots': False}, False),
    ({'sameProcess': False}, False),
    ({'nestedInPrimaryUia': False}, False),
    ({'duplicateEditors': 1}, False),
    ({'siblingEditors': True}, False),
])
def test_wpf_sibling_topology_is_independent_of_ancestor_owner(change, accepted):
    report = sample()
    report['desktop']['siblingOwner'] = 55
    report['fixture']['keyboard'] = {
        'hwnd': '333', 'foreground': '333',
        'sibling': {'hwnd': '334', 'packets': [], 'topology': {
            'ownedByPrimary': True, 'separateNativeRoots': True, 'sameProcess': True,
            'nestedInPrimaryUia': True, 'duplicateEditors': 2, 'siblingEditors': 1, **change,
        }},
    }
    if accepted:
        composed.sample_contract(report, report, physical=())
    else:
        with pytest.raises(ValueError):
            composed.sample_contract(report, report, physical=())


def encoded(image, codec):
    with io.BytesIO() as stream:
        image.save(stream, format=codec)
        return stream.getvalue()


def raster(report, *, marker=composed.MARKER, alter_crop=False, alpha=None):
    args = composed.raster_arguments(report)
    bounds, client, dpi = report['desktop']['geometry']
    size = args['expected_physical_width'], args['expected_physical_height']
    rect = {key: args['crop_' + key] for key in ('x', 'y', 'width', 'height')}
    x, y, width, height = rect.values()
    mode = 'RGB' if alpha is None else 'RGBA'
    with Image.new(mode, size, marker if alpha is None else (*marker, 255)) as original:
        if alpha == 'both':
            original.putpixel((x + width // 2, y + height // 2), (*marker, 0))
        raw = encoded(original, 'PNG')
        with original.crop((x, y, x + width, y + height)) as region:
            if alter_crop:
                region.putpixel((0, 0), (0, 0, 0))
            if alpha == 'crop':
                region.putpixel((width // 2, height // 2), (*marker, 0))
            crop = encoded(region, 'PNG')
        preview_width = min(size[0], args['max_width'])
        preview_height = size[1] * preview_width // size[0]
        with original.convert('RGB').resize((preview_width, preview_height)) as miniature:
            preview = encoded(miniature, 'WEBP')
    meta = {
        'hwnd': 333, 'process_id': 55, 'dpi': dpi, 'window_bounds': bounds, 'client_rect': client,
        'width': preview_width, 'height': preview_height,
        'capture_metadata': {'hwnd': 333, 'dpi': dpi, 'dpi_scale': dpi / 96, 'client_rect': client,
                             'physical_width': size[0], 'physical_height': size[1]},
        'raw_width': size[0], 'raw_height': size[1], 'target_comparability': {'status': 'MATCHED'},
        'crop_rect': rect, 'crop_width': width, 'crop_height': height,
        **{f'{role}_sha256': hashlib.sha256(data).hexdigest() for role, data in (
            ('raw', raw), ('crop', crop), ('preview', preview))},
    }
    result = {'content': [{'type': 'image', 'mimeType': 'image/webp', 'data': base64.b64encode(preview).decode('ascii')},
                          {'type': 'text', 'text': json.dumps(meta)}]}
    return Call(composed.SCREEN, args, {'id': 9}, {'result': result}), raw, crop


def test_permitted_crop_is_decoded_and_bound_to_physical_marker():
    report = sample()
    reply, raw, crop = raster(report)
    composed.check_crop(reply, report, raw, crop, side='candidate')


def test_wheel_preview_without_digest_still_requires_the_released_codec_and_pixels():
    report = sample()
    reply, raw, crop = raster(report)
    content = reply.response['result']['content']
    meta = json.loads(content[1]['text'])
    del meta['preview_sha256']
    content[1]['text'] = json.dumps(meta)
    composed.check_crop(reply, report, raw, crop, side='reference')
    with pytest.raises(ValueError, match='native digest'):
        composed.check_crop(reply, report, raw, crop, side='candidate')
    with Image.new('RGB', (meta['width'], meta['height']), (220, 40, 60)) as replacement:
        content[0]['data'] = base64.b64encode(encoded(replacement, 'WEBP')).decode('ascii')
    with pytest.raises(ValueError, match='decoded preview did not show'):
        composed.check_crop(reply, report, raw, crop, side='reference')


@pytest.mark.parametrize('changed', ['other-hwnd', 'other-dpi', 'consistent-foreign-colour', 'consistent-wrong-crop',
                                    'transparent-crop', 'transparent-original-and-crop'])
def test_permitted_crop_refuses_plausible_but_unrelated_evidence(changed):
    report = sample()
    reply, raw, crop = raster(report, marker=(10, 20, 30) if changed == 'consistent-foreign-colour' else composed.MARKER,
                             alter_crop=changed == 'consistent-wrong-crop',
                             alpha={'transparent-crop': 'crop', 'transparent-original-and-crop': 'both'}.get(changed))
    if changed == 'other-hwnd':
        report['fixture']['windows'][0]['handle'] = '334'
    if changed == 'other-dpi':
        report['desktop']['geometry'][2] = 96
    with pytest.raises(ValueError, match='provenance|cropped pixels'):
        composed.check_crop(reply, report, raw, crop, side='candidate')


def protection_reply(*, image=False, policy='Compositor capture was refused: Capture policy forbids this window.'):
    content = [{'type': 'text', 'text': json.dumps({'error': policy, 'code': composed.PROVENANCE})}]
    if image:
        content.insert(0, {'type': 'image', 'data': 'AA=='})
    return Call(composed.SCREEN, {'compositor_fallback': True}, {'id': 8}, {'result': {'content': content}})


@pytest.mark.parametrize('changed', [None, 'image', 'write', 'foreground', 'no-windows-policy', 'unprotected-hwnd'])
def test_protected_refusal_uses_affinity_no_pixels_and_no_writes(changed):
    before = sample()
    before['desktop']['affinity'] = 0x11
    before['files'] = {'owned/earlier.png': 'digest'}
    after = deepcopy(before)
    if changed == 'write':
        after['files']['owned/new.png'] = 'digest'
    if changed == 'foreground':
        after['foregroundEvents'] = [[334, 2], [333, 3]]
    if changed == 'unprotected-hwnd':
        after['desktop']['affinity'] = 0
    reply = protection_reply(image=changed == 'image', **({'policy': 'No capture'} if changed == 'no-windows-policy' else {}))
    if changed is None:
        composed.check_capture_refusal(reply, before, after, side='candidate', primary=True, protected=True)
    else:
        with pytest.raises(ValueError, match='pixels|Windows policy'):
            composed.check_capture_refusal(reply, before, after, side='candidate', primary=True, protected=True)


def test_bridge_less_refusal_is_not_credited_as_windows_policy_denial():
    protected = sample()
    protected['desktop']['affinity'] = 0x11
    reply = protection_reply(policy='Physical capture provenance is unavailable for the selected window')
    composed.check_capture_refusal(reply, protected, protected, side='candidate', primary=False, protected=True)
    with pytest.raises(ValueError, match='capture refusal'):
        composed.check_capture_refusal(reply, protected, protected, side='candidate', primary=True, protected=True)


def test_refused_held_action_rejects_even_one_valid_prefix_packet():
    before = sample()
    before['desktop']['pressed'] = list(composed.held.CTRL)
    after = deepcopy(before)
    composed.sample_contract(before, after, physical=composed.held.CTRL)
    composed.check_packets(before, after, [])
    after['fixture']['composedCapture']['packets'] = [dict(hwnd='333', vk=0x77, scan=0x42, extended=False, down=True,
                                                          signature=composed.keys.SIGNATURE)]
    with pytest.raises(ValueError, match='unexpected signed'):
        composed.check_packets(before, after, [])


def test_signed_release_rejects_a_different_hwnd_with_the_same_pid():
    before = sample()
    after = deepcopy(before)
    packet = dict(hwnd='334', vk=0x11, scan=0x1D, extended=False, down=False, signature=composed.keys.SIGNATURE)
    after['fixture']['composedCapture']['packets'] = [packet]
    with pytest.raises(ValueError, match='wrong receiving HWND'):
        composed.check_packets(before, after, [composed.held.CTRL_UP])
    packet['hwnd'] = '333'
    packet['editorRecipient'] = False
    with pytest.raises(ValueError, match='exact original editor'):
        composed.check_packets(before, after, [composed.held.CTRL_UP])
    packet['editorRecipient'] = True
    composed.check_packets(before, after, [composed.held.CTRL_UP])
    after['fixture']['composedCapture']['text'] = 'unexpected text'
    with pytest.raises(ValueError, match='changed application state'):
        composed.check_packets(before, after, [composed.held.CTRL_UP])


@pytest.mark.parametrize('mutation', [None, 'last-packet', 'stale', 'foreign', 'live', 'incremented'])
def test_terminal_snapshot_stays_bound_to_last_live_keyboard_sample(mutation):
    owner = (10, 'first', '100')
    other = dict(pid=15, processStartTicks='second', handle='200', role='decoy', seq=13, sampledSeq=13,
                 keyboard={'packets': []}, events=dict(key=0, mouse=0, invoke=0, activated=1, focus=1),
                 childEvents=dict(mouse=0, focus=0))
    terminal = {k: v for k, v in other.items() if k != 'keyboard'}
    terminal.update(seq=2147483648, exitRequested=True, visible=False,
                    events={**other['events'], 'activated': 2, 'focus': 2})
    target = dict(pid=10, processStartTicks='first', windows=[{'role': 'main', 'handle': '100'}])
    desktop = dict(receiverOwner=0, decoyOwner=0, pressed=[], files={})
    if mutation is None:
        composed.check_retirement(owner, other, target, terminal, desktop)
        return
    if mutation == 'last-packet':
        other['keyboard']['packets'].append({'vk': 17})
    elif mutation == 'incremented':
        terminal['events']['key'] = 1
    else:
        terminal.update({'stale': {'sampledSeq': 12}, 'foreign': {'handle': '201'},
                         'live': {'exitRequested': False}}[mutation])
    with pytest.raises(ValueError, match='input effect|foreign lifetime'):
        composed.check_retirement(owner, other, target, terminal, desktop)


def test_decoy_child_focus_cannot_be_claimed_as_owned_focus():
    owner = (55, 'owner-birth', '333')
    foreign = {'pid': 56, 'processStartTicks': 'decoy-birth', 'handle': '334', 'events': {}, 'childEvents': {'focus': 0}}
    composed.check_decoy(owner, foreign, deepcopy(foreign))
    with pytest.raises(ValueError, match='decoy received'):
        composed.check_decoy(owner, foreign, dict(foreign, childEvents={'focus': 1}))


def exchange(ident, method, params, result):
    start = dict(jsonrpc='2.0', id=ident, method=method, params=params)
    reply = dict(jsonrpc='2.0', id=ident, result=result)
    return [{'direction': direction, 'text': json.dumps(message)}
            for direction, message in [('sent', start), ('received', reply)]]


@pytest.mark.parametrize(('record', 'field', 'value', 'error'), [
    ('decoy', 'childEvents.focus', 2, None),
    ('decoy', 'events.activated', 2, None),
    ('decoy', 'events.focus', 2, None),
    ('decoy', 'events.activated', 0, 'input effect'),
    ('decoy', 'events.focus', True, 'input effect'),
    ('decoy', 'childEvents.focus', 0, 'input effect'),
    ('decoy', 'events.key', 1, 'input effect'),
    ('decoy', 'events.mouse', 1, 'input effect'),
    ('decoy', 'events.invoke', 1, 'input effect'),
    ('decoy', 'events.other', 1, 'input effect'),
    ('decoy', 'childEvents.mouse', 1, 'input effect'),
    ('decoy', 'keyboard.packets', [{'vk': 17}], 'input effect'),
    ('decoy', 'pid', 99, 'foreign lifetime'),
    ('decoy', 'processStartTicks', '0', 'foreign lifetime'),
    ('decoy', 'handle', '999', 'foreign lifetime'),
    ('target', 'hwnd', '999', 'foreign lifetime'),
    ('desktop', 'owner', 56, 'survived peer retirement'),
    ('peer', 'forced', True, 'did not retire'),
])
def test_composed_retirement_accepts_only_focus_and_activation_drift(
    monkeypatch, tmp_path, record, field, value, error,
):
    target = sample()
    owner = composed.identity(target['fixture'])
    decoy = {'pid': 56, 'processStartTicks': '638983064568770001', 'handle': '334',
             'events': {'activated': 1, 'focus': 1, 'key': 0, 'mouse': 0, 'invoke': 0},
             'childEvents': {'focus': 1, 'mouse': 0}, 'keyboard': {'packets': []}}
    target_tail, decoy_tail = deepcopy(target['fixture']), deepcopy(decoy)
    program, entry, debugger = (tmp_path / name for name in ('fixture.dll', 'mcp.exe', 'netcoredbg.exe'))
    prepared = SimpleNamespace(work=tmp_path / 'work', fixture_runtime=tmp_path / 'runtime.exe')

    def process(pid, inventory):
        return dict(pid=pid, inventory=inventory, exit_code=0, forced=False, remaining_observed_processes=0)

    def inventory(pid, image, parent, ticks):
        return dict(pid=pid, imagePath=str(image), parent=parent,
                    birth=(int(ticks) - 621355968000000000) / 10_000_000)

    peer = process(10, [inventory(10, entry, 1, owner[1]), inventory(11, debugger, 10, owner[1]),
                        inventory(owner[0], program.with_suffix('.exe'), 11, owner[1])])
    other = process(56, [inventory(56, program.with_suffix('.exe'), 1, decoy['processStartTicks'])])
    desktop = SimpleNamespace(owner=lambda _: value if record == 'desktop' else 0)
    if record == 'decoy':
        group, separator, key = field.partition('.')
        if separator:
            decoy_tail[group][key] = value
        else:
            decoy_tail[group] = value
    elif record == 'target':
        target_tail['windows'][0]['handle'] = value
    elif record == 'peer':
        peer[field] = value

    async def capture_side(side, framework, paths, workspace, output, proof, profile, *, journey, **unused):
        await journey(None, program, workspace / 'fixture', None, framework, side)
        stem = output / 'winforms-reference-'
        for name, data in (
            ('processes', {'peer': peer, 'decoy': other}), ('observation', target_tail), ('decoy', decoy_tail),
            ('wire', exchange(1, 'tools/call', {'name': 'stop_debug', 'arguments': {}},
                              {'structuredContent': {'state': 'idle'}})),
        ):
            composed.save(stem.with_name(stem.name + name + '.json'), data)
        for name in ('fixture', 'decoy'):
            stem.with_name(stem.name + name + '-witnesses.jsonl').touch()

    async def observed_journey(*args):
        return owner, decoy, target

    monkeypatch.setattr(composed, 'capture_side', capture_side)
    monkeypatch.setattr(composed, 'journey', observed_journey)
    monkeypatch.setattr(composed, 'DesktopWitness', lambda: nullcontext(desktop))
    monkeypatch.setattr(composed, 'Live', lambda *args: SimpleNamespace(last=target))
    monkeypatch.setattr(composed.held, 'pressed', lambda _: [])

    outcome = composed.capture_cell(prepared, debugger, tmp_path, framework='winforms', profile='primary',
                                    side='reference', fixture=program, entry=entry, bridge=None)
    if error:
        with pytest.raises(ValueError, match=error):
            asyncio.run(outcome)
    else:
        assert asyncio.run(outcome)['decoy'] == {'pid': 56, 'birth': decoy['processStartTicks'], 'hwnd': 334}


@pytest.mark.parametrize('scenario_fails', [False, True])
def test_composed_retirement_write_failure_preserves_the_scenario_error(tmp_path, monkeypatch, scenario_fails):
    scenario = ValueError('lost keyboard receiver')
    retirement = OSError('retirement storage failed')
    original_save = composed.save

    async def capture_side(*args, **kwargs):
        if scenario_fails:
            raise scenario

    def save(path, data):
        if path.name == 'retirement.json':
            raise retirement
        original_save(path, data)

    monkeypatch.setattr(composed, 'capture_side', capture_side)
    monkeypatch.setattr(composed, 'DesktopWitness', nullcontext)
    monkeypatch.setattr(composed.held, 'pressed', lambda _: [])
    monkeypatch.setattr(composed, 'save', save)
    prepared = SimpleNamespace(work=tmp_path / 'work', fixture_runtime=tmp_path / 'runtime.exe')
    with pytest.raises(ValueError if scenario_fails else OSError) as failure:
        asyncio.run(composed.capture_cell(prepared, None, tmp_path, framework='winforms', profile='primary',
                                          side='reference', fixture=None, entry=None, bridge=None))
    assert failure.value is (scenario if scenario_fails else retirement)
    if scenario_fails:
        assert failure.value.__cause__ is retirement


def sample_at(seq, request_id, label, action):
    target = sample()
    target['fixture'].update(seq=seq, appliedActions=[action])
    decoy = dict(seq=seq, sampledSeq=seq)
    return [dict(observation=row, label=label, nextRequest=request_id) for row in (target, decoy)]


@pytest.mark.parametrize('wrong_bracket', [False, True])
def test_replay_binds_the_wheel_capability_probe_between_protected_samples(tmp_path, wrong_bracket):
    wire = [*exchange(3, 'tools/call', {'name': 'start_debug', 'arguments': {}}, {}),
            *exchange(4, 'tools/list', {}, {'tools': [], 'nextCursor': 'second'}),
            *exchange(5, 'tools/list', {'cursor': 'second'}, {'tools': [{'name': composed.SCREEN}]}),
            *exchange(6, 'tools/call', {'name': 'stop_debug', 'arguments': {}}, {'structuredContent': {'state': 'idle'}})]
    first, foreign_first = sample_at(1, 6 if wrong_bracket else 4, 'protected-before', composed.PROTECT)
    last, foreign_last = sample_at(2, 6, 'protected-after', composed.held.SAMPLE)
    replay = composed.Replay(wire, [first, last], [foreign_first, foreign_last], tmp_path)

    async def exercise():
        await replay.call('start_debug')
        await replay.observe('protected-before', protect=True)
        assert set(await replay.catalog()) == {composed.SCREEN}
        await replay.observe('protected-after')
        await replay.finish()
        assert replay.origins['tools/list'] == [4, 5]

    if wrong_bracket:
        with pytest.raises(ValueError, match='wrong original wire bracket'):
            asyncio.run(exercise())
    else:
        asyncio.run(exercise())


@pytest.mark.parametrize(('framework', 'input_at'), [
    ('winforms', None), ('winforms', 'selected'), ('wpf', None), ('wpf', 'popup-closed'),
])
def test_fallback_cell_replays_a_single_owned_lifetime_without_unsafe_capture(tmp_path, framework, input_at):
    from .native_keyboard_qualification_editor import FALLBACK_REASON

    fixture_path = tmp_path / 'SmokeTestApp.dll'
    directory = tmp_path / 'fixture'
    target = sample()
    env = {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_COMPOSED_CAPTURE': '1'}
    if framework == 'wpf':
        env.update(NATIVE_DISCOVERY_SCOPED_KEYS='1', NATIVE_DISCOVERY_SCOPED_KEYS_BOUNDARY='1')
        target['desktop']['siblingOwner'] = 55
        target['fixture']['keyboard'] = {
            'hwnd': '333', 'foreground': '333', 'focus': composed.keys.EDITOR, 'text': '', 'nextText': '',
            'packets': [], 'submenuOpen': False, 'submenuInvocations': 0,
            'sibling': {'hwnd': '334', 'packets': [], 'topology': {
                'separateNativeRoots': True, 'sameProcess': True, 'nestedInPrimaryUia': True,
                'duplicateEditors': 2, 'siblingEditors': 1,
            }},
        }
    other = {'pid': 56, 'handle': '335', 'processStartTicks': '638983064568770001',
             'events': {'key': 0, 'mouse': 0, 'invoke': 0}, 'childEvents': {'focus': 0, 'mouse': 0}}
    wire, receiver, decoy = [], [], []

    def respond(tool, args, data):
        wire.extend(exchange(len(wire) // 2 + 1, 'tools/call', {'name': tool, 'arguments': args},
                             {'structuredContent': data}))

    def observe(label, *, protected=False):
        seq = len(receiver) + 1
        if label == input_at:
            composed.keyboard(target)['text'] = 'unexpected input'
        fixture_report = deepcopy(target)
        fixture_report['fixture'].update(seq=seq, appliedActions=[composed.PROTECT if label == 'protected-before' else composed.held.SAMPLE])
        fixture_report['desktop']['affinity'] = 0x11 if protected else 0
        request_id = len(wire) // 2 + 1
        receiver.append(dict(label=label, nextRequest=request_id, observation=fixture_report))
        decoy.append(dict(label=label, nextRequest=request_id, observation=dict(other, seq=seq, sampledSeq=seq)))

    def modifier_refusal(tool):
        return f'FlaUI bridge required for {tool[3:]}. The pywinauto backend does not track persistent modifier state.'

    respond('start_debug', {'program': str(fixture_path), 'cwd': str(tmp_path), 'pre_build': False,
                            'stop_at_entry': False, 'stealth_mode': False,
                            'env': env}, {'data': {'success': True}})
    observe('original')
    respond('get_debug_state', {}, {'data': {'debuggeePid': 55}})
    respond('ui_switch_window', {'name': TITLES['main']}, {'error': composed.SWITCH_REASON})
    observe('selected')
    if framework == 'wpf':
        respond(composed.FIND, composed.keys.CHILD_SELECTOR, {'error': composed.FIND_MISSING_REASON})
        observe('popup-closed')
        respond(composed.keys.TOOL, composed.keys.arguments(composed.keys.MENU_SELECTOR, ['ENTER']),
                {'status': 'BLOCKED', 'unsupported': True, 'backend': 'pywinauto', 'reason': FALLBACK_REASON})
        observe('popup-enter')
    editor_name = {'name': 'Owned keyboard editor', 'control_type': 'Edit'}
    selector = {**composed.EDITOR, 'control_type': 'Edit', 'root_id': 'ScopedRoot'}
    respond(composed.FIND, selector, {'data': {'name': editor_name['name'], 'automationId': composed.keys.EDITOR}})
    respond(composed.FOCUS, selector, {'data': {'focused': True}})
    observe('editor-focus')
    respond(composed.held.HOLD, composed.CHORD, {'error': modifier_refusal(composed.held.HOLD)})
    observe('ctrl-held')
    respond(composed.keys.TOOL, composed.keys.arguments(composed.EDITOR, ['F8', composed.INVALID_KEY]),
            {'data': {'status': 'FAIL', 'reason': 'unknown key', 'invalid_key': composed.INVALID_KEY,
                      'sent_count': 0, 'final_held_modifiers': []}})
    observe('refused-while-held')
    respond(composed.held.GET, {}, {'data': {'modifiers': []}})
    respond(composed.held.RELEASE, composed.CHORD, {'error': modifier_refusal(composed.held.RELEASE)})
    observe('ctrl-released')
    respond(composed.held.GET, {}, {'data': {'modifiers': []}})
    reply = {'code': composed.PROVENANCE, 'error': 'Physical capture provenance is unavailable for the selected window'}
    args = composed.raster_arguments(target)
    for label, options in (('permitted-crop', args), ('protected-after', dict(args, compositor_fallback=True))):
        if label == 'protected-after':
            observe('protected-before', protected=True)
        wire.extend(exchange(len(wire) // 2 + 1, 'tools/call', {'name': composed.SCREEN, 'arguments': options},
                             {'content': [{'type': 'text', 'text': json.dumps(reply)}]}))
        observe(label, protected=label == 'protected-after')
    respond('stop_debug', {}, {'state': 'idle'})

    async def replay_cell(originals):
        replay = composed.Replay(originals, receiver, decoy, tmp_path)
        owner, foreign, final = await composed.journey(replay, fixture_path, directory, framework, 'fallback', 'candidate')
        await replay.finish()
        assert owner == (55, target['fixture']['processStartTicks'], '333')
        assert foreign['pid'] == 56 and final['desktop']['affinity'] == 0x11
        assert foreign['sampledSeq'] == final['fixture']['seq'] == len(receiver)
        assert len(replay.origins[composed.keys.TOOL]) == (2 if framework == 'wpf' else 1)

    if input_at:
        with pytest.raises(ValueError, match='changed application state'):
            asyncio.run(replay_cell(wire))
        return
    asyncio.run(replay_cell(wire))
    decoy[-1]['observation']['childEvents'] = {'focus': 1, 'mouse': 0}
    with pytest.raises(ValueError, match='decoy received'):
        asyncio.run(replay_cell(wire))
    decoy[-1]['observation']['childEvents'] = other['childEvents']
    retry_id = len(wire) // 2 + 1
    retry = exchange(retry_id, 'tools/call', {'name': composed.keys.TOOL, 'arguments': {}}, {})
    with pytest.raises(ValueError, match='extra or missing operations'):
        asyncio.run(replay_cell([*wire, *retry]))


def test_composed_diagnostic_records_only_fallback_peers_without_an_acceptance_claim(monkeypatch, tmp_path):
    from . import native_ui_qualification_pair as pair
    from .test_native_ui_qualification_pair import qualification_inputs

    monkeypatch.chdir(tmp_path)
    scratch, package, wheel, reference, fixtures, boundary = qualification_inputs(monkeypatch, tmp_path)
    debugger = scratch / composed.STOCK[composed.PLATFORM][2]
    debugger.write_bytes(b'debugger')
    for framework in set(composed.FRAMEWORKS) - fixtures.keys():
        fixtures[framework] = scratch / f'{framework}.dll'
        fixtures[framework].write_bytes(framework.encode())
        fixtures[framework].with_suffix('.exe').write_bytes(framework.encode())
    monkeypatch.setattr(composed, 'require_runner', lambda source: None)
    monkeypatch.setattr(composed, 'DIGEST', composed.sha256(wheel))

    async def observed_cell(prepared, debugger, output, *, framework, profile, side, fixture, entry, bridge):
        return {'files': {'wire': f'{profile}-{framework}-{side}/wire.json'}, 'requestIds': [8],
                'bridge': bridge}

    monkeypatch.setattr(composed, 'capture_cell', observed_cell)
    with pair.prepared_pair(boundary['sourceSha'], package, wheel, reference, fixtures) as prepared:
        diagnostic = composed.capture_composed(prepared, debugger, scratch / 'diagnostic', fallback_only=True)
    assert set(diagnostic) == {'request', 'reference', 'actual'}
    for side in ('actual', 'reference'):
        assert diagnostic[side].keys() == {f'fallback-{name}' for name in composed.FRAMEWORKS}
        assert all(cell['bridge'] is None for cell in diagnostic[side].values())


def test_capture_refuses_non_hosted_execution_before_starting_a_fixture(monkeypatch, tmp_path):
    monkeypatch.delenv('GITHUB_ACTIONS', raising=False)
    prepared = SimpleNamespace(boundary={'card': composed.CARD, 'platform': composed.PLATFORM, 'sourceSha': 'a' * 40})
    with pytest.raises(ValueError, match='isolated GitHub-hosted'):
        composed.capture_composed(prepared, tmp_path / 'debugger.exe', tmp_path / 'evidence')
    assert not (tmp_path / 'evidence').exists()
