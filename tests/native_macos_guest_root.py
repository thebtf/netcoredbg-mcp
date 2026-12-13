"""Admit a separate, reserved native Mac. The controller, never the guest, runs this client."""
from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath

from .native_install_runner import require, save
from . import native_macos_guest_inventory as inventory
from . import native_macos_guest_adapter as adapter
from .native_macos_guest_session import GuestProject, replay_session


PLATFORMS = {'macos-x64', 'macos-arm64'}


def reservation(inputs):
    return {k: inputs[k] for k in ('platform', 'sourceSha', 'runId', 'attempt', 'jobId',
                                   'packageArtifactId', 'packageSha256', 'hostSha256')}


def verify_audit(path, inputs, session, server_pid, controls):
    """Join the controller's independent ordered event export to observed lifetimes, not just the PID list."""
    require(type(server_pid) is int and server_pid == session['serverPid'],
            'independent audit names a different Mac session peer')
    require(set(controls) == {'before', 'after', 'positiveBefore', 'positiveAfter'}
            and controls['positiveBefore'] == controls['positiveAfter'] == '/usr/bin/true'
            and controls['before'] != controls['after']
            and all(re.fullmatch(r'/private/tmp/ncd-mac\.[a-zA-Z0-9]{10}/python3', controls[k])
                    for k in ('before', 'after')), 'unbound audit controls')
    require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= 4 * 1024**2,
            'missing independent clean Mac execution-attempt record')
    with path.open('rb') as stream:
        header = json.loads(next(stream, b'{}'))
        require(header.get('schema') == 'mac-guest-executions-v1' and header.get('binding') == reservation(inputs)
                and header.get('controls') == controls and header.get('dropped') == 0,
                'wrong or incomplete clean Mac audit reservation')
        retired, checked_controls = set(), set()
        live_parents = {}
        original_pid = session['originalPid']
        launch_pid = session['launchPid']
        sealed = clr_loaded = False
        for index, raw in enumerate(stream, 1):
            row = json.loads(raw)
            require(not sealed and row['sequence'] == index, 'unattributed or incomplete Mac audit chronology')
            kind = row['event']
            if kind == 'end':
                require(not live_parents and row['dropped'] == 0, 'dropped observations or guest processes still live')
                sealed = True
                continue
            pid = row['pid']
            require(type(pid) is int and pid > 0, 'invalid execution identity')
            if kind == 'control':
                name = row['name']
                require(name in controls and row['path'] == controls[name], 'unrelated process control')
                require(name not in checked_controls, 'repeated process control')
                before = name in {'before', 'positiveBefore'}
                require((server_pid not in live_parents and server_pid not in retired) if before else server_pid in retired,
                        'process control outside its Mac session phase')
                require(row['errno'] == (2 if name in {'before', 'after'} else 0), 'incorrect process control result')
                checked_controls.add(name)
                continue
            if kind == 'exit':
                require(pid in live_parents and row['forced'] is False and row['code'] == 0, 'missing or forced process exit')
                if pid == server_pid:
                    require(original_pid in retired, 'peer exited before the original attach target')
                del live_parents[pid]
                retired.add(pid)
                continue
            name = PurePosixPath(row['path']).name
            require(not re.search(r'^(?:lib)?(?:python|pypy|uvx?$)', name, re.I), 'interpreter attempt or module')
            if kind == 'module':
                require(pid in live_parents, 'module outside its process lifetime')
                if pid == server_pid and name == 'libcoreclr.dylib':
                    clr_loaded = True
                continue
            require(kind == 'exec' and pid not in retired, 'unknown or reused execution identity')
            if row['errno']:
                require(row['parent'] in live_parents or pid in live_parents, 'unowned failed execution')
                continue
            if pid == launch_pid:
                # Later exec events can replace these edges. The seal still requires every live PID to retire.
                require(server_pid in live_parents, 'launch started outside the live MCP session peer')
                ancestor = row['parent']
                visited = {pid}
                while ancestor != server_pid:
                    require(ancestor not in visited and len(visited) < 32,
                            'cyclic or unbounded launch ancestry')
                    require(ancestor in live_parents, 'launch has no live parent chain to the session peer')
                    visited.add(ancestor)
                    ancestor = live_parents[ancestor]
            if pid in (server_pid, original_pid):
                require(pid not in live_parents, 'duplicate original execution')
            else:
                require(pid in live_parents or row['parent'] in live_parents, 'unowned guest execution')
            if pid == server_pid:
                require(original_pid in live_parents, 'peer started without the original live attach target')
                require(row['sha256'] == inputs['hostSha256'], 'substituted installed executable')
            live_parents[pid] = row['parent']
    require(sealed and {server_pid, session['launchPid'], original_pid} <= retired
            and checked_controls == controls.keys() and clr_loaded, 'no continuous process, control and CLR evidence for this session')
    return {'naturalExits': sorted(retired), 'audit': 'execution-events.jsonl'}


def inventory_sample(alias, platform):
    command = [*adapter.SSH, '--', alias, inventory.inventory_command()]
    result = subprocess.run(command, capture_output=True, timeout=inventory.COLLECTION_TIMEOUT, check=False)
    require(result.returncode == 0 and not result.stderr and len(result.stdout) <= inventory.INVENTORY_LIMIT,
            'could not collect a complete inventory from the isolated guest')
    report = inventory.check_inventory(result.stdout, platform=platform)
    missing, = re.findall(rb'/private/tmp/ncd-mac\.[a-zA-Z0-9]{10}/python3', result.stdout)
    return report, missing.decode('ascii')


def load_lease(inputs):
    path = Path(os.environ['NCD047_MAC_LEASE'])
    require(path.is_absolute() and not path.is_symlink(), 'controller requires its provisioned guest lease')
    lease = json.loads(path.read_bytes())
    require(lease['platform'] == inputs['platform'] in PLATFORMS and lease['sourceSha'] == inputs['sourceSha']
            and re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,62}', lease['sshAlias']), 'wrong native guest lease')
    shared = Path(lease['controllerRoot'])
    inside = PurePosixPath(lease['guestRoot'])
    require(shared.is_absolute() and shared.resolve(strict=True) == shared and shared.is_dir()
            and inside.is_absolute() and inside.parent != PurePosixPath('/') and '..' not in inside.parts,
            'not a dedicated guest share')
    return lease, shared, inside


def capture(root, inputs):
    from .native_assembled_candidate import verify_install

    lease, shared, inside = load_lease(inputs)
    alias = lease['sshAlias']
    verify_install(inputs)
    try:
        verify_install({**inputs, 'packageSha256': '0' * 64})
    except ValueError as error:
        require('candidate package changed' in str(error), 'wrong failure for substituted package digest')
    else:
        raise ValueError('guest admission allowed a substituted digest')
    before, miss_before = inventory_sample(alias, inputs['platform'])
    folder = root / 'evidence'
    folder.mkdir()
    save(folder / 'candidate.json', inputs)
    # Exclusive reservation. Never reuse another guest project or overwrite an earlier install.
    project = shared / 'project'
    project.mkdir(mode=0o700)
    target = shared / 'installed'
    shutil.copytree(Path(inputs['host']).parent, target, symlinks=True)
    staged = {**inputs, 'host': str(target / Path(inputs['host']).name), 'server': str(target / Path(inputs['server']).name)}
    verify_install(staged)
    guest = adapter.MacGuest(ssh_alias=alias, architecture=inputs['platform'],
                             project=GuestProject(project, inside / 'project'), candidate=inside / 'installed' / Path(inputs['host']).name,
                             debugger=PurePosixPath(lease['debugger']), dotnet=PurePosixPath(lease['dotnet']),
                             program=PurePosixPath(lease['program']))
    raw = root / 'mac-journey'
    asyncio.run(adapter.run_guest(guest=guest, evidence=raw, expected_host_sha256=inputs['hostSha256']))
    after, miss_after = inventory_sample(alias, inputs['platform'])
    require(before == after and miss_before != miss_after, 'guest changed identity or reused its interpreter control')
    verify_install(staged)
    verify_install(inputs)
    # Preserve raw machine-wide names only on the dedicated controller. The SDK channel is fixture-scoped.
    (raw / 'session').rename(folder / 'session')
    peer = int((raw / 'observer/peer.pid').read_text().split()[0])
    observations = {'binding': reservation(inputs), 'before': before, 'after': after, 'serverPid': peer,
                    'controls': {'before': miss_before, 'after': miss_after,
                                 'positiveBefore': '/usr/bin/true', 'positiveAfter': '/usr/bin/true'}}
    save(folder / 'guest.json', observations)
    # The independent monitor, outside the guest's writable share, owns this one completed capture.
    audit = Path(lease['executionEvents'])
    require(audit.is_absolute() and audit.resolve(strict=True) == audit and not audit.is_relative_to(shared)
            and audit.is_file() and audit.stat().st_size <= 4 * 1024**2, 'missing independent guest audit')
    verify_audit(audit, inputs, replay_session(folder / 'session'), peer, observations['controls'])
    shutil.copyfile(audit, folder / 'execution-events.jsonl')
    return verify(inputs, folder)


def verify(inputs, evidence):
    record = json.loads((evidence / 'guest.json').read_bytes())
    require(record['binding'] == reservation(inputs) and inputs['platform'] in PLATFORMS,
            'guest observations belong to another registration')
    before = record['before']
    require(before == record['after'] and before['platform'] == inputs['platform']
            and before['controls'] == {'stockInvocation': 'exit-0', 'missingInterpreter': 'exec-enoent'}
            and before['scannedScopes'] >= 5 and before['systemPython3'] in ('absent', 'apple-signed-unexecuted'),
            'wrong Mac inventory or negative control')
    session = replay_session(evidence / 'session')
    events = verify_audit(evidence / 'execution-events.jsonl', inputs, session, record['serverPid'], record['controls'])
    return {'session': session, 'inventory': 'guest.json', **events}
