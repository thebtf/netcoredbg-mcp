"""Capture and verify the installed NCD-031 pointer actions in one hosted job."""

import argparse
import asyncio
import json
import os
import re
import shutil
from functools import partial
from pathlib import Path
from zipfile import ZipFile

from . import native_pointer_qualification_replay as replay
from .installed_python_reference import REFERENCE, compare, fetch_wheel, install_and_capture, release_dependencies
from .native_replacement_bootstrap import unpack
from .native_replacement_verify import encoded, identity, load, require, save, sha256, stream_sha256
from .native_target_binding_consumer import require_runner
from .native_window_discovery_runner import capture_side, fixture_runtime

MEMBERS = ('NetCoreDbg.Mcp.Stateless.exe', 'NetCoreDbg.Mcp.Stateless.dll', 'coreclr.dll', 'bridge/FlaUIBridge.exe')
STAGES = {
    'click': ('click', replay.scroll.owned_click_journey),
    'physical': ('physical-click', replay.physical.journey),
    'minimized': ('minimized-click-corrective', replay.minimized.journey),
    'element': ('element-gestures', partial(replay.element.journey, qualify=True)),
    'drag': ('owned-drag', replay.drag.journey),
    'hover': ('owned-hover', partial(replay.hover.journey, qualify=True)),
    'scroll': ('scroll', partial(replay.scroll.journey, profile='primary', qualify=True)),
    'released-drag': ('owned-drag', replay.drag.journey),
}
POST_RESTORE_CLICK = 'click'
BASE_STAGES = tuple(stage for stage in STAGES if stage != POST_RESTORE_CLICK)


def release_observations(root, archives=None):
    def original(stage):
        return replay.reference_cell(root, stage, path=(archives or {}).get(stage))

    click = original('click')
    req, before, after, raw = click.bracket('click-sample', ('click-sample',), 'before-click', 'after-click', historical=True)
    require(req.name == 'ui_click' and req.arguments == {'automation_id': 'PointerTarget'} and
            not req.error and req.body.get('clicked') is True and req.body.get('method') == 'InvokePattern' and
            after['buttonClicks'] == before['buttonClicks'] + 1 and not replay.delta(before, after), 'original wheel did not invoke the Button once')
    historical_decoy(raw)
    result = {'ui_click': [{**raw, 'origin': click.origin, 'outcome': 'provider-activation'}]}
    offset = original('minimized')
    replay.minimized.replay(offset.target, offset.decoy, offset.pairs, side='reference')
    result['ui_click_at'] = []
    for mode in replay.minimized.MODES:
        _, _, _, raw = offset.bracket(f'{mode}/minimized', (f'{mode}/after',), f'{mode}/before', historical=True)
        result['ui_click_at'].append({**raw, 'origin': offset.origin, 'outcome': 'restored-and-clicked'})
    fallback = original('fallback')
    outcomes = replay.fallback.replay(fallback.frames, fallback.target, fallback.decoy)
    for mark, tool, _, _ in replay.fallback.CASES:
        _, _, _, raw = fallback.bracket(mark + '/before', (mark + '/after',), historical=True)
        result.setdefault(tool, []).append({**raw, 'origin': fallback.origin, 'outcome': outcomes[mark]['outcome']})
    scroll = original('scroll')
    req, before, after, raw = scroll.bracket('scroll-sample', ('scroll-sample',), 'before-scroll', 'after-scroll', historical=True)
    require(req.name == 'ui_scroll' and req.arguments == {'automation_id': 'PointerScroll'} and
            req.error == "'FlaUIBackend' object has no attribute '_app'" and req.response['result']['isError'] is False,
            'released scroll refusal did not come from the original application envelope')
    replay.scroll.require_effect(before, after)
    historical_decoy(raw)
    result['ui_scroll'] = [{**raw, 'origin': scroll.origin, 'outcome': 'released-refusal-without-scroll'}]
    return result


def historical_decoy(raw):
    first, last = (row['observation'] for row in raw['decoy'])
    target = raw['target'][0]['observation']
    require(replay.lifetime(first, 'handle') == replay.lifetime(last, 'handle') and first['pid'] != target['pid'] and
            int(first['handle']) != int(target['hwnd']) and first['sampledSeq'] < last['sampledSeq'] and
            all(first['events'][name] == last['events'][name] for name in ('key', 'mouse', 'invoke')),
            'historical decoy identity, fresh sample or no-effect evidence is missing')


def group_profiles(observations):
    schema = replay.profiles()
    rows = {f'tool:{tool}': [] for tool in schema}
    rows.update({f'tool:{tool}/{key}': [] for tool, args in schema.items() for key in args})
    for row in observations:
        request = row['call']['request']['params']
        tool = request['name']
        require(tool in schema, 'unknown pointer tool in evidence')
        if row['outcome'] in ('refused-without-effect', 'unknown-with-observed-release'):
            continue
        require(request['arguments'].keys() <= schema[tool].keys(), f'unsupported operand in successful {tool} call')
        rows[f'tool:{tool}'].append(row)
        for key, value in request['arguments'].items():
            if value is not None and value != [] and value != '':
                rows[f'tool:{tool}/{key}'].append(row)
    missing = [key for key, matches in rows.items() if not matches]
    require(not missing, f'missing positive original pointer coverage: {", ".join(missing)}')
    return rows


def topology(root, stamp, offset):
    path = root / 'raw' / 'display-topology.json'
    info = load(path)
    require(info['status'] == 'INSTALLED_CLICK_OBSERVED' and info['mode'] == 'guest-publisher' and
            all(str(info['runner'][key]) == str(stamp[field]) for key, field in (
                ('sha', 'sourceSha'), ('runId', 'runId'), ('attempt', 'attempt'), ('jobId', 'jobId'))) and
            info['runner']['job'] == 'parity',
            'wrong exact installed display observation')
    require(info['cleanup']['status'] == 'completed' and info['cleanup']['errors'] == [] and
            all(info['cleanup'][key] is True for key in ('deviceAbsent', 'packageAbsent', 'layoutRestored')) and
            info['publisher']['baselineRestored'] is True and info['edid']['admission'] == 'ADMITTED',
            'display device, package, layout or publisher was not restored')
    require(len([step for step in info['stages'] if step['name'] == 'pointer.installed-click' and step['state'] == 'completed']) == 1,
            'offset click was missing or repeated')
    def layout(rows):
        return {row['Name']: (row['Primary'], row['Dpi'], (row['Left'], row['Top'], row['Right'], row['Bottom']))
                for row in rows}

    initial, during, final = (layout(info[key]) for key in ('before', 'during', 'after'))
    require(initial == final and during == layout(info['afterClick']) and len(during) == len(initial) + 1 and
            all(during.get(name) == display for name, display in initial.items()), 'live or restored display geometry differs')
    observations = {row['Name']: row for row in info['during']}
    primaries = [name for name, (primary, *_) in during.items() if primary is True]
    require(len(primaries) == 1 and primaries[0] in initial, 'missing original primary display')
    secondary = next(iter(during.keys() - initial.keys()))
    check_offset_placement(offset, *(replay.physical.Display.from_witness(observations[name])
                                     for name in (primaries[0], secondary)))
    return {'path': 'raw/display-topology.json', 'sha256': sha256(path)}


def check_offset_placement(offset, primary, secondary):
    replay.physical.require_extended_pair(primary, secondary)
    request = offset['call']['request']
    point = request['params']['arguments']
    target, other = offset['target'][0]['observation'], offset['decoy'][0]['observation']['pointer']
    placement = offset['placement']
    require(placement['nextRequest'] == request['id'] + 1, 'offset windows belong to another call')
    for name, observed, display in (('target', target, secondary), ('decoy', other, primary)):
        window = placement['observation'][name]
        require(tuple(window['window']) == replay.lifetime(observed) and observed['dpi'] == display.dpi,
                f'{name} placement is not the bracketed receiver')
        moments = [replay.physical.Display(row['monitor'], row['dpi'], tuple(row['bounds']))
                   for row in (window['before'], window['after'])]
        for moment in moments:
            replay.physical.require_display(moment, display)
        require(moments[0] == moments[1], f'{name} window moved during the offset click')
        if name == 'target':
            x, y = point['x'], point['y']
            require(moments[0].contains((x, y, x + 1, y + 1)), 'click was outside the witnessed secondary receiver')


def checked_evidence(root, stamp, *, write):
    require(sha256(root / 'ProviderAttachFixture.dll') == stamp['fixtureSha256'] and
            sha256(root / 'ProviderAttachFixture.exe') == stamp['fixtureExeSha256'], 'staged fixture bytes changed')
    original = release_observations(root)
    observed = []
    for stage in (*STAGES, 'offset'):
        rows = read_stage(root, stamp, stage)
        if stage == 'released-drag':
            original['ui_drag'] = rows
        else:
            observed.extend(rows)
    display = topology(root, stamp, next(row for row in observed if row['stage'] == 'offset'))
    profiles = group_profiles(observed)
    positives = [row for row in observed if row['outcome'] not in ('refused-without-effect', 'unknown-with-observed-release')]
    safety = [row for row in observed if row not in positives or row['scenario'] in ('offset', 'after-cancel')]
    by_id = {replay.CASES[0]: positives, replay.CASES[1]: safety, **profiles}
    header = {key: stamp[key] for key in replay.HEADER}
    index = {}
    for key, rows in by_id.items():
        tools = {row['call']['request']['params']['name'] for row in rows}
        require(rows and tools <= original.keys() and all(original[tool] for tool in tools), f'{key}: missing released observations')
        filename = key.replace('tool:', '').replace('/', '-')
        locator = f'traces/{filename}.json'
        note = '; '.join(f"{row['stage']}/{row['scenario']} {row['outcome']}" for row in rows)
        if 'ui_scroll' in tools:
            note += '. The released FlaUI wrapper refused without viewport movement; native uses provider scroll.'
        if 'ui_hover' in tools:
            note += '. The retained bridge-less released wheel refused hover; this is evidence for that profile only.'
        index[key] = {'id': key, 'status': 'PRODUCT_WORKS', 'observed': note, 'source': locator}
        trace = {**header, 'records': [{'id': key, 'observed': note,
                  'request': {'calls': [row['call']['request'] for row in rows]},
                  'actual': {'observations': rows, **({'displayCleanup': display} if key == replay.CASES[1] else {})},
                  'reference': {'observed': {tool: original[tool] for tool in sorted(tools)}}}]}
        persist(root / locator, trace, write)
    persist(root / 'profiles.json', {**header, 'rows': [index[key] for key in profiles]}, write)
    return {**header, **{key: stamp[key] for key in ('runId', 'attempt', 'jobId', 'hostSha256')},
            'ownedCleanup': True, 'coverage': {'tools': list(replay.TOOLS), 'prompts': [], 'resources': []},
            'cases': [index[key] for key in replay.CASES],
            'artifact': f"{replay.CARD}-windows-x64-{stamp['runId']}-{stamp['attempt']}"}


def read_stage(root, stamp, stage):
    side = 'reference' if stage == 'released-drag' else 'candidate'
    cell = replay.installed_cell(root, stamp, stage, side=side)
    rows = replay.records(cell, stage)
    return replay.accounted_records(cell, stage, rows)


def persist(path, data, write):
    require(len(encoded(data)) <= 4 * 1024**2, f'formal trace exceeds the judge member limit: {path.name}')
    if write:
        path.parent.mkdir(exist_ok=True)
        save(path, data)
    else:
        require(load(path) == data, f'evidence index differs from replayed observations: {path.name}')


def file_members(package):
    with ZipFile(package) as archive:
        members = {}
        for name in MEMBERS:
            with archive.open(name) as stream:
                members[name] = stream_sha256(stream)
        return members


def environment():
    env = os.environ
    sha = env['GITHUB_SHA']
    require_runner(sha)
    require(env['PARITY_CARD'] == replay.CARD and env['PARITY_MODE'] == 'qualification' and
            env['GITHUB_JOB'] == 'parity' and env['GITHUB_EVENT_NAME'] == 'workflow_dispatch' and
            env['PARITY_READ_PROFILE'] == 'primary' and env['GITHUB_RUN_ATTEMPT'] == '1', 'wrong NCD-031 qualification cell')
    run, attempt, job = (int(env[key]) for key in ('GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'PARITY_JOB_ID'))
    scratch = Path(env['PARITY_SCRATCH']).resolve(strict=True)
    require(scratch == Path(env['RUNNER_TEMP']).resolve(strict=True) / f'native-replacement-{run}-{attempt}', 'unowned scratch')

    def staged(path):
        path = Path(path).resolve(strict=True)
        require(path.is_file() and path.is_relative_to(scratch), f'unowned staged member: {path.name}')
        return path

    package, debugger = staged(env['PARITY_PACKAGE']), staged(env['PARITY_DEBUGGER'])
    fixture = staged(scratch / 'ProviderAttachFixture' / 'ProviderAttachFixture.dll')
    reference = staged(scratch / 'reference-bridge' / 'FlaUIBridge.exe')
    root = scratch / 'evidence'
    workspace = scratch / 'installed-pointer-qualification'
    install = workspace / 'candidate'
    stamp = {**identity(package, sha, env['PARITY_RUNNER_IMAGE'], run, attempt, job), 'card': replay.CARD,
             'packageMembers': file_members(package), 'fixtureSha256': sha256(fixture), 'fixtureExe': str(staged(fixture.with_suffix('.exe'))),
             'fixtureExeSha256': sha256(fixture.with_suffix('.exe')), 'stockDebugger': str(debugger),
             'stockDebuggerSha256': sha256(debugger), 'referenceBridgeSha256': sha256(reference),
             'installedHost': str(install / MEMBERS[0]), 'installedBridge': str(install / MEMBERS[-1]),
             'fixtureRuntime': str(workspace / 'fixture-runtime/dotnet.exe')}
    return scratch, root, workspace, package, fixture, debugger, reference, stamp


def verify_install(workspace, stamp):
    install = workspace / 'candidate'
    require(stamp['packageMembers'][MEMBERS[0]] == stamp['hostSha256'] and
            all(sha256(install / member) == expected for member, expected in stamp['packageMembers'].items()),
            'installed package members no longer identify the candidate')


async def capture_stage(root, workspace, stamp, stage, paths, journey, pointer_case, *, side=None, profile='primary'):
    output = root / 'raw' / stage
    output.mkdir(parents=True)
    save(output / 'identity.json', stamp)
    previous = os.environ.get('PARITY_POINTER_CASE')
    os.environ['PARITY_POINTER_CASE'] = pointer_case
    try:
        decoy_environment = {'NATIVE_DISCOVERY_POINTER': '1'}
        decoy_environment['NATIVE_DISCOVERY_PHYSICAL_CLICK_WITNESS'] = '1'
        side = side or ('reference' if stage == 'released-drag' else 'candidate')
        proof = {}
        await capture_side(side, 'wpf', paths, workspace / stage, output, proof, profile,
                           journey=journey, tools=replay.TOOLS, decoy_environment=decoy_environment)
        require(replay.drained({'peer': proof[side], 'decoy': proof[side + 'Decoy']}),
                f'{stage}: earlier peer or receiver did not retire naturally')
    except Exception as error:
        try:
            save(output / 'failure.json', {'cell': stage, 'side': side, 'profile': profile,
                                          'errorType': type(error).__name__, 'error': str(error)})
        except OSError as retention_error:
            error.add_note(f'Could not retain pointer failure index: {retention_error}')
        raise
    finally:
        if previous is None:
            os.environ.pop('PARITY_POINTER_CASE')
        else:
            os.environ['PARITY_POINTER_CASE'] = previous


async def capture_base(scratch, root, workspace, package, fixture, debugger, reference_bridge, stamp):
    retained = root / 'reference'
    retained.mkdir(parents=True)
    for artifact, *_ in replay.ORIGINALS.values():
        name = artifact + '.zip'
        shutil.copyfile(scratch / 'pointer-originals' / name, retained / name)
    release_observations(root)
    workspace.mkdir()
    host = unpack(package, workspace / 'candidate')
    verify_install(workspace, stamp)
    wheel = fetch_wheel(workspace)
    release_env = workspace / 'released'
    compare(REFERENCE, install_and_capture(release_env, wheel, release_dependencies(workspace), debugger))
    reference = release_env / 'env/Scripts/netcoredbg-mcp.exe'
    dotnet = shutil.which('dotnet')
    require(dotnet is not None, 'no hosted desktop fixture runtime')
    runtime = fixture_runtime(Path(dotnet).resolve(strict=True), workspace / 'fixture-runtime')
    require(runtime == Path(stamp['fixtureRuntime']), 'wrong installed fixture runtime')
    for source in (fixture, fixture.with_suffix('.exe')):
        shutil.copyfile(source, root / source.name)
    paths = (fixture, host, Path(stamp['installedBridge']), debugger, runtime)
    for stage in BASE_STAGES:
        pointer_case, journey = STAGES[stage]
        print(f'Capturing installed pointer stage {stage}', flush=True)
        selected = (fixture, reference, reference_bridge, debugger, runtime) if stage == 'released-drag' else paths
        await capture_stage(root, workspace, stamp, stage, selected, journey, pointer_case)


def capture_prepared_pointer_base(prepared, debugger, output):
    """Capture both installed sides on baseline displays while PreparedPair is open."""
    from .native_pointer_pair_adapter import BASE, capture, inputs

    output, identity = inputs(prepared, debugger, output)
    asyncio.run(capture(prepared, output, identity, BASE))
    return identity


def capture_prepared_pointer_offset(prepared, debugger, output, identity, lease):
    """Capture the two offset clicks while PreparedPair and the display lease are open."""
    from .native_pointer_pair_adapter import OFFSET, capture, display_pair, inputs

    output, current = inputs(prepared, debugger, output)
    require(current == identity, 'prepared pointer inputs changed before the offset phase')
    displays = display_pair(lease.pair)
    asyncio.run(capture(prepared, output, identity, OFFSET, displays=displays, lease=lease))
    save(output / 'pointer' / 'offset-displays.json', list(lease.pair))


def capture_prepared_pointer_restored(prepared, debugger, output, identity):
    """Capture selector clicks after display restoration, before PreparedPair closes."""
    from .native_pointer_pair_adapter import RESTORED, capture, inputs, verified_display

    output, current = inputs(prepared, debugger, output)
    require(current == identity, 'prepared pointer inputs changed before restored selector clicks')
    verified_display(output, identity, load(output / 'display-topology.json'))
    asyncio.run(capture(prepared, output, identity, RESTORED))


def replay_prepared_pointer(output, identity, display_cleanup):
    """Return raw pointer anchors only after exact replay and confirmed display cleanup."""
    from .native_pointer_pair_adapter import replay_pointer

    return replay_pointer(output, identity, display_cleanup)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('originals', 'audit-reference', 'capture', 'capture-click', 'capture-offset', 'index', 'receipt', 'replay'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--package', type=Path)
    parser.add_argument('--source-sha')
    args = parser.parse_args()
    if args.action == 'originals':
        print(*(value[0] for value in replay.ORIGINALS.values()), sep='\n')
        return
    if args.action == 'audit-reference':
        if args.output is None:
            parser.error('--output must contain the original reference archives')
        for name, rows in release_observations(args.output).items():
            print(name, ', '.join(row['outcome'] for row in rows))
        return
    if args.action == 'replay':
        if args.output is None or args.package is None or args.source_sha is None:
            parser.error('replay requires --output, --package and --source-sha')
        stamp = load(args.output / 'raw/click/identity.json')
        expected = identity(args.package, args.source_sha, stamp['runnerImage'], stamp['runId'], stamp['attempt'], stamp['jobId'])
        expected['card'] = replay.CARD
        require(all(stamp[key] == value for key, value in expected.items()) and
                stamp['packageMembers'] == file_members(args.package), 'archive does not identify the exact candidate package')
        print(json.dumps(checked_evidence(args.output, stamp, write=False), indent=2))
        return
    scratch, root, workspace, package, fixture, debugger, bridge, stamp = environment()
    if args.action == 'capture':
        asyncio.run(capture_base(scratch, root, workspace, package, fixture, debugger, bridge, stamp))
        return
    verify_install(workspace, stamp)
    if args.action in ('capture-click', 'capture-offset'):
        runtime = Path(stamp['fixtureRuntime'])
        require(runtime.is_file(), 'installed fixture runtime was not staged')
        paths = (fixture, Path(stamp['installedHost']), Path(stamp['installedBridge']), debugger, runtime)
        if args.action == 'capture-click':
            pointer_case, journey = STAGES[POST_RESTORE_CLICK]
            asyncio.run(capture_stage(root, workspace, stamp, POST_RESTORE_CLICK, paths, journey, pointer_case))
        else:
            displays = tuple(map(replay.physical.Display.from_witness, json.loads(os.environ['NCD031_LIVE_TOPOLOGY'])))
            asyncio.run(capture_stage(root, workspace, stamp, 'offset', paths,
                                      partial(replay.physical.journey, topology=displays), 'physical-click'))
        return
    if args.action == 'index':
        checked_evidence(root, stamp, write=True)
        return
    result = checked_evidence(root, stamp, write=False)
    digests = {field: os.environ[key].removeprefix('sha256:') for field, key in (
        ('archiveSha256', 'PARITY_ARCHIVE_DIGEST'), ('packageArchiveSha256', 'PARITY_PACKAGE_ARCHIVE_DIGEST'))}
    require(all(re.fullmatch('[a-f0-9]{64}', value) for value in digests.values()), 'missing uploaded artifact or package digest')
    result.update(**digests, packageArtifact=f"package-{result['artifact']}", packageFile=package.name,
                  packageMembers={name: digest for name, digest in stamp['packageMembers'].items() if name != MEMBERS[0]})
    print('NATIVE_REPLACEMENT_EVIDENCE ' + json.dumps(result, separators=(',', ':')))


if __name__ == '__main__':
    main()
