from copy import deepcopy

import pytest

from .native_minimized_click_consumer import CORRECTIVE_CASE, TOOL, compare_correction, observe_click, replay
from .native_window_read_pair import candidate_reference_frameworks
from .native_physical_click_consumer import SIGNATURE


def evidence(*, stealth=False, refusal=False):
    point = {'x': 480, 'y': 323}
    owned, foreign = [101, 11], [202, 22]
    base = {'pid': 11, 'processStartTicks': '1234', 'hwnd': '101', 'buttonPoint': point,
            'buttonClicks': 0, 'lastSequence': 0, 'packets': [], 'dropped': 0, 'dpi': 96}
    packets = [dict(seq=i, kind=kind, mapped=True, screenX=480, screenY=323, clientX=15, clientY=30,
                    dpi=96, signature=SIGNATURE, left=i == 1, right=False)
               for i, kind in enumerate(('left-down', 'left-up'), 1)]
    def sample(seq, iconic, hit, foreground, **fields):
        return {'receiver': dict(base, seq=seq, iconic=iconic, windowState='Minimized' if iconic else 'Normal',
                                 foregroundHwnd=str(foreground[0]), **fields),
                'desktop': {'window': owned, 'iconic': iconic, 'hit': hit, 'foreground': foreground,
                            'leftDown': False, 'client': [15, 30] if not iconic else None, 'dpi': 96}}
    target = [sample(1, False, owned, foreign), sample(2, True, [303, 33], foreign),
              sample(3, True, [303, 33], foreign) if refusal else
              sample(3, False, owned, foreign if stealth else owned, **{
                  'lastSequence': 2, 'packets': packets, 'buttonClicks': 1})]
    other = {'pid': 22, 'processStartTicks': '5678', 'handle': '202', 'activationAllowed': True,
             'visible': True, 'rect': {'x': 700, 'y': 220, 'width': 320, 'height': 200},
             'events': {'key': 0, 'mouse': 0, 'invoke': 0}}
    decoy = [dict(deepcopy(other), sampledSeq=i, pointer=dict(base, pid=22, processStartTicks='5678', hwnd='202', seq=i))
             for i in (1, 2)]
    request = {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
               'params': {'name': TOOL, 'arguments': point}}
    body = {'error': 'not dispatched'} if refusal else {'clicked': True, 'position': point}
    response = {'jsonrpc': '2.0', 'id': 5, 'result': {'structuredContent': {'data': body}}}
    return deepcopy((target, decoy, [{'request': request, 'response': response}]))


@pytest.mark.parametrize('side', ['reference', 'candidate'])
@pytest.mark.parametrize('stealth', [False, True])
def test_one_signed_click_restores_the_original_receiver(side, stealth):
    facts = observe_click(*evidence(stealth=stealth), side=side, stealth=stealth)
    assert facts['outcome'] == 'restored-and-clicked'
    assert facts['foregroundAfter'] == ('decoy' if stealth else 'target')


def test_corrective_selector_never_runs_a_second_wheel_or_uses_other_routes():
    correct = ('NCD-031', (TOOL,), ('primary',), ('wpf',), CORRECTIVE_CASE)
    assert candidate_reference_frameworks(*correct, None) == ()
    for bad in (('NCD-032', *correct[1:]), (correct[0], ('ui_click',), *correct[2:]),
                (*correct[:2], ('fallback',), *correct[3:]), (*correct[:3], ('winforms',), CORRECTIVE_CASE)):
        with pytest.raises(ValueError):
            candidate_reference_frameworks(*bad, None)
    with pytest.raises(ValueError):
        candidate_reference_frameworks(*correct, ('wpf',))


def replay_evidence(*, refusal=False):
    fixture, decoy, wire = [], [], {}
    for label, ident in (('stealth', 5), ('ordinary', 9)):
        target, foreign, calls = evidence(stealth=label == 'stealth', refusal=refusal)
        for rows, labels, snapshots in ((fixture, ('normal', 'minimized', 'after'), target),
                                        (decoy, ('before', 'after'), foreign)):
            for name, observation in zip(labels, snapshots, strict=True):
                rows.append({'label': f'{label}/{name}', 'observation': observation,
                             'nextRequest': ident + (name == 'after')})
        pair = calls[0]
        pair['request']['id'] = pair['response']['id'] = ident
        wire[ident] = pair
    return fixture, decoy, wire


def test_correction_replays_both_original_requests_and_rejects_the_original_native_refusals():
    reference = replay(*replay_evidence(), side='reference')
    assert compare_correction(replay(*replay_evidence(), side='candidate'), reference).keys() == reference.keys()
    with pytest.raises(ValueError, match='did not reproduce'):
        compare_correction(replay(*replay_evidence(refusal=True), side='candidate'), reference)
    fixture, decoy, wire = replay_evidence()
    forged = deepcopy(wire[5])
    forged['request']['id'] = forged['response']['id'] = 8
    wire[8] = forged
    with pytest.raises(ValueError, match='extra or missing'):
        replay(fixture, decoy, wire, side='reference')


def test_native_refusal_is_retained_but_cannot_stand_in_for_the_frozen_success():
    original = evidence(refusal=True)
    assert observe_click(*original, side='candidate', stealth=False)['outcome'] == 'refused-without-input'
    with pytest.raises(ValueError, match='frozen click refused'):
        observe_click(*original, side='reference', stealth=False)


@pytest.mark.parametrize(('corrupt', 'reason'), [
    (lambda t, d, c: t[1]['desktop'].update(iconic=False), 'IsIconic'),
    (lambda t, d, c: t[1]['receiver'].update(windowState='Normal'), 'IsIconic'),
    (lambda t, d, c: t[2]['receiver'].update(hwnd='404'), 'lifetime'),
    (lambda t, d, c: t[2]['desktop'].update(window=[404, 11]), 'lifetime'),
    (lambda t, d, c: t[2]['desktop'].update(hit=[202, 22]), 'geometry were not restored'),
    (lambda t, d, c: t[2]['desktop'].update(foreground=[303, 33]), 'wrong foreground disposition'),
    (lambda t, d, c: t[2]['receiver'].update(processStartTicks='6789'), 'lifetime'),
    (lambda t, d, c: t[1]['desktop'].update(foreground=[303, 33]), 'did not own foreground'),
    (lambda t, d, c: t[2]['receiver']['packets'].pop(), 'history'),
    (lambda t, d, c: t[2]['receiver']['packets'].append(dict(t[2]['receiver']['packets'][1], seq=3))
     or t[2]['receiver'].update(lastSequence=3), 'button sequence'),
    (lambda t, d, c: t[2]['receiver']['packets'][1].update(signature=0), 'attribution'),
    (lambda t, d, c: d[1]['events'].update(mouse=1), 'decoy received'),
    (lambda t, d, c: d[1]['pointer'].update(packets=[dict(seq=1, kind='move', signature=SIGNATURE)], lastSequence=1),
     'decoy received a pointer action'),
    (lambda t, d, c: c.clear(), 'exactly one public'),
    (lambda t, d, c: c.append(c[0]), 'exactly one public'),
    (lambda t, d, c: c[0]['request']['params'].update(name='ui_restore_window'), 'exactly one public'),
])
def test_spoofed_or_incomplete_restoration_cannot_pass(corrupt, reason):
    target, decoy, calls = evidence()
    corrupt(target, decoy, calls)
    with pytest.raises(ValueError, match=reason):
        observe_click(target, decoy, calls, side='candidate', stealth=False)
