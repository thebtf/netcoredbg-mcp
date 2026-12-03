"""Observe control focus at the receiver, not just the return value of SetFocus."""
import json

from .native_window_discovery_consumer import call, require, require_fresh_pair, witness_log
from .native_window_focus_consumer import (CONTROL_A, CONTROL_A2, CONTROL_B, FOCUS_A, NAME_A,
                                          MAIN_ROOT_ID, focus_facts)
from .native_window_state_consumer import sample_raw, snapshot


def focus_transition(before, raw, expected, before_window):
    now = snapshot(raw)
    require(now == before_window, 'focus changed an owned window identity, bounds, or show state')
    focus = focus_facts(raw)
    require(raw['focus']['keyboard'] == expected and expected != before, 'the requested control did not receive keyboard focus')
    held = [key for w in focus['windows'].values() for key, data in w['controls'].items() if data['hasKeyboardFocus']]
    require(held == [expected], 'the focused control and per-control keyboard evidence disagree')
    return raw['focus']['keyboard']


def verify_executions(frames, diagnostics, root_handle, fixture_pid, profile):
    requests, responses = {}, {}
    for frame in frames:
        message = json.loads(frame['text'])
        if frame['direction'] == 'sent' and message.get('method') == 'tools/call' and message['params']['name'] == 'ui_set_focus':
            requests[message['id']] = message
        if frame['direction'] == 'received' and message.get('id') in requests:
            responses[message['id']] = message
    require(requests and requests.keys() == responses.keys(), 'incomplete focus exchanges')
    successes = set()
    for ident, response in responses.items():
        result = response['result']
        body = json.loads(result['content'][0]['text'])
        if body.get('data', {}).get('focused') is True:
            arguments = requests[ident]['params']['arguments']
            expected = 'pywinauto' if profile == 'fallback' else 'UIA.Focus' if any(arguments.values()) else 'Window.Focus'
            require(body['data']['method'] == expected, 'incorrect public method identifier')
            successes.add(str(ident))
    receipts = [json.loads(line.removeprefix('NATIVE_CONTROL_FOCUS ')) for line in diagnostics.splitlines() if line.startswith('NATIVE_CONTROL_FOCUS ')]
    require(successes and len(receipts) == len(successes) and {str(r['requestId']) for r in receipts} == successes,
            'native executor evidence does not match the successful focus calls')
    require(len({r['correlationId'] for r in receipts}) == len(receipts), 'reused focus exchange')
    for r in receipts:
        require(r['executor'] == 'IUIAutomationElement.SetFocus' and r['window']['hwnd'] == root_handle and
                0 < r['helperPid'] != fixture_pid and r['elementRuntimeId'] and r['window']['runtimeId'], 'wrong native executor or fixture window')
    return receipts

async def observe(wire, recorder, oracle, decoy, before, profile):
    await oracle.moved(FOCUS_A, next_request=wire.next_id)
    seed = await sample_raw(oracle, wire.next_id)
    require(snapshot(seed) == before and seed['focus']['keyboard'] == CONTROL_A, 'initial fixture focus is not on control A')
    current = CONTROL_A
    cases = [('tool:ui_set_focus', {'automation_id':CONTROL_A2}, CONTROL_A2),
                                ('focus-by-name', {'name':NAME_A}, CONTROL_A),
                                ('focus-inside-root', {'root_id':MAIN_ROOT_ID, 'automation_id':CONTROL_A2, 'control_type':'Edit'}, CONTROL_A2)]
    for key, args, expected in cases:
        reply = await call(wire, 'ui_set_focus', args)
        raw = await sample_raw(oracle, wire.next_id)
        require(reply.error is None and reply.body.get('focused') is True, f'{key}: {reply.envelope}')
        current = focus_transition(current, raw, expected, before)
        readback = await call(wire, 'ui_get_focused_element', {})
        require(readback.error is None and readback.body.get('automationId') == expected, 'subsequent focused-element read did not identify the fixture receiver')
        recorder.record(key, 'requested the control once and confirmed its independent keyboard-focus event/state',
                        {'reply': reply.envelope, 'keyboard': current, 'publicRead': readback.body.get('automationId')}, [reply, readback])
    if recorder.side == 'candidate':
        other = CONTROL_A if current == CONTROL_A2 else CONTROL_A2
        for field, value in [('root_id', 'ScopedFocusRootB'), ('control_type', 'Button'), ('name', 'No such edit name'), ('xpath', '//Button')]:
            denied = await call(wire, 'ui_set_focus', {'automation_id': other, field: value})
            raw = await sample_raw(oracle, wire.next_id)
            require(denied.error and snapshot(raw) == before and raw['focus']['keyboard'] == current,
                    f'the native focus route discarded the mismatched {field} constraint')
            witness_log(oracle.directory, 'native-focus-refused-' + field, raw, next_request=wire.next_id)
    guard = await decoy.bracket()
    # B is a sibling of the selected window. Its control is outside this action, even though the same process owns it.
    miss = await call(wire, 'ui_set_focus', {'automation_id': CONTROL_B})
    raw = await sample_raw(oracle, wire.next_id)
    require(miss.error and snapshot(raw) == before and raw['focus']['keyboard'] == current, 'a miss changed the selected control or either window')
    end = await decoy.bracket()
    require_fresh_pair(guard, end, before)
    witness_log(decoy.directory, 'before-focus-miss', guard[1]); witness_log(decoy.directory, 'after-focus-miss', end[1])
    recorder.record('missing-control', 'recorded the untouched keyboard target and the full refusal',
                    {'reply': miss.envelope, 'keyboard': current}, [miss])
    untitled = await call(wire, 'ui_set_focus', {})
    raw = await sample_raw(oracle, wire.next_id)
    require(snapshot(raw) == before, 'window-only focus changed window identity or geometry')
    if profile == 'primary':
        require(untitled.error is None and untitled.body == {'focused': True, 'method': 'Window.Focus'} and
                raw['focus']['foregroundRole'] == raw['focus']['keyboardWindowRole'] == 'A', 'whole-window focus was not independently confirmed')
    else:
        require(untitled.error == 'At least one search criterion must be provided' and raw['focus']['keyboard'] == current,
                'an empty fallback selector changed focus or claimed success')
    recorder.record('no-selector', 'window focus is distinct from an exact-control result', untitled.envelope, [untitled])
    return recorder
