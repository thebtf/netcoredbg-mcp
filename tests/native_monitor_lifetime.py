"""Exercise retirement and live EOF through two ordinary, independently registered stdio clients."""

import asyncio
import json
import time
from contextlib import asynccontextmanager

import psutil

from .installed_reference_consumer import PROTOCOL
from .native_replacement_probe import RecordingWire
from .native_replacement_verify import require
from .native_snapshot_consumer import MUTABLE, SnapshotOracle, wait_for_phase
from .native_window_discovery_consumer import Call, call, read_observation
from .native_window_discovery_runner import exited_cleanly, installed_entry, managed, private_environment

FIELDS = ['enabled']
MONITOR_A, SNAP_A = 'monitor', 'initial'
MONITOR_B, SNAP_B = 'second-monitor', 'second-snapshot'


def start_args(monitor):
    return {'monitor_id': monitor, 'automation_id': MUTABLE, 'fields': FIELDS}


def snap_args(name):
    return {'snapshot': name, 'automation_id': MUTABLE, 'fields': FIELDS}


def diff_args(name):
    return {'before': name, 'after': name, 'fields': FIELDS}


def require_success(result):
    require(result.error is None and (result.body.get('status') == 'PASS' or result.body.get('success') is True),
            f'{result.name} did not complete: {result.envelope}')


async def retirement_replies(wire, wait_id, stop_id, wait_params):
    pending = {wait_id: wait_params, stop_id: {'name': 'stop_debug', 'arguments': {}}}
    answered = {}
    for _ in range(len(pending)):
        response = await wire.receive()
        identity = response.get('id')
        require(type(identity) is int and identity in pending and 'method' not in response
                and (('result' in response) != ('error' in response)), 'unexpected response during monitor retirement')
        params = pending.pop(identity)
        wire.frames[-1]['lifetimeNs'] = time.monotonic_ns()
        request = {'jsonrpc': '2.0', 'id': identity, 'method': 'tools/call', 'params': params}
        answered[identity] = Call(params['name'], params['arguments'], request, response)
    return answered[wait_id], answered[stop_id]


class Lifetime:
    def __init__(self, side, paths, workspace, output):
        self.side = side
        self.fixture, self.host, self.bridge, self.adapter, self.dotnet = paths
        self.workspace, self.output = workspace, output
        self.trace = {'side': side, 'peers': {}, 'steps': [], 'fixtures': {}, 'wires': {}}

    @asynccontextmanager
    async def registration(self, owner):
        space = self.workspace / owner
        space.mkdir(parents=True)
        env = private_environment(space, self.host, self.adapter, self.bridge if self.side == 'reference' else None, self.dotnet)
        if self.side == 'candidate':
            command, env = installed_entry(self.host, env, self.fixture, self.bridge,
                                           self.output / f'lifetime-{self.side}-{owner}-setup.json')
        else:
            command = [self.host, '--project', self.fixture.parent]
        process = self.trace['peers'][owner] = {}
        with (self.output / f'lifetime-{self.side}-{owner}.stderr').open('xb') as stderr:
            async with managed(command, self.fixture.parent, env, stderr, process) as (proc, seen):
                wire = RecordingWire(proc)
                self.trace['wires'][owner] = wire.frames
                hello = await wire.request('initialize', {'protocolVersion': PROTOCOL,
                    'clientInfo': {'name': 'monitor-lifetime', 'version': '1'}, 'capabilities': {}})
                require(hello.get('protocolVersion') == PROTOCOL, 'wrong lifetime client protocol')
                await wire.send(method='notifications/initialized', params={})
                yield wire, proc, seen
        process['closedNs'] = time.monotonic_ns()

    async def invoke(self, owner, wire, label, name, args):
        reply = await call(wire, name, args)
        frame = wire.frames[-1]
        require(frame['direction'] == 'received' and json.loads(frame['text']) == reply.response,
                'call was not the just-received raw frame')
        frame['lifetimeNs'] = time.monotonic_ns()
        self.trace['steps'].append({'owner': owner, 'label': label, 'id': reply.request['id']})
        return reply

    async def launch(self, owner, wire, proc, seen, phase):
        directory = self.workspace / phase
        directory.mkdir(parents=True)
        oracle = SnapshotOracle(directory)
        args = {'program': str(self.fixture), 'cwd': str(self.fixture.parent), 'pre_build': False,
                'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_SNAPSHOTS': '1'}}
        require_success(await self.invoke(owner, wire, phase + '-launch', 'start_debug', args))
        await wait_for_phase(oracle, 'main', required=('main',))
        fixture, controls = await oracle.observe('snapshot-sample', wire.next_id)
        debug = await self.invoke(owner, wire, phase + '-state', 'get_debug_state', {})
        require(debug.error is None and debug.body.get('debuggeePid') == fixture['pid'], 'debugger did not bind this fixture')
        seen.update(psutil.Process(proc.pid).children(recursive=True))
        require(any(p.pid == fixture['pid'] and p.is_running() for p in seen), 'target not observed in the client process family')
        self.trace['fixtures'][phase] = {'pid': fixture['pid'], 'started': fixture['started'], 'initial': controls,
                                         'sample': read_observation(directory)}
        return oracle

    async def register_names(self, owner, wire, phase, monitor, snapshot):
        started = await self.invoke(owner, wire, phase + '-monitor', 'ui_monitor_start', start_args(monitor))
        captured = await self.invoke(owner, wire, phase + '-snapshot', 'ui_snapshot', snap_args(snapshot))
        require_success(started)
        require_success(captured)
        return started.body['monitor_id'], captured.body['snapshot']

    async def missing_names(self, owner, wire, phase, monitor, snapshot):
        for suffix, name, args in [('monitor', 'ui_monitor_events', {'monitor_id': monitor}),
                                   ('snapshot', 'ui_diff', diff_args(snapshot))]:
            response = await self.invoke(owner, wire, phase + '-' + suffix, name, args)
            require(response.body.get('status') == 'FAIL', f'{phase}: absent local name was accepted')

    async def observe_change(self, owner, wire, phase, oracle, monitor):
        fixture, controls = await oracle.observe('snapshot-change', wire.next_id)
        record = self.trace['fixtures'][phase]
        require((fixture['pid'], fixture['started']) == (record['pid'], record['started']), 'fixture identity changed')
        record['changed'] = controls
        record['change'] = read_observation(oracle.directory)
        result = await self.invoke(owner, wire, phase + '-change', 'ui_monitor_poll', {'monitor_id': monitor, 'after_cursor': 0})
        require_success(result)

    async def first(self, wire, proc, seen):
        await self.launch('A', wire, proc, seen, 'A1')
        a, snap = await self.register_names('A', wire, 'A1', MONITOR_A, SNAP_A)
        require((a, snap) == (MONITOR_A, SNAP_A), 'first registration did not retain the requested names')
        live = await self.invoke('A', wire, 'A1-live', 'ui_monitor_events', {'monitor_id': a})
        require_success(live)
        require_success(await self.invoke('A', wire, 'A1-stop', 'stop_debug', {}))

    async def reopen(self, wire, proc, seen, original, process):
        # The full case already observed A1 and stopped its debuggee. Keep that original
        # capture intact; this suffix is the SAME process, same connection and increasing IDs.
        self.trace['wires']['A'] = wire.frames
        wire.frames = self.trace['wires']['A2'] = []
        self.trace['peers']['A'] = process
        if 'A1' not in self.trace['fixtures']:
            first = read_observation(original)
            self.trace['fixtures']['A1'] = {'pid': first['pid'], 'started': str(first['processStartTicks']),
                                           'initial': first['snapshotControls'], 'sample': first}
        a_oracle = await self.launch('A', wire, proc, seen, 'A2')
        await self.missing_names('A', wire, 'retired', MONITOR_A, SNAP_A)
        a, snap_a = await self.register_names('A', wire, 'A2', MONITOR_A, SNAP_A)
        async with self.registration('B') as (second, other_proc, other_seen):
            b_oracle = await self.launch('B', second, other_proc, other_seen, 'B1')
            b, snap_b = await self.register_names('B', second, 'B1', MONITOR_B, SNAP_B)
            await self.observe_change('B', second, 'B1', b_oracle, b)
            await self.missing_names('A', wire, 'only-in-b', b, snap_b)
            await self.missing_names('B', second, 'only-in-a', a, snap_a)
            require_success(await self.invoke('A', wire, 'A-unchanged', 'ui_monitor_poll', {'monitor_id': a}))
            require_success(await self.invoke('B', second, 'B-before-eof', 'ui_monitor_events', {'monitor_id': b}))
        self.trace['steps'].append({'owner': 'B', 'label': 'B-eof'})
        await self.observe_change('A', wire, 'A2', a_oracle, a)
        pending = None
        params = {'name': 'ui_monitor_wait', 'arguments': {
            'monitor_id': a, 'after_cursor': 1, 'timeout_ms': 60_000, 'poll_interval_ms': 30_000,
        }}
        if self.side == 'candidate':
            pending = await wire.begin('tools/call', params)
            read = await call(wire, 'ui_query', {'automation_id': MUTABLE, 'fields': FIELDS})
            require(read.body.get('elements') == [{'element_id': MUTABLE, 'enabled': False}]
                    and not any(f['direction'] == 'received' and json.loads(f['text']).get('id') == pending
                                for f in wire.frames), 'wait was not pending on the unchanged live window')
        if pending is None:
            require_success(await self.invoke('A', wire, 'A2-stop', 'stop_debug', {}))
            return
        stop_id = await wire.begin('tools/call', {'name': 'stop_debug', 'arguments': {}})
        async with asyncio.timeout(8):
            retired, stopped = await retirement_replies(wire, pending, stop_id, params)
        require_success(stopped)
        require(retired.error == 'The selected window is no longer observable.',
                f'waiting request did not return the scope-retirement error: {retired.response}')
        self.trace['steps'].append({'owner': 'A', 'label': 'A2-stop', 'id': stop_id})

    async def standalone(self):
        async with self.registration('A') as (wire, proc, seen):
            await self.first(wire, proc, seen)
            await self.reopen(wire, proc, seen, self.workspace / 'A1', self.trace['peers']['A'])


def verify(trace):
    """Re-read successful births, real names, history, rejection and EOF from the original registrations."""
    peers, wires = trace['peers'], trace['wires']
    frames = {'A': [*wires['A'], *wires['A2']], 'B': wires['B']}
    require(set(peers) == {'A', 'B'} and peers['A']['pid'] != peers['B']['pid'], 'not two independent registrations')
    indexed, clocks = {}, {}
    for owner, stream in frames.items():
        record = peers[owner]
        require(exited_cleanly(record), f'{owner}: unconfirmed normal EOF/cleanup')
        require('unexpectedEofOutput' not in record and 'journeyFailure' not in record, 'connection did not close normally')
        if trace['side'] == 'candidate':
            require(not any(p['image'].lower().startswith(('python', 'pypy')) for p in record['inventory']), 'native peer invoked Python')
        requests, responses = {}, {}
        clocks[owner] = {}
        for frame in stream:
            msg = json.loads(frame['text'])
            if 'id' not in msg:
                continue
            key = msg['id']
            dest = requests if frame['direction'] == 'sent' else responses
            require(type(key) is int and key not in dest, f'{owner}: duplicate or invalid frame identity')
            dest[key] = msg
            if dest is responses and 'lifetimeNs' in frame:
                clocks[owner][key] = frame['lifetimeNs']
        handshakes = [k for k,r in requests.items() if r.get('method') == 'initialize']
        require(len(handshakes) == 1 and responses.get(handshakes[0], {}).get('result', {}).get('protocolVersion') == PROTOCOL
                and any(f['direction'] == 'sent' and json.loads(f['text']).get('method') == 'notifications/initialized'
                        for f in stream), 'replaced or uninitialized MCP registration')
        calls = {key: Call(r['params']['name'], r['params']['arguments'], r, responses[key])
                 for key, r in requests.items() if r.get('method') == 'tools/call' and key in responses}
        lifecycle = [v.name for v in calls.values() if v.name in ('start_debug', 'stop_debug')]
        require(lifecycle == (['start_debug', 'stop_debug', 'start_debug', 'stop_debug'] if owner == 'A' else ['start_debug']),
                f'{owner}: wrong debug-session lifetimes: {lifecycle}')
        indexed[owner] = calls
    first = indexed['A']
    stop = next(key for key, c in first.items() if c.name == 'stop_debug')
    require_success(first[stop])
    for tool, field, name in [('ui_monitor_start', 'monitor_id', MONITOR_A), ('ui_snapshot', 'snapshot', SNAP_A)]:
        require(any(k < stop and c.name == tool and c.body.get('status') == 'PASS' and c.body.get(field) == name
                    for k, c in first.items()), f'A1 never reported its original {name}')
    require(not any(k < stop and c.name == 'ui_events' and c.arguments == {'action':'stop', 'buffer_id':MONITOR_A}
                    for k, c in first.items()), 'original monitor was stopped before retiring A1')
    steps = trace['steps']
    expected = ('A2-launch A2-state retired-monitor retired-snapshot A2-monitor A2-snapshot B1-launch B1-state '
                'B1-monitor B1-snapshot B1-change only-in-b-monitor only-in-b-snapshot only-in-a-monitor '
                'only-in-a-snapshot A-unchanged B-before-eof B-eof A2-change A2-stop').split()
    suffix = [s for s in steps if not s['label'].startswith('A1-')]
    require([s['label'] for s in suffix] == expected, 'missing, repeated or misordered lifecycle boundary')
    rows = {}
    previous = {'A': stop, 'B': 0}
    tick = 0
    for step in suffix:
        name, owner = step['label'], step['owner']
        require(owner == ('B' if name.startswith(('B', 'only-in-a')) else 'A'), 'step bound to another registration')
        if name == 'B-eof':
            closing = peers['B'].get('closedNs')
            require(type(closing) is int and closing >= tick, 'B EOF was not observed after its live read')
            tick = closing
            continue
        key = step['id']
        require(key > previous[owner] and key in indexed[owner], 'wrong wire/sequence for observation')
        when = clocks[owner].get(key)
        require(type(when) is int and when >= tick, 'lifecycle ordering disagrees with actual frames')
        tick = when
        rows[name] = indexed[owner][key]
        previous[owner] = key
    require(previous['B'] == max(indexed['B']), 'B sent another tool request after its final history read')
    facts = {}
    for phase, owner in [('A1','A'),('A2','A'),('B1','B')]:
        printout = trace['fixtures'][phase]
        require(printout['initial'][MUTABLE] is True and printout['started'], 'fixture has no initial receiver evidence')
        sample = printout['sample']
        require(sample['pid'] == printout['pid'] and str(sample['processStartTicks']) == printout['started']
                and sample['snapshotControls'] == printout['initial'], 'original fixture observation differs')
        birth = (int(printout['started']) - 621355968000000000) / 10_000_000
        require(any(row['pid'] == printout['pid'] and abs(row['birth'] - birth) < 0.001
                    for row in peers[owner]['inventory']), 'fixture incarnation absent from owned process family')
        facts[phase] = (printout['pid'], printout['started'])
        if phase == 'A1':
            require(any(k < stop and c.name == 'get_debug_state' and c.body.get('debuggeePid') == printout['pid']
                        for k,c in first.items()), 'original target was not bound to A')
        else:
            require(rows[phase+'-state'].body.get('debuggeePid') == printout['pid'] and rows[phase+'-state'].name == 'get_debug_state', 'fixture differs from the client binding')
            change = printout['change']
            require(change['pid'] == sample['pid'] and change['processStartTicks'] == sample['processStartTicks']
                    and change['seq'] > sample['seq'] and change['snapshotControls'] == printout['changed']
                    and printout['changed'][MUTABLE] is False and rows[phase+'-launch'].name == 'start_debug'
                    and rows[phase+'-launch'].body.get('success') is True, 'new fixture never changed')
    require(len(set(facts.values())) == 3, 'a retired fixture was reused as a new lifetime')
    for phase, monitor, snapshot in [('A2', MONITOR_A, SNAP_A), ('B1', MONITOR_B, SNAP_B)]:
        m, s = rows[phase+'-monitor'], rows[phase+'-snapshot']
        require_success(m)
        require_success(s)
        require(m.name == 'ui_monitor_start' and m.arguments == start_args(monitor) and m.body.get('monitor_id') == monitor
                and m.body.get('baseline_count') == 1 and m.body.get('next_cursor') == 0, 'not a new empty monitor')
        require(s.name == 'ui_snapshot' and s.arguments == snap_args(snapshot) and s.body.get('snapshot') == snapshot
                and s.body.get('elements') == [{'element_id': MUTABLE, 'enabled': True}], 'snapshot did not read its own fixture')
    for prefix, monitor, snapshot, owned_m, owned_s in [('retired', MONITOR_A, SNAP_A, [], []),
            ('only-in-b', MONITOR_B, SNAP_B, [MONITOR_A], [SNAP_A]), ('only-in-a', MONITOR_A, SNAP_A, [MONITOR_B], [SNAP_B])]:
        m, s = rows[prefix+'-monitor'], rows[prefix+'-snapshot']
        require(m.name == 'ui_monitor_events' and m.arguments == {'monitor_id': monitor} and m.body.get('status') == 'FAIL'
                and m.body.get('reason') == 'event buffer not found' and m.body.get('available_buffers') == owned_m
                and m.body.get('monitor_id') == monitor, 'missing or foreign monitor not isolated')
        require(s.name == 'ui_diff' and s.arguments == diff_args(snapshot) and s.body.get('status') == 'FAIL'
                and s.body.get('reason') == 'snapshot not found' and s.body.get('available_snapshots') == owned_s, 'missing or foreign snapshot not isolated')
    require_success(rows['A2-stop'])
    if trace['side'] == 'candidate':
        stop_id = rows['A2-stop'].request['id']
        wait = indexed['A'].get(stop_id - 2)
        sample = indexed['A'].get(stop_id - 1)
        require(wait is not None and wait.name == 'ui_monitor_wait' and wait.arguments == {
                    'monitor_id': MONITOR_A, 'after_cursor': 1, 'timeout_ms': 60_000, 'poll_interval_ms': 30_000,
                } and wait.error == 'The selected window is no longer observable.',
                'retirement did not finish its own pending wait')
        require(sample is not None and sample.name == 'ui_query' and sample.body.get('elements') == [
                    {'element_id': MUTABLE, 'enabled': False},
                ], 'no live observation between wait and stop')
    quiet = rows['A-unchanged']
    require_success(quiet)
    require(quiet.name == 'ui_monitor_poll' and quiet.body.get('monitor_id') == MONITOR_A and quiet.body.get('events') == []
            and quiet.body.get('next_cursor') == 0, 'second client changed the first client history')
    for phase, name in [('B1-change', MONITOR_B), ('B-before-eof', MONITOR_B), ('A2-change', MONITOR_A)]:
        page = rows[phase]
        require_success(page)
        require(page.name == ('ui_monitor_events' if phase == 'B-before-eof' else 'ui_monitor_poll') and page.body.get('monitor_id') == name
                and page.body.get('next_cursor') == 1 and page.body.get('events') == [{'sequence': 1, 'kind': 'changed',
                     'element_id': MUTABLE, 'changes': {'enabled': {'before': True, 'after': False}}}], 'expected exactly the independently observed transition')
    return {'retiredMonitor': MONITOR_A, 'retiredSnapshot': SNAP_A, 'cleanLiveEof': 'B', 'survivingClient': 'A',
            'refusals': {key: value.body for key, value in rows.items() if key.startswith(('retired-', 'only-in-'))}}
