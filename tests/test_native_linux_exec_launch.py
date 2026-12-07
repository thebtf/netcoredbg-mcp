"""Offline process and FIFO observations for the Linux exec comparison."""

import asyncio
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from tests import native_linux_clr_attach, native_linux_exec_launch as probe


@pytest.mark.parametrize("dap_ok", [True, False])
def test_disconnect_retires_both_originals_before_control_and_drains_afterwards(monkeypatch, dap_ok):
    async def check():
        trace = []
        released = asyncio.Event()
        polls = {2: 0, 3: 0}
        record: dict = {"proxy": {"pid": 41, "startTicks": 8219}, "atEntry": {"pid": 43}}
        scratch = SimpleNamespace(st_uid=1001, st_mode=stat.S_IFDIR | 0o700, st_dev=11, st_ino=12)
        temp = SimpleNamespace(lstat=lambda: scratch)
        endpoints = ["clr-debug-pipe-41-8219-in", "clr-debug-pipe-41-8219-out"]
        process = SimpleNamespace(pid=41, returncode=None)

        async def disconnect(command, **arguments):
            assert (command, arguments) == ("disconnect", {"terminateDebuggee": True})
            trace.append("response")

        async def wait():
            await released.wait()
            process.returncode = -9

        async def dap():
            try:
                await asyncio.wait_for(released.wait(), 0.2)
            except TimeoutError:
                record["wireError"] = "stdout still owned by the proxy"
            else:
                record["dapEof"] = dap_ok
                if not dap_ok:
                    record["wireError"] = "DAP closed in a frame"

        def exited(fd):
            if fd == 1:
                return released.is_set()
            polls[fd] += 1
            return polls[fd] >= 2

        def group_members(pid):
            assert pid == 41
            if released.is_set():
                return []
            return [41, 44] if polls[3] == 2 else [41]

        def control(fd, data):
            assert (fd, data) == (4, b"\x01")
            assert trace == ["response", "stdin closed"]
            assert polls[2] >= 2 and polls[3] >= 3
            assert "dapEof" not in record
            trace.append("control")
            released.set()
            return 1

        wire = SimpleNamespace(call=disconnect, client=SimpleNamespace(
            sink=SimpleNamespace(close=lambda: trace.append("stdin closed"))))
        process.wait = wait
        monkeypatch.setattr(probe, "exited", exited)
        monkeypatch.setattr(probe, "pidfd_matches", lambda fd, pid: (fd, pid) == (1, 41) and not released.is_set())
        monkeypatch.setattr(probe, "group_members", group_members)

        def unlink(name, *, dir_fd):
            assert dir_fd == 5 and process.returncode == -9 and record["dapEof"] is True
            endpoints.remove(name)

        monkeypatch.setattr(probe, "signal", SimpleNamespace(SIGKILL=9))
        kernel = SimpleNamespace(write=control, close=lambda _: released.set(), path=os.path,
                                 fstat=lambda _: scratch, listdir=lambda _: endpoints, geteuid=lambda: 1001,
                                 lstat=lambda name, **_: fifo_metadata(20 + endpoints.index(name)), unlink=unlink)
        monkeypatch.setattr(probe, "os", kernel)
        monkeypatch.setattr(native_linux_clr_attach, "os", kernel)
        close = probe.close_arm(process, 4, cast(probe.Wire, wire), asyncio.create_task(dap()),
                                1, 2, 3, cast(Path, temp), 5, record)
        if dap_ok:
            await close
            assert trace == ["response", "stdin closed", "control"]
            assert record["cleanup"]["forced"] is False
            assert record["cleanup"]["removedProxyFifos"] == ["clr-debug-pipe-41-8219-in", "clr-debug-pipe-41-8219-out"]
            evidence = record["cleanup"]["proxyFifos"]
            assert {name: (row["inode"], row["links"]) for name, row in evidence.items()} == {
                "clr-debug-pipe-41-8219-in": (20, 1), "clr-debug-pipe-41-8219-out": (21, 1),
            }
            assert not endpoints
        else:
            with pytest.raises(ValueError):
                await close
            assert record["cleanup"]["forced"] is True
            assert len(endpoints) == 2 and "removedProxyFifos" not in record["cleanup"]

    asyncio.run(check())


def fifo_metadata(inode, **overrides):
    return SimpleNamespace(**({"st_mode": stat.S_IFIFO | 0o600, "st_ino": inode,
                              "st_dev": 11, "st_uid": 1001, "st_nlink": 1} | overrides))


@pytest.mark.parametrize("variant", ["extra", "incomplete", "wrong-birth", "regular", "symlink", "public-mode",
                                     "foreign-uid", "foreign-device", "hard-link", "same-inode", "scratch-replaced"])
def test_proxy_fifo_cleanup_never_unlinks_a_rejected_pair(monkeypatch, variant):
    name_in, name_out = "clr-debug-pipe-41-8219-in", "clr-debug-pipe-41-8219-out"
    endpoints = {name_in: fifo_metadata(20), name_out: fifo_metadata(21)}
    scratch = SimpleNamespace(st_uid=1001, st_mode=stat.S_IFDIR | 0o700, st_dev=11, st_ino=12)
    path_stat = SimpleNamespace(**vars(scratch))
    if variant == "extra":
        endpoints["unexpected"] = fifo_metadata(22)
    elif variant == "incomplete":
        endpoints.pop(name_out)
    elif variant == "wrong-birth":
        endpoints["clr-debug-pipe-41-8220-out"] = endpoints.pop(name_out)
    elif variant == "scratch-replaced":
        path_stat.st_ino += 1
    else:
        key, value = {"regular": ("st_mode", stat.S_IFREG | 0o600), "symlink": ("st_mode", stat.S_IFLNK | 0o700),
                      "public-mode": ("st_mode", stat.S_IFIFO | 0o666), "foreign-uid": ("st_uid", 1002),
                      "foreign-device": ("st_dev", 15), "hard-link": ("st_nlink", 2), "same-inode": ("st_ino", 20)}[variant]
        setattr(endpoints[name_out], key, value)

    def stat_endpoint(name, *, dir_fd):
        assert dir_fd == 5
        return endpoints[name]

    kernel = SimpleNamespace(path=os.path, fstat=lambda _: scratch, listdir=lambda _: list(endpoints),
                             geteuid=lambda: 1001, lstat=stat_endpoint, unlink=lambda name, **_: endpoints.pop(name))
    monkeypatch.setattr(probe, "os", kernel)
    monkeypatch.setattr(native_linux_clr_attach, "os", kernel)
    before = set(endpoints)
    with pytest.raises(ValueError):
        probe.retire_proxy_fifos(cast(Path, SimpleNamespace(lstat=lambda: path_stat)), 5,
                                {"pid": 41, "startTicks": 8219}, {})
    assert set(endpoints) == before
