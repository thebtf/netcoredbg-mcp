import json

import pytest

from .native_control_focus_consumer import focus_transition, observed_control, verify_executions
from .native_window_discovery_consumer import ObservationError
from .native_window_focus_consumer import CONTROL_A, CONTROL_A2
from .native_window_state_consumer import TITLES, snapshot
from .test_native_window_focus_consumer import observation


def raw(key):
    data = observation(key)
    for window in data['focus']['windows']:
        window.update(title=TITLES[window['role']], visualState='Normal', stateChanges=0)
    return data


def test_focus_requires_independent_target_change_in_the_same_windows():
    old = snapshot(raw('A'))
    assert focus_transition(CONTROL_A, raw('A2'), CONTROL_A2, old) == CONTROL_A2
    for bad in (raw('A'), raw('B')):
        with pytest.raises(ObservationError): focus_transition(CONTROL_A, bad, CONTROL_A2, old)
    replaced = raw('A2'); replaced['focus']['windows'][1]['handle'] = '78'
    with pytest.raises(ObservationError): focus_transition(CONTROL_A, replaced, CONTROL_A2, old)


def test_repeated_focus_on_the_same_control_proves_state_but_not_a_transition():
    state = raw('B'); before = snapshot(state)
    current = state['focus']['keyboard']
    assert observed_control(state, current, before) == current
    with pytest.raises(ObservationError): focus_transition(current, state, current, before)


def test_historical_fallback_label_is_not_native_executor_evidence():
    msg = {'id': 5, 'method': 'tools/call', 'params': {'name': 'ui_set_focus', 'arguments': {'name':'A'}}}
    body = {'data': {'focused':True, 'method':'pywinauto'}}
    frames = [{'direction':'sent','text':json.dumps(msg)}, {'direction':'received','text':json.dumps({'id':5,'result':{'content':[{'text':json.dumps(body)}]}})}]
    item = {'requestId':'5','correlationId':'one','window':{'hwnd':'42','runtimeId':[1,2]},'helperPid':199,'elementRuntimeId':[1,9],'executor':'IUIAutomationElement.SetFocus'}
    def check(records):
        return verify_executions(frames, '\n'.join('NATIVE_CONTROL_FOCUS ' + json.dumps(r) for r in records),
                                 [{'label':'confirmed-focus:5','observation':{'pid':170,'focus':{'keyboardWindowRole':'B','keyboard':'unique-b','windows':[{'role':'B','visible':True,'handle':'42','controls':[{'automationId':'unique-b','value':'A','hasKeyboardFocus':True}]}]}}}],
                                 170, 'fallback')
    assert check([item]) == [item]
    for records in ([], [item, item], [{**item,'requestId':'8'}], [{**item, 'executor':'pywinauto'}], [{**item,'window':{'hwnd':'43','runtimeId':[1,2]}}]):
        with pytest.raises(ObservationError): check(records)
