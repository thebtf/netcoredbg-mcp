"""No Linux archive and no summary alone can stand in for Darwin process evidence."""
import json

import pytest

from . import native_macos_guest_root as guest
from .native_macos_guest_session import _launch_witness


@pytest.mark.parametrize('platform', ['macos-arm64', 'macos-x64'])
@pytest.mark.parametrize('change', [
    None, 'foreign', 'dropped', 'missing-control', 'missing-end', 'python', 'forced', 'child', 'missing-clr', 'reused',
    'other-server', 'target-after-peer', 'target-ends-after-peer', 'before-late', 'positive-before-late', 'after-early', 'positive-after-early', 'duplicate-control',
    'launch-before-peer', 'launch-under-target', 'launch-exited-proxy',
    'launch-live-proxy', 'launch-reparented-later', 'launch-attributed-later', 'launch-cycle', 'launch-too-deep',
])
def test_guest_audit_binds_every_native_lifetime_and_failed_attempt(tmp_path, platform, change):
    inputs = dict(platform=platform, sourceSha='a'*40, runId=1, attempt=1, jobId=2,
                  packageArtifactId=3, packageSha256='c'*64, hostSha256='b'*64)
    controls = dict(before='/private/tmp/ncd-mac.aaaaaaaaaa/python3', after='/private/tmp/ncd-mac.bbbbbbbbbb/python3',
                    positiveBefore='/usr/bin/true', positiveAfter='/usr/bin/true')
    header = dict(schema='mac-guest-executions-v1', binding=guest.reservation(inputs), controls=controls, dropped=0)
    rows = [dict(event='control', name=name, pid=50+i, path=controls[name],
                 errno=2 if controls[name].endswith('python3') else 0)
            for i, name in enumerate(('before', 'positiveBefore', 'after', 'positiveAfter'))]
    rows[2:2] = [dict(event='exec', pid=12, parent=1, path='/runtime/dotnet', errno=0),
                 dict(event='exec', pid=11, parent=1, path='/installed/host', sha256='b'*64, errno=0),
                 dict(event='module', pid=11, path='/installed/libcoreclr.dylib'),
                 dict(event='exec', pid=13, parent=11, path='/stock/netcoredbg', errno=0),
                 dict(event='exec', pid=14, parent=13, path='/runtime/dotnet', errno=0),
                 *(dict(event='exit', pid=pid, code=0, forced=False) for pid in (14, 13, 12, 11))]
    rows.append(dict(event='end', dropped=0))
    if change == 'foreign':
        header['binding']['jobId'] += 1
    elif change == 'dropped':
        rows[-1]['dropped'] = 1
    elif change == 'missing-control':
        rows.pop(0)
    elif change == 'missing-end':
        rows.pop()
    elif change == 'python':
        rows.insert(5, dict(event='exec', pid=17, parent=11, path='/other/python3', errno=2))
    elif change == 'forced':
        rows[7]['forced'] = True
    elif change == 'child':
        rows[6]['parent'] = 88
    elif change == 'missing-clr':
        rows[4]['path'] = '/somewhere/other.dylib'
    elif change == 'reused':
        rows.insert(9, dict(rows[6]))
    elif change == 'target-after-peer':
        rows[2], rows[3] = rows[3], rows[2]
    elif change == 'target-ends-after-peer':
        rows[9], rows[10] = rows[10], rows[9]
    elif change == 'before-late':
        rows.insert(-1, rows.pop(0))
    elif change == 'positive-before-late':
        rows.insert(4, rows.pop(1))
    elif change == 'after-early':
        rows.insert(2, rows.pop(-3))
    elif change == 'positive-after-early':
        rows.insert(4, rows.pop(-2))
    elif change == 'duplicate-control':
        rows.insert(1, dict(rows[0]))
    elif change == 'launch-before-peer':
        row = rows.pop(6)
        row['parent'] = 12
        rows.insert(3, row)
    elif change == 'launch-under-target':
        rows[6]['parent'] = 12
    elif change in ('launch-exited-proxy', 'launch-live-proxy'):
        rows[5]['parent'] = 15
        rows.insert(5, dict(event='exec', pid=15, parent=11, path='/installed/host', errno=0))
        rows.insert(7 if change == 'launch-exited-proxy' else 10,
                    dict(event='exit', pid=15, code=0, forced=False))
    elif change == 'launch-reparented-later':
        rows.insert(7, dict(rows[5], parent=12))
    elif change == 'launch-attributed-later':
        rows[5]['parent'] = 12
        rows.insert(7, dict(rows[5], parent=11))
    elif change == 'launch-cycle':
        rows.insert(6, dict(rows[5], parent=13))
    elif change == 'launch-too-deep':
        ancestors = range(100, 131)
        rows[6]['parent'] = ancestors[-1]
        rows[6:6] = [dict(rows[5], pid=pid, parent=13 if pid == ancestors[0] else pid - 1)
                     for pid in ancestors]
        rows[-4:-4] = [dict(event='exit', pid=pid, code=0, forced=False) for pid in reversed(ancestors)]
    record = tmp_path / 'events.jsonl'
    record.write_text('\n'.join([json.dumps(header), *(json.dumps(dict(row, sequence=n)) for n, row in enumerate(rows, 1))]))
    session = {'launchPid': 14, 'originalPid': 12, 'serverPid': 19 if change == 'other-server' else 11}
    if change in (None, 'launch-live-proxy', 'launch-reparented-later'):
        expected = [11, 12, 13, 14, 15] if change == 'launch-live-proxy' else [11, 12, 13, 14]
        assert guest.verify_audit(record, inputs, session, 11, controls)['naturalExits'] == expected
    else:
        with pytest.raises(ValueError):
            guest.verify_audit(record, inputs, session, 11, controls)


def test_independent_second_clock_rejects_another_birth_or_unknown_resolution():
    row = dict(pid=8, startedUnixMs=12000, birthResolutionMs=1000, adapterPid=7,
               adapterStartedUnixMs=11000, alive=True, adapterAlive=True, serverPid=6)
    assert _launch_witness(json.dumps(row), 8, 12345, True) == (6, 7, 11000)
    for birth, resolution in [(13000, 1000), (12345, 2000), (12345, 1)]:
        with pytest.raises(ValueError):
            _launch_witness(json.dumps(dict(row, birthResolutionMs=resolution)), 8, birth, True)
