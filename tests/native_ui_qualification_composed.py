"""Run and replay the composed Windows journey on the admitted NCD-006 pair."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import io
import json
from ctypes import wintypes
from itertools import dropwhile
from pathlib import Path
from typing import Any

from PIL import Image

from . import native_held_modifier_consumer as held
from . import native_scoped_keys_consumer as keys
from .installed_python_reference import DIGEST
from .native_grid_qualification import require_process
from .native_installed_pair import STOCK
from .native_keyboard_qualification import exchanges, retired_keyboard_matches
from .native_keyboard_qualification_editor import backend_refusal
from .native_physical_click_consumer import DesktopWitness, foreground_observer
from .native_raster_qualification import inventory
from .native_replacement_verify import frozen, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_text_keys_consumer import check_batch_topology
from .native_ui_qualification_pair import CARD, PLATFORM, PreparedPair, attachment_identity, staged_file
from .native_ui_qualification_receipt import CASES
from .native_window_discovery_consumer import (
    FRAMEWORKS, ROOT_ID, TITLES, Call, DecoyOracle, Oracle, call, read_observation, state, switch_facts, witness_log,
)
from .native_window_discovery_runner import capture_side
from .native_window_fallback_consumer import FIND_MISSING_REASON, SWITCH_REASON
from .native_window_read_pair import drained
from .native_wpf_journey_consumer import envelope, retained_raster, window_geometry

SCREEN = 'ui_take_screenshot'
FOCUS = 'ui_set_focus'
FIND = 'ui_find_element'
CHORD = {'modifiers': ['ctrl']}
EDITOR = {'automation_id': keys.EDITOR}
MARKER = (33, 173, 141)
PROTECT = 'composed-protect'
PROVENANCE = 'PHYSICAL_CAPTURE_PROVENANCE_UNAVAILABLE'
NO_PROTECTION = 'The frozen wheel does not advertise compositor_fallback; no unguarded protected capture was sent.'
NO_MENU_FIXTURE = 'This discovery fixture has no real submenu. Its private PostEnter is not product evidence.'
TOOLS = (FIND, FOCUS, SCREEN, keys.TOOL, held.HOLD, held.GET, held.RELEASE, 'ui_switch_window', 'ui_invoke')
WINDOW = {'name': TITLES['main']}
INVALID_KEY = 'not-a-key'
ARTIFACT_PREFIXES = ('mcp-netcoredbg-', 'netcoredbg-mcp-native-scene')


class SampleOracle(Oracle):
    commands = (held.SAMPLE, PROTECT)


def identity(raw):
    bound = state(raw, required=('main',))
    return bound['pid'], bound['started'], bound['windows']['main']['hwnd']


def sample_contract(first, sample, *, physical, affinity=0):
    report, desktop = sample['fixture'], sample['desktop']
    pid, birth, hwnd = identity(first['fixture'])
    require(identity(report) == (pid, birth, hwnd)
            and report['composedCapture']['hwnd'] == hwnd,
            'a different fixture lifetime or HWND answered')
    require(desktop['owner'] == pid and desktop['foreground'] == int(hwnd)
            and desktop['pressed'] == list(physical) and desktop['affinity'] == affinity,
            'wrong physical receiver, key state, or capture affinity')
    require(desktop['geometry'] == first['desktop']['geometry']
            and report['composedCapture']['marker'] == first['fixture']['composedCapture']['marker'],
            'the original window or its raster marker moved')
    if 'keyboard' in report:
        keyboard = report['keyboard']
        sibling = keyboard['sibling']
        require(keyboard['hwnd'] == keyboard['foreground'] == hwnd and sibling['hwnd'] != hwnd
                and desktop['siblingOwner'] == pid and not sibling['packets'],
                'the original WPF root or its independent same-ID sibling was not proved')
        check_batch_topology(keyboard)


def keyboard(sample):
    return sample['fixture'].get('keyboard', sample['fixture']['composedCapture'])


def expect_focus(sample):
    receiver = keyboard(sample)
    require(receiver.get('focus') == keys.EDITOR or receiver.get('focused') is True,
            'the original editor did not gain keyboard focus')


def check_packets(before, after, expected):
    early, late = keyboard(before), keyboard(after)
    packets = keys.suffix(early['packets'], late['packets'])
    require(keys.transitions(packets, early['hwnd']) == expected, 'unexpected signed keyboard transition')
    if 'focus' in late:
        require(all(packet['focus'] == keys.EDITOR and packet['foreground'] == early['hwnd'] for packet in packets),
                'the signed Ctrl edge missed the exact original WPF editor')
        require(all(late[field] == early[field] for field in ('text', 'nextText', 'submenuInvocations', 'submenuOpen')),
                'the held or refused action changed application state')
    else:
        require(all(packet.get('editorRecipient') is True for packet in packets),
                'the signed Ctrl edge missed the exact original editor')
        require(isinstance(early.get('text'), str) and late.get('text') == early['text'],
                'the held or refused action changed application state')


def check_decoy(owner, before, after):
    require(before['pid'] != owner[0] and before['handle'] != owner[2]
            and all(before[field] == after[field] for field in ('pid', 'processStartTicks', 'handle', 'events', 'childEvents'))
            and before.get('keyboard', {}).get('packets') == after.get('keyboard', {}).get('packets'),
            'the independent decoy received an effect or changed identity')


def check_retirement(owner, decoy, target_tail, decoy_tail, desktop):
    require(desktop == {'receiverOwner': 0, 'decoyOwner': 0, 'pressed': [], 'files': {}},
            'original HWNDs, input or retained files survived peer retirement')
    main = [window['handle'] for window in target_tail['windows'] if window['role'] == 'main']
    identity_fields = ('pid', 'processStartTicks', 'handle')
    require((target_tail['pid'], target_tail['processStartTicks']) == owner[:2] and main == [owner[2]]
            and all(decoy_tail[field] == decoy[field] for field in identity_fields),
            'a foreign lifetime appeared during retirement')

    # Stopping the main window can give the decoy activation and focus without delivering input.
    error = 'a decoy input effect or invalid counter appeared during retirement'
    for section, input_fields, focus_fields in (
        ('events', {'key', 'mouse', 'invoke'}, {'activated', 'focus'}),
        ('childEvents', {'mouse'}, {'focus'}),
    ):
        before, after = decoy[section], decoy_tail[section]
        require(before.keys() == after.keys() == input_fields | focus_fields
                and all(type(count) is int and type(after[field]) is int and 0 <= count
                        and (count <= after[field] if field in focus_fields else count == after[field])
                        for field, count in before.items()), error)
    require(retired_keyboard_matches(decoy, decoy_tail), error)


def raster_arguments(sample) -> dict[str, Any]:
    bounds, _, dpi = sample['desktop']['geometry']
    x, y = sample['fixture']['composedCapture']['marker']
    width, height = bounds['right'] - bounds['left'], bounds['bottom'] - bounds['top']
    require(dpi > 0 and 14 <= x - bounds['left'] < width - 14 and 9 <= y - bounds['top'] < height - 9,
            'the physical marker cannot anchor the requested crop')
    return dict(evidence=True, format='png', max_width=217,
                expected_hwnd=int(identity(sample['fixture'])[2]), expected_physical_width=width,
                expected_physical_height=height, crop_x=x - bounds['left'] - 14,
                crop_y=y - bounds['top'] - 9, crop_width=29, crop_height=19)


def raster_metadata(reply):
    result = reply.response['result']
    content = result['content']
    require(not result.get('isError') and [part['type'] for part in content] == ['image', 'text']
            and content[0]['mimeType'] == 'image/webp', 'the permitted capture returned no preview and metadata')
    return json.loads(content[1]['text']), base64.b64decode(content[0]['data'], validate=True)


def check_crop(reply, sample, raw, crop, *, side):
    meta, preview = raster_metadata(reply)
    pid, _, hwnd = identity(sample['fixture'])
    bounds, client, dpi = sample['desktop']['geometry']
    args = raster_arguments(sample)
    size = args['expected_physical_width'], args['expected_physical_height']
    x, y, width, height = (args['crop_' + key] for key in ('x', 'y', 'width', 'height'))
    capture = meta['capture_metadata']
    require(meta['hwnd'] == capture['hwnd'] == int(hwnd) and meta['process_id'] == pid
            and meta['dpi'] == capture['dpi'] == dpi and capture['dpi_scale'] == dpi / 96
            and all(meta['window_bounds'][edge] == value for edge, value in bounds.items())
            and all(meta['client_rect'][edge] == capture['client_rect'][edge] == value for edge, value in client.items())
            and (capture['physical_width'], capture['physical_height']) == (meta['raw_width'], meta['raw_height']) == size
            and meta['target_comparability']['status'] == 'MATCHED'
            and meta['crop_rect'] == dict(x=x, y=y, width=width, height=height)
            and (meta['crop_width'], meta['crop_height']) == (width, height),
            'raster provenance did not match physical HWND, DPI, and crop')
    require(all(meta.get(key) == hashlib.sha256(data).hexdigest() for key, data in (
        ('raw_sha256', raw), ('crop_sha256', crop))), 'retained raster bytes differ from the reply')
    if side == 'candidate' or 'preview_sha256' in meta:
        require(meta.get('preview_sha256') == hashlib.sha256(preview).hexdigest(),
                'preview bytes differ from the native digest')
    with Image.open(io.BytesIO(raw)) as original, Image.open(io.BytesIO(crop)) as cropped, Image.open(io.BytesIO(preview)) as inline:
        preview_size = (min(size[0], args['max_width']), max(1, size[1] * min(size[0], args['max_width']) // size[0]))
        require(original.format == cropped.format == 'PNG' and original.size == size and cropped.size == (width, height)
                and inline.format == 'WEBP' and inline.size == preview_size == (meta['width'], meta['height']),
                'wrong decoded raster size or codec')
        pixels = cropped.convert('RGBA')
        require(pixels.tobytes() == original.crop((x, y, x + width, y + height)).convert('RGBA').tobytes()
                and pixels.getpixel((width // 2, height // 2)) == (*MARKER, 255),
                'cropped pixels did not come from the independent marker on the original PNG')
        point = ((x + width // 2) * preview_size[0] // size[0], (y + height // 2) * preview_size[1] // size[1])
        require(max(abs(a - b) for a, b in zip(inline.convert('RGB').getpixel(point), MARKER, strict=True)) <= 20,
                'the decoded preview did not show the same owned marker')


def check_capture_refusal(reply, before, after, *, side, primary, protected):
    result = envelope(reply.response['result'], refused=True)
    require(bool(reply.arguments.get('compositor_fallback')) == protected
            and before['desktop']['affinity'] == after['desktop']['affinity'] == (0x11 if protected else 0),
            'capture refusal was not bracketed by the required Windows policy')
    if protected and primary:
        expected = 'policy forbids this window'
    elif side == 'reference':
        expected = 'Physical target assertions require FlaUI bridge lossless capture'
    else:
        expected = 'Physical capture provenance is unavailable for the selected window'
    require(result.get('code') == PROVENANCE and expected in result['error']
            and not any(key.startswith(('raw_', 'crop_', 'hd_')) or key in ('sha256', 'capture_metadata') for key in result)
            and before['files'] == after['files'] and not after['foregroundEvents'],
            'capture refusal did not prove no disclosed pixels, writes, or foreground transition')


def artifact_files(workspace):
    return {f'{root.name}/{name}': digest for root in workspace.iterdir()
            if root.is_dir() and root.name.startswith(ARTIFACT_PREFIXES) for name, digest in inventory(root).items()}


class Live:
    def __init__(self, wire, directory, decoy, desktop, output):
        self.wire = wire
        self.oracle = SampleOracle(directory)
        self.decoy = DecoyOracle(decoy)
        self.desktop = desktop
        self.output = output
        self.events = []
        self.last = None

    async def call(self, name, arguments=None):
        if self.last is not None:
            pid, _, hwnd = identity(self.last['fixture'])
            require(self.desktop.owner(int(hwnd)) == pid and self.desktop.foreground() == int(hwnd)
                    and held.pressed(self.desktop) == self.last['desktop']['pressed'],
                    'the original input authority changed immediately before dispatch')
        return await call(self.wire, name, arguments)

    async def guarded_call(self, name, arguments):
        with foreground_observer() as events:
            reply = await self.call(name, arguments)
        self.events = events
        return reply

    async def catalog(self):
        tools, _, _ = await self.wire.catalog('tools/list', 'tools', 'name')
        return tools

    async def observe(self, label, *, protect=False, at_least=0):
        action = PROTECT if protect else held.SAMPLE
        seq = self.oracle.send(action)
        async with asyncio.timeout(8):
            while True:
                raw = read_observation(self.oracle.directory)
                if raw is not None and raw['seq'] == seq:
                    require(not raw['rejections'] and raw['appliedActions'][-1] == action, 'fixture command was refused')
                    key_state = raw.get('keyboard')
                    capture = raw.get('composedCapture')
                    if (capture and (key_state is None or key_state['sibling']['topology'] is not None)
                            and len((key_state if key_state is not None else capture)['packets']) >= at_least):
                        break
                await asyncio.sleep(.025)
        _, other = await self.decoy.bracket()
        _, _, handle = identity(raw)
        hwnd = int(handle)
        read = self.desktop.user.GetWindowDisplayAffinity
        read.argtypes, read.restype = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD)), wintypes.BOOL
        affinity = wintypes.DWORD()
        require(read(hwnd, ctypes.byref(affinity)), 'Windows did not disclose fixture capture affinity')
        other_hwnd = int(other['handle'])
        require(self.desktop.owner(other_hwnd) == other['pid'] and other_hwnd != hwnd, 'wrong live decoy HWND')
        geometry, _ = window_geometry(hwnd, other_hwnd)
        witness = {
            'owner': self.desktop.owner(hwnd), 'foreground': self.desktop.foreground(),
            'pressed': held.pressed(self.desktop), 'affinity': affinity.value, 'geometry': list(geometry),
        }
        if key_state is not None:
            witness['siblingOwner'] = self.desktop.owner(int(key_state['sibling']['hwnd']))
        report = {'fixture': raw, 'desktop': witness, 'files': artifact_files(self.oracle.directory.parent),
                  'foregroundEvents': self.events}
        self.events = []
        witness_log(self.oracle.directory, label, report, next_request=self.wire.next_id)
        witness_log(self.decoy.directory, label, other, next_request=self.wire.next_id)
        self.last = report
        return report, other

    def raster(self, reply):
        meta, _ = raster_metadata(reply)
        media = []
        for role in ('raw', 'crop'):
            _, data = retained_raster(meta[f'{role}_path'], self.oracle.directory.parent, 'PNG')
            (self.output / f'{role}.png').write_bytes(data)
            media.append(data)
        return media


class Replay:
    def __init__(self, wire, target, decoy, output):
        requests, responses, cancelled = exchanges(wire, sequential=True)
        require(not cancelled, 'a reply was lost or cancelled in the refused-action journey')
        active = dropwhile(lambda pair: pair[1]['method'] != 'tools/call', requests.items())
        self.pending = ((request, responses[ident]) for ident, request in active)
        self.next = next(self.pending)
        self.journals = (iter(target), iter(decoy))
        self.output = output
        self.origins = {}
        self.sequence = 0

    def take(self, method, params):
        if self.next is None:
            raise ValueError(f'missing original {method} request')
        request, response = self.next
        require(request['method'] == method and request['params'] == params, 'original method or arguments differ from the composed journey')
        self.next = next(self.pending, None)
        self.origins.setdefault(params.get('name', method), []).append(request['id'])
        return request, response

    async def call(self, name, arguments=None):
        args = arguments or {}
        request, response = self.take('tools/call', {'name': name, 'arguments': args})
        return Call(name, args, request, response)

    async def guarded_call(self, name, arguments):
        return await self.call(name, arguments)

    async def catalog(self):
        tools, params, cursors = {}, {}, set()
        while True:
            _, response = self.take('tools/list', params)
            result = response['result']
            for tool in result['tools']:
                require(tool['name'] not in tools, 'duplicate wheel capability descriptor')
                tools[tool['name']] = tool
            cursor = result.get('nextCursor')
            if cursor is None:
                return tools
            require(isinstance(cursor, str) and cursor not in cursors, 'invalid wheel catalog cursor')
            cursors.add(cursor)
            params = {'cursor': cursor}

    async def observe(self, label, *, protect=False, at_least=0):
        if self.next is None:
            raise ValueError(f'{label}: no next original request')
        next_id = self.next[0]['id']
        first, second = (next(journal, None) for journal in self.journals)
        if first is None or second is None or any(row['label'] != label or row['nextRequest'] != next_id for row in (first, second)):
            raise ValueError(f'{label}: absent, duplicated or wrong original wire bracket')
        self.sequence += 1
        target, decoy = first['observation'], second['observation']
        action = PROTECT if protect else held.SAMPLE
        report = target['fixture']
        require(report['seq'] == decoy['seq'] == decoy['sampledSeq'] == self.sequence and not report['rejections']
                and report['appliedActions'][-1:] == [action] and len(keyboard(target)['packets']) >= at_least,
                f'{label}: stale or refused independent sample')
        return target, decoy

    def raster(self, _reply):
        return [(self.output / f'{role}.png').read_bytes() for role in ('raw', 'crop')]

    async def finish(self):
        stopped = await self.call('stop_debug')
        require(not stopped.error and stopped.envelope['state'] == 'idle' and self.next is None
                and all(next(journal, None) is None for journal in self.journals),
                'extra or missing operations or witnesses at original session retirement')


async def journey(channel, fixture, directory, framework, profile, side):
    primary, wpf = profile == 'primary', framework == 'wpf'
    env = {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_COMPOSED_CAPTURE': '1'}
    if wpf:
        env.update(NATIVE_DISCOVERY_SCOPED_KEYS='1', NATIVE_DISCOVERY_SCOPED_KEYS_BOUNDARY='1')
    start = await channel.call('start_debug', dict(program=str(fixture), cwd=str(fixture.parent),
                               pre_build=False, stop_at_entry=False, stealth_mode=False, env=env))
    require(not start.error and start.body.get('success') is True, 'installed peer did not launch the owned fixture')
    initial, initial_decoy = await channel.observe('original')
    owner = identity(initial['fixture'])
    sample_contract(initial, initial, physical=())
    require(not initial['files'] and not keyboard(initial)['packets'], 'receiver did not start with empty input and capture histories')
    bound = await channel.call('get_debug_state')
    require(not bound.error and bound.body.get('debuggeePid') == owner[0], 'the selected session does not own the fixture')

    async def sample(label, *, physical=(), protected=False, protect=False, at_least=0):
        receiver, decoy = await channel.observe(label, protect=protect, at_least=at_least)
        sample_contract(initial, receiver, physical=physical, affinity=0x11 if protected else 0)
        check_decoy(owner, initial_decoy, decoy)
        return receiver, decoy

    selected = await channel.call('ui_switch_window', WINDOW)
    if primary:
        require(switch_facts(selected).get('title') == TITLES['main'], 'the original HWND was not explicitly selected')
    else:
        require(SWITCH_REASON in (selected.error or ''), 'bridge-less switch lost the released refusal')
    current, _ = await sample('selected')
    if not primary:
        check_packets(initial, current, [])
    if wpf:
        closed = await channel.call(FIND, keys.CHILD_SELECTOR)
        if primary:
            keys.check_menu_closed(closed, keyboard(current))
        else:
            require(FIND_MISSING_REASON in (closed.error or '') and not keyboard(current)['submenuOpen'],
                    'bridge-less search did not refuse the closed submenu')
        before, _ = await sample('popup-closed')
        if not primary:
            check_packets(current, before, [])
        enter = await channel.call(keys.TOOL, keys.arguments(keys.MENU_SELECTOR, ['ENTER']))
        opened, _ = await sample('popup-enter')
        if primary:
            keys.check_menu_enter(enter, keyboard(before), keyboard(opened))
            keys.check_menu_child(await channel.call(FIND, keys.CHILD_SELECTOR))
            menu, _ = await sample('popup-child')
            invoke = await channel.call('ui_invoke', keys.CHILD_SELECTOR)
            current, _ = await sample('popup-invoked')
            keys.check_menu_invoke(invoke, keyboard(menu), keyboard(current))
        else:
            backend_refusal(enter, side)
            require(keyboard(opened) == keyboard(before), 'bridge-less Enter changed the owned popup or effect history')
            current = opened

    editor_name = {'name': 'Owned keyboard editor', 'control_type': 'Edit'}
    fallback_editor = {**EDITOR, 'control_type': 'Edit', 'root_id': ROOT_ID}
    lookup = await channel.call(FIND, {**EDITOR, **editor_name} if primary else fallback_editor)
    require(not lookup.error and lookup.body.get('found', not primary) is True and
            lookup.body.get('name') == editor_name['name']
            and lookup.body.get('automationId') == keys.EDITOR,
            'the selected window did not resolve the exact named editor')
    focused = await channel.call(FOCUS, editor_name if primary else fallback_editor)
    require(not focused.error and focused.body.get('focused') is True, 'the installed tool did not accept editor focus')
    focus, _ = await sample('editor-focus')
    expect_focus(focus)
    check_packets(current, focus, [])

    hold = await channel.call(held.HOLD, CHORD)
    owed = held.CTRL if primary else ()
    pressed, _ = await sample('ctrl-held', physical=owed,
                              at_least=len(keyboard(focus)['packets']) + int(primary))
    expect_focus(pressed)
    check_packets(focus, pressed, [held.CTRL_DOWN] if primary else [])
    if primary:
        require(not hold.error and hold.body == {'held': True, **CHORD}, 'the installed modifier hold did not claim Ctrl')
    else:
        backend_refusal(hold, side)
    rejected = await channel.guarded_call(keys.TOOL, keys.arguments(EDITOR, ['F8', INVALID_KEY]))
    refused, _ = await sample('refused-while-held', physical=owed)
    expect_focus(refused)
    check_packets(pressed, refused, [])
    require(not refused['foregroundEvents'], 'the refused action changed foreground')
    require(not rejected.error and rejected.body == {'status': 'FAIL', 'reason': 'unknown key', 'invalid_key': INVALID_KEY,
                                                    'sent_count': 0, 'final_held_modifiers': []},
            'the refused action did not confirm that no valid prefix was sent')
    ledger = await channel.call(held.GET)
    require(not ledger.error and ledger.body == {'modifiers': ['ctrl'] if primary else []}, 'refusal changed the owned modifier ledger')
    release = await channel.call(held.RELEASE, CHORD)
    released, _ = await sample('ctrl-released', at_least=len(keyboard(refused)['packets']) + int(primary))
    expect_focus(released)
    check_packets(refused, released, [held.CTRL_UP] if primary else [])
    if primary:
        require(not release.error and release.body == {'released': True, 'modifiers': []}, 'release did not clear owned Ctrl')
    else:
        backend_refusal(release, side)
    cleared = await channel.call(held.GET)
    require(not cleared.error and cleared.body == {'modifiers': []}, 'the final modifier ledger was not empty')

    args = raster_arguments(released)
    permitted = await channel.guarded_call(SCREEN, args)
    cropped, _ = await sample('permitted-crop')
    check_packets(released, cropped, [])
    if primary:
        check_crop(permitted, released, *channel.raster(permitted), side=side)
        require(cropped['files'] and not cropped['foregroundEvents'], 'permitted capture did not retain its raster without activation')
    else:
        check_capture_refusal(permitted, released, cropped, side=side, primary=False, protected=False)
    protected, _ = await sample('protected-before', protected=True, protect=True)
    require(cropped['files'] == protected['files'], 'activating fixture protection wrote a raster')
    check_packets(cropped, protected, [])
    if side == 'candidate':
        # An absent bridge cannot reach the guarded route. Keep this distinct from Windows policy denial.
        refusal = await channel.guarded_call(SCREEN, dict(args, compositor_fallback=True))
        final, final_decoy = await sample('protected-after', protected=True)
        check_capture_refusal(refusal, protected, final, side=side, primary=primary, protected=True)
    else:
        tools = await channel.catalog()
        expected = frozen('catalog')['catalog']['tools'][SCREEN]['inputSchema']['properties']
        require(tools[SCREEN]['inputSchema']['properties'] == expected and 'compositor_fallback' not in expected,
                'the installed wheel did not demonstrate the frozen guarded-capture limitation')
        final, final_decoy = await sample('protected-after', protected=True)
        require(protected['files'] == final['files'], 'wheel capability probe wrote protected pixels')
    expect_focus(final)
    check_packets(protected, final, [])
    return owner, final_decoy, final


def read_samples(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]


async def capture_cell(prepared, debugger, root, *, framework, profile, side, fixture, entry, bridge):
    name = f'{profile}-{framework}-{side}'
    label = name.removeprefix('primary-')
    workspace, output = prepared.work / 'composed' / name, root / name
    output.mkdir()
    proof = {}
    result = None
    live = None

    async def observe(wire, program, directory, decoy, observed_framework, observed_side):
        nonlocal result, live
        require((observed_framework, observed_side, program) == (framework, side, fixture), 'different installed cell')
        with DesktopWitness() as desktop:
            live = Live(wire, directory, decoy, desktop, output)
            result = await journey(live, program, directory, framework, profile, side)

    def record_retirement():
        # A bad reply after key-down still needs an independent retirement sample.
        with DesktopWitness() as desktop:
            retired = {'pressed': held.pressed(desktop), 'files': artifact_files(workspace) if workspace.is_dir() else {}}
            if live is not None and live.last is not None:
                _, _, original = identity(live.last['fixture'])
                retired['receiverOwner'] = desktop.owner(int(original))
            if result is not None:
                retired['decoyOwner'] = desktop.owner(int(result[1]['handle']))
        save(output / 'retirement.json', retired)
        return retired

    paths = fixture, entry, bridge, debugger, prepared.fixture_runtime
    try:
        await capture_side(side, framework, paths, workspace, output, proof, profile, journey=observe,
                           tools=TOOLS, decoy_environment={'NATIVE_DISCOVERY_SCOPED_KEYS': '1'} if framework == 'wpf' else None)
    except BaseException as error:
        try:
            record_retirement()
        except Exception as retirement_error:
            raise error from retirement_error
        raise
    retired = record_retirement()
    process_file = output / f'{label}-processes.json'
    processes = load(process_file)
    require(drained(processes), 'peer or decoy did not retire after EOF')
    files = {role: output / f'{label}-{suffix}' for role, suffix in (
        ('wire', 'wire.json'), ('receiver', 'fixture-witnesses.jsonl'), ('decoy', 'decoy-witnesses.jsonl'),
        ('processes', 'processes.json'), ('finalReceiver', 'observation.json'), ('finalDecoy', 'decoy.json'),
    )}
    replay = Replay(load(files['wire']), read_samples(files['receiver']), read_samples(files['decoy']), output)
    observed = await journey(replay, fixture, workspace / 'fixture', framework, profile, side)
    await replay.finish()
    require(observed == result, 'replayed originals differ from the recorded journey')
    owner, other, final = observed
    peer, decoy = processes['peer'], processes['decoy']
    require_process(peer, peer['pid'], entry)
    debugger_pids = {item['pid'] for item in peer['inventory'] if Path(item['imagePath']) == debugger}
    receivers = [item for item in peer['inventory'] if item['pid'] == owner[0]]
    require(len(receivers) == 1 and Path(receivers[0]['imagePath']) in (fixture.with_suffix('.exe'), prepared.fixture_runtime)
            and decoy['pid'] == other['pid'] and owner[0] != other['pid'],
            'cleanup did not cover the original receiver and independent decoy')
    require_process(peer, owner[0], receivers[0]['imagePath'], birth_ticks=owner[1], parents=debugger_pids)
    require_process(decoy, other['pid'], fixture.with_suffix('.exe'), birth_ticks=other['processStartTicks'])
    check_retirement(owner, other, load(files['finalReceiver']), load(files['finalDecoy']), retired)
    files['retirement'] = output / 'retirement.json'
    if profile == 'primary':
        files.update(raw=output / 'raw.png', crop=output / 'crop.png')
    if side == 'candidate':
        files['setup'] = output / f'{label}-setup.json'
    return {'files': {key: path.relative_to(root).as_posix() for key, path in files.items()},
            'requestIds': replay.origins, 'receiver': {'pid': owner[0], 'birth': owner[1], 'hwnd': int(owner[2])},
            'decoy': {'pid': other['pid'], 'birth': other['processStartTicks'], 'hwnd': int(other['handle'])},
            'protectedAffinity': final['desktop']['affinity'],
            **({'guardedCaptureLimitation': NO_PROTECTION} if side == 'reference' else {}),
            **({'popupFixtureLimitation': NO_MENU_FIXTURE} if framework != 'wpf' else {})}


def capture_composed(prepared: PreparedPair, debugger: Path, output: Path, *, fallback_only: bool = False) -> dict:
    """Capture and replay AC-006-2 beneath the existing hosted prepared-pair boundary."""
    boundary = prepared.boundary
    require((boundary['card'], boundary['platform']) == (CARD, PLATFORM), 'wrong composed qualification')
    require_runner(boundary['sourceSha'])
    scratch, output = prepared.scratch, output.resolve()
    require(output != scratch and output.is_relative_to(scratch), 'composed evidence outside the owned run scratch')

    def checked(path, digest, label):
        file = staged_file(Path(path), scratch, label)
        require(sha256(file) == digest, f'prepared {label} changed')
        return file

    debugger = staged_file(debugger, scratch, 'stock debugger')
    require(debugger.name == STOCK[PLATFORM][2], 'wrong stock debugger executable')
    checked(prepared.fixture_runtime, prepared.record['fixtureRuntime']['sha256'], 'fixture runtime')
    checked(prepared.package, prepared.identity['packageSha256'], 'native package')
    checked(prepared.wheel['path'], DIGEST, 'released wheel')
    entry = checked(prepared.wheel['entry'], prepared.wheel['entrySha256'], 'released entry')
    bridge = checked(prepared.reference_bridge['path'], prepared.reference_bridge['sha256'], 'released bridge')
    fixtures = {}
    for framework in FRAMEWORKS:
        record = prepared.fixtures[framework]
        fixture = checked(record['dll'], record['dllSha256'], f'{framework} fixture')
        require(checked(record['exe'], record['exeSha256'], f'{framework} apphost') == fixture.with_suffix('.exe'),
                'wrong prepared fixture apphost')
        fixtures[framework] = fixture
    profiles = {'primary': prepared.primary, 'fallback': prepared.fallback}
    installs = {}
    for name, profile in profiles.items():
        attached = attachment_identity(profile.root, prepared.identity['members'], parked_bridge=profile.parked)
        require(profile.name == name and attached['host'] == str(profile.host)
                and attached['bridge'] == (str(profile.bridge) if name == 'primary' else None)
                and (profile.bridge is not None) == (name == 'primary'), 'wrong composed profile installation')
        installs[name] = attached
    output.mkdir()
    stamp = {key: boundary[key] for key in ('card', 'platform', 'sourceSha', 'runId', 'attempt', 'jobId')}
    save(output / 'inputs.json', {**stamp, 'fixtureRuntime': prepared.record['fixtureRuntime'],
                                 'fixtures': {key: prepared.fixtures[key] for key in fixtures}, 'wheel': prepared.wheel,
                                 'referenceBridge': prepared.reference_bridge, 'profiles': installs,
                                 'packageSha256': prepared.identity['packageSha256'], 'debugger': str(debugger),
                                 'debuggerSha256': sha256(debugger)})
    actual, reference = {}, {}
    for name, profile in profiles.items():
        if fallback_only and name != 'fallback':
            continue
        for framework, fixture in fixtures.items():
            key = f'{name}-{framework}'
            for side, installed, selected_bridge, cells in (
                ('reference', entry, bridge if name == 'primary' else None, reference),
                ('candidate', profile.host, profile.bridge, actual),
            ):
                cells[key] = asyncio.run(capture_cell(prepared, debugger, output, framework=framework, profile=name,
                                                       side=side, fixture=fixture, entry=installed, bridge=selected_bridge))
    wire_cells = {key: {'wire': cell['files']['wire'], 'requestIds': cell['requestIds']} for key, cell in actual.items()}
    result = {'request': {'inputs': 'inputs.json', 'cells': wire_cells}, 'reference': reference, 'actual': actual}
    if fallback_only:
        return result
    return {'id': CASES[1], 'status': 'PRODUCT_WORKS',
            'observed': 'Selected owned HWNDs, WPF popup Enter, modifier refusal and release, physical crops and guarded capture refusal',
            **result}
