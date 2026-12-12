from __future__ import annotations

import json
from pathlib import PureWindowsPath

import pytest

from . import native_assembled_guests as guests


def save(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize("platform", ["macos-x64", "macos-arm64"])
def test_mac_cannot_supply_a_clean_guest_receipt(platform, tmp_path):
    with pytest.raises(ValueError, match="no clean installed guest capture"):
        guests.verify({"platform": platform, "card": "NCD-047"}, tmp_path)


@pytest.mark.parametrize("platform", ["linux-x64", "linux-arm64"])
@pytest.mark.parametrize("change", ["replay", "debug-only", "foreign-observer"])
def test_linux_rejects_diagnostic_or_foreign_receipt_before_reads(platform, change, tmp_path):
    registration = {
        "card": "NCD-047",
        "platform": platform,
        "sourceSha": "a" * 40,
        "runId": 31,
        "attempt": 1,
        "packageArtifact": f"package-NCD-047-{platform}-31-1",
        "packageFile": "candidate.tar.gz",
    }
    identity = {
        "producer": dict(registration),
        "observer": dict(registration),
        "replay": False,
        "scope": "installed-transport",
        "disposition": "full",
        "journeys": ["transport", "debug", "files"],
    }
    if change == "replay":
        identity["replay"] = True
    elif change == "debug-only":
        identity.update(disposition="debug-only", journeys=["debug"])
    else:
        identity["observer"]["runId"] = 32
    save(tmp_path / "identity.json", identity)
    with pytest.raises(ValueError, match="diagnostic, partial or from another reservation"):
        guests.verify(registration, tmp_path)


@pytest.mark.parametrize("tampering", ["wrong-reply", "missing-reply"])
def test_linux_sdk_cannot_use_an_unrelated_or_missing_reply(tmp_path, tampering):
    original = tmp_path / "stdio.jsonl"
    frames = [
        ("client", {"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}}),
        (
            "server",
            {
                "id": 0,
                "result": {
                    "protocolVersion": "2025-11-25",
                    "serverInfo": {"name": "netcoredbg-mcp-stateless"},
                },
            },
        ),
        ("client", {"method": "notifications/initialized"}),
        ("client", {"id": 1, "method": "tools/list", "params": {}}),
    ]
    if tampering == "wrong-reply":
        frames.append(("server", {"id": 2, "result": {"tools": [{"name": "attach_debug"}]}}))
    original.write_text(
        "".join(
            json.dumps({"direction": direction, "message": {"jsonrpc": "2.0", **msg}}) + "\n"
            for direction, msg in frames
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Missing, foreign or failed original Linux SDK reply"):
        guests.sdk_requests(original)


def test_windows_direct_control_requires_auxiliary_retirement(tmp_path):
    when = "2026-01-01T00:00:00.0000000Z"
    paths = [
        PureWindowsPath("E:/payload/client/Probe.exe"),
        PureWindowsPath("C:/probe/stock/netcoredbg.exe"),
        PureWindowsPath("C:/probe/fixture/Receiver.exe"),
    ]
    ticks = str(guests.windows.windows_ticks(when))
    starts = [
        {
            "recordId": i + 10,
            "pid": i + 20,
            "parentPid": parent,
            "image": str(path),
            "parentImage": str(parent_path),
            "createdUtc": when,
        }
        for i, (path, parent, parent_path) in enumerate(
            zip(
                [*paths, paths[1]],
                [1, 20, 21, 21],
                [PureWindowsPath("C:/wrapper.exe"), *paths[:2], paths[1]],
                strict=True,
            )
        )
    ]
    exits = [{**start, "recordId": 30 - i, "status": "0x0"} for i, start in enumerate(starts)]
    direct = {
        role: {"pid": row["pid"], "imagePath": str(path), "startTicks": ticks}
        for role, row, path in zip(("client", "adapter", "target"), starts[:3], paths, strict=True)
    }
    save(
        tmp_path / "process-audit.json",
        {"inputDevice": {"device": r"\Device\CdRom0"}, "endRecordId": 40},
    )
    save(tmp_path / "process-starts.json", starts)
    save(tmp_path / "process-exits.json", exits)
    assert guests.direct_retirement(tmp_path, direct) == [10, 11, 12, 13]
    save(tmp_path / "process-exits.json", exits[:-1])
    with pytest.raises(ValueError, match="direct-control exit"):
        guests.direct_retirement(tmp_path, direct)
