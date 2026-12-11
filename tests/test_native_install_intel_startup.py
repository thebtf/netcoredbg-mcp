"""Replay sanitized examples of the macOS spindump heavy text format."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests import native_install_intel_startup as startup
from tests.native_install_intel_startup import Peer, reduce_spindump

ADAPTER = Peer(410, 1796990000.1, 34783, '/private/fixture/adapter/netcoredbg', 501)
TARGET = Peer(411, 1796990000.2, 34784, '/private/dotnet/dotnet', 501)
CONFIGURING = '''  Thread 0x49    10 samples (1-10)
  10  netcoredbg::ManagedDebuggerHelpers::RunProcess() + 534 (netcoredbg + 894) [0x10000001]
    10  __psynch_cvwait + 8 (libsystem_kernel.dylib + 2107) [0x10000002]

  Thread 0x4a    10 samples (1-10)
  10  netcoredbg::ManagedDebuggerHelpers::StartupCallback() + 142 (netcoredbg + 534) [0x10000003]
    8   Cordb::DebugActiveProcessCommon(unsigned int) + 52 (libmscordbi.dylib + 293) [0x10000004]
'''
CONTINUE_WAIT = '''  Thread 0x4b    10 samples (1-10)
  10  Debugger::Startup() + 713 (libcoreclr.dylib + 7751) [0x10000005]
    10  PAL_NotifyRuntimeStarted + 12 (libcoreclr.dylib + 1307) [0x10000006]
      10  sem_wait + 8 (libsystem_kernel.dylib + 4596) [0x10000007]
       *10  ??? (kernel + 44) [0x10000008]
'''
PAST_STARTUP = '''  Thread 0x4b    10 samples (1-10)
  10  Debugger::StartupPhase2(Thread*) + 341 (libcoreclr.dylib + 4800) [0x10000008]
'''


def section(peer, frames):
    name = peer.image.rsplit('/', 1)[1]
    return (f'Process:          {name} [{peer.pid}] [unique pid {peer.unique}]\n'
            f'Path:             {peer.image}\nUID:              {peer.uid}\n'
            f'Num samples:      10 (1-10)\n\n{frames}\n')


def report(target_frames=CONTINUE_WAIT, adapter_frames=CONFIGURING):
    return (section(ADAPTER, adapter_frames) + section(TARGET, target_frames)).encode()


def test_original_pair_can_show_dbi_init_and_continue_wait_in_same_configuration_window():
    fact = reduce_spindump(report(), ADAPTER, TARGET)
    assert fact == {'status': 'observed', 'configurationPending': True,
                    'adapter': {'pid': 410, 'birth': 1796990000.1, 'uniqueId': 34783},
                    'target': {'pid': 411, 'birth': 1796990000.2, 'uniqueId': 34784},
                    'adapterDbiInit': True, 'targetContinueWait': True,
                    'targetPastStartupNotify': None}


def test_later_runtime_phase_is_positive_and_unseen_continue_wait_stays_unknown():
    fact = reduce_spindump(report(PAST_STARTUP), ADAPTER, TARGET)
    assert fact['targetPastStartupNotify'] is True
    assert fact['targetContinueWait'] is None


def test_semaphore_wait_on_another_thread_or_tree_branch_cannot_prove_coreclr_wait():
    for separate in ('  Thread 0x4c    10 samples (1-10)\n  ', '  '):
        target = CONTINUE_WAIT.replace('      10  sem_wait', f'{separate}10  sem_wait')
        fact = reduce_spindump(report(target), ADAPTER, TARGET)
        assert fact['adapterDbiInit'] is True
        assert fact['targetContinueWait'] is None


def test_stripped_or_incomplete_phase_lines_do_not_claim_absence():
    data = report(CONTINUE_WAIT.replace('sem_wait', '???'),
                  CONFIGURING.replace('Cordb::DebugActiveProcessCommon', '???'))
    fact = reduce_spindump(data, ADAPTER, TARGET)
    assert fact['status'] == 'phase-unobservable'
    assert fact['adapterDbiInit'] is None
    assert fact['targetContinueWait'] is None
    assert fact['targetPastStartupNotify'] is None


@pytest.mark.parametrize('bad', [
    report().replace(b'[unique pid 34784]', b'[unique pid 99384]'),
    report().replace(b'UID:              501', b'UID:              0', 1),
    report().replace(b'/private/dotnet/dotnet', b'/private/foreign/dotnet'),
    report() + b'Process: unrelated [412] [unique pid 34785]\n',
    report().replace(b' [unique pid 34784]', b''),
])
def test_replaced_foreign_or_unbound_process_discards_all_phase_facts(bad):
    assert reduce_spindump(bad, ADAPTER, TARGET) == {'status': 'unconfirmed-report-identity'}


def test_phase_data_outside_the_same_pending_window_is_not_credited():
    too_short = report().replace(b'  10  netcoredbg::ManagedDebuggerHelpers::RunProcess',
                                 b'  9   netcoredbg::ManagedDebuggerHelpers::RunProcess')
    expected = {'status': 'configuration-window-unconfirmed'}
    assert reduce_spindump(too_short, ADAPTER, TARGET) == expected
    shifted = report().replace(b'Num samples:      10 (1-10)', b'Num samples:      10 (2-11)', 1)
    assert reduce_spindump(shifted, ADAPTER, TARGET) == expected


def test_binary_and_cut_off_streams_have_no_phase_facts():
    for data in (report()[:-2], report() + b'\x00\n'):
        assert reduce_spindump(data, ADAPTER, TARGET) == {'status': 'unusable-report'}


@pytest.mark.parametrize(('returncode', 'replacement', 'status'), [
    (0, False, 'observed'),
    (0, True, 'unconfirmed-original-readback'),
    (1, False, 'sampler-refused-or-failed'),
])
def test_rejected_sampler_report_has_no_phase_facts(monkeypatch, returncode, replacement, status):
    adapter_lifetime, target_lifetime = (ADAPTER.pid, ADAPTER.birth), (TARGET.pid, TARGET.birth)
    family = SimpleNamespace(
        owner=100, lineage=lambda _: [ADAPTER.pid, TARGET.pid],
        current_adapters=lambda _: [adapter_lifetime], current_targets=lambda: [target_lifetime],
        sample=lambda _: True,
    )
    companion = SimpleNamespace(shim_uuid='PINNED-SHIM', adapter=Path(ADAPTER.image))
    images = SimpleNamespace(observe=lambda *_: {'loaded': {
        'libdbgshim.dylib': {'uuid': 'PINNED-SHIM', 'adjacentToAdapter': True},
        'libmscordbi.dylib': {'uuid': startup.DBI_UUID, 'frameworkPatch': startup.EXPECTED_CLR},
    }})
    runtime = SimpleNamespace(observe=lambda _: {'loadedCoreClr': {
        'uuid': startup.CLR_UUID, 'frameworkPatch': startup.EXPECTED_CLR,
    }})
    commands = []

    def peer(lifetime, *_args, **_kwargs):
        if lifetime == adapter_lifetime:
            return ADAPTER
        return TARGET._replace(unique=99384) if commands and replacement else TARGET

    def sampler(argv, **kwargs):
        commands.append((argv, kwargs))
        return SimpleNamespace(returncode=returncode, stdout=report())

    monkeypatch.setattr(startup, 'owned_peer', peer)
    monkeypatch.setattr(startup.subprocess, 'run', sampler)
    pending = SimpleNamespace(done=lambda: False)
    observed = asyncio.run(startup.observe_pending(
        family, pending, Path('/fixture/app.dll'), Path(TARGET.image), companion, images, runtime,
    ))
    assert observed['status'] == status
    assert len(commands) == 1
    argv, options = commands[0]
    assert argv[:6] == ['/usr/bin/sudo', '-n', '/usr/sbin/spindump', '410', '1', '100']
    assert argv[6:9] == ['-onlyTarget', '-proc', '411']
    assert argv[-5:] == ['-heavy', '-noFile', '-noBinary', '-timelimit', '3']
    assert options['timeout'] == 4 and options['stderr'] == startup.subprocess.DEVNULL
    if status != 'observed':
        assert observed == {'status': status}
