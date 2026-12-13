import hashlib
from dataclasses import replace
from io import BytesIO
from zipfile import ZipFile

import pytest

from . import native_assembled_coordinator as join
from .native_assembled_candidate import Origin


def test_card_ownership_does_not_duplicate_the_full_behavior_catalog():
    origin = Origin('linux-x64', 'a' * 40, 91, 1)
    cases = [{'id': 'AC-047-1', 'observed': 'registered pair', 'status': 'PRODUCT_WORKS'},
             {'id': 'AC-047-2', 'observed': 'guest', 'status': 'PRODUCT_WORKS'}]
    header = join.platform_receipt(origin, origin.stamp(), 19, 'traces/assembled.json', cases)
    assert header['coverage'] == {'tools': [], 'prompts': [], 'resources': []}
    assert [row['id'] for row in header['cases']] == ['AC-047-1', 'AC-047-2']
    _, profiles = join.profiles.frozen_catalog(join.profiles.CATALOG)
    assert len(set.union(*profiles.values())) == 543


@pytest.mark.parametrize('role,member', [('install', 'candidate.json'), ('linux', 'candidate.json'),
                                         ('guest', 'ncd-051-host-inputs/candidate.json')])
def test_observer_must_own_the_installation_record(tmp_path, role, member):
    origin = Origin('linux-arm64' if role == 'linux' else 'windows-x64', 'a' * 40, 91, 1)
    observed = join.authenticate(origin, role, *upload(origin, role, 40))
    path = tmp_path / member
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"jobId": 140}')
    assert join.bound_receipt(root=tmp_path, upload=observed) == {'jobId': 140}
    path.write_text('{"jobId": 141}')
    with pytest.raises(ValueError, match='recorded observer'):
        join.bound_receipt(root=tmp_path, upload=observed)


def upload(origin, role, number):
    stream = BytesIO()
    with ZipFile(stream, 'w') as archive:
        archive.writestr('original/effect', b'guest observed')
        archive.writestr('candidate.json', '{"jobId": %d}' % (number + 100))
    body = stream.getvalue()
    name = join.observation_name(origin, role)
    stamp = dict(id=origin.run, head_sha=origin.source)
    job = dict(name=f'{join.JOBS[role]} / {origin.platform}', id=number + 100, run_id=origin.run,
               run_attempt=origin.attempt, head_sha=origin.source, status='completed', conclusion='success')
    item = dict(name=name, id=number, workflow_run=stamp, expired=False, digest='sha256:' + hashlib.sha256(body).hexdigest(),
                size_in_bytes=len(body))
    log = f'2026-12-12T19:39:47.9004427Z Artifact {name} successfully finalized. Artifact ID {number}\r\n'
    return job, item, log, body


@pytest.mark.parametrize('change', ['different-job', 'foreign-attempt', 'failed', 'expired', 'other-run',
                                    'different-sha', 'diagnostic', 'stale-id', 'duplicate', 'changed-content'])
def test_observation_must_be_the_current_jobs_original(tmp_path, change):
    origin = Origin('linux-arm64', 'a' * 40, 91, 1)
    job, item, log, body = upload(origin, 'linux', 11)
    accepted = join.authenticate(origin, 'linux', job, item, log, body)
    assert (join.unpack_original(accepted, tmp_path) / 'original/effect').read_bytes() == b'guest observed'
    if change == 'different-job':
        job['name'] = 'Installed debugger / linux-arm64'
    elif change == 'foreign-attempt':
        job['run_attempt'] = 2
    elif change == 'failed':
        job['conclusion'] = 'failure'
    elif change == 'expired':
        item['expired'] = True
    elif change == 'other-run':
        item['workflow_run']['id'] = 101
    elif change == 'different-sha':
        item['workflow_run']['head_sha'] = 'b' * 40
    elif change == 'diagnostic':
        item['name'] = item['name'].replace('profiles-', 'diagnostic-')
    elif change == 'stale-id':
        item['id'] = 12
    elif change == 'duplicate':
        log += log
    else:
        with pytest.raises(ValueError, match='digest'):
            join.unpack_original(replace(accepted, archive=body + b'swapped'), tmp_path / 'foreign')
        return
    with pytest.raises(ValueError):
        join.authenticate(origin, 'linux', job, item, log, body)


@pytest.mark.parametrize('platform', ['windows-x64', 'linux-x64', 'linux-arm64', 'macos-x64', 'macos-arm64'])
def test_no_cross_credit_for_installer_and_clean_guest(platform):
    origin = Origin(platform, 'a' * 40, 91, 1)
    registration = {**origin.stamp(), 'producerJobId': 100, 'packageArtifactId': 99}
    uploads = {role: join.authenticate(origin, role, *upload(origin, role, i))
               for i, role in enumerate(sorted(join.selected_families(platform)), 1)}
    guest = {'windows-x64': 'guest', 'linux-x64': 'linux', 'linux-arm64': 'linux',
             'macos-x64': 'macos', 'macos-arm64': 'macos'}[platform]
    assert uploads[guest].artifact_name == f'profiles-{guest}-NCD-047-{platform}-91-1'
    if platform.startswith('macos-'):
        assert uploads[guest].job['name'] == f'Installed macOS guest / {platform}'
        foreign = dict(uploads)
        foreign['linux'] = foreign.pop('macos')
        with pytest.raises(ValueError, match='missing'):
            join.source_records(registration, foreign)
    rows = join.source_records(registration, uploads)
    assert rows['install']['artifactId'] == uploads['install'].artifact_id
    with pytest.raises(ValueError, match='missing'):
        join.source_records(registration, {k: v for k, v in uploads.items() if k != 'install'})
    reused = replace(uploads['debugger'], artifact_id=uploads['install'].artifact_id)
    with pytest.raises(ValueError, match='reused'):
        join.source_records(registration, {**uploads, 'debugger': reused})
