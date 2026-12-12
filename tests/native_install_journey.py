"""Drive the released wheel and a self-contained installation through an ordinary MCP SDK client."""
from __future__ import annotations

import asyncio
import contextlib
import errno
import importlib.metadata
import json
import os
import platform
import shutil
import sys
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

import psutil

from .native_install_preservation import bare_environment, environment, run
from .native_install_runner import REPO, admit, require, save, sha256
from .native_install_target_trace import AdapterImageTrace, TargetRuntimeTrace

MARKER = 'InstallScopeMarker'
PROFILE = 'NCD_INSTALL_PROFILE'
ENTRY_RECEIPT = 'NCD_INSTALL_ENTRY_RECEIPT'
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


MAXIMUM_DEPTH = 8          # an SDK transport is two or three levels deep
MAXIMUM_OWNED = 256        # a bounded tree walk, never the whole process table
PROBES = 10                # re-reads of a non-target first seen in one start window (~1s at 100ms)
UNCLASSIFIED = 40          # a process whose image never became readable keeps its identity only
GONE = object()            # an identity that exited or became a zombie between two samples


class LineageIncompleteError(Exception):
    """A parent-filtered enumeration was cut short; absence from it is not evidence of absence.

    libproc reports a failed syscall as 0 with errno set (proc_listpids in
    libsyscall/wrappers/libproc/libproc.c), so a zero count alone is not an empty parent.
    """

    def __init__(self, reason, pids=()):
        super().__init__(reason)
        self.reason, self.pids = reason, list(pids)


def darwin_lineage(listing=None):
    """Children of one parent through libproc, never through a process-table scan."""
    import ctypes

    if listing is None:
        listing = ctypes.CDLL('/usr/lib/libproc.dylib', use_errno=True).proc_listchildpids
        listing.restype = ctypes.c_int
        listing.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_int]

    def direct(pid):
        capacity = 16
        while True:
            buffer = (ctypes.c_int * capacity)()
            ctypes.set_errno(0)
            # The documented return is the number of pids copied; the buffer size is in bytes.
            count = listing(pid, buffer, ctypes.sizeof(buffer))
            failure = ctypes.get_errno()
            if count > 0:
                pids = [buffer[index] for index in range(min(count, capacity))]
                if count < capacity:
                    return pids
                if capacity >= MAXIMUM_OWNED:
                    raise LineageIncompleteError('truncated', pids)
                capacity = min(capacity * 4, MAXIMUM_OWNED)
                continue
            if failure == errno.ESRCH:
                raise LineageIncompleteError('gone', [])
            if failure:
                # Denied or otherwise unreadable: the parent may have children we cannot see.
                raise LineageIncompleteError(f'errno {failure}', [])
            if count < 0:
                raise LineageIncompleteError('error', [])
            return []

    def descendants(pid):
        found, frontier, depth = [], [pid], 0
        while frontier and depth < MAXIMUM_DEPTH:
            following = []
            for parent in frontier:
                try:
                    children = direct(parent)
                except LineageIncompleteError as incomplete:
                    raise LineageIncompleteError(incomplete.reason, found + following + incomplete.pids) from None
                for child in children:
                    if child in found or child in following:
                        continue
                    if len(found) + len(following) >= MAXIMUM_OWNED:
                        raise LineageIncompleteError('truncated', found + following)
                    following.append(child)
            found.extend(following)
            frontier, depth = following, depth + 1
        if frontier:
            raise LineageIncompleteError('depth', found)
        return found

    return descendants


def psutil_lineage(pid):
    """One parent map per query, on the platforms whose tree walk psutil already provides."""
    try:
        return [child.pid for child in psutil.Process(pid).children(recursive=True)]
    except psutil.NoSuchProcess:
        raise LineageIncompleteError('gone', []) from None
    except (OSError, psutil.Error):
        raise LineageIncompleteError('psutil', []) from None


def platform_lineage():
    return darwin_lineage() if sys.platform == 'darwin' else psutil_lineage


_UNSET = object()  # distinguishes "ask the system" from a fact-checked answer


def running_translated():
    """True/False for a proven translation state, None when the system does not say."""
    import ctypes

    value, size = ctypes.c_int(0), ctypes.c_size_t(ctypes.sizeof(ctypes.c_int))
    if ctypes.CDLL(None, use_errno=True).sysctlbyname(b'sysctl.proc_translated', ctypes.byref(value),
                                                      ctypes.byref(size), None, 0) != 0:
        # Apple's processIsTranslated example defines ENOENT as a native process.
        return False if ctypes.get_errno() == errno.ENOENT else None
    return value.value != 0


def intel_mac(*, system=None, machine=None, translated=_UNSET):
    """True only for a proven native x64 process on Intel macOS; an indeterminate answer is not Intel."""
    system = sys.platform if system is None else system
    machine = platform.machine() if machine is None else machine
    if system != 'darwin' or machine.lower() != 'x86_64':
        return False
    evidence = running_translated() if translated is _UNSET else translated
    return evidence is False


INTEL_MAC = intel_mac()


class Family:
    """Read-only observations of the single SDK transport this consumer opened."""

    def __init__(self, *, owner=None, lineage=None, process=None, now=time.monotonic,
                 clock=time.monotonic, cpu_clock=time.process_time):
        self.owner = os.getpid() if owner is None else owner
        self.lineage = platform_lineage() if lineage is None else lineage
        self.process = psutil.Process if process is None else process
        self.now, self.clock, self.cpu_clock = now, clock, cpu_clock
        self.seen, self.state, self.round = {}, {}, 0
        self.unidentified = set()
        require(self._descendants(self.owner) == [], 'SDK observation requires an initially empty child tree')
        self.complete = True
        self.begin()

    def begin(self):
        """Open the observer-cost window of one start request."""
        self.cost = {'samples': 0, 'complete': True, 'seconds': 0.0, 'cpuSeconds': 0.0}
        self.opened, self.asked = self.round, self.now()

    def _descendants(self, pid):
        """Owned pids, or None when the enumeration could not be completed."""
        try:
            return list(self.lineage(pid))
        except LineageIncompleteError:
            return None

    def sample(self, program=None):
        """One sighting. Returns whether the owned tree was enumerated in full."""
        started, cpu = self.clock(), self.cpu_clock()
        self.round += 1
        pids = self._descendants(self.owner)
        try:
            # Every sighting refreshes the cheap identity, so a reused pid becomes a new row
            # instead of inheriting an earlier lifetime's image, target flag or birth.
            for pid in pids or ():
                self._observe(pid, program)
        finally:
            self.cost['samples'] += 1
            self.cost['complete'] = self.cost['complete'] and pids is not None and not self.unidentified
            self.complete = self.complete and pids is not None
            self.cost['seconds'] += self.clock() - started
            self.cost['cpuSeconds'] += self.cpu_clock() - cpu
        return pids is not None and not self.unidentified

    def _observe(self, pid, program):
        # Ask the cheap identity every sighting: a reused pid is a different process, and a
        # cached birth would fold the new lifetime into the historical row.
        try:
            process = self.process(pid)
            birth = process.create_time()
            if birth is None:
                self.unidentified.add(pid)
                return
        except psutil.NoSuchProcess:
            self.unidentified.discard(pid)
            return
        except (OSError, psutil.Error):
            self.unidentified.add(pid)
            return
        self.unidentified.discard(pid)
        key = (pid, birth)
        if key not in self.seen:
            self.seen[key] = {'pid': pid, 'birth': birth, 'image': None, 'target': False,
                              'observed': self.now()}
            self.state[key] = {'round': self.round, 'asked': None, 'probes': 0, 'unread': 0}
        row, note = self.seen[key], self.state[key]
        if row['target'] or not self._due(row, note, program):
            return
        note['asked'] = program
        observed = self._probe(process, program)
        if observed is GONE:
            if row['image'] is None:
                del self.seen[key], self.state[key]
            return
        if observed is None:
            note['unread'] += 1
            return
        # exe() and cmdline() are PID-based reads. Bookend them with a NEW Process:
        # psutil caches create_time() on each instance, including the one used above.
        try:
            if self.process(pid).create_time() != birth:
                self.unidentified.add(pid)
                return
        except psutil.NoSuchProcess:
            return
        except (OSError, psutil.Error):
            self.unidentified.add(pid)
            return
        row['image'], is_target = observed
        row['target'] = row['target'] or is_target
        note['probes'] += 1

    def _due(self, row, note, program):
        # A classified process keeps its image and argv for the rest of the run. Two things may
        # still change its answer: the request learns which program it starts (``program``), and
        # a process sighted between spawn and exec reads its parent's image until it execs.
        if note['asked'] != program:
            return True
        if row['image'] is None:
            return note['unread'] < UNCLASSIFIED
        return note['round'] > self.opened and note['probes'] < PROBES

    @staticmethod
    def _probe(process, program):
        # An exited or zombie identity is gone; a process that has not exec'd yet only has no
        # readable image, and keeps its identity until the fixture's image can be seen.
        try:
            if process.status() == psutil.STATUS_ZOMBIE:
                return GONE
            image = process.exe()
            if not image:
                return None
            if program is None:
                return image, False
            return image, any(
                Path(arg).is_absolute() and os.path.normcase(os.path.abspath(arg)) == os.path.normcase(str(program))
                for arg in process.cmdline())
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return GONE
        except (OSError, psutil.Error):
            return None

    def identities(self, *, current_only=False):
        """Retained pid to birth; ``current_only`` keeps identities first seen by this request."""
        return {row['pid']: row['birth'] for key, row in self.seen.items()
                if not current_only or self.state[key]['round'] > self.opened}

    def timeline(self, answered, wall_requested, wall_replied, *, launch, succeeded):
        """Observer cost and this request's processes, relative to the request that started them.

        Positions come from the sighting instant: psutil's create_time is an epoch instant and
        the request clock is monotonic, so a birth cannot be subtracted from a request time.
        """
        rows = [row for key, row in self.seen.items() if self.state[key]['round'] > self.opened]
        adapter = [row for row in rows if Path(row['image'] or '').stem.lower() == 'netcoredbg']
        target = [row for row in rows if row['target']]
        asked = self.asked

        def seen(found):
            return None if not found else round((min(row['observed'] for row in found) - asked) * 1000, 1)

        def born(found):
            if not found:
                return None
            reported = min(row['birth'] for row in found)
            # psutil reports some platforms' creation times from boot; only an epoch instant can
            # be compared with the request clock, so a boot-relative one is reported unplaced.
            return {'reported': reported,
                    'afterRequestMs': (round((reported - wall_requested) * 1000, 1)
                                       if reported >= 1_000_000_000 else None)}

        return {'kind': 'startup-window', 'launch': launch, 'succeeded': succeeded,
                'complete': bool(self.cost['complete']), 'seconds': round(answered - asked, 6),
                'requestEpoch': round(wall_requested, 3), 'replyEpoch': round(wall_replied, 3),
                'samples': self.cost['samples'], 'sampleSeconds': round(self.cost['seconds'], 6),
                'sampleCpuSeconds': round(self.cost['cpuSeconds'], 6),
                'adapterSeenMs': seen(adapter), 'targetSeenMs': seen(target),
                'adapterBirth': born(adapter), 'targetBirth': born(target)}

    def current_adapters(self, adapter_path):
        return [key for key, row in self.seen.items() if self.state[key]['round'] > self.opened and
                row['image'] and same_file(row['image'], adapter_path)]

    def current_targets(self):
        return [key for key, row in self.seen.items() if row['target'] and self.state[key]['round'] > self.opened]

    def entry_identity(self, pid, birth):
        """Whether this request itself observed that exact (pid, birth), not a historical row."""
        key = (pid, birth)
        return key in self.seen and self.seen[key]['target'] and self.state[key]['round'] > self.opened

    @contextlib.asynccontextmanager
    async def monitor_shutdown(self):
        async def watch():
            while True:
                await asyncio.sleep(.05)
                self.sample()

        self.sample()
        observer = asyncio.create_task(watch())
        try:
            yield
        finally:
            observer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await observer
            self.sample()

    async def closed(self):
        """Retained rows and the pids still alive under their own birth, or incomplete.

        A reused pid is a new lifetime: comparing the fresh birth keeps it out of ``remaining``
        and its historical row out of the cleanup decision.
        """
        deadline = time.monotonic() + 5
        while True:
            self.sample()
            alive, confirmed = [], True
            for pid, birth in self.seen:
                try:
                    p = self.process(pid)
                    fresh_birth = p.create_time()
                    if fresh_birth is None:
                        confirmed = False
                    elif fresh_birth == birth:
                        if p.is_running() and p.status() != psutil.STATUS_ZOMBIE:
                            alive.append(pid)
                except psutil.NoSuchProcess:
                    pass
                except (OSError, psutil.Error):
                    # An identity we can no longer read cannot be called either way.
                    confirmed = False
            for pid in tuple(self.unidentified):
                try:
                    p = self.process(pid)
                    if not p.is_running() or p.status() == psutil.STATUS_ZOMBIE:
                        self.unidentified.discard(pid)
                except psutil.NoSuchProcess:
                    self.unidentified.discard(pid)
                except (OSError, psutil.Error):
                    pass  # This PID still has no confirmed lifetime or exit.
            if not alive or time.monotonic() >= deadline:
                complete = self.complete and confirmed and not self.unidentified
                return {'observed': list(self.seen.values()), 'remaining': alive,
                        'unidentifiedPids': sorted(self.unidentified), 'complete': complete,
                        'windowComplete': bool(self.cost['complete'])}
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


def entry_receipt(directory):
    """Name one fixture entry receipt per start; the fixture writes it at managed Main."""
    return {'directory': Path(directory), 'token': uuid.uuid4().hex, 'asked': None}


def entry_observed(receipt, family):
    """Read the receipt the fixture wrote, if any, and relate it to an owned identity."""
    def resolve():
        # A relative name, so the read asks for exactly the file the fixture was told to create.
        path = receipt['directory'] / f".ncd-entry-{receipt['token']}.json"
        if not path.is_file():
            return {'state': 'absent', 'token': receipt['token']}
        body = json.loads(path.read_text(encoding='utf-8'))
        if body.get('token') != receipt['token']:
            return {'state': 'unconfirmed', 'token': receipt['token']}
        pid = int(body['pid'])
        birth = family.identities(current_only=True).get(pid)
        written = body['utcUnixMs']
        if type(written) is not int:
            return {'state': 'unconfirmed', 'token': receipt['token']}
        writer_ticks = body.get('writerStartUnixTicks')
        # Darwin exposes the same kernel birth timestamp to .NET and psutil at microsecond resolution.
        current = (type(writer_ticks) is int and writer_ticks >= 0 and birth is not None and
                   (writer_ticks + 5) // 10 == round(birth * 1_000_000) and writer_ticks // 10_000 <= written and
                   family.entry_identity(pid, birth) and sum(1 for target_pid, _ in family.current_targets() if target_pid == pid) == 1)
        return {'state': 'created', 'token': receipt['token'], 'pid': pid, 'birth': birth if current else None,
                'pidRelation': 'owned' if current else 'unconfirmed',
                'writerStartUnixTicks': writer_ticks if type(writer_ticks) is int else None,
                'entryMsAfterRequest': (None if receipt['asked'] is None else
                                        round(float(body['utcUnixMs']) - receipt['asked'] * 1000, 1))}

    try:
        return resolve()
    except (OSError, ValueError, KeyError, TypeError):
        return {'state': 'unconfirmed', 'token': receipt['token']}


def start_window(family, receipt, launch, failure, start, wall_requested, replied, wall_replied):
    """The JSONL fields of one start request, written after its exact reply or failure."""
    succeeded = failure is None and isinstance(start, dict) and start.get('success') is True
    fields = family.timeline(replied, wall_requested, wall_replied, launch=launch, succeeded=succeeded)
    if receipt is not None:
        fields['entry'] = entry_observed(receipt, family)
        if trace := receipt.get('runtimeTrace'):
            fields['targetRuntime'] = trace.observe(family.current_targets())
    return fields


RUNTIME_SHORTCUTS = frozenset({'DOTNET_ROOT', 'DOTNET_ROOT_X64', 'DOTNET_ROOT_ARM64',
                                'DOTNET_HOST_PATH', 'DOTNET_MULTILEVEL_LOOKUP', 'MSBuildSDKsPath'})
LAUNCHERS = ('python', 'python3', 'py', 'uv', 'dotnet')


def undiscoverable(label, env, empty, initialized, found):
    """Assert the client could not discover an SDK, and describe the observation.

    The claim is about discoverability from this effective child environment: one private
    empty PATH and no runtime shortcut. It says nothing about a machine-wide runtime and is
    not evidence for NCD-049.
    """
    entries = [entry for entry in env.get('PATH', '').split(os.pathsep) if entry]
    require(entries == [str(empty)] and Path(empty).is_dir(),
            f'{label}: child PATH is not the private empty directory: {entries}')
    require(not any(name in env for name in RUNTIME_SHORTCUTS),
            f'{label}: a runtime shortcut reached the child environment')
    resolved = {name: shutil.which(name, path=env['PATH']) for name in LAUNCHERS}
    require(not any(resolved.values()), f'{label}: the private PATH resolved a launcher')
    return {'kind': 'sdk-undiscoverable', 'path': env['PATH'],
            'defined': sorted(name for name in env if name in RUNTIME_SHORTCUTS),
            'launchers': resolved, 'initialized': initialized.protocolVersion,
            'markerFile': found['results'][0]['file'], 'markerCount': found['count']}


class IntelCompanion(NamedTuple):
    adapter: Path
    shim_uuid: str


def installed_intel_companion(platform, entry):
    if platform != 'macos-x64':
        return None
    pins = json.loads((REPO / 'host/NetCoreDbg.Mcp.Stateless/IntelNet8Debugger.json').read_bytes())
    directory = Path(entry).parent / pins['directory']
    adapter = directory / 'netcoredbg'
    shim = directory / 'libdbgshim.dylib'
    require(os.access(adapter, os.X_OK) and sha256(adapter) == pins['stockFiles']['netcoredbg']['sha256']
            and sha256(shim) == pins['shimPackage']['file']['sha256'],
            'installed package did not carry the expected Intel debugger companion')
    return IntelCompanion(adapter, pins['shimPackage']['uuid'])


async def exchange(label, entry, config, cwd, env, client_root, expected_root, project, output, *,
                   native, launches=(), bare=None, expected_adapter=None, startup_probe=None):
    if startup_probe is not None:
        require(INTEL_MAC and native and label == 'candidate-emitted'
                and expected_adapter is not None and launches == ((False, 'from-tool'),)
                and os.environ.get('NCD_INTEL_RUNTIME_OBSERVE') == '1',
                'startup phase requires the one original Intel route and loader witnesses')
    from mcp import ClientSession, StdioServerParameters, types
    from mcp.client.stdio import stdio_client

    frames = output / f'{label}-sdk.jsonl'
    family = Family()
    callbacks = 0

    with contextlib.ExitStack() as scratch, frames.open('x', encoding='utf-8') as trace, (output / f'{label}.stderr').open('x', encoding='utf-8') as diagnostics:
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
        adapter_trace = None
        if INTEL_MAC and launches and os.environ.get('NCD_INTEL_RUNTIME_OBSERVE') == '1':
            private = scratch.enter_context(tempfile.TemporaryDirectory(prefix='.peer-runtime-', dir=project.parent.parent))
            adapter_trace = AdapterImageTrace(private)
            runtime_env.update(adapter_trace.environment())
        params = StdioServerParameters(command=config['command'], args=config['args'], env=runtime_env, cwd=cwd)
        target = project.parent / 'bin/Debug/net8.0/NativePauseApp.dll'
        markers, undiscovered, failed_entry = [], None, None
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
                        if bare:
                            undiscovered = undiscoverable(label, runtime_env, bare, info, found)
                            event(**undiscovered)
                        if launches:
                            for prebuild, marker in launches:
                                args = {'program': str(target), 'cwd': str(project.parent), 'stop_at_entry': False,
                                        'pre_build': prebuild, 'launch_profile': 'install'}
                                launch_env = {} if prebuild else {PROFILE: marker}
                                if prebuild:
                                    args.update(build_project=str(project), build_configuration='Debug')
                                # Intel macOS only: one named entry receipt, fresh per start request.
                                # Tool arguments still outrank the launch profile's own variables.
                                receipt = entry_receipt(project.parent) if INTEL_MAC else None
                                runtime_trace = None
                                if receipt is not None:
                                    launch_env[ENTRY_RECEIPT] = receipt['token']
                                    if (not prebuild or expected_adapter is not None) and os.environ.get('NCD_INTEL_RUNTIME_OBSERVE') == '1':
                                        directory = scratch.enter_context(tempfile.TemporaryDirectory(prefix='.target-runtime-', dir=project.parent.parent))
                                        runtime_trace = TargetRuntimeTrace(directory)
                                        receipt['runtimeTrace'] = runtime_trace
                                        launch_env.update(runtime_trace.environment())
                                if launch_env:
                                    args['env'] = launch_env
                                family.begin()
                                wall_requested = time.time()
                                if receipt is not None:
                                    receipt['asked'] = wall_requested
                                replied_at = None

                                async def start_debug():
                                    nonlocal replied_at
                                    try:
                                        return await call('start_debug', **args)
                                    finally:
                                        replied_at = (time.monotonic(), time.time())

                                pending = asyncio.create_task(start_debug())
                                failure = None
                                phase = None
                                try:
                                    while not pending.done():
                                        complete = family.sample(target)
                                        if (startup_probe is not None and phase is None and complete
                                                and adapter_trace is not None
                                                and runtime_trace is not None):
                                            phase = await startup_probe(
                                                family, pending, target, Path(env['DOTNET_HOST_PATH']),
                                                expected_adapter, adapter_trace, runtime_trace,
                                            )
                                        await asyncio.wait((pending,), timeout=.1)
                                    start = await pending
                                except BaseException as raised:  # a cancelled request still has a window
                                    failure, start = raised, {}
                                finally:
                                    if not pending.done():
                                        pending.cancel()
                                        await asyncio.gather(pending, return_exceptions=True)
                                event(**start_window(family, receipt, marker, failure, start,
                                                     wall_requested, *(replied_at or (time.monotonic(), time.time()))))
                                if startup_probe is not None:
                                    event(kind='intel-startup-phase', launch=marker,
                                          **(phase or {'status': 'start-ended-before-admission'}))
                                loaded_adapter = None
                                if adapter_trace is not None and (expected_adapter is not None or not prebuild):
                                    adapter_path = str(expected_adapter.adapter) if expected_adapter is not None else runtime_env['NETCOREDBG_PATH']
                                    loaded_adapter = adapter_trace.observe(family.current_adapters(adapter_path), adapter_path)
                                    event(kind='adapter-images', boundary='start-reply', launch=marker,
                                          **loaded_adapter)
                                if receipt is not None and (failure is not None or start.get('success') is not True):
                                    failed_entry = (marker, receipt)
                                if failure is not None:
                                    raise failure
                                require(start.get('success') is True, f'{label}: launch failed: {start}')
                                try:
                                    if expected_adapter is not None:
                                        image = loaded_adapter and loaded_adapter['loaded']['libdbgshim.dylib']
                                        require(image is not None and image['adjacentToAdapter'] is True
                                                and image['uuid'].casefold() == expected_adapter.shim_uuid.casefold(),
                                                'successful launch did not load the verified adjacent shim for the expected adapter lifetime')
                                    until = time.monotonic() + 20
                                    while True:
                                        family.sample(target)
                                        lines = (await call('get_output_tail', lines=30)).get('output', '').splitlines()
                                        if 'NATIVE_PAUSE_READY' in lines and f'NATIVE_INSTALL_PROFILE={marker}' in lines:
                                            if receipt is not None:
                                                event(kind='managed-entry', boundary='ready-output', launch=marker,
                                                      entry=entry_observed(receipt, family))
                                                if rt := receipt.get('runtimeTrace'):
                                                    target_runtime = rt.observe(family.current_targets())
                                                    event(kind='target-runtime', boundary='ready-output', launch=marker, **target_runtime)
                                                    if expected_adapter is not None:
                                                        loaded_clr = target_runtime['loadedCoreClr']
                                                        require(loaded_clr is not None and
                                                                (loaded_clr['frameworkPatch'] or '').startswith('8.'),
                                                                'Intel companion launch did not attest a loaded .NET 8 runtime')
                                            break
                                        require(time.monotonic() < until, f'{label}: target output did not confirm {marker}: {lines}')
                                        await asyncio.sleep(.25)
                                    if prebuild:
                                        report = await call('get_build_diagnostics')
                                        require(report.get('success') is True, f'{label}: no successful pre-build: {report}')
                                    markers.append(marker)
                                finally:
                                    async with family.monitor_shutdown():
                                        stopped = await call('stop_debug')
                                    require(stopped.get('success') is True, f'{label}: stop not confirmed: {stopped}')
                        family.sample()
        finally:
            cleanup = await family.closed()
            if failed_entry is not None:
                marker, receipt = failed_entry
                event(kind='managed-entry', boundary='after-cleanup-observation', launch=marker,
                      entry=entry_observed(receipt, family))
                if rt := receipt.get('runtimeTrace'):
                    event(kind='target-runtime', boundary='after-cleanup-observation', launch=marker,
                          **rt.observe(family.current_targets()))
            event(cleanup=cleanup)
        rows = cleanup['observed']
        # Partial or failed enumeration is not evidence that nothing is left running.
        require(cleanup['complete'], f'{label}: owned process enumeration was incomplete: {cleanup}')
        require(rows and not cleanup['remaining'], f'{label}: unconfirmed SDK process cleanup: {cleanup}')
        if native:
            require(any(row['image'] and same_file(row['image'], entry) for row in rows),
                    'SDK did not start the installed native apphost')
            require(not any(Path(row['image'] or '').name.lower().startswith(('python', 'pypy')) for row in rows),
                    'native session invoked Python')
        if launches:
            require(any(r['target'] for r in rows) and
                    any(Path(r['image'] or '').stem.lower() == 'netcoredbg' for r in rows),
                    f'{label}: missing real target or debugger identity')
        if label.endswith('-emitted'):
            require(callbacks > 0, f'{label}: client root was not requested')
        route = {'root': found['project_root'], 'markerFile': found['results'][0]['file'], 'callbacks': callbacks,
                 'launchMarkers': markers, 'processes': len(rows), 'remaining': cleanup['remaining'],
                 'trace': frames.name}
        if bare:
            route['sdkUndiscoverable'] = undiscovered
        return route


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
    return (cleanup.get('complete') is True and cleanup.get('remaining') == [] and
            any(row.get('image') and same_file(row['image'], entry) for row in cleanup.get('observed', [])))


def marker_file(directory):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / (directory.name + '-marker.cs')).write_text(f'public class {MARKER} {{ }}\n', encoding='utf-8')


async def _paired_sides(observe, host, reference):
    candidate, stock, original = await observe('candidate', host, None)
    try:
        wheel, _, _ = await observe('reference', reference, stock)
    except Exception as secondary:
        if original is not None:
            raise original from secondary
        raise
    if original is not None:
        raise original
    return {'candidate': candidate, 'reference': wheel}


async def install_client(root, output, platform, host, sdk, side, entry, stock):
    """Run the published setup commands, verify reuse and import the real client entry."""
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
    if platform == 'macos-x64':
        adjacent = stock.with_name('libdbgshim.dylib')
        save(output / f'{side}-stock-layout.json', {
            'adapterSha256': adapter_hash, 'adjacentName': adjacent.name,
            'adjacentSha256': sha256(adjacent) if adjacent.is_file() else None,
        })
    cached = work / 'home/.netcoredbg-mcp/dbgshim' / VERSION / shim_name
    require(cached.read_bytes() == shim.read_bytes(), f'{side} did not cache the controlled runtime shim')
    cached_write = cached.stat().st_mtime_ns
    again = await run(entry, [*prefix, 'setup'], cwd=work, env=setup_env)
    save(output / f'{side}-reuse.json', again)
    require(again['code'] == 0 and json.loads(again['stdout']) == json.loads(first['stdout']) and
            cached.read_bytes() == shim.read_bytes() and cached.stat().st_mtime_ns == cached_write and sha256(stock) == adapter_hash,
            f'{side} did not preserve the installed debugger, cached shim and emitted config on reuse')
    return {'setup': first['argv'], 'emitted': config, 'reusedConfig': json.loads(again['stdout']),
            'adapter': str(stock), 'adapterSha256': adapter_hash, 'cachedShimSha256': sha256(cached),
            'clientStore': str(work / 'client.json'),
            'provisioning': 'clean pinned download' if native else 'explicit existing stock adapter'}


async def capture(root: Path, output: Path, platform: str, host: Path, reference: Path, wheel: Path, project: Path, sdk: Path) -> dict:
    admit(platform)
    require(not any(root.iterdir()) and not any(output.iterdir()), 'fresh positive workspace required')
    async def observe(side, entry, stock):
        native = side == 'candidate'
        candidate_launch_failure = None
        installation = await install_client(root, output, platform, host, sdk, side, entry, stock)
        stock = Path(installation['adapter'])
        work = root / side
        env = private_env(work, platform, sdk, entry, native)
        prefix = ['--legacy-compat'] if native else []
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
        # An empty PATH and no runtime shortcut. The emitted command stays exactly as installed;
        # only the client that launches it is SDK-blind. This is not evidence that no machine-wide
        # runtime exists, and it does not stand for NCD-049.
        bare_env = env
        if native:
            bare_env = bare_environment(work, platform)
            bare_path = Path(bare_env['PATH'])
            require(bare_path.is_dir() and bare_path.is_relative_to(work),
                    f'bare environment PATH is not this work area: {bare_env["PATH"]}')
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
            route_env = bare_env if native and name == 'cwd' else env
            try:
                route_rows[name] = await exchange(f'{side}-{name}', entry, settings, cwd,
                                                   {**route_env, **additions, 'LOG_FILE': str(log), 'LOG_LEVEL': level},
                                                   offered, expected, local_project, output, native=native,
                                                   launches=((False, 'from-tool'), (True, 'from-profile')) if name == 'emitted' else (),
                                                   bare=bare_path if native and name == 'cwd' else None,
                                                   expected_adapter=installed_intel_companion(platform, host)
                                                   if native and name == 'emitted' else None)
            except Exception as failure:
                if native and name == 'emitted' and failed_peer_drained(output / 'candidate-emitted-sdk.jsonl', host):
                    # A version query of the installed stock binary separates loader failure from DAP failure.
                    try:
                        version = await run(stock, ['--version'], cwd=work, env=env, timeout=10)
                    except (OSError, TimeoutError) as diagnostic:
                        version = {'error': type(diagnostic).__name__, 'message': str(diagnostic)}
                    save(output / 'failed-launch-adapter-version.json', version)
                    # Observe the reference once too if the original SDK process family is gone.
                    # It gets a separate root/registration; a passing reference never waives this failure.
                    candidate_launch_failure = failure
                    break
                raise
            content = log.read_bytes()
            require(content.startswith(prefix_bytes), f'{side}-{name}: the existing log was overwritten')
            appended = content[len(prefix_bytes):].decode('utf-8')
            require((' - INFO - ' in appended) == (level == 'INFO'), f'{side}-{name}: log level or destination mismatch')
            route_rows[name]['diagnostics'] = {'file': log.name, 'level': level, 'appendedBytes': len(content) - len(prefix_bytes)}
        return {**installation, 'routes': route_rows, 'clientCwd': str(cwd)}, stock, candidate_launch_failure

    facts = await _paired_sides(observe, host, reference)
    return {'ownedCleanup': True, 'observed': f'{platform}: both installed entries produced usable SDK configurations, '
            'resolved five distinct project-root cases, and started and stopped a real prebuilt and pre-build/profile target.',
            'request': {'client': 'mcp', 'clientVersion': importlib.metadata.version('mcp'), 'project': str(project),
                        'wheelSha256': sha256(wheel), 'nativeSha256': sha256(host)}, 'reference': facts['reference'], 'actual': facts['candidate']}
