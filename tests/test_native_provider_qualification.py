"""Offline rejection tests for provider qualification records."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from . import native_provider_qualification as replay


def fallback_trace():
    error = {"error": "FlaUI bridge required for Clipboard (STA threading)"}
    lifecycles: list[dict[str, Any]] = [dict(method="tools/call", name="start_debug", arguments={})]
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
    lifecycles.append(dict(method="tools/call", name="stop_debug", arguments={}))
    return lifecycles, facts


def test_replay_requires_actual_witness_and_cleanup(tmp_path, monkeypatch):
    rows, facts = fallback_trace()
    processes = {
        "observed": [{"image": r"D:\isolated\netcoredbg.exe"}],
        "waits": [],
        "newDirectChildren": [],
    }
    monkeypatch.setattr(replay, "load", lambda _: processes)
    group = tmp_path / "clipboard"
    key = "native-fallback-launch"
    calls, lifetime = replay.clipboard(group, key, rows, facts, 50, 1)
    assert calls["unicode-write"]["after"]["clipboard_witness"]["state"] == "seed"
    assert lifetime["clipboardFinal"]["clipboard_witness"]["state"] == "cleared"

    wrong = copy.deepcopy(rows)
    next(row for row in wrong if row.get("clipboard_witness", {}).get("sequence") == 5)["birth"] = (
        "63801"
    )
    with pytest.raises(ValueError, match="unrelated clipboard witness"):
        replay.clipboard(group, key, wrong, facts, 50, 1)

    wrong = copy.deepcopy(rows)
    wrong[-2]["clipboard_witness"]["state"] = "seed"
    with pytest.raises(ValueError, match="not synthetic and cleared"):
        replay.clipboard(group, key, wrong, facts, 50, 1)

    wrong = copy.deepcopy(rows)
    next(row for row in wrong if row.get("name") == "ui_clipboard_write" and "method" in row)[
        "arguments"
    ] = {"text": "not the sentinel"}
    with pytest.raises(ValueError, match="clipboard effect differs"):
        replay.clipboard(group, key, wrong, facts, 50, 1)

    processes["waits"] = [{"state": "running"}]
    with pytest.raises(ValueError, match="uncertain cleanup"):
        replay.clipboard(group, key, rows, facts, 50, 1)
