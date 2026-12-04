"""Hosted-only regression for a console fixture whose diagnostic receipt cannot be written."""
import asyncio
import os
from pathlib import Path
from uuid import uuid4

import pytest


@pytest.mark.skipif('NCD_ENTRY_FIXTURE' not in os.environ, reason='requires the hosted console fixture build')
def test_receipt_collision_preserves_the_existing_file_and_managed_execution(tmp_path):
    assert os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted'
    dll = Path(os.environ['NCD_ENTRY_FIXTURE']).resolve(strict=True)
    token = uuid4().hex
    occupied = tmp_path / f'.ncd-entry-{token}.json'
    occupied.write_bytes(b'existing receipt')

    async def observe():
        child = await asyncio.create_subprocess_exec('dotnet', str(dll), cwd=tmp_path,
            env={**os.environ, 'NCD_INSTALL_ENTRY_RECEIPT': token, 'NCD_INSTALL_PROFILE': 'from-tool'},
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            assert child.stdout is not None and child.stderr is not None
            async with asyncio.timeout(10):
                assert (await child.stdout.readline()).strip() == b'NATIVE_PAUSE_READY'
                assert (await child.stderr.readline()).strip() == b'NCD_INSTALL_ENTRY_UNAVAILABLE'
                assert (await child.stdout.readline()).strip() == b'NATIVE_INSTALL_PROFILE=from-tool'
                assert (await child.stdout.readline()).startswith(b'NATIVE_PAUSE_HEARTBEAT')
        finally:
            if child.returncode is None:
                child.terminate()
            await asyncio.wait_for(child.wait(), timeout=5)

    asyncio.run(observe())
    assert occupied.read_bytes() == b'existing receipt'
