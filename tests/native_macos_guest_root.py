"""Test native loader and ordinary MCP availability in a fresh Darwin filesystem root."""
from __future__ import annotations

import asyncio
import os
import platform
import re
import shutil
import subprocess
from pathlib import Path

from .native_install_runner import require, save, sha256


SYSTEM = ('/usr/lib/dyld', '/usr/bin/id', '/bin/echo', '/System/Library/CoreServices/SystemVersion.plist')
CACHE = ('/System/Library/dyld', '/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld')


def guest_command(root, uid, gid, *args):
    require(uid > 0 and gid > 0 and root.is_absolute() and args[0].startswith('/'),
            'expected an absolute guest executable and nonprivileged identity')
    return ['/usr/bin/sudo', '-n', '/usr/bin/env', '-i', 'HOME=/home', 'PATH=/usr/bin:/bin',
            'TMPDIR=/tmp', 'LANG=en_US.UTF-8', '/usr/sbin/chroot', '-u', str(uid), '-g', str(gid),
            '-G', str(gid), str(root), *args]


def inventory(root):
    files = {}
    for path in root.rglob('*'):
        name = path.relative_to(root).as_posix()
        require(not path.is_symlink(), f'unexpected link: {name}')
        require(not re.search(r'^(?:lib)?(?:python|pypy|uvx?$)', path.name, re.I),
                f'interpreter or runtime inside guest: {name}')
        if path.is_file():
            files[name] = path.stat().st_size
    return files


def copy_system(root, source):
    target = root / source.relative_to(source.anchor)
    target.parent.mkdir(parents=True, exist_ok=True)
    # The sealed system, cryptex and writable runner root can be on different volumes.
    return shutil.copy(source.resolve(strict=True), target)


def prepare(root, evidence):
    guest = root / 'mac-root'
    guest.mkdir(mode=0o755)
    for folder in ('home', 'project', 'dev', 'private/tmp', 'tmp'):
        (guest / folder).mkdir(parents=True)
    for name in SYSTEM:
        copy_system(guest, Path(name))
    identity = os.getuid(), os.getgid()
    args = guest_command(guest, *identity, '/usr/bin/id', '-u')
    result = subprocess.run(args, capture_output=True, timeout=15)
    evidence['loader'] = [{'code': result.returncode, 'error': result.stderr.decode(errors='replace')[:1800]}]
    if result.returncode:
        # A changed root can require the signed cache at its system pathname.
        arch = platform.machine()
        caches = []
        for folder in CACHE:
            caches = [f for f in Path(folder).glob('dyld_shared_cache_' + arch + '*')
                      if f.is_file() and not f.name.endswith(('.map', '.symbols'))]
            if caches:
                break
        evidence['cache'] = {str(f): f.stat().st_size for f in caches}
        require(caches, 'no native shared cache files are accessible on the runner')
        for path in caches:
            copy_system(guest, path)
        result = subprocess.run(args, capture_output=True, timeout=30)
        evidence['loader'].append({'code': result.returncode, 'error': result.stderr.decode(errors='replace')[:1800]})
    require(result.returncode == 0 and result.stdout.strip() == str(identity[0]).encode(),
            'the macOS loader or nonprivileged root admission is not supported')
    evidence['uid'], evidence['gid'] = identity
    return guest


async def exchange(guest, entry, evidence, folder):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    args = guest_command(guest, os.getuid(), os.getgid(), entry, '--legacy-compat', '--project', '/project')
    with (folder / 'mac-peer.stderr').open('x') as stderr:
        async with stdio_client(StdioServerParameters(command=args[0], args=args[1:]), errlog=stderr) as streams:
            async with ClientSession(*streams) as session:
                async with asyncio.timeout(25):
                    info = await session.initialize()
                    evidence['server'] = info.serverInfo.model_dump(mode='json')
                    reply = await session.list_tools()
                    evidence['tools'] = sorted(tool.name for tool in reply.tools)
                    require('start_debug' in evidence['tools'] and 'attach_debug' in evidence['tools'],
                            'the installed client did not receive debugger tools')


def probe(root, inputs):
    from .native_assembled_candidate import verify_install
    from .native_install_runner import admit

    require(inputs['platform'] in ('macos-x64', 'macos-arm64') and admit(inputs['platform']) == root
            and os.environ['CANDIDATE_MODE'] == 'diagnostic' and os.environ['CANDIDATE_SCOPE'] == 'candidate-mac-root'
            and os.environ['GITHUB_REF'] == 'refs/heads/task/NCD-047' and os.environ['GITHUB_RUN_ATTEMPT'] == '1'
            and os.getuid() > 0, 'only a disposable native Mac can test this root')
    verify_install(inputs)
    folder = root / 'evidence'
    folder.mkdir(exist_ok=True)
    record = {'qualification': False, 'platform': inputs['platform'], 'packageSha256': inputs['packageSha256'],
              'os': platform.mac_ver()[0], 'architecture': platform.machine(), 'complete': False}
    save(folder / 'candidate.json', inputs)
    try:
        guest = prepare(root, record)
        source = Path(inputs['host'])
        product = shutil.copytree(source.parent, guest / 'app', symlinks=True)
        record['inventory'] = inventory(guest)
        require(sha256(product / source.name) == inputs['hostSha256'], 'guest executable changed')
        missing = subprocess.run(guest_command(guest, os.getuid(), os.getgid(), '/usr/bin/python3', '-V'),
                                 capture_output=True, timeout=15)
        record['negative'] = {'code': missing.returncode, 'error': missing.stderr.decode(errors='replace')[:600]}
        require(missing.returncode != 0 and b'No such file' in missing.stderr and b'python3' in missing.stderr,
                'absolute interpreter control did not demonstrate absence')
        asyncio.run(exchange(guest, '/app/' + source.name, record, folder))
        record['complete'] = True
    except BaseException as error:
        record['error'] = str(error)[:1200]
        raise
    finally:
        save(folder / 'mac-root.json', record)
