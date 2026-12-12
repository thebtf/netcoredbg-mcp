from __future__ import annotations

import json
from pathlib import Path

import pytest

from .native_assembled_recovery import registration, select_candidate, source_match


ORIGINAL = b'{"mcpServers": { "netcoredbg": {"command":"netcoredbg-mcp"}, "another":{"command":"keep"}}, "prefs":[true]}\r\n'
CANDIDATE = {'command': '/installed/candidate', 'args': ['--legacy-compat', '--project-from-cwd']}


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
