import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

from . import native_monitor_lifetime as life


def trace():
    out = {'side': 'candidate', 'steps': [], 'wires': {k: [] for k in ('A','A2','B')}, 'peers': {}, 'fixtures': {}}
    active = {'A': 'A', 'B': 'B'}
    ids = {'A': 0, 'B': 0}
    tick = 0

    def send(owner, label, name, args, data):
        nonlocal tick
        tick += 1
        ids[owner] += 1
        rid = ids[owner]
        req = {'jsonrpc':'2.0', 'id':rid, 'method':'tools/call', 'params':{'name':name, 'arguments':args}}
        res = {'jsonrpc':'2.0', 'id':rid, 'result':{'content':[{'type':'text','text':json.dumps({'data':data})}], 'isError':False}}
        out['wires'][active[owner]].extend([{'direction':'sent','text':json.dumps(req)},
                                           {'direction':'received','text':json.dumps(res),'lifetimeNs':tick}])
        out['steps'].append({'owner':owner,'label':label,'id':rid})

    def launch(owner, phase, pid):
        birth = 100 + pid
        ticks = str(621355968000000000 + birth * 10_000_000)
        state = {life.MUTABLE: True}
        out['fixtures'][phase] = {'pid':pid, 'started':ticks, 'initial':state,
            'sample':{'pid':pid,'processStartTicks':ticks,'seq':1,'snapshotControls':state}}
        out['peers'][owner]['inventory'].append({'pid':pid,'birth':birth,'image':'fixture.exe'})
        send(owner,phase+'-launch','start_debug',{}, {'success':True})
        send(owner,phase+'-state','get_debug_state',{}, {'debuggeePid':pid})

    def names(owner,phase,monitor,snapshot):
        send(owner,phase+'-monitor','ui_monitor_start',life.start_args(monitor),
             {'status':'PASS','monitor_id':monitor,'baseline_count':1,'next_cursor':0})
        send(owner,phase+'-snapshot','ui_snapshot',life.snap_args(snapshot),{'status':'PASS','snapshot':snapshot,
             'elements':[{'element_id':life.MUTABLE,'enabled':True}]})

    def misses(owner, prefix, monitor,snapshot,mons,snaps):
        send(owner,prefix+'-monitor','ui_monitor_events',{'monitor_id':monitor},{'status':'FAIL','reason':'event buffer not found',
             'monitor_id':monitor,'available_buffers':mons})
        send(owner,prefix+'-snapshot','ui_diff',life.diff_args(snapshot),{'status':'FAIL','reason':'snapshot not found','available_snapshots':snaps})

    def change(owner,phase,monitor):
        f = out['fixtures'][phase]
        f['changed'] = {life.MUTABLE:False}
        f['change'] = {**f['sample'],'seq':2,'snapshotControls':f['changed']}
        page = {'status':'PASS','monitor_id':monitor,'next_cursor':1,'events':[{'kind':'changed','element_id':life.MUTABLE,
                'sequence':1,'changes':{'enabled':{'before':True,'after':False}}}]}
        send(owner,phase+'-change','ui_monitor_poll',{'monitor_id':monitor,'after_cursor':0},page)
        return page

    for n, owner in enumerate(('A','B'),100):
        out['peers'][owner] = {'pid':n,'exit_code':0,'forced':False,'remaining_observed_processes':0,'inventory':[]}
        out['wires'][owner].extend([{'direction':'sent','text':json.dumps({'id':0,'method':'initialize'})},
             {'direction':'received','text':json.dumps({'id':0,'result':{'protocolVersion':life.PROTOCOL}})},
             {'direction':'sent','text':json.dumps({'method':'notifications/initialized'})}])
    a,b,sa,sb = life.MONITOR_A,life.MONITOR_B,life.SNAP_A,life.SNAP_B
    launch('A','A1',301)
    names('A','A1',a,sa)
    send('A','A1-stop','stop_debug',{}, {'success':True})
    active['A'] = 'A2'
    launch('A','A2',302)
    misses('A','retired',a,sa,[],[])
    names('A','A2',a,sa)
    launch('B','B1',303)
    names('B','B1',b,sb)
    page = change('B','B1',b)
    misses('A','only-in-b',b,sb,[a],[sa])
    misses('B','only-in-a',a,sa,[b],[sb])
    send('A','A-unchanged','ui_monitor_poll',{'monitor_id':a},{'status':'PASS','monitor_id':a,'events':[],'next_cursor':0})
    send('B','B-before-eof','ui_monitor_events',{'monitor_id':b},page)
    out['peers']['B']['closedNs'] = tick
    out['steps'].append({'owner':'B','label':'B-eof'})
    change('A','A2',a)
    send('A','wait','ui_monitor_wait', {'monitor_id': a, 'after_cursor': 1,
         'timeout_ms': 60_000, 'poll_interval_ms': 30_000}, {})
    wait_step = out['steps'].pop()
    wait_reply = out['wires']['A2'].pop()
    message = json.loads(wait_reply['text'])
    assert message['id'] == wait_step['id']
    message['result']['content'][0]['text'] = json.dumps({'error': 'The selected window is no longer observable.'})
    wait_reply['text'] = json.dumps(message)
    send('A','sample','ui_query', {'automation_id': life.MUTABLE, 'fields': ['enabled']},
         {'elements': [{'element_id': life.MUTABLE, 'enabled': False}]})
    out['steps'].pop()
    send('A','A2-stop','stop_debug',{}, {'success':True})
    wait_reply['lifetimeNs'] = tick
    out['wires']['A2'].insert(-1, wait_reply)
    return out


@pytest.mark.asyncio
@pytest.mark.parametrize('wait_first', (True, False))
async def test_retirement_keeps_two_pending_outcomes_bound_to_their_requests(wait_first):
    wait_args = {'monitor_id': life.MONITOR_A, 'after_cursor': 1, 'timeout_ms': 60_000}
    wait_params = {'name': 'ui_monitor_wait', 'arguments': wait_args}
    def message(identity, envelope):
        return {'jsonrpc': '2.0', 'id': identity, 'result': {'structuredContent': envelope}}
    wait_error = 'The selected window is no longer observable.'
    retired = message(104, {'error': wait_error})
    stopped = message(106, {'data': {'success': True}})
    messages = iter((retired, stopped) if wait_first else (stopped, retired))
    frames = []
    async def receive():
        reply = next(messages)
        frames.append({'direction': 'received', 'text': json.dumps(reply)})
        return reply
    wire = SimpleNamespace(receive=receive, frames=frames)
    waiting, stopping = await life.retirement_replies(wire, 104, 106, wait_params)
    assert waiting.error == wait_error and stopping.body['success'] is True
    assert [json.loads(frame['text'])['id'] for frame in frames] == ([104, 106] if wait_first else [106, 104])


def test_two_live_registrations_and_a_reopened_session_are_distinct():
    result = life.verify(trace())
    assert result['retiredMonitor'] == life.MONITOR_A and result['cleanLiveEof'] == 'B'
    assert result['refusals']['only-in-a-monitor']['available_buffers'] == [life.MONITOR_B]


@pytest.mark.parametrize('damage', ('replaced-host','wrong-birth','early-eof','leak','different-owner','missing-source','no-independent-change'))
def test_lifetime_proof_rejects_substituted_boundaries(damage):
    claim = trace()
    if damage == 'replaced-host':
        claim['wires']['A2'].insert(0,deepcopy(claim['wires']['A'][0]))
    elif damage == 'wrong-birth':
        claim['peers']['A']['inventory'][-1]['birth'] += 10
    elif damage == 'early-eof':
        claim['peers']['B']['closedNs'] = 1
    elif damage == 'leak':
        claim['peers']['B']['remaining_observed_processes'] = 1
    elif damage == 'different-owner':
        next(s for s in claim['steps'] if s['label']=='only-in-b-monitor')['owner'] = 'B'
    elif damage == 'missing-source':
        claim['wires']['A'] = [f for f in claim['wires']['A'] if json.loads(f['text']).get('id') != 3]
    else:
        claim['fixtures']['B1']['change']['snapshotControls'] = {life.MUTABLE:True}
    with pytest.raises(ValueError):
        life.verify(claim)
