"""Offline checks of the journey observer: owned identities, sampling and startup timelines."""
from __future__ import annotations

import asyncio
import ctypes
import errno
import json
import os
import re

import psutil
import pytest

from tests import native_install_journey as journey


class Fake:
    """One synthetic process identity, with no operating system behind it."""

    def __init__(self, pid, birth, image=None, command=(), alive=True, zombie=False):
        self.pid, self.birth, self.image = pid, birth, image
        self.command, self.alive, self.zombie = list(command), alive, zombie
        self.images, self.commands, self.births = 0, 0, 0

    def create_time(self):
        self.births += 1
        return self.birth

    def is_running(self):
        return self.alive

    def status(self):
        if self.zombie:
            raise psutil.ZombieProcess(self.pid)
        return psutil.STATUS_RUNNING

    def exe(self):
        self.images += 1
        if self.image is None:
            raise psutil.AccessDenied(self.pid)
        return self.image

    def cmdline(self):
        self.commands += 1
        return list(self.command)


class Tree:
    """A fake parent tree and a fake libproc entry point that answers for one parent."""

    def __init__(self, *roots):
        self.parents, self.children = {}, {}
        self.processes, self.calls = {}, {}
        self.now, self.wall, self.cpu = 0.0, 0.0, 0.0
        for parent, child in roots:
            self.born(parent, child)

    def born(self, parent, child):
        self.children.setdefault(parent, []).append(child.pid)
        self.processes.setdefault(child.pid, child)
        self.parents[child.pid] = parent

    def died(self, pid):
        self.processes[pid].alive = False

    def owner(self, pid):
        return []

    def lineage(self):
        """The injected contract: every descendant pid of one parent, already walked."""
        def descendants(pid):
            found, frontier = [], list(self.children.get(pid, []))
            while frontier:
                current = frontier.pop(0)
                if current in found:
                    continue
                found.append(current)
                frontier.extend(self.children.get(current, []))
            return found

        return descendants

    def listing(self):
        """proc_listchildpids: pids written into a byte-sized buffer, or a negative error."""
        def call(parent, buffer, size):
            pids = self.children.get(parent)
            if not pids:
                return 0
            self.calls[parent] = self.calls.get(parent, 0) + 1
            capacity = size // 4
            written = pids[:capacity]
            for index, pid in enumerate(written):
                buffer[index] = pid
            return len(written)

        return call

    def tick(self, seconds=0.1):
        """Advance the sighting clock, as wall time passes between two samples."""
        self.now += seconds

    def clock(self):
        """A monotonic clock that advances on every reading, as a real one does."""
        self.wall += 0.1
        return self.wall

    def cpu_clock(self):
        self.cpu += 0.05
        return self.cpu

    def family(self, **extra):
        options = dict(owner=0, lineage=self.lineage(), process=self.processes.__getitem__,
                       now=lambda: self.now, clock=self.clock, cpu_clock=self.cpu_clock)
        options.update(extra)
        return journey.Family(**options)


def fixture(tmp_path):
    program = tmp_path / 'NativePauseApp.dll'
    program.write_text('', encoding='utf-8')
    return program


def test_darwin_listing_counts_pids_and_takes_a_byte_size():
    tree = Tree((0, Fake(11, 100)), (0, Fake(12, 100)))
    direct = journey.darwin_lineage(tree.listing())
    assert direct(0) == [11, 12]
    assert tree.calls[0] == 1


def test_darwin_grows_the_buffer_when_it_is_too_small():
    children = [Fake(100 + index, 100) for index in range(20)]
    tree = Tree(*((0, child) for child in children))
    assert journey.darwin_lineage(tree.listing())(0) == [child.pid for child in children]


def test_darwin_distinguishes_a_true_zero_from_a_failed_syscall():
    """libproc returns 0 with errno set for a failed call; that is not an empty parent."""
    # A plain zero with no error is a legitimate empty parent.
    assert journey.darwin_lineage(lambda *_args: 0)(4242) == []
    for failure in (errno.ESRCH, errno.EPERM):
        def failing(*_args, code=failure):
            ctypes.set_errno(code)
            return 0

        with pytest.raises(journey.LineageIncompleteError) as raised:
            journey.darwin_lineage(failing)(4242)
        assert raised.value.reason in ('gone', f'errno {failure}')
    with pytest.raises(journey.LineageIncompleteError, match='error'):
        journey.darwin_lineage(lambda *_args: -1)(4242)


def test_darwin_never_reports_a_truncated_walk_as_complete():
    children = [Fake(100 + index, 100) for index in range(journey.MAXIMUM_OWNED + 8)]
    tree = Tree(*((0, child) for child in children))
    with pytest.raises(journey.LineageIncompleteError) as raised:
        journey.darwin_lineage(tree.listing())(0)
    assert raised.value.reason == 'truncated'
    assert len(raised.value.pids) <= journey.MAXIMUM_OWNED


def test_a_new_child_is_owned_with_its_image_and_the_target_exact_path(tmp_path):
    program = fixture(tmp_path)
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(10, 90, image='/usr/bin/apphost'))
    family.sample(program)
    tree.born(10, Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program), '--interpreter=vscode']))
    family.sample(program)
    assert family.identities() == {10: 90, 11: 100}
    assert family.seen[(11, 100)]['target'] is True
    assert family.seen[(10, 90)]['target'] is False


def test_a_relative_argument_never_matches_the_target(tmp_path):
    program = fixture(tmp_path)
    child = Fake(11, 100, image='/usr/bin/netcoredbg', command=['NativePauseApp.dll'])
    tree = Tree()
    family = tree.family()
    tree.born(0, child)
    family.sample(program)
    assert child.commands == 1 and child.images == 1
    assert family.seen[(11, 100)]['target'] is False


def test_a_preexisting_child_is_not_probed_or_adopted():
    child = Fake(21, 100, image='/previous/helper')
    with pytest.raises(ValueError, match='empty child tree'):
        Tree((0, child)).family()
    assert (child.births, child.images, child.commands) == (0, 0, 0)


def test_a_clean_empty_tree_owns_nothing():
    tree = Tree()
    family = tree.family()
    family.sample()
    assert family.seen == {} and family.seen is not None
    assert family.identities() == {}


def test_an_unknown_owner_has_no_identities():
    family = journey.Family(owner=0, lineage=lambda pid: [], process=lambda pid: Fake(pid, 0))
    family.sample()
    assert family.identities() == {}


def test_an_image_is_read_once_and_argv_is_never_polled_after_a_match(tmp_path):
    program = fixture(tmp_path)
    child = Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program)])
    tree = Tree()
    family = tree.family()
    tree.born(0, child)
    for _ in range(20):
        family.sample(program)
    assert (child.images, child.commands) == (1, 1)


def test_a_process_observed_before_exec_is_recognised_once_it_execs(tmp_path):
    program = fixture(tmp_path)
    child = Fake(11, 100)  # spawned but not yet exec'd: no readable image
    tree = Tree()
    family = tree.family()
    tree.born(0, child)
    family.sample(program)
    assert family.seen[(11, 100)]['image'] is None
    child.image, child.command = '/usr/bin/netcoredbg', [str(program)]
    family.sample(program)
    row = family.seen[(11, 100)]
    assert (row['image'], row['target'], row['pid'], row['birth']) == ('/usr/bin/netcoredbg', True, 11, 100)


def test_a_process_whose_path_is_supplied_later_is_classified_then(tmp_path):
    program = fixture(tmp_path)
    child = Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program)])
    tree = Tree()
    family = tree.family()
    tree.born(0, child)
    family.sample()
    assert family.seen[(11, 100)]['target'] is False
    family.sample(program)
    assert family.seen[(11, 100)]['target'] is True


def test_an_unreadable_identity_stops_being_probed():
    child = Fake(11, 100)
    tree = Tree()
    family = tree.family()
    tree.born(0, child)
    for _ in range(journey.UNCLASSIFIED + 5):
        family.sample()
    assert child.images == journey.UNCLASSIFIED
    assert family.identities() == {11: 100}


def test_a_zombie_is_not_owned():
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(11, 100, image='/usr/bin/netcoredbg', zombie=True))
    family.sample()
    assert family.identities() == {}


def test_cleanup_keeps_the_exact_adapter_previously_seen_alive(tmp_path):
    program = fixture(tmp_path)
    image = str(tmp_path / 'netcoredbg')
    tree = Tree()
    family = tree.family()
    adapter = Fake(11, 100, image=image)
    tree.born(0, adapter)
    family.sample(program)
    assert family.current_adapters(image) == [(11, 100)]

    adapter.image = ""
    family.sample()
    adapter.zombie = True
    cleanup = asyncio.run(family.closed())
    assert cleanup['complete'] is True
    assert cleanup['remaining'] == []
    assert [(row['pid'], row['birth'], row['image']) for row in cleanup['observed']] == [(11, 100, image)]
    assert family.current_adapters(image) == [(11, 100)]


@pytest.mark.parametrize(('code', 'expected'), [(errno.ENOENT, False), (errno.EPERM, None)])
def test_missing_rosetta_sysctl_means_native_but_permission_failure_is_unknown(monkeypatch, code, expected):
    class Query:
        def sysctlbyname(self, *_):
            ctypes.set_errno(code)
            return -1

    monkeypatch.setattr(ctypes, 'CDLL', lambda _, *, use_errno: Query() if use_errno else None)
    assert journey.running_translated() is expected


def test_intel_macos_is_false_on_this_platform():
    # Runs only on the reviewer's machine: an unproven translation state is never Intel.
    assert journey.intel_mac(system='darwin', machine='x86_64', translated=None) is False


def test_intel_requires_a_proven_native_translation_state():
    assert journey.intel_mac(system='darwin', machine='x86_64', translated=False) is True
    assert journey.intel_mac(system='darwin', machine='x86_64', translated=True) is False
    assert journey.intel_mac(system='darwin', machine='x86_64', translated=None) is False
    assert journey.intel_mac(system='darwin', machine='arm64', translated=False) is False
    assert journey.intel_mac(system='linux', machine='x86_64', translated=False) is False


def test_an_incomplete_enumeration_is_not_clean(tmp_path):
    program = fixture(tmp_path)
    tree = Tree()
    tree.born(0, Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program)]))
    samples = iter(([], [11], None))

    def lineage(pid):
        seen = next(samples)
        if seen is None:
            raise journey.LineageIncompleteError('errno 1')
        return seen

    family = journey.Family(owner=0, lineage=lineage, process=tree.processes.__getitem__,
                            now=lambda: tree.now, clock=tree.clock, cpu_clock=tree.cpu_clock)
    outcomes = [family.sample(program) for _ in range(2)]
    assert outcomes == [True, False]
    cleanup_declared = family.cost['complete']
    assert cleanup_declared is False


def test_darwin_sampling_never_builds_a_parent_map(monkeypatch, tmp_path):
    """The interference being removed: psutil's tree walk rebuilds the parent map per query."""
    def forbidden(*_args, **_kwargs):
        raise AssertionError('a process-table query was issued while sampling')

    monkeypatch.setattr(psutil.Process, 'children', forbidden)
    monkeypatch.setattr(psutil, 'pids', forbidden)
    monkeypatch.setattr(psutil, '_ppid_map', forbidden)

    program = fixture(tmp_path)
    tree = Tree()
    family = journey.Family(owner=0, lineage=journey.darwin_lineage(tree.listing()),
                            process=tree.processes.__getitem__, now=lambda: tree.now,
                            clock=tree.clock, cpu_clock=tree.cpu_clock)
    child = Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program)])
    tree.born(0, child)
    family.sample(program)
    family.sample(program)
    # One parent-filtered listing per sample: the empty baseline is answered without one.
    assert tree.calls[0] == 2
    assert family.seen[(11, 100)]['target'] is True


def test_the_owner_is_asked_once_and_children_are_walked_bounded():
    asked = []

    def lineage(pid):
        asked.append(pid)
        return []

    journey.Family(owner=0, lineage=lineage, process=lambda pid: Fake(pid, 0))
    assert asked == [0]


def test_a_start_window_reports_cost_and_relative_first_births(tmp_path):
    program = fixture(tmp_path)
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(10, 90, image='/usr/bin/apphost'))
    family.sample()  # before the request: the pre-existing apphost
    family.begin()
    family.sample(program)
    tree.born(10, Fake(11, 500, image='/usr/bin/netcoredbg'))
    tree.tick(0.25)
    family.sample(program)
    tree.born(11, Fake(12, 600, image='/usr/bin/dotnet', command=[str(program)]))
    tree.tick(0.5)
    family.sample(program)
    asked = family.asked
    window = family.timeline(asked + 1.75, 1_700_000_000.25, 1_700_000_002.0,
                             launch='from-tool', succeeded=True)
    assert window['samples'] == 3
    assert window['sampleSeconds'] == pytest.approx(0.3)
    assert window['sampleCpuSeconds'] == pytest.approx(0.15)
    assert window['seconds'] == pytest.approx(1.75)
    assert (window['requestEpoch'], window['replyEpoch']) == (1_700_000_000.25, 1_700_000_002.0)
    assert window['launch'] == 'from-tool' and window['succeeded'] is True
    assert window['adapterSeenMs'] == pytest.approx(250.0)
    assert window['targetSeenMs'] == pytest.approx(750.0)
    assert window['adapterBirth'] == {'reported': 500, 'afterRequestMs': None}
    assert window['targetBirth'] == {'reported': 600, 'afterRequestMs': None}


def test_a_failed_start_still_reports_a_timeline(tmp_path):
    program = fixture(tmp_path)
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(10, 90, image='/usr/bin/apphost'))
    family.begin()
    family.sample(program)
    window = family.timeline(2.5, 1_700_000_000.0, 1_700_000_002.5, launch='from-profile', succeeded=False)
    assert window['succeeded'] is False and window['samples'] == 1
    assert (window['adapterSeenMs'], window['targetSeenMs']) == (None, None)
    assert (window['adapterBirth'], window['targetBirth']) == (None, None)


def test_an_epoch_birth_is_placed_relative_to_the_request():
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(11, 1_700_000_000.5, image='/usr/bin/netcoredbg'))
    family.begin()
    family.sample()
    window = family.timeline(family.asked + 1.0, 1_700_000_000.0, 1_700_000_001.0,
                             launch='from-tool', succeeded=True)
    assert window['adapterBirth'] == {'reported': 1_700_000_000.5, 'afterRequestMs': 500.0}


def test_a_window_excludes_identities_owned_before_the_request():
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(10, 90, image='/usr/bin/netcoredbg'))
    family.sample()
    family.sample()
    family.begin()
    window = family.timeline(1.0, 1_700_000_000.0, 1_700_000_001.0, launch='from-tool', succeeded=True)
    assert window['adapterSeenMs'] is None


class Initialized:
    """The one field of the SDK's initialize result this observation keeps."""

    def __init__(self):
        self.protocolVersion = '2025-11-25'


def test_an_undiscoverable_client_is_asserted_and_described(tmp_path):
    empty = tmp_path / 'empty-path'
    empty.mkdir()
    found = {'results': [{'file': str(tmp_path / 'p-marker.cs')}], 'count': 1}
    result = journey.undiscoverable('cwd', {'PATH': str(empty)}, empty, Initialized(), found)
    assert result == {'kind': 'sdk-undiscoverable', 'path': str(empty), 'defined': [],
                      'launchers': {'python': None, 'python3': None, 'py': None, 'uv': None, 'dotnet': None},
                      'initialized': '2025-11-25', 'markerFile': str(tmp_path / 'p-marker.cs'),
                      'markerCount': 1}


def test_a_launcher_on_the_private_path_breaks_the_claim(tmp_path):
    empty = tmp_path / 'empty-path'
    empty.mkdir()
    launcher = empty / ('dotnet.exe' if os.name == 'nt' else 'dotnet')
    launcher.write_text('', encoding='utf-8')
    if os.name != 'nt':
        launcher.chmod(0o700)
    found = {'results': [{'file': 'x'}], 'count': 1}
    with pytest.raises(ValueError, match='resolved a launcher'):
        journey.undiscoverable('cwd', {'PATH': str(empty)}, empty, Initialized(), found)


def test_a_runtime_shortcut_breaks_the_claim(tmp_path):
    empty = tmp_path / 'empty-path'
    empty.mkdir()
    found = {'results': [{'file': 'x'}], 'count': 1}
    with pytest.raises(ValueError, match='runtime shortcut'):
        journey.undiscoverable('cwd', {'PATH': str(empty), 'DOTNET_ROOT': '/opt/sdk'},
                               empty, Initialized(), found)


def test_a_borrowed_path_breaks_the_claim(tmp_path):
    empty = tmp_path / 'empty-path'
    empty.mkdir()
    found = {'results': [{'file': 'x'}], 'count': 1}
    borrowed = (empty, tmp_path)
    with pytest.raises(ValueError, match='private empty directory'):
        journey.undiscoverable('cwd', {'PATH': os.pathsep.join(map(str, borrowed))},
                               empty, Initialized(), found)


def test_the_recorded_window_carries_the_reply_failure_and_receipt(tmp_path):
    tree = Tree()
    family = tree.family()
    family.begin()
    tree.born(0, Fake(11, 500, image='/usr/bin/netcoredbg'))
    family.sample()
    receipt = journey.entry_receipt(tmp_path)
    receipt['asked'] = 1_700_000_000.0
    fields = journey.start_window(family, receipt, 'from-tool', None, {'success': True},
                                  1_700_000_000.0, family.asked + 2.0, 1_700_000_002.0)
    assert fields['kind'] == 'startup-window' and fields['succeeded'] is True
    assert fields['launch'] == 'from-tool' and fields['samples'] == 1
    assert fields['entry'] == {'state': 'absent', 'token': receipt['token']}


def test_a_failed_window_reports_no_success_and_no_entry_without_a_receipt():
    tree = Tree()
    family = tree.family()
    family.begin()
    fields = journey.start_window(family, None, 'from-profile', RuntimeError('refused'), {},
                                  1_700_000_000.0, family.asked + 3.0, 1_700_000_003.0)
    assert fields['succeeded'] is False and 'entry' not in fields
    assert fields['samples'] == 0 and fields['seconds'] == pytest.approx(3.0)


def test_a_present_receipt_names_the_owned_entry_process(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    receipt['token'], receipt['asked'] = 'abc123', 1_000.0
    (tmp_path / '.ncd-entry-abc123.json').write_text(
        '{"token": "abc123", "pid": 12, "utcUnixMs": 1000123, "writerStartUnixTicks": 6000000000}', encoding='utf-8')
    tree = Tree()
    family = tree.family()
    program = fixture(tmp_path)
    tree.born(0, Fake(12, 600, image='/usr/bin/dotnet', command=[str(program)]))
    family.sample()
    assert journey.entry_observed(receipt, family)['pidRelation'] == 'unconfirmed'
    family.sample(program)
    assert journey.entry_observed(receipt, family) == {
        'state': 'created', 'token': 'abc123', 'pid': 12, 'birth': 600,
        'pidRelation': 'owned', 'writerStartUnixTicks': 6_000_000_000, 'entryMsAfterRequest': pytest.approx(123.0)}


def test_an_absent_receipt_is_not_invented(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    assert journey.entry_observed(receipt, journey.Family(owner=0, lineage=lambda pid: [],
                                                          process=lambda pid: Fake(pid, 0))) == {
        'state': 'absent', 'token': receipt['token']}


def test_a_receipt_for_an_unobserved_pid_is_unconfirmed(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    receipt['token'], receipt['asked'] = 'abc123', 1_000.0
    (tmp_path / '.ncd-entry-abc123.json').write_text(
        '{"token": "abc123", "pid": 77, "utcUnixMs": 1000500}', encoding='utf-8')
    family = journey.Family(owner=0, lineage=lambda pid: [], process=lambda pid: Fake(pid, 0))
    observed = journey.entry_observed(receipt, family)
    assert observed['state'] == 'created' and observed['pidRelation'] == 'unconfirmed'
    assert observed['birth'] is None


@pytest.mark.parametrize('after', ['reuse', 'unreadable', 'exited'])
def test_mid_probe_lifetime_change_never_attributes_replacement_arguments(tmp_path, after):
    program = fixture(tmp_path)
    tree = Tree()

    class First(Fake):
        def cmdline(self):
            if after == 'exited':
                del tree.processes[self.pid]
            else:
                tree.processes[self.pid] = Fake(self.pid, 900 if after == 'reuse' else None)
            return [str(program)]

    def process(pid):
        if pid not in tree.processes:
            raise psutil.NoSuchProcess(pid)
        return tree.processes[pid]

    family = tree.family(process=process)
    tree.born(0, First(11, 100, image='/usr/bin/dotnet'))
    complete = family.sample(program)
    assert not family.entry_identity(11, 100)
    assert not family.current_targets()
    assert all(not row['image'] for row in family.seen.values())
    if after != 'exited':
        assert not complete


@pytest.mark.parametrize('native_refused,wheel_refused', [(True, True), (True, False), (False, True)])
def test_original_launch_failure_survives_the_reference_observation(native_refused, wheel_refused):
    native_error, wheel_error = ValueError('native launch refused'), RuntimeError('wheel launch refused')
    sides = []

    async def observe(side, entry, stock):
        sides.append(side)
        if side == 'candidate':
            return {}, 'stock', native_error if native_refused else None
        assert stock == 'stock'
        if wheel_refused:
            raise wheel_error
        return {}, stock, None

    with pytest.raises((ValueError, RuntimeError)) as failure:
        asyncio.run(journey._paired_sides(observe, 'native', 'wheel'))
    assert sides == ['candidate', 'reference']
    assert failure.value is (native_error if native_refused else wheel_error)
    assert failure.value.__cause__ is (wheel_error if native_refused and wheel_refused else None)


def test_each_sighting_rechecks_the_cheap_identity_but_not_the_image(tmp_path):
    program = fixture(tmp_path)
    child = Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program)])
    tree = Tree()
    family = tree.family()
    tree.born(0, child)
    for _ in range(5):
        family.sample(program)
    # One initial birth per sighting, one fresh bookend for the single image/argv probe.
    assert child.births == 6
    assert child.images == 1


def test_cleanup_does_not_report_a_reused_pid_as_the_old_lifetime():
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(11, 100, image='/usr/bin/netcoredbg'))
    family.sample()
    tree.processes[11] = Fake(11, 900, image='/usr/bin/netcoredbg')  # new lifetime, same number
    tree.children[0].clear()  # The new lifetime belongs to a different parent.
    closed = asyncio.run(family.closed())
    assert closed['remaining'] == []  # the 100 lifetime is gone
    assert closed['complete'] is True


def test_unavailable_final_census_cannot_confirm_cleanup():
    final = False

    def lineage(_):
        if final:
            raise journey.LineageIncompleteError('final census unavailable')
        return []

    family = Tree().family(lineage=lineage)
    family.sample()
    final = True
    closed = asyncio.run(family.closed())
    assert closed['remaining'] == [] and not closed['complete']


def test_shutdown_monitor_retains_a_lifetime_that_exits_before_final_census():
    async def observe():
        tree = Tree()
        seen = asyncio.Event()
        descendants = tree.lineage()

        def lineage(pid):
            children = descendants(pid)
            if 11 in children:
                seen.set()
            return children

        family = tree.family(lineage=lineage)
        async with family.monitor_shutdown():
            tree.born(0, Fake(11, 100, image='/usr/bin/fixture'))
            await asyncio.wait_for(seen.wait(), .5)
            tree.died(11)
            tree.children[0].clear()
        result = await family.closed()
        assert result['complete'] and result['remaining'] == []
        assert [(row['pid'], row['birth']) for row in result['observed']] == [(11, 100)]

    asyncio.run(observe())


def test_missing_birth_during_final_read_is_not_a_proven_reuse_or_exit():
    tree = Tree()
    family = tree.family()
    child = Fake(11, 100, image='/usr/bin/netcoredbg')
    tree.born(0, child)
    family.sample()
    child.birth = None
    closed = asyncio.run(family.closed())
    assert closed['remaining'] == [] and not closed['complete']


def test_receipt_in_the_birth_millisecond_retains_the_real_fractional_lifetime(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    tree = Tree()
    family = tree.family()
    program = fixture(tmp_path)
    birth = 1_700_000_000.123456
    tree.born(0, Fake(12, birth, image='/usr/bin/dotnet', command=[str(program)]))
    family.sample(program)
    path = tmp_path / f".ncd-entry-{receipt['token']}.json"
    path.write_text(json.dumps({'token': receipt['token'], 'pid': 12, 'utcUnixMs': 1_700_000_000_123,
                                'writerStartUnixTicks': 17_000_000_001_234_560}), encoding='utf-8')
    facts = journey.entry_observed(receipt, family)
    assert facts['pidRelation'] == 'owned' and facts['birth'] == birth


def test_new_unobserved_writer_cannot_borrow_an_old_observed_target(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    tree = Tree()
    family = tree.family()
    program = fixture(tmp_path)
    tree.born(0, Fake(12, 1_700_000_000.125, image='/usr/bin/dotnet', command=[str(program)]))
    family.sample(program)
    path = tmp_path / f".ncd-entry-{receipt['token']}.json"
    for writer in (None, 17_000_000_012_500_000):
        path.write_text(json.dumps({'token': receipt['token'], 'pid': 12, 'utcUnixMs': 1_700_000_005_000,
                                    'writerStartUnixTicks': writer}), encoding='utf-8')
        facts = journey.entry_observed(receipt, family)
        assert facts['pidRelation'] == 'unconfirmed' and facts['birth'] is None


def test_unreadable_birth_never_turns_an_empty_cleanup_list_into_confirmed_exit():
    class Unidentified(Fake):
        def create_time(self):
            raise psutil.AccessDenied(self.pid)

    tree = Tree()
    family = tree.family()
    tree.born(0, Unidentified(11, 0))
    assert not family.sample()
    closed = asyncio.run(family.closed())
    assert not closed['complete'] and not closed['windowComplete']
    assert closed['unidentifiedPids'] == [11]
    tree.processes[11].alive = False
    assert asyncio.run(family.closed())['complete']


def test_receipt_cannot_be_written_by_a_later_reuse_of_the_pid(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    (tmp_path / f".ncd-entry-{receipt['token']}.json").write_text(json.dumps({
        'token': receipt['token'], 'pid': 12, 'utcUnixMs': 1_700_000_000_000}), encoding='utf-8')
    tree = Tree()
    family = tree.family()
    program = fixture(tmp_path)
    tree.born(0, Fake(12, 1_700_000_001.25, image='/usr/bin/dotnet', command=[str(program)]))
    family.sample(program)
    assert journey.entry_observed(receipt, family)['pidRelation'] == 'unconfirmed'


def test_an_unreadable_retained_identity_prevents_a_clean_claim():
    class Unreadable(Fake):
        def status(self):
            raise psutil.AccessDenied(self.pid)

    tree = Tree()
    family = tree.family()
    tree.born(0, Unreadable(11, 100, image='/usr/bin/netcoredbg'))
    family.sample()
    tree.processes[11] = Unreadable(11, 100)
    closed = asyncio.run(family.closed())
    assert closed['complete'] is False


def test_a_reused_pid_becomes_a_separate_identity(tmp_path):
    program = fixture(tmp_path)
    tree = Tree()
    family = tree.family()
    tree.born(0, Fake(11, 100, image='/usr/bin/netcoredbg', command=[str(program)]))
    family.sample(program)
    family.begin()
    tree.processes[11] = Fake(11, 900, image='/usr/bin/netcoredbg', command=[str(program)])
    family.sample(program)
    assert family.identities() == {11: 900}
    assert family.identities(current_only=True) == {11: 900}
    assert family.entry_identity(11, 100) is False
    assert family.entry_identity(11, 900) is True
    window = family.timeline(family.asked + 1.0, 1_700_000_000.0, 1_700_000_001.0,
                             launch='from-tool', succeeded=True)
    assert window['targetBirth'] == {'reported': 900, 'afterRequestMs': None}


def test_a_receipt_read_before_the_request_has_no_position(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    (tmp_path / f".ncd-entry-{receipt['token']}.json").write_text(
        json.dumps({'token': receipt['token'], 'pid': 12, 'utcUnixMs': 1000123}), encoding='utf-8')
    family = journey.Family(owner=0, lineage=lambda pid: [], process=lambda pid: Fake(pid, 0))
    assert journey.entry_observed(receipt, family)['entryMsAfterRequest'] is None


def test_a_receipt_for_another_token_is_not_attributed(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    (tmp_path / f".ncd-entry-{receipt['token']}.json").write_text(
        '{"token": "other", "pid": 12, "utcUnixMs": 1000123}', encoding='utf-8')
    family = journey.Family(owner=0, lineage=lambda pid: [], process=lambda pid: Fake(pid, 0))
    assert journey.entry_observed(receipt, family) == {'state': 'unconfirmed', 'token': receipt['token']}


def test_a_malformed_receipt_is_unconfirmed_rather_than_a_guess(tmp_path):
    receipt = journey.entry_receipt(tmp_path)
    (tmp_path / f".ncd-entry-{receipt['token']}.json").write_text('{"pid": "x"}', encoding='utf-8')
    family = journey.Family(owner=0, lineage=lambda pid: [], process=lambda pid: Fake(pid, 0))
    assert journey.entry_observed(receipt, family) == {'state': 'unconfirmed', 'token': receipt['token']}


def test_each_start_request_gets_a_distinct_receipt_name(tmp_path):
    first = journey.entry_receipt(tmp_path)
    second = journey.entry_receipt(tmp_path)
    assert first['token'] != second['token']
    assert all(re.fullmatch(r'[0-9a-f]{32}', item['token']) for item in (first, second))
