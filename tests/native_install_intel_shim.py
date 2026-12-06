"""Compare two official DbgShim builds with the exact archived Intel install candidate."""

import argparse
import asyncio
import base64
import hashlib
import json
import os
import shutil
import tarfile
import zipfile
from pathlib import Path
from urllib.request import urlopen

from .native_install_journey import PROFILE, exchange, failed_peer_drained, marker_file, private_env, register
from .native_install_preservation import compare, run as run_process, snapshot
from .native_install_runner import TESTS, admit, require, run, save, sha256

PLATFORM = 'macos-x64'
SOURCE = '1b50ec480fede4e59fe73ec6d1e372e53b2a73d6'
ARTIFACT = 15820336007
ARTIFACT_HASH = '088280928305a8766330037a6b37ade6842dacf5fd510889541822600e0d6f22'
PACKAGE_HASH = '67cacc99fb2f21acc06c0da34bef783918efd99d619bb875bcb5be197b410bac'
HOST_HASH = 'a2444db525f78eb61bef76e0b9e5a5e11d59d495989a1627728377f93d01faa9'
ADAPTER_HASH = 'd3fc47b2ab894c81a8b3c8ac970c5b47ae7fc51423c1ea633ad4dece7d716020'
STOCK_SHIM_HASH = '771e88e0fce1c98a6ed08e1b8d87dfa76643d79d54109c0df8b9ca65b0ecf4c9'
SHIM = 'libdbgshim.dylib'
MARKER = 'from-tool'
VARIANT = '8.0.510501'
NUGET_ID = 'microsoft.diagnostics.dbgshim.osx-x64'
NUGET_SIZE = 200420
NUGET_SHA512 = '1wPnO5TDFnXf8NWOn0baOZ20EfQ6Q/XZuchjYhiN6V/oIkGFHFzQ1H5Pp+QpwCv5X0bD2AoDv/SXD+Wws7Lh3A=='
EXPECTED_CLR = '8.0.34'
CONFIGURATION_REFUSAL = "Configuration failed: Failed command 'configurationDone' : 0x80004005"


def unpack_candidate(original, root):
    require(sha256(original) == ARTIFACT_HASH, 'wrong GitHub artifact bytes')
    package = root / 'candidate.tar.gz'
    with zipfile.ZipFile(original) as artifact, artifact.open('candidate.tar.gz') as member, package.open('xb') as copy:
        require(sum(entry.filename == 'candidate.tar.gz' for entry in artifact.infolist()) == 1,
                'ambiguous candidate package')
        shutil.copyfileobj(member, copy)
    require(sha256(package) == PACKAGE_HASH, 'candidate does not match the failed qualification')
    installed = root / 'installed'
    installed.mkdir()
    with tarfile.open(package, 'r:gz') as archive:
        archive.extractall(installed, filter='data')
    host = installed / 'NetCoreDbg.Mcp.Stateless'
    require(sha256(host) == HOST_HASH and os.access(host, os.X_OK), 'wrong or non-executable apphost')
    return host


def fetch_variant(root):
    url = f'https://api.nuget.org/v3-flatcontainer/{NUGET_ID}/{VARIANT}/{NUGET_ID}.{VARIANT}.nupkg'
    nupkg = root / 'microsoft-shim.nupkg'
    with urlopen(url, timeout=20) as reply:
        data = reply.read(NUGET_SIZE + 1)
    require(len(data) == NUGET_SIZE and hashlib.sha512(data).digest() == base64.b64decode(NUGET_SHA512),
            'Microsoft package does not match the publisher catalog')
    nupkg.write_bytes(data)
    with zipfile.ZipFile(nupkg) as archive:
        member, = [item for item in archive.infolist() if item.filename == f'runtimes/osx-x64/native/{SHIM}']
        require(member.file_size == 441472, 'wrong Intel library member size')
        return archive.read(member)


def classify(control, variant):
    if not (control['shim'] and variant['shim'] and control['shim'] != variant['shim']
            and control['runtime'] and control['runtime'] == variant['runtime']):
        return 'UNCONFIRMED_LOADED_IMAGES'
    if control['refusal'] == CONFIGURATION_REFUSAL and variant['main']:
        return 'CONTROL_REFUSED_VARIANT_REACHED_MAIN'
    if control['main'] and variant['main']:
        return 'BOTH_REACHED_MAIN_INTERMITTENCY_UNRESOLVED'
    return 'NO_MATCHING_CONTROL_VARIANT_SPLIT'


def read_arm(path, error):
    rows = [json.loads(line) for line in path.read_bytes().splitlines()]
    starts = [row for row in rows if row.get('tool') == 'start_debug']
    require(len(starts) == 1 and starts[0]['arguments']['pre_build'] is False, 'expected exactly one no-build start')
    reply = starts[0]['reply']
    body = reply.get('structuredContent') or json.loads(reply['content'][0]['text'])
    body = body.get('result', body)
    windows = [row for row in rows if row.get('kind') == 'startup-window']
    require(len(windows) == 1, 'no independent startup window')
    observed = windows[0]
    adapter = next((row for row in rows if row.get('kind') == 'adapter-images'), {})
    shim = adapter.get('loaded', {}).get(SHIM) or {}
    target = [row.get('targetRuntime', row).get('loadedCoreClr') for row in rows
              if row.get('kind') in ('target-runtime', 'startup-window')]
    identities = {(row['pid'], row['birth'], row['uuid']) for row in target
                  if row and row['frameworkPatch'] == EXPECTED_CLR and row['uuid'] != 'no uuid'}
    target_uuid = next(iter(identities))[2] if len(identities) == 1 else None
    ready = any(row.get('kind') == 'managed-entry' and row.get('boundary') == 'ready-output'
                and row.get('entry', {}).get('pidRelation') == 'owned' for row in rows)
    shim_matches = (shim.get('adjacentToAdapter') is True and adapter.get('adapterLifetimeCount') == 1
                    and shim.get('uuid') != 'no uuid')
    return {'main': error is None and observed['succeeded'] is True and ready, 'refusal': body.get('error'),
            'durationSeconds': observed['seconds'], 'input': starts[0]['arguments'],
            'shim': shim.get('uuid') if shim_matches else None,
            'runtime': target_uuid, 'failure': error}


async def capture(original):
    root = admit(PLATFORM)
    require(os.environ.get('NCD_INTEL_RUNTIME_OBSERVE') == '1', 'loader witness is required')
    run('git', 'diff', '--quiet', SOURCE, 'HEAD', '--', 'host', 'bridge', 'tests/fixtures/NativePauseApp')
    root.mkdir()
    output = root / 'evidence'
    output.mkdir()
    host = unpack_candidate(original, root)
    sdk = Path(shutil.which('dotnet')).resolve(strict=True)
    work = root / 'stock'
    work.mkdir()
    env = private_env(work, PLATFORM, sdk, host, True)
    setup = await run_process(host, ['--legacy-compat', '--setup'], cwd=work, env=env)
    require(setup['code'] == 0, 'exact candidate could not provision its stock debugger')
    emitted = json.loads(setup['stdout'])
    stock = Path(emitted['mcpServers']['netcoredbg']['env']['NETCOREDBG_PATH']).resolve(strict=True)
    require(stock.is_relative_to(work / 'home') and sha256(stock) == ADAPTER_HASH and
            sha256(stock.with_name(SHIM)) == STOCK_SHIM_HASH, 'unexpected stock debugger or shim')

    variant = fetch_variant(root)
    copies = {arm: root / arm for arm in ('stock-shim', 'microsoft-shim')}
    for directory in copies.values():
        shutil.copytree(stock.parent, directory)
        require(not (directory / SHIM).is_symlink(), 'the trial must not write through a link')
    (copies['microsoft-shim'] / SHIM).write_bytes(variant)
    layout = {arm: snapshot(directory) for arm, directory in copies.items()}
    require(compare(*layout.values()) == {'added': [], 'removed': [], 'changed': [SHIM]},
            'more than the selected shim differs between arms')

    app = root / 'project'
    shutil.copytree(TESTS / 'fixtures/NativePauseApp', app, ignore=shutil.ignore_patterns('bin', 'obj'))
    project = app / 'NativePauseApp.csproj'
    run(sdk, 'build', project, '-c', 'Debug', cwd=app)
    marker_file(app)
    save(app / '.netcoredbg-mcp.launch.json', {'defaultProfile': 'install', 'profiles': {'install': {'env': {PROFILE: MARKER}}}})
    save(output / 'inputs.json', {'source': SOURCE, 'artifact': ARTIFACT, 'packageSha256': PACKAGE_HASH,
                                  'hostSha256': HOST_HASH, 'adapterSha256': ADAPTER_HASH, 'layout': layout,
                                  'variant': VARIANT, 'nugetSha512': NUGET_SHA512, 'expectedClr': EXPECTED_CLR})
    results = {}
    for arm, directory in copies.items():
        entry = emitted['mcpServers']['netcoredbg']
        peer = {**entry, 'env': {**entry['env'], 'NETCOREDBG_PATH': str(directory / stock.name)}}
        config = register(root / f'{arm}-client.json', {'mcpServers': {'netcoredbg': peer}}, host, env)
        label = f'{arm}-emitted'
        trace = output / f'{label}-sdk.jsonl'
        error = None
        try:
            await exchange(label, host, config, app, env, app, app, project, output,
                           native=True, launches=((False, MARKER),))
        except Exception as failure:
            error = str(failure)
        require(failed_peer_drained(trace, host), 'an earlier peer did not drain; do not start another arm')
        require(snapshot(directory) == layout[arm], 'the trial changed the selected library or its debugger')
        results[arm] = read_arm(trace, error)
        save(output / f'{arm}.json', results[arm])
    save(output / 'comparison.json', {'verdict': classify(*results.values()), 'ownedCleanup': True,
                                     'productStatus': 'NOT_QUALIFIED', 'arms': results})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact', type=Path)
    asyncio.run(capture(parser.parse_args().artifact))
