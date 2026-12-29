"""Observe an existing MCP client registration returning to the frozen Python wheel."""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import json
import os
import shutil
import uuid
import zipfile
from contextlib import contextmanager, suppress
from pathlib import Path

import psutil

from .installed_python_reference import DIGEST, RELEASE, WHEEL
from .installed_reference_consumer import CLIENT, PROTOCOL
from .native_expression_consumer import Peer
from .native_assembled_candidate import require_consumer, verify_install
from .native_install_journey import Family, same_file
from .native_install_preservation import NO_WINDOW, bare_environment
from .native_install_runner import admit, require, save, sha256


@contextmanager
def select_candidate(store, candidate, evidence):
    """Change only the netcoredbg entry; on exit restore the exact saved file."""
    backup = evidence / 'client-saved.json'
    with backup.open('xb') as stream:
        stream.write(store.read_bytes())
    original = backup.read_bytes()
    document = json.loads(original)
    previous = document['mcpServers']['netcoredbg']
    require(previous != candidate, 'historical and candidate registrations must differ')
    require(any(name != 'netcoredbg' for name in document['mcpServers']), 'missing unrelated client entry')
    document['mcpServers']['netcoredbg'] = candidate
    candidate_copy = evidence / 'client-candidate.json'
    save(candidate_copy, document)

    def replace(data):
        staging = store.with_name(f'.{store.name}-{uuid.uuid4().hex}')
        stream = staging.open('xb')
        try:
            with stream:
                stream.write(data)
            os.replace(staging, store)
        finally:
            staging.unlink(missing_ok=True)
        require(store.read_bytes() == data, 'client registration readback differs')

    try:
        replace(candidate_copy.read_bytes())
        yield
    finally:
        replace(original)
        require(backup.read_bytes() == original, 'saved historical configuration changed')
        restored = store.read_bytes()
        require(restored == original, 'restored registration differs from the original client bytes')
        with (evidence / 'client-restored.json').open('xb') as stream:
            stream.write(restored)


def wheel_installation(root, inputs):
    wheel = Path(inputs['wheel'])
    env = root / 'oracle/env'
    scripts = env / ('Scripts' if os.name == 'nt' else 'bin')
    entry = scripts / ('netcoredbg-mcp.exe' if os.name == 'nt' else 'netcoredbg-mcp')
    python = scripts / ('python.exe' if os.name == 'nt' else 'python')
    site = env / 'Lib/site-packages' if os.name == 'nt' else env / 'lib/python3.12/site-packages'
    dist = site / 'netcoredbg_mcp-0.23.17.dist-info'
    require(Path(inputs['reference']) == entry and not entry.is_symlink() and entry.is_file(),
            'historical entry is not the prepared oracle launcher')
    require(wheel == root / WHEEL and not wheel.is_symlink() and inputs['wheelSha256'] == sha256(wheel) == DIGEST,
            'historical wheel differs from the pinned PyPI artifact')
    require((env / 'pyvenv.cfg').is_file() and python.is_file(), 'historical interpreter is not prepared')
    for path in (env, scripts, site, dist):
        require(path.resolve(strict=True).is_relative_to(root / 'oracle'), 'historical install escaped its oracle')
    members = {}
    with zipfile.ZipFile(wheel) as archive:
        for member in archive.infolist():
            name = member.filename
            if member.is_dir() or not (name.startswith('netcoredbg_mcp/') or name == f'{dist.name}/METADATA'):
                continue
            installed = site / name
            require(installed.resolve(strict=True).is_relative_to(site.resolve()), 'wheel member escaped the oracle')
            digest = hashlib.sha256(archive.read(member)).hexdigest()
            require(sha256(installed) == digest, f'historical installed member differs: {name}')
            members[name] = digest
    require('netcoredbg_mcp/__init__.py' in members and f'{dist.name}/METADATA' in members,
            'historical entry point or metadata missing from wheel')
    launcher_digest = sha256(entry)
    with (dist / 'RECORD').open(encoding='utf-8', newline='') as stream:
        row, = (row for row in csv.reader(stream) if len(row) == 3 and same_file(site / row[0], entry))
    expected = base64.urlsafe_b64encode(bytes.fromhex(launcher_digest)).decode('ascii').rstrip('=')
    require(row[1:] == [f'sha256={expected}', str(entry.stat().st_size)], 'historical launcher differs from RECORD')
    return {'version': '0.23.17', 'releaseCommit': RELEASE, 'wheel': str(wheel), 'wheelSha256': DIGEST,
            'entry': str(entry), 'entrySha256': launcher_digest, 'python': str(python),
            'interpreterSha256': sha256(python), 'members': members}


def registration(store, entry, root, env, *, native):
    selection = json.loads(store.read_bytes())['mcpServers']['netcoredbg']
    command, arguments = selection['command'], selection['args']
    require((Path(command).is_absolute() and same_file(command, entry)) if native else command == 'netcoredbg-mcp',
            'unexpected configured command')
    require(arguments == (['--legacy-compat', '--project-from-cwd'] if native else ['--project-from-cwd']),
            'unexpected configured arguments')
    selected = shutil.which(command, path=env['PATH'])
    require(selected and same_file(selected, entry), 'client configuration does not select the installed entry')
    settings = selection.get('env', {})
    require(isinstance(settings, dict) and settings.keys() <= {'NETCOREDBG_PATH', 'FLAUI_BRIDGE_PATH'},
            'unexpected client environment override')
    for value in settings.values():
        path = Path(value)
        require(path.is_absolute() and path.resolve(strict=True).is_relative_to(root) and path.is_file(),
                'client configuration references a file outside the disposable root')
    return selection, Path(selected)


def source_match(reply, project, marker, filename):
    require(reply.get('isError') is not True, 'installed peer refused source search')
    body = reply.get('structuredContent')
    if body is None:
        body = json.loads(reply['content'][0]['text'])
    data = body.get('result', body)['data']
    require(same_file(data['project_root'], project) and data['count'] == 1, 'source search used a different project')
    match, = data['results']
    require(match['name'] == marker and same_file(project / match['file'], project / filename),
            'source search did not return the unique owned marker')
    return match


async def exchange(store, entry, root, work, evidence, project, marker, *, platform, native, python=None):
    env = bare_environment(work, platform)
    if not native:
        env['PATH'] = str(entry.parent)
        if os.name == 'nt':
            env['PATH'] += os.pathsep + str(Path(env['SystemRoot']) / 'System32')
    selection, executable = registration(store, entry, root, env, native=native)
    env.update(selection.get('env', {}))
    family = Family()
    label = 'candidate' if native else 'restored'
    receipt = {'configSha256': sha256(store), 'selection': selection, 'resolvedCommand': str(executable),
               'commandSha256': sha256(executable), 'cwd': str(project), 'forced': False}
    with (evidence / f'{label}.stderr').open('xb') as stderr:
        process = await asyncio.create_subprocess_exec(
            str(executable), *selection['args'], cwd=project, env=env, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=stderr, creationflags=NO_WINDOW)
        wire = Peer(process, project)
        try:
            initialized = await wire.request('initialize', {'protocolVersion': PROTOCOL,
                                                             'clientInfo': CLIENT, 'capabilities': {'roots': {}}})
            expected = ('netcoredbg-mcp-stateless', '1.0.0') if native else ('netcoredbg-mcp', '1.25.0')
            server = initialized['serverInfo']
            require(initialized['protocolVersion'] == PROTOCOL and (server['name'], server['version']) == expected,
                    f'{label}: unexpected MCP negotiation or server identity: {initialized}')
            await wire.send(method='notifications/initialized', params={})
            receipt['serverInfo'] = server
            reply = await wire.request('tools/call', {'name': 'find_code_symbol', 'arguments': {'name': marker}})
            receipt['result'] = source_match(reply, project, marker, 'Marker.cs')
            image = executable if native or os.name == 'nt' else python
            require(family.sample() and any(row['pid'] == process.pid and row['image']
                                           and same_file(row['image'], image)
                                           for row in family.seen.values()), f'{label}: installed peer image not observed')
            if native:
                require(not any(Path(row['image'] or '').name.lower().startswith(('python', 'pypy'))
                                for row in family.seen.values()), 'native phase observed a Python process')
            require(process.returncode is None, f'{label}: peer exited before stdin closed')
            process.stdin.close()
            await asyncio.wait_for(process.stdin.wait_closed(), 10)
            tail = await asyncio.wait_for(process.stdout.read(), 10)
            code = await asyncio.wait_for(process.wait(), 10)
            receipt.update(stdoutEof=True, trailingStdout=tail.decode('utf-8', errors='replace'), exitCode=code)
            require(not tail and code == 0, f'{label}: unclean stdio exit')
        finally:
            try:
                if process.returncode is None:
                    try:
                        family.sample()
                        for pid, birth in reversed(list(family.seen)):
                            if pid == process.pid:
                                continue
                            with suppress(psutil.NoSuchProcess):
                                child = psutil.Process(pid)
                                if child.create_time() == birth:
                                    child.kill()
                                    receipt['forced'] = True
                    finally:
                        with suppress(ProcessLookupError):
                            process.kill()
                            receipt['forced'] = True
                        await asyncio.wait_for(process.wait(), 5)
            finally:
                receipt['cleanup'] = await family.closed()
                save(evidence / f'{label}-wire.json', wire.frames)
                save(evidence / f'{label}-peer.json', receipt)
    require(receipt['cleanup']['complete'] and not receipt['cleanup']['remaining'] and not receipt['forced'],
            f'{label}: owned process cleanup was not confirmed')
    return receipt


async def recovery_registration(root, inputs):
    from .native_install_journey import install_client

    setup = root / 'recovery-setup'
    setup.mkdir()
    evidence = root / 'evidence'
    host, sdk = Path(inputs['host']), Path(inputs['buildSdk'])
    actual = await install_client(setup, evidence, inputs['platform'], host, sdk, 'candidate', host, None)
    reference = await install_client(setup, evidence, inputs['platform'], host, sdk, 'reference',
                                     Path(inputs['reference']), Path(actual['adapter']))
    trace = {key: inputs[key] for key in ('sourceSha', 'platform', 'packageSha256')}
    trace['records'] = [{'actual': actual, 'reference': reference}]
    save(evidence / 'setup.json', trace)
    return trace


def installation_record(root, inputs, trace):
    require(all(trace[key] == inputs[key] for key in ('sourceSha', 'platform', 'packageSha256')),
            'foreign installation evidence')
    record, = trace['records']
    for side in ('reference', 'actual'):
        store = Path(record[side]['clientStore'])
        require(store.resolve(strict=True).is_relative_to(root) and not store.is_symlink(),
                'foreign client store')
        require(json.loads(store.read_bytes())['mcpServers']['netcoredbg'] == record[side]['emitted'],
                'client file differs from its installed setup observation')
    return record


async def observe_recovery(root, inputs, observation, mode, setup):
    """Run on the isolated hosted observer after its prepared NCD-046 installation journey."""
    platform = observation['platform']
    root = Path(root)
    require(root.resolve(strict=True) == admit(platform) and not root.is_symlink(), 'not the disposable runner root')
    require_consumer(inputs, observation, mode)
    verify_install(inputs)
    history = wheel_installation(root, inputs)
    record = installation_record(root, inputs, setup)
    candidate = record['actual']['emitted']
    previous = Path(record['reference']['clientStore'])
    original = previous.read_bytes()

    work = root / 'rollback'
    evidence = root / 'evidence/rollback'
    work.mkdir()
    evidence.mkdir()
    client = work / 'client.json'
    with client.open('xb') as stream:
        stream.write(original)
    project = work / 'project'
    project.mkdir()
    (project / 'Project.csproj').write_text('<Project />\n', encoding='utf-8')
    marker = 'RollbackMarker' + uuid.uuid4().hex
    source = project / 'Marker.cs'
    source.write_text(f'public class {marker} {{ }}\n', encoding='utf-8')
    source_copy = evidence / source.name
    with source_copy.open('xb') as stream:
        stream.write(source.read_bytes())
    source_hash = sha256(source_copy)
    host = Path(inputs['host'])
    reference = Path(history['entry'])
    require(not same_file(host, reference), 'native and historical launches resolve to the same executable')
    with select_candidate(client, candidate, evidence):
        native = await exchange(client, host, root, work / 'native', evidence, project, marker,
                                platform=platform, native=True)
    restored = await exchange(client, reference, root, work / 'historical', evidence, project, marker,
                              platform=platform, native=False, python=Path(history['python']))
    require(native['commandSha256'] == inputs['hostSha256'] and restored['commandSha256'] == history['entrySha256'],
            'one of the selected executables differs from its registered bytes')
    require(sha256(source) == source_hash and client.read_bytes() == original
            and restored['configSha256'] == sha256(evidence / 'client-saved.json') != native['configSha256'],
            'source or registration changed during the recovery journey')
    require(wheel_installation(root, inputs) == history, 'historical install changed during recovery')
    verify_install(inputs)
    result = {'candidateRegistration': {key: inputs[key] for key in (
        'sourceSha', 'platform', 'runId', 'attempt', 'producerJobId', 'packageArtifactId', 'packageArchiveSha256',
        'packageSha256', 'hostSha256', 'serverSha256', 'payloadSha256')},
        'observer': inputs['observer'], 'observerJobId': observation['jobId'], 'mode': mode,
        'historicalInstallation': history, 'clientConfig': str(client), 'marker': marker, 'sourceSha256': source_hash,
        'candidate': native, 'restored': restored, 'ownedCleanup': True}
    save(evidence / 'recovery.json', result)
    return result
