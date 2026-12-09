"""Data-only checks for NCD-006 provider replay. No peer or desktop is opened."""

import json
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from .native_provider_fields import MAINTAINED, provider_schemas
from .native_ui_text_clipboard_qualification import (
    _bind_maintained_modules,
    _replay_cell,
    admitted_clipboard,
)
from .test_native_provider_qualification import fallback_trace


@pytest.fixture
def stamp():
    return {
        "card": "NCD-006", "sourceSha": "a" * 40, "runId": 50, "attempt": 1,
        "jobId": 400, "runnerImage": "windows-2025-test", "work": r"D:\run\provider",
        "fixture": {"dll": r"D:\run\fixture\ProviderAttachFixture.dll", "exe": r"D:\run\fixture\ProviderAttachFixture.exe"},
        "runtime": {"path": r"D:\run\runtime\dotnet.exe"},
        "debugger": r"D:\run\stock\netcoredbg.exe",
        "profiles": {"fallback": {"entry": r"D:\run\fallback\NetCoreDbg.Mcp.Stateless.exe", "bridge": None}},
    }


@pytest.mark.parametrize("mismatch", ["card", "sourceSha", "runId", "runAttempt", "jobId", "runnerImage", "sessionId", "desktop"])
def test_clipboard_admission_cannot_be_reused_for_another_cell(stamp, mismatch):
    admission = {key: stamp[key] for key in ("card", "sourceSha", "runId", "jobId", "runnerImage")}
    admission.update(runAttempt=1, sessionId=2, consoleSessionId=2, clientProtocol=0,
                     interactiveToken=True, batchToken=False, userInteractive=True,
                     station="WinSta0", desktop="Default", job="parity", topologyEligible=True,
                     clipboardOpened=False, accessorIdentitiesProven=False)
    assert admitted_clipboard(admission, stamp) == 2
    admission[mismatch] = 8 if isinstance(admission[mismatch], int) else "different"
    with pytest.raises(ValueError, match="another qualification|disposable clipboard admission"):
        admitted_clipboard(admission, stamp)


def test_replay_binds_fallback_refusal_to_actual_request_receiver_and_cleanup(tmp_path, stamp):
    key = "native-fallback-launch"
    stage = tmp_path / "clipboard"
    stage.mkdir()
    rows, facts = fallback_trace()
    rows[0]["arguments"] = {"program": stamp["fixture"]["dll"], "cwd": r"D:\run\fixture",
                           "pre_build": False, "stop_at_entry": False,
                           "env": {"PROVIDER_ATTACH_ORACLE_DIR": rf"{stamp['work']}\clipboard\{key}\{key}",
                                   "PROVIDER_TEXT_FIELD_PROOF": "clipboard", "GITHUB_RUN_ID": "50",
                                   "GITHUB_RUN_ATTEMPT": "1", "PROVIDER_CLIPBOARD_SESSION": "2",
                                   "PROVIDER_CLIPBOARD_STATION": "WinSta0"}}
    receiver = {"pid": 320, "processStartTicks": "63800", "hwnd": "4000", "sequence": 1,
                "target": "initial target", "sibling": "initial sibling", "keyEvents": 0,
                "textInputEvents": 0, "siblingChanges": 0, "exiting": False}
    facts["receiver"] = {"session": 2, "sample": receiver, "image": stamp["runtime"]["path"]}
    rows.insert(2, {"ownedReceiver": facts["receiver"]})
    rows[:0] = [{"initialize": {"protocolVersion": "2025-11-25"}},
                {"schemas": list(provider_schemas("native", True).items())}]
    rows.append({"exitedReceiver": {"pid": 320, "birth": "63800"}})
    identifier = 3
    for i, row in enumerate(rows):
        if row.get("method") == "tools/call":
            row["requestId"] = rows[i + 1]["requestId"] = identifier
            identifier += 1
        if "clipboard_witness" in row:
            row["receiver"] = {**receiver, "sequence": row["sequence"], "clipboard": row["clipboard_witness"]}
    processes = {"newDirectChildren": [], "waits": [], "observed": [
        {"pid": 320, "image": stamp["runtime"]["path"], "birth": 10},
        {"pid": 500, "image": stamp["debugger"], "birth": 11},
        {"pid": 61, "image": stamp["profiles"]["fallback"]["entry"], "birth": 12, "session": 2},
    ]}
    exit_proof = {"peer": {"pid": 61, "exit_code": 0, "forced": False, "remaining_observed_processes": 0},
                  "attached": None}
    for suffix, payload in (("fields", facts), ("processes", processes), ("exit", exit_proof)):
        (stage / f"{key}-{suffix}.json").write_text(json.dumps(payload), encoding="utf-8")

    def replay():
        (stage / f"{key}.jsonl").write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
        return _replay_cell(tmp_path, "clipboard", key, "launch", "native", "fallback", stamp, 2)

    calls, locators = replay()
    assert calls["unicode-write"]["response"]["reply"] == {"error": "FlaUI bridge required for Clipboard (STA threading)"}
    locator = locators["unicode-write"]
    assert rows[locator["requestLine"] - 1]["requestId"] == locator["requestId"]
    assert rows[locator["afterLine"] - 1]["clipboard_witness"]["state"] == "seed"

    reply = rows[locator["responseLine"] - 1]
    reply["requestId"] += 1
    with pytest.raises(ValueError, match="uncorrelated original MCP reply"):
        replay()
    reply["requestId"] -= 1

    sample = rows[locator["afterLine"] - 1]["receiver"]
    sample["keyEvents"] = 1
    with pytest.raises(ValueError, match="unexpected provider side effect"):
        replay()
    sample["keyEvents"] = 0

    rows[-1]["exitedReceiver"]["pid"] += 1
    with pytest.raises(ValueError, match="missing launched receiver exit"):
        replay()


def test_staged_maintained_modules_match_the_pinned_write_effect(tmp_path):
    checkout = Path(__file__).resolve().parents[1]
    wheel = tmp_path / "reference.whl"
    entry = tmp_path / "venv" / "Scripts" / "netcoredbg-mcp.exe"
    provider = "netcoredbg_mcp/ui/provider_text.py"
    modules = ("netcoredbg_mcp/tools/ui_evidence.py", provider)
    site = entry.parent.parent / "Lib" / "site-packages"
    with ZipFile(wheel, "w") as archive:
        for module in modules:
            original = subprocess.check_output(["git", "show", f"{MAINTAINED}:src/{module}"], cwd=checkout)
            installed = site / module
            installed.parent.mkdir(parents=True, exist_ok=True)
            installed.write_bytes(original)
            archive.writestr(module, original)
    assert _bind_maintained_modules(wheel, entry).keys() == set(modules)
    (site / provider).write_text("raise RuntimeError('different provider')", encoding="utf-8")
    with pytest.raises(ValueError, match="wrong pinned maintained module"):
        _bind_maintained_modules(wheel, entry)
