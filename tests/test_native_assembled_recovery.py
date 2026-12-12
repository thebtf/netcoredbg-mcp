from __future__ import annotations

import json
from pathlib import Path

import pytest

from .native_assembled_recovery import registration, select_candidate, source_match


ORIGINAL = b'{"mcpServers": { "netcoredbg": {"command":"netcoredbg-mcp"}, "another":{"command":"keep"}}, "prefs":[true]}\r\n'
CANDIDATE = {'command': '/installed/candidate', 'args': ['--legacy-compat', '--project-from-cwd']}


@pytest.mark.asyncio
@pytest.mark.parametrize('server_id', [0, 2])
async def test_client_handles_roots_while_search_is_outstanding(tmp_path, server_id):
    import asyncio
    from types import SimpleNamespace
    from .native_assembled_recovery import Peer

    class Input:
        def __init__(self):
            self.sent = []

        def write(self, data):
            self.sent.append(json.loads(data))

        async def drain(self):
            pass

    peer = SimpleNamespace(stdin=Input(), stdout=asyncio.StreamReader())
    for frame in ({'method': 'roots/list', 'id': server_id}, {'id': 2, 'result': {'marker': 'owned'}}):
        peer.stdout.feed_data((json.dumps({'jsonrpc': '2.0', **frame}) + '\n').encode())
    client = Peer(peer, tmp_path)
    client.next_id = 2
    result = await client.request('tools/call', {'name': 'find_code_symbol', 'arguments': {'name': 'Marker'}})
    root, = peer.stdin.sent[1]['result']['roots']
    assert peer.stdin.sent[1]['id'] == server_id and root['uri'] == tmp_path.resolve().as_uri()
    assert result == {'marker': 'owned'}


def test_registration_requires_both_original_client_files_and_the_same_install(tmp_path):
    from .native_assembled_recovery import installation_record

    identity = dict(platform='linux-arm64', packageSha256='a' * 64, sourceSha='b' * 40)
    record = {}
    for side in ('actual', 'reference'):
        client = tmp_path / (side + '.json')
        entry = {'command': str(tmp_path / side)}
        client.write_text(json.dumps({'mcpServers': {'netcoredbg': entry}}), encoding='utf-8')
        record[side] = dict(clientStore=str(client), emitted=entry)
    trace = dict(identity, records=[record])
    pair = installation_record(tmp_path, identity, trace)
    assert pair['reference']['emitted']['command'] == str(tmp_path / 'reference')
    with pytest.raises(ValueError, match='foreign installation'):
        installation_record(tmp_path, identity, dict(trace, packageSha256='e' * 64))
    Path(record['actual']['clientStore']).write_bytes(Path(record['reference']['clientStore']).read_bytes())
    with pytest.raises(ValueError, match='differs from its installed setup'):
        installation_record(tmp_path, identity, trace)


def test_exact_client_bytes_are_restored_even_when_candidate_fails(tmp_path):
    store = tmp_path / 'client.json'
    store.write_bytes(ORIGINAL)
    evidence = tmp_path / 'evidence'
    evidence.mkdir()
    with pytest.raises(RuntimeError, match='client failed to initialize'):
        with select_candidate(store, CANDIDATE, evidence):
            selected = json.loads(store.read_bytes())
            assert selected['mcpServers'].pop('netcoredbg') == CANDIDATE
            expected = json.loads(ORIGINAL)
            del expected['mcpServers']['netcoredbg']
            assert selected == expected
            raise RuntimeError('client failed to initialize')
    assert store.read_bytes() == ORIGINAL
    assert (evidence / 'client-saved.json').read_bytes() == ORIGINAL
    assert (evidence / 'client-restored.json').read_bytes() == ORIGINAL


def test_registration_refuses_environment_escape(tmp_path):
    root = tmp_path / 'owned'
    root.mkdir()
    outside = tmp_path / 'external-debugger'
    outside.touch()
    entry = root / 'candidate.exe'
    entry.touch()
    entry.chmod(0o700)
    store = root / 'client.json'
    store.write_text(json.dumps({'mcpServers': {'netcoredbg': {
        **CANDIDATE, 'command': str(entry), 'env': {'NETCOREDBG_PATH': str(outside)},
    }}}), encoding='utf-8')
    with pytest.raises(ValueError, match='outside the disposable root'):
        registration(store, entry, root, {'PATH': str(root)}, native=True)


@pytest.mark.parametrize('foreign_field', ['project_root', 'file'])
def test_source_search_rejects_a_foreign_project_or_file(tmp_path, foreign_field):
    project = tmp_path / 'active'
    marker = 'RollbackMarker012345'
    data = {'project_root': str(project), 'count': 1, 'results': [{'name': marker, 'file': 'Marker.cs'}]}
    if foreign_field == 'project_root':
        data['project_root'] = str(tmp_path / 'inactive')
    else:
        data['results'][0]['file'] = str(Path('..') / 'inactive/Marker.cs')
    reply = {'content': [{'text': json.dumps({'data': data})}]}
    with pytest.raises(ValueError, match='different project|unique owned marker'):
        source_match(reply, project, marker, 'Marker.cs')
