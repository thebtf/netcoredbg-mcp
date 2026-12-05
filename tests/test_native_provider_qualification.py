"""Offline rejection tests for provider qualification records."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from . import native_provider_qualification as replay


@pytest.mark.asyncio
async def test_clipboard_releases_its_seed_if_the_next_read_fails(tmp_path, monkeypatch):
    from .native_provider_clipboard import observation

    monkeypatch.setenv("GITHUB_RUN_ID", "50")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    first = dict(pid=41, processStartTicks="6821", hwnd="400", sequence=7, target="original",
                 sibling="unchanged", keyEvents=0, textInputEvents=0, siblingChanges=0)
    records, calls = [], []

    async def call(name, _args):
        calls.append(name)
        return {"error": "read failed"} if (tmp_path / "clipboard.seed").exists() else {
            "data": {"text": "", "has_text": False}}

    async def sample(directory, _pid, after):
        index = int((directory / "clipboard.observe").read_text(encoding="ascii"))
        if (directory / "clipboard.cleanup").exists():
            assert (directory / "clipboard.release").is_file()
            state = "cleared"
        else:
            state = "seed" if (directory / "clipboard.seed").exists() else "initial-empty"
        return {**first, "sequence": after + 1, "clipboard": {"sequence": index, "state": state}}

    with pytest.raises(ValueError, match="seed-read result"):
        await observation(False)(call, sample, tmp_path, first["pid"], first, records.append, {})
    assert calls == ["ui_clipboard_read", "ui_clipboard_read"]
    assert records[-1]["clipboard_witness"]["state"] == "cleared"


@pytest.mark.asyncio
async def test_failed_process_observer_still_checks_and_records_cleanup(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    from . import native_provider_fields as fields

    async def observe():
        raise OSError("provider inventory interrupted")

    watcher = asyncio.create_task(observe())
    await asyncio.sleep(0)
    monkeypatch.setattr(fields.psutil, "wait_procs", lambda _, timeout: ([], []))
    monkeypatch.setattr(fields, "_confirm_windows_wait", lambda *_: ([], []))
    with pytest.raises(fields.UnsafeToContinue, match="process observation failed") as failure:
        await fields.finish_cell(watcher, SimpleNamespace(children=lambda: []), set(), {}, {}, tmp_path, "clipboard")
    assert isinstance(failure.value.__cause__, OSError)
    assert json.loads((tmp_path / "clipboard-processes.json").read_text(encoding="utf-8"))["newDirectChildren"] == []


def fallback_trace():
    error = {"error": "FlaUI bridge required for Clipboard (STA threading)"}
    lifecycles: list[dict[str, Any]] = [dict(method="tools/call", name="start_debug", arguments={}),
                                       dict(name="start_debug", lifecycleReply="started")]
    facts = {}
    labels = (
        ("empty-read", "read", {}, "initial-empty"),
        ("seed-read", "read", {}, "seed"),
        ("unicode-write", "write", {"text": "測試 😀 e\u0301 50-1"}, "seed"),
        ("unicode-read", "read", {}, "seed"),
    )
    sequence = 0

    def witness(state):
        nonlocal sequence
        sequence += 1
        row = dict(
            clipboard_witness=dict(sequence=sequence, state=state),
            pid=320,
            birth="63800",
            sequence=sequence * 2,
        )
        lifecycles.append(row)
        return row["clipboard_witness"]

    after = None
    for index, (label, action, args, state) in enumerate(labels):
        before = witness(state) if index < 2 else after
        name = f"ui_clipboard_{action}"
        lifecycles.extend(
            (dict(method="tools/call", name=name, arguments=args), dict(name=name, reply=error))
        )
        after = witness(state)
        facts[label] = dict(before=before, data=error, after=after)
    witness("cleared")
    lifecycles.extend((dict(method="tools/call", name="stop_debug", arguments={}),
                       dict(name="stop_debug", lifecycleReply="stopped")))
    return lifecycles, facts


def test_replay_requires_actual_witness_and_cleanup(tmp_path, monkeypatch):
    rows, facts = fallback_trace()
    processes = {
        "observed": [{"image": r"D:\isolated\netcoredbg.exe"},
                     {"image": "NetCoreDbg.Mcp.Stateless.exe", "pid": 111, "birth": 143.2, "session": 2}],
        "waits": [],
        "newDirectChildren": [],
    }
    monkeypatch.setattr(replay, "load", lambda _: processes)
    group = tmp_path / "clipboard"
    key = "native-fallback-launch"
    calls, lifetime = replay.clipboard(group, key, rows, facts, 50, 1, 2)
    assert calls["unicode-write"]["after"]["clipboard_witness"]["state"] == "seed"
    assert lifetime["clipboardFinal"]["clipboard_witness"]["state"] == "cleared"

    wrong = copy.deepcopy(rows)
    next(row for row in wrong if row.get("clipboard_witness", {}).get("sequence") == 5)["birth"] = (
        "63801"
    )
    with pytest.raises(ValueError, match="unrelated clipboard witness"):
        replay.clipboard(group, key, wrong, facts, 50, 1, 2)

    wrong = copy.deepcopy(rows)
    wrong[-3]["clipboard_witness"]["state"] = "seed"
    with pytest.raises(ValueError, match="not synthetic and cleared"):
        replay.clipboard(group, key, wrong, facts, 50, 1, 2)

    wrong = copy.deepcopy(rows)
    next(row for row in wrong if row.get("name") == "ui_clipboard_write" and "method" in row)[
        "arguments"
    ] = {"text": "not the sentinel"}
    with pytest.raises(ValueError, match="clipboard effect differs"):
        replay.clipboard(group, key, wrong, facts, 50, 1, 2)

    wrong = [*rows[:2], *rows[-2:], *rows[2:-2]]
    with pytest.raises(ValueError, match="outside the acknowledged lifecycle"):
        replay.clipboard(group, key, wrong, facts, 50, 1, 2)

    processes["observed"][-1]["session"] = 3
    with pytest.raises(ValueError, match="session differs from admission"):
        replay.clipboard(group, key, rows, facts, 50, 1, 2)
    processes["observed"][-1]["session"] = 2

    processes["waits"] = [{"state": "running"}]
    with pytest.raises(ValueError, match="uncertain cleanup"):
        replay.clipboard(group, key, rows, facts, 50, 1, 2)
