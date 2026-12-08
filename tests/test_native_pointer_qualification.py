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


def selector_cell(*, delay_provider=False):
    frames, target, foreign = [], [], []
    positives = ('flash', 'stealth-provider', 'provider', 'exact', 'ordinary-with-secondary',
                 'scoped-compound', 'new-name', 'scoped-xpath')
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

    wire(1, 'start_debug', {'success': True})
    clicks = 0
    cases = (*positives, *refusals)
    for ident, mark in enumerate(cases, 2):
        delivered = mark in positives
        body = {'clicked': True, 'method': 'InvokePattern'} if delivered else {'error': 'refused'}
        wire(ident, 'ui_click', body, {'automation_id': 'PointerTarget'})
        before = {**pointer(1, 11, len(target) + 1), 'cursor': {'x': 20, 'y': 30},
                  'buttonClicks': clicks, 'scrollOffset': 0, 'horizontalOffset': 0}
        target.append(entry(mark, 'before', ident, before))
        delayed = delay_provider and mark == 'provider'
        target.append(entry(mark, 'after', ident + 1, {
            **before, 'seq': before['seq'] + 1,
            'buttonClicks': clicks + int(delivered and not delayed),
        }))
        clicks += int(delivered)
        if delayed or not delivered:
            target.append(entry(mark, 'pending' if delayed else 'settled', ident + 1, {
                **before, 'seq': before['seq'] + 2, 'buttonClicks': clicks,
            }))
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
