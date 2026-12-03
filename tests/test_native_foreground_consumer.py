import json
from types import SimpleNamespace

import pytest

from .native_foreground_consumer import classify, compare_foreground, native_receipt, provider_root
from .native_window_discovery_consumer import ObservationError


HANDLES = {'17': 'A', '23': 'B'}
PID = 42


def evidence(target, front, api, *, pre='A', witness=None):
    matches = target == front
    report = {
        'hwnd': target, 'target': {'hwnd': target, 'expected_pid': PID, 'observed_pid': PID},
        'foreground': {'hwnd': front, 'pid': PID}, 'foreground_matches_target': matches,
        'activation_requested': True, 'activation_attempted': True, 'activation_api_result': api,
        'activated': matches, 'stealth_mode': False,
    }
    sampled = front if witness is None else witness
    start = next(int(h) for h, role in HANDLES.items() if role == pre)
    return classify(report, PID, HANDLES, {'foregroundRole': pre, 'observedForegroundHwnd': start, 'observedForegroundPid': PID}, {
        'foregroundRole': HANDLES[str(sampled)], 'observedForegroundHwnd': sampled, 'observedForegroundPid': PID,
    })


def pair(reference, candidate):
    def record(side, facts):
        return SimpleNamespace(side=side, rows={'tool:ui_bring_to_front': {'facts': facts, 'raw': []}})
    return compare_foreground(record('reference', reference), record('candidate', candidate))


def test_api_return_is_independent_of_witnessed_transition_and_refusal():
    moved = evidence(23, 23, False)
    refused = evidence(23, 17, False)
    result = pair(moved, refused)
    assert result['maintained']['transitionObserved'] is True
    assert result['candidate']['osRefusalObserved'] is True
    assert evidence(17, 17, True)['outcome'] == 'already-foreground'


@pytest.mark.parametrize('target,front,api,witness', [(17, 17, True, 17), (23, 23, None, 23), (23, 23, True, 17)])
def test_comparison_refuses_a_different_target_missing_api_result_or_stale_witness(target, front, api, witness):
    with pytest.raises(ObservationError):
        pair(evidence(23, 23, True), evidence(target, front, api, witness=witness))


def test_real_later_transition_is_not_an_exact_postcondition_match():
    early = evidence(23, 17, True, witness=23)
    late = evidence(23, 23, True)
    result = pair(early, late)['maintained']
    assert result['transitionObserved'] and not result['osRefusalObserved']
    assert result['facts']['earlierSample'] and not result['facts']['corroborated'] and not result['facts']['activated']
    with pytest.raises(ObservationError):
        pair(evidence(23, 17, False, witness=23), late)


def test_tree_root_and_foreground_target_are_separate():
    windows = [{'automationId': 'DiscoveryFocusSecondWindow', 'name': 'Discovery Focus Second'},
               {'automationId': 'DiscoveryMainWindow', 'name': 'Discovery Main'}]
    tree = {'count': 2, 'windows': windows, 'primary': 'Discovery Main'}
    reference = {**evidence(23, 23, True), 'providerRoot': provider_root(tree)}
    with pytest.raises(ObservationError, match='different primary'):
        pair(reference, {**reference, 'providerRoot': provider_root({**tree, 'primary': 'Discovery Focus Second'})})
    with pytest.raises(ObservationError):
        provider_root({**tree, 'windows': [windows[1], windows[1]]})


def test_guarded_refusal_requires_an_actual_os_denial_unchanged_focus_and_release():
    from .native_foreground_consumer import confirmed_guarded_refusal
    from .native_window_state_consumer import snapshot
    from .test_native_control_focus_consumer import raw

    start, end, released = [raw('A') for _ in range(3)]
    before = snapshot(start)
    pid = before['pid']
    a, b = (int(before['windows'][role]['hwnd']) for role in ('A', 'B'))
    for seq, (record, guard) in enumerate(zip((start, end, released), ('locked', 'locked', 'released')), 1):
        record['seq'] = seq
        record['focus'].update(foregroundRole='A', keyboardWindowRole='A', observedForegroundPid=pid, observedForegroundHwnd=a, foregroundGuard=guard)
    report = {'target': {'hwnd': b, 'expected_pid': pid, 'observed_pid': pid}, 'foreground': {'hwnd': a, 'pid': pid},
              'activation_attempted': True, 'activation_api_result': False, 'activated': False, 'foreground_matches_target': False}
    confirmed_guarded_refusal(report, start, end, released, before)
    for changed in ({'activation_api_result': True}, {'activation_attempted': False}, {'activated': True}):
        with pytest.raises(ObservationError):
            confirmed_guarded_refusal({**report, **changed}, start, end, released, before)
    for record, field, value in ((released, 'foregroundGuard', 'expired'), (end, 'keyboard', 'FocusControlB'), (end, 'observedForegroundHwnd', b)):
        old = record['focus'][field]
        record['focus'][field] = value
        with pytest.raises(ObservationError):
            confirmed_guarded_refusal(report, start, end, released, before)
        record['focus'][field] = old


def test_private_receipt_must_name_the_public_request_and_the_same_owned_window():
    request = {'id': 4, 'method': 'tools/call', 'params': {'name': 'ui_bring_to_front', 'arguments': {}}}
    payload = {'hwnd': 23, 'target': {'expected_pid': PID}}
    response = {'id': 4, 'result': {'content': [{'type': 'text', 'text': json.dumps({'data': payload})}]}}
    frames = [{'text': json.dumps(m)} for m in (request, response)]
    receipt = {'requestId': '4', 'executor': 'SetForegroundWindow', 'helperPid': 97, 'dispatchCount': 1,
               'apiResult': False, 'target': {'hwnd': '23', 'processId': PID, 'processIdentity': 'incarnation'},
               'correlationId': 'example'}
    facts = evidence(23, 17, False)
    def check(row):
        return native_receipt(frames, 'NATIVE_FOREGROUND ' + json.dumps(row), facts)
    assert check(receipt) == receipt
    for wrong in ({'requestId': '5'}, {'dispatchCount': 2}, {'apiResult': True}, {'target': {**receipt['target'], 'hwnd': '17'}}):
        with pytest.raises(ObservationError):
            check({**receipt, **wrong})
