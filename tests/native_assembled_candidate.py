"""Build once per RID and receive the actual Actions upload in independent consumers."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tarfile
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import native_install_runner as installer
from . import native_posix_qualification as posix
from .native_install_runner import PLATFORMS, require, save, sha256

MARKER = 'NATIVE_CANDIDATE_V1 '
REPOSITORY = 'thebtf/netcoredbg-mcp'
BUNDLE_LIMIT = 256 * 1024 * 1024
SERVER = 'NetCoreDbg.Mcp.Stateless.dll'


@dataclass(frozen=True)
class Origin:
    platform: str
    source: str
    run: int
    attempt: int

    @property
    def artifact(self):
        return f'package-NCD-047-{self.platform}-{self.run}-{self.attempt}'

    @property
    def producer(self):
        return f'Build candidate / {self.platform}'

    @property
    def package(self):
        return 'candidate.zip' if self.platform == 'windows-x64' else 'candidate.tar.gz'

    def stamp(self):
        return dict(card='NCD-047', platform=self.platform, sourceSha=self.source, runId=self.run,
                    attempt=self.attempt, packageArtifact=self.artifact, packageFile=self.package)


def image_name(platform):
    return 'NetCoreDbg.Mcp.Stateless.exe' if platform == 'windows-x64' else 'NetCoreDbg.Mcp.Stateless'


def installed_identity(label, root):
    windows = label == 'windows-x64'
    image = image_name(label)
    required = (SERVER, 'coreclr.dll', 'YamlDotNet.dll', 'bridge/FlaUIBridge.exe') if windows else posix.package_members(label)
    paths = {}
    require(root.is_dir() and not root.is_symlink(), 'missing installed directory')
    for entry in root.rglob('*'):
        require(not entry.is_symlink(), 'unexpected installed link')
        if not entry.is_dir():
            require(entry.is_file(), 'unexpected installed special file')
            paths[entry.relative_to(root).as_posix()] = sha256(entry)
    require(all(name in paths and (root / name).stat().st_size for name in (image, *required)),
            'incomplete installed candidate')
    payload = hashlib.sha256(json.dumps(paths, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    return dict(hostSha256=paths[image], payloadSha256=payload, packageMembers={name: paths[name] for name in required})


def registration(origin, job_id, artifact_id, digest, package, installed):
    require(package.name == origin.package and re.fullmatch('[0-9a-f]{64}', digest), 'wrong upload identity')
    return {**origin.stamp(), **installed_identity(origin.platform, installed), 'producerJobId': job_id,
            'packageArtifactId': artifact_id, 'packageArchiveSha256': digest, 'packageSha256': sha256(package)}


def match_registration(origin, job, artifact, log):
    require(job['name'] == origin.producer and job['head_sha'] == origin.source and job['run_id'] == origin.run
            and job['run_attempt'] == origin.attempt and job['status'] == 'completed' and job['conclusion'] == 'success',
            'wrong or unsuccessful candidate producer')
    matches = re.findall(r'^(?:\d{4}-\d\d-\d\dT\S+\s+)?' + MARKER + r'(\{.*\})\r?$', log, re.MULTILINE)
    require(len(matches) == 1, 'missing or ambiguous candidate registration')
    data = json.loads(matches[0])
    require(artifact['expired'] is False and artifact['name'] == origin.artifact
            and artifact['workflow_run']['id'] == origin.run and artifact['workflow_run']['head_sha'] == origin.source
            and data['producerJobId'] == job['id'] and data['packageArtifactId'] == artifact['id']
            and artifact['digest'] == 'sha256:' + data['packageArchiveSha256']
            and all(data[k] == v for k, v in origin.stamp().items()), 'registration does not identify this upload')
    return data


def check_entries(entries, label):
    seen = set()
    executables = {image_name(label)}
    if label.startswith('linux-'):
        executables.update(posix.LINUX_HELPERS)
    if label == 'macos-x64':
        executables.add(posix.INTEL_COMPANION + '/netcoredbg')
    for entry in entries:
        if isinstance(entry, zipfile.ZipInfo):
            name = entry.filename
            mode = entry.external_attr >> 16
            require(stat.S_IFMT(mode) in (0, stat.S_IFREG) and not entry.is_dir()
                    and not entry.external_attr & 0x450, 'non-regular ZIP member')
        else:
            name = entry.name
            require(entry.isdir() or entry.isreg(), 'non-regular TAR member')
            if entry.isdir() and name == '.':
                continue
            name = name.removeprefix('./')
            if name in executables:
                require(entry.isreg() and entry.mode & 0o111, 'non-executable candidate member')
        path = PurePosixPath(name)
        require(path.parts and not path.is_absolute() and '..' not in path.parts and path.as_posix() == name
                and '\\' not in name and ':' not in name and name.casefold() not in seen, 'ambiguous archive member')
        seen.add(name.casefold())


def verify_install(inputs):
    root = Path(inputs['host']).parent
    label = inputs['platform']
    require(Path(inputs['host']) == root / image_name(label) and Path(inputs['server']) == root / SERVER,
            'substituted installed entry point')
    require(all(inputs[k] == v for k, v in installed_identity(label, root).items()), 'different installed bytes')
    package = Path(inputs['package'])
    require(not package.is_symlink() and sha256(package) == inputs['packageSha256'], 'candidate package changed')
    if label != 'windows-x64':
        require(os.access(inputs['host'], os.X_OK), 'apphost is not executable')


def install_upload(root, upload, origin, record):
    require(all(record[k] == v for k, v in origin.stamp().items()), 'wrong candidate reservation')
    require(upload.stat().st_size <= BUNDLE_LIMIT and sha256(upload) == record['packageArchiveSha256'],
            'different uploaded bytes')
    package = root / origin.package
    with zipfile.ZipFile(upload) as archive:
        member, = archive.infolist()
        require(member.filename == origin.package and 0 < member.file_size <= BUNDLE_LIMIT
                and not member.external_attr & 0x450 and stat.S_IFMT(member.external_attr >> 16) in (0, stat.S_IFREG),
                'expected the single registered candidate package')
        with archive.open(member) as source, package.open('xb') as sink:
            shutil.copyfileobj(source, sink)
    require(sha256(package) == record['packageSha256'], 'different inner candidate package')
    installed = root / 'installed'
    installed.mkdir()
    if origin.platform == 'windows-x64':
        with zipfile.ZipFile(package) as archive:
            check_entries(archive.infolist(), origin.platform)
            archive.extractall(installed)
    else:
        with tarfile.open(package, 'r:gz') as archive:
            check_entries(archive.getmembers(), origin.platform)
            archive.extractall(installed, filter='data')
    _, _, rid, clr = PLATFORMS[origin.platform]
    inputs = {**record, 'package': str(package), 'host': str(installed / image_name(origin.platform)),
              'server': str(installed / SERVER), 'rid': rid, 'runtimeLibrary': clr}
    verify_install(inputs)
    inputs.update(serverSha256=inputs['packageMembers'][SERVER], runtimeSha256=inputs['packageMembers'][clr])
    return inputs


def api(path):
    return ['gh', 'api', f'repos/{REPOSITORY}/actions/{path}']


def hosted_job(origin, name):
    path = f'runs/{origin.run}/attempts/{origin.attempt}/jobs?per_page=100'
    pages = json.loads(subprocess.check_output([*api(path), '--paginate', '--slurp']))
    job, = [job for page in pages for job in page['jobs'] if job['name'] == name]
    require(job['head_sha'] == origin.source and job['run_id'] == origin.run and job['run_attempt'] == origin.attempt,
            'different workflow reservation')
    return job


def binary_response(path):
    request = urllib.request.Request(f'https://api.github.com/repos/{REPOSITORY}/actions/{path}')
    request.add_unredirected_header('Authorization', f"Bearer {os.environ['GH_TOKEN']}")
    return urllib.request.urlopen(request, timeout=300)


def download_registered(root, origin):
    producer = hosted_job(origin, origin.producer)
    with binary_response(f"jobs/{producer['id']}/logs") as source:
        log = source.read().decode('utf-8-sig', errors='replace')
    listings = json.loads(subprocess.check_output(api(f'runs/{origin.run}/artifacts?name={origin.artifact}')))
    artifact, = listings['artifacts']
    record = match_registration(origin, producer, artifact, log)
    require(0 < artifact['size_in_bytes'] <= BUNDLE_LIMIT, 'oversized candidate upload')
    upload = root / 'upload.zip'
    with binary_response(f"artifacts/{artifact['id']}/zip") as source, upload.open('xb') as output:
        shutil.copyfileobj(source, output)
    require(upload.stat().st_size == artifact['size_in_bytes'], 'incomplete candidate transfer')
    return install_upload(root, upload, origin, record)


ASSEMBLED = 'candidate-assembled'


def require_assembly_dispatch(env):
    """Authenticate the original five-platform dispatch before a consumer admits any bytes."""
    expected = {
        'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_REPOSITORY': REPOSITORY,
        'GITHUB_REF': 'refs/heads/task/NCD-047', 'GITHUB_RUN_ATTEMPT': '1',
        'CANDIDATE_SCOPE': ASSEMBLED, 'CANDIDATE_MODE': 'qualification', 'CANDIDATE_RUN': '',
    }
    sha = env.get('GITHUB_SHA', '')
    require(all(env.get(key) == value for key, value in expected.items())
            and re.fullmatch(r'[0-9a-f]{40}', sha) and env.get('GITHUB_WORKFLOW_SHA') == sha
            and re.fullmatch(r'[1-9][0-9]*', env.get('GITHUB_RUN_ID', '')),
            'wrong assembled candidate reservation')
    event_file = env.get('GITHUB_EVENT_PATH')
    require(bool(event_file), 'missing original dispatch event')
    event = json.loads(Path(event_file).read_bytes())
    inputs = event.get('inputs')
    required = {'card': 'NCD-047', 'mode': 'qualification', 'scope': ASSEMBLED,
                'install_platform': 'all', 'read_profile': 'both', 'ui_batch': 'all'}
    require(isinstance(inputs, dict) and all(inputs.get(k) == v for k, v in required.items())
            and inputs.get('candidate_run', '') == ''
            and inputs.get('pointer_case', 'scroll') == 'scroll' and inputs.get('provider_slice', 'all') == 'all'
            and inputs.get('snapshot_case', 'normal') == 'normal', 'partial or replayed dispatch cannot qualify')


def producer_origin(current, replay, mode):
    if not replay:
        return current
    require(mode == 'diagnostic' and re.fullmatch(r'[1-9][0-9]*/[1-9][0-9]*', replay),
            'a prior run/attempt is only valid for a diagnostic')
    run, attempt = map(int, replay.split('/'))
    info = json.loads(subprocess.check_output(api(f'runs/{run}/attempts/{attempt}')))
    require(info['id'] == run and info['run_attempt'] == attempt and info['status'] == 'completed'
            and info['path'] == '.github/workflows/native-replacement.yml'
            and info['event'] == 'workflow_dispatch' and info['head_branch'] == 'task/NCD-047'
            and info['head_repository']['full_name'] == REPOSITORY, 'unexpected package producer')
    return Origin(current.platform, info['head_sha'], run, attempt)


def stage_windows_payload(root, inputs):
    temp = root.parent
    payload = temp / 'ncd-051-payload'
    proof = temp / 'ncd-051-host-inputs'
    require(inputs['platform'] == 'windows-x64' and root == Path(os.environ['RUNNER_TEMP']).resolve() / (
        f"install-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"), 'wrong Windows guest receiver')
    verify_install(inputs)
    target = payload / 'candidate.zip'
    require(not target.exists(), 'observer archive must not contain a candidate package')
    Path(inputs['package']).rename(target)
    inputs['package'] = str(target)
    with (payload / 'candidate.sha256').open('x', encoding='ascii') as stamp:
        stamp.write(inputs['packageSha256'] + '\n')
    save(proof / 'candidate.json', inputs)


def receive(root, current):
    origin = producer_origin(current, os.environ.get('CANDIDATE_RUN'), os.environ['CANDIDATE_MODE'])
    inputs = download_registered(root, origin)
    job_name = {'candidate-install': 'Installed client', 'smoke-installed-windows': 'Installed smoke',
                'candidate-linux': 'Installed Linux guest', 'candidate-debugger': 'Installed debugger',
                'candidate-macos': 'Installed macOS guest',
                'parity': 'Installed UI', 'candidate-behavior': 'Installed behavior',
                'clean-windows-interactive': 'Installed Windows guest'}[os.environ['GITHUB_JOB']]
    consumer = hosted_job(current, f'{job_name} / {current.platform}')
    require(consumer['status'] == 'in_progress', 'consumer is not running')
    inputs.update(observer=current.stamp(), jobId=consumer['id'], buildSdk=shutil.which('dotnet'),
                  runnerImage='disposable-mac-controller' if os.environ['GITHUB_JOB'] == 'candidate-macos'
                  else f"{os.environ['ImageOS']}:{os.environ['ImageVersion']}")
    if origin.platform in posix.PLATFORMS and os.environ['GITHUB_JOB'] == 'candidate-install' and (
            os.environ['CANDIDATE_SCOPE'] in ('candidate-install', ASSEMBLED)):
        latest = subprocess.check_output(['gh', 'api', 'repos/samsung/netcoredbg/releases/latest'])
        (root / 'latest.json').write_bytes(latest)
    if os.environ['GITHUB_JOB'] == 'clean-windows-interactive':
        stage_windows_payload(root, inputs)
    save(root / 'received.json', inputs)


def require_consumer(inputs, observation, mode):
    require(isinstance(inputs.get('observer'), dict)
            and inputs['platform'] == observation['platform']
            and all(inputs['observer'].get(key) == observation[key]
                    for key in ('platform', 'card', 'sourceSha', 'runId', 'attempt'))
            and all(inputs[key] == observation[key] for key in ('jobId', 'hostSha256', 'packageSha256')),
            'foreign observation reservation')
    if mode != 'diagnostic':
        require(all(inputs[k] == v for k, v in inputs['observer'].items()), 'foreign received installation')


def observe_attach(root, inputs):
    from .native_posix_provision_choice import stock_adapter

    label = inputs['platform']
    require(label in posix.PLATFORMS and os.environ['CANDIDATE_MODE'] == 'diagnostic',
            'an attach replay cannot supply a qualification')
    evidence = root / 'evidence'
    stock = {}
    adapter = stock_adapter(label, root, evidence, stock)
    result = posix.attach_evidence(label, inputs, adapter, evidence)
    require(result['managedTransition'] == 'observed-detached' and result['adapterExitedBeforeTarget'] is True
            and result['targetExit'] == {'code': 0, 'forcedByObserver': False}
            and result['eof'] == {'exit_code': 0, 'remaining': 0}, 'incomplete passive detach or cleanup')
    verify_install(inputs)
    save(evidence / 'attachment.json', {'candidate': inputs, 'stock': stock, 'attach': result})


def observe_posix_families(root, inputs):
    from .native_posix_behavior import capture_installed
    from .native_posix_provision_choice import stock_adapter

    stock, evidence = {}, root / 'evidence'
    adapter = stock_adapter(inputs['platform'], root, evidence, stock)
    save(evidence / 'adapter.json', stock)
    prepared = dict(inputs, stockAdapter=str(adapter), stockAdapterSha256=stock['asset']['memberSha256'])
    result = asyncio.run(capture_installed(root, prepared, evidence / 'behavior'))
    verify_install(inputs)
    if os.environ['CANDIDATE_SCOPE'] == 'candidate-wrappers':
        from .native_posix_behavior import WRAPPERS
        require(not result['issues'] and result['smokePairs'][WRAPPERS]['status'] == 'BOTH_REPLAYED',
                f'Unconfirmed installed wrappers: {result["issues"]}')
    if os.environ['CANDIDATE_SCOPE'] == 'candidate-darwin':
        for side in ('reference', 'candidate'):
            selected = f'darwin-diagnostics/{side}'
            outcomes = result['smokePairs']['darwin-diagnostics']['originals'][side]
            require(selected not in result['issues'] and 'diagnostics' in outcomes,
                    f'Incomplete diagnostic file controls for {selected}: {result["issues"].get(selected)}')
        for scenario in ('plan-files', 'direct-plan'):
            for side in ('reference', 'candidate'):
                selected = f'{scenario}/{side}'
                require(selected not in result['issues'] and result['smokeScenarios'][scenario][side]['calls'],
                        f'No verified installed file-plan observation: {selected}')


def observe(root, origin):
    inputs = json.loads((root / 'received.json').read_bytes())
    require_consumer(inputs, {**inputs, **origin.stamp()}, os.environ['CANDIDATE_MODE'])
    if os.environ['GITHUB_JOB'] == 'candidate-macos':
        from .native_macos_guest_root import capture

        return capture(root, inputs)
    if os.environ['GITHUB_JOB'] == 'candidate-behavior':
        require(origin.platform in posix.PLATFORMS and os.environ['CANDIDATE_SCOPE'] == ASSEMBLED,
                'wrong platform or scope for assembled behavior')
        observe_posix_families(root, installer.prepare_observers(root, inputs))
        return
    if os.environ['GITHUB_JOB'] == 'candidate-debugger':
        from .native_debugger_qualification_job import run_installed

        from .native_debugger_platforms import ADDITIONAL

        if origin.platform in ADDITIONAL and os.environ['CANDIDATE_SCOPE'] not in ('candidate-lifecycle', 'candidate-exception'):
            from .native_protocol_mux import stage

            stage(origin.platform, root / 'mux-input')
        run_installed(inputs, root, installer.REPO)
        return
    if os.environ['GITHUB_JOB'] == 'candidate-linux':
        from .native_clean_linux_transport import run_installed

        scope = os.environ['CANDIDATE_SCOPE']
        diagnostic = scope == 'candidate-linux-debug' and os.environ['CANDIDATE_MODE'] == 'diagnostic'
        run_installed(inputs, os.environ['GUEST_IMAGE'], os.environ['GUEST_BASE'], root / 'evidence',
                      disposition='debug-only' if diagnostic else 'full')
        verify_install(inputs)
        save(root / 'evidence/candidate.json', inputs)
        return
    verify_install(inputs)

    if os.environ['CANDIDATE_SCOPE'] in ('candidate-darwin', 'candidate-posix', 'candidate-controls', 'candidate-ui-refusals', 'candidate-wrappers'):
        require(origin.platform in posix.PLATFORMS, 'a POSIX candidate is required')
        observe_posix_families(root, installer.prepare_observers(root, inputs))
        return
    if os.environ['CANDIDATE_SCOPE'] in ('candidate-recovery', 'candidate-portability'):
        from .native_assembled_recovery import observe_recovery, recovery_registration

        include_behavior = origin.platform in posix.PLATFORMS and os.environ['CANDIDATE_SCOPE'] == 'candidate-portability'
        inputs = installer.prepare_observers(root, inputs, fixture='NativePauseApp' if include_behavior else None)
        setup = asyncio.run(recovery_registration(root, inputs))
        asyncio.run(observe_recovery(root, inputs, {**inputs, **origin.stamp()}, os.environ['CANDIDATE_MODE'], setup))
        if include_behavior:
            observe_posix_families(root, inputs)
        return
    inputs = installer.prepare_observers(root, inputs)
    if os.environ['CANDIDATE_SCOPE'] == 'candidate-attach':
        return observe_attach(root, inputs)
    evidence = root / 'evidence'
    asyncio.run(installer.capture_installed(root, inputs))
    for case in installer.CASES:
        trace = json.loads((evidence / 'traces' / f'{case}.json').read_bytes())
        record, = trace['records']
        installer.case_record(case, record)
        if case == 'AC-046-2':
            installer.require_stage_binding(record, inputs, inputs['packageArchiveSha256'])
    if origin.platform in posix.PLATFORMS:
        directory = evidence / 'posix'
        directory.mkdir()
        os.environ['POSIX_LATEST_METADATA'] = str(root / 'latest.json')
        posix.capture_installed(root, inputs, directory)
    if os.environ['CANDIDATE_MODE'] == 'qualification':
        from .native_assembled_recovery import observe_recovery

        setup = json.loads((evidence / 'traces/AC-046-1.json').read_bytes())
        asyncio.run(observe_recovery(root, inputs, {**inputs, **origin.stamp()}, os.environ['CANDIDATE_MODE'], setup))
    verify_install(inputs)
    save(evidence / 'candidate.json', inputs)


def candidate_controller(env, platform):
    """External client only. The clean VM does not run the workflow or the Python SDK."""
    require_assembly_dispatch(env)
    require(platform in ('macos-x64', 'macos-arm64') and env['INSTALL_PLATFORM'] == platform
            and env.get('GITHUB_JOB') == 'candidate-macos' and env.get('RUNNER_ENVIRONMENT') == 'self-hosted'
            and env.get('RUNNER_OS') == 'macOS' and env.get('GITHUB_ACTIONS') == 'true'
            and env.get('MAC_CONTROLLER_SHA') == env['GITHUB_SHA']
            and env.get('RUNNER_ARCH') == {'macos-x64': 'X64', 'macos-arm64': 'ARM64'}[platform],
            'missing authorized disposable controller for this native Mac')
    return Path(env['RUNNER_TEMP']).resolve(strict=True) / f"install-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['build', 'register', 'receive', 'observe'])
    parser.add_argument('platform', choices=PLATFORMS)
    args = parser.parse_args()
    env = os.environ
    if env['CANDIDATE_MODE'] == 'qualification' or env['CANDIDATE_SCOPE'] == ASSEMBLED:
        require_assembly_dispatch(env)
    guest = env['GITHUB_JOB'] == 'clean-windows-interactive'
    if guest:
        require(args.platform == 'windows-x64' and args.operation == 'receive'
                and env['CANDIDATE_SCOPE'] in ('candidate-windows', ASSEMBLED), 'invalid Windows guest route')
    if env['GITHUB_JOB'] == 'candidate-macos':
        require(args.operation in ('receive', 'observe'), 'the controller cannot publish its own candidate')
        root = candidate_controller(env, args.platform)
    else:
        root = installer.admit('linux-x64' if guest else args.platform)
    require(env['GITHUB_EVENT_NAME'] == 'workflow_dispatch', 'explicit hosted reservation required')
    origin = Origin(args.platform, env['GITHUB_SHA'], int(env['GITHUB_RUN_ID']), int(env['GITHUB_RUN_ATTEMPT']))
    platform = args.platform
    name = os.environ['GITHUB_JOB']
    if name == 'smoke-installed-windows':
        require(platform == 'windows-x64', 'Windows receiver required')
        root = installer.pair.owned_scratch('009', platform, origin.run, origin.attempt)
    if args.operation == 'build':
        root.mkdir()
        inputs = installer.prepare_native_package(args.platform, root, qualification_zip=args.platform == 'windows-x64')
        package = Path(inputs['package'])
        if package.name != origin.package:
            package.rename(root / origin.package)
    elif args.operation == 'register':
        job = hosted_job(origin, origin.producer)
        require(job['status'] == 'in_progress', 'candidate build job is not running')
        row = registration(origin, job['id'], int(env['PACKAGE_ID']), env['PACKAGE_DIGEST'].removeprefix('sha256:'),
                           root / origin.package, root / 'installed')
        print(MARKER + json.dumps(row, separators=(',', ':')))
    elif args.operation == 'receive':
        if name == 'parity':
            from .native_ui_qualification_pair import run_scratch

            require(platform == 'windows-x64' and env['CANDIDATE_SCOPE'] in ('candidate-ui', 'ui-keyboard-selectors', ASSEMBLED),
                    'wrong UI receiver')
            root = run_scratch(origin.run, origin.attempt)
            require(root.is_dir() and root == Path(env['PARITY_SCRATCH']).resolve(), 'unowned UI scratch')
        else:
            root.mkdir()
        receive(root, origin)
    else:
        observe(root, origin)


if __name__ == '__main__':
    main()
