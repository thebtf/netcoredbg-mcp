import json
from types import SimpleNamespace

import pytest

from .native_foreground_consumer import classify, compare_foreground, native_receipt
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
    return classify(report, PID, HANDLES, pre, {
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
    assert result['candidate']['naturalRefusalObserved'] is True
    assert evidence(17, 17, True)['outcome'] == 'already-foreground'


@pytest.mark.parametrize('target,front,api,witness', [(17, 17, True, 17), (23, 23, None, 23), (23, 23, True, 17)])
def test_comparison_refuses_a_different_target_missing_api_result_or_stale_witness(target, front, api, witness):
    with pytest.raises(ObservationError):
        pair(evidence(23, 23, True), evidence(target, front, api, witness=witness))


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
