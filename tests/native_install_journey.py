"""Drive the released wheel and a self-contained installation through an ordinary MCP SDK client."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import shutil
import time
from datetime import timedelta
from pathlib import Path

import psutil

from .native_install_preservation import environment, run
from .native_install_runner import admit, require, save, sha256

MARKER = 'InstallScopeMarker'
PROFILE = 'NCD_INSTALL_PROFILE'
VERSION = '12345.71.31'  # Never a candidate for the net8.0 console fixture.


def payload(reply, tool):
    require(not reply.isError, f'MCP tool failed: {reply.content}')
    body = reply.structuredContent if reply.structuredContent is not None else json.loads(reply.content[0].text)
    body = body.get('result', body)
    require('error' not in body and isinstance(body.get('data'), dict), f'{tool} did not return successful data: {body}')
    return body['data']


def private_env(work, platform, sdk, entry, native):
    env = environment(work, platform)
    search = [entry.parent, sdk.resolve().parent]
    if os.name == 'nt':
        search.append(Path(env['SystemRoot']) / 'System32')
    env.update(PATH=os.pathsep.join(map(str, search)), DOTNET_ROOT=str(sdk.resolve().parent),
               DOTNET_HOST_PATH=str(sdk), DOTNET_CLI_HOME=str(work / 'home'), DOTNET_CLI_TELEMETRY_OPTOUT='1',
               DOTNET_CLI_DO_NOT_USE_MSBUILD_SERVER='1', MSBUILDDISABLENODEREUSE='1', UseSharedCompilation='false')
    if native:
        require(not any(shutil.which(name, path=env['PATH']) for name in ('python', 'python3', 'py', 'uv')),
                'candidate client PATH contains a Python launcher')
    return env


def register(store, config, entry, env):
    original = {'mcpServers': {'unrelated': {'command': 'keep-other-server'}}, 'preferences': {'keep': True}}
    save(store, original)
    record = json.loads(store.read_bytes())
    server = config['mcpServers']['netcoredbg']
    selected = shutil.which(server['command'], path=env['PATH'])
    require(selected and Path(selected).resolve() == entry.resolve(), 'emitted command is not the installed program')
    require(isinstance(server.get('args'), list) and '--project-from-cwd' in server['args'], 'setup omitted cwd configuration')
    record['mcpServers']['netcoredbg'] = server
    store.write_text(json.dumps(record), encoding='utf-8')
    received = json.loads(store.read_bytes())
    installed = received['mcpServers'].pop('netcoredbg')
    require(received == original, 'config import changed unrelated client settings')
    return installed


class Family:
    """Read-only observations of the single SDK transport this consumer opened."""

    def __init__(self):
        self.owner = psutil.Process()
        self.existing = set(self.owner.children())
        self.seen = {}

    def sample(self, program=None):
        for child in self.owner.children():
            if child in self.existing:
                continue
            try:
                relatives = [child, *child.children(recursive=True)]
            except psutil.NoSuchProcess:
                relatives = [child]
            for proc in relatives:
                try:
                    if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
                        continue
                    image = proc.exe()
                    is_target = program is not None and any(
                        Path(arg).is_absolute() and os.path.normcase(os.path.abspath(arg)) == os.path.normcase(str(program))
                        for arg in proc.cmdline())
                    key = (proc.pid, proc.create_time())
                    row = self.seen.setdefault(key, {'pid': key[0], 'birth': key[1], 'image': image, 'target': False})
                    row['target'] |= is_target
                except (psutil.NoSuchProcess, psutil.ZombieProcess):
                    continue

    async def closed(self):
        deadline = time.monotonic() + 5
        while True:
            alive = []
            for pid, birth in self.seen:
                try:
                    p = psutil.Process(pid)
                    if p.create_time() == birth and p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                        alive.append(pid)
                except psutil.NoSuchProcess:
                    pass
            if not alive or time.monotonic() >= deadline:
                return {'observed': list(self.seen.values()), 'remaining': alive}
            await asyncio.sleep(.1)


@contextlib.contextmanager
def client_path(path):
    previous = os.environ.get('PATH')
    os.environ['PATH'] = path
    try:
        yield
    finally:
        if previous is None:
            del os.environ['PATH']
        else:
            os.environ['PATH'] = previous


def same_file(left, right):
    return os.path.normcase(os.path.realpath(left)) == os.path.normcase(os.path.realpath(right))


async def exchange(label, entry, config, cwd, env, client_root, expected_root, project, output, *, native, launches=()):
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    frames = output / f'{label}-sdk.jsonl'
    family = Family()
    callbacks = 0

    with frames.open('x', encoding='utf-8') as trace, (output / f'{label}.stderr').open('x', encoding='utf-8') as diagnostics:
        def event(**fields):
            trace.write(json.dumps(fields, ensure_ascii=True, allow_nan=False) + '\n')
            trace.flush()

        async def roots(_context):
            nonlocal callbacks
            callbacks += 1
            result = types.ListRootsResult(roots=[types.Root(uri=client_root.as_uri(), name='owned installation project')])
            event(callback='roots/list', result=result.model_dump(mode='json', by_alias=True))
            return result

        runtime_env = {**env, **config.get('env', {})}
        params = StdioServerParameters(command=config['command'], args=config['args'], env=runtime_env, cwd=cwd)
        target = project.parent / 'bin/Debug/net8.0/NativePauseApp.dll'
        markers = []
        try:
            # Windows resolves an unqualified console script using the client's PATH. This
            # is the disposable SDK client's environment; the emitted command is unchanged.
            with client_path(runtime_env['PATH']):
                async with stdio_client(params, errlog=diagnostics) as (reader, writer):
                    async with ClientSession(reader, writer, list_roots_callback=roots if client_root else None,
                                             read_timeout_seconds=timedelta(seconds=90)) as session:
                        info = await session.initialize()
                        event(command=config['command'], args=config['args'], cwd=str(cwd), initialized=info.model_dump(mode='json', by_alias=True))
                        family.sample()

                        async def call(tool, **arguments):
                            reply = await session.call_tool(tool, arguments)
                            event(method='tools/call', tool=tool, arguments=arguments, reply=reply.model_dump(mode='json', by_alias=True))
                            return payload(reply, tool)

                        found = await call('find_code_symbol', name=MARKER)
                        require(same_file(found['project_root'], expected_root) and found['count'] == 1 and
                                Path(found['results'][0]['file']).name == expected_root.name + '-marker.cs',
                                f'{label}: wrong project for the marker: {found}')
                        if launches:
                            for prebuild, marker in launches:
                                args = {'program': str(target), 'cwd': str(project.parent), 'stop_at_entry': False,
                                        'pre_build': prebuild, 'launch_profile': 'install'}
                                if prebuild:
                                    args.update(build_project=str(project), build_configuration='Debug')
                                else:
                                    args['env'] = {PROFILE: marker}
                                pending = asyncio.create_task(call('start_debug', **args))
                                try:
                                    while not pending.done():
                                        family.sample(target)
                                        await asyncio.wait((pending,), timeout=.1)
                                    start = await pending
                                finally:
                                    if not pending.done():
                                        pending.cancel()
                                        await asyncio.gather(pending, return_exceptions=True)
                                require(start.get('success') is True, f'{label}: launch failed: {start}')
                                try:
                                    until = time.monotonic() + 20
                                    while True:
                                        family.sample(target)
                                        lines = (await call('get_output_tail', lines=30)).get('output', '').splitlines()
                                        if 'NATIVE_PAUSE_READY' in lines and f'NATIVE_INSTALL_PROFILE={marker}' in lines:
                                            break
                                        require(time.monotonic() < until, f'{label}: target output did not confirm {marker}: {lines}')
                                        await asyncio.sleep(.25)
                                    if prebuild:
                                        report = await call('get_build_diagnostics')
                                        require(report.get('success') is True, f'{label}: no successful pre-build: {report}')
                                    markers.append(marker)
                                finally:
                                    stopped = await call('stop_debug')
                                    require(stopped.get('success') is True, f'{label}: stop not confirmed: {stopped}')
                        family.sample()
        finally:
            cleanup = await family.closed()
            event(cleanup=cleanup)
        rows = cleanup['observed']
        require(rows and not cleanup['remaining'], f'{label}: unconfirmed SDK process cleanup: {cleanup}')
        if native:
            require(any(same_file(row['image'], entry) for row in rows), 'SDK did not start the installed native apphost')
            require(not any(Path(row['image']).name.lower().startswith(('python', 'pypy')) for row in rows), 'native session invoked Python')
        if launches:
            require(any(r['target'] for r in rows) and any(Path(r['image']).stem.lower() == 'netcoredbg' for r in rows),
                    f'{label}: missing real target or debugger identity')
        if label.endswith('-emitted'):
            require(callbacks > 0, f'{label}: client root was not requested')
        return {'root': found['project_root'], 'markerFile': found['results'][0]['file'], 'callbacks': callbacks,
                'launchMarkers': markers, 'processes': len(rows), 'remaining': cleanup['remaining'], 'trace': frames.name}


def failed_peer_drained(trace: Path, entry: Path) -> bool:
    if not trace.is_file():
        return False
    last = None
    with trace.open(encoding='utf-8') as stream:
        for line in stream:
            if line.strip():
                last = line
    if last is None:
        return False
    cleanup = json.loads(last).get('cleanup', {})
    return cleanup.get('remaining') == [] and any(same_file(row['image'], entry) for row in cleanup.get('observed', []))


def marker_file(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / (directory.name + '-marker.cs')).write_text(f'public class {MARKER} {{ }}\n', encoding='utf-8')


async def capture(root: Path, output: Path, platform: str, host: Path, reference: Path, wheel: Path, project: Path, sdk: Path) -> dict:
    admit(platform)
    require(not any(root.iterdir()) and not any(output.iterdir()), 'fresh positive workspace required')
    facts = {}
    candidate_launch_failure = None
    stock = None
    for side, entry in (('candidate', host), ('reference', reference)):
        native = side == 'candidate'
        work = root / side
        work.mkdir()
        env = private_env(work, platform, sdk, entry, native)
        prefix = ['--legacy-compat'] if native else []
        shim_name = 'dbgshim.dll' if os.name == 'nt' else 'libdbgshim.so'
        sdk_marker = work / 'shim-scan'
        shim = sdk_marker / 'shared/Microsoft.NETCore.App' / VERSION / shim_name
        shim.parent.mkdir(parents=True)
        shim.write_bytes(b'owned cache observation, not a loadable library')
        setup_env = {**env, 'DOTNET_ROOT': str(sdk_marker)}
        if native:
            setup_env['PATH'] = str(entry.parent)
            setup_env.pop('DOTNET_HOST_PATH', None)
        else:
            # Use the stock adapter just installed by the candidate as an explicit manual
            # input to the reference; this is not evidence of Python auto-provisioning.
            reference_stock = work / 'stock'
            shutil.copytree(stock.parent, reference_stock)
            stock = reference_stock / stock.name
            setup_env['NETCOREDBG_PATH'] = str(stock)
        first = await run(entry, [*prefix, '--setup'], cwd=work, env=setup_env)
        save(output / f'{side}-setup.json', first)
        require(first['code'] == 0, f'{side} setup failed: {first["stderr"][-1200:]}')
        config = register(work / 'client.json', json.loads(first['stdout']), entry, env)
        if native:
            require('Downloaded a verified managed debugger.' in first['stderr'], 'cold setup did not provision the debugger')
            stock = Path(config['env']['NETCOREDBG_PATH']).resolve(strict=True)
            require(stock.is_relative_to(work / 'home') and os.access(stock, os.X_OK), 'debugger not in private native home')
            if os.name == 'nt':
                require(same_file(config['env']['FLAUI_BRIDGE_PATH'], host.parent / 'bridge/FlaUIBridge.exe'), 'bundled bridge not selected')
        adapter_hash = sha256(stock)
        cached = work / 'home/.netcoredbg-mcp/dbgshim' / VERSION / shim_name
        require(cached.read_bytes() == shim.read_bytes(), f'{side} did not cache the controlled runtime shim')
        cached_write = cached.stat().st_mtime_ns
        again = await run(entry, [*prefix, 'setup'], cwd=work, env=setup_env)
        save(output / f'{side}-reuse.json', again)
        require(again['code'] == 0 and json.loads(again['stdout']) == json.loads(first['stdout']) and
                cached.read_bytes() == shim.read_bytes() and cached.stat().st_mtime_ns == cached_write and sha256(stock) == adapter_hash,
                f'{side} did not preserve the installed debugger, cached shim and emitted config on reuse')
        app = work / 'client-project'
        shutil.copytree(project.parent, app, ignore=shutil.ignore_patterns('obj'))
        local_project = app / project.name
        marker_file(app)
        save(app / '.netcoredbg-mcp.launch.json', {'defaultProfile': 'install', 'profiles': {'install': {'env': {PROFILE: 'from-profile'}}}})
        directories = {key: work / key for key in ('cwd-project', 'explicit-project', 'mcp-env', 'server-env')}
        for folder in directories.values():
            marker_file(folder)
        cwd_root = directories['cwd-project']
        (cwd_root / 'cwd-project.csproj').write_text('<Project />', encoding='utf-8')
        cwd = cwd_root / 'nested'
        cwd.mkdir()
        # Load the command from the customer-style store, not from the build tree.
        emitted = json.loads((work / 'client.json').read_bytes())['mcpServers']['netcoredbg']
        explicit = {**emitted, 'args': [*prefix, '--project', str(directories['explicit-project'])]}
        route_rows = {}
        for name, settings, additions, offered, expected in (
            ('emitted', emitted, {}, app, app), ('cwd', emitted, {}, None, cwd_root),
            ('explicit', explicit, {}, app, directories['explicit-project']),
            ('mcp-env', explicit, {'MCP_PROJECT_ROOT': str(directories['mcp-env'])}, app, directories['mcp-env']),
            ('server-env', explicit, {'MCP_PROJECT_ROOT': str(directories['mcp-env']), 'NETCOREDBG_PROJECT_ROOT': str(directories['server-env'])}, app, directories['server-env']),
        ):
            log = output / f'{side}-{name}.log'
            prefix_bytes = b'prior client diagnostics\n'
            log.write_bytes(prefix_bytes)
            level = 'WARNING' if name == 'cwd' else 'INFO'
            try:
                route_rows[name] = await exchange(f'{side}-{name}', entry, settings, cwd,
                                                   {**env, **additions, 'LOG_FILE': str(log), 'LOG_LEVEL': level},
                                                   offered, expected, local_project, output, native=native,
                                                   launches=((False, 'from-tool'), (True, 'from-profile')) if name == 'emitted' else ())
            except Exception as failure:
                if native and name == 'emitted':
                    # A version query of the installed stock binary separates loader failure from DAP failure.
                    try:
                        version = await run(stock, ['--version'], cwd=work, env=env, timeout=10)
                    except (OSError, TimeoutError) as diagnostic:
                        version = {'error': type(diagnostic).__name__, 'message': str(diagnostic)}
                    save(output / 'failed-launch-adapter-version.json', version)
                    # Observe the reference once too if the original SDK process family is gone.
                    # It gets a separate root/registration; a passing reference never waives this failure.
                    trace = output / 'candidate-emitted-sdk.jsonl'
                    if failed_peer_drained(trace, host):
                        candidate_launch_failure = failure
                        break
                raise
            content = log.read_bytes()
            require(content.startswith(prefix_bytes), f'{side}-{name}: the existing log was overwritten')
            appended = content[len(prefix_bytes):].decode('utf-8')
            require((' - INFO - ' in appended) == (level == 'INFO'), f'{side}-{name}: log level or destination mismatch')
            route_rows[name]['diagnostics'] = {'file': log.name, 'level': level, 'appendedBytes': len(content) - len(prefix_bytes)}
        facts[side] = {'setup': first['argv'], 'emitted': config, 'reusedConfig': json.loads(again['stdout']),
                       'adapter': str(stock), 'adapterSha256': adapter_hash, 'cachedShimSha256': sha256(cached),
                       'routes': route_rows, 'clientStore': str(work / 'client.json'), 'clientCwd': str(cwd),
                       'provisioning': 'clean pinned download' if native else 'explicit existing stock adapter'}
    if candidate_launch_failure is not None:
        raise candidate_launch_failure
    return {'ownedCleanup': True, 'observed': f'{platform}: both installed entries produced usable SDK configurations, '
            'resolved five distinct project-root cases, and started and stopped a real prebuilt and pre-build/profile target.',
            'request': {'client': 'mcp', 'clientVersion': importlib.metadata.version('mcp'), 'project': str(project),
                        'wheelSha256': sha256(wheel), 'nativeSha256': sha256(host)}, 'reference': facts['reference'], 'actual': facts['candidate']}
