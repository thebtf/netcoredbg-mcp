"""Observe the dedicated qualification client's own descendants, including late exits.

This observer cannot select a target PID or signal a process. Membership starts before
any peer is created; per-peer executable and birth observations remain separate evidence.
"""
from __future__ import annotations

import asyncio
import ctypes
import os
import sys
from collections.abc import Callable
from contextlib import contextmanager
from time import monotonic


def family_empty(platform: str, row: dict) -> bool:
    if not isinstance(row, dict) or type(row.get('observerPid')) is not int or row['observerPid'] <= 0:
        return False
    if platform == 'windows-x64':
        if (row.get('kind') != 'private-self-job' or type(row.get('activeProcesses')) is not int
                or row['activeProcesses'] < 1 or type(row.get('totalProcesses')) is not int
                or row['totalProcesses'] <= 1):
            return False
        if row['activeProcesses'] == 1:
            return True
        liveness = row.get('jobLiveness')
        if not isinstance(liveness, dict) or liveness.get('stable') is not True:
            return False
        members = liveness.get('members')
        if not isinstance(members, list) or not all(
            isinstance(entry, dict) and type(entry.get('pid')) is int and entry['pid'] > 0
            and entry.get('state') in ('running', 'exited') for entry in members
        ):
            return False
        return (len({entry['pid'] for entry in members}) == len(members)
                and [entry['pid'] for entry in members if entry['state'] == 'running'] == [row['observerPid']])
    return (platform in ('linux-x64', 'linux-arm64') and row.get('kind') == 'child-subreaper'
            and row.get('waitStatus') == 'ECHILD')


async def wait_for_family(platform: str, observe: Callable[[], dict], initial: dict) -> dict:
    """Read the final kernel sample after a bounded passive wait."""
    if family_empty(platform, initial):
        return initial
    deadline = monotonic() + 5
    while True:
        await asyncio.sleep(max(0, min(deadline - monotonic(), 0.025)))
        last = observe()
        if family_empty(platform, last) or monotonic() >= deadline:
            return last


class JobAccounting(ctypes.Structure):
    _fields_ = [("times", ctypes.c_longlong * 4), ("pageFaults", ctypes.c_uint32),
                ("total", ctypes.c_uint32), ("active", ctypes.c_uint32), ("terminated", ctypes.c_uint32)]


class JobProcessList(ctypes.Structure):
    _fields_ = [("assigned", ctypes.c_uint32), ("listed", ctypes.c_uint32), ("pids", ctypes.c_size_t * 64)]


def windows_job_liveness(job, query) -> dict:
    """Sample wait states only for processes in the private job; reject moving membership."""
    import _winapi

    def members():
        snapshot = JobProcessList()
        if not query(job, 3, ctypes.byref(snapshot), ctypes.sizeof(snapshot), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if snapshot.assigned != snapshot.listed or snapshot.listed > len(snapshot.pids):
            raise OSError("incomplete Windows job membership")
        pids = sorted(snapshot.pids[:snapshot.listed])
        if len(set(pids)) != len(pids) or 0 in pids:
            raise OSError("invalid Windows job membership")
        return pids

    pids = members()
    handles, states = [], []
    try:
        for pid in pids:
            try:
                handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE, no signal or terminate rights
            except OSError as exc:
                if exc.winerror != 87:  # a member disappeared between enumeration and opening
                    raise
                return {"stable": False, "members": states}
            handles.append(handle)
            status = _winapi.WaitForSingleObject(handle, 0)
            if status not in (_winapi.WAIT_OBJECT_0, _winapi.WAIT_TIMEOUT):
                raise OSError(f"unrecognized Windows wait state: {status}")
            states.append({"pid": pid, "state": "exited" if status == _winapi.WAIT_OBJECT_0 else "running"})
        return {"stable": pids == members(), "members": states}
    finally:
        for handle in handles:
            _winapi.CloseHandle(handle)


@contextmanager
def consumer_family(*, windows_liveness: bool = False):
    if (os.environ.get('GITHUB_ACTIONS') != 'true' or os.environ.get('RUNNER_ENVIRONMENT') != 'github-hosted'
            or os.environ.get('GITHUB_REPOSITORY') != 'thebtf/netcoredbg-mcp'):
        raise RuntimeError('the family observer requires its dedicated hosted client process')
    pid = os.getpid()
    if sys.platform == 'linux':
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = (ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)
        prctl.restype = ctypes.c_int
        # PR_SET_CHILD_SUBREAPER: the kernel reparents orphaned descendants to this client.
        if prctl(36, 1, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), 'cannot establish the private child subreaper')

        def observe():
            # Called after every asyncio subprocess wait has finished. Reap completed
            # children, without waiting for or terminating a child which is still live.
            while True:
                try:
                    if os.waitpid(-1, os.WNOHANG)[0] != 0:
                        continue
                    state = 'child-live'
                except ChildProcessError:
                    state = 'ECHILD'
                return {'kind': 'child-subreaper', 'observerPid': pid, 'waitStatus': state}

        yield observe
        return  # the dedicated client exits immediately; it never lends this status to another application
    if sys.platform != 'win32':
        raise RuntimeError('unsupported installed qualification platform')
    from ctypes import wintypes as w

    api = ctypes.WinDLL('kernel32', use_last_error=True)
    create = api.CreateJobObjectW
    create.argtypes, create.restype = (w.LPVOID, w.LPCWSTR), w.HANDLE
    assign = api.AssignProcessToJobObject
    assign.argtypes, assign.restype = (w.HANDLE, w.HANDLE), w.BOOL
    query = api.QueryInformationJobObject
    query.argtypes, query.restype = (w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, w.LPVOID), w.BOOL
    close = api.CloseHandle
    close.argtypes, close.restype = (w.HANDLE,), w.BOOL
    job = create(None, None)  # unnamed, non-inheritable; no breakaway or kill-on-close flags
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        if not assign(job, w.HANDLE(-1)):  # only GetCurrentProcess's pseudo handle, never a supplied PID
            raise ctypes.WinError(ctypes.get_last_error())

        def observe():
            counts = JobAccounting()
            if not query(job, 1, ctypes.byref(counts), ctypes.sizeof(counts), None):
                raise ctypes.WinError(ctypes.get_last_error())
            row = {'kind': 'private-self-job', 'observerPid': pid, 'activeProcesses': counts.active,
                   'totalProcesses': counts.total}
            if windows_liveness and counts.active > 1:
                row['jobLiveness'] = windows_job_liveness(job, query)
            return row

        if observe()['activeProcesses'] != 1:
            raise RuntimeError('private client job did not start with only its observer')
        yield observe
    finally:
        if not close(job):
            raise ctypes.WinError(ctypes.get_last_error())
