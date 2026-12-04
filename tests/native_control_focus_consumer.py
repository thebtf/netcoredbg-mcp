"""Observe control focus at the receiver, not just the return value of SetFocus."""
import json

from .native_window_discovery_consumer import call, require, require_fresh_pair, witness_log
from .native_window_focus_consumer import (CONTROL_A, CONTROL_A2, CONTROL_B, FOCUS_A, NAME_A,
                                          MAIN_ROOT_ID, SECOND_ROOT_ID, focus_facts)
from .native_window_state_consumer import sample_raw, snapshot


def observed_control(raw, expected, before_window):
    require(snapshot(raw) == before_window, 'focus changed an owned window identity, bounds, or show state')
    focus = focus_facts(raw)
    require(raw['focus']['keyboard'] == expected, 'the requested control did not receive keyboard focus')
    held = [key for w in focus['windows'].values() for key, data in w['controls'].items() if data['hasKeyboardFocus']]
    require(held == [expected], 'the focused control and per-control keyboard evidence disagree')
    return raw['focus']['keyboard']


def focus_transition(before, raw, expected, before_window):
    require(expected != before, 'an already-focused control is not a transition')
    return observed_control(raw, expected, before_window)


def verify_executions(frames, diagnostics, witnesses, fixture_pid, profile):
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
    roots = {}
    for sample in witnesses:
        if not sample['label'].startswith('confirmed-focus:'): continue
        ident = sample['label'].split(':', 1)[1]
        raw = sample['observation']
        role = raw['focus']['keyboardWindowRole']
        window = next(w for w in raw['focus']['windows'] if w['role'] == role)
        require(ident not in roots and raw['pid'] == fixture_pid and window['visible'] is True, 'conflicting focus receiver')
        req = requests[int(ident)]['params']['arguments']
        if any(req.values()):
            control_id = raw['focus']['keyboard']
            held = [c for w in raw['focus']['windows'] for c in w['controls'] if c['hasKeyboardFocus']]
            require(len(held) == 1 and held[0]['automationId'] == control_id and held[0] in window['controls'], 'receipt does not identify the receiving control')
            actual = held[0]
            require(not req.get('automation_id') or req['automation_id'] == control_id, 'wrong focused AutomationId')
            require(not req.get('name') or req['name'] == actual['value' if profile == 'fallback' else 'name'], 'wrong focused name')
            require(not req.get('control_type') or req['control_type'] == actual['controlType'], 'wrong focused control type')
            if req.get('root_id') and not any(req.get(k) for k in ('name','automation_id','control_type')):
                require(req['root_id'] == control_id, 'wrong focused root-only control')
        roots[ident] = window['handle']
    require(roots.keys() == successes, 'missing or unexpected independent focus receiver')
    require(len({r['correlationId'] for r in receipts}) == len(receipts), 'reused focus exchange')
    for r in receipts:
        require(r['executor'] == 'IUIAutomationElement.SetFocus' and r['window']['hwnd'] == roots[str(r['requestId'])] and
                0 < r['helperPid'] != fixture_pid and r['elementRuntimeId'] and r['window']['runtimeId'], 'wrong native executor or fixture window')
    for marker in (s for s in witnesses if s['label'] == 'before-realized-background-focus'):
        matching = [r for r in receipts if str(r['requestId']) == str(marker['nextRequest'])]
        require(len(matching) == 1 and matching[0].get('windowPreparationApproved') is False,
                'the already-realized control did not use ordinary focus dispatch')
    return receipts

async def observe_optional(wire, recorder, oracle, decoy, before):
    # Send identical inputs in identical order to both installations. Foreground keyboard focus does not select the fallback's search root.
    cases = [
        ('tool:ui_set_focus', 'id', {'automation_id':CONTROL_A2}, CONTROL_A2),
        ('optional-id-b', 'id', {'automation_id':CONTROL_B, 'xpath':f"//*[@AutomationId='{CONTROL_B}']"}, CONTROL_B),
        ('optional-name-a', 'name', {'name':NAME_A}, CONTROL_A),
        ('optional-name-b', 'name', {'name':'Focus control B'}, CONTROL_B),
        ('optional-text-title-b', 'name', {'name':'focus control B value'}, CONTROL_B),
        ('optional-scoped-a', 'scoped', {'root_id':MAIN_ROOT_ID, 'automation_id':CONTROL_A2, 'control_type':'Edit'}, CONTROL_A2),
        ('optional-scoped-b', 'scoped', {'root_id':SECOND_ROOT_ID, 'automation_id':CONTROL_B, 'control_type':'Edit'}, CONTROL_B),
        ('optional-root-only-a', 'root-only', {'root_id':CONTROL_A}, CONTROL_A),
        ('optional-root-only-b', 'root-only', {'root_id':CONTROL_B}, CONTROL_B),
    ]
    current = CONTROL_A
    successful = set()
    transitions = 0
    guard = await decoy.bracket()
    for key, mode, args, expected in cases:
        reply = await call(wire, 'ui_set_focus', args)
        raw = await sample_raw(oracle, wire.next_id)
        require(snapshot(raw) == before, 'control focus changed a fixture window')
        held = raw['focus']['keyboard']
        calls = [reply]
        if reply.error is None:
            require(reply.body == {'focused': True, 'method':'pywinauto'} and held == expected,
                    f'{key}: a success did not identify the requested receiver: {reply.envelope}, {held}')
            observed_control(raw, expected, before)
            witness_log(oracle.directory, f'confirmed-focus:{reply.request["id"]}', raw)
            readback = await call(wire, 'ui_get_focused_element', {})
            require(readback.error is None and readback.body.get('automationId') == held, 'public fallback readback missed the receiver')
            calls.append(readback)
            transitions += int(current != held)
            successful.add(mode)
        else:
            require(held == current, f'{key}: a refused selector still moved keyboard focus')
        recorder.record(key, 'fixed two-window selector: full public result and independently sampled receiver',
                        {'reply':reply.envelope, 'beforeControl':current, 'afterControl':held}, calls)
        current = held
        if key == 'tool:ui_set_focus':
            # After the exact original request, record what a separate read actually exposes, not what its setter must have searched.
            tree = await call(wire, 'ui_get_window_tree', {'max_depth':6, 'max_children':24})
            def ids(node):
                if not isinstance(node, dict): return set()
                seen = {node.get('automationId')}
                for child in node.get('children') or []: seen.update(ids(child))
                return seen
            visible = ids(tree.body)
            recorder.record('subsequent-root-read', 'separate discovery result; not a setter-side HWND observation',
                            {'error':tree.error, 'root':tree.body.get('automationId'),
                             'A2':CONTROL_A2 in visible, 'B':CONTROL_B in visible}, [tree])
    empty = await call(wire, 'ui_set_focus', {})
    raw = await sample_raw(oracle, wire.next_id)
    require(empty.error == 'At least one search criterion must be provided' and snapshot(raw) == before and
            raw['focus']['keyboard'] == current, 'empty fallback selector changed focus or reported success')
    recorder.record('no-selector', 'empty selector left the previous receiver unchanged', empty.envelope, [empty])
    # The wheel does not pass XPath into its pywinauto lookup. Do not use its primary's implicit whole-window focus to simulate an XPath lookup.
    xpath = await call(wire, 'ui_set_focus', {'xpath': "//*[@AutomationId='FocusControlB']"})
    raw = await sample_raw(oracle, wire.next_id)
    require(xpath.error == empty.error and snapshot(raw) == before and raw['focus']['keyboard'] == current,
            'a bridge-less XPath-only request changed focus or claimed a selection')
    recorder.record('tool:ui_set_focus/xpath', 'XPath alone selected no control on the released optional backend', xpath.envelope, [xpath])
    if recorder.side == 'candidate':
        target = CONTROL_B if current == CONTROL_B else CONTROL_A2
        wrong_root = MAIN_ROOT_ID if target == CONTROL_B else SECOND_ROOT_ID
        for field,val in [('root_id',wrong_root), ('control_type','Button'), ('name','absent edit name'), ('xpath','//Button')]:
            denial = await call(wire, 'ui_set_focus', {'automation_id':target, field:val})
            raw = await sample_raw(oracle, wire.next_id)
            require(denial.error and snapshot(raw) == before and raw['focus']['keyboard'] == current, f'discarded constraint {field}')
            witness_log(oracle.directory, 'native-focus-refused-' + field, raw, next_request=wire.next_id)
    end = await decoy.bracket()
    require_fresh_pair(guard, end, before)
    witness_log(decoy.directory, 'before-control-focus', guard[1]); witness_log(decoy.directory, 'after-control-focus', end[1])
    id_b = recorder.rows['optional-id-b']['facts']
    require(id_b['beforeControl'] != CONTROL_B and id_b['afterControl'] == CONTROL_B, 'B-by-ID did not move focus')
    require(successful == {'id','name','scoped','root-only'} and transitions > 0,
            f'no complete positive fallback evidence: supported selector modes {sorted(successful)}, real transitions {transitions}')
    return recorder


async def observe(wire, recorder, oracle, decoy, before, profile):
    await oracle.moved(FOCUS_A, next_request=wire.next_id)
    seed = await sample_raw(oracle, wire.next_id)
    require(snapshot(seed) == before and seed['focus']['keyboard'] == CONTROL_A, 'initial fixture focus is not on control A')
    if profile == 'fallback':
        return await observe_optional(wire, recorder, oracle, decoy, before)
    current = CONTROL_A
    cases = [('tool:ui_set_focus', {'root_id':'DiscoveryMainWindow', 'automation_id':CONTROL_A2, 'xpath':f"//*[@AutomationId='{CONTROL_A2}']"}, CONTROL_A2),
                                ('focus-by-name', {'name':NAME_A}, CONTROL_A),
                                ('focus-inside-root', {'root_id':MAIN_ROOT_ID, 'automation_id':CONTROL_A2, 'control_type':'Edit'}, CONTROL_A2)]
    for key, args, expected in cases:
        reply = await call(wire, 'ui_set_focus', args)
        raw = await sample_raw(oracle, wire.next_id)
        require(reply.error is None and reply.body.get('focused') is True, f'{key}: {reply.envelope}')
        current = focus_transition(current, raw, expected, before)
        witness_log(oracle.directory, f'confirmed-focus:{reply.request["id"]}', raw)
        readback = await call(wire, 'ui_get_focused_element', {})
        require(readback.error is None and readback.body.get('automationId') == expected, 'subsequent focused-element read did not identify the fixture receiver')
        recorder.record(key, 'requested the control once and confirmed its independent keyboard-focus event/state',
                        {'reply': reply.envelope, 'keyboard': current, 'publicRead': readback.body.get('automationId')}, [reply, readback])
    if profile == 'primary':
        from .native_window_state_consumer import TITLES, transition
        minimize = await call(wire, 'ui_minimize_window', {'window_title': TITLES['A']})
        minimized = snapshot(await sample_raw(oracle, wire.next_id))
        require(minimize.error is None, 'fixture did not minimize the selected window')
        transition(before, minimized, 'A', 'Minimized')
        restored = await call(wire, 'ui_set_focus', {'automation_id': CONTROL_A})
        raw = await sample_raw(oracle, wire.next_id)
        normal = snapshot(raw)
        transition(minimized, normal, 'A', 'Normal')
        require(restored.error is None and restored.body.get('focused') is True and normal['windows']['A']['rect'] == before['windows']['A']['rect'],
                'control focus did not restore the original window and report success')
        current = observed_control(raw, CONTROL_A, normal)
        before = normal
        witness_log(oracle.directory, f'confirmed-focus:{restored.request["id"]}', raw)
        recorder.record('minimized-control-focus', 'the selected minimized A restored before focus; B retained its bounds and state',
                        {'reply': restored.envelope, 'keyboard': current, 'state': normal['windows']['A']['state']}, [minimize, restored])
        from .native_window_focus_consumer import FOCUS_B
        await oracle.moved(FOCUS_B, next_request=wire.next_id)
        armed = await sample_raw(oracle, wire.next_id, 'defer-control-a2')
        require(armed['focus']['foregroundRole'] == 'B' and armed['focus']['focusFieldDeferred'] is True and snapshot(armed) == before,
                'A2 must be absent until the owned background window A is activated')
        lazy = await call(wire, 'ui_set_focus', {'automation_id': CONTROL_A2})
        raw = await sample_raw(oracle, wire.next_id)
        require(lazy.error is None and lazy.body.get('focused') is True and raw['focus']['focusFieldDeferred'] is False,
                'A2 did not realize on activation')
        current = focus_transition(CONTROL_B, raw, CONTROL_A2, before)
        witness_log(oracle.directory, f'confirmed-focus:{lazy.request["id"]}', raw)
        recorder.record('realized-control-focus', 'actual window activation realized A2, which received focus once',
                        {'reply': lazy.envelope, 'keyboard': current}, [lazy])
        await oracle.moved(FOCUS_B, next_request=wire.next_id)
        background = await sample_raw(oracle, wire.next_id)
        require(background['focus']['rankedWindowRole'] == background['focus']['foregroundRole'] == 'B' and
                background['focus']['keyboard'] == CONTROL_B and background['focus']['focusFieldDeferred'] is False and snapshot(background) == before,
                'ordinary focus must start with B ranked first and the original A2 already realized')
        witness_log(oracle.directory, 'before-realized-background-focus', background, next_request=wire.next_id)
        ordinary = await call(wire, 'ui_set_focus', {'automation_id': CONTROL_A2})
        raw = await sample_raw(oracle, wire.next_id)
        require(ordinary.error is None and ordinary.body.get('focused') is True and raw['focus']['rankedWindowRole'] == 'A',
                f"the ordinary focus call did not keep A when its rank changed: {ordinary.envelope}")
        current = focus_transition(background['focus']['keyboard'], raw, CONTROL_A2, before)
        witness_log(oracle.directory, f'confirmed-focus:{ordinary.request["id"]}', raw)
        recorder.record('realized-background-focus', 'B ranked first before the call and the original A2 received focus',
                        {'reply': ordinary.envelope, 'keyboard': current}, [ordinary])
        await oracle.moved(FOCUS_A, next_request=wire.next_id)
        clipped = await sample_raw(oracle, wire.next_id, 'clip-control-a2')
        field = clipped['focus']['clipA2']
        require(field['loaded'] is True and field['providerOffscreen'] is True and field['top'] >= field['viewport'] > 0 and
                clipped['focus']['keyboard'] == CONTROL_A and clipped['focus']['foregroundRole'] == 'A' and snapshot(clipped) == before,
                'A2 must exist below the actual scroll viewport before focusing it')
        reveal = await call(wire, 'ui_set_focus', {'automation_id': CONTROL_A2})
        raw = await sample_raw(oracle, wire.next_id)
        require(reveal.error is None and reveal.body.get('focused') is True, f'provider focus of clipped A2 failed: {reveal.envelope}')
        current = focus_transition(clipped['focus']['keyboard'], raw, CONTROL_A2, before)
        witness_log(oracle.directory, f'confirmed-focus:{reveal.request["id"]}', raw)
        recorder.record('clipped-realized-focus', 'the original realized field was below its viewport before obtaining keyboard focus',
                        {'reply': reveal.envelope, 'keyboard': current, 'wasOffscreen': field['providerOffscreen']}, [reveal])
    # Both peers must refuse this absent control. Supplying an empty XPath is not an XPath observation.
    selector = {'automation_id': 'MissingControlOutsideFocusScene', 'xpath': "//*[@AutomationId='MissingControlOutsideFocusScene']"}
    refused = await call(wire, 'ui_set_focus', selector)
    raw = await sample_raw(oracle, wire.next_id)
    require(refused.error and snapshot(raw) == before and raw['focus']['keyboard'] == current, 'unresolvable XPath focus request was not refused without effects')
    recorder.record('missing-control-with-xpath', 'a real XPath and missing ID did not move focus',
                    {'reply': refused.envelope, 'keyboard': current}, [refused])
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
        witness_log(oracle.directory, f'confirmed-focus:{untitled.request["id"]}', raw)
    else:
        require(untitled.error == 'At least one search criterion must be provided' and raw['focus']['keyboard'] == current,
                'an empty fallback selector changed focus or claimed success')
    recorder.record('no-selector', 'window focus is distinct from an exact-control result', untitled.envelope, [untitled])
    return recorder
