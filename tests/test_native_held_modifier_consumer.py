import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from . import native_held_modifier_consumer as consumer
from .native_held_modifier_consumer import check_decoy, replay
from .native_window_discovery_consumer import MARKER_ID, MARKERS, ROOT_ID, TITLES, ObservationError


PID, HWND, BIRTH = 200, '12345', '638355968000000000'
POINTS = [{'x': 300, 'y': y} for y in (320, 349, 382)]


def receiver(seq, selected, keys, buttons):
    marker = {'automationId': MARKER_ID, 'name': MARKERS['main'], 'controlType': 'Text'}
    return {
        'schemaVersion': 1, 'seq': seq, 'phase': 'main', 'exitRequested': False, 'rejections': [],
        'appliedActions': ['snapshot-sample'] * seq, 'pid': PID, 'processStartTicks': BIRTH,
        'rootAutomationId': ROOT_ID, 'markerAutomationId': MARKER_ID, 'markerNames': MARKERS,
        'windows': [{'role': 'main', 'title': TITLES['main'], 'visible': True, 'identityKind': 'hwnd', 'handle': HWND,
                     'automationId': 'DiscoveryMainWindow', 'root': {'automationId': ROOT_ID}, 'marker': marker}],
        'markers': [{'windowRole': 'main', **marker}],
        'heldSelection': {'id': 'HeldModifierList', 'focusWithin': True, 'selected': selected,
                          'rows': [{'id': f'HeldModifierRow{i}', 'point': point} for i, point in enumerate(POINTS)]},
        'keyboard': {'hwnd': HWND, 'foreground': HWND, 'packets': [
            dict(hwnd=HWND, vk=17, scan=29, extended=False, down=down, signature=0x4E434442) for down in keys]},
        'pointer': {'pid': PID, 'processStartTicks': BIRTH, 'hwnd': HWND, 'foregroundHwnd': HWND, 'seq': seq,
                    'dpi': 96, 'dropped': 0, 'lastSequence': len(buttons), 'packets': buttons},
    }


def sample(label, next_request, seq, selected=(), keys=(), points=()):
    packets = []
    for point in points:
        for down in (True, False):
            x, y = point['x'], point['y']
            packets.append(dict(seq=len(packets) + 1, kind='left-down' if down else 'left-up', mapped=True,
                                screenX=x, screenY=y, clientX=x - 220, clientY=y - 220, dpi=96,
                                left=down, right=False, control=True, signature=0x4E434442))
    return {'label': label, 'nextRequest': next_request, 'observation': {
        'fixture': receiver(seq, list(selected), keys, packets),
        'desktop': {'foreground': int(HWND), 'owner': PID, 'pressed': [17, 162] if keys == (True,) else [],
                    'rows': [{'hit': [int(HWND), PID], 'client': [p['x'] - 220, p['y'] - 220], 'dpi': 96} for p in POINTS]},
    }}


def decoy(label, request, seq):
    return {'label': label, 'nextRequest': request, 'observation': {
        'pid': 201, 'processStartTicks': BIRTH, 'handle': '54321', 'seq': seq, 'sampledSeq': seq, 'visible': True,
        'title': 'Discovery Decoy', 'automationId': 'DiscoveryDecoyWindow', 'root': {}, 'marker': {},
        'events': {}, 'childEvents': {}, 'exitRequested': False, 'rect': {},
        'pointer': {'pid': 201, 'processStartTicks': BIRTH, 'hwnd': '54321', 'seq': seq,
                    'dropped': 0, 'lastSequence': 0, 'packets': []},
        'keyboard': {'hwnd': '54321', 'packets': []},
    }}


def test_terminal_hold_records_fresh_ctrl_sample_before_exit(monkeypatch, tmp_path):
    fixture = tmp_path / 'fixture'
    fixture.mkdir()
    observation_path = fixture / 'observation.json'
    observation_path.write_text(json.dumps(receiver(0, [], (), ())), encoding='utf-8')
    tool_results = {
        'start_debug': {'success': True},
        'get_debug_state': {'debuggeePid': PID},
        'ui_find_element': {'found': True, 'automationId': 'HeldModifierList', 'controlType': 'List'},
        consumer.HOLD: {'held': True, 'modifiers': ['ctrl']},
    }

    class Wire:
        next_id = 3
        held = False

        async def begin(self, method, payload):
            self.response_data = tool_results[payload['name']]
            self.held |= payload['name'] == consumer.HOLD
            request_id = self.next_id
            self.next_id += 1
            return request_id

        async def response(self, request_id):
            return {'id': request_id, 'result': {'structuredContent': {'data': self.response_data}}}

    wire = Wire()

    class SamplingOracle(consumer.SelectionOracle):
        def send(self, action):
            assert action == consumer.SAMPLE and wire.held
            observation_path.write_text(json.dumps(receiver(1, [], (True,), ())), encoding='utf-8')
            return 1

        async def settled(self, action, **_options):
            raise KeyError(action)

    monkeypatch.setattr(consumer, 'hosted', lambda _scope: None)
    monkeypatch.setattr(consumer, 'SelectionOracle', SamplingOracle)
    monkeypatch.setattr(consumer, 'DesktopWitness', lambda: nullcontext(
        SimpleNamespace(foreground=lambda: int(HWND), owner=lambda _hwnd: PID)))
    monkeypatch.setattr(consumer, 'pressed', lambda _desktop: list(consumer.CTRL) if wire.held else [])

    monkeypatch.delattr(asyncio, 'timeout', raising=False)
    asyncio.run(consumer.terminal_hold(wire, tmp_path / 'program.dll', fixture, tmp_path / 'decoy', 'wpf', 'candidate'))

    _, held = map(json.loads, (fixture / 'witnesses.jsonl').read_text(encoding='utf-8').splitlines())
    assert (held['label'], held['nextRequest'], held['observation']['seq']) == ('held-before-exit', 7, 1)
    assert consumer.transitions(held['observation']['keyboard']['packets'], HWND) == [(0x11, 0x1D, False, True)]


@pytest.mark.parametrize('signature', [0, consumer.SIGNATURE])
def test_no_click_stage_accepts_only_unsigned_pointer_movement(signature):
    before = sample('hold', 5, 1, keys=(True,))['observation']
    after = sample('get-before-clicks', 6, 2, keys=(True,))['observation']
    after['fixture']['pointer'].update(lastSequence=1, packets=[{
        'seq': 1, 'kind': 'move', 'signature': signature,
    }])
    stage = consumer.STAGES[1]
    expectation = pytest.raises(ObservationError, match='extra pointer action') if signature else nullcontext()
    with expectation:
        consumer.check_step(stage, before, after, (PID, BIRTH, HWND), 2)


@pytest.mark.parametrize(('foreground', 'pid'), [(54321, 201), (54321, 202), (67890, 201)])
def test_stop_witness_requires_the_decoy_foreground_identity(foreground, pid):
    desktop = SimpleNamespace(foreground=lambda: foreground, owner=lambda _hwnd: pid)
    expected = decoy('after-original-exit', 7, 2)['observation']
    if (foreground, pid) == (54321, 201):
        assert consumer.require_decoy_foreground(desktop, expected) == (54321, 201)
    else:
        with pytest.raises(ObservationError, match='decoy must be foreground'):
            consumer.require_decoy_foreground(desktop, expected)


def test_natural_decoy_activation_is_not_input_but_a_key_is_still_refused():
    before = decoy('before', 7, 1)['observation']
    after = decoy('after', 7, 2)['observation']
    for row, focus in ((before, 1), (after, 2)):
        row['events'] = {'activated': focus, 'focus': focus, 'key': 0, 'mouse': 0, 'invoke': 0}
        row['childEvents'] = {'focus': 0, 'mouse': 0}
    original = receiver(1, [], (), ())
    check_decoy(before, after, original, natural_focus=True)
    after['events']['key'] = 1
    with pytest.raises(ObservationError, match='changed events'):
        check_decoy(before, after, original, natural_focus=True)


def tool_frames(held_after_release):
    exchanges = [
        ('start_debug', {'env': {'NATIVE_DISCOVERY_HELD_MODIFIERS': '1'}, 'stealth_mode': False}, {'success': True}),
        ('get_debug_state', {}, {'debuggeePid': PID}),
        ('ui_find_element', {'automation_id': 'HeldModifierList', 'control_type': 'List'},
         {'found': True, 'automationId': 'HeldModifierList', 'controlType': 'List'}),
        ('ui_hold_modifiers', {'modifiers': ['ctrl']}, {'held': True, 'modifiers': ['ctrl']}),
        ('ui_get_held_modifiers', {}, {'modifiers': ['ctrl']}),
        ('ui_click_at', POINTS[0], {'clicked': True, 'position': POINTS[0]}),
        ('ui_click_at', POINTS[2], {'clicked': True, 'position': POINTS[2]}),
        ('ui_get_held_modifiers', {}, {'modifiers': ['ctrl']}),
        ('ui_release_modifiers', {'modifiers': 'all'}, {'released': True, 'modifiers': []}),
        ('ui_get_held_modifiers', {}, {'modifiers': held_after_release}),
        ('stop_debug', {}, {'success': True}),
    ]
    for request, (tool, args, body) in enumerate(exchanges, 1):
        yield {'direction': 'sent', 'text': json.dumps({'jsonrpc': '2.0', 'id': request, 'method': 'tools/call',
                                                        'params': {'name': tool, 'arguments': args}})}
        yield {'direction': 'received', 'text': json.dumps({'jsonrpc': '2.0', 'id': request, 'result': {
            'structuredContent': {'state': 'idle' if tool == 'stop_debug' else 'running', 'data': body},
        }})}


@pytest.mark.parametrize("selector, x_shift, y_shift", (("Row_5", 0, 0), ("HeldModifierRow1", 0, 0),
                                                        ("Row_5", 1, 0), ("Row_5", 0, -1)))
def test_prompt_middle_row_binds_selector_to_the_signed_receiver(selector, x_shift, y_shift):
    index = 1
    stage = consumer.PROMPT_STAGES[3]
    states = [sample('before', 7, 4, (0,), (True,), (POINTS[0],))['observation'],
              sample('after', 8, 5, (0, 1), (True,), POINTS[:2])['observation']]
    for state in states:
        for row, name in zip(state['fixture']['heldSelection']['rows'], consumer.PROMPT_ROWS, strict=True):
            row['id'] = name
    reply = consumer.Call(consumer.SELECTOR_CLICK, {'automation_id': selector}, {'id': 7}, {
        'result': {'structuredContent': {'data': {'clicked': True, 'automationId': consumer.PROMPT_ROWS[index],
                                                 'method': 'MouseClick', 'x': POINTS[index]['x'] + x_shift,
                                                 'y': POINTS[index]['y'] + y_shift}}},
    })
    if selector != consumer.PROMPT_ROWS[index] or x_shift or y_shift:
        with pytest.raises(ObservationError, match='wrong public modifier or click reply'):
            consumer.check_reply(stage, reply, states[0])
    else:
        consumer.check_reply(stage, reply, states[0])
        consumer.check_step(stage, *states, (PID, BIRTH, HWND), 5, prompt_linked=True)


def test_replay_rejects_stale_held_ledger_after_independently_observed_release():
    both = (POINTS[0], POINTS[2])
    originals = [
        {'label': 'main', 'nextRequest': 2, 'observation': receiver(0, [], (), ())},
        sample('before', 4, 1), sample('hold', 5, 2, keys=(True,)), sample('get-before-clicks', 6, 3, keys=(True,)),
        sample('click-first', 7, 4, (0,), (True,), (POINTS[0],)), sample('click-last', 8, 5, (0, 2), (True,), both),
        sample('get-after-clicks', 9, 6, (0, 2), (True,), both), sample('release-all', 10, 7, (0, 2), (True, False), both),
        sample('get-clear', 11, 8, (0, 2), (True, False), both),
        sample('settled', 11, 9, (0, 2), (True, False), both),
    ]
    foreign = [decoy('before', 4, 1), decoy('after', 11, 2)]
    natural = {'exit_code': 0, 'forced': False, 'remaining_observed_processes': 0}
    processes = {'peer': {'pid': 100, **natural, 'inventory': [{'pid': PID, 'parent': 100, 'birth': 1_700_000_000.0}]},
                 'decoy': {'pid': 201, **natural}}

    assert replay(tool_frames([]), originals, foreign, processes)['selected'] == [0, 2]
    with pytest.raises(ObservationError, match='get-clear: wrong public modifier'):
        replay(tool_frames(['ctrl']), originals, foreign, processes)
