import json
import sys
from copy import deepcopy

import pytest

from . import native_pointer_qualification as qualification
from .native_physical_click_consumer import SIGNATURE, Display
from .native_pointer_qualification import check_offset_placement, group_profiles
from .native_pointer_qualification_replay import (
    Cell,
    as_call,
    bind_decoy,
    bind_target,
    hover_deadline,
    profiles,
    records,
    refusal,
    require_cancellation,
    selected,
    stale_cache_refusal,
)


def test_deferred_click_refuses_a_changed_install_before_starting_a_receiver(tmp_path, monkeypatch):
    workspace = tmp_path / 'installed'
    install = workspace / 'candidate'
    digests = {}
    for name in qualification.MEMBERS:
        member = install / name
        member.parent.mkdir(parents=True, exist_ok=True)
        member.write_bytes(name.encode())
        digests[name] = qualification.sha256(member)
    host = qualification.MEMBERS[0]
    (install / host).write_bytes(b'a different installed host')
    stamp = {'hostSha256': digests[host], 'packageMembers': digests}
    evidence = tmp_path / 'evidence'
    monkeypatch.setattr(sys, 'argv', ['pointer-qualification', 'capture-click'])
    monkeypatch.setattr(qualification, 'environment', lambda: (
        tmp_path, evidence, workspace, None, None, None, None, stamp,
    ))
    with pytest.raises(ValueError, match='installed package members no longer identify the candidate'):
        qualification.main()
    assert not evidence.exists()


def observed_call(tool, arguments, outcome):
    return {'outcome': outcome, 'call': {'request': {'params': {'name': tool, 'arguments': arguments}}}}


def test_missing_operand_is_not_covered_by_accepted_refusal():
    schema = profiles()
    samples = [observed_call(tool, {key: 'value' for key in options}, 'observed-delivery')
               for tool, options in schema.items() if tool != 'ui_hover']
    samples.extend((
        observed_call('ui_hover', {'xpath': '//Button', 'root_id': 'Root', 'timeout_ms': 5000}, 'signed-hover-without-click'),
        observed_call('ui_hover', {'automation_id': 'Chosen'}, 'signed-hover-without-click'),
        observed_call('ui_hover', {'control_type': 'Button', 'name': 'Chosen'}, 'refused-without-effect'),
    ))
    with pytest.raises(ValueError, match=r'tool:ui_hover/control_type.*tool:ui_hover/name'):
        group_profiles(samples)

    samples[-1]['outcome'] = 'signed-hover-without-click'
    coverage = group_profiles(samples)
    assert len(coverage) == 41
    assert coverage['tool:ui_hover/name'] == [samples[-1]]


def test_a_cancelled_drag_cannot_fill_any_of_the_released_operands():
    samples = [observed_call(tool, {key: 'value' for key in options}, 'observed-delivery')
               for tool, options in profiles().items() if tool != 'ui_drag']
    samples.extend((
        observed_call('ui_drag', {'from_automation_id': 'Source', 'to_automation_id': 'End'}, 'signed-drag-with-drop'),
        observed_call('ui_drag', {'from_x': 9, 'from_y': 40, 'to_x': 80, 'to_y': 40,
                                 'speed_ms': 300, 'hold_modifiers': ['ctrl']}, 'unknown-with-observed-release'),
    ))
    with pytest.raises(ValueError, match=r'tool:ui_drag/from_x.*tool:ui_drag/hold_modifiers'):
        group_profiles(samples)


def test_only_after_samples_before_the_next_original_call_can_prove_delivery():
    early = {'label': 'scroll/after', 'nextRequest': 4, 'observation': 'wrong bracket'}
    later = {'label': 'scroll/after', 'nextRequest': 6, 'observation': 'different request'}
    actual = {'label': 'scroll/after', 'nextRequest': 5, 'observation': 'settled sample'}
    assert selected([early, actual, later], ('scroll/after',), 5, last=True) == actual
    with pytest.raises(ValueError, match='missing or ambiguous'):
        selected([early, later], ('scroll/after',), 5, last=True)


def pointer(pid, hwnd, seq):
    return {'pid': pid, 'processStartTicks': '639323009164218151', 'hwnd': str(hwnd), 'seq': seq,
            'lastSequence': 0, 'dropped': 0, 'packets': [], 'buttonClicks': 0}


def decoy(seq):
    return {'pid': 2, 'processStartTicks': '639323009164218151', 'handle': '12', 'sampledSeq': seq,
            'pointer': pointer(2, 12, seq), 'events': {'mouse': 0, 'key': 0, 'invoke': 0}}


@pytest.mark.parametrize(('secondary_bounds', 'change', 'error'), [
    ((-3840, 0, 0, 2160), None, None),
    ((0, 768, 3840, 2928), None, None),
    ((-3840, 0, 0, 2160), 'straddles', 'entirely within'),
    ((-3840, 0, 0, 2160), 'different-monitor', 'entirely within'),
    ((-3840, 0, 0, 2160), 'moved-within-monitor', 'window moved'),
    ((-3840, 0, 0, 2160), 'wrong-receiver', 'bracketed receiver'),
    ((-3840, 0, 0, 2160), 'different-call', 'another call'),
])
def test_offset_replay_binds_genuine_signed_geometry(secondary_bounds, change, error):
    primary, secondary = Display(90, 96, (0, 0, 1024, 768)), Display(91, 288, secondary_bounds)
    l, t, r, b = secondary_bounds
    target = {**pointer(1, 11, 1), 'dpi': 288}
    other = {**decoy(3), 'pointer': {**pointer(2, 12, 1), 'dpi': 96}}

    def sample(ident, monitor, dpi, bounds):
        geometry = {'monitor': monitor, 'dpi': dpi, 'bounds': bounds}
        return {'window': ident, 'before': geometry, 'after': dict(geometry)}

    windows = {
        'target': sample([1, target['processStartTicks'], 11], 91, 288, (l + 160, t + 160, r - 160, b - 160)),
        'decoy': sample([2, other['processStartTicks'], 12], 90, 96, (20, 20, 320, 270)),
    }
    offset = {
        'call': {'request': {'id': 7, 'params': {'arguments': {'x': l + 190, 'y': t + 180}}}},
        'target': [{'observation': target}], 'decoy': [{'observation': other}],
        'placement': {'observation': windows, 'nextRequest': 8},
    }
    if change == 'straddles':
        windows['target']['before']['bounds'] = (l + 160, t + 160, r + 20, b - 160)
    elif change == 'different-monitor':
        windows['target']['after']['monitor'] = 90
    elif change == 'moved-within-monitor':
        windows['target']['after']['bounds'] = (l + 161, t + 160, r - 160, b - 160)
    elif change == 'wrong-receiver':
        windows['decoy']['window'][-1] = 13
    elif change == 'different-call':
        offset['placement']['nextRequest'] = 9
    if error is None:
        check_offset_placement(offset, primary, secondary)
    else:
        with pytest.raises(ValueError, match=error):
            check_offset_placement(offset, primary, secondary)


def test_lifetime_and_decoy_effect_are_independent_of_the_positive_reply():
    before, after = pointer(1, 11, 1), pointer(1, 11, 2)
    d0, d1 = decoy(3), decoy(4)
    bind_target(before, after)
    bind_decoy(d0, d1, before)

    reused = {**after, 'processStartTicks': '639323009164218152'}
    with pytest.raises(ValueError, match='substituted target'):
        bind_target(before, reused)
    with pytest.raises(ValueError, match='stale or substituted decoy'):
        bind_decoy(d0, d0, before)
    clicked = deepcopy(d1)
    clicked['events']['mouse'] = 1
    with pytest.raises(ValueError, match='decoy received'):
        bind_decoy(d0, clicked, before)


def selector_cell(*, delay_provider=False, flash_as_provider=False):
    frames, target, foreign = [], [], []
    refusals = ('stale-name', 'independent-child', 'ambiguous', 'foreign', 'covered')

    def wire(ident, name, body, args=None):
        frames.extend((
            {'direction': 'sent', 'text': json.dumps({
                'jsonrpc': '2.0', 'id': ident, 'method': 'tools/call',
                'params': {'name': name, 'arguments': args or {}},
            })},
            {'direction': 'received', 'text': json.dumps({
                'jsonrpc': '2.0', 'id': ident, 'result': {'structuredContent': body},
            })},
        ))

    def entry(mark, suffix, next_request, observation):
        return {
            'label': f'{mark}/{suffix}', 'nextRequest': next_request, 'observation': observation,
        }

    def signed(points, cursor):
        rows = [{'seq': 1, 'kind': 'move', 'mapped': True, 'clientX': cursor['x'], 'clientY': cursor['y'],
                 'screenX': cursor['x'], 'screenY': cursor['y'], 'dpi': 96, 'left': False, 'right': False,
                 'signature': 0, 'control': False}]
        if points is None:
            return rows
        for kind, left in (('left-down', True), ('left-up', False)):
            rows.append({'seq': len(rows) + 1, 'kind': kind, 'mapped': True,
                         'clientX': points['x'], 'clientY': points['y'],
                         'screenX': points['x'], 'screenY': points['y'], 'dpi': 96,
                         'left': left, 'right': False, 'signature': SIGNATURE, 'control': False})
        return rows

    fields = {'buttonClicks': 0, 'nonInvokeClicks': 0, 'independentChildClicks': 0, 'menuOpens': 0,
              'menuOpen': False, 'doubleClicks': 0, 'scrollOffset': 0, 'horizontalOffset': 0,
              'clientOrigin': {'x': 0, 'y': 0}, 'dpi': 96, 'buttonPoint': {'x': 40, 'y': 50},
              'nonInvokePoint': {'x': 60, 'y': 70},
              'buttonBounds': {'left': 10, 'top': 10, 'right': 90, 'bottom': 90}, 'foregroundHwnd': '11'}

    def receiver(seq, packets, **changes):
        return {**pointer(1, 11, seq), 'lastSequence': len(packets), 'packets': packets,
                'cursor': {'x': 20, 'y': 30}, **fields, **changes}

    wire(1, 'start_debug', {'success': True})
    plan = {
        'flash': ('flash-focus', {'automation_id': 'PointerNonInvoke'}, 'nonInvokeClicks', 'nonInvokePoint'),
        'stealth-provider': ('InvokePattern', {'automation_id': 'PointerTarget'}, 'buttonClicks', None),
        'provider': ('InvokePattern', {'automation_id': 'PointerTarget'}, 'buttonClicks', None),
        'exact': ('MouseClick', {'automation_id': 'PointerNonInvoke'}, 'nonInvokeClicks', 'nonInvokePoint'),
        'ordinary-with-secondary': ('element_search', {'automation_id': 'PointerTarget', 'name': 'Pointer target'},
                                    'buttonClicks', 'buttonPoint'),
        'scoped-compound': ('element_search', {'automation_id': 'PointerNonInvoke', 'name': 'Pointer receiver',
                                               'control_type': 'Edit', 'root_id': 'PointerClickScope'},
                            'nonInvokeClicks', 'nonInvokePoint'),
        'new-name': ('element_search', {'automation_id': 'PointerNonInvoke', 'name': 'Renamed pointer receiver',
                                        'control_type': 'Edit', 'root_id': 'PointerClickScope'},
                     'nonInvokeClicks', 'nonInvokePoint'),
        'scoped-xpath': ('element_search', {'root_id': 'PointerClickScope',
                                            'xpath': "//*[@AutomationId='PointerTarget' and @Name='Pointer target']"},
                         'buttonClicks', 'buttonPoint'),
    }
    counters = {'buttonClicks': 0, 'nonInvokeClicks': 0}
    if flash_as_provider:
        plan['flash'] = ('InvokePattern', {'automation_id': 'PointerNonInvoke'}, 'nonInvokeClicks', 'nonInvokePoint')
    cases = (*plan, *refusals)
    for ident, mark in enumerate(cases, 2):
        route, args, field, key = plan.get(mark, (None, {'automation_id': 'PointerNonInvoke'}, None, None))
        body = {'clicked': True, 'method': route} if route else {'error': 'refused'}
        if route == 'flash-focus':
            body = {'clicked': True, 'method': route, 'automationId': 'PointerNonInvoke',
                    'mode': 'flash-focus', 'flash_ms': 299, **fields[key]}
        elif route == 'MouseClick':
            body |= fields[key]
        elif route == 'InvokePattern':
            body = {'clicked': True, 'method': route,
                    'automationId': 'PointerNonInvoke' if mark == 'flash' else 'PointerTarget',
                    **({'mode': 'stealth'} if mark in ('stealth-provider', 'flash') else {})}
        wire(ident, 'ui_click', body, args)
        after_packets, applied = signed(None, {'x': 20, 'y': 30}), dict(counters)
        if key and route != 'InvokePattern':
            after_packets = signed(fields[key], fields[key])
        if field:
            applied['buttonClicks' if route == 'InvokePattern' else field] += 1
        stealth = mark in ('flash', 'stealth-provider')
        delayed = delay_provider and mark == 'provider'
        reached = counters if delayed else applied
        before = receiver(len(target) + 1, signed(None, {'x': 20, 'y': 30}), **counters,
                          foregroundHwnd='12' if stealth else '11')
        target.append(entry(mark, 'before', ident, before))
        target.append(entry(mark, 'after', ident + 1, receiver(
            before['seq'] + 1, after_packets, **reached,
            foregroundHwnd='12' if stealth else '11',
            **({'providerForegroundHwnd': '11'} if stealth else {}))))
        if delayed:
            target.append(entry(mark, 'pending', ident + 1, receiver(
                before['seq'] + 2, after_packets, **applied, foregroundHwnd='11')))
        elif not route:
            target.append(entry(mark, 'settled', ident + 1, receiver(
                before['seq'] + 2, after_packets, **counters, foregroundHwnd='11')))
        counters = applied
        foreign.append(entry(mark, 'before', ident, decoy(len(foreign) + 1)))
        foreign.append(entry(mark, 'after', ident + 1, decoy(len(foreign) + 1)))
    wire(2 + len(cases), 'stop_debug', {'success': True})
    birth = (int(target[0]['observation']['processStartTicks']) - 621355968000000000) / 10_000_000
    retired = {'exit_code': 0, 'forced': False, 'remaining_observed_processes': 0}
    return Cell({}, frames, target, foreign, {
        'peer': {**retired, 'pid': 3, 'inventory': [{'pid': 1, 'birth': birth}]},
        'decoy': {**retired, 'pid': 2},
    })


def test_replay_accepts_selector_delivery_after_initial_after_sample():
    rows = records(selector_cell(delay_provider=True), 'click')
    row = next(row for row in rows if row['scenario'] == 'provider')
    assert row['outcome'] == 'provider-activation'
    assert row['target'][-1]['label'] == 'provider/pending'
    request_id = row['call']['request']['id']
    assert row['target'][-1]['nextRequest'] == row['decoy'][-1]['nextRequest'] == request_id + 1


@pytest.mark.parametrize(
    ('change', 'diagnostic'),
    [('late-effect', 'unexpected button input'), ('next-request', 'settled'),
     ('new-lifetime', 'substituted target'), ('decoy-next-request', 'missing or ambiguous')],
)
def test_replay_rejects_unproven_selector_refusal(change, diagnostic):
    cell = selector_cell()
    settled = next(row for row in cell.target if row['label'] == 'covered/settled')
    if change == 'late-effect':
        settled['observation']['buttonClicks'] += 1
    elif change == 'next-request':
        settled['nextRequest'] += 1
    elif change == 'new-lifetime':
        settled['observation']['processStartTicks'] = '639323009164218152'
    else:
        foreign = next(row for row in cell.decoy if row['label'] == 'covered/after')
        foreign['nextRequest'] += 1
    with pytest.raises(ValueError, match=diagnostic):
        records(cell, 'click')


def test_flash_scenario_rejects_a_provider_reply_as_its_own_route():
    with pytest.raises(ValueError, match='expected flash-focus click route'):
        records(selector_cell(flash_as_provider=True), 'click')


def test_flash_scenario_requires_real_signed_press_and_release():
    cell = selector_cell()
    row = next(row for row in cell.target if row['label'] == 'flash/after')
    row['observation']['packets'] = row['observation']['packets'][:1]
    row['observation']['lastSequence'] = 1
    with pytest.raises(ValueError, match='press and release'):
        records(cell, 'click')


@pytest.mark.parametrize(('scenario', 'change', 'diagnostic'), [
    ('flash', {'x': 61}, 'differs from the signed packets'),
    ('stealth-provider', {'mode': None}, 'wrong provider click mode'),
])
def test_selector_replay_rejects_a_wrong_reported_point_or_stealth_mode(scenario, change, diagnostic):
    cell = selector_cell()
    ident = next(row['nextRequest'] for row in cell.target if row['label'] == scenario + '/before')
    for frame in cell.frames:
        msg = json.loads(frame['text'])
        if frame['direction'] == 'received' and msg.get('id') == ident:
            msg['result']['structuredContent'].update(change)
            frame['text'] = json.dumps(msg)
            break
    with pytest.raises(ValueError, match=diagnostic):
        records(Cell(cell.origin, cell.frames, cell.target, cell.decoy, cell.processes), 'click')


@pytest.mark.parametrize(
    ('change', 'diagnostic'),
    [('after-reply', 'not exactly one matching notice'),
     ('before-request', 'not exactly one matching notice'),
     ('duplicate', 'not exactly one matching notice'),
     ('wrong-request', 'not exactly one matching notice')],
)
def test_drag_cancel_requires_one_cancellation_between_request_and_reply(change, diagnostic):
    def frame(direction, message):
        return {'direction': direction, 'text': json.dumps({'jsonrpc': '2.0', **message})}

    request = frame('sent', {'id': 9, 'method': 'tools/call', 'params': {'name': 'ui_drag'}})
    notice = frame('sent', {'method': 'notifications/cancelled', 'params': {'requestId': 9}})
    reply = frame('received', {'id': 9, 'error': {'code': 0, 'message': 'unknown'}})
    frames = [request, notice, reply]
    if change == 'after-reply':
        frames = [request, reply, notice]
    elif change == 'before-request':
        frames = [notice, request, reply]
    elif change == 'duplicate':
        frames = [request, notice, notice, reply]
    else:
        frames = [request, frame('sent', {'method': 'notifications/cancelled', 'params': {'requestId': 8}}), reply]
    with pytest.raises(ValueError, match=diagnostic):
        require_cancellation(frames, 9)
    assert require_cancellation([request, notice, reply], 9) is None


@pytest.mark.parametrize(
    ('change', 'diagnostic'),
    [('moved', 'original cursor or foreground'),
     ('foreground', 'original cursor or foreground'),
     ('hovering', 'original cursor or foreground'),
     ('null-cursor', 'original cursor or foreground')],
)
def test_every_refused_hover_keeps_the_original_cursor_and_foreground(change, diagnostic):
    before = {**pointer(1, 11, 1), 'cursor': {'x': 20, 'y': 30}, 'buttonPoint': {'x': 40, 'y': 50},
              'mouseOverTarget': False, 'foregroundHwnd': '11', 'dpi': 96,
              'focus': 'PointerHoverFocus', 'focusChanges': 1}
    after = {**before, 'seq': 2}
    pair = {'request': {'params': {'name': 'ui_hover',
                                   'arguments': {'automation_id': 'PointerNonInvoke', 'root_id': 'Root', 'timeout_ms': 25}}},
            'response': {'result': {'structuredContent': {
                'status': 'BLOCKED', 'reason': 'target is covered', 'pointerMutationState': 'not_started'}}}}
    reply = as_call(pair)
    assert refusal(reply, before, after) == 'refused-without-effect'
    if change == 'moved':
        after['cursor'] = {'x': 40, 'y': 50}
    elif change == 'foreground':
        after['foregroundHwnd'] = '12'
    elif change == 'hovering':
        after['mouseOverTarget'] = True
    else:
        after['cursor'] = None
    with pytest.raises(ValueError, match=diagnostic):
        refusal(reply, before, after)


def test_stale_cache_refresh_requires_a_certain_refusal_and_no_delivery():
    args = {'automation_id': 'PointerTarget'}
    request = {'params': {'name': 'ui_right_click', 'arguments': args}}
    accepted = 'The cached control changed. Refresh the window tree before retrying.'
    before, after = pointer(1, 11, 1), pointer(1, 11, 2)

    def reply(message):
        return as_call({'request': request, 'response': {'result': {'structuredContent': {'error': message}}}})

    assert stale_cache_refusal(reply(accepted), before, after) == 'refused-without-effect'
    with pytest.raises(ValueError, match='stale-cache refusal'):
        stale_cache_refusal(reply('The click outcome could not be confirmed; do not automatically retry.'), before, after)
    with pytest.raises(ValueError, match='unexpected button input'):
        stale_cache_refusal(reply(accepted), before, {**after, 'buttonClicks': 1})


@pytest.mark.parametrize(
    ('change', 'diagnostic'),
    [('moved', 'did not move onto'), ('no-button-point', 'missed original control point'),
     ('foreign-signature', 'foreign signed move'), ('wrong-dpi', 'wrong screen point')],
)
def test_released_hover_replay_requires_the_archived_endpoint_evidence(change, diagnostic):
    from .native_pointer_qualification_replay import hover_move

    before = {**pointer(1, 11, 2), 'dpi': 96, 'cursor': {'x': 570, 'y': 341},
              'buttonPoint': {'x': 480, 'y': 341}, 'clientOrigin': {'x': 228, 'y': 251},
              'mouseOverTarget': False, 'foregroundHwnd': '11', 'focus': 'PointerHoverFocus',
              'focusChanges': 3}
    packet = {'seq': 1, 'kind': 'move', 'mapped': True, 'clientX': 252, 'clientY': 90,
              'screenX': 480, 'screenY': 341, 'dpi': 96, 'left': False, 'right': False,
              'signature': 0, 'control': False}
    after = {**before, 'seq': 3, 'lastSequence': 1, 'packets': [packet],
             'cursor': {'x': 480, 'y': 341}, 'mouseOverTarget': True}
    body = {
        'status': 'PASS', 'pointerMutationState': 'moved', 'targetRootHwnd': 11, 'targetProcessId': 1,
        'click': False, 'timeoutMs': 4000, 'requestedPoint': {'x': 480, 'y': 341},
        'actualPointer': {'x': 480, 'y': 341},
    }
    pair = {'request': {'params': {'name': 'ui_hover',
                                   'arguments': {'xpath': '//Button', 'root_id': 'Root', 'timeout_ms': 4000}}},
            'response': {'result': {'structuredContent': body}}}
    reply = as_call(pair)
    assert hover_move(reply, before, after, reference=True) == 'released-observed-hover-without-click'
    with pytest.raises(ValueError, match='exactly one signed move'):
        hover_move(reply, before, after)
    if change == 'moved':
        before['cursor'] = {'x': 480, 'y': 341}
    elif change == 'no-button-point':
        before['buttonPoint'] = {'x': 500, 'y': 341}
    elif change == 'foreign-signature':
        packet['signature'] = 0x4E434458
    else:
        packet['dpi'] = 144
    with pytest.raises(ValueError, match=diagnostic):
        hover_move(reply, before, after, reference=True)


@pytest.mark.parametrize(
    ('phase', 'elapsed', 'required'), [('move_pointer', 3, 50), ('resolve_target', 33, 0)],
)
def test_hover_deadline_requires_original_budget_and_stationary_receiver(phase, elapsed, required):
    before = {
        **pointer(1, 11, 1), 'cursor': {'x': 20, 'y': 30}, 'buttonPoint': {'x': 40, 'y': 50},
        'mouseOverTarget': False, 'foregroundHwnd': '11',
        'focus': 'PointerHoverFocus', 'focusChanges': 1,
    }
    after = {**before, 'seq': 2}
    reason = ('hover deadline cannot accommodate required pre-mutation work' if required else
              'hover deadline exceeded')
    body = {
        'status': 'BLOCKED', 'reason': reason, 'pointerMutationState': 'not_started',
        'phase': phase, 'timeoutMs': 25, 'requested': {'timeoutMs': 25}, 'elapsedMs': elapsed,
        'requiredRemainingMs': required, 'remainingMs': max(0, 25 - elapsed),
    }
    args = {'automation_id': 'PointerTarget', 'root_id': 'DiscoveryMainWindow', 'timeout_ms': 25}
    pair = {'request': {'params': {'name': 'ui_hover', 'arguments': args}},
            'response': {'result': {'structuredContent': body}}}

    assert hover_deadline(as_call(pair), before, after) == 'refused-without-effect'
    with pytest.raises(ValueError, match='changed the actual pointer'):
        hover_deadline(as_call(pair), before, {**after, 'cursor': before['buttonPoint']})
    packet = {'seq': 1, 'kind': 'move', 'signature': SIGNATURE,
              'screenX': 20, 'screenY': 30, 'left': False, 'right': False}
    with pytest.raises(ValueError, match='receiver saw input'):
        hover_deadline(as_call(pair), before, {**after, 'lastSequence': 1, 'packets': [packet]})
    args['timeout_ms'] = 5000
    with pytest.raises(ValueError, match='pre-mutation deadline refusal'):
        hover_deadline(as_call(pair), before, after)
