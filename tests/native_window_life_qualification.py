"""Capture and replay owned window and focus operations on installed peers."""
import asyncio
import json
import os
import re
import sys
from collections import deque
from functools import partial
from pathlib import Path

from .installed_python_reference import DIGEST, RELEASE
from .native_foreground_consumer import (
    MAINTAINED,
    classify,
    compare_foreground,
    confirmed_guarded_refusal,
    maintained_install,
    native_receipt,
    provider_root,
)
from .native_replacement_verify import check_equal, frozen, identity, load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_consumer import (
    TITLES, Call, DecoyOracle, Oracle, Recorder, call, nested_selector, read_observation, require_fresh_pair, state,
    switch_facts, witness_log,
)
from .native_window_discovery_runner import capture_side
from .native_window_focus_consumer import framework_focus, framework_focus_arguments
from .native_window_focus_consumer import journey as reads
from .native_window_read_pair import compare_pair, drained, run
from .native_window_state_consumer import (
    FRAMEWORK_GEOMETRY, FRAMEWORK_STATES, framework_close, framework_effect, require_retained_modal,
)
from .native_window_state_consumer import TOOLS as STATES
from .native_window_state_consumer import journey as states
from .native_window_state_consumer import snapshot

READS = ('ui_focus', 'ui_get_focused_element')
CONTROLS = (*STATES, 'ui_set_focus', *FRAMEWORK_GEOMETRY, 'ui_close_window')
FRONT = ('ui_bring_to_front',)
TOOLS = (*READS, *CONTROLS, *FRONT)
STAGES = ('reads', 'controls', 'foreground', 'foreground-denial')
CASES = ('AC-029-1', 'AC-029-2')

FRAMEWORK_FIXTURES = {'winforms': 'SmokeTestApp.dll', 'avalonia': 'AvaloniaSmokeApp.dll'}
BACKENDS = ('primary', 'fallback')
FRAMEWORK_JOURNEYS = {'framework-controls': (*READS, *CONTROLS), 'framework-foreground': FRONT}
MODAL_SWITCH = {'name': 'ui_switch_window', 'arguments': {'name': TITLES['modal']}}
SELECTED_MODAL_CLOSE = 'tool:ui_close_window/selected-modal'
SELECTED_CLOSE_EXPECTATION = 'released-selection-refusal/native-selected-close'
FRAMEWORK_CASES = {
    (framework, profile, journey, operation): (
        'maintained-foreground' if operation in FRONT else
        'released-refusal' if profile == 'fallback' and operation not in ('ui_set_focus', 'ui_get_focused_element') else
        'released-title-refusal' if operation == 'ui_close_window' else
        'released-supported'
    )
    for framework in FRAMEWORK_FIXTURES for profile in BACKENDS
    for journey, operations in FRAMEWORK_JOURNEYS.items() for operation in operations
}
FRAMEWORK_EXCLUSIONS = {
    ('framework-foreground-denial', 'ui_bring_to_front'): {
        'appliesTo': 'OS denial, once per backend',
        'basis': 'The maintained foreground request uses the same process-owned HWND and Win32 SetForegroundWindow '
                 'on each framework. The WPF held-lock scenario proves the framework-independent negative branch; '
                 'the WinForms and Avalonia cells still require their own positive interaction.',
        'source': f'{MAINTAINED}:src/netcoredbg_mcp/ui/foreground.py',
        'originals': 'raw/foreground-denial',
    },
    ('framework-controls', 'positive WindowPattern/TransformPattern and focus assertion on fallback'): {
        'appliesTo': 'bridge-less refusal only',
        'basis': 'The released pywinauto backend provides no WindowPattern or TransformPattern operations, and '
                 'ui_focus cannot safely prove containment on that backend. Each refusal still requires a reply '
                 'and unchanged original receiver.',
        'source': [f'{RELEASE}:src/netcoredbg_mcp/ui/pywinauto_backend.py',
                   f'{RELEASE}:src/netcoredbg_mcp/tools/ui.py'],
        'originals': 'raw/framework-controls',
    },
}


def _stage_journey(stage):
    if stage == 'reads':
        return READS, reads
    if stage.startswith('foreground'):
        return FRONT, partial(states, foreground=True, window_stage=stage)
    return CONTROLS, partial(states, combined=True)


def capture():
    for stage in STAGES:
        tools, handler = _stage_journey(stage)
        run('NCD-029', tools, partial(handler, profile='primary'), fallback=partial(handler, profile='fallback'),
            scope='owned-reads' if stage == 'reads' else 'owned-window-states',
            maintained_foreground=tools == FRONT, qualification_stage=stage)


class FrameworkOracle(Oracle):
    commands = ('snapshot-sample', 'open-modal')


class FrameworkLive:
    def __init__(self, wire, directory, decoy, desktop):
        from ctypes import c_int, wintypes

        self.wire, self.desktop = wire, desktop
        self.oracle, self.decoy = FrameworkOracle(directory), DecoyOracle(decoy)
        for name in ('IsIconic', 'IsZoomed'):
            function = getattr(desktop.user, name)
            function.argtypes, function.restype = (wintypes.HWND,), wintypes.BOOL
        self.minimize = desktop.user.ShowWindow
        self.minimize.argtypes, self.minimize.restype = (wintypes.HWND, c_int), wintypes.BOOL

    async def call(self, operation, args=None):
        return await call(self.wire, operation, args)

    def window(self, hwnd, pid):
        hwnd = int(hwnd)
        require(self.desktop.owner(hwnd) == pid, 'physical window belongs to a different process')
        display = self.desktop.display_sample(hwnd)
        require(display.dpi > 0, 'original window has no DPI')
        visual = 'Minimized' if self.desktop.user.IsIconic(hwnd) else 'Maximized' if self.desktop.user.IsZoomed(hwnd) else 'Normal'
        return {'hwnd': str(hwnd), 'pid': pid, 'state': visual, 'bounds': list(display.bounds), 'dpi': display.dpi}

    async def sample(self, label, roles, action, retired, owner):
        if label == 'before-foreground':
            pid, _, hwnd = owner
            require(self.desktop.owner(int(hwnd)) == pid, 'cannot seed a different window')
            self.minimize(int(hwnd), 6)  # SW_MINIMIZE, initial fixture state only
        seq = self.oracle.send(action)
        settling = label not in ('after-modal-title-refusal', 'after-modal-selection')
        async with asyncio.timeout(25):
            while True:
                raw = read_observation(self.oracle.directory)
                if raw and raw['seq'] == seq:
                    require(not any(row['seq'] == seq for row in raw['rejections']), f'fixture rejected {action}')
                    if not settling or {item['role'] for item in raw['windows']} == set(roles):
                        break
                await asyncio.sleep(.06)
        own = state(raw, required=roles)
        windows = {role: self.window(row['hwnd'], own['pid']) for role, row in own['windows'].items()}
        foreground = self.desktop.foreground()
        witness = {'fixture': raw, 'windows': windows, 'foreground': [foreground, self.desktop.owner(foreground)],
                   'retiredHwnd': retired, 'retired': None if retired is None else self.desktop.owner(int(retired))}
        _, other = await self.decoy.bracket()
        foreign = {'fixture': other, 'window': self.window(other['handle'], other['pid'])}
        for directory, side in ((self.oracle.directory, witness), (self.decoy.directory, foreign)):
            witness_log(directory, label, side, next_request=self.wire.next_id)
        return witness, foreign



class FrameworkReplay:
    def __init__(self, originals, samples, decoys):
        self.calls = deque(originals.values())
        self.samples, self.decoys = deque(samples), deque(decoys)

    async def call(self, operation, args=None):
        row = self.calls.popleft()
        check_equal(row['request']['params'], {'name': operation, 'arguments': args or {}}, 'wrong original framework request')
        return Call(operation, args or {}, row['request'], row['response'])

    async def sample(self, label, _roles, _action, retired, _owner):
        result = []
        for journal in (self.samples, self.decoys):
            require(len(journal) > 0, f'missing original {label} witness')
            row = journal.popleft()
            check_equal((row['label'], row['nextRequest']), (label, self.calls[0]['request']['id']), 'wrong framework receiver bracket')
            result.append(row['observation'])
        check_equal(result[0]['retiredHwnd'], retired, 'wrong framework HWND ownership probe')
        return result

    async def finish(self):
        stopped = await self.call('stop_debug')
        require(stopped.error is None and stopped.envelope.get('state') == 'idle' and
                not (self.calls or self.samples or self.decoys), 'original framework session did not retire at the captured boundary')


async def framework_journey(channel, fixture, directory, framework, side, profile, *, front):
    recorder = Recorder(framework, side, profile)
    started = await channel.call('start_debug', {
        'program': str(fixture), 'cwd': str(fixture.parent), 'pre_build': False, 'stop_at_entry': False,
        'env': {'NATIVE_DISCOVERY_ORACLE_DIR': str(directory), 'NATIVE_DISCOVERY_COMPOSED_CAPTURE': '1'},
        'stealth_mode': False,
    })
    require(started.error is None and started.body.get('success') is True, 'framework fixture launch refused')
    sequence = 0
    lifetimes = []

    async def sample(label, roles=('main',), *, action='snapshot-sample', retired=None):
        nonlocal sequence
        target, decoy = await channel.sample(label, roles, action, retired, lifetimes[0][0] if lifetimes else None)
        own, other = state(target['fixture'], required=roles), decoy['fixture']
        sequence += 1
        identity = own['pid'], own['started'], own['windows']['main']['hwnd']
        foreign_identity = other['pid'], other['processStartTicks'], other['handle']
        require(all(birth.isdigit() for birth in (identity[1], foreign_identity[1]))
                and identity[0] != foreign_identity[0] and foreign_identity[2] not in {v['hwnd'] for v in own['windows'].values()},
                'original fixture and decoy lifetimes were not distinct')
        require(set(target['windows']) == set(roles) and all((target['windows'][r]['pid'], target['windows'][r]['hwnd']) == (identity[0], own['windows'][r]['hwnd']) for r in roles)
                and (decoy['window']['pid'], decoy['window']['hwnd']) == (foreign_identity[0], foreign_identity[2]) and other['role'] == 'decoy' and other['visible'] is True,
                'physical observation did not belong to the independently bound HWNDs')
        require(own['seq'] == other['seq'] == other['sampledSeq'] == sequence and not target['fixture']['rejections']
                and (action == 'open-modal' or target['fixture']['appliedActions'][-1:] == [action]),
                'stale or refused framework receiver sample')
        if not lifetimes:
            lifetimes.append((identity, decoy))
        owner, foreign = lifetimes[0]
        start = foreign['fixture']
        require(identity == owner and all(other[key] == start[key] for key in ('pid', 'processStartTicks', 'handle', 'title', 'visible', 'root', 'marker'))
                and foreign['window'] == decoy['window']
                and all(other['events'][key] == start['events'][key] for key in ('key', 'mouse', 'invoke'))
                and other['childEvents']['mouse'] == start['childEvents']['mouse'], 'decoy samples differ in lifetime, geometry or input')
        editor = target['fixture']['composedCapture']
        require(editor['hwnd'] == identity[2] and not editor['packets'] and editor['text'] == '',
                'editor witness named a different original root or received input')
        return {**target, 'closed': own['closed'], 'editor': editor}

    before = await sample('initial')
    owner, foreign = lifetimes[0]
    require(before['windows']['main']['state'] == 'Normal', 'missing original normal window')
    bound = await channel.call('get_debug_state')
    require(bound.error is None and bound.body.get('debuggeePid') == owner[0], 'the installed session does not own the original fixture')

    if front:
        prior = await sample('before-foreground')
        require(prior['windows']['main']['state'] == 'Minimized' and prior['foreground'][0] != int(owner[2]),
                'the minimized fixture did not relinquish foreground before the public request')
        answer = await channel.call(FRONT[0])
        after = await sample('after-foreground')
        require(answer.error is None and after['windows']['main'] == before['windows']['main'],
                'the request did not restore the original receiver and geometry')
        handles = {owner[2]: 'main'}

        def focus(row):
            hwnd, pid = row['foreground']
            return {'foregroundRole': handles.get(str(hwnd)) if pid == owner[0] else None,
                    'observedForegroundHwnd': hwnd, 'observedForegroundPid': pid}

        facts = classify(answer.body, owner[0], handles, focus(prior), focus(after))
        require(facts['receiverTransition'], 'no actual foreground transition to the original framework HWND')
        calls = [answer]
        if profile == 'primary':
            original_root = before['fixture']['windows'][0]['automationId']
            tree = await channel.call('ui_get_window_tree', {'max_depth': 1, 'max_children': 2})
            require(tree.error is None and tree.body['count'] == len(tree.body['windows']) == 1
                    and tree.body['windows'][0]['name'] == tree.body['primary'] == TITLES['main']
                    and tree.body['windows'][0].get('automationId') == original_root,
                    'foreground provider lost the original framework root')
            facts['providerRoot'] = tree.body['primary']
            calls.append(tree)
        recorder.record('tool:' + FRONT[0], 'maintained foreground request restored and activated the original owned HWND', facts, calls)
        return recorder, owner, foreign['fixture']

    for name in ('ui_set_focus', 'ui_get_focused_element', 'ui_focus'):
        answer = await channel.call(name, framework_focus_arguments(name, profile))
        after = await sample(name)
        require(after['windows'] == before['windows'] and after['foreground'] == [int(owner[2]), owner[0]],
                'focus used a different foreground owner or moved the original window')
        facts = framework_focus(answer, before['editor'], after['editor'], profile)
        recorder.record('tool:' + name, 'original editor focus and foreground were independently witnessed', facts, [answer])
        before = after

    for name, wanted, args in (
        *((name, wanted, {}) for name, wanted in FRAMEWORK_STATES),
        ('ui_move_window', None, {'x': 330, 'y': 155}),
        ('ui_resize_window', None, {'width': 420, 'height': 300}),
    ):
        answer = await channel.call(name, {'window_title': TITLES['main'], **args})
        key = 'tool:' + name
        if key in recorder.rows:
            key += '/after-minimize'
        after = await sample(key)
        facts = framework_effect(answer, before['windows']['main'], after['windows']['main'], profile, wanted=wanted)
        recorder.record(key, 'original physical HWND, state and geometry were witnessed before and after the request', facts, [answer])
        before = after

    await _observe_framework_close(channel, sample, recorder, side, profile)
    return recorder, owner, foreign['fixture']


async def _observe_framework_close(channel, sample, recorder, side, profile):
    roles = ('main', 'modal')
    modal = await sample('original-modal', roles, action='open-modal')
    hwnd = modal['windows']['modal']['hwnd']
    answer = await channel.call('ui_close_window', {'window_title': TITLES['modal']})
    require(answer.error is not None, 'the direct modal title close unexpectedly reported success')
    retained = await sample('after-modal-title-refusal', roles, retired=hwnd)
    facts = framework_close(answer, modal, retained, profile)
    recorder.record('tool:ui_close_window', 'modal title close refused with both owned windows and the decoy unchanged', facts, [answer])
    if profile == 'fallback':
        return

    selector = MODAL_SWITCH['arguments']
    switched = await channel.call('ui_switch_window', selector)
    selected = await sample('after-modal-selection', roles, retired=hwnd)
    require_retained_modal(retained, selected)
    if side == 'reference':
        require(switched.error == nested_selector(selector), f'wrong released modal selection refusal: {switched.envelope}')
        recorder.record(SELECTED_MODAL_CLOSE, 'released modal selection refused; both owned windows and the decoy remained',
                        {'error': switched.error, 'receiverRetired': False}, [switched])
        return

    automation_id = next(window['automationId'] for window in modal['fixture']['windows'] if window['role'] == 'modal')
    require(switch_facts(switched) == {'switched': True, 'title': TITLES['modal'], 'automationId': automation_id},
            'the public selection did not identify the original modal')
    answer = await channel.call('ui_close_window')
    require(answer.error is None and answer.body.get('closed') is True, f'selected modal close failed: {answer.envelope}')
    after = await sample('closed-modal', retired=hwnd)
    facts = framework_close(answer, selected, after, profile)
    recorder.record(SELECTED_MODAL_CLOSE, 'selected original modal HWND retired while its parent and decoy remained', facts, [switched, answer])


def capture_prepared_window_life(prepared, debugger: Path, output: Path, *, maintained_requirements: Path,
                                 framework_only=False):
    """Return replayed NCD-006 tool groups with raw locators relative to output.

    The foreground-only reference is built once using the prepared pair's frozen
    dependency export. Ordinary stages use the original installed wheel. The narrow
    diagnostic skips WPF and returns only checked WinForms/Avalonia pairs.
    """
    from .native_ui_qualification_pair import (
        CARD,
        PLATFORM,
        PROFILES,
        attachment_identity,
        staged_file,
    )

    stamp = {key: prepared.boundary[key] for key in ('card', 'sourceSha', 'runnerImage', 'runId', 'attempt', 'jobId', 'platform')}
    require((stamp['card'], stamp['platform']) == (CARD, PLATFORM), 'wrong installed window qualification')
    output = output.resolve()
    require(output.is_relative_to(prepared.scratch) and output != prepared.scratch,
            'window evidence outside the run scratch')
    requirements = staged_file(maintained_requirements, prepared.scratch, 'frozen dependency export')
    require(requirements == prepared.scratch / 'lock' / 'dependencies.txt', 'wrong frozen dependency export')
    members = prepared.identity['members']
    primary, fallback = prepared.primary, prepared.fallback
    require(primary.bridge is not None and fallback.bridge is None and fallback.parked is not None,
            'wrong prepared window profiles')
    attached = attachment_identity(primary.root, members)
    parked = attachment_identity(fallback.root, members, parked_bridge=fallback.parked)
    check_equal([attached['host'], attached['bridge'], parked['host']],
                list(map(str, (primary.host, primary.bridge, fallback.host))), 'window entries vs prepared attachments')
    wheel = staged_file(Path(prepared.wheel['path']), prepared.scratch, 'frozen wheel')
    entry = staged_file(Path(prepared.wheel['entry']), prepared.scratch, 'released entry')
    bridge = staged_file(Path(prepared.reference_bridge['path']), prepared.scratch, 'released bridge')
    require(sha256(wheel) == prepared.wheel['sha256'] == DIGEST
            and sha256(entry) == prepared.wheel['entrySha256']
            and sha256(bridge) == prepared.reference_bridge['sha256'], 'released window inputs changed')
    debugger = staged_file(debugger, prepared.scratch, 'stock debugger')
    runtime = staged_file(prepared.fixture_runtime, prepared.scratch, 'fixture runtime')
    require(sha256(runtime) == prepared.record['fixtureRuntime']['sha256'], 'window fixture runtime changed')
    wpf = prepared.fixtures['wpf']
    fixture = staged_file(Path(wpf['dll']), prepared.scratch, 'WPF fixture')
    receiver = staged_file(fixture.with_suffix('.exe'), prepared.scratch, 'WPF fixture apphost')
    require(str(receiver) == wpf['exe'] and sha256(receiver) == wpf['exeSha256']
            and sha256(fixture) == wpf['dllSha256'], 'window receiver changed')
    stamp.update(packageSha256=prepared.identity['packageSha256'], hostSha256=attached['hostSha256'],
                 wheelSha256=DIGEST, referenceCommit=RELEASE, scope=prepared.boundary['purpose'], requestedProfiles=list(PROFILES),
                 fixtureSha256=wpf['dllSha256'], stockDebuggerSha256=sha256(debugger),
                 candidateBridgeSha256=attached['bridgeSha256'], referenceBridgeSha256=prepared.reference_bridge['sha256'])
    root = prepared.work / 'window-life'
    root.mkdir()
    maintained_entry, maintained_bridge, delta = maintained_install(root, requirements, True)
    require(maintained_bridge is not None and maintained_entry != entry
            and delta['entry'] == str(maintained_entry) and sha256(maintained_entry) == delta['entrySha256']
            and sha256(maintained_bridge) == delta['bridgeSha256']
            and delta['bridgeSha256'] not in (stamp['candidateBridgeSha256'], stamp['referenceBridgeSha256'])
            and delta['sourceSha'] == MAINTAINED and delta['wheelSha256'] != DIGEST,
            'wrong maintained foreground inputs')

    for stage in (() if framework_only else STAGES):
        tools, handler = _stage_journey(stage)
        front = tools == FRONT
        output_stage = output / 'raw' / stage
        output_stage.mkdir(parents=True)
        stage_stamp = {**stamp, 'journey': stage, **({'activeReference': delta} if front else {})}
        save(output_stage / 'identity.json', stage_stamp)
        reference = (maintained_entry, maintained_bridge) if front else (entry, bridge)
        for profile, native in ((PROFILES[0], primary), (PROFILES[1], fallback)):
            left = (reference[0], reference[1] if profile == 'primary' else None)
            observed = []
            for side, peer in (('reference', left), ('candidate', (native.host, native.bridge))):
                label = _cell_label(profile, side)
                processes = output_stage / f'{label}-processes.json'
                paths = (fixture, *peer, debugger, runtime)
                try:
                    captured = asyncio.run(capture_side(
                        side, 'wpf', paths, root / stage / label, output_stage, {}, profile,
                        journey=partial(handler, profile=profile), tools=tools, window_stage=stage,
                    ))
                finally:
                    if processes.is_file():
                        require(drained(load(processes)), f'{label}: cleanup unconfirmed; no further fixture may start')
                require(processes.is_file(), f'{label}: missing cleanup evidence')
                observed.append(captured)
            left_result, right_result = observed
            comparison = (compare_foreground(left_result, right_result) if front
                          else compare_pair(left_result, right_result, tools))
            save(output_stage / f'{profile}-comparison.json', comparison)
        save(output_stage / 'summary.json', {**stage_stamp, 'errors': {}, 'comparedProfiles': list(PROFILES)})
    cells = capture_frameworks(prepared, debugger, runtime, root, output, stamp, delta,
                               (entry, bridge), (maintained_entry, maintained_bridge))
    if framework_only:
        return {'frameworks': cells, 'applicability': 'framework-applicability.json'}
    return _prepared_groups(output, stamp, delta, framework_cells=cells)


def capture_frameworks(prepared, debugger, runtime, root, output, stamp, delta, frozen_pair, maintained_pair):
    from .native_ui_qualification_pair import staged_file

    output.mkdir(parents=True, exist_ok=True)
    save(output / 'framework-applicability.json', {
        'cases': [dict(framework=framework, profile=profile, journey=journey, operation=tool, expectation=expected)
                  for (framework, profile, journey, tool), expected in FRAMEWORK_CASES.items()] + [
                      dict(framework=framework, profile='primary', journey='framework-controls', operation='ui_close_window',
                           variant='selected-modal', expectation=SELECTED_CLOSE_EXPECTATION)
                      for framework in FRAMEWORK_FIXTURES
                  ],
        'nonApplicablePermutations': [dict(journey=journey, operation=tool, **basis)
                                      for (journey, tool), basis in FRAMEWORK_EXCLUSIONS.items()],
    })
    cells = {profile: {} for profile in BACKENDS}
    fixtures = {}
    for framework, fixture_name in FRAMEWORK_FIXTURES.items():
        identity = prepared.fixtures[framework]
        fixture = staged_file(Path(identity['dll']), prepared.scratch, f'{framework} fixture')
        apphost = staged_file(Path(identity['exe']), prepared.scratch, f'{framework} apphost')
        require(fixture.name == fixture_name and apphost == fixture.with_suffix('.exe') and
                sha256(fixture) == identity['dllSha256'] and sha256(apphost) == identity['exeSha256'],
                f'{framework}: wrong prepared framework receiver')
        fixtures[framework] = fixture, identity
    for stage, tools in FRAMEWORK_JOURNEYS.items():
        for framework, (fixture, identity) in fixtures.items():
            raw = output / 'raw' / stage / framework
            raw.mkdir(parents=True)
            front = tools == FRONT
            reference = maintained_pair if front else frozen_pair
            save(raw / 'identity.json', {**stamp, 'framework': framework, 'journey': stage, 'fixture': identity,
                                        'fixtureSha256': identity['dllSha256'],
                                        **({'activeReference': delta} if front else {})})
            for profile in BACKENDS:
                native = getattr(prepared, profile)
                left = (reference[0], reference[1] if profile == 'primary' else None)
                actual = (native.host, native.bridge)
                observed = {}
                phase = 'reference'
                try:
                    for side, peer in (('reference', left), ('candidate', actual)):
                        phase = side
                        label = _cell_label(profile, side, framework)
                        workspace = root / stage / label
                        paths = fixture, *peer, debugger, runtime
                        observed[side] = asyncio.run(capture_framework_cell(
                            side, framework, profile, paths, workspace, raw, tools, front=front,
                        ))
                    phase = 'paired-comparison'
                    a, b = observed['reference'], observed['candidate']
                    if front:
                        comparison = compare_foreground(a, b)
                        paired = {side: {'calls': comparison[column]['raw'], 'facts': comparison[column]['facts']}
                                  for side, column in (('reference', 'maintained'), ('actual', 'candidate'))}
                        rows = {'tool:' + FRONT[0]: [{'framework': framework,
                                'observed': 'maintained foreground restored and activated the independently observed original HWND', **paired}]}
                    else:
                        rows = _compare_framework_controls(a, b, tools, profile)
                except Exception as error:
                    save(raw / f'{profile}-gap.json', {'framework': framework, 'profile': profile, 'journey': stage,
                         'phase': phase, 'operations': list(tools), 'error': f'{type(error).__name__}: {error}',
                         **({'cleanupError': str(error.__cause__)} if isinstance(error.__cause__, _FrameworkCleanupError) else {}),
                         'raw': sorted(path.name for path in raw.iterdir())})
                    raise
                for key, records in rows.items():
                    operation = key.removeprefix('tool:').partition('/')[0]
                    for row in records:
                        row['expectation'] = (SELECTED_CLOSE_EXPECTATION if key == SELECTED_MODAL_CLOSE else
                                              FRAMEWORK_CASES[(framework, profile, stage, operation)])
                        for column, side in (('reference', 'reference'), ('actual', 'candidate')):
                            prefix = f'raw/{stage}/{framework}/{_cell_label(profile, side, framework)}'
                            row[column]['receiver'] = {name: f'{prefix}-{suffix}' for name, suffix in (
                                ('wire', 'wire.json'), ('fixture', 'fixture-witnesses.jsonl'),
                                ('decoy', 'decoy-witnesses.jsonl'), ('processes', 'processes.json'),
                                ('retirement', 'retirement.json'),
                                *((('dispatch', 'foreground-execution.json'),) if front and side == 'candidate' else ()),
                            )}
                save(raw / f'{profile}-comparison.json', rows)
                cells[profile][f'{stage}/{framework}'] = rows
    return cells


def _framework_calls_match(key, reference, actual):
    if key == SELECTED_MODAL_CLOSE:
        return reference == [MODAL_SWITCH] and actual == [MODAL_SWITCH, {'name': 'ui_close_window', 'arguments': {}}]
    return reference == actual


def _compare_framework_controls(reference, candidate, tools, profile):
    if profile == 'fallback':
        require(SELECTED_MODAL_CLOSE not in reference.rows and SELECTED_MODAL_CLOSE not in candidate.rows,
                'selected modal close is only admitted on primary')
        return compare_pair(reference, candidate, tools)
    keys = reference.rows.keys()
    required = {'tool:' + name for name in tools} | {SELECTED_MODAL_CLOSE}
    require(keys == candidate.rows.keys() and required <= keys,
            'missing or unmatched installed framework observations')
    rows = reference.merge(candidate, sorted(keys - {SELECTED_MODAL_CLOSE}))
    left, right = reference.rows[SELECTED_MODAL_CLOSE], candidate.rows[SELECTED_MODAL_CLOSE]
    require(_framework_calls_match(SELECTED_MODAL_CLOSE, [p['request']['params'] for p in left['raw']],
                                   [p['request']['params'] for p in right['raw']]), 'wrong requests for selected modal close')
    rows[SELECTED_MODAL_CLOSE] = [{
        'framework': candidate.framework,
        'observed': 'released modal selection refused; native closed the independently observed selected HWND',
        'request': {'calls': [call.frame() for call in right['calls']]},
        'reference': {'calls': left['raw'], 'facts': left['facts']},
        'actual': {'calls': right['raw'], 'facts': right['facts']},
    }]
    return rows


class _FrameworkCleanupError(ValueError):
    """The process archive could not prove that the failed cell drained."""


async def capture_framework_cell(side, framework, profile, paths, workspace, output, tools, *, front):
    from .native_grid_qualification import require_process
    from .native_physical_click_consumer import DesktopWitness

    async def observe(wire, fixture, directory, decoy, active_framework, active_side):
        require((active_framework, active_side) == (framework, side), 'runner substituted a framework or installed side')
        with DesktopWitness() as desktop:
            channel = FrameworkLive(wire, directory, decoy, desktop)
            result, _, _ = await framework_journey(channel, fixture, directory, framework, side, profile, front=front)
        return result

    label = _cell_label(profile, side, framework)

    def file(suffix):
        return output / f'{label}-{suffix}'

    processes = file('processes.json')

    def checked_cleanup():
        message = f'{label}: cleanup unconfirmed; no further fixture may start'
        try:
            report = load(processes)
        except (ValueError, OSError) as error:
            raise _FrameworkCleanupError(f'{message}: {error}') from error
        if not drained(report):
            raise _FrameworkCleanupError(message)
        return report

    try:
        captured = await capture_side(side, framework, paths, workspace, output, {}, profile,
                                      journey=observe, tools=tools, window_stage='foreground' if front else 'reads')
    except BaseException as error:
        try:
            checked_cleanup()
        except _FrameworkCleanupError as cleanup_error:
            raise error from cleanup_error
        raise
    proof = checked_cleanup()
    frames = load(file('wire.json'))
    originals = wire_pairs(frames)
    replay = FrameworkReplay(originals, witness_rows(file('fixture-witnesses.jsonl')), witness_rows(file('decoy-witnesses.jsonl')))
    fixture, entry, _, debugger, runtime = paths
    rebuilt, (pid, birth, hwnd), decoy = await framework_journey(replay, fixture, workspace / 'fixture', framework, side, profile, front=front)
    await replay.finish()
    check_equal({key: (row['raw'], row['facts']) for key, row in captured.rows.items()},
                {key: (row['raw'], row['facts']) for key, row in rebuilt.rows.items()}, 'captured framework rows vs raw replay')
    peer, foreign = proof['peer'], proof['decoy']
    require_process(peer, peer['pid'], entry)
    debugger_pids = {item['pid'] for item in peer['inventory'] if Path(item['imagePath']) == debugger}
    receivers = [item for item in peer['inventory'] if item['pid'] == pid]
    require(len(receivers) == 1 and Path(receivers[0]['imagePath']) in (fixture.with_suffix('.exe'), runtime)
            and foreign['pid'] == decoy['pid'] != pid, 'process cleanup did not cover the original receiver and independent decoy')
    require_process(peer, pid, receivers[0]['imagePath'], birth_ticks=birth, parents=debugger_pids)
    require_process(foreign, decoy['pid'], fixture.with_suffix('.exe'), birth_ticks=decoy['processStartTicks'])
    with DesktopWitness() as desktop:
        retirement = {'receiverOwner': desktop.owner(int(hwnd)), 'decoyOwner': desktop.owner(int(decoy['handle']))}
    save(file('retirement.json'), retirement)
    require(retirement == {'receiverOwner': 0, 'decoyOwner': 0}, 'original fixture or decoy HWND survived cleanup')
    if front and side == 'candidate':
        facts = rebuilt.rows['tool:' + FRONT[0]]['facts']
        receipt = native_receipt(frames, file('peer.stderr').read_text(encoding='utf-8', errors='replace'), facts)
        check_equal(receipt, load(file('foreground-execution.json')), 'original framework foreground dispatch receipt')
    return rebuilt


def witness_rows(file):
    return [json.loads(line) for line in file.read_text(encoding='utf-8').splitlines()]


def wire_pairs(frames):
    requests, responses = {}, {}
    for frame in frames:
        message = json.loads(frame['text'])
        ident = message.get('id')
        if frame['direction'] == 'sent' and message.get('method') == 'tools/call':
            require(type(ident) is int and ident not in requests, 'duplicate or invalid tool request ID')
            requests[ident] = message
        elif frame['direction'] == 'received' and ident in requests:
            require(ident not in responses and 'result' in message, 'duplicate or missing tool response')
            responses[ident] = message
    require(requests and requests.keys() == responses.keys(), 'incomplete installed tool exchange')
    return {i: {'request': q, 'response': responses[i]} for i, q in requests.items()}


def bind_pairs(samples, originals):
    require(isinstance(samples, list) and samples, 'missing actual calls for row')
    for pair in samples:
        check_equal(pair, originals.get(pair['request']['id']), 'archived row vs original MCP frames')


def _cell_label(profile, side, framework='wpf'):
    return ('fallback-' if profile == 'fallback' else '') + framework + '-' + side


def load_cell(raw, stage, profile, side):
    label = _cell_label(profile, side)
    def file(suffix):
        return raw / (label + '-' + suffix)
    frames = load(file('wire.json'))
    require(drained(load(file('processes.json'))), 'fixture, client or decoy did not drain')
    samples = [json.loads(line) for line in file('fixture-witnesses.jsonl').read_text(encoding='utf-8').splitlines()]
    require(samples, 'missing receiver samples')
    if stage == 'controls' and side == 'candidate':
        from .native_control_focus_consumer import verify_executions
        executions = verify_executions(frames, file('peer.stderr').read_text(encoding='utf-8', errors='replace'),
                                       samples, load(file('observation.json'))['pid'], profile)
        check_equal(executions, load(file('focus-execution.json')), 'focus dispatch receipts')
    return wire_pairs(frames), frames, samples, file


def guard_samples(witnesses, *, denied=True):
    expected = ['initial-decoy', 'before-foreground', 'after-foreground']
    if denied:
        expected.append('released-foreground')
    require([s['label'] for s in witnesses] == expected, 'missing ordered foreground guard witnesses')
    initial, *samples = (s['observation'] for s in witnesses)
    require(all(all(sample[k] == initial[k] for k in ('pid', 'processStartTicks', 'handle')) for sample in samples),
            'the foreground guard does not belong to the original receiver')
    return samples


def foreground_side(originals, frames, samples, file, profile, side, denied):
    calls = [pair for pair in originals.values() if pair['request']['params']['name'] == FRONT[0]]
    require(len(calls) == 1, 'no unique foreground request')
    call = calls[0]; req = call['request']; ident = req['id']
    def sample(label, next_request):
        matches = [s['observation'] for s in samples if s['label'] == label and s.get('nextRequest') == next_request]
        require(matches, 'missing independent foreground witness')
        return matches[-1]
    pre = sample('focus-sample', ident)
    end = sample('focus-sample', ident + 1)
    before = snapshot(pre)
    require(pre['seq'] < end['seq'] and before == snapshot(end), 'stale foreground witness or changed fixture windows')
    check_equal(req['params']['arguments'], {}, 'ordinary foreground arguments')
    activation = Call(FRONT[0], {}, req, call['response'])
    require(activation.error is None, 'foreground request failed')
    data = activation.body
    handles = {w['hwnd']: r for r, w in before['windows'].items()}
    facts = classify(data, before['pid'], handles, pre['focus'], end['focus'])
    witnesses = [json.loads(line) for line in file('decoy-witnesses.jsonl').read_text(encoding='utf-8').splitlines()]
    guard = guard_samples(witnesses, denied=denied)
    require_fresh_pair((guard[0]['seq'], guard[0]), (guard[1]['seq'], guard[1]), before)
    if denied:
        confirmed_guarded_refusal(data, pre, end, guard)
        facts.update(guardedRefusal=True, logicalTargetWindowBefore=pre['focus']['keyboardWindowRole'],
                     logicalTargetWindowAfter=end['focus']['keyboardWindowRole'])
    else:
        require(facts['receiverTransition'], 'no actual foreground transition in the positive scene')
    calls = [activation]
    if profile == 'primary':
        tree = originals.get(ident + 1)
        args = {'max_depth': 1, 'max_children': 2}
        require(tree is not None, 'missing primary provider read after foreground request')
        check_equal(tree['request']['params'], {'name': 'ui_get_window_tree', 'arguments': args}, 'foreground provider read')
        read = Call('ui_get_window_tree', args, tree['request'], tree['response'])
        require(read.error is None, 'foreground provider read failed')
        facts['providerRoot'] = provider_root(read.body)
        calls.append(read)
    if side == 'candidate':
        trace = native_receipt(frames, file('peer.stderr').read_text(encoding='utf-8', errors='replace'), facts)
        check_equal(trace, load(file('foreground-execution.json')), 'foreground dispatch receipt')
    observed = Recorder('wpf', side, profile)
    observed.record('tool:' + FRONT[0], 'MCP reply and original foreground witnesses', facts, calls)
    return observed


def collect(output, stamp, *, maintained_reference=None):
    pools = {p: [] for p in ('primary', 'fallback')}
    for stage in STAGES:
        raw = output / 'raw' / stage
        summary = load(raw / 'summary.json')
        require(not summary['errors'] and summary['requestedProfiles'] == summary['comparedProfiles'] == list(pools), 'partial stage')
        require(summary['journey'] == stage, 'wrong captured scenario')
        for key, value in stamp.items():
            check_equal(summary[key], value, 'stage identity: ' + key)
        front = stage.startswith('foreground')
        if front:
            ref = summary['activeReference']
            require(ref['sourceSha'] == MAINTAINED and ref['wheelSha256'] != stamp['wheelSha256'] and ref['bridgeSha256'], 'wrong active foreground reference')
        if maintained_reference is not None:
            expected = {**stamp, 'journey': stage, **({'activeReference': maintained_reference} if front else {})}
            check_equal(load(raw / 'identity.json'), expected, 'prepared window stage identity')
            check_equal(summary, {**expected, 'errors': {}, 'comparedProfiles': list(pools)}, 'prepared window stage summary')
        for profile, pool in pools.items():
            comparison = load(raw / (profile + '-comparison.json'))
            peers = {side: load_cell(raw, stage, profile, side) for side in ('reference', 'candidate')}
            if front:
                denied = stage == 'foreground-denial'
                observed = {side: foreground_side(*cell, profile, side, denied) for side, cell in peers.items()}
                rebuilt = compare_foreground(observed['reference'], observed['candidate'])
                check_equal(comparison, rebuilt, 'independent foreground replay')
                cells = {side: {'calls': rebuilt[label]['raw'], 'facts': rebuilt[label]['facts']}
                         for side, label in (('reference', 'maintained'), ('actual', 'candidate'))}
                pool.append((stage, FRONT[0], {**cells, 'observed': (
                    'guarded OS refusal' if denied else 'witnessed foreground transition')}))
            else:
                from .native_window_life_replay import reconstruct
                original = {side: reconstruct(stage, profile, side, data[0], data[2], data[3]) for side, data in peers.items()}
                rebuilt = compare_pair(original['reference'], original['candidate'], READS if stage == 'reads' else CONTROLS)
                check_equal(comparison, rebuilt, 'window results replayed from original MCP and receiver journals')
                for key, records in rebuilt.items():
                    require(len(records) == 1 and records[0]['framework'] == 'wpf', 'wrong window comparison')
                    row = records[0]
                    bind_pairs(row['reference']['calls'], peers['reference'][0]); bind_pairs(row['actual']['calls'], peers['candidate'][0])
                    check_equal(row['reference']['facts'], row['actual']['facts'], 'paired window facts')
                    check_equal([p['request']['params'] for p in row['reference']['calls']],
                                [p['request']['params'] for p in row['actual']['calls']], 'matched input arguments')
                    pool.append((stage, key, row))
    return pools


def _tool_rows(pools, *, include_denial=False):
    definitions = frozen('catalog')['catalog']['tools']
    for tool in TOOLS:
        for arg in (None, *definitions[tool]['inputSchema']['properties']):
            key = 'tool:' + tool + ('/' + arg if arg else '')
            rows = {}
            stage = 'reads' if tool in READS else 'foreground' if tool in FRONT else 'controls'
            for profile, pool in pools.items():
                matches = [r for r in pool if r[0] == stage and any(p['request']['params']['name'] == tool and
                           (arg is None or p['request']['params']['arguments'].get(arg) is not None) for p in r[2]['actual']['calls'])]
                require(matches, f'no paired {profile} call for {key}')
                if key == 'tool:ui_set_focus/xpath':
                    positive = 'optional-id-b' if profile == 'fallback' else 'tool:ui_set_focus'
                    wanted = {positive, 'tool:ui_set_focus/xpath' if profile == 'fallback' else 'missing-control-with-xpath'}
                    rows[profile] = [r for r in matches if r[1] in wanted]
                    require({r[1] for r in rows[profile]} == wanted, 'missing confirming or refused XPath focus call')
                else:
                    rows[profile] = sorted(matches, key=lambda r: (r[1] != key, not r[1].startswith('tool:'), r[1]))[:1]
                if include_denial and tool in FRONT:
                    denial, = (r for r in pool if r[0] == 'foreground-denial')
                    rows[profile].append(denial)
            yield key, rows


def _record(key, rows):
    record = {'id': key, 'observed': '; '.join(f'{profile}: {", ".join(row[1] for row in chosen)}' for profile, chosen in rows.items())}
    for name in ('request', 'reference', 'actual'):
        record[name] = {profile: [({'calls': [p['request'] for p in row[2]['actual']['calls']]} if name == 'request' else row[2][name])
                                  for row in chosen] for profile, chosen in rows.items()}
    return record


def add_framework_rows(record, tool, cells):
    stage = 'framework-foreground' if tool in FRONT else 'framework-controls'
    _, _, argument = record['id'].partition('/')
    observed = []
    for framework in FRAMEWORK_FIXTURES:
        for profile in BACKENDS:
            rows = cells.get(profile, {}).get(f'{stage}/{framework}', {})
            canonical = 'tool:' + tool
            require(bool(rows.get(canonical)), f'missing replayed {framework}/{profile}/{tool}')
            variants = [(key, row) for key, records in rows.items() if key == canonical or key.startswith(canonical + '/')
                        for row in records]
            for key, row in variants:
                left, right = row['reference'], row['actual']
                calls = [pair['request'] for pair in right['calls']]
                require(row['framework'] == framework and _framework_calls_match(
                        key, [pair['request']['params'] for pair in left['calls']], [call['params'] for call in calls]),
                        f'wrong framework or paired arguments for {framework}/{profile}/{tool}')
                requests = [call for call in calls if call['params']['name'] == tool]
                require(bool(requests), f'{framework}/{profile}: no original {tool} call')
                matches = not argument or any(call['params']['arguments'].get(argument) is not None for call in requests)
                if not matches:
                    continue
                expectation = row['expectation']
                entry = {'framework': framework, 'journey': stage, 'expectation': expectation}
                record['request'][profile].append({**entry, 'calls': calls})
                record['reference'][profile].append({**entry, **left})
                record['actual'][profile].append({**entry, **right})
                item = f'{framework}/{profile}: {expectation}'
                if item not in observed:
                    observed.append(item)
    if observed:
        record['observed'] += '; ' + ', '.join(observed)
        record['applicability'] = 'framework-applicability.json'


def _prepared_groups(output, stamp, maintained_reference, *, framework_cells):
    pools = collect(output, stamp, maintained_reference=maintained_reference)
    groups = {}
    for key, rows in _tool_rows(pools, include_denial=True):
        record = _record(key, rows)
        record['observed'] = '; '.join(f'{profile}: {", ".join(row[2]["observed"] for row in chosen)}'
                                       for profile, chosen in rows.items())
        for column, side in (('reference', 'reference'), ('actual', 'candidate')):
            for profile, chosen in rows.items():
                for i, (stage, _, _) in enumerate(chosen):
                    raw = f'raw/{stage}/{_cell_label(profile, side)}'
                    receiver = {name: f'{raw}-{suffix}' for name, suffix in (
                        ('wire', 'wire.json'), ('fixture', 'fixture-witnesses.jsonl'),
                        ('decoy', 'decoy-witnesses.jsonl'), ('processes', 'processes.json'),
                    )}
                    record[column][profile][i] = {**record[column][profile][i], 'receiver': receiver}
        tool = key.removeprefix('tool:').partition('/')[0]
        add_framework_rows(record, tool, framework_cells)
        groups.setdefault(tool, []).append({**record, 'status': 'PRODUCT_WORKS'})
    return groups


def assemble(output, stamp, *, store):
    pools = collect(output, stamp)
    header = {k: stamp[k] for k in ('card', 'platform', 'sourceSha', 'packageSha256')}
    def retain(path, value):
        if store: save(path, value)
        else: check_equal(load(path), value, 'reconstructed ' + path.name)
    if store: (output / 'traces').mkdir()
    def emit(key, rows):
        source = 'traces/' + key.replace(':', '-').replace('/', '-') + '.json'
        record = _record(key, rows)
        retain(output / source, {**header, 'records': [record]})
        return {'id': key, 'observed': record['observed'], 'status': 'PRODUCT_WORKS', 'source': source}
    profiles = [emit(key, rows) for key, rows in _tool_rows(pools)]
    case_rows = []
    for case in CASES:
        rows = {}
        for profile, pool in pools.items():
            needed = ({'tool:ui_maximize_window','tool:ui_minimize_window','tool:ui_restore_window','tool:ui_move_window','tool:ui_resize_window',
                       'tool:ui_close_window','tool:ui_set_focus','tool:ui_get_focused_element','AC-029-1'} if case == CASES[0] else
                      {'invalid-width', 'invalid-height', 'refused:Discovery', 'refused:Discovery Decoy', 'refused-foreign-geometry', 'AC-029-2'})
            if case == CASES[0] and profile == 'primary':
                needed.update(('default-before-selection','initial/named-b','focus-before-default','initial/tool:ui_maximize_window',
                               'initial/tool:ui_restore_window','initial/switched-b','initial/reselected-a','minimized-control-focus','realized-control-focus','realized-background-focus','clipped-realized-focus'))
            if case == CASES[1] and profile == 'primary': needed.add('stale-secondary')
            selected = [r for r in pool if r[1] in needed]
            require({r[1] for r in selected} == needed, 'missing transition or refusal witnesses for ' + case)
            if case == CASES[0] and profile == 'fallback':
                positive = [r for r in pool if r[1] == 'optional-id-b' and r[2]['actual']['facts']['beforeControl'] != r[2]['actual']['facts']['afterControl']]
                require(positive, 'no successful optional control focus transition')
                selected.extend(positive)
            front_stage = 'foreground' if case == CASES[0] else 'foreground-denial'
            front, = (r for r in pool if r[0] == front_stage)
            rows[profile] = [*selected, front]
        case_rows.append(emit(case, rows))
    retain(output / 'profiles.json', {**header, 'rows': profiles})
    result = {**stamp, 'coverage': {'tools': list(TOOLS), 'prompts': [], 'resources': []}, 'ownedCleanup': True,
              'artifact': f"NCD-029-windows-x64-{stamp['runId']}-{stamp['attempt']}", 'cases': case_rows}
    retain(output / 'summary.json', result)
    return result


def main():
    mode, = sys.argv[1:]
    env = os.environ
    require(mode in ('capture','receipt') and env.get('PARITY_MODE') == 'qualification' and env.get('PARITY_CARD') == 'NCD-029', 'wrong qualification invocation')
    require_runner(env['GITHUB_SHA'])
    scratch = Path(env['PARITY_SCRATCH']).resolve(strict=True)
    require(scratch == Path(env['RUNNER_TEMP']).resolve(strict=True) / f"native-replacement-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}", 'unowned qualification directory')
    stamp = identity(Path(env['PARITY_PACKAGE']), env['GITHUB_SHA'], env['PARITY_RUNNER_IMAGE'], int(env['GITHUB_RUN_ID']), int(env['GITHUB_RUN_ATTEMPT']), int(env['PARITY_JOB_ID']))
    stamp['card'] = 'NCD-029'
    if mode == 'capture': capture()
    result = assemble(scratch / 'evidence', stamp, store=mode == 'capture')
    if mode == 'receipt':
        digest = env['PARITY_ARCHIVE_DIGEST'].removeprefix('sha256:')
        require(re.fullmatch('[0-9a-f]{64}', digest), 'missing uploaded archive digest')
        print('NATIVE_REPLACEMENT_EVIDENCE ' + json.dumps({**result, 'archiveSha256': digest}, separators=(',', ':')))


if __name__ == '__main__': main()
