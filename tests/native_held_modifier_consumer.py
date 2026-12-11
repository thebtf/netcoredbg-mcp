"""Capture the ordinary native Ctrl hold on a disposable hosted desktop."""

import asyncio
import json
import math
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .native_physical_click_consumer import DesktopWitness
from .native_pointer_witness_check import delta
from .native_provider_evidence import original_tool_pairs, require_single_lifetime
from .native_scoped_keys_consumer import SIGNATURE, suffix, transitions
from .native_window_discovery_consumer import (
    Call, DecoyOracle, Oracle, Recorder, call, read_observation, require, require_fresh_pair,
    state, wait_for_phase, witness_log,
)

SCOPE = 'owned-held-modifiers'
RETIREMENT = 'owned-held-modifiers-retire'
HOLD, GET, CLICK, RELEASE = TOOLS = ('ui_hold_modifiers', 'ui_get_held_modifiers', 'ui_click_at', 'ui_release_modifiers')
SCENE = 'NATIVE_DISCOVERY_HELD_MODIFIERS'
PROFILE = {SCENE: '1'}
PROMPT_FLAG = "NATIVE_DISCOVERY_PROMPT_MODIFIERS"
PROMPT_ROWS = ("Row_3", "Row_5", "Row_7")
SELECTOR_CLICK = "ui_click"
LIST = {'automation_id': 'HeldModifierList', 'control_type': 'List'}
SAMPLE = 'snapshot-sample'
CTRL = (0x11, 0xA2)
CHECKED = (1, 2, 4, 5, 6, 0x10, 0x11, 0x12, 0x5B, 0x5C, *range(0xA0, 0xA6))


@dataclass(frozen=True)
class Stage:
    label: str
    tool: str
    selected: tuple[int, ...] = ()
    row: int | None = None

    def exchange(self, before):
        if self.row is not None:
            point = before['fixture']['heldSelection']['rows'][self.row]['point']
            if self.tool == SELECTOR_CLICK:
                row = PROMPT_ROWS[self.row]
                return {"automation_id": row}, {
                    "clicked": True, "automationId": row, "method": "MouseClick", **point,
                }
            return point, {'clicked': True, 'position': point}
        if self.tool == HOLD:
            return {'modifiers': ['ctrl']}, {'held': True, 'modifiers': ['ctrl']}
        if self.tool == RELEASE:
            return {'modifiers': 'all'}, {'released': True, 'modifiers': []}
        return {}, {'modifiers': ['ctrl'] if self.label != 'get-clear' else []}


STAGES = (
    Stage('hold', HOLD), Stage('get-before-clicks', GET),
    Stage('click-first', CLICK, (0,), 0), Stage('click-last', CLICK, (0, 2), 2),
    Stage('get-after-clicks', GET, (0, 2)), Stage('release-all', RELEASE, (0, 2)), Stage('get-clear', GET, (0, 2)),
)


PROMPT_STAGES = (
    *STAGES[:2],
    *(Stage(f"click-{row}", SELECTOR_CLICK, tuple(range(index + 1)), index) for index, row in enumerate(PROMPT_ROWS)),
    *(Stage(stage.label, stage.tool, (0, 1, 2)) for stage in STAGES[-3:]),
)


class SelectionOracle(Oracle):
    commands = (SAMPLE,)

    async def sample(self):
        seq = self.send(SAMPLE)

        async def poll():
            while True:
                raw = read_observation(self.directory)
                if isinstance(raw, dict) and raw.get('seq') == seq:
                    return raw
                await asyncio.sleep(.025)

        return await asyncio.wait_for(poll(), timeout=8)


def hosted(scope=SCOPE):
    from .native_target_binding_consumer import require_runner

    source = os.environ.get('GITHUB_SHA', '')
    require_runner(source)
    require(re.fullmatch('[0-9a-f]{40}', source) and os.environ.get('RUNNER_OS') == 'Windows' and
            os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch' and
            os.environ.get('PARITY_CARD') == 'NCD-032' and os.environ.get('PARITY_MODE') == scope,
            'wrong hosted held-modifier scope')
    return source


def pressed(desktop):
    return [key for key in CHECKED if desktop.user.GetAsyncKeyState(key) < 0]


def receiver_id(raw):
    bound = state(raw, required=('main',))
    hwnd = bound['windows']['main']['hwnd']
    pointer = raw['pointer']
    identity = (bound['pid'], bound['started'], hwnd)
    require((pointer['pid'], pointer['processStartTicks'], pointer['hwnd']) == identity and
            raw['keyboard']['hwnd'] == hwnd, 'substituted receiver or HWND')
    return identity


def check_sample(sample, identity, seq, selected, physical, *, prompt_linked=False):
    raw, desktop = sample['fixture'], sample['desktop']
    pid, _, hwnd = identity
    pointer, keyboard, selection = (raw[key] for key in ('pointer', 'keyboard', 'heldSelection'))
    require(receiver_id(raw) == identity, 'substituted receiver lifetime')
    require(raw['seq'] == pointer['seq'] == seq and raw['appliedActions'] == [SAMPLE] * seq and raw['rejections'] == [],
            'stale or unacknowledged receiver sample')
    require(selection['id'] == LIST['automation_id'] and selection['focusWithin'] is True and
            pointer['foregroundHwnd'] == keyboard['foreground'] == hwnd and
            desktop['foreground'] == int(hwnd) and desktop['owner'] == pid, 'original list lost foreground or keyboard focus')
    require(selection['selected'] == list(selected), f'wrong independently observed selection: {selection["selected"]}')
    require(desktop['pressed'] == list(physical), 'unexpected physical key or button state')
    rows = selection['rows']
    row_ids = PROMPT_ROWS if prompt_linked else tuple(f'HeldModifierRow{index}' for index in range(3))
    require(tuple(row['id'] for row in rows) == row_ids and
            all(set(row['point']) == {'x', 'y'} and all(type(v) is int for v in row['point'].values()) for row in rows) and
            rows[0]['point']['y'] < rows[1]['point']['y'] < rows[2]['point']['y'], 'missing distinct original row points')
    require(len(desktop['rows']) == len(rows) and all(row['hit'] == [int(hwnd), pid] and
            row['dpi'] == pointer['dpi'] > 0 for row in desktop['rows']), 'row point does not hit the original HWND')
    require(pointer['dropped'] == 0 and len(pointer['packets']) == pointer['lastSequence'] and
            all(packet['seq'] == index for index, packet in enumerate(pointer['packets'], 1)), 'lost pointer history')
    if seq == 1:
        require(not keyboard['packets'] and all(p['kind'] == 'move' and p['signature'] == 0 for p in pointer['packets']),
                'input reached the receiver before the first public operation')


def check_reply(stage, reply, before):
    arguments, expected = stage.exchange(before)
    body_matches = reply.body.items() >= expected.items() if stage.tool == SELECTOR_CLICK else reply.body == expected
    require(reply.name == stage.tool and reply.arguments == arguments and
            not reply.error and body_matches, f'{stage.label}: wrong public modifier or click reply')


def check_step(stage, before, after, identity, seq, *, prompt_linked=False):
    physical = CTRL if stage.tool != RELEASE and stage.label != 'get-clear' else ()
    check_sample(after, identity, seq, stage.selected, physical, prompt_linked=prompt_linked)
    early, late = before['fixture'], after['fixture']
    require(early['heldSelection']['rows'] == late['heldSelection']['rows'] and
            before['desktop']['rows'] == after['desktop']['rows'], 'original row geometry changed')
    keys = suffix(early['keyboard']['packets'], late['keyboard']['packets'])
    expected_keys = [(0x11, 0x1D, False, stage.tool == HOLD)] if stage.tool in (HOLD, RELEASE) else []
    require(transitions(keys, identity[2]) == expected_keys, f'{stage.label}: wrong signed Ctrl transition')
    p0, p1 = early['pointer'], late['pointer']
    packets = delta(p0, p1)
    require(suffix(p0['packets'], p1['packets']) == packets, 'pointer history changed')
    if stage.row is None:
        require(all(packet['kind'] == 'move' and packet['signature'] == 0 for packet in packets),
                f'{stage.label}: an extra pointer action reached the original receiver')
        return
    buttons = [packet for packet in packets if packet['kind'] != 'move']
    point = early['heldSelection']['rows'][stage.row]['point']
    mapped = before['desktop']['rows'][stage.row]
    require([packet['kind'] for packet in buttons] == ['left-down', 'left-up'], 'not exactly one physical click')
    for packet, down in zip(buttons, (True, False), strict=True):
        require(packet['signature'] == SIGNATURE and packet['mapped'] is True and packet['control'] is True and
                packet['left'] is down and packet['right'] is False and packet['dpi'] == mapped['dpi'] and
                [packet['screenX'], packet['screenY']] == [point['x'], point['y']] and
                [packet['clientX'], packet['clientY']] == mapped['client'], 'button packet missed original Ctrl-held row')


def check_decoy(first, last, owned, *, natural_focus=False):
    first_observed, last_observed = first, last
    if natural_focus:
        first_observed, last_observed = dict(first), dict(last)
        for field, focus_events in (("events", {"activated", "focus"}), ("childEvents", {"focus"})):
            before, after = first[field], last[field]
            require(all(type(before.get(key)) is int and type(after.get(key)) is int and
                        0 <= before[key] <= after[key] for key in focus_events), 'the decoy focus counters changed identity')
            first_observed[field] = {key: count for key, count in before.items() if key not in focus_events}
            last_observed[field] = {key: count for key, count in after.items() if key not in focus_events}
    require_fresh_pair((first['sampledSeq'], first_observed), (last['sampledSeq'], last_observed), state(owned, required=('main',)))
    for row in (first, last):
        pointer = row['pointer']
        require((pointer['pid'], pointer['processStartTicks'], pointer['hwnd'], pointer['seq']) ==
                (row['pid'], row['processStartTicks'], row['handle'], row['sampledSeq']) and
                row['keyboard']['hwnd'] == row['handle'], 'substituted independent decoy')
    require(first['keyboard']['packets'] == last['keyboard']['packets'] and first['rect'] == last['rect'],
            'decoy received a key packet or moved')
    early, late = first['pointer'], last['pointer']
    packets = delta(early, late)
    require(suffix(early['packets'], late['packets']) == packets and
            all(p['kind'] == 'move' and p['signature'] == 0 and not p['left'] and not p['right'] for p in packets),
            'decoy received pointer input')


def check_setup(lookup):
    require(not lookup.error and lookup.body.get('found') is True and
            lookup.body.get('automationId') == LIST['automation_id'] and lookup.body.get('controlType') == LIST['control_type'],
            'the original list was not resolved on the installed session')


async def journey(wire, fixture, directory, decoy_directory, framework, side, *, qualification=False, prompt_linked=False):
    if prompt_linked:
        from .native_protocol_qualification_desktop import modifier_literals, locate
        from .native_protocol_qualification_job import hosted as qualification_job

        qualification_job("windows-x64")
        render = await wire.call("prompts/get", {"name": "debug-gui"})
        for literal in modifier_literals().values():
            locate(render, literal, after_heading="### Ctrl+click multi-select workflow")
    else:
        hosted('qualification' if qualification else SCOPE)
    return await capture_owned(wire, fixture, directory, decoy_directory, framework, side,
                               ownership=qualification, tool_rows=qualification, prompt_linked=prompt_linked)


async def capture_owned(wire, fixture, directory, decoy_directory, framework, side, *, ownership, tool_rows,
                        prompt_linked=False):
    require(not ownership or side == 'candidate', 'foreign-key challenge is native-only')
    stages = PROMPT_STAGES if prompt_linked else STAGES
    require(framework == 'wpf' and side in ('reference', 'candidate') and directory != decoy_directory,
            'wrong installed held-modifier cell')
    oracle, decoy = SelectionOracle(directory), DecoyOracle(decoy_directory)
    start = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent), 'env': {
        **PROFILE, **({PROMPT_FLAG: '1'} if prompt_linked else {}), 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory),
    }, 'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False})
    require(not start.error and start.body.get('success') is True, 'could not start the ordinary held-modifier receiver')
    bound = await wait_for_phase(oracle, 'main', required=('main',), next_request=wire.next_id)
    owner = await call(wire, 'get_debug_state')
    require(not owner.error and owner.body.get('debuggeePid') == bound['pid'], 'session does not own the receiver')
    check_setup(await call(wire, 'ui_find_element', LIST))
    replies = []
    hwnd, pid = int(bound['windows']['main']['hwnd']), bound['pid']
    identity = (pid, bound['started'], str(hwnd))

    with DesktopWitness() as desktop:
        async def sample(label):
            raw = await oracle.sample()
            rows = []
            for row in raw['heldSelection']['rows']:
                point = row['point']
                client, dpi = desktop.local(hwnd, point)
                rows.append({'hit': list(desktop.hit(point)), 'client': list(client), 'dpi': dpi})
            sample = {'fixture': raw, 'desktop': {'foreground': desktop.foreground(), 'owner': desktop.owner(hwnd),
                                                  'pressed': pressed(desktop), 'rows': rows}}
            witness_log(directory, label, sample, next_request=wire.next_id)
            return sample

        async def foreign(label):
            _, row = await decoy.bracket()
            require(row['pid'] != pid and desktop.owner(int(row['handle'])) == row['pid'], 'wrong live decoy owner')
            witness_log(decoy_directory, label, row, next_request=wire.next_id)
            return row

        other = await foreign('before')
        before = await sample('before')
        check_sample(before, identity, 1, (), (), prompt_linked=prompt_linked)
        for seq, stage in enumerate(stages, 2):
            args, _ = stage.exchange(before)
            require(desktop.foreground() == hwnd and desktop.owner(hwnd) == pid and
                    pressed(desktop) == before['desktop']['pressed'], 'receiver or physical key state changed before dispatch')
            if stage.row is not None:
                point = before['fixture']['heldSelection']['rows'][stage.row]['point']
                require(desktop.hit(point) == (hwnd, pid), 'original row no longer receives the physical point')
            reply = await call(wire, stage.tool, args)
            after = await sample(stage.label)
            check_reply(stage, reply, before)
            check_step(stage, before, after, identity, seq, prompt_linked=prompt_linked)
            replies.append(reply)
            before = after
        after_clicks = await foreign('after')
        check_decoy(other, after_clicks, before['fixture'])
        settled = await sample('settled')
        check_step(stages[-1], before, settled, identity, len(stages) + 2, prompt_linked=prompt_linked)
        extra = []
        if ownership:
            extra = await ownership_edges(wire, desktop, sample, settled, identity)
            check_decoy(after_clicks, await foreign('ownership-after'), settled['fixture'])
    record = Recorder(framework, side, 'primary')
    record.record('held-modifier-sequence', 'Signed Ctrl persisted across original list row clicks, then cleared',
                  {'selected': before['fixture']['heldSelection']['selected']}, replies + extra)
    if tool_rows:
        for tool in (HOLD, GET, RELEASE):
            record.record(f'tool:{tool}', 'Owned list selection, signed modifier transitions and independent physical state',
                          {'identity': identity}, [reply for reply in replies + extra if reply.name == tool])
    return record



@dataclass(frozen=True)
class OwnershipStep:
    label: str
    tool: str
    args: dict
    body: dict | None
    edges: tuple
    pressed: tuple[int, ...]
    error: str | None = None


CTRL_DOWN = (0x11, 0x1D, False, True)
SHIFT_DOWN = (0x10, 0x2A, False, True)
CTRL_UP = (*CTRL_DOWN[:3], False)
SHIFT_UP = (*SHIFT_DOWN[:3], False)
BOTH = (0x10, 0x11, 0xA0, 0xA2)

OWNERSHIP_STEPS = (
    OwnershipStep('fresh-hold', HOLD, {'modifiers': ['ctrl']}, {'held': True, 'modifiers': ['ctrl']}, (CTRL_DOWN,), CTRL),
    OwnershipStep('repeat-hold', HOLD, {'modifiers': ['ctrl']}, {'held': True, 'modifiers': ['ctrl']}, (), CTRL),
    OwnershipStep('hold-shift', HOLD, {'modifiers': ['shift']}, {'held': True, 'modifiers': ['ctrl', 'shift']}, (SHIFT_DOWN,), BOTH),
    OwnershipStep('get-both', GET, {}, {'modifiers': ['ctrl', 'shift']}, (), BOTH),
    OwnershipStep('release-shift', RELEASE, {'modifiers': ['shift']}, {'released': True, 'modifiers': ['ctrl']}, (SHIFT_UP,), CTRL),
    OwnershipStep('get-subset', GET, {}, {'modifiers': ['ctrl']}, (), CTRL),
    OwnershipStep('release-remaining', RELEASE, {'modifiers': 'all'}, {'released': True, 'modifiers': []}, (CTRL_UP,), ()),
)


def external_steps(right_ctrl):
    physical = (0x11, right_ctrl)
    return (
        OwnershipStep('refuse-foreign-ctrl', HOLD, {'modifiers': ['ctrl']}, None, (), physical,
                      "Modifier 'ctrl' is already down outside this session."),
        OwnershipStep('get-no-foreign-debt', GET, {}, {'modifiers': []}, (), physical),
        OwnershipStep('release-no-foreign-debt', RELEASE, {'modifiers': 'all'}, {'released': True, 'modifiers': []}, (), physical),
    )


GET_AFTER_EXTERNAL = OwnershipStep('get-after-foreign-release', GET, {}, {'modifiers': []}, (), ())


def _passive_pointer(packets):
    return all(packet['kind'] == 'move' and packet['signature'] == 0 for packet in packets)


def check_final_effects(before, after):
    require(all(field in after for field in ('keyboard', 'pointer', 'heldSelection')), 'missing final held receiver effects')
    early, late = before['keyboard'], after['keyboard']
    require(late.get('hwnd') == early['hwnd'] and late.get('packets') == early['packets'] and
            after['heldSelection'].get('selected') == before['heldSelection']['selected'],
            'final held keyboard history or row selection changed')
    early, late = before['pointer'], after['pointer']
    start, end = early['lastSequence'], late['lastSequence']
    packets = late['packets']
    extra = packets[start:]
    require(all(late.get(field) == early[field] for field in ('pid', 'processStartTicks', 'hwnd', 'dropped')) and
            len(packets) == end and packets[:start] == early['packets'] and
            all(packet['seq'] == index for index, packet in enumerate(extra, start + 1)) and
            _passive_pointer(extra), 'final held pointer history changed or received input')


def check_ownership_sample(before, after, identity, physical, label):
    raw, early = after['fixture'], before['fixture']
    check_sample(after, identity, early['seq'] + 1, early['heldSelection']['selected'], physical)
    require(raw['heldSelection'] == early['heldSelection'] and after['desktop']['rows'] == before['desktop']['rows'],
            f'{label}: original row selection or geometry changed')
    packets = delta(early['pointer'], raw['pointer'])
    require(suffix(early['pointer']['packets'], raw['pointer']['packets']) == packets and _passive_pointer(packets),
            f'{label}: an unrelated pointer action reached the original receiver')
    return suffix(early['keyboard']['packets'], raw['keyboard']['packets'])


def check_ownership_step(step, reply, before, after, identity):
    require(reply.name == step.tool and reply.arguments == step.args and
            (reply.error == step.error if step.error else (reply.error, reply.body) == (None, step.body)),
            f'{step.label}: wrong ownership response: {reply.envelope}')
    packets = check_ownership_sample(before, after, identity, step.pressed, step.label)
    require(transitions(packets, identity[2]) == list(step.edges), f'{step.label}: unexpected product input')


def check_external_edge(before, after, identity, down):
    from .native_owned_drag_consumer import EXTERNAL_SIGNATURE, RIGHT_CTRL

    label = 'foreign-ctrl-down' if down else 'external-released-own-key'
    packets = check_ownership_sample(before, after, identity, (0x11, RIGHT_CTRL) if down else (), label)
    require(len(packets) == 1 and packets[0]['vk'] in (0x11, RIGHT_CTRL) and
            (packets[0]['hwnd'], packets[0]['signature'], packets[0]['scan'], packets[0]['extended'], packets[0]['down']) ==
            (identity[2], EXTERNAL_SIGNATURE, 0x1D, True, down),
            'external right Ctrl edge or independent sided state was not observed at the original receiver')


async def ownership_edges(wire, desktop, sample, before, identity):
    from ctypes import c_size_t, c_ubyte, c_uint32

    from .native_owned_drag_consumer import EXTERNAL_SIGNATURE, RIGHT_CTRL

    calls = []

    async def step(spec):
        nonlocal before
        reply = await call(wire, spec.tool, spec.args)
        after = await sample(spec.label)
        check_ownership_step(spec, reply, before, after, identity)
        calls.append(reply)
        before = after

    for spec in OWNERSHIP_STEPS:
        await step(spec)

    key_event = desktop.user.keybd_event
    key_event.argtypes, key_event.restype = (c_ubyte, c_ubyte, c_uint32, c_size_t), None
    key_event(RIGHT_CTRL, 0x1D, 0x01, EXTERNAL_SIGNATURE)
    try:
        external = await sample('foreign-ctrl-down')
        check_external_edge(before, external, identity, True)
        before = external
        for spec in external_steps(RIGHT_CTRL):
            await step(spec)
    finally:
        key_event(RIGHT_CTRL, 0x1D, 0x03, EXTERNAL_SIGNATURE)
    clear = await sample('external-released-own-key')
    check_external_edge(before, clear, identity, False)
    before = clear
    await step(GET_AFTER_EXTERNAL)
    return calls


def replay(frames, fixture_journal, decoy_journal, processes, *, prompt_linked=False):
    """Validate either installed peer's original frames and independent witnesses without input."""
    from .native_window_read_pair import drained

    stages = PROMPT_STAGES if prompt_linked else STAGES
    pairs = original_tool_pairs(frames)
    calls = []
    for pair in pairs.values():
        req, res = pair['request'], pair['response']
        calls.append(Call(req['params']['name'], req['params']['arguments'], req, res))
    require([reply.name for reply in calls] == ['start_debug', 'get_debug_state', 'ui_find_element',
                                                *(stage.tool for stage in stages), 'stop_debug'],
            'missing, extra, reordered or replayed public operation')
    start, owner, lookup, *actions, stop = calls
    require(start.arguments.get('stealth_mode') is False and start.arguments.get('env', {}).get(SCENE) == '1'
            and owner.arguments == stop.arguments == {} and lookup.arguments == LIST, 'not the ordinary installed journey')
    check_setup(lookup)
    require((start.arguments['env'].get(PROMPT_FLAG) == '1') is prompt_linked, 'wrong modifier fixture selectors')
    require(len(fixture_journal) == len(stages) + 3 and [row['label'] for row in decoy_journal] == ['before', 'after'],
            'missing or extra receiver samples')
    main, first, *samples, settled = fixture_journal
    require(main['label'] == 'main' and main['nextRequest'] == owner.request['id'], 'missing launched receiver sample')
    begin = actions[0].request['id']
    end = stop.request['id']
    require(first['label'] == 'before' and first['nextRequest'] == begin and
            [row['nextRequest'] for row in decoy_journal] == [begin, end], 'samples do not bracket the original call window')
    before = first['observation']
    identity = receiver_id(before['fixture'])
    require(receiver_id(main['observation']) == identity and not owner.error and
            owner.body.get('debuggeePid') == identity[0], 'wire did not identify the original launched receiver')
    check_sample(before, identity, 1, (), (), prompt_linked=prompt_linked)
    origins = {}
    for seq, (stage, reply, row, following) in enumerate(zip(stages, actions, samples, (*actions[1:], stop), strict=True), 2):
        request_id = reply.request['id']
        require(row['label'] == stage.label and row['nextRequest'] == following.request['id'] == request_id + 1,
                'receiver sample did not follow its original request')
        after = row['observation']
        check_reply(stage, reply, before)
        check_step(stage, before, after, identity, seq, prompt_linked=prompt_linked)
        origins[stage.label] = {'firstRequest': request_id, 'nextStageRequest': row['nextRequest']}
        before = after
    require(settled['label'] == 'settled' and settled['nextRequest'] == end, 'missing settled pre-stop sample')
    check_step(stages[-1], before, settled['observation'], identity, len(stages) + 2, prompt_linked=prompt_linked)
    require_single_lifetime(pairs, origins)
    d0, d1 = (row['observation'] for row in decoy_journal)
    check_decoy(d0, d1, first['observation']['fixture'])
    require(drained(processes) and processes['decoy']['pid'] == d0['pid'], 'installed family or decoy did not drain naturally')
    target_ticks = int(identity[1]) - 621355968000000000
    require(any(row['pid'] == identity[0] and row['parent'] != 0 and
                abs(round(row['birth'] * 10_000_000) - target_ticks) <= math.ceil(2 * math.ulp(row['birth']) * 10_000_000)
                for row in processes['peer']['inventory'] if row['pid'] != processes['peer']['pid']),
            'original fixture birth not retained in the installed process family')
    return {'pid': identity[0], 'processStartTicks': identity[1], 'hwnd': identity[2],
            'selected': before['fixture']['heldSelection']['selected'], 'requests': origins}


async def terminal_hold(wire, fixture, directory, decoy_directory, framework, side):
    hosted(RETIREMENT)
    require(framework == 'wpf' and side == 'candidate' and directory != decoy_directory, 'wrong hosted retirement cell')
    oracle = SelectionOracle(directory)
    start = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent), 'env': {
        **PROFILE, 'NATIVE_DISCOVERY_ORACLE_DIR': str(directory),
    }, 'pre_build': False, 'stop_at_entry': False, 'stealth_mode': False})
    require(not start.error and start.body.get('success') is True, 'could not start the owned receiver')
    bound = await wait_for_phase(oracle, 'main', required=('main',), next_request=wire.next_id)
    owner = await call(wire, 'get_debug_state')
    require(not owner.error and owner.body.get('debuggeePid') == bound['pid'], 'wrong original receiver')
    check_setup(await call(wire, 'ui_find_element', LIST))
    with DesktopWitness() as desktop:
        hwnd = int(bound['windows']['main']['hwnd'])
        require(desktop.foreground() == hwnd and desktop.owner(hwnd) == bound['pid'] and not pressed(desktop),
                'the original is not the sole admitted key recipient')
        held = await call(wire, HOLD, {'modifiers': ['ctrl']})
        check_reply(STAGES[0], held, {})
        original = await oracle.sample()
        witness_log(directory, 'held-before-exit', original, next_request=wire.next_id)
        require(receiver_id(original) == (bound['pid'], bound['started'], str(hwnd)) and
                transitions(original['keyboard']['packets'], str(hwnd)) == [(0x11, 0x1D, False, True)] and
                pressed(desktop) == list(CTRL), 'the original did not receive exactly one Ctrl down')
    record = Recorder(framework, side, 'primary')
    record.record('terminal-modifier-hold', 'The original held Ctrl before it exited', {}, [held])
    return record


def require_decoy_foreground(desktop, decoy):
    foreground = desktop.foreground()
    owner = desktop.owner(foreground)
    require((foreground, owner) == (int(decoy['handle']), decoy['pid']), 'the independent decoy must be foreground before stop_debug')
    return foreground, owner


async def retire_original(wire, directory, decoy_directory, original):
    import _winapi
    import psutil

    decoy = DecoyOracle(decoy_directory)
    _, before = await decoy.bracket()
    pid, birth, handle = receiver_id(original)
    require(before['pid'] != pid, 'the independent decoy was substituted')
    witness_log(decoy_directory, 'before-original-exit', before, next_request=wire.next_id)
    process = psutil.Process(pid)
    ticks = int(birth) - 621355968000000000
    started = process.create_time()
    require(abs(round(started * 10_000_000) - ticks) <= math.ceil(2 * math.ulp(started) * 10_000_000),
            'refusing to close an unverified process lifetime')
    oracle = Oracle(directory)
    oracle.sequence = original['seq']
    process_handle = _winapi.OpenProcess(0x00100000 | 0x1000, False, pid)
    try:
        require(process.is_running() and psutil.Process(pid).create_time() == started,
                'the original process changed before the exit command')
        sequence = oracle.send('exit')
        require(await asyncio.to_thread(_winapi.WaitForSingleObject, process_handle, 10000) == _winapi.WAIT_OBJECT_0,
                'the original process did not signal exit')
        code = _winapi.GetExitCodeProcess(process_handle)
    finally:
        _winapi.CloseHandle(process_handle)
    _, after = await decoy.bracket()
    witness_log(decoy_directory, 'after-original-exit', after, next_request=wire.next_id)
    check_decoy(before, after, original, natural_focus=True)
    with DesktopWitness() as desktop:
        require(code == 0 and desktop.owner(int(handle)) != pid,
                'the original receiver did not naturally exit before stop_debug')
        foreground, foreground_pid = require_decoy_foreground(desktop, after)
        witness_log(directory, 'original-exited-before-stop', {
            'pid': pid, 'processStartTicks': birth, 'handle': handle, 'exitCode': code,
            'exitCommand': sequence, 'pressed': pressed(desktop), 'foreground': foreground, 'foregroundPid': foreground_pid,
        }, next_request=wire.next_id)


def main():
    from .native_replacement_verify import load, save, sha256
    from .native_window_discovery_runner import capture_side, fixture_runtime, unpack

    scope = os.environ.get('PARITY_MODE', SCOPE)
    require(scope in (SCOPE, RETIREMENT), 'unknown held modifier scope')
    source = hosted(scope)
    with DesktopWitness() as desktop:
        require(not pressed(desktop), 'a checked key or button is already held; no input issued')
    env = os.environ
    run, attempt = (int(env[key]) for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT'))
    scratch = Path(env['PARITY_SCRATCH']).resolve(strict=True)
    require(scratch == Path(env['RUNNER_TEMP']).resolve(strict=True)
            / f'native-replacement-{run}-{attempt}', 'unowned scratch')
    adapter, fixture, package = (path.resolve(strict=True) for path in (
        Path(env['PARITY_DEBUGGER']),
        scratch / 'ProviderAttachFixture/ProviderAttachFixture.dll',
        Path(env['PARITY_PACKAGE']),
    ))
    require(all(path.is_file() and path.is_relative_to(scratch) for path in (adapter, fixture, package)),
            'unowned installed inputs')
    output, root = scratch / 'read-diagnostic', scratch / scope
    output.mkdir()
    root.mkdir()
    stamp = {'card': 'NCD-032', 'scope': scope, 'sourceSha': source, 'runId': run, 'attempt': attempt,
             'jobId': int(env['PARITY_JOB_ID']), 'runnerImage': env['PARITY_RUNNER_IMAGE'],
             'productStatus': 'NOT_QUALIFIED', 'packageSha256': sha256(package),
             'stockDebuggerSha256': sha256(adapter), 'fixtureSha256': sha256(fixture)}
    save(output / 'identity.json', stamp)
    prefix = output / 'wpf-candidate'
    try:
        host = unpack(package, root / 'installed')
        bridge = host.parent / 'bridge' / 'FlaUIBridge.exe'
        dotnet = shutil.which('dotnet')
        require(bridge.is_file() and dotnet is not None, 'missing installed bridge or fixture runtime')
        stamp.update(hostSha256=sha256(host), bridgeSha256=sha256(bridge))
        runtime = fixture_runtime(Path(dotnet).resolve(strict=True), root / 'fixture-runtime')
        async def after_retirement(wire, _observations):
            directory = root / 'run' / 'decoy'
            decoy = DecoyOracle(directory, sequence=2)
            _, after = await decoy.bracket()
            prior = json.loads((directory / 'witnesses.jsonl').read_text(encoding='utf-8').splitlines()[-1])
            fixture_log = root / 'run' / 'fixture' / 'witnesses.jsonl'
            original = json.loads(fixture_log.read_text(encoding='utf-8').splitlines()[0])['observation']
            check_decoy(prior['observation'], after, original)
            witness_log(directory, 'after-stop', after, next_request=wire.next_id)

        terminal = scope == RETIREMENT
        asyncio.run(capture_side('candidate', 'wpf', (fixture, host, bridge, adapter, runtime),
                                 root / 'run', output, {}, journey=terminal_hold if terminal else journey,
                                 tools=(*TOOLS, 'ui_find_element'), decoy_environment=PROFILE, configured_bridge=True,
                                 before_stop=retire_original if terminal else None,
                                 after_stop=after_retirement if terminal else None))
        if terminal:
            pairs = original_tool_pairs(load(Path(f'{prefix}-wire.json')))
            (stopped,) = [pair for pair in pairs.values() if pair['request']['params']['name'] == 'stop_debug']
            stop = Call('stop_debug', {}, stopped['request'], stopped['response'])
            warning = stop.envelope.get('modifier_cleanup_warning', '')
            require(not stop.error and stop.body.get('success') is True and stop.envelope.get('state') == 'idle' and
                    warning.startswith('Held modifier cleanup is unconfirmed (ctrl).'),
                    'stop must retire the debugger and report unconfirmed modifier cleanup separately')
            save(output / 'summary.json', {**stamp, 'observed': 'original exited before one successful stop; decoy unchanged',
                                           'modifierCleanupWarning': warning})
            return
        journals = [list(map(json.loads, Path(f'{prefix}-{kind}-witnesses.jsonl').read_text(
                        encoding='utf-8').splitlines())) for kind in ('fixture', 'decoy')]
        observed = replay(load(Path(f'{prefix}-wire.json')), *journals, load(Path(f'{prefix}-processes.json')))
        save(output / 'summary.json', {**stamp, 'observed': observed})
    except Exception as error:
        save(output / 'summary.json', {**stamp, 'error': f'{type(error).__name__}: {error}'})
        raise


if __name__ == '__main__':
    main()
