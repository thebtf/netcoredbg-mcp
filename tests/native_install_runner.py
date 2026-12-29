"""Prepare immutable installed inputs for a single disposable NCD-046 platform job."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import zipfile
from pathlib import Path

from . import native_installed_pair as pair
from .installed_python_reference import DIGEST, RELEASE, TESTS, fetch_wheel, install_reference, release_dependencies
from .native_replacement_bootstrap import release_settings

# The platform label in the card is not the SDK's runtime identifier.
PLATFORMS = {
    "windows-x64": ("Windows", "X64", "win-x64", "coreclr.dll"),
    "linux-x64": ("Linux", "X64", "linux-x64", "libcoreclr.so"),
    "linux-arm64": ("Linux", "ARM64", "linux-arm64", "libcoreclr.so"),
    "macos-x64": ("macOS", "X64", "osx-x64", "libcoreclr.dylib"),
    "macos-arm64": ("macOS", "ARM64", "osx-arm64", "libcoreclr.dylib"),
}
REPO = TESTS.parent


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(256 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def archive_member(archive, name):
    """Read exactly one member of the received package without extracting it.

    Both published layouts prefix the stored name with ``./``; normalise that prefix
    so the check names one member instead of silently missing it. Uniqueness is decided
    over every entry, before any kind filter: a regular file beside a symlink or a
    directory of the same normalised name is ambiguous and is rejected as such, so the
    hash can never be attributed to the wrong entry.
    """
    if archive.suffix == '.zip':
        with zipfile.ZipFile(archive) as source:
            matches = [entry for entry in source.infolist()
                       if _member_name(entry.filename) == name]
            require(len(matches) == 1,
                    f'{archive.name} carries {len(matches)} entries named {name}')
            with source.open(matches[0]) as entry:
                return hashlib.sha256(entry.read()).hexdigest()
    with tarfile.open(archive, 'r:gz') as source:
        matches = [entry for entry in source.getmembers()
                   if _member_name(entry.name) == name]
        require(len(matches) == 1,
                f'{archive.name} carries {len(matches)} entries named {name}')
        require(matches[0].isreg(),
                f'{archive.name} entry {name} is not a regular file')
        extracted = source.extractfile(matches[0])
        if extracted is None:
            raise ValueError(f'{archive.name} entry {name} is unreadable')
        with extracted as entry:
            return hashlib.sha256(entry.read()).hexdigest()


def _member_name(stored):
    while stored.startswith('./'):
        stored = stored[2:]
    return stored


def run(*args, cwd=REPO, timeout=600):
    subprocess.run(args, cwd=cwd, check=True, timeout=timeout)


def admit(label):
    expected_os, expected_arch, _, _ = PLATFORMS[label]
    env = os.environ
    # Never create a directory, start a product or change a profile on a developer's machine.
    require(env.get('GITHUB_ACTIONS') == 'true' and env.get('RUNNER_ENVIRONMENT') == 'github-hosted'
            and env.get('GITHUB_REPOSITORY') == 'thebtf/netcoredbg-mcp', 'requires a disposable project runner')
    require((env.get('RUNNER_OS'), env.get('RUNNER_ARCH')) == (expected_os, expected_arch), 'runner labels do not match')
    observed_arch = {'amd64': 'X64', 'x86_64': 'X64', 'arm64': 'ARM64', 'aarch64': 'ARM64'}
    require(observed_arch.get(platform.machine().lower()) == expected_arch, 'process architecture does not match')
    require(platform.system() == {'macOS': 'Darwin'}.get(expected_os, expected_os), 'process OS does not match')
    sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=REPO, text=True).strip()
    require(sha == env['GITHUB_SHA'], 'checkout does not match source')
    require(env['GITHUB_RUN_ID'].isdecimal() and env['GITHUB_RUN_ATTEMPT'].isdecimal(), 'bad run identity')
    return Path(env['RUNNER_TEMP']).resolve(strict=True) / f"install-{env['GITHUB_RUN_ID']}-{env['GITHUB_RUN_ATTEMPT']}"


def prepare_native_package(label, root, *, qualification_zip: bool = False):
    windows = label == 'windows-x64'
    _, _, rid, clr = PLATFORMS[label]
    sdk = shutil.which('dotnet')
    require(sdk is not None, 'a .NET SDK is required on the build worker')
    installed = root / 'installed'
    executable = 'NetCoreDbg.Mcp.Stateless' + ('.exe' if windows else '')
    if qualification_zip:
        archive = pair.build(label, REPO, root)
        host = pair.unpack(archive, installed, executable, require_linux_helpers=label.startswith('linux-'))
        published = root / 'bundle'
    else:
        published = root / 'publish'
        if windows:
            run(sdk, 'msbuild', 'tools/native-bundle/NativeBundle.proj', '-restore', '-target:Publish', '-p:Configuration=Release',
                f'-p:NativeBundleOutput={published}', '-nr:false', '-p:UseSharedCompilation=false')
        else:
            run(sdk, 'publish', 'host/NetCoreDbg.Mcp.Stateless/NetCoreDbg.Mcp.Stateless.csproj', '-c', 'Release',
                '-r', rid, '--self-contained', 'true', '--disable-build-servers', '-p:NativeBundleRuntime=true',
                '-o', published)
        archive = Path(shutil.make_archive(str(root / 'candidate'), 'zip' if windows else 'gztar', published))
        installed.mkdir()
        if windows:
            with zipfile.ZipFile(archive) as source:
                source.extractall(installed)
        else:
            with tarfile.open(archive, 'r:gz') as source:
                source.extractall(installed, filter='data')
        host = installed / executable
    if windows:
        require((installed / 'bridge/FlaUIBridge.exe').is_file(), 'Windows installation has no bundled bridge')
    require(os.access(host, os.X_OK) and (installed / clr).is_file(), 'self-contained apphost/runtime is incomplete')
    require(sha256(host) == sha256(published / executable), 'received apphost differs from the published one')
    # The installed server DLL is what the probe loads. Bind its bytes to the received
    # package and to the published tree before any observation depends on it.
    server = installed / 'NetCoreDbg.Mcp.Stateless.dll'
    require(server.is_file(),
            'received package has no NetCoreDbg.Mcp.Stateless.dll beside the apphost')
    server_digest = sha256(server)
    require(sha256(published / 'NetCoreDbg.Mcp.Stateless.dll') == server_digest,
            'received server DLL differs from the published one')
    require(archive_member(archive, 'NetCoreDbg.Mcp.Stateless.dll') == server_digest,
            'received server DLL is not the member carried by the candidate package')
    receipt = {'sourceSha': os.environ['GITHUB_SHA'], 'platform': label, 'rid': rid, 'buildSdk': sdk,
               'runnerImage': f"{os.environ['ImageOS']}:{os.environ['ImageVersion']}",
               'package': str(archive), 'packageSha256': sha256(archive), 'host': str(host), 'hostSha256': sha256(host),
               'server': str(server), 'serverSha256': server_digest,
               'runtimeLibrary': clr, 'runtimeSha256': sha256(installed / clr)}
    if qualification_zip:
        receipt['packageMembers'] = pair.qualification_package_members(archive, installed, label)
    return receipt


def prepare(label, fixture: str | None = 'NativePauseApp', *, qualification_zip: bool = False):
    root = admit(label)
    root.mkdir()
    receipt = prepare_native_package(label, root, qualification_zip=qualification_zip)
    return root, prepare_observers(root, receipt, fixture)


def prepare_observers(root, receipt, fixture='NativePauseApp'):
    evidence = root / 'evidence'
    evidence.mkdir()
    requirements = release_dependencies(root)
    readme = subprocess.check_output(['git', 'show', f'{RELEASE}:README.md'], cwd=REPO)
    (evidence / 'released-readme.md').write_bytes(readme)
    wheel = fetch_wheel(root)
    _, reference = install_reference(root / 'oracle', wheel, requirements)
    require(reference.is_file(), 'released console script missing')
    settings = release_settings(wheel)
    (evidence / 'released-settings.json').write_text(json.dumps(settings, indent=2), encoding='utf-8')
    receipt.update(wheel=str(wheel), wheelSha256=DIGEST, reference=str(reference),
                   releasedReadmeSha256=hashlib.sha256(readme).hexdigest())
    if fixture is not None:
        sample = TESTS / 'fixtures' / fixture
        project_dir = root / 'project'
        shutil.copytree(sample, project_dir, ignore=shutil.ignore_patterns('bin', 'obj'))
        project = project_dir / f'{fixture}.csproj'
        run(receipt['buildSdk'], 'build', project, '-c', 'Debug', '--disable-build-servers', cwd=project_dir)
        receipt['project'] = str(project)
    (evidence / 'inputs.json').write_text(json.dumps(receipt, indent=2), encoding='utf-8')
    return receipt


CASES = ('AC-046-1', 'AC-046-2')


def case_record(case, result):
    require(result.get('ownedCleanup') is True, f'{case}: owned cleanup is unconfirmed')
    observed = result.get('observed')
    require(isinstance(observed, str) and bool(observed.strip()), f'{case}: no observation')
    record = {'id': case, 'observed': observed, 'ownedCleanup': True}
    for key in ('request', 'reference', 'actual'):
        require(isinstance(result.get(key), dict) and bool(result[key]), f'{case}: missing {key}')
        record[key] = result[key]
    return record


def save(path, obj):
    with path.open('x', encoding='utf-8') as stream:
        json.dump(obj, stream, ensure_ascii=True, allow_nan=False, indent=2)
        stream.write('\n')


def trace_identity(inputs):
    return {'card': 'NCD-046', **{key: inputs[key] for key in ('sourceSha', 'platform', 'packageSha256')}}


def require_stage_binding(record, inputs, archive_digest):
    """Bind the stage observations to the package member, not to a hash on disk."""
    stage = record['reference'].get('stage') or {}
    require(stage.get('serverAssemblySha256') == inputs['serverSha256'],
            'stage observed a server DLL that is not the one this run prepared')
    require(stage.get('serverAssemblySha256Observed') == inputs['serverSha256'],
            'stage re-read a different server DLL than the receipt records')
    working = [case for case in record['actual'].get('cases', [])
               if case.get('case') == 'working-after-rejection']
    require(len(working) == 1, 'the working-install trace is missing or repeated')
    require(working[0]['actual'].get('serverAssemblySha256') == inputs['serverSha256'],
            'the working-install snapshots hashed a different server DLL')
    member = archive_member(Path(inputs['package']), 'NetCoreDbg.Mcp.Stateless.dll')
    require(member == inputs['serverSha256'],
            'the candidate package carries a server DLL that differs from the observed one')
    require(len(archive_digest) == 64
            and sha256(Path(inputs['package'])) == inputs['packageSha256'],
            'the candidate package changed before the receipt')


async def capture(label):
    root, inputs = prepare(label)
    await capture_installed(root, inputs)


async def capture_installed(root, inputs):
    from .native_install_journey import capture as client_journey
    from .native_install_preservation import capture as preservation

    label = inputs['platform']
    evidence = root / 'evidence'
    (evidence / 'traces').mkdir()
    (evidence / 'raw').mkdir()
    paths = tuple(Path(inputs[key]) for key in ('host', 'reference', 'wheel', 'project', 'buildSdk'))
    positive = None
    for case, observe in zip(CASES, (client_journey, preservation), strict=True):
        work = root / case
        output = evidence / 'raw' / case
        work.mkdir()
        output.mkdir()
        try:
            if case == 'AC-046-2':
                require(positive is not None, 'the known-working candidate is required for the rejection replay')
                observer = TESTS / 'fixtures/NativeInstallProbe/NativeInstallProbe.csproj'
                server = Path(inputs['server'])
                require(sha256(server) == inputs['serverSha256'],
                        'the received server DLL changed after preparation')
                run(paths[-1], 'run', '--project', observer, '-c', 'Release', '--', server, label,
                    root / 'installer-api-work', output / 'installer-api.json', timeout=120)
            result = (await observe(work, output, label, *paths, working=positive)
                      if case == 'AC-046-2' else await observe(work, output, label, *paths))
            if case == 'AC-046-1':
                positive = result['actual']
            record = case_record(case, result)
            require(any(p.is_file() and p.stat().st_size for p in output.rglob('*')), f'{case}: missing raw evidence')
            save(evidence / 'traces' / f'{case}.json', {**trace_identity(inputs), 'records': [record]})
        except Exception as exc:
            # SDK task groups wrap transport/tool failures in ExceptionGroup. Preserve the
            # case boundary before rethrowing; original wire replies remain in raw/.
            save(output / 'case-failure.json', {'case': case, 'error': f'{type(exc).__name__}: {exc}'})
            raise


def receipt(label, job, archive_digest):
    root = admit(label)
    evidence = root / 'evidence'
    inputs = json.loads((evidence / 'inputs.json').read_bytes())
    require(inputs['platform'] == label and inputs['sourceSha'] == os.environ['GITHUB_SHA'], 'wrong candidate receipt')
    require(len(archive_digest) == 64 and all(c in '0123456789abcdef' for c in archive_digest), 'invalid uploaded archive digest')
    require(job > 0 and sha256(Path(inputs['package'])) == inputs['packageSha256'] and sha256(Path(inputs['host'])) == inputs['hostSha256'],
            'candidate package or apphost no longer matches the capture')
    identity = trace_identity(inputs)
    cases = []
    for case in CASES:
        source = f'traces/{case}.json'
        trace = json.loads((evidence / source).read_bytes())
        require(all(trace.get(k) == v for k, v in identity.items()), 'case provenance differs')
        record, = trace['records']
        require(record['id'] == case, 'wrong case')
        case_record(case, record)
        if case == 'AC-046-2':
            require_stage_binding(record, inputs, archive_digest)
        cases.append({'id': case, 'observed': record['observed'], 'source': source, 'status': 'PRODUCT_WORKS'})
    require(sha256(Path(inputs['server'])) == inputs['serverSha256'],
            'the received server DLL changed after the capture')
    run_id, attempt = int(os.environ['GITHUB_RUN_ID']), int(os.environ['GITHUB_RUN_ATTEMPT'])
    return {**identity, 'hostSha256': inputs['hostSha256'], 'server': inputs['server'],
            'serverSha256': inputs['serverSha256'], 'runId': run_id, 'attempt': attempt,
            'jobId': job,
            'artifact': f'NCD-046-{label}-{run_id}-{attempt}', 'archiveSha256': archive_digest, 'ownedCleanup': True,
            'coverage': {'tools': [], 'resources': [], 'prompts': []}, 'cases': cases}


if __name__ == '__main__':
    import asyncio

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('capture').add_argument('platform', choices=PLATFORMS)
    report = commands.add_parser('receipt')
    report.add_argument('platform', choices=PLATFORMS)
    report.add_argument('--job', type=int, required=True)
    report.add_argument('--archive-digest', required=True)
    args = parser.parse_args()
    if args.command == 'capture':
        asyncio.run(capture(args.platform))
    else:
        print('NATIVE_REPLACEMENT_EVIDENCE', json.dumps(receipt(args.platform, args.job, args.archive_digest.removeprefix('sha256:')), separators=(',', ':')))
