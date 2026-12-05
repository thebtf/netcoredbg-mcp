"""Identity and wire checks without starting a debugger or fixture process."""

import asyncio
import io
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests import native_linux_clr_attach as probe
from tests.stock_dap_client import StockDapClient


def test_exact_fifo_names_use_kernel_starttime_after_a_parenthesis_in_comm():
    fields = ["S", "11", *["0"] * 17, "654321", "0"]
    parent, start = probe.proc_birth("41 (fixture ) worker) " + " ".join(fields), 41)
    assert (parent, probe.pipe_names({"pid": 41, "startTicks": start})) == (
        11, ("clr-debug-pipe-41-654321-in", "clr-debug-pipe-41-654321-out"),
    )


@pytest.mark.parametrize("replacement", [None, "symlink", "fifo"])
def test_links_expose_only_original_fifo_inodes(tmp_path, replacement):
    if sys.platform != "linux":
        pytest.skip("Linux FIFO inode and directory descriptor semantics")
    source, dest = tmp_path / "source", tmp_path / "dest"
    source.mkdir(mode=0o700)
    dest.mkdir(mode=0o700)
    names = probe.pipe_names({"pid": 41, "startTicks": 654321})
    for name in names:
        os.mkfifo(source / name, 0o700)
    (source / "unrelated").write_text("not a transport endpoint")
    original = {}
    with probe.private_dir(source) as fd:
        probe.observe_pair(fd, names, original)
    if replacement is not None:
        (source / names[0]).rename(source / "old")
        if replacement == "fifo":
            os.mkfifo(source / names[0], 0o700)
        else:
            (source / names[0]).symlink_to("old")
        with pytest.raises(ValueError, match="Expected a FIFO|identities changed"):
            probe.link_original_pair(source, dest, names, original, {})
        assert not list(dest.iterdir())
        return

    links = {}
    probe.link_original_pair(source, dest, names, original, links)
    assert {path.name: (path.lstat().st_dev, path.lstat().st_ino) for path in dest.iterdir()} == {
        name: (row["device"], row["inode"]) for name, row in original.items()
    }


def test_stock_dap_preserves_an_unrelated_positive_frame_without_accepting_it():
    async def check():
        bogus = {"type": "response", "request_seq": 3, "command": "attach", "success": True}
        payload = json.dumps(bogus).encode()
        raw = f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
        reader = asyncio.StreamReader()
        reader.feed_data(raw)
        reader.feed_eof()
        writer = SimpleNamespace(write=lambda _data: None, drain=AsyncMock())
        sent, received = io.BytesIO(), io.BytesIO()
        client = StockDapClient(SimpleNamespace(stdin=writer, stdout=reader), sent=sent, received=received)
        trace = {"frames": [], "requests": []}
        with pytest.raises(ValueError, match="Unexpected DAP frame"):
            await probe.dap_call(client, trace, "attach", {"processId": 41})
        assert (trace["frames"], received.getvalue()) == ([bogus], raw)

    asyncio.run(check())
