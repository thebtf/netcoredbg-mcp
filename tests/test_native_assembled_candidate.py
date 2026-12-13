from __future__ import annotations

import io
import json
import tarfile
import zipfile
from pathlib import Path

import pytest

from . import native_assembled_candidate as candidate
from .native_install_runner import PLATFORMS, sha256


def fixture(tmp_path, label, *, alias=False, link=False, executable=True):
    root = tmp_path / 'build'
    root.mkdir()
    installed = root / 'installed'
    installed.mkdir()
    windows = label == 'windows-x64'
    app = 'NetCoreDbg.Mcp.Stateless.exe' if windows else 'NetCoreDbg.Mcp.Stateless'
    names = [app, 'NetCoreDbg.Mcp.Stateless.dll', 'YamlDotNet.dll', PLATFORMS[label][3], 'app.deps.json']
    if windows:
        names.append('bridge/FlaUIBridge.exe')
    if label.startswith('linux-'):
        names.extend(('netcoredbg-mcp-linux-launch', 'netcoredbg-adapter-stdout'))
    if label == 'macos-x64':
        names.extend(('intel-net8-debugger-3.1.3-1062/netcoredbg', 'intel-net8-debugger-3.1.3-1062/libdbgshim.dylib'))
    for name in names:
        dest = installed / name
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(name.encode('ascii'))
        dest.chmod(0o755)
    package = root / ('candidate.zip' if windows else 'candidate.tar.gz')
    if windows:
        with zipfile.ZipFile(package, 'x') as data:
            for name in names:
                data.write(installed / name, name)
            if alias:
                data.writestr(app.upper(), 'substitute')
    else:
        with tarfile.open(package, 'x:gz') as data:
            for name in names:
                member = tarfile.TarInfo('./' + name)
                member.size = len(name)
                member.mode = 0o644 if name == app and not executable else 0o755
                data.addfile(member, io.BytesIO(name.encode('ascii')))
            if link:
                member = tarfile.TarInfo('extra')
                member.type = tarfile.SYMTYPE
                member.linkname = app
                data.addfile(member)
    upload = tmp_path / 'upload.zip'
    with zipfile.ZipFile(upload, 'x') as data:
        data.write(package, package.name)
    origin = candidate.Origin(label, 'a' * 40, 111, 2)
    binding = candidate.registration(origin, 211, 311, sha256(upload), package, installed)
    return origin, binding, upload


@pytest.mark.parametrize('label', PLATFORMS)
def test_consumer_installs_the_registered_bytes_and_detects_a_later_change(tmp_path, label):
    origin, record, archive = fixture(tmp_path, label)
    inputs = candidate.install_upload(tmp_path, archive, origin, record)
    host = Path(inputs['host'])
    assert sha256(host) == record['hostSha256']
    assert Path(inputs['server']).read_bytes() == b'NetCoreDbg.Mcp.Stateless.dll'
    assert Path(inputs['package']).name == record['packageFile']
    assert inputs['packageMembers'][PLATFORMS[label][3]] == sha256(host.parent / PLATFORMS[label][3])
    (host.parent / 'app.deps.json').write_bytes(b'other binding')
    with pytest.raises(ValueError, match='installed'):
        candidate.verify_install(inputs)


@pytest.mark.parametrize(('field', 'wrong'), [
    ('sourceSha', 'f' * 40), ('platform', 'linux-x64'), ('runId', 112), ('attempt', 1),
    ('packageFile', 'other.zip'), ('packageArchiveSha256', 'e' * 64), ('packageSha256', '0' * 64),
    ('hostSha256', '0' * 64), ('packageMembers', {}), ('payloadSha256', 'c' * 64),
])
def test_foreign_candidate_is_rejected_before_launch(tmp_path, field, wrong):
    origin, record, archive = fixture(tmp_path, 'windows-x64')
    with pytest.raises(ValueError):
        candidate.install_upload(tmp_path, archive, origin, {**record, field: wrong})


@pytest.mark.parametrize(('platform', 'options'), [
    ('windows-x64', {'alias': True}), ('linux-arm64', {'link': True}), ('macos-arm64', {'executable': False}),
])
def test_ambiguous_or_unusable_package_never_reaches_an_observer(tmp_path, platform, options):
    origin, record, archive = fixture(tmp_path, platform, **options)
    with pytest.raises(ValueError):
        candidate.install_upload(tmp_path, archive, origin, record)


@pytest.mark.parametrize('mismatch', ['head_branch', 'path', 'run_attempt', 'id', 'status', 'event', 'head_repository'])
def test_diagnostic_rejects_foreign_producers_before_downloading(mismatch, monkeypatch):
    job = candidate.Origin('windows-x64', 'a' * 40, 111, 2)
    run = {'id': 110, 'run_attempt': 3, 'head_sha': 'b' * 40, 'status': 'completed',
           'path': '.github/workflows/native-replacement.yml', 'event': 'workflow_dispatch',
           'head_branch': 'task/NCD-047', 'head_repository': {'full_name': candidate.REPOSITORY}}
    monkeypatch.setattr(candidate.subprocess, 'check_output', lambda _: json.dumps(run))
    target = candidate.producer_origin(job, '110/3', 'diagnostic')
    assert target == candidate.Origin('windows-x64', 'b' * 40, 110, 3)
    run[mismatch] = {'full_name': 'fork/other'} if mismatch == 'head_repository' else 'foreign'
    with pytest.raises(ValueError, match='producer'):
        candidate.producer_origin(job, '110/3', 'diagnostic')


@pytest.mark.parametrize('field,value', [
    ('mode', 'diagnostic'), ('scope', 'candidate-ui'), ('candidate_run', '42/1'), ('ui_batch', 'keyboard'),
    ('read_profile', 'primary'), ('install_platform', 'linux-x64'), ('card', 'NCD-006'),
    ('pointer_case', 'wpf-row-hit-policy'), ('snapshot_case', 'large'), ('provider_slice', 'grid-range-review'),
    ('GITHUB_RUN_ATTEMPT', '2'), ('GITHUB_WORKFLOW_SHA', 'e' * 40), ('GITHUB_REF', 'refs/heads/main'),
    ('GITHUB_EVENT_NAME', 'push'), ('CANDIDATE_SCOPE', 'candidate-install'), ('CANDIDATE_RUN', '123/1'),
])
def test_full_candidate_rejects_partial_or_reused_dispatch(tmp_path, field, value):
    event = tmp_path / 'event.json'
    inputs = dict(card='NCD-047', mode='qualification', scope='candidate-assembled',
                  install_platform='all', read_profile='both', ui_batch='all', candidate_run='',
                  pointer_case='scroll', snapshot_case='normal', provider_slice='all')
    env = dict(GITHUB_EVENT_NAME='workflow_dispatch', GITHUB_REPOSITORY='thebtf/netcoredbg-mcp',
               GITHUB_REF='refs/heads/task/NCD-047', GITHUB_RUN_ATTEMPT='1', GITHUB_RUN_ID='42',
               CANDIDATE_SCOPE=inputs['scope'], CANDIDATE_MODE=inputs['mode'], CANDIDATE_RUN='',
               GITHUB_SHA='a' * 40, GITHUB_WORKFLOW_SHA='a' * 40, GITHUB_EVENT_PATH=str(event))
    event.write_text(json.dumps({'inputs': inputs}))
    candidate.require_assembly_dispatch(env)
    if field in inputs:
        inputs[field] = value
        event.write_text(json.dumps({'inputs': inputs}))
    else:
        env[field] = value
    with pytest.raises(ValueError):
        candidate.require_assembly_dispatch(env)


def test_replay_cannot_become_qualification():
    job = candidate.Origin('linux-arm64', 'a' * 40, 111, 2)
    assert candidate.producer_origin(job, '', 'qualification') == job
    for value, mode in (('110/3', 'qualification'), ('110', 'diagnostic'), ('110/0', 'diagnostic')):
        with pytest.raises(ValueError):
            candidate.producer_origin(job, value, mode)


def test_job_log_and_action_upload_must_agree_on_the_exact_producer(tmp_path):
    origin, record, archive = fixture(tmp_path, 'windows-x64')
    job = {'id': 211, 'name': origin.producer, 'head_sha': origin.source, 'run_id': 111,
           'run_attempt': 2, 'status': 'completed', 'conclusion': 'success'}
    artifact = {'id': 311, 'name': origin.artifact, 'digest': 'sha256:' + sha256(archive),
                'expired': False, 'workflow_run': {'id': 111, 'head_sha': origin.source}}
    line = '2026-12-12T15:00:00Z ' + candidate.MARKER + json.dumps(record)
    assert candidate.match_registration(origin, job, artifact, line) == record
    for other, uploaded, log in (({**job, 'id': 212}, artifact, line),
                                 ({**job, 'run_attempt': 1}, artifact, line),
                                 (job, {**artifact, 'id': 312}, line),
                                 (job, {**artifact, 'expired': True}, line),
                                 (job, artifact, line + '\n' + line),
                                 (job, artifact, 'echo ' + line)):
        with pytest.raises(ValueError):
            candidate.match_registration(origin, other, uploaded, log)


def test_receiver_reads_binary_log_and_blob_without_exposing_credentials(tmp_path, monkeypatch):
    import urllib.request

    origin, record, archive = fixture(tmp_path, 'windows-x64')
    producer = dict(id=211, name=origin.producer, head_sha=origin.source, run_id=111,
                    run_attempt=2, status='completed', conclusion='success')
    artifact = dict(id=311, name=origin.artifact, digest='sha256:' + sha256(archive), expired=False,
                    workflow_run=dict(id=111, head_sha=origin.source), size_in_bytes=archive.stat().st_size)
    monkeypatch.setenv('GH_TOKEN', 'synthetic-per-job-value')
    monkeypatch.setattr(candidate, 'hosted_job', lambda *_: producer)
    monkeypatch.setattr(candidate.subprocess, 'check_output', lambda _: json.dumps({'artifacts': [artifact]}))
    log = b'\x1b[32mBuild succeeded\x1b[0m\r\n' + (candidate.MARKER + json.dumps(record)).encode() + b'\r\n'

    def redirect(request, timeout):
        redirected = urllib.request.HTTPRedirectHandler().redirect_request(
            request, None, 302, '', {}, 'https://downloads.example.org/expiry')
        assert 'Authorization' in request.unredirected_hdrs
        assert not redirected.has_header('Authorization')
        if request.full_url.endswith('/jobs/211/logs'):
            return io.BytesIO(log)
        assert request.full_url.endswith('/artifacts/311/zip')
        return archive.open('rb')

    monkeypatch.setattr(urllib.request, 'urlopen', redirect)
    receiver = tmp_path / 'receiver'
    receiver.mkdir()
    actual = candidate.download_registered(receiver, origin)
    assert Path(actual['host']).read_bytes() == b'NetCoreDbg.Mcp.Stateless.exe'
    assert actual['producerJobId'] == 211 and actual['packageArtifactId'] == 311
