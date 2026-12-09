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
        return (row.get('kind') == 'private-self-job' and type(row.get('activeProcesses')) is int
                and row['activeProcesses'] == 1 and type(row.get('totalProcesses')) is int
                and row['totalProcesses'] > 1)
    return platform == 'linux-x64' and row.get('kind') == 'child-subreaper' and row.get('waitStatus') == 'ECHILD'


async def wait_for_family(platform: str, observe: Callable[[], dict]) -> tuple[dict, dict]:
    """Retain the initial and terminal kernel samples after the original peer was reaped."""
    first = last = observe()
    if family_empty(platform, first):
        return first, last
    deadline = monotonic() + 5
    while not family_empty(platform, last):
        delay = deadline - monotonic()
        if delay <= 0:
            break
        await asyncio.sleep(min(delay, 0.025))
        if monotonic() >= deadline:
            break
        last = observe()
    return first, last


@contextmanager
def consumer_family():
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

    class Accounting(ctypes.Structure):
        _fields_ = [('times', ctypes.c_longlong * 4), ('pageFaults', w.DWORD), ('total', w.DWORD),
                    ('active', w.DWORD), ('terminated', w.DWORD)]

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
            counts = Accounting()
            if not query(job, 1, ctypes.byref(counts), ctypes.sizeof(counts), None):
                raise ctypes.WinError(ctypes.get_last_error())
            return {'kind': 'private-self-job', 'observerPid': pid, 'activeProcesses': counts.active,
                    'totalProcesses': counts.total}

        if observe()['activeProcesses'] != 1:
            raise RuntimeError('private client job did not start with only its observer')
        yield observe
    finally:
        if not close(job):
            raise ctypes.WinError(ctypes.get_last_error())
