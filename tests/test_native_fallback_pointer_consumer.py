import json
from copy import deepcopy

import pytest

from .native_fallback_pointer_consumer import (
    CASES, COUNTERS, SCOPED_CASES, TOOLS, checked_observation, compare_observations, observe, replay, require_scoped_click,
)
from .native_physical_click_consumer import SIGNATURE
from .native_window_discovery_consumer import MARKER_ID, MARKER_TYPE, MARKERS, ROOT_ID, TITLES, Call, Recorder


def evidence(label, *, error=None):
    case = next(case for case in (*CASES, *SCOPED_CASES[1:]) if case[0] == label)
    _, tool, args, point_key = case
    button, edit = {'x': 480, 'y': 325}, {'x': 480, 'y': 350}
    point = button if point_key == 'buttonPoint' else edit
    receiver = dict.fromkeys(COUNTERS, 0) | {
        'pid': 7, 'processStartTicks': '1234', 'hwnd': '101', 'lastSequence': 0, 'dropped': 0, 'packets': [],
        'cursor': edit, 'focus': 'PointerNonInvoke', 'foregroundHwnd': '101', 'dpi': 96, 'menuOpen': False,
        'scrollOffset': 0, 'horizontalOffset': 0, 'buttonPoint': button, 'nonInvokePoint': edit,
        'buttonBounds': {'left': 420, 'right': 540, 'top': 309, 'bottom': 341},
    }
    client = [130, point['y'] - 100]
    desktop = {'client': client, 'foreground': 101, 'released': True, 'window': [101, 7], 'hit': [101, 7], 'dpi': 96}
    before, after = ({'receiver': {**receiver, 'seq': seq}, 'desktop': desktop} for seq in (1, 2))
    decoy = [{'pid': 8, 'processStartTicks': '4567', 'handle': '102', 'sampledSeq': seq, 'visible': True, 'rect': {},
              'pointer': {**receiver, 'pid': 8, 'processStartTicks': '4567', 'hwnd': '102', 'seq': seq}}
             for seq in (5, 6)]
    if error:
        body = {'error': error}
    elif tool == 'ui_hover':
        assert args is not None
        capability = 'selector-scoped pointer hover'
        body = {'status': 'BLOCKED', 'backend': 'pywinauto', 'capability': capability,
                'reason': capability + ' requires the FlaUI bridge backend',
                'requested': {'selector': {'automation_id': 'PointerTarget'}, 'timeout_ms': args.get('timeout_ms', 5000)},
                'accepted': {'backend': 'FlaUI', 'capability': capability}}
    elif label in ('scoped-button', 'wrong-root', 'wrong-name'):
        body = {'clicked': True, 'method': 'element_search'}
        after['receiver']['buttonClicks'] += 1
    else:
        if tool == 'ui_right_click':
            body = {'right_clicked': True, 'method': 'cache', 'position': point}
            kinds = ('right-down', 'right-up')
            after['receiver'].update(menuOpen=True, menuOwnsButton=True, menuOpens=1)
        elif tool == 'ui_double_click':
            body = {'double_clicked': True, 'method': 'cache', 'position': point}
            kinds = ('left-down', 'left-up', 'left-double', 'left-up')
            after['receiver']['doubleClicks'] += 1
        else:
            body = {'clicked': True, 'position': point} if tool == 'ui_click_at' else {'clicked': True, 'method': 'element_search'}
            kinds = ('left-down', 'left-up')
            after['receiver']['nonInvokeClicks'] += 1
        packets = [dict(seq=i, kind=kind, screenX=point['x'], screenY=point['y'], clientX=client[0], clientY=client[1],
                        signature=SIGNATURE, mapped=True, dpi=96, left=i % 2 == 1 and kind.startswith('left'),
                        right=i % 2 == 1 and kind.startswith('right')) for i, kind in enumerate(kinds, 1)]
        after['receiver'].update(packets=packets, lastSequence=len(packets), cursor=point)
    arguments = point if args is None else args
    req = {'id': 5, 'params': {'name': tool, 'arguments': arguments}}
    res = {'id': 5, 'result': {'isError': False, 'structuredContent': {'data': body}}}
    return deepcopy((case, Call(tool, arguments, req, res), before, after, decoy))


@pytest.mark.parametrize(('case', 'outcome'), [
    ('absolute-edit', 'physical-delivery'), ('right-button', 'physical-delivery'), ('double-button', 'physical-delivery'),
    ('no-invoke-edit', 'physical-delivery'), ('scoped-button', 'provider-activation'),
    ('hover-default', 'unsupported-hover'), ('hover-explicit', 'unsupported-hover'),
])
def test_only_independently_observed_pointer_effects_are_attributed(case, outcome):
    assert observe(*evidence(case))['outcome'] == outcome


@pytest.mark.parametrize(('case', 'corrupt', 'reason'), [
    ('absolute-edit', lambda a, d: a['receiver'].update(nonInvokeClicks=0), 'receiver effect'),
    ('absolute-edit', lambda a, d: a['receiver']['packets'][0].update(signature=0), 'attribution'),
    ('absolute-edit', lambda a, d: a['receiver']['packets'][0].update(clientX=0), 'attribution'),
    ('double-button', lambda a, d: a['receiver']['packets'][2].update(kind='right-down'), 'double packet order'),
    ('right-button', lambda a, d: a['receiver'].update(menuOwnsButton=False), 'own context menu'),
    ('right-button', lambda a, d: a['desktop'].update(released=False), 'held button'),
    ('right-button', lambda a, d: a['desktop'].update(foreground=102), 'foreground'),
    ('hover-explicit', lambda a, d: a['receiver'].update(cursor={'x': 480, 'y': 325}), 'changed the observed cursor'),
    ('hover-default', lambda a, d: a['receiver'].update(packets=[{'seq': 1, 'kind': 'move', 'mapped': True,
                                                               'signature': SIGNATURE, 'screenX': 480, 'screenY': 350}],
                                                      lastSequence=1), 'generated input'),
    ('absolute-edit', lambda a, d: d[1]['pointer'].update(buttonClicks=1), 'receiver effect'),
    ('absolute-edit', lambda a, d: d[1]['pointer'].update(pid=7), 'independent decoy'),
])
def test_false_effects_drift_and_misdelivery_cannot_pass(case, corrupt, reason):
    spec, reply, before, after, decoy = evidence(case)
    corrupt(after, decoy)
    with pytest.raises(ValueError, match=reason):
        observe(spec, reply, before, after, decoy)


@pytest.mark.parametrize(('history', 'change', 'valid'), [
    ('origin target down up target', {}, True),
    ('origin origin down up', {}, True),
    ('origin target origin down up', {}, False),
    ('origin down up origin', {}, False),
    ('origin target down up', {'screenX': 481}, False),
    ('origin target down up', {'mapped': False}, False),
    ('origin target down up', {'signature': SIGNATURE}, False),
    ('origin target down up', {'left': True}, False),
    ('origin target down up', {'right': True}, False),
    ('origin target down up', {'kind': 'wheel'}, False),
])
def test_physical_click_allows_stationary_moves_only_before_departure(history, change, valid):
    case, reply, _, _, _ = evidence('scoped-button')
    _, _, before, after, decoy = evidence('double-button')
    receiver = after['receiver']
    down, up = receiver['packets'][:2]
    target = dict(up, kind='move', signature=0)
    origin = dict(target, screenY=350, clientY=250)
    events = {'origin': origin | change, 'target': target, 'down': down, 'up': up}
    rows = [dict(events[name], seq=i) for i, name in enumerate(history.split(), 1)]
    receiver.update(packets=rows, lastSequence=len(rows), buttonClicks=1, doubleClicks=0)
    if valid:
        result = observe(case, reply, before, after, decoy)
        assert result['outcome'] == 'physical-delivery'
        assert result['point'] == before['receiver']['buttonPoint']
    else:
        with pytest.raises(ValueError, match='unexpected motion|button packet order'):
            observe(case, reply, before, after, decoy)


@pytest.mark.parametrize('double_clicks', (0, 1))
def test_signed_selector_click_keeps_unintended_double_click_as_a_failure(double_clicks):
    case, reply, _, _, _ = evidence('scoped-button')
    _, _, before, after, decoy = evidence('double-button')
    observed = after['receiver']
    observed.update(packets=observed['packets'][:2], lastSequence=2, buttonClicks=1, doubleClicks=double_clicks)
    if double_clicks:
        with pytest.raises(ValueError, match='scoped-button request 5: wrong receiver effect: doubleClicks'):
            checked_observation(case, reply, before, after, decoy)
    else:
        assert checked_observation(case, reply, before, after, decoy)['outcome'] == 'physical-delivery'


def test_comparison_keeps_raw_refusals_and_labels_a_lost_working_route():
    errors = {'reference': {'no-invoke-edit': 'Cannot click element: no click method'},
              'candidate': {'no-invoke-edit': 'The selected control does not support InvokePattern.',
                            'scoped-button': 'This click route requires only an AutomationId and does not send physical pointer input.'}}
    peers = []
    for side in ('reference', 'candidate'):
        recorder = Recorder('wpf', side, 'fallback')
        for tool in TOOLS:
            calls, facts = [], []
            for label, case_tool, _, _ in CASES:
                if tool == case_tool:
                    raw = evidence(label, error=errors[side].get(label))
                    calls.append(raw[1])
                    facts.append({'case': label, **observe(*raw)})
            recorder.record('tool:' + tool, 'receiver effects', {'cases': facts}, calls)
        peers.append(recorder)
    report = compare_observations(peers[0], peers[1], TOOLS)
    assert report['productStatus'] == 'NOT_QUALIFIED'
    assert report['cases']['scoped-button']['difference'] == 'native-lost-working-route'
    edit = report['cases']['no-invoke-edit']
    assert edit['difference'] == 'distinct-observed-outcome'
    assert edit['reference']['reply']['data']['error'] == errors['reference']['no-invoke-edit']
    assert edit['candidate']['reply']['data']['error'] == errors['candidate']['no-invoke-edit']


@pytest.mark.parametrize('ignored_constraint', ['wrong-root', 'wrong-name', None])
def test_scoped_click_requires_exact_admission_without_delivering_to_other_selectors(ignored_constraint):
    reference = observe(*evidence('scoped-button'))
    interactions = {
        label: observe(*evidence(label, error='No matching control' if label != 'scoped-button' and label != ignored_constraint else None))
        for label, _, _, _ in SCOPED_CASES
    }
    if ignored_constraint:
        with pytest.raises(ValueError, match=f'{ignored_constraint} must refuse'):
            require_scoped_click(interactions, reference)
    else:
        require_scoped_click(interactions, reference)
        interactions['scoped-button'] = observe(*evidence('scoped-button', error='The old AutomationId-only gate refused.'))
        with pytest.raises(ValueError, match='restore one provider activation'):
            require_scoped_click(interactions, reference)


def captured_evidence():
    marker = {'automationId': MARKER_ID, 'name': MARKERS['main'], 'controlType': MARKER_TYPE}
    observed = {'schemaVersion': 1, 'pid': 7, 'processStartTicks': '1234', 'phase': 'main', 'seq': 0,
                'exitRequested': False, 'rootAutomationId': ROOT_ID, 'markerAutomationId': MARKER_ID,
                'markerNames': MARKERS, 'markers': [{**marker, 'windowRole': 'main'}],
                'windows': [{'role': 'main', 'handle': '101', 'identityKind': 'hwnd', 'title': TITLES['main'],
                             'automationId': 'DiscoveryMainWindow', 'visible': True, 'marker': marker,
                             'root': {'automationId': ROOT_ID}}]}
    frames, fixture, decoy = [], [{'label': 'main', 'observation': observed, 'nextRequest': 4}], []

    def exchange(request, response, request_id):
        for direction, message in (('sent', {'method': 'tools/call', **request}), ('received', response)):
            frames.append({'direction': direction, 'text': json.dumps({**message, 'jsonrpc': '2.0', 'id': request_id})})

    def lifecycle(tool, request_id, state):
        exchange({'params': {'name': tool, 'arguments': {}}},
                 {'result': {'structuredContent': {'data': {'success': True}, 'state': state}}}, request_id)

    lifecycle('start_debug', 3, 'running')
    for request_id, (label, _, _, _) in enumerate(CASES, 4):
        _, reply, before, after, foreign = evidence(label)
        exchange(reply.request, reply.response, request_id)
        for offset, (tag, target, other) in enumerate(zip(('before', 'after'), (before, after), foreign, strict=True)):
            other['seq'] = other['sampledSeq']
            fixture.append({'label': f'{label}/{tag}', 'observation': target, 'nextRequest': request_id + offset})
            decoy.append({'label': f'{label}/{tag}', 'observation': other, 'nextRequest': request_id + offset})
    lifecycle('stop_debug', 4 + len(CASES), 'idle')
    return frames, fixture, decoy


def test_original_packets_must_bracket_one_wire_request_in_the_same_lifetime():
    frames, fixture, decoy = captured_evidence()
    assert replay(frames, fixture, decoy)['absolute-edit']['outcome'] == 'physical-delivery'
    decoy[0]['nextRequest'] += 1
    with pytest.raises(ValueError, match='did not bracket'):
        replay(frames, fixture, decoy)


def test_a_replayed_mutation_is_rejected_even_if_it_returned_success():
    frames, fixture, decoy = captured_evidence()
    for row in frames[2:4]:
        replayed = dict(json.loads(row['text']), id=20)
        frames.append({**row, 'text': json.dumps(replayed)})
    with pytest.raises(ValueError, match='replayed fallback pointer request'):
        replay(frames, fixture, decoy)


def test_hover_default_is_not_substituted_for_an_explicit_timeout():
    spec, reply, before, after, decoy = evidence('hover-explicit')
    reply.body['requested']['timeout_ms'] = 5000
    with pytest.raises(ValueError, match='fallback hover block or timeout'):
        observe(spec, reply, before, after, decoy)
