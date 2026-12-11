"""One read-only phase observation of the exact archived Intel launch candidate."""

import argparse
import asyncio
import ctypes
import json
import os
import re
import shutil
import struct
import subprocess
import tarfile
import zipfile
from pathlib import Path
from typing import NamedTuple

import psutil

from . import native_install_journey as journey
from .native_install_intel_shim import CONFIGURATION_REFUSAL, EXPECTED_CLR, PLATFORM, read_arm
from .native_install_preservation import run as run_process
from .native_install_runner import TESTS, admit, require, run, save, sha256

SOURCE = '781ff472aef23660e90d56ee2c0cf1c987ee53b1'
ARTIFACT = 16524747218
ARTIFACT_SHA = '2885c63dc589dcbaa80014d3a49f7d46e1747dc2abffd95c7ff8cc466ee57e0a'
PACKAGE_SHA = '28a350639216be595b042a31704cba339de92ae31ece6c50e1e4c049fd50096d'
HOST_SHA = '768c25f2c9ca19d2c80ed6b9fe71e4f0f90e89d19d188c568e35c1418bcff72d'
CLR_UUID = 'ED32BCB6-C3FE-310E-8F66-37D1466CA15A'
DBI_UUID = '8A2FCE2D-1C41-3B71-ACAC-193CD61610A9'
MARKER = 'from-tool'
MAX_REPORT = 2 * 1024 * 1024
_PROCESS = re.compile(r'^Process:[ \t]+[^\n]+? \[(\d+)\] \[unique pid (\d+)\][ \t]*$', re.MULTILINE)
_FRAME = re.compile(r'^( +)\*?([1-9]\d*) +(.+?)(?: \+ \d+)? \(([^ ()]+) \+ \d+\) '
                    r'\[0x[\da-fA-F]+\](?: .*)?$')
_CORE = 'libcoreclr.dylib'
_DBI = 'libmscordbi.dylib'
_ADAPTER = 'netcoredbg'
_WAIT = frozenset({('PAL_NotifyRuntimeStarted', _CORE), ('NotifyRuntimeUsingSemaphores', _CORE)})
_DBI_PHASES = frozenset({
    'CoreCLRCreateCordbObject', 'CoreCLRCreateCordbObject3', 'CoreCLRCreateCordbObjectEx',
    'Cordb::Initialize', 'Cordb::DebugActiveProcess', 'Cordb::DebugActiveProcessCommon',
    'Cordb::DebugActiveProcessEx', 'DbgTransportTarget::GetTransportForProcess',
})


class Peer(NamedTuple):
    pid: int
    birth: float
    unique: int
    image: str
    uid: int

    def receipt(self):
        return {'pid': self.pid, 'birth': self.birth, 'uniqueId': self.unique}


def _heavy_phases(section):
    stack, in_thread = [], False
    config_samples, waiting, advanced, dbi = 0, False, False, False
    for line in section.splitlines():
        if line.startswith('  Thread '):
            stack.clear()
            in_thread = True
        elif in_thread and (frame := _FRAME.fullmatch(line)):
            indent, count, symbol, image = frame.groups()
            depth = len(indent)
            while stack and stack[-1][0] >= depth:
                stack.pop()
            function = symbol.split('(', 1)[0].removeprefix('_')
            if function == 'netcoredbg::ManagedDebuggerHelpers::RunProcess' and image == _ADAPTER:
                config_samples = max(config_samples, int(count))
            if function == 'sem_wait' and image in ('libsystem_kernel.dylib', 'libsystem_c.dylib'):
                waiting |= any((name, binary) in _WAIT for _, name, binary in stack)
            if function in ('read', 'read_nocancel') and image == 'libsystem_kernel.dylib':
                waiting |= any((name, binary) == ('NotifyRuntimeUsingPipes', _CORE)
                               for _, name, binary in stack)
            advanced |= (function, image) == ('Debugger::StartupPhase2', _CORE)
            dbi |= image == _DBI and function in _DBI_PHASES
            stack.append((depth, function, image))
        elif not line.startswith(' '):
            stack.clear()
            in_thread = False
        elif '<patched truncated backtrace>' in line:
            stack.clear()
    return config_samples, waiting, advanced, dbi


def reduce_spindump(raw, adapter, target):
    if len(raw) > MAX_REPORT or b'\x00' in raw or not raw.endswith(b'\n'):
        return {'status': 'unusable-report'}
    try:
        report = raw.decode('utf-8')
    except UnicodeError:
        return {'status': 'unusable-report'}
    sections = list(_PROCESS.finditer(report))
    owners = {(peer.pid, peer.unique): peer for peer in (adapter, target)}
    if len(re.findall(r'^Process:', report, re.MULTILINE)) != 2 or len(sections) != 2 or {
        tuple(map(int, row.groups())) for row in sections
    } != owners.keys():
        return {'status': 'unconfirmed-report-identity'}
    accepted = {}
    for index, row in enumerate(sections):
        peer = owners[tuple(map(int, row.groups()))]
        next_start = sections[1].start() if index == 0 else len(report)
        text = report[row.end():next_start]
        paths = re.findall(r'^Path:[ \t]+(/[^\n]+)$', text, re.MULTILINE)
        uids = re.findall(r'^UID:[ \t]+(\d+)$', text, re.MULTILINE)
        if (len(paths) != 1 or not journey.same_file(paths[0], peer.image)
                or uids != [str(peer.uid)]):
            return {'status': 'unconfirmed-report-identity'}
        counts = re.findall(r'^Num samples:[ \t]+([1-9]\d*) \((\d+)-(\d+)\)$', text, re.MULTILINE)
        if len(counts) != 1:
            return {'status': 'unusable-report'}
        count, first, last = map(int, counts[0])
        if last - first + 1 != count:
            return {'status': 'unusable-report'}
        accepted[peer.pid] = (count, first, last), _heavy_phases(text)
    adapter_range, (configuration, _, _, dbi) = accepted[adapter.pid]
    target_range, (_, waiting, advanced, _) = accepted[target.pid]
    if adapter_range != target_range or configuration != adapter_range[0]:
        return {'status': 'configuration-window-unconfirmed'}
    return {'status': 'observed' if waiting or advanced or dbi else 'phase-unobservable',
            'adapter': adapter.receipt(), 'target': target.receipt(), 'configurationPending': True,
            'targetContinueWait': waiting or None, 'targetPastStartupNotify': advanced or None,
            'adapterDbiInit': dbi or None}


def owned_peer(lifetime, image, *, parent=None, program=None):
    pid, birth = lifetime
    info = ctypes.CDLL('/usr/lib/libproc.dylib').proc_pidinfo
    info.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int]
    info.restype = ctypes.c_int

    def unique_id():
        # XNU proc_uniqidentifierinfo: UUID followed by the process unique id.
        data = ctypes.create_string_buffer(56)
        if info(pid, 17, 0, data, len(data)) != len(data):
            return 0
        return struct.unpack_from('=Q', data, 16)[0]

    try:
        unique = unique_id()
        process = psutil.Process(pid)
        uid = os.getuid()
        if (not unique or process.create_time() != birth or process.status() == psutil.STATUS_ZOMBIE
                or tuple(process.uids()) != (uid, uid, uid)
                or not journey.same_file(process.exe(), image)
                or (parent is not None and process.ppid() != parent)
                or (program is not None and str(program) not in process.cmdline())
                or unique_id() != unique or psutil.Process(pid).create_time() != birth):
            return None
        return Peer(pid, birth, unique, str(image), uid)
    except (OSError, psutil.Error):
        return None


async def observe_pending(family, pending, program, sdk, companion, images, runtime):
    adapters, targets = family.current_adapters(companion.adapter), family.current_targets()
    if len(adapters) > 1 or len(targets) > 1:
        return {'status': 'ambiguous-owned-identities'}
    if not adapters or not targets:
        return None
    shim = images.observe(adapters, companion.adapter)['loaded']['libdbgshim.dylib']
    clr = runtime.observe(targets)['loadedCoreClr']
    if shim is None or clr is None:
        return None
    if (shim['uuid'].upper() != companion.shim_uuid or shim['adjacentToAdapter'] is not True
            or clr['uuid'].upper() != CLR_UUID or clr['frameworkPatch'] != EXPECTED_CLR):
        return {'status': 'unexpected-loaded-images'}

    def pair():
        try:
            descendants = family.lineage(family.owner)
        except journey.LineageIncompleteError:
            return None
        if not all(pid in descendants for pid, _ in (adapters[0], targets[0])):
            return None
        adapter = owned_peer(adapters[0], companion.adapter)
        if adapter is None:
            return None
        target = owned_peer(targets[0], sdk, parent=adapter.pid, program=program)
        return (adapter, target) if target is not None else None

    original = pair()
    if original is None or original[0].pid == original[1].pid:
        return {'status': 'unconfirmed-original-identities'}
    adapter, target = original
    if pending.done():
        return {'status': 'start-ended-before-observation'}
    try:
        sample = await asyncio.to_thread(
            subprocess.run,
            ['/usr/bin/sudo', '-n', '/usr/sbin/spindump', str(adapter.pid), '1', '100',
             '-onlyTarget', '-proc', str(target.pid), '-heavy', '-noFile', '-noBinary',
             '-timelimit', '3'],
            timeout=4, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env={'PATH': '/usr/bin:/usr/sbin:/bin:/sbin', 'LC_ALL': 'C'}, check=False)
    except subprocess.TimeoutExpired:
        return {'status': 'sampler-timeout'}
    except OSError:
        return {'status': 'sampler-unavailable'}
    if sample.returncode != 0:
        return {'status': 'sampler-refused-or-failed'}
    if pending.done():
        return {'status': 'start-ended-before-readback'}
    if (not family.sample(program) or family.current_adapters(companion.adapter) != adapters
            or family.current_targets() != targets or pair() != original):
        return {'status': 'unconfirmed-original-readback'}
    phase = reduce_spindump(sample.stdout, adapter, target)
    dbi = images.observe(adapters, companion.adapter)['loaded'][_DBI]
    if phase.get('adapterDbiInit') and (dbi is None or dbi['uuid'].upper() != DBI_UUID
                                        or dbi['frameworkPatch'] != EXPECTED_CLR):
        return {'status': 'unconfirmed-dbi-image'}
    return phase


def unpack_original(original, root):
    require(sha256(original) == ARTIFACT_SHA, 'wrong GitHub artifact bytes')
    package = root / 'candidate.tar.gz'
    with zipfile.ZipFile(original) as artifact, package.open('xb') as copy:
        members = [item for item in artifact.infolist() if item.filename == package.name]
        require(len(members) == 1, 'ambiguous candidate package')
        with artifact.open(members[0]) as member:
            shutil.copyfileobj(member, copy)
    require(sha256(package) == PACKAGE_SHA, 'candidate does not match the failed qualification')
    with tarfile.open(package, 'r:gz') as archive:
        archive.extractall(root / 'installed', filter='data')
    host = root / 'installed/NetCoreDbg.Mcp.Stateless'
    require(os.access(host, os.X_OK) and sha256(host) == HOST_SHA, 'unexpected archived apphost')
    return host


async def capture(original):
    root = admit(PLATFORM)
    require(journey.INTEL_MAC and os.environ.get('GITHUB_RUN_ATTEMPT') == '1'
            and os.environ.get('NCD_INTEL_RUNTIME_OBSERVE') == '1',
            'requires the selected first Intel diagnostic')
    run('git', 'diff', '--quiet', SOURCE, 'HEAD', '--', 'tests/fixtures/NativePauseApp',
        'host/NetCoreDbg.Mcp.Stateless/IntelNet8Debugger.json')
    root.mkdir()
    host = unpack_original(original, root)
    sdk_name = shutil.which('dotnet')
    require(sdk_name is not None, 'missing pinned .NET SDK')
    sdk = Path(sdk_name).resolve(strict=True)
    runtimes = sdk.parent / 'shared/Microsoft.NETCore.App'
    require(journey.same_file(sdk.parent, Path(os.environ['RUNNER_TEMP']) / 'ncd010-intel-dotnet')
            and {version.name for version in (sdk.parent / 'sdk').iterdir()} == {'8.0.428'}
            and {version.name for version in runtimes.iterdir()} == {EXPECTED_CLR},
            'Intel observer did not select the private 8.0.428 SDK and pinned runtime')
    work, scratch, evidence = root / 'candidate', root / 'private', root / 'evidence'
    for directory in (work, scratch, evidence):
        directory.mkdir(mode=0o700)
    app = work / 'client-project'
    shutil.copytree(TESTS / 'fixtures/NativePauseApp', app,
                    ignore=shutil.ignore_patterns('bin', 'obj'))
    project = app / 'NativePauseApp.csproj'
    env = journey.private_env(work, PLATFORM, sdk, host, True)
    run(sdk, 'build', project, '-c', 'Debug', '--disable-build-servers', cwd=app)
    journey.marker_file(app)
    save(app / '.netcoredbg-mcp.launch.json', {
        'defaultProfile': 'install',
        'profiles': {'install': {'env': {journey.PROFILE: 'from-profile'}}},
    })
    cwd = work / 'cwd-project/nested'
    cwd.mkdir(parents=True)
    journey.marker_file(cwd.parent)
    (cwd.parent / 'cwd-project.csproj').write_text('<Project />', encoding='utf-8')
    setup = await run_process(host, ['--legacy-compat', '--setup'], cwd=work, env=env)
    require(setup['code'] == 0 and 'Downloaded a verified managed debugger.' in setup['stderr'],
            'archived candidate did not provision the stock entry')
    config = journey.register(work / 'client.json', json.loads(setup['stdout']), host, env)
    companion = journey.installed_intel_companion(PLATFORM, host)
    error = None
    try:
        await journey.exchange(
            'candidate-emitted', host, config, cwd, env, app, app, project, scratch, native=True,
            launches=((False, MARKER),), expected_adapter=companion, startup_probe=observe_pending,
        )
    except Exception as failure:
        error = type(failure).__name__
    trace = scratch / 'candidate-emitted-sdk.jsonl'
    require(journey.failed_peer_drained(trace, host), 'unconfirmed original SDK family cleanup')
    outcome = read_arm(trace, error)
    rows = (json.loads(line) for line in trace.read_bytes().splitlines())
    phases = [row for row in rows if row.get('kind') == 'intel-startup-phase']
    require(len(phases) == 1 and companion is not None, 'no original startup observation')
    phase = phases[0]
    pinned = ((outcome['shim'] or '').upper() == companion.shim_uuid
              and (outcome['runtime'] or '').upper() == CLR_UUID)
    if not pinned and phase['status'] in ('observed', 'phase-unobservable'):
        phase = {'status': 'unconfirmed-loaded-images-at-readback'}
    reply = ('managed-main' if outcome['main'] else 'configuration-refused-80004005'
             if outcome['refusal'] == CONFIGURATION_REFUSAL else 'other-outcome')
    save(evidence / 'observation.json', {
        'candidateSource': SOURCE, 'observerSource': os.environ['GITHUB_SHA'],
        'packageArtifact': ARTIFACT, 'packageSha256': PACKAGE_SHA,
        'runId': int(os.environ['GITHUB_RUN_ID']), 'attempt': 1,
        'status': 'diagnostic-only', 'startOutcome': reply,
        'originalImagesConfirmed': pinned or None, 'ownedCleanup': True, 'phase': phase,
    })
    require(pinned and (reply == 'managed-main' or (reply == 'configuration-refused-80004005'
            and phase['status'] == 'observed')), 'Inconclusive Intel startup; see observation.json')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifact', type=Path)
    asyncio.run(capture(parser.parse_args().artifact))
