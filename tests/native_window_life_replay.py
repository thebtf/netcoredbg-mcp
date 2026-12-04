"""Run the ordinary assertions against recorded MCP frames and receiver acknowledgements, without launching anything."""
import asyncio
import json
from collections import deque
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

from . import native_control_focus_consumer as control
from . import native_window_focus_consumer as focus
from . import native_window_geometry_consumer as geometry
from . import native_window_state_consumer as state
from .native_replacement_verify import check_equal, require


def reconstruct(stage, profile, side, originals, samples, file):
    pending = deque(originals.values())
    launches = [p['request']['params']['arguments'] for p in pending if p['request']['params']['name'] == 'start_debug']
    require(len(launches) == 1 and pending[-1]['request']['params']['name'] == 'stop_debug', 'missing scoped launch or cleanup')
    program = Path(launches[0]['program'])
    oracle_dir = Path(launches[0]['env']['NATIVE_DISCOVERY_ORACLE_DIR'])
    require(program.name == 'ProviderAttachFixture.dll' and oracle_dir.name == 'fixture', 'wrong receiver')
    decoy_dir = oracle_dir.with_name('decoy')
    decoys = [json.loads(x) for x in file('decoy-witnesses.jsonl').read_text(encoding='utf-8').splitlines()]
    journals = {oracle_dir: deque(samples), decoy_dir: deque(decoys)}
    initial = {d: next(s['observation'] for s in journal if s['label'] == label) for d, journal, label in
               ((oracle_dir, samples, 'initial-fixture'), (decoy_dir, decoys, 'initial-decoy'))}
    commands = deque(s for s in samples if s['label'] in focus.COMMANDS)
    decoy_steps = deque(sorted((s['observation'] for s in decoys if s['label'] != 'initial-decoy'), key=lambda x: x['seq']))
    latest = initial[oracle_dir]

    class Wire:
        @property
        def next_id(self):
            return pending[0]['request']['id']

        async def begin(self, method, params):
            request = pending[0]['request']
            check_equal((method, params), (request['method'], request['params']), 'unexpected recorded MCP call')
            return self.next_id

        async def response(self, ident):
            row = pending.popleft()
            require(ident == row['response']['id'], 'wrong original response')
            return row['response']

    wire = Wire()

    class Receiver(focus.FocusOracle):
        def __init__(self, directory):
            self.directory = directory
            self.sequence = 0

        def focus(self, action):
            nonlocal latest
            row = commands.popleft()
            check_equal((row['label'], row['nextRequest'], row['observation']['seq']),
                        (action, wire.next_id, self.sequence + 1), 'receiver acknowledged a different action/request')
            latest = row['observation']
            self.sequence += 1
            return self.sequence

    class Decoy:
        def __init__(self, directory):
            self.directory = directory

        async def bracket(self):
            fact = decoy_steps.popleft()
            return fact['seq'], fact

    def log(directory, label, observation, *, next_request=None):
        row = journals[directory].popleft()
        check_equal((label, next_request, observation), (row['label'], row['nextRequest'], row['observation']), 'wrong receiver observation')

    async def first_decoy(directory):
        return initial[directory]

    # Replace only I/O. Every response and observation consumed by the unchanged journey
    # must exist in the archive in the original order; there is no simulated window or server.
    with ExitStack() as stack:
        for module in (focus, state):
            stack.enter_context(patch.multiple(module, FocusOracle=Receiver, DecoyOracle=Decoy,
                                               decoy_observation=first_decoy, read_observation=lambda _: latest, witness_log=log))
        async def before_window(directory):
            row = journals[directory][0]
            require(row['label'] == 'before-first-window' and row['observation']['hasWindow'] is False, 'no original windowless receipt')
            return row['observation']
        stack.enter_context(patch.multiple(state, before_first_window=before_window, show_first_window=lambda _: None))
        for module in (control, geometry):
            stack.enter_context(patch.object(module, 'witness_log', log))
        kwargs = {'profile': profile}
        if stage == 'controls': kwargs['combined'] = True
        handler = state.journey if stage == 'controls' else focus.journey
        records = asyncio.run(handler(wire, program, oracle_dir, decoy_dir, 'wpf', side, **kwargs))
    require(len(pending) == 1 and not commands and not decoy_steps and not any(journals.values()), 'unused captured effects, samples or replies')
    return records
