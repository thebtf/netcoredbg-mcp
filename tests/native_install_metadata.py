"""Check the stock debugger release snapshots before packaging, never during setup."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

DIRECTORY = Path(__file__).resolve().parents[1] / 'host/NetCoreDbg.Mcp.Stateless/DebuggerReleases'
ASSET_FIELDS = ('id', 'name', 'size', 'digest', 'browser_download_url')


def verify() -> None:
    files = sorted(DIRECTORY.glob('*.json'))
    if not files:
        raise ValueError('no official debugger release metadata')
    for path in files:
        tag = path.stem
        if not re.fullmatch(r'[0-9]+\.[0-9]+\.[0-9]+-[0-9]+', tag):
            raise ValueError(f'invalid release tag: {tag}')
        upstream = json.loads(subprocess.check_output(
            ['gh', 'api', f'repos/Samsung/netcoredbg/releases/tags/{tag}'], timeout=30))
        if upstream['tag_name'] != tag or upstream['draft'] or upstream['prerelease']:
            raise ValueError(f'{tag} is not the expected published debugger release')
        expected = {'id': upstream['id'], 'tag_name': tag,
                    'assets': sorted(({key: asset[key] for key in ASSET_FIELDS} for asset in upstream['assets']),
                                     key=lambda item: item['name'])}
        if json.loads(path.read_bytes()) != expected:
            raise ValueError(f'{path.name} differs from the official published asset metadata')
        print(f'{tag}: verified release {upstream["id"]}, {len(expected["assets"])} assets')


if __name__ == '__main__':
    verify()
