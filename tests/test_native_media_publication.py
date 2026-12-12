"""Check admission using private kernel-event-shaped records without starting ETW or WPF."""

import asyncio
import json
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from .native_media_publication import validate_publication, watch_publications


ROOT = PureWindowsPath(r"D:\runner\media\project")
PATHS = {label: ROOT / f"original-{label}.json" for label in ("live", "conflict")}
NT_ROOT = r"\Device\HarddiskVolume4\runner\media\project"
PID, BIRTH, HWND, TID, OBSERVER = 79, 133000000000000001, 999, 808, 56
DIGEST = "ab" * 32


def row(kind, qpc, obj=0, key=0, irp=0, *, pid=PID, tid=TID, path=None, size=0, info=0):
    return dict(kind=kind, qpc=qpc, pid=pid, tid=tid, fileObject=obj, key=key, irp=irp,
                path=path, size=size, offset=0, info=info)


def packet():
    witness: dict = dict(kind="publication", phase="positive", pid=PID, birth=BIRTH, hwnd=HWND, tid=TID,
                   observerPid=OBSERVER, start=10, stop=90, nativeRoot=NT_ROOT, rootId=123, volume=8,
                   eventsLost=0, logBuffersLost=0, realTimeBuffersLost=0, sourceEventsLost=0, stopped=True,
                   files={}, events=[])
    snapshots = {}
    for i, (label, path) in enumerate(PATHS.items(), 1):
        at = i * 27
        key, wr, rename, reader = i * 7, i * 20, i * 20 + 1, i * 20 + 2
        dest = str(PureWindowsPath(NT_ROOT) / path.name)
        witness["events"].extend([
            row("open", at, wr, irp=wr, path=dest + ".tmp", info=5),
            row("end", at + 1, irp=wr),
            row("write", at + 2, wr, key, wr + 2, size=321),
            row("end", at + 3, irp=wr + 2),
            row("open", at + 4, rename, irp=rename, path=dest + ".tmp", info=1),
            row("end", at + 5, irp=rename),
            row("rename", at + 6, rename, key, rename + 11),
            row("rename-path", at + 7, rename, key, rename + 11, path=dest),
            row("end", at + 8, irp=rename + 11),
            row("open", at + 10, reader, irp=reader + 21, pid=OBSERVER, tid=809, path=dest, info=1),
            row("end", at + 11, irp=reader + 21),
            row("read", at + 12, reader, key, reader + 22, pid=OBSERVER, tid=809, size=321),
            row("end", at + 13, irp=reader + 22),
        ])
        witness["files"][label] = dict(path=str(path), inode=10 + i, volume=8, length=321, sha256=DIGEST,
                                        before=at + 9, after=at + 14)
        snapshots[label] = dict(inode=10 + i, sha256=DIGEST)
    return witness, snapshots


def test_observer_exit_timeout_does_not_replace_the_original_mcp_failure(tmp_path, monkeypatch):
    ready = {"kind": "publication-ready", "pid": PID, "birth": BIRTH, "hwnd": HWND, "phase": "plain"}
    child = SimpleNamespace(stdin=SimpleNamespace(close=Mock()),
                            stdout=SimpleNamespace(readline=AsyncMock(return_value=json.dumps(ready).encode())),
                            returncode=None, wait=AsyncMock(side_effect=TimeoutError))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=child))

    async def observe():
        async with watch_publications("unused", PID, BIRTH, HWND, "plain", PATHS, tmp_path / "stderr"):
            raise ValueError("original run returned FAIL")

    with pytest.raises(ValueError, match="original run returned FAIL") as failure:
        asyncio.run(observe())
    assert failure.value.__notes__ == ["The publication observer did not exit after EOF."]
    child.stdin.close.assert_called_once()


def test_completion_is_bound_to_one_operation_even_when_the_kernel_reuses_the_irp():
    witness, snapshots = packet()
    events = witness["events"]
    write, finished = events[2:4]
    rename = events[6]
    events.extend([row("end", rename["qpc"] - 1, irp=write["irp"], info=0xC0000022)])
    validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)
    finished["info"] = 0xC0000022
    events[-1]["info"] = 0
    with pytest.raises(ValueError, match="operation did not succeed"):
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)


@pytest.mark.parametrize("overlap", ["start", "completion"])
def test_ambiguous_request_lifetime_cannot_borrow_a_completion(overlap):
    witness, snapshots = packet()
    write, finished = witness["events"][2:4]
    if overlap == "start":
        witness["events"].append(row("open", write["qpc"] + 1, irp=write["irp"]))
        finished["qpc"] += 1
    else:
        witness["events"].append(dict(finished))
    with pytest.raises(ValueError, match="ambiguous operation"):
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)


@pytest.mark.parametrize("defect", [None, "same-file", "foreign", "unmarked", "orphan", "moved", "failed", "intervening", "wrong-class"])
def test_cache_writeback_requires_the_original_publication_and_both_completions(defect):
    witness, snapshots = packet()
    events = witness["events"]
    for event in events:
        event["qpc"] *= 10
    for sample in witness["files"].values():
        sample["before"] *= 10
        sample["after"] *= 10
    witness["stop"] *= 10
    page = dict(row("write", 351, 101, 7, 71, pid=4, tid=88, size=4096), flags=2)
    change = row("change", 354, 101, 7, 71, pid=4, tid=88, info=39)
    events.extend([page, row("end", 352, irp=71, pid=4), change, row("end", 355, irp=71, pid=4)])
    if defect == "same-file":
        page["fileObject"] = change["fileObject"] = events[2]["fileObject"]
    if defect is None or defect == "same-file":
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)
        return
    if defect == "foreign":
        page["pid"] = change["pid"] = PID + 11
    elif defect == "unmarked":
        del page["flags"]
    elif defect == "orphan":
        events.remove(page)
    elif defect == "moved":
        change["fileObject"] += 1
    elif defect == "failed":
        events[-1]["info"] = 5
    elif defect == "wrong-class":
        change["info"] = 10
    else:
        events.append(row("end", 353, irp=71))
    with pytest.raises(ValueError):
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)


@pytest.mark.parametrize("defect", [None, "succeeded", "create", "denied", "before-rename", "missing-end"])
def test_only_a_proven_missing_temporary_name_after_commit_is_not_an_access(defect):
    witness, snapshots = packet()
    events = witness["events"]
    opened = row("open", 42, obj=701, irp=702, path=events[0]["path"], pid=104, info=1)
    finished = row("end", 43, irp=702, pid=104, info=0xC0000034)
    events.extend([opened, finished, row("end", 44, irp=702, pid=104)])
    if defect == "succeeded":
        finished["info"] = 0
    if defect == "create":
        opened["info"] = 5
    if defect == "denied":
        finished["info"] = 0xC0000022
    if defect == "before-rename":
        opened["qpc"] = 32
    if defect == "missing-end":
        del events[-2:]
    if defect:
        with pytest.raises(ValueError):
            validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)
    else:
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)


@pytest.mark.parametrize("defect", [None, "named", "overlap", "live-delete", "ambiguous-open", "failed-open"])
def test_file_key_belongs_to_one_named_creation_lifetime(defect):
    witness, snapshots = packet()
    events = witness["events"]
    created = events[0]
    path = created["path"] if defect == "named" else NT_ROOT + r"\unrelated.bin"
    at = {"overlap": created["qpc"], "live-delete": created["qpc"] + 6}.get(defect, 15)
    events.extend([row("delete", at, 70, 7, 92, pid=907),
                   row("delete", at + 1, 70, 7, 92, pid=907, path=path)])
    if defect == "ambiguous-open":
        events.append(dict(created, fileObject=707, irp=717))
    if defect == "failed-open":
        events[1]["info"] = 0xC0000022
    if defect:
        with pytest.raises(ValueError):
            validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)
    else:
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)


def test_original_writer_and_same_archived_file_are_admitted():
    witness, snapshots = packet()
    validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)


@pytest.mark.parametrize("change", ["foreign-writer", "foreign-overwrite", "different-object", "wrong-destination",
                                    "wrong-birth", "trace-loss", "rename-failed", "different-snapshot"])
def test_incomplete_or_foreign_publication_is_refused(change):
    witness, snapshots = packet()
    events = witness["events"]
    if change == "foreign-writer":
        events[2]["pid"] = PID + 1
    elif change == "foreign-overwrite":
        events.append(row("write", 36, 555, 7, 555, pid=PID + 1, size=321))
    elif change == "different-object":
        events[11]["key"] += 1
    elif change == "wrong-destination":
        events[7]["path"] += ".other"
    elif change == "wrong-birth":
        witness["birth"] += 1
    elif change == "trace-loss":
        witness["realTimeBuffersLost"] = 1
    elif change == "rename-failed":
        events[8]["info"] = 0xC0000022
    else:
        snapshots["live"]["inode"] += 1
    with pytest.raises(ValueError):
        validate_publication(witness, PID, BIRTH, "positive", PATHS, snapshots)
