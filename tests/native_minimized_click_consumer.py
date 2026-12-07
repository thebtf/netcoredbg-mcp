"""Compare one click per launch mode on the original minimized WPF window."""

import asyncio
import json
from ctypes import wintypes
from zipfile import ZipFile

from .installed_python_reference import DIGEST
from .native_replacement_verify import sha256
from .native_window_read_pair import drained

from .native_physical_click_consumer import SIGNATURE, DesktopWitness, require_delivery, require_no_delivery
from .native_pointer_witness_check import command, delta
from .native_provider_evidence import original_tool_pairs
from .native_window_discovery_consumer import Call, DecoyOracle, Oracle, Recorder, call, require, wait_for_phase, witness_log

CASE = 'minimized-click'
CORRECTIVE_CASE = 'minimized-click-corrective'
TOOL = 'ui_click_at'
ORIGINAL_ARTIFACT = 16091914244
ORIGINAL_SHA256 = 'ba61f06b7d363e9e752f0836966c8e5c8835464d2a9e2a593eb24f8a38c61c25'
MODES = ('stealth', 'ordinary')


def receipt_key(label):
    return 'minimized-click/stealth' if label == 'stealth' else 'tool:' + TOOL


def identity(row, handle):
    return row['pid'], row['processStartTicks'], int(row[handle])


def require_minimized(normal_sample, minimized_sample, decoy):
    normal, initial = normal_sample['receiver'], normal_sample['desktop']
    minimized, iconic = minimized_sample['receiver'], minimized_sample['desktop']
    pid, birth, hwnd = identity(normal, 'hwnd')
    own = [hwnd, pid]
    foreign_pid, foreign_birth, foreign_hwnd = identity(decoy, 'handle')
    other = [foreign_hwnd, foreign_pid]
    require(pid > 0 and int(birth) > 0 and hwnd > 0 and identity(minimized, 'hwnd') == (pid, birth, hwnd)
            and initial['window'] == iconic['window'] == own, 'the original HWND lifetime was not preserved')
    require(foreign_pid > 0 and foreign_pid != pid and foreign_hwnd > 0 and foreign_hwnd != hwnd and
            int(foreign_birth) > 0 and identity(decoy['pointer'], 'hwnd') == (foreign_pid, foreign_birth, foreign_hwnd) and
            decoy['visible'] is True and decoy['pointer']['seq'] == decoy['sampledSeq'], 'wrong independent decoy')
    require((normal['seq'], minimized['seq']) == (1, 2) and decoy['sampledSeq'] > 0, 'stale fixture snapshots')
    require(initial['iconic'] is normal['iconic'] is False and normal['windowState'] == 'Normal' and
            iconic['iconic'] is minimized['iconic'] is True and minimized['windowState'] == 'Minimized',
            'fixture state and independent IsIconic did not prove minimization')
    point = normal['buttonPoint']
    rect = decoy['rect']
    require(isinstance(point, dict) and point.keys() == {'x', 'y'} and all(type(v) is int for v in point.values()) and
            initial['hit'] == own and iconic['hit'][0] not in (hwnd, foreign_hwnd) and
            rect['width'] > 0 and rect['height'] > 0 and not (rect['x'] <= point['x'] < rect['x'] + rect['width'] and
            rect['y'] <= point['y'] < rect['y'] + rect['height']), 'saved normal button point was missing or overlapped the decoy')
    require(iconic['foreground'] == other and int(minimized['foregroundHwnd']) == foreign_hwnd and
            decoy['activationAllowed'] is True and initial['leftDown'] is iconic['leftDown'] is False,
            'the independent decoy did not own foreground before the click, or the left button was held')
    require(normal['buttonClicks'] == 0, 'target was already clicked before the comparison')
    require_no_delivery(normal, minimized)
    return point


def observe_click(target, decoy, calls, *, side, stealth):
    normal_sample, minimized_sample, after_sample = target
    normal, minimized, after = (mark['receiver'] for mark in target)
    initial, settled = normal_sample['desktop'], after_sample['desktop']
    first, last = decoy
    point = require_minimized(normal_sample, minimized_sample, first)
    pid, birth, hwnd = identity(normal, 'hwnd')
    own = [hwnd, pid]
    foreign_pid, foreign_birth, foreign_hwnd = identity(first, 'handle')
    other = [foreign_hwnd, foreign_pid]
    require(identity(after, 'hwnd') == (pid, birth, hwnd) and settled['window'] == own,
            'the original HWND lifetime was not preserved')
    require(after['seq'] == 3 and settled['leftDown'] is False, 'stale final snapshot or held left button')
    require(identity(last, 'handle') == identity(last['pointer'], 'hwnd') == (foreign_pid, foreign_birth, foreign_hwnd) and
            last['visible'] is True and last['rect'] == first['rect'] and
            last['pointer']['seq'] == last['sampledSeq'] == first['sampledSeq'] + 1, 'stale or substituted independent decoy')
    require(all(first['events'][key] == last['events'][key] for key in ('key', 'mouse', 'invoke')) and
            first['pointer']['buttonClicks'] == last['pointer']['buttonClicks'], 'the decoy received input')
    require(not any(row['kind'] != 'move' or row['signature'] == SIGNATURE
                    for row in delta(first['pointer'], last['pointer'])), 'the decoy received a pointer action')

    require(len(calls) == 1 and calls[0]['request']['params'] == {'name': TOOL, 'arguments': point},
            'expected exactly one public click at the saved point and no intervening public actions')
    pair = calls[0]
    require(type(pair['request']['id']) is int and pair['response']['id'] == pair['request']['id'],
            'click reply was not bound to its original request')
    reply = Call(TOOL, point, pair['request'], pair['response'])
    if reply.error:
        require(side == 'candidate', f'frozen click refused: {reply.error}')
        require('unknown' not in reply.error.lower() and settled['iconic'] is after['iconic'] is True and
                after['windowState'] == 'Minimized' and settled['foreground'] == other and
                int(after['foregroundHwnd']) == foreign_hwnd, 'candidate refusal had an uncertain or changed outcome')
        require_no_delivery(minimized, after)
        return {'outcome': 'refused-without-input', 'foregroundAfter': 'decoy'}

    require(reply.body == {'clicked': True, 'position': point}, f'wrong public click result: {reply.body}')
    require(settled['iconic'] is after['iconic'] is False and after['windowState'] == 'Normal' and
            settled['hit'] == own and after['buttonPoint'] == point and settled['client'] == initial['client'] and
            settled['dpi'] == initial['dpi'], 'the original receiver and normal client geometry were not restored')
    expected = other if stealth else own
    require(settled['foreground'] == expected and int(after['foregroundHwnd']) == expected[0],
            'wrong foreground disposition after restoration')
    require_delivery(minimized, after, point, client=tuple(initial['client']), dpi=initial['dpi'])
    return {'outcome': 'restored-and-clicked', 'foregroundAfter': 'decoy' if stealth else 'target'}


def replay(fixture, decoy, pairs, *, side):
    def entry(rows, label):
        hits = [row for row in rows if row['label'] == label]
        require(len(hits) == 1, f'missing or duplicate {label} receiver observation')
        return hits[0]['observation'], hits[0]['nextRequest']

    clicks = {i: pair for i, pair in pairs.items() if pair['request']['params']['name'] == TOOL}
    require(len(clicks) == len(MODES), 'extra or missing minimized coordinate click request')
    verified = {}
    for label in MODES:
        normal, ident = entry(fixture, f'{label}/normal')
        minimized, immediately_before = entry(fixture, f'{label}/minimized')
        after, immediately_after = entry(fixture, f'{label}/after')
        first, before_foreign = entry(decoy, f'{label}/before')
        last, after_foreign = entry(decoy, f'{label}/after')
        require(ident == immediately_before == before_foreign and immediately_after == after_foreign == ident + 1
                and ident in clicks, 'receiver observations did not bracket the original click request')
        pair = clicks.pop(ident)
        facts = observe_click((normal, minimized, after), (first, last), [pair], side=side, stealth=label == 'stealth')
        verified[receipt_key(label)] = {'calls': [pair], 'facts': facts}
    return verified


def retained_reference(archive, stamp):
    require(sha256(archive) == ORIGINAL_SHA256, 'wrong original minimized-click archive digest')
    with ZipFile(archive) as source:
        require(source.testzip() is None, 'damaged original minimized click archive')
        identity = json.loads(source.read('identity.json'))
        expected = {'runId': 47891842974, 'attempt': 1, 'jobId': 146883902931, 'card': 'NCD-031',
                    'journey': CASE, 'productStatus': 'NOT_QUALIFIED', 'wheelSha256': DIGEST,
                    'requestedProfiles': ['primary'], 'requestedReferenceFrameworks': ['wpf'],
                    'sourceSha': 'bd656030b7bf4c13008d06b5ea643c3725a12a53',
                    'stockDebuggerSha256': stamp['stockDebuggerSha256']}
        require(all(identity.get(key) == value for key, value in expected.items()), 'wrong original minimized-click run identity')
        prefix = 'wpf-reference-'
        require(drained(json.loads(source.read(prefix + 'processes.json'))), 'original wheel process cleanup was not confirmed')
        fixture = list(map(json.loads, source.read(prefix + 'fixture-witnesses.jsonl').splitlines()))
        decoy = list(map(json.loads, source.read(prefix + 'decoy-witnesses.jsonl').splitlines()))
        pairs = original_tool_pairs(json.loads(source.read(prefix + 'wire.json')))
        reference = replay(fixture, decoy, pairs, side='reference')
        require([reference[receipt_key(label)]['calls'][0]['request']['id'] for label in MODES] == [5, 9] and
                reference == json.loads(source.read(f'primary-{CASE}-reference.json')),
                'original wheel requests and witness receipts differ')
        return {'archiveId': ORIGINAL_ARTIFACT, 'archiveSha256': ORIGINAL_SHA256, 'identity': identity, 'modes': reference}


def compare_correction(candidate, reference):
    require(candidate.keys() == reference.keys() == {receipt_key(label) for label in MODES},
            'missing corrective or original launch mode')
    for key in candidate:
        live, original = candidate[key], reference[key]
        require(live['facts'] == original['facts'] and live['facts']['outcome'] == 'restored-and-clicked' and
                live['calls'][0]['request']['params'] == original['calls'][0]['request']['params'],
                f'{key}: candidate did not reproduce the original minimized click and foreground disposition')
    return candidate


async def journey(wire, fixture, directory, decoy_dir, framework, side):
    require(framework == 'wpf' and directory != decoy_dir, 'wrong minimized click fixture cell')
    recorder = Recorder(framework, side, 'primary')
    decoy = DecoyOracle(decoy_dir)
    with DesktopWitness() as desktop:
        is_iconic = desktop.user.IsIconic
        is_iconic.argtypes, is_iconic.restype = (wintypes.HWND,), wintypes.BOOL
        for stealth in (True, False):
            label = 'stealth' if stealth else 'ordinary'
            root = directory / 'stealth' if stealth else directory
            root.mkdir(exist_ok=True)
            started = await call(wire, 'start_debug', {'program': str(fixture), 'cwd': str(fixture.parent),
                                 'env': {'NATIVE_DISCOVERY_POINTER': '1', 'NATIVE_DISCOVERY_ORACLE_DIR': str(root),
                                         'NATIVE_DISCOVERY_PHYSICAL_CLICK_BACKGROUND': '1',
                                         'NATIVE_DISCOVERY_MINIMIZED_CLICK': '1'},
                                 'pre_build': False, 'stop_at_entry': False, 'stealth_mode': stealth})
            require(not started.error and started.body.get('success') is True, 'could not launch the pointer receiver')
            bound = await wait_for_phase(Oracle(root), 'main', required=('main',), next_request=wire.next_id)
            hwnd = int(bound['windows']['main']['hwnd'])
            pid, birth = bound['pid'], bound['started']
            witness_log(directory, f'{label}/launch', {'pid': pid, 'processStartTicks': birth, 'hwnd': hwnd},
                        next_request=wire.next_id)
            tree = await call(wire, 'ui_get_window_tree', {'max_depth': 1, 'max_children': 2})
            require(not tree.error, 'could not connect the installed primary route to the normal target')

            async def sample(seq, action, mark, point=None):
                command(root, seq, action)
                async with asyncio.timeout(10):
                    while True:
                        try:
                            row = json.loads((root / 'pointer.json').read_bytes())
                            if row.get('seq') == seq:
                                break
                        except (FileNotFoundError, PermissionError):
                            pass
                        await asyncio.sleep(.05)
                require(identity(row, 'hwnd') == (pid, birth, hwnd), 'the sample did not come from the launched HWND lifetime')
                point = row['buttonPoint'] if point is None else point
                require(isinstance(point, dict), 'the fixture did not publish its normal button point')
                foreground = desktop.foreground()
                iconic = bool(is_iconic(hwnd))
                client, dpi = (None, row['dpi']) if iconic else desktop.local(hwnd, point)
                reading = {'receiver': row, 'desktop': {'window': [hwnd, desktop.owner(hwnd)], 'iconic': iconic,
                           'hit': list(desktop.hit(point)), 'foreground': [foreground, desktop.owner(foreground)],
                           'leftDown': desktop.left_down(), 'client': list(client) if client is not None else None, 'dpi': dpi}}
                witness_log(directory, f'{label}/{mark}', reading, next_request=wire.next_id)
                return reading

            normal = await sample(1, 'pointer-sample', 'normal')
            point = normal['receiver']['buttonPoint']
            _, first = await decoy.bracket()
            witness_log(decoy_dir, f'{label}/before', first, next_request=wire.next_id)
            minimized = await sample(2, 'pointer-minimize', 'minimized', point)
            dispatch = wire.next_id
            require_minimized(normal, minimized, first)
            require(started.request['id'] + 1 == tree.request['id'] == dispatch - 1,
                    'unexpected public request before the minimized click')
            reply = await call(wire, TOOL, point)
            await asyncio.sleep(.15)
            after = await sample(3, 'pointer-sample', 'after', point)
            _, last = await decoy.bracket()
            witness_log(decoy_dir, f'{label}/after', last, next_request=wire.next_id)
            calls = [pair for ident, pair in original_tool_pairs(wire.frames).items()
                     if tree.request['id'] < ident < wire.next_id]
            require(reply.request['id'] == dispatch, 'the click did not use the bracketed request ID')
            facts = observe_click((normal, minimized, after), (first, last), calls, side=side, stealth=stealth)
            key = receipt_key(label)
            recorder.record(key, f'{label} minimized-window coordinate click with receiver evidence', facts, [reply])
            if stealth:
                stopped = await call(wire, 'stop_debug', {})
                require(not stopped.error, 'could not stop the stealth pointer receiver')
                async with asyncio.timeout(3):
                    while desktop.owner(hwnd) == pid:
                        await asyncio.sleep(.05)
    return recorder
