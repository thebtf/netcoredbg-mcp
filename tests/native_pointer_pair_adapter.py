"""Bind the original pointer journeys to NCD-006's prepared installed pair."""

import asyncio
from functools import partial
from pathlib import Path

from . import native_pointer_qualification_replay as replay
from .installed_python_reference import DIGEST, RELEASE
from .native_pointer_qualification import STAGES, capture_stage, check_offset_placement, group_profiles
from .native_replacement_verify import load, require, save, sha256
from .native_target_binding_consumer import require_runner
from .native_ui_qualification_pair import CARD, PLATFORM, admitted_run, attachment_identity, staged_file

BUTTON = replay.fallback.BUTTON
GESTURE = {**BUTTON, 'name': 'Pointer target', 'control_type': 'Button', 'root_id': 'ScopedRoot',
           'xpath': "//*[@AutomationId='PointerTarget']"}
RELEASED_CLICK_CELLS = ('released-click', 'released-click-scoped-xpath')
RELEASED_CASES = {
    'released-click': (
        ('provider', 'ui_click', BUTTON, 'buttonPoint'),
        ('ordinary-with-secondary', 'ui_click', {**BUTTON, 'name': 'Pointer target'}, 'buttonPoint'),
    ),
    # WPF classifies nearby consecutive presses in the same fixture as a double-click.
    'released-click-scoped-xpath': (
        ('scoped-xpath', 'ui_click', {'root_id': 'PointerClickScope',
                                     'xpath': "//*[@AutomationId='PointerTarget' and @Name='Pointer target']"}, 'buttonPoint'),
    ),
    'released-element': (
        ('ordinary/ui_double_click', 'ui_double_click', GESTURE, 'buttonPoint'),
        ('compound-right', 'ui_right_click', GESTURE, 'buttonPoint'),
    ),
}
BASE = ('physical', 'minimized', 'element', 'drag', 'hover', 'scroll', 'fallback')
OFFSET = ('offset',)
RESTORED = ('click',)
UNDELIVERED = {'error-with-no-observed-effect', 'unsupported-hover', 'refused-without-effect',
              'unknown-with-observed-release'}


def inputs(prepared, debugger, output):
    stamp = {key: prepared.boundary[key] for key in ('card', 'sourceSha', 'platform', 'runnerImage', 'runId', 'attempt', 'jobId')}
    require((stamp['card'], stamp['platform']) == (CARD, PLATFORM), 'wrong prepared pointer qualification')
    output = output.resolve()
    scratch = prepared.scratch
    require(output != scratch and output.is_relative_to(scratch), 'pointer evidence outside run scratch')

    def checked(path, digest, name):
        result = staged_file(Path(path), scratch, name)
        require(sha256(result) == digest, f'prepared {name} changed')
        return str(result)

    members = prepared.identity['members']
    profiles = {}
    for profile in (prepared.primary, prepared.fallback):
        installed = attachment_identity(profile.root, members, parked_bridge=profile.parked)
        require(installed['host'] == str(profile.host) and installed['bridge'] == (str(profile.bridge) if profile.bridge else None),
                'wrong prepared pointer profile')
        profiles[profile.name] = {'entry': installed['host'], 'bridge': installed['bridge']}
    require(profiles['primary']['bridge'] is not None and profiles['fallback']['bridge'] is None,
            'wrong attached or parked pointer bridge')
    package = dict(prepared.record['package'])
    require(package['members'] == members and package['sha256'] == prepared.identity['packageSha256'],
            'wrong prepared pointer package identity')
    checked(prepared.package, package['sha256'], 'candidate ZIP')
    wheel, reference = prepared.wheel, prepared.reference_bridge
    require(wheel['sha256'] == DIGEST, 'wrong frozen pointer wheel')
    checked(wheel['path'], DIGEST, 'released wheel')
    entry = checked(wheel['entry'], wheel['entrySha256'], 'released entry')
    bridge = checked(reference['path'], reference['sha256'], 'released bridge')
    fixture = prepared.fixtures['wpf']
    dll = checked(fixture['dll'], fixture['dllSha256'], 'WPF fixture')
    exe = checked(fixture['exe'], fixture['exeSha256'], 'WPF fixture apphost')
    require(Path(dll).name == 'ProviderAttachFixture.dll' and Path(exe) == Path(dll).with_suffix('.exe'),
            'wrong prepared pointer fixture')
    runtime = prepared.record['fixtureRuntime']
    cli = checked(prepared.fixture_runtime, runtime['sha256'], 'fixture runtime')
    stock = staged_file(debugger, scratch, 'stock debugger')
    return output, {**stamp, 'packageSha256': package['sha256'], 'packageMembers': members,
                    'profiles': profiles, 'released': {'entry': entry, 'entrySha256': wheel['entrySha256'],
                    'bridge': bridge, 'bridgeSha256': reference['sha256'], 'wheelSha256': DIGEST, 'sourceSha': RELEASE},
                    'fixture': dll, 'fixtureExe': exe, 'fixtureSha256': fixture['dllSha256'],
                    'fixtureExeSha256': fixture['exeSha256'], 'fixtureRuntime': cli, 'fixtureRuntimeSha256': runtime['sha256'],
                    'stockDebugger': str(stock), 'stockDebuggerSha256': sha256(stock)}


def display_pair(rows):
    require(isinstance(rows, (list, tuple)) and len(rows) == 2 and all(isinstance(row, dict) for row in rows),
            'offset phase requires two explicit native monitor rows')
    primary, secondary = rows
    require(primary['Primary'] is True and secondary['Primary'] is False and primary['Name'] != secondary['Name'] and
            all(type(row.get(key)) is int for row in rows for key in ('Monitor', 'Dpi', 'Left', 'Top', 'Right', 'Bottom', 'Hwnd')) and
            all(row['Hwnd'] > 0 and row['ObserverError'] is None and row['ObserverCloseError'] is None for row in rows),
            'offset rows are not the native primary and secondary monitor observations')
    displays = tuple(map(replay.physical.Display.from_witness, rows))
    replay.physical.require_extended_pair(*displays)
    return displays


def stage_journey(stage, side, cell, displays):
    if stage == 'fallback':
        return replay.fallback.CASE, replay.fallback.journey
    if stage == 'offset':
        return 'physical-click', partial(replay.physical.journey, topology=displays)
    if cell in RELEASED_CASES:
        return STAGES[stage][0], partial(replay.fallback.journey, cases=RELEASED_CASES[cell])
    if side == 'reference' and stage == 'drag':
        return STAGES[stage][0], partial(replay.drag.journey, paired=True)
    return STAGES[stage]


def sides(stage):
    return ('candidate',) if stage == 'physical' else ('reference', 'candidate')


def stage_cells(stage, side):
    if side != 'reference':
        return (stage,)
    return RELEASED_CLICK_CELLS if stage == 'click' else (f'released-{stage}',)


async def capture_cell(prepared, output, identity, stage, side, cell, *, displays=None, lease=None):
    profile = 'fallback' if stage == 'fallback' else 'primary'
    current = identity['profiles'][profile] if side == 'candidate' else identity['released']
    bridge = Path(current['bridge']) if profile == 'primary' else None
    paths = (Path(identity['fixture']), Path(current['entry']), bridge, Path(identity['stockDebugger']),
             Path(identity['fixtureRuntime']))
    case, journey = stage_journey(stage, side, cell, displays)
    run = capture_stage if lease is None else partial(lease.capture, capture_stage)
    await run(output / 'pointer', prepared.work / 'pointer', identity, cell,
              paths, journey, case, side=side, profile=profile)


async def capture(prepared, output, identity, stages, *, displays=None, lease=None):
    for stage in stages:
        for side in sides(stage):
            for cell in stage_cells(stage, side):
                await capture_cell(prepared, output, identity, stage, side, cell, displays=displays, lease=lease)


def read_cell(output, identity, stage, side, cell):
    profile = 'fallback' if stage == 'fallback' else 'primary'
    cases = replay.fallback.CASES if stage == 'fallback' else RELEASED_CASES.get(cell)
    try:
        return replay.prepared_records(output, identity, cell, stage, side, profile, fallback_cases=cases)
    except (OSError, ValueError) as error:
        error.add_note(f'Pointer replay: {stage}/{side}, raw cell {cell}')
        raise


def capture_missing_restored(prepared, debugger, output, *, side):
    """Probe one previously failed or unreached cell, never publish qualification rows."""
    boundary = prepared.boundary
    require_runner(boundary['sourceSha'])
    require(admitted_run(boundary['sourceSha']) == boundary and boundary.get('registered') is True,
            'remaining restored clicks require the registered Windows diagnostic')
    require(side in ('reference', 'candidate'), 'unknown remaining restored click side')
    cell = RELEASED_CLICK_CELLS[-1] if side == 'reference' else 'click'
    output, identity = inputs(prepared, debugger, output)
    asyncio.run(capture_cell(prepared, output, identity, 'click', side, cell))
    rows = read_cell(output, identity, 'click', side, cell)
    save(output / 'pointer' / 'raw' / cell / 'diagnostic-replay.json', {
        'stage': 'click', 'side': side, 'observations': {row['scenario']: compact(row) for row in rows},
    })


def verified_display(output, stamp, info):
    path = output / 'display-topology.json'
    require(load(path) == info, 'wrong retained display cleanup trace')
    run, lease = info['runner'], info['lifetime']
    expected = {name: str(stamp[field]) for name, field in (
        ('sha', 'sourceSha'), ('runId', 'runId'), ('attempt', 'attempt'), ('jobId', 'jobId'))}
    require(info['status'] == 'DISPLAY_LIFETIME_COMPLETED' and info['mode'] == 'guest-publisher' and
            run['job'] == 'parity' and run['environment'] == 'github-hosted' and
            all(str(run[key]) == val == lease['identity'][key] for key, val in expected.items()) and
            bool(lease['identity']['leaseId']) and str(lease['identity']['controllerPid']).isdecimal(),
            'display lease belongs to another qualification')
    cleanup = info['cleanup']
    require(lease['release'] == 'completed' and cleanup['status'] == 'completed' and cleanup['errors'] == [] and
            all(cleanup[key] is True for key in ('deviceAbsent', 'packageAbsent', 'layoutRestored')) and
            info['publisher']['baselineRestored'] is True and info['edid']['admission'] == 'ADMITTED',
            'display device, package, layout or publisher was not restored')

    def layout(rows):
        displays = {row['Name']: (row['Primary'], row['Dpi'], (row['Left'], row['Top'], row['Right'], row['Bottom']),
                                  tuple(sorted(row['Interfaces']))) for row in rows}
        require(len(displays) == len(rows), 'duplicate monitor in the independent layout')
        return displays

    before, during, after = (layout(info[key]) for key in ('before', 'during', 'after'))
    require(before and after == before and during == layout(lease['afterRelease']) and len(during) == len(before) + 1 and
            all(during.get(name) == display for name, display in before.items()), 'display lease layout did not stay stable and restore')
    live = load(output / 'pointer' / 'offset-displays.json')
    displays = display_pair(live)
    primary, secondary = live
    observed = {row['Name']: row for row in info['during']}
    after_release = {row['Name']: row for row in lease['afterRelease']}
    require(live == lease['pair'] and primary['Name'] in before and secondary['Name'] not in before and
            all(observed.get(row['Name']) == row and after_release[row['Name']]['Monitor'] == row['Monitor']
                for row in live),
            'offset capture used another independently observed display pair')
    return displays, {'path': path.name, 'sha256': sha256(path)}


def check_pair(actual, reference):
    a = replay.as_call(actual['call'])
    r = replay.as_call(reference['call'])
    require(a.name == r.name and a.arguments.keys() == r.arguments.keys(), 'unmatched original pointer operands')
    geometry = {'x', 'y'} if a.name == 'ui_click_at' else {'from_x', 'from_y', 'to_x', 'to_y'} if a.name == 'ui_drag' else set()
    require(all(key in geometry or val == r.arguments[key] for key, val in a.arguments.items()),
            'unmatched original pointer selector or option value')
    refused = {'released-refusal-without-scroll', *UNDELIVERED}
    if reference['outcome'] not in refused:
        require(actual['outcome'] not in UNDELIVERED, 'native pointer refused a route that worked in the current released wheel')
    if actual['stage'] in ('fallback', 'element', 'click'):
        if actual['scenario'] not in ('no-invoke-edit', 'hover-default', 'hover-explicit'):
            require(actual['outcome'] not in UNDELIVERED and reference['outcome'] not in refused,
                    'a supported selector, cached gesture or coordinate route did not deliver')


def compact(row):
    origin = row['origin']
    base = origin['path'] + '/' + origin['prefix']
    data = {'wire': base + 'wire.json', 'receiver': base + 'fixture-witnesses.jsonl',
            'decoy': base + 'decoy-witnesses.jsonl', 'cleanup': base + 'processes.json',
            'requestId': row['call']['request']['id'], 'outcome': row['outcome'],
            'receiverBracket': [sample['label'] for sample in row['target']],
            'decoyBracket': [sample['label'] for sample in row['decoy']]}
    if 'placement' in row:
        data['placement'] = row['placement']['label']
    if 'hit' in row:
        data['hit'] = row['hit']['label']
    return data


def anchors(native, released, cleanup):
    matches = {}
    for scenario, reference in released.items():
        require(scenario in native, f'missing native counterpart for {scenario}')
        actual = native[scenario]
        check_pair(actual, reference)
        if actual['outcome'] not in UNDELIVERED:
            matches[scenario] = actual
    positives = group_profiles(matches.values())
    groups = {tool: [] for tool in replay.TOOLS}
    for ident, rows in positives.items():
        tool, _, field = ident.removeprefix('tool:').partition('/')
        actual, reference, request = {}, {}, {}
        candidates = rows if field else [row for row in native.values() if replay.as_call(row['call']).name == tool]
        for row in candidates:
            scenario = row['stage'], row['scenario']
            key = '/'.join(scenario)
            request[key] = row['call']['request']
            actual[key] = compact(row)
            if scenario in released:
                reference[key] = compact(released[scenario])
        if tool == replay.physical.TOOL and not field:
            actual['displayCleanup'] = cleanup
        outcomes = {row['outcome'] for row in reference.values()}
        note = 'Original installed pointer requests, independently replayed receiver effects and owned process exits.'
        if 'released-refusal-without-scroll' in outcomes:
            note += ' The current released bridge refused without scrolling.'
        groups[tool].append({'id': ident, 'request': request, 'actual': actual, 'reference': reference,
                             'observed': note, 'status': 'PRODUCT_WORKS'})
    return groups


def require_separate_click_receivers(ordinary, scoped):
    first, second = (row['target'][0]['observation']['receiver'] for row in (ordinary, scoped))
    require(replay.lifetime(first)[:2] != replay.lifetime(second)[:2],
            'released ordinary and XPath clicks reused a fixture process lifetime')


def replay_pointer(output, identity, display_cleanup):
    require((identity['card'], identity['platform']) == (CARD, PLATFORM) and
            (identity['released']['wheelSha256'], identity['released']['sourceSha']) == (DIGEST, RELEASE),
            'wrong installed pointer identities')
    displays, cleanup = verified_display(output, identity, display_cleanup)
    observations = {'candidate': {}, 'reference': {}}
    for stage in (*BASE, *OFFSET, *RESTORED):
        for side in sides(stage):
            for cell in stage_cells(stage, side):
                rows = read_cell(output, identity, stage, side, cell)
                if stage == 'offset':
                    check_offset_placement(rows[0], *displays)
                for row in rows:
                    key = stage, row['scenario']
                    require(key not in observations[side], 'reused pointer scenario')
                    observations[side][key] = row
    native, released = observations['candidate'], observations['reference']
    require_separate_click_receivers(released['click', 'ordinary-with-secondary'], released['click', 'scoped-xpath'])
    return anchors(native, released, cleanup)
